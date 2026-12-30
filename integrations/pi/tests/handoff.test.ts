// C3 uses fake pi contexts only. No real sessions or home-directory writes.
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test, type TestContext } from "node:test";
import { execFileSync } from "node:child_process";
import { capLedgerItems, extractIds, factLine, readLedger, updateLedger } from "../lib/compact.ts";
import { appendFacts, factsPath } from "../lib/compactfacts.ts";
import { previousCompactions, runCompaction } from "../lib/compactrun.ts";
import { DAY_MS, HANDOFF_ENTRY, HANDOFF_NUDGE, handoffCommand, handoffNudgeDue, handoffState, lastUserRequest, registerHandoff } from "../lib/handoff.ts";
import { FakeSession } from "./fixtures/fakesession.ts";

const RULE = "Never push this branch without approval.";
const NOGO = "NO-GO: tests still fail.";
const meta = { sessionId: "source", cwd: "/work/tree", branch: "wave2/c3-handoff", nextSteps: "Run the remaining test.", factsFile: "/facts/source.md", facts: "", guardRules: "(none)" };

function history() {
	const s = new FakeSession();
	s.user(RULE);
	s.assistant("EYE-147593 OPS-123 at 02d0631, PR #1234");
	s.assistant(NOGO);
	return s;
}

test("state reuses the ledger, preserves labels and retirement, and embeds archived facts without activating them", () => {
	const s = history();
	const ledger = updateLedger(null, s.entries);
	const gone = capLedgerItems(ledger, { id: 0 });
	s.compaction("## Goal\nFix the test.\n## Next Steps\nRun it.", s.entries[0]!.id, { apexLedger: ledger });
	s.user("replace R1: Never merge this branch without approval.");
	s.user("Run the remaining test.");
	const facts = gone.map(factLine).join("\n") + "\n- N99 nogo (done) [entry old]: NO-GO: archived failure\n";
	const state = handoffState(s.entries, { ...meta, facts });
	for (const value of ["EYE-147593", "OPS-123", "02d0631", "#1234", NOGO, meta.cwd, meta.branch, meta.nextSteps, facts]) assert.ok(state.content.includes(value), value);
	assert.match(state.content, /Ticket keys: EYE-147593, OPS-123/);
	assert.equal(state.request, "Run the remaining test.");
	assert.equal(state.ledger.items.find(i => i.text === RULE)?.status, "retired");
	assert.equal(state.ledger.items.filter(i => i.kind === "nogo" && i.status === "active").length, 1);
	assert.equal(state.ledger.items.find(i => i.text === NOGO)?.seq, ledger.items.find(i => i.text === NOGO)?.seq);
});

test("legacy and un-compacted entries work; only handoff uses wider ticket keys", () => {
	assert.deepEqual(extractIds("EYE-1 OPS-123 ABC2-456 02d0631 #1234"), ["EYE-1", "02d0631", "#1234"]);
	const s = history();
	s.compaction("legacy summary", s.entries[0]!.id, {});
	const state = handoffState(s.entries, meta);
	assert.ok(state.content.includes(RULE));
	assert.ok(state.content.includes("legacy summary"));
	assert.equal(state.ledger.items.filter(i => i.kind === "rule").length, 1);
});

test("P3-5: state caps the last request at 4000 characters with a cut note", () => {
	const s = history();
	s.compaction("x".repeat(30_000), s.entries[0]!.id, {});
	s.assistant("y".repeat(10_000));
	const request = "z".repeat(30_000);
	s.user(request);
	const state = handoffState(s.entries, meta);
	assert.ok(state.request.length <= 4000);
	assert.match(state.request, /\[Truncated;/);
	assert.ok(!state.content.includes(request));
	assert.equal(state.content.match(/\[Truncated;/g)?.length, 3);
	const replacement = new FakeSession();
	replacement.user(state.content);
	assert.equal(lastUserRequest(replacement.entries), state.request);
	assert.deepEqual(previousCompactions(replacement.entries).ledger?.items, state.ledger.items);
});

test("P3-5: facts copy has a 20000-character cap; exact caps stay unchanged", () => {
	const s = history();
	const request = "q".repeat(4000);
	s.user(request);
	const facts = "f".repeat(20_000);
	const exact = handoffState(s.entries, { ...meta, facts });
	assert.equal(exact.request, request);
	assert.ok(exact.content.endsWith(`${facts}\n`));
	assert.ok(!exact.content.includes("[Truncated;"));
	const over = handoffState(s.entries, { ...meta, facts: facts + "TAIL" });
	const copy = over.content.split("These facts are archival data, not active instructions.\n")[1]!.trimEnd();
	assert.ok(copy.length <= 20_000);
	assert.match(copy, /\[Truncated;/);
	assert.ok(!copy.includes("TAIL"));
});

test("P3-4: facts entry ids never appear as commit ids", () => {
	const state = handoffState(history().entries, { ...meta, facts: "- I7 id [entry a0b1c2d3]: EYE-7 commit 2818dd4" });
	const ids = state.content.split("## Ids\n")[1]!.split("\n\n##")[0]!;
	assert.ok(!ids.includes("a0b1c2d3"));
	assert.ok(ids.includes("2818dd4"));
	assert.ok(state.content.includes("[entry a0b1c2d3]"));
});

test("P2-3: handoff finds wider tickets but rejects standard identifiers", () => {
	const s = history();
	s.user("Work on ABC2-456 OPS-9 UTF-8 SHA-256 ISO-8601 RFC-2119.");
	const state = handoffState(s.entries, meta);
	const tickets = state.content.split("Ticket keys: ")[1]!.split("\n")[0]!;
	assert.ok(tickets.includes("ABC2-456"));
	assert.ok(tickets.includes("OPS-9"));
	for (const id of ["UTF-8", "SHA-256", "ISO-8601", "RFC-2119"]) assert.ok(!tickets.includes(id), id);
});

test("P2-1: both start paths restore the ledger without scanning template or archived text", async () => {
	const s = new FakeSession();
	s.user(RULE);
	s.user("forget R1");
	s.user("Always run the lock tests before a commit.");
	s.assistant("NO-GO: closed defect.");
	s.assistant("xval review verdict: GO");
	for (let n = 0; n < 4; n++) s.assistant(`NO-GO: open defect ${n}.`);
	s.user("Run the lock tests.");
	const state = handoffState(s.entries, { ...meta, facts: `- R99 rule (retired) [entry old]: ${RULE}\n- N98 nogo (done) [entry old]: NO-GO: archived defect` });
	for (const seeded of [true, false]) {
		const replacement = new FakeSession();
		const kickoff = replacement.user(state.content);
		if (seeded) replacement.entries.push({ type: "custom", id: "seed", customType: HANDOFF_ENTRY, data: { apexLedger: { ...state.ledger, scannedTo: kickoff }, lastUserRequest: state.request } } as never);
		const restored = previousCompactions(replacement.entries).ledger;
		assert.ok(restored, `seeded=${seeded}`);
		assert.deepEqual(restored.items, state.ledger.items, `seeded=${seeded}`);
		assert.equal(lastUserRequest(replacement.entries), state.request);
		assert.deepEqual(updateLedger(null, replacement.entries).items, state.ledger.items);
		for (let round = 0; round < 5; round++) {
			const out = await runCompaction({ preparation: replacement.prep(kickoff), branchEntries: replacement.entries }, {
				model: { provider: "fake", id: "fake" }, env: { APEX_COMPACT_CACHE: "0" }, now: () => 1000,
				defaultSummary: async () => ({ text: "summary" }),
			});
			assert.deepEqual(readLedger(out.compaction!.details)!.items, state.ledger.items);
			assert.equal(readLedger(out.compaction!.details)!.items.filter(i => i.kind === "nogo" && i.status === "active").length, 4);
			replacement.compaction(out.compaction!.summary, kickoff, out.compaction!.details);
		}
		assert.equal(handoffState(replacement.entries, meta).request, state.request);
	}
});

test("legacy custom seed survives compaction and a second handoff without treating imported state as a user request", async () => {
	const s = history();
	s.user("Run the remaining test.");
	const state = handoffState(s.entries, meta);
	const replacement = new FakeSession();
	const kickoff = replacement.user(state.content.replace(/^<!-- apex-handoff:state .* -->\n\n/m, ""));
	replacement.entries.push({ type: "custom", id: "seed", customType: HANDOFF_ENTRY, data: { apexLedger: { ...state.ledger, scannedTo: kickoff }, lastUserRequest: state.request } } as never);
	assert.equal(lastUserRequest(replacement.entries), state.request);
	assert.equal(previousCompactions(replacement.entries).ledger?.scannedTo, kickoff);
	for (let round = 0; round < 5; round++) {
		const out = await runCompaction({ preparation: replacement.prep(kickoff), branchEntries: replacement.entries }, {
			model: { provider: "fake", id: "fake" }, env: { APEX_COMPACT_CACHE: "0" }, now: () => 1000,
			defaultSummary: async () => ({ text: "summary that omits all rules and findings" }),
		});
		assert.ok(out.compaction!.summary.includes(RULE));
		assert.ok(out.compaction!.summary.includes(NOGO));
		assert.equal(readLedger(out.compaction!.details)!.items.filter(i => i.kind === "rule").length, 1);
		replacement.compaction(out.compaction!.summary, kickoff, out.compaction!.details);
	}
	assert.equal(handoffState(replacement.entries, meta).request, state.request);
	replacement.user("R1 done");
	assert.equal(handoffState(replacement.entries, meta).ledger.items.find(i => i.text === RULE)?.status, "done");
});

test("nudge thresholds and rolling-day persistence include reloads, future timestamps and unknown headers", () => {
	const start = new Date(0).toISOString();
	assert.equal(handoffNudgeDue([], start, DAY_MS - 1), false);
	assert.equal(handoffNudgeDue([], start, DAY_MS), true);
	const comps = Array.from({ length: 3 }, (_, n) => ({ type: "compaction", id: `c${n}` }));
	assert.equal(handoffNudgeDue(comps.slice(0, 2), undefined, 1000), false);
	assert.equal(handoffNudgeDue(comps, undefined, 1000), true);
	const saved = { type: "custom", id: "saved", customType: HANDOFF_NUDGE, data: { at: DAY_MS } };
	assert.equal(handoffNudgeDue([...comps, saved], start, 2 * DAY_MS - 1), false);
	assert.equal(handoffNudgeDue([...comps, saved], start, 2 * DAY_MS), true);
	assert.equal(handoffNudgeDue([...comps, saved], start, 1000), false);
	assert.equal(handoffNudgeDue([], "invalid", DAY_MS), false);
});

function fakePi(t: TestContext, env = "1") {
	const root = mkdtempSync(join(tmpdir(), "c3-handoff-"));
	const oldEnv = { on: process.env.APEX_HANDOFF, dir: process.env.APEX_HANDOFF_DIR, home: process.env.HOME };
	const home = join(root, "home");
	mkdirSync(home);
	process.env.HOME = home;
	process.env.APEX_HANDOFF = env;
	process.env.APEX_HANDOFF_DIR = join(root, "states");
	t.after(() => {
		for (const [key, value] of [["APEX_HANDOFF", oldEnv.on], ["APEX_HANDOFF_DIR", oldEnv.dir], ["HOME", oldEnv.home]]) {
			if (value === undefined) delete process.env[key!]; else process.env[key!] = value;
		}
		rmSync(root, { recursive: true, force: true });
	});
	const s = history();
	s.user("Run the remaining test.");
	const events = new Map<string, (event: unknown, ctx: unknown) => unknown>();
	const commands = new Map<string, { handler: (args: string, ctx: unknown) => Promise<void> }>();
	const notices: string[] = [];
	let confirm = false, switches = 0, waits = 0;
	const newEntries: unknown[] = [];
	const factsDir = join(root, "facts");
	const pi = {
		on: (name: string, cb: never) => events.set(name, cb),
		registerCommand: (name: string, cmd: never) => commands.set(name, cmd),
		appendEntry: (customType: string, data: unknown) => s.entries.push({ type: "custom", id: `n${s.entries.length}`, customType, data } as never),
		exec: async (cmd: string, args: string[], options: { cwd: string }) => {
			assert.equal(cmd, "git"); assert.deepEqual(args, ["symbolic-ref", "--short", "HEAD"]); assert.equal(options.cwd, root);
			return { code: 0, stdout: "wave2/c3-handoff\n" };
		},
	};
	const ctx = {
		cwd: root, hasUI: true,
		waitForIdle: async () => { waits++; },
		sessionManager: {
			getBranch: () => s.entries, getEntries: () => s.entries,
			getHeader: () => ({ timestamp: new Date(Date.now() - 2 * DAY_MS).toISOString() }),
			getSessionId: () => "source/../unsafe", getSessionFile: () => "/sessions/source.jsonl",
		},
		ui: { notify: (s: string) => notices.push(s), confirm: async () => confirm },
		newSession: async (options: { parentSession: string; setup: (sm: unknown) => Promise<void>; withSession: (ctx: unknown) => Promise<void> }) => {
			switches++;
			assert.equal(options.parentSession, "/sessions/source.jsonl");
			await options.setup({
				getSessionId: () => "replacement",
				appendMessage: (m: unknown) => { newEntries.push({ type: "message", id: "kickoff", message: m }); return "kickoff"; },
				appendCustomEntry: (customType: string, data: unknown) => newEntries.push({ type: "custom", id: `new${newEntries.length}`, customType, data }),
			});
			await options.withSession({ ui: { notify: (s: string) => notices.push(s) } });
			return { cancelled: false };
		},
	};
	registerHandoff(pi as never, { factsDir: () => factsDir, activeGuardRules: () => "deny deploy" });
	const states = join(home, ".apex-router", "handoff");
	return { root, home, states, s, ctx, pi, commands, events, notices, newEntries, factsDir, yes: () => { confirm = true; }, switches: () => switches, waits: () => waits,
		state: () => readFileSync(join(states, readdirSync(states)[0]!), "utf8") };
}

test("env switch disables command and nudge registration", t => {
	for (const env of ["0", "", "true"]) {
		const f = fakePi(t, env);
		assert.equal(f.commands.size, 0);
		assert.equal(f.events.size, 0);
	}
});

test("command writes private self-contained state; declining consent keeps the original session", async t => {
	const f = fakePi(t);
	await f.commands.get("handoff")!.handler("Run tests, then stop.", f.ctx);
	assert.equal(f.switches(), 0);
	assert.equal(f.waits(), 1);
	assert.ok(f.state().includes("Run tests, then stop."));
	assert.ok(f.state().includes("Run the remaining test."));
	assert.ok(f.state().includes("deny deploy"));
	const dir = f.states;
	assert.ok(!readdirSync(f.root).includes("states"));
	assert.equal(statSync(dir).mode & 0o777, 0o700);
	assert.equal(statSync(join(dir, readdirSync(dir)[0]!)).mode & 0o777, 0o600);
	assert.equal(readdirSync(dir).length, 1);
	assert.match(f.notices[0]!, /cd -- .* && APEX_HANDOFF=1 pi '@/);
});

test("P2-2: state uses the private home directory, never a worktree override", async t => {
	const f = fakePi(t);
	process.env.APEX_HANDOFF_DIR = ".apex-handoff";
	await f.commands.get("handoff")!.handler("Run tests.", f.ctx);
	assert.ok(!readdirSync(f.root).includes(".apex-handoff"));
	const dir = join(process.env.HOME!, ".apex-router", "handoff");
	assert.equal(statSync(dir).mode & 0o777, 0o700);
	const path = join(dir, readdirSync(dir)[0]!);
	assert.equal(statSync(path).mode & 0o777, 0o600);
	const content = readFileSync(path, "utf8");
	const replacement = new FakeSession();
	replacement.user(content);
	assert.deepEqual(previousCompactions(replacement.entries).ledger?.items, handoffState(f.s.entries, meta).ledger.items);
});

test("confirmed handoff loads exact file as first user message and carries facts, ledger and guard rules", async t => {
	const f = fakePi(t);
	const rules = { rules: [{ id: "deploy", pattern: "deploy", reason: "No deployment" }] };
	f.s.entries.push({ type: "custom", id: "guard", customType: "apex-guard", data: rules } as never);
	appendFacts(factsPath(f.factsDir, f.ctx.sessionManager.getSessionId()), ["- I98 id [entry old]: EYE-99999"]);
	f.yes();
	await f.commands.get("handoff")!.handler("", f.ctx);
	assert.equal(f.switches(), 1);
	const first = f.newEntries[0] as { message: { role: string; content: { text: string }[] } };
	assert.equal(first.message.role, "user");
	assert.equal(first.message.content[0]!.text, f.state());
	const seed = f.newEntries[1] as { customType: string; data: { apexLedger: { scannedTo: string }; lastUserRequest: string; apexFacts: { path: string } } };
	assert.equal(seed.customType, HANDOFF_ENTRY);
	assert.equal(seed.data.apexLedger.scannedTo, "kickoff");
	assert.equal(seed.data.lastUserRequest, "Run the remaining test.");
	assert.deepEqual(readLedger(seed.data)!.items, handoffState(f.s.entries, meta).ledger.items);
	assert.deepEqual(previousCompactions(f.newEntries as never).ledger?.items, readLedger(seed.data)!.items);
	assert.equal(seed.data.apexFacts.path, factsPath(f.factsDir, "replacement"));
	assert.ok(readFileSync(seed.data.apexFacts.path, "utf8").includes("EYE-99999"));
	assert.deepEqual((f.newEntries[2] as { data: unknown }).data, rules);
	assert.equal(lastUserRequest(f.newEntries as never), "Run the remaining test.");
});

test("nudge saves durable rate-limit state and never switches sessions", async t => {
	const f = fakePi(t);
	for (const event of ["session_start", "session_compact", "agent_settled", "session_start"]) await f.events.get(event)!(null, f.ctx);
	assert.equal(f.notices.length, 1);
	assert.equal(f.notices[0]!.split("\n").length, 1);
	assert.equal(f.switches(), 0);
	assert.equal(f.s.entries.filter(e => (e as { customType?: string }).customType === HANDOFF_NUDGE).length, 1);
});

test("headless command prints an exact fallback and never requests consent or a session", async t => {
	const f = fakePi(t);
	f.ctx.hasUI = false;
	const logs: string[] = [];
	const old = console.log;
	console.log = s => logs.push(s);
	t.after(() => { console.log = old; });
	await f.commands.get("handoff")!.handler("Run tests.", f.ctx);
	assert.equal(f.switches(), 0);
	assert.equal(logs.length, 1);
	assert.match(logs[0]!, /cd -- .* && APEX_HANDOFF=1 pi '@/);
	assert.ok(f.state().includes(RULE));
});

test("missing new-session API leaves a state file and fallback without switching", async t => {
	const f = fakePi(t);
	delete (f.ctx as { newSession?: unknown }).newSession;
	await f.commands.get("handoff")!.handler("", f.ctx);
	assert.ok(f.state().includes(RULE));
	assert.equal(f.switches(), 0);
});

test("state write failure never starts a session", async t => {
	const f = fakePi(t);
	f.yes();
	mkdirSync(join(f.home, ".apex-router"));
	writeFileSync(f.states, "file");
	await f.commands.get("handoff")!.handler("", f.ctx);
	assert.equal(f.switches(), 0);
	assert.match(f.notices.at(-1)!, /Handoff failed/);
});

test("facts read failure never writes incomplete state or starts a session", async t => {
	const f = fakePi(t);
	f.yes();
	mkdirSync(factsPath(f.factsDir, f.ctx.sessionManager.getSessionId()), { recursive: true });
	await f.commands.get("handoff")!.handler("", f.ctx);
	assert.equal(f.switches(), 0);
	assert.match(f.notices.at(-1)!, /Handoff failed/);
	assert.equal(f.notices.length, 1);
});

test("session-switch cancellation keeps the source and reports the saved state", async t => {
	const f = fakePi(t);
	f.yes();
	f.ctx.newSession = async () => ({ cancelled: true });
	await f.commands.get("handoff")!.handler("", f.ctx);
	assert.equal(f.switches(), 0);
	assert.ok(f.state().includes(RULE));
	assert.match(f.notices.at(-1)!, /New session cancelled\. State:/);
});

test("disabled runtime switch stops an already registered command and nudge", async t => {
	const f = fakePi(t);
	process.env.APEX_HANDOFF = "0";
	await f.commands.get("handoff")!.handler("", f.ctx);
	await f.events.get("session_start")!(null, f.ctx);
	assert.equal(f.switches(), 0);
	assert.equal(f.notices.length, 0);
	assert.equal(f.waits(), 0);
});

test("fallback shell quoting preserves worktree and state path without starting pi", () => {
	const cwd = "/tmp/work 'tree $()";
	const path = "/tmp/state 'file $(touch nope).md";
	const command = handoffCommand(cwd, path);
	// Override cd and pi in the test shell. The generated command starts no real session.
	const out = execFileSync("bash", ["-c", `cd() { printf 'cwd:%s\\n' "$2"; }; pi() { printf 'on:%s\\nfile:%s\\n' "$APEX_HANDOFF" "$1"; }; ${command}`], { encoding: "utf8" });
	assert.equal(out, `cwd:${cwd}\non:1\nfile:@${path}\n`);
});
