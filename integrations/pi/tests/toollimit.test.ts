// node --test integrations/pi/tests/*.test.ts — tool output limit (lib/toollimit.ts, apex-toollimit.ts) and the tool arm.
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, statSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

// The extension reads homedir() at import: point HOME to a temp folder first (never the real ~/.apex-router).
const HOME = mkdtempSync(join(tmpdir(), "apextl-home-"));
process.env.HOME = HOME;

import { childEnv, JobManager, type Meta, type Spec } from "../lib/agents.ts";
import { DEFAULT_ROUTE_TABLE, P_TOOL_LIMIT, pickToolArm, TOOL_LIMIT_AT, toolNote, type ToolInput } from "../lib/routearm.ts";
import {
	contentText, countLines, headCut, LINE_SNAP, limitResult, limitText, parseToolLimit, pruneToolOut, tailCut, TOOL_LIMIT_ENV, toolOutDir, writeFull,
} from "../lib/toollimit.ts";

const FAKE = join(dirname(fileURLToPath(import.meta.url)), "fixtures", "fake-pi.mjs");
const tmp = (p: string) => mkdtempSync(join(tmpdir(), p));
const lines = (n: number, w = 50) => Array.from({ length: n }, (_, i) => `${String(i + 1).padStart(5, "0")} ${"x".repeat(w)}`).join("\n") + "\n";

// ------------------------------------------------------------------ parse

test("parseToolLimit: a whole number of 2000 or more; each other value is off", () => {
	assert.equal(parseToolLimit("2000"), 2000);
	assert.equal(parseToolLimit("8000"), 8000);
	assert.equal(parseToolLimit(" 9000 "), 9000);
	for (const bad of [undefined, "", "1999", "0", "-8000", "8000.5", "8e3", "abc", "8000x", "99999999999", 8000 as never]) {
		assert.equal(parseToolLimit(bad), undefined, String(bad));
	}
});

// ------------------------------------------------------------------ cuts

test("headCut and tailCut: cut at a line end within 200 characters; never pass 40 % of N", () => {
	const t = lines(500); // 57 characters per line
	const h = headCut(t, 3200);
	assert.ok(h <= 3200 && 3200 - h <= LINE_SNAP && t[h - 1] === "\n", String(h));
	const s = tailCut(t, 3200);
	assert.ok(t.length - s <= 3200 && s - (t.length - 3200) <= LINE_SNAP && t[s - 1] === "\n", String(s));
});

test("headCut and tailCut: no line end near the cut point gives the exact cut", () => {
	const t = "a".repeat(1000) + "\n" + "b".repeat(20000);
	assert.equal(headCut(t, 8000), 8000);
	assert.equal(tailCut(t, 8000), t.length - 8000);
});

test("headCut and tailCut: never inside a surrogate pair", () => {
	const t = "😀".repeat(10000); // each one is 2 UTF-16 units
	const h = headCut(t, 3201);
	assert.equal(h, 3200);
	const s = tailCut(t, 3201);
	assert.equal(s % 2, 0);
	assert.ok(t.length - s <= 3201);
	const out = limitText(t, 8001, "/x/f.txt")!;
	assert.equal(out.isWellFormed(), true);
});

test("countLines", () => {
	assert.equal(countLines(""), 0);
	assert.equal(countLines("a"), 1);
	assert.equal(countLines("a\n"), 1);
	assert.equal(countLines("a\nb"), 2);
	assert.equal(countLines("\n\n"), 2);
});

test("limitText: head, one marker line, tail; null at or below the limit", () => {
	assert.equal(limitText("x".repeat(8000), 8000, "/p"), null);
	const t = lines(1000);
	const out = limitText(t, 8000, "/jobs/j1/tool-out/f.txt")!;
	assert.ok(out.length < 8000, String(out.length));
	assert.ok(out.startsWith("00001 "));
	assert.ok(out.endsWith("01000 " + "x".repeat(50) + "\n"));
	const marker = out.split("\n").filter(l => l.startsWith("[apex-toollimit:"));
	assert.equal(marker.length, 1);
	assert.match(marker[0]!, /^\[apex-toollimit: output cut\. Total 57,000 characters, 1,000 lines\. Shown: lines 1-\d+ and \d+-1000\. Full text: \/jobs\/j1\/tool-out\/f\.txt \. Read a part with the read tool \(offset, limit\) or with grep\.\]$/);
	// the shown line numbers are correct
	const [, a, b] = /lines 1-(\d+) and (\d+)-1000/.exec(marker[0]!)!;
	const body = out.split("\n");
	assert.ok(body[Number(a) - 1]!.startsWith(String(Number(a)).padStart(5, "0")));
	const idx = body.indexOf(marker[0]!);
	assert.ok(body[idx + 1]!.startsWith(String(Number(b)).padStart(5, "0")));
});

// ------------------------------------------------------------------ result

test("limitResult: only bash, only above the limit; content text joined; other parts kept", () => {
	const d = tmp("apextl-");
	const big = lines(400);
	assert.equal(limitResult({ toolName: "read", content: [{ type: "text", text: big }] }, 2000, d, 1), null);
	assert.equal(limitResult({ toolName: "bash", content: [{ type: "text", text: big }] }, undefined, d, 1), null);
	assert.equal(limitResult({ toolName: "bash", content: [{ type: "text", text: big }] }, 1999, d, 1), null);
	assert.equal(limitResult({ toolName: "bash", content: [{ type: "text", text: "x".repeat(2000) }] }, 2000, d, 1), null);
	assert.equal(limitResult({ toolName: "bash", content: [{ type: "image", data: "x".repeat(9000) }] }, 2000, d, 1), null);
	assert.equal(readdirSync(d).length, 0);
	const img = { type: "image", data: "AAAA", mimeType: "image/png" };
	const r = limitResult({ toolName: "bash", toolCallId: "call/1 x", content: [{ type: "text", text: big }, img] }, 2000, d, 7)!;
	assert.equal(r.before, big.length);
	assert.equal(r.after, (r.content[0]!.text as string).length);
	assert.deepEqual(r.content[1], img);
	const files = readdirSync(d);
	assert.equal(files.length, 1);
	assert.match(files[0]!, /^7-\d+-\d+-call_1_x\.txt$/);
	assert.equal(readFileSync(join(d, files[0]!), "utf8"), big);
	assert.equal(statSync(join(d, files[0]!)).mode & 0o777, 0o600);
	assert.equal(statSync(d).mode & 0o777, 0o700);
	assert.equal(contentText([{ type: "text", text: "a" }, { type: "text", text: "b" }]), "a\nb");
	assert.equal(contentText("x"), null);
});

test("limitResult: a write failure keeps the result; bad input never throws", () => {
	const f = join(tmp("apextl-"), "file");
	writeFileSync(f, "x");
	const big = [{ type: "text", text: lines(400) }];
	assert.equal(limitResult({ toolName: "bash", content: big }, 2000, join(f, "sub"), 1), null); // a file in the path
	assert.equal(limitResult({ toolName: "bash", content: big }, 2000, "/x", 1, () => null), null);
	assert.equal(limitResult({ toolName: "bash", content: big }, 2000, "/x", 1, () => { throw new Error("boom"); }), null);
	assert.equal(writeFull(join(f, "sub"), "t", 1, "c"), null);
	for (const ev of [null, undefined, {}, { toolName: "bash" }, { toolName: "bash", content: null }, { toolName: "bash", content: [null, 1] }]) {
		assert.equal(limitResult(ev as never, 2000, "/x", 1), null);
	}
});

test("toolOutDir: one root for all, the session folder (a job too: the path must hold after the job folder moves)", () => {
	assert.equal(toolOutDir("/root", "apexjob-20261223185654-ml2l"), "/root/apexjob-20261223185654-ml2l");
	assert.equal(toolOutDir("/root", "abc-1"), "/root/abc-1");
	assert.equal(toolOutDir("/root", "../../etc"), "/root/.._.._etc");
	assert.equal(toolOutDir("/root", ".."), "/root/no-session");
	assert.equal(toolOutDir("/root", undefined), "/root/no-session");
});

test("pruneToolOut: deletes files older than 14 days and empty old session folders", () => {
	const root = tmp("apextl-root-");
	const now = Date.now();
	const old = (now - 15 * 86_400_000) / 1000;
	mkdirSync(join(root, "s1"));
	mkdirSync(join(root, "s2"));
	writeFileSync(join(root, "s1", "old.txt"), "o");
	writeFileSync(join(root, "s1", "new.txt"), "n");
	writeFileSync(join(root, "s2", "old.txt"), "o");
	utimesSync(join(root, "s1", "old.txt"), old, old);
	utimesSync(join(root, "s2", "old.txt"), old, old);
	utimesSync(join(root, "s2"), old, old);
	pruneToolOut(root, now);
	assert.deepEqual(readdirSync(join(root, "s1")), ["new.txt"]);
	// s2 got a new mtime when its file went; the next run (after 14 days) removes the empty folder
	pruneToolOut(root, now + 15 * 86_400_000);
	assert.deepEqual(readdirSync(root), []);
	pruneToolOut(join(root, "missing"), now); // no throw
});

// ------------------------------------------------------------------ extension (fake pi, HOME in a temp folder)

type Handler = (ev: unknown, ctx: unknown) => Promise<unknown>;
async function loadExt(): Promise<Record<string, Handler>> {
	const h: Record<string, Handler> = {};
	const mod = await import("../apex-toollimit.ts");
	mod.default({ on: (name: string, fn: Handler) => { h[name] = fn; } } as never);
	return h;
}

test("extension: off without APEX_TOOL_LIMIT; on, it cuts, keeps isError and details, logs counts only", async () => {
	const h = await loadExt();
	const saved = { ...process.env };
	try {
		delete process.env.APEX_AGENT_JOB;
		delete process.env.APEX_AGENT_JOB_DIR;
		const ctx = { sessionManager: { getSessionId: () => "sess-1" } };
		const big = lines(400);
		const ev = { type: "tool_result", toolName: "bash", toolCallId: "c1", input: {}, content: [{ type: "text", text: big }], details: { x: 1 }, isError: true };
		delete process.env[TOOL_LIMIT_ENV];
		assert.equal(await h.tool_result!(ev, ctx), undefined);
		process.env[TOOL_LIMIT_ENV] = "1500";
		assert.equal(await h.tool_result!(ev, ctx), undefined);
		process.env[TOOL_LIMIT_ENV] = "8000";
		const small = { ...ev, content: [{ type: "text", text: "x".repeat(8000) }] };
		assert.equal(await h.tool_result!(small, ctx), undefined);
		assert.equal(await h.tool_result!({ ...ev, toolName: "read" }, ctx), undefined);
		const r = (await h.tool_result!(ev, ctx)) as Record<string, unknown>;
		assert.deepEqual(Object.keys(r), ["content"]); // no isError, no details
		const text = (r.content as { text: string }[])[0]!.text;
		assert.ok(text.length < 8000 && text.includes("[apex-toollimit:"));
		const dir = join(HOME, ".apex-router", "pi-toolout", "sess-1");
		assert.equal(readdirSync(dir).length, 1);
		// structuredContent stays when the event has one
		const r2 = (await h.tool_result!({ ...ev, structuredContent: { a: 1 } }, ctx)) as Record<string, unknown>;
		assert.deepEqual(r2.structuredContent, { a: 1 });
		// the log: counts only
		const logDir = join(HOME, ".apex-router", "pi-toollimit");
		const logs = readdirSync(logDir);
		assert.equal(logs.length, 1);
		assert.match(logs[0]!, /^\d{4}-\d{2}-\d{2}-\d+\.jsonl$/);
		assert.equal(statSync(join(logDir, logs[0]!)).mode & 0o777, 0o600);
		const rows = readFileSync(join(logDir, logs[0]!), "utf8").trim().split("\n").map(l => JSON.parse(l));
		assert.equal(rows.length, 2);
		for (const row of rows) {
			assert.deepEqual(Object.keys(row).sort(), ["chars_after", "chars_before", "ts"]);
			assert.equal(row.chars_before, big.length);
		}
		// a job: the full text goes to the session folder too, not below the job folder (xval wpdy P2)
		const jd = join(tmp("apextl-jobs-"), "j9");
		mkdirSync(jd);
		process.env.APEX_AGENT_JOB = "j9";
		process.env.APEX_AGENT_JOB_DIR = jd;
		const jobCtx = { sessionManager: { getSessionId: () => "apexjob-j9" } };
		const rj = (await h.tool_result!(ev, jobCtx)) as Record<string, unknown>;
		const jobOut = join(HOME, ".apex-router", "pi-toolout", "apexjob-j9");
		assert.equal(readdirSync(jobOut).length, 1);
		assert.ok((rj.content as { text: string }[])[0]!.text.includes(jobOut));
		assert.deepEqual(readdirSync(jd), []);
		// a bad ctx and a write failure never throw and keep the result
		writeFileSync(join(HOME, ".apex-router", "pi-toolout", "sess-file"), "x"); // a file where the folder must be
		assert.equal(await h.tool_result!(ev, { sessionManager: { getSessionId: () => "sess-file" } }), undefined);
		assert.equal(await h.tool_result!(null, null), undefined);
		// session_start prunes and never throws
		await h.session_start!({}, ctx);
		assert.ok(existsSync(dir));
	} finally {
		for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
		Object.assign(process.env, saved);
	}
});

// ------------------------------------------------------------------ tool arm

const tin = (over: Partial<ToolInput> = {}): ToolInput => ({ agent: "worker", kind: "pi", random: 0, env: {}, ...over });

test("pickToolArm: a pi worker gets tool-limit below worker_tool_limit, else tool-keep; others none", () => {
	assert.equal(DEFAULT_ROUTE_TABLE.worker_tool_limit, P_TOOL_LIMIT);
	assert.equal(P_TOOL_LIMIT, 0.5);
	assert.deepEqual(pickToolArm(tin({ random: 0.4999999 })), { arm: "tool-limit", toolLimit: TOOL_LIMIT_AT });
	assert.equal(TOOL_LIMIT_AT, 8000);
	assert.deepEqual(pickToolArm(tin({ random: 0.5 })), { arm: "tool-keep" });
	for (const agent of ["scout", "reviewer", "coordinator"]) assert.deepEqual(pickToolArm(tin({ agent })), { arm: "none" }, agent);
	assert.deepEqual(pickToolArm(tin({ kind: "xval" })), { arm: "none" });
	assert.deepEqual(pickToolArm(tin({ env: { APEX_ROUTE_AB: "0" } })), { arm: "none" });
	assert.equal(pickToolArm(tin({ random: 0 }), { worker_tool_limit: 0 }).arm, "tool-keep");
	assert.equal(pickToolArm(tin({ random: 0.9999999 }), { worker_tool_limit: 1 }).arm, "tool-limit");
	for (const random of [1, -0.1, Number.NaN, "0.2" as never]) assert.deepEqual(pickToolArm(tin({ random })), { arm: "error" }, String(random));
	assert.deepEqual(pickToolArm(null as never), { arm: "error" });
});

test("toolNote: one line only for tool-limit", () => {
	assert.match(toolNote({ arm: "tool-limit", toolLimit: 8000 }), /^tool arm tool-limit: bash results above 8000 characters .*\(A\/B test; APEX_ROUTE_AB=0 to stop\)$/);
	for (const arm of ["tool-keep", "none", "error"]) assert.equal(toolNote({ arm }), "", arm);
	assert.equal(toolNote(null as never), "");
});

test("childEnv: APEX_TOOL_LIMIT only from the child's own arm; never inherited", () => {
	assert.equal(childEnv({}, "j", undefined, "/x/j", undefined, undefined, 8000)[TOOL_LIMIT_ENV], "8000");
	assert.equal(TOOL_LIMIT_ENV in childEnv({ [TOOL_LIMIT_ENV]: "8000" }, "j", undefined, "/x/j"), false); // arm child or user value
	for (const bad of [0, 1999, 8000.5, Number.NaN]) assert.equal(TOOL_LIMIT_ENV in childEnv({ [TOOL_LIMIT_ENV]: "9000" }, "j", undefined, "/x/j", undefined, undefined, bad), false, String(bad));
});

function mgr() {
	const root = tmp("apextoolm-");
	const m = new JobManager({ root, argv: (spec: Spec) => [process.execPath, FAKE, spec.task], pressure: () => "GREEN", tickMs: 100, graceMs: 1000 });
	return { m, root };
}
const meta = (root: string, id: string) => JSON.parse(readFileSync(join(root, id, "meta.json"), "utf8")) as Meta;

test("manager: a tool-limit job gets APEX_TOOL_LIMIT=8000; others get none, also when the parent has one", async () => {
	const old = process.env[TOOL_LIMIT_ENV];
	process.env[TOOL_LIMIT_ENV] = "3000"; // the user set it in the main session
	try {
		const { m, root } = mgr();
		const arms = ["tool-limit", "tool-keep", "none", "error", undefined];
		const ids = arms.map(tool_arm => m.spawn({ task: "tool-env", agent: "worker", ...(tool_arm ? { tool_arm } : {}) }).id);
		await m.wait(ids, 10_000);
		m.stop();
		assert.deepEqual(ids.map(id => readFileSync(join(root, id, "tool_env.txt"), "utf8")), ["8000", "-", "-", "-", "-"]);
		assert.deepEqual(ids.map(id => meta(root, id).tool_arm), arms);
	} finally {
		if (old === undefined) delete process.env[TOOL_LIMIT_ENV];
		else process.env[TOOL_LIMIT_ENV] = old;
	}
});
