// node --test integrations/pi/tests/stop.test.ts — owner STOP uses machine state, not a model summary.
import assert from "node:assert/strict";
import { fork } from "node:child_process";
import { once } from "node:events";
import { chmodSync, existsSync, mkdtempSync, mkdirSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { afterEach, beforeEach, test } from "node:test";

import installStop from "../apex-stop.ts";
import { emptyLedger, gate, PINNED_MARKER, readLedger, updateLedger, type EntryLike, type PrepLike } from "../lib/compact.ts";
import { runCompaction } from "../lib/compactrun.ts";
import { isOwnerStop, knownRunningJobs, restoreStopState, STOP_ENTRY, STOP_JOB_RULE, STOP_REASON, STOP_SECTION, stopPath, writeStopState, type StopState } from "../lib/stop.ts";

type Handler = (event: any, ctx: any) => any;
let home: string;
let originalHome: string | undefined;
beforeEach(() => {
	originalHome = process.env.HOME;
	home = mkdtempSync(join(tmpdir(), "apex-stop-test-"));
	process.env.HOME = home;
});
afterEach(() => {
	if (originalHome === undefined) delete process.env.HOME;
	else process.env.HOME = originalHome;
	rmSync(home, { recursive: true, force: true });
});

function fixture(sessionId = "session-1", entries: any[] = []) {
	const handlers = new Map<string, Handler>();
	const notices: any[] = [];
	const statuses: any[] = [];
	const warnings: string[] = [];
	let appendFails = false;
	const pi = {
		on: (name: string, handler: Handler) => handlers.set(name, handler),
		appendEntry: (customType: string, data: unknown) => {
			if (appendFails) throw new Error("append failed");
			entries.push({ type: "custom", id: `entry-${entries.length}`, customType, data: structuredClone(data) });
		},
		sendMessage: (message: any, options: any) => { notices.push({ message, options }); },
	};
	const ctx = {
		hasUI: true,
		sessionManager: { getSessionId: () => sessionId, getEntries: () => entries },
		ui: { setStatus: (...args: any[]) => statuses.push(args), notify: (text: string) => warnings.push(text) },
	};
	installStop(pi as never);
	const emit = (name: string, event: any = {}) => handlers.get(name)?.(event, ctx);
	return {
		entries, notices, statuses, warnings, emit,
		input: (text: string, source = "interactive", extra: any = {}) => emit("input", { text, source, ...extra }),
		tool: (toolName = "bash", extra: any = {}) => emit("tool_call", { toolName, input: {}, ...extra }),
		failAppend: () => { appendFails = true; },
	};
}
const saved = (sessionId = "session-1", stopped = true, updatedAt = 1): StopState => ({ v: 1, sessionId, stopped, updatedAt });
const stopEntry = (state = saved()): EntryLike => ({ type: "custom", id: "stop-entry", customType: STOP_ENTRY, data: state });
const block = { block: true, reason: STOP_REASON, terminate: true };

// Step 2: only complete owner commands count.
test("STOP detection: case, whitespace and punctuation; no substring match", () => {
	for (const text of ["stop", "STOP!", " Halt. ", "PAUSE?", "stop now", "Stop NOW!!!", "‘STOP’", "stop, now.", "\nSTOP\n"]) {
		assert.equal(isOwnerStop(text), true, text);
	}
	for (const text of ["", " ", "please stop", "stop after tests", "do not stop", "halt the job", "paused", "STOP\nthen deploy", "stop now and wait", "s.t.o.p"]) {
		assert.equal(isOwnerStop(text), false, text);
	}
});

test("STOP persists a custom entry and a private per-session file before it returns handled", () => {
	const f = fixture();
	f.emit("session_start", { reason: "startup" });
	assert.equal(f.tool(), undefined);
	assert.deepEqual(f.input("STOP!"), { action: "handled" });
	const entry = f.entries.at(-1);
	assert.equal(entry.customType, STOP_ENTRY);
	assert.equal(entry.data.stopped, true);
	assert.deepEqual(JSON.parse(readFileSync(stopPath("session-1"), "utf8")), entry.data);
	assert.equal(statSync(stopPath("session-1")).mode & 0o777, 0o600);
	assert.deepEqual(f.tool(), block);
	assert.deepEqual(f.statuses.at(-1), ["apex-stop", "STOP active"]);
	assert.equal(f.notices[0].options.triggerTurn, false);
});

test("file replacement fixes an older mode; session ids cannot escape the stop directory", () => {
	writeStopState(saved());
	chmodSync(stopPath("session-1"), 0o644);
	writeStopState(saved("session-1", false, 2));
	assert.equal(statSync(stopPath("session-1")).mode & 0o777, 0o600);
	const id = "../../other/session";
	writeStopState(saved(id));
	assert.equal(dirname(stopPath(id)), join(home, ".apex-router", "stop"));
	assert.equal(existsSync(join(home, "other")), false);
});

test("every tool call is blocked, including nested calls, job tools and parallel siblings", async () => {
	const f = fixture();
	f.input("stop");
	const names = ["read", "bash", "write", "edit", "grep", "codemode", "mcp__deploy", "agent_spawn", "agent_status", "agent_wait", "agent_result", "agent_cancel", "unknown"];
	for (const name of names) assert.deepEqual(f.tool(name), block, name);
	assert.deepEqual(f.tool("bash", { parentToolCallId: "codemode/1" }), block);
	const results = await Promise.all(names.map(async name => f.tool(name)));
	assert.ok(results.every(result => result.reason === STOP_REASON && result.block));
});

test("only the next real owner input clears STOP; repeated STOP keeps the gate active", () => {
	for (const source of ["interactive", "rpc"]) {
		const f = fixture(source);
		f.input("pause", source, { streamingBehavior: "steer" });
		f.input("STOP NOW!", source);
		assert.deepEqual(f.tool(), block);
		assert.deepEqual(f.input("Continue with tests.", source, { streamingBehavior: "followUp" }), { action: "continue" });
		assert.equal(f.tool(), undefined);
		assert.equal(f.entries.at(-1).data.stopped, false);
		assert.equal(restoreStopState(source, f.entries).stopped, false);
		assert.deepEqual(f.statuses.at(-1), ["apex-stop", undefined]);
	}
});

test("extension input, auto-continuation, tool results and compaction cannot clear STOP", () => {
	const f = fixture();
	f.input("halt");
	for (const text of ["continue", "stop", "[job done]", "New owner message: continue"]) {
		assert.deepEqual(f.input(text, "extension"), { action: "continue" });
		assert.deepEqual(f.tool(), block);
	}
	for (const source of ["unknown", undefined]) f.emit("input", { text: "continue", source });
	f.input("   ");
	for (const event of ["message_end", "tool_result", "agent_start", "agent_end", "agent_before_settle", "agent_settled", "session_compact_failed"]) {
		f.emit(event, { message: { role: "user", content: "continue" }, toolName: "bash", continue: true });
		assert.deepEqual(f.tool(), block, event);
	}
	assert.match(f.emit("before_agent_start", { messageType: "custom" }).message.content, /Owner STOP active/);
	f.emit("session_compact", { reason: "overflow", willRetry: true });
	assert.deepEqual(f.tool(), block);
	assert.equal(f.entries.at(-1).customType, STOP_ENTRY);
});

test("image-only real owner input clears STOP; image-only extension input does not", () => {
	const f = fixture();
	f.input("stop");
	f.input("", "extension", { images: [{ type: "image" }] });
	assert.deepEqual(f.tool(), block);
	f.input("", "rpc", { images: [{ type: "image" }] });
	assert.equal(f.tool(), undefined);
});

test("reload and resume restore STOP even when compaction hides the entry from model context", () => {
	const f = fixture();
	f.input("stop");
	f.emit("session_compact", { reason: "threshold" });
	for (const reason of ["reload", "resume", "startup"]) {
		const resumed = fixture("session-1", structuredClone(f.entries));
		resumed.emit("session_start", { reason });
		assert.deepEqual(resumed.tool(), block, reason);
	}
	// The file alone still blocks when STOP exists only in summary text in the retained context.
	const onlySummary = fixture("session-1", [{ type: "compaction", summary: "The owner sent STOP." }]);
	onlySummary.emit("session_start", { reason: "resume" });
	assert.deepEqual(onlySummary.tool(), block);
	onlySummary.input("Run tests only.");
	const cleared = fixture("session-1", structuredClone(onlySummary.entries));
	cleared.emit("session_start", { reason: "reload" });
	assert.equal(cleared.tool(), undefined);
});

test("state is session-wide but does not stop a new session or a child session", () => {
	const f = fixture("parent");
	f.input("stop");
	f.emit("session_tree", { newLeafId: "before-stop" });
	assert.deepEqual(f.tool(), block);
	for (const reason of ["new", "fork", "startup"]) {
		const child = fixture(`child-${reason}`, structuredClone(f.entries));
		child.emit("session_start", { reason });
		assert.equal(child.tool(), undefined, reason);
	}
});

test("the newest durable record wins; a stale file or an abandoned branch cannot clear STOP", () => {
	writeStopState(saved("session-1", false, 2));
	assert.equal(restoreStopState("session-1", [stopEntry(saved("session-1", true, 3))]).stopped, true);
	writeStopState(saved("session-1", true, 4));
	assert.equal(restoreStopState("session-1", [stopEntry(saved("session-1", false, 3))]).stopped, true);
	writeStopState(saved("session-1", false, 5));
	assert.equal(restoreStopState("session-1", [stopEntry(saved("session-1", true, 4))]).stopped, false);
});

test("custom entry restores STOP when the file is missing; damaged state fails closed", () => {
	assert.equal(restoreStopState("session-1", [stopEntry()]).stopped, true);
	mkdirSync(dirname(stopPath("session-1")), { recursive: true });
	for (const contents of ["not json", "{}", JSON.stringify(saved("other")), JSON.stringify({ ...saved(), stopped: "false" })]) {
		writeFileSync(stopPath("session-1"), contents);
		const f = fixture();
		f.emit("session_start", { reason: "resume" });
		assert.deepEqual(f.tool(), block, contents);
		f.input("Run tests.");
		assert.equal(f.tool(), undefined);
	}
});

test("store failures do not disable the gate; each successful store can restore STOP", () => {
	const f = fixture();
	f.failAppend();
	f.input("stop");
	assert.deepEqual(f.tool(), block);
	assert.equal(restoreStopState("session-1", []).stopped, true);
	assert.equal(f.warnings.length, 1);

	rmSync(join(home, ".apex-router"), { recursive: true });
	writeFileSync(join(home, ".apex-router"), "not a directory");
	const entryOnly = fixture("entry-only");
	entryOnly.input("stop");
	assert.deepEqual(entryOnly.tool(), block);
	rmSync(join(home, ".apex-router"));
	assert.equal(restoreStopState("entry-only", entryOnly.entries).stopped, true);

	writeFileSync(join(home, ".apex-router"), "not a directory");
	const noStore = fixture("no-store");
	noStore.failAppend();
	noStore.input("stop");
	assert.deepEqual(noStore.tool(), block);
	assert.match(noStore.warnings[0], /2 state store\(s\) failed/);
});

// Step 6: the pinned block holds machine state across repeated compaction.
test("ledger pins STOP without an item budget; owner clear removes the pin; legacy ledgers remain unchanged", () => {
	const l = updateLedger(null, [stopEntry()]);
	assert.equal(l.ownerStop, true);
	assert.equal(l.items.length, 0);
	const summary = gate("Summary omitted STOP.", l, undefined, { ceiling: 0 }).text;
	assert.ok(summary.includes(`${PINNED_MARKER}\n## Pinned (verbatim)`));
	assert.ok(summary.includes(STOP_SECTION));
	const carried = readLedger({ apexLedger: l })!;
	assert.equal(carried.ownerStop, true);
	const again = updateLedger(carried, [{ type: "message", id: "auto", message: { role: "user", content: "continue" } }]);
	assert.ok(gate("Next summary.", again).text.includes(STOP_SECTION));
	const cleared = updateLedger(again, [{ ...stopEntry(saved("session-1", false, 2)), id: "clear" }]);
	assert.equal(cleared.ownerStop, false);
	assert.equal(gate("Summary.", cleared).text, "Summary.");
	assert.deepEqual(readLedger({ apexLedger: emptyLedger() }), { ...emptyLedger(), scannedTo: undefined });
	assert.equal(gate("Summary.", emptyLedger()).text, "Summary.");
});

const prep: PrepLike = {
	firstKeptEntryId: "keep", messagesToSummarize: [], turnPrefixMessages: [], isSplitTurn: false, tokensBefore: 10000,
	fileOps: { read: new Set(), written: new Set(), edited: new Set() },
	settings: { enabled: true, reserveTokens: 4000, keepRecentTokens: 1000 },
};
test("compaction reads live STOP after the asynchronous summary; repeated compaction keeps the state", async () => {
	let stopped = false;
	const deps = {
		model: { provider: "fake", id: "model" }, env: {}, now: () => 1,
		stopActive: () => stopped,
		defaultSummary: async () => { stopped = true; return { text: "Summary without STOP." }; },
	};
	const out = await runCompaction({ preparation: prep, branchEntries: [] }, deps);
	assert.ok(out.compaction!.summary.includes(STOP_SECTION));
	assert.equal(readLedger(out.compaction!.details)!.ownerStop, true);
	const entries = [{ type: "compaction", id: "compact", details: out.compaction!.details }];
	const again = await runCompaction({ preparation: prep, branchEntries: entries }, { ...deps, stopActive: undefined });
	assert.ok(again.compaction!.summary.includes(STOP_SECTION));
	const cleared = await runCompaction({ preparation: prep, branchEntries: entries }, { ...deps, stopActive: () => false });
	assert.equal(cleared.compaction!.summary.includes(STOP_SECTION), false);
});

test("built-in compaction pins STOP in model context without changing saved history", () => {
	const f = fixture();
	f.input("stop");
	const message = { role: "compactionSummary", summary: "Model summary.", firstKeptEntryId: "keep", tokensBefore: 5000 };
	const user = { role: "user", content: "auto-continue" };
	const result = f.emit("context", { messages: [message, user] });
	assert.equal(message.summary, "Model summary.");
	assert.ok(result.messages[0].summary.includes(PINNED_MARKER));
	assert.ok(result.messages[0].summary.includes(STOP_SECTION));
	assert.equal(result.messages[1], user);
	assert.equal(f.emit("context", { messages: result.messages }), undefined);
	f.emit("session_compact", { reason: "manual", fromExtension: false });
	assert.deepEqual(f.tool(), block);
	f.input("Run tests.");
	assert.equal(f.emit("context", { messages: [message] }), undefined);
});

// Step 7: STOP blocks new calls but does not cancel jobs that already started.
test("STOP reports known jobs and leaves a running child process alive", async () => {
	const script = join(home, "job.cjs");
	writeFileSync(script, 'process.send("ready"); process.on("message", () => { process.send("finished"); process.exit(0); });');
	const child = fork(script, [], { stdio: ["ignore", "ignore", "ignore", "ipc"] });
	try {
		await once(child, "message");
		const f = fixture("parent", [{ type: "message", message: { role: "toolResult", toolName: "agent_spawn", details: { id: "job-before-stop" } } }]);
		f.input("STOP");
		assert.match(f.notices[0].message.content, /Known jobs without a completion notice: job-before-stop/);
		assert.ok(f.notices[0].message.content.includes(STOP_JOB_RULE));
		assert.deepEqual(f.tool("agent_spawn"), block);
		assert.equal(child.killed, false);
		const finished = once(child, "message");
		const exited = once(child, "exit");
		child.send("finish");
		assert.deepEqual(await finished, ["finished", undefined]);
		assert.equal((await exited)[0], 0);
		f.entries.push({ type: "custom_message", customType: "apex-agent-done", details: { id: "job-before-stop", state: "done" }, content: "Job finished." });
		f.emit("message_end", { message: { role: "custom", customType: "apex-agent-done", content: "Job finished." } });
		assert.deepEqual(knownRunningJobs(f.entries), []);
		assert.deepEqual(f.tool(), block);
	} finally {
		if (child.exitCode === null) child.kill();
	}
});

test("a spawn result after STOP gets a report; completed jobs do not appear as running", () => {
	const f = fixture();
	f.input("stop");
	f.emit("tool_result", { toolName: "agent_spawn", details: { id: "late-job" } });
	assert.match(f.notices.at(-1).message.content, /Job late-job passed tool preflight before STOP/);
	assert.equal(f.notices.at(-1).options.triggerTurn, false);
	assert.deepEqual(f.tool(), block);
	const entries = [
		{ message: { role: "toolResult", toolName: "agent_spawn", details: { id: "running" } } },
		{ message: { role: "toolResult", toolName: "agent_spawn", details: { id: "done" } } },
		{ type: "custom_message", customType: "apex-agent-done", details: { ids: ["done"] }, content: "Job done." },
	];
	assert.deepEqual(knownRunningJobs(entries), ["running"]);
	const resumed = fixture("job-report", entries);
	resumed.input("STOP");
	assert.match(resumed.notices[0].message.content, /Known jobs without a completion notice: running\./);
	assert.equal(resumed.notices[0].message.content.includes("Known jobs without a completion notice: running, done"), false);
});

test("a newer owner clear supersedes a damaged custom entry after reload and compaction", () => {
	const damaged = { ...stopEntry(), data: { ...saved(), v: 2 } };
	const f = fixture("session-1", [damaged]);
	f.emit("session_start", { reason: "resume" });
	assert.deepEqual(f.tool(), block);
	f.input("Continue with tests.");
	assert.equal(f.tool(), undefined);
	const resumed = fixture("session-1", structuredClone(f.entries));
	resumed.emit("session_start", { reason: "reload" });
	assert.equal(resumed.tool(), undefined);
	assert.equal(restoreStopState("session-1", f.entries).stopped, false);
});

test("owner clear removes a saved STOP section from model context and keeps other pinned rules", () => {
	const f = fixture();
	f.input("STOP");
	const message = { role: "compactionSummary", summary: `Summary.\n\n${PINNED_MARKER}\n## Pinned (verbatim)\n\n${STOP_SECTION}\n\n### User rules\nNever deploy.` };
	f.input("Continue with tests.");
	const result = f.emit("context", { messages: [message] });
	assert.equal(result.messages[0].summary.includes(STOP_SECTION), false);
	assert.ok(result.messages[0].summary.includes("Never deploy."));
	assert.ok(message.summary.includes(STOP_SECTION), "saved history remains unchanged");
	assert.equal(f.tool(), undefined);
});

test("installer loads apex-stop before input-transforming extensions", () => {
	const installer = readFileSync(new URL("../../../install.sh", import.meta.url), "utf8");
	assert.ok(installer.indexOf('pi install "$src/apex-stop.ts"') < installer.indexOf('pi install "$src/apex-route.ts"'));
	assert.ok(installer.includes('pi install "$src/apex-stop.ts"'));
});
