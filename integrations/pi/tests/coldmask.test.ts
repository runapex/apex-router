import assert from "node:assert/strict";
import { mkdtempSync, readdirSync, readFileSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

// all log writes go below a temp HOME, never below the real ~/.apex-router
const HOME = mkdtempSync(join(tmpdir(), "coldmask-home-"));
process.env.HOME = HOME;

import ext from "../apex-coldmask.ts";
import { applyMask, config, hasEntry, isCold, logRow, MASK_ENTRY, maskFromEntries, matchIndexes, select, stubText } from "../lib/coldmask.ts";

const H = 3600_000;
const big = (n = 5000) => "x".repeat(n);
const cfg = config({});

/** Session: `turns` assistant turns; each turn = assistant (tool call) + tool result. */
function session(turns: number, t0: number, opts: { chars?: number; errorAt?: number; imageAt?: number } = {}) {
	const msgs: any[] = [{ role: "user", content: big(), timestamp: t0 }];
	for (let i = 0; i < turns; i++) {
		msgs.push({ role: "assistant", content: [{ type: "text", text: big() }], timestamp: t0 + i * 1000 });
		const content = i === opts.imageAt ? [{ type: "image", data: "a", mimeType: "image/png" }] : [{ type: "text", text: big(opts.chars ?? 5000) }];
		msgs.push({ role: "toolResult", toolCallId: `c${i}`, toolName: "bash", content, isError: i === opts.errorAt, timestamp: t0 + i * 1000 + 1 });
	}
	return msgs;
}

test("config: defaults, env values, off switch", () => {
	assert.deepEqual(cfg, { off: false, gapS: 3600, keepTurns: 10, minChars: 2000 });
	assert.deepEqual(config({ APEX_COLDMASK: "0", APEX_COLDMASK_GAP_S: "60", APEX_COLDMASK_KEEP_TURNS: "3", APEX_COLDMASK_MIN_CHARS: "10" }), { off: true, gapS: 60, keepTurns: 3, minChars: 10 });
	assert.deepEqual(config({ APEX_COLDMASK_GAP_S: "x", APEX_COLDMASK_KEEP_TURNS: "-1", APEX_COLDMASK_MIN_CHARS: "" }), cfg);
});

test("isCold: gap and context size must both be above the limit", () => {
	const now = 10 * H;
	const old = session(12, now - 2 * H);
	assert.equal(isCold(old, 70000, now, cfg), true);
	assert.equal(isCold(old, 50000, now, cfg), false); // small context
	assert.equal(isCold(old, null, now, cfg), false);
	assert.equal(isCold(session(12, now - 30 * 60_000), 70000, now, cfg), false); // warm
	assert.equal(isCold(old, 70000, now, { ...cfg, off: true }), false);
	assert.equal(isCold([{ role: "user", content: "a", timestamp: 0 }], 70000, now, cfg), false); // no assistant
});

test("select: only old, long, ok tool results; last 10 turns are kept", () => {
	const msgs = session(15, 0, { errorAt: 1, imageAt: 2 });
	msgs.push({ role: "custom", customType: "x", content: big(), timestamp: 1 });
	msgs.splice(1, 0, { role: "compactionSummary", summary: big(), timestamp: 0 });
	const items = select(msgs, cfg);
	// turns 0..4 are older than the last 10; turn 1 has an error, turn 2 has an image
	assert.deepEqual(items.map(i => i.id), ["c0", "c3", "c4"]);
	assert.deepEqual(items[0], { id: "c0", tool: "bash", chars: 5000, ts: 1 });
	assert.deepEqual(select(msgs, cfg, [items[0]]).map(i => i.id), ["c3", "c4"]);
	assert.deepEqual(select(session(15, 0, { chars: 2000 }), cfg), []); // not more than 2000
	assert.deepEqual(select(session(10, 0), cfg), []); // only 10 turns
	assert.deepEqual(select(session(11, 0), cfg).map(i => i.id), ["c0"]);
});

test("applyMask: same stub each time, only tool results, unchanged list gives undefined", () => {
	const msgs = session(15, 0, { errorAt: 1 });
	const mask = [{ id: "c0", tool: "bash", chars: 5000, ts: 1 }, { id: "c1", tool: "bash", chars: 5000, ts: 1001 }];
	const a = applyMask(msgs, mask)!;
	const b = applyMask(structuredClone(msgs), mask)!;
	assert.equal(JSON.stringify(a), JSON.stringify(b));
	assert.deepEqual(a[2].content, [{ type: "text", text: stubText("bash", 5000) }]);
	assert.match(a[2].content[0].text, /^\[apex-coldmask\] bash output \(5000 characters\) removed after a long gap; run the command again if you need the output\.$/);
	assert.equal(a[4], msgs[4]); // error flag: unchanged
	assert.equal(msgs[2].content[0].text.length, 5000); // input not changed
	assert.equal(applyMask(msgs, []), undefined);
	assert.equal(applyMask(msgs, [{ id: "zz", tool: "t", chars: 1, ts: 1 }]), undefined);
	assert.equal(applyMask(msgs, [{ id: "c0", tool: "read", chars: 5000, ts: 1 }]), undefined); // other tool name
	assert.equal(applyMask(msgs, [{ id: "c0", tool: "bash", chars: 4999, ts: 1 }]), undefined); // other size
	assert.equal(applyMask(msgs, [{ id: "c0", tool: "bash", chars: 5000 }]), undefined); // no time: no anchor
	assert.equal(applyMask(msgs, [{ id: "c0", tool: "bash", chars: 5000, ts: 7 }]), undefined); // other time
});

test("matchIndexes: a row masks only the first result that matches; a new result with the same id stays", () => {
	const msgs = session(15, 0);
	const late = { ...msgs[2], content: [{ type: "text", text: big() }], timestamp: 99_000 };
	msgs.push(late); // same id c0, same tool, same size, later time
	assert.deepEqual([...matchIndexes(msgs, [{ id: "c0", tool: "bash", chars: 5000 }]).keys()], []); // no ts: no anchor, no mask (xval cneg P1)
	// the old result is gone (compaction) and a new result reuses the id and the size: a row with no ts must not take it
	const reused = [{ role: "toolResult", toolCallId: "c0", toolName: "bash", content: [{ type: "text", text: "N".repeat(5000) }], timestamp: 500_000 }];
	assert.deepEqual([...matchIndexes(reused, [{ id: "c0", tool: "bash", chars: 5000 }]).keys()], []);
	assert.equal(applyMask(reused, [{ id: "c0", tool: "bash", chars: 5000 }]), undefined);
	assert.deepEqual([...matchIndexes(reused, [{ id: "c0", tool: "bash", chars: 5000, ts: 1 }]).keys()], []);
	assert.deepEqual([...matchIndexes(msgs, [{ id: "c0", tool: "bash", chars: 5000, ts: 99_000 }]).keys()], [msgs.length - 1]);
	assert.deepEqual([...matchIndexes(msgs, [{ id: "c0", tool: "bash", chars: 5000, ts: 1 }]).keys()], [2]);
});

test("maskFromEntries: first copy of a row wins; other entries ignored", () => {
	const m = maskFromEntries([
		{ type: "custom", customType: MASK_ENTRY, data: { items: [{ id: "a", tool: "bash", chars: 3000, ts: 1 }, { id: "old", tool: "bash", chars: 3000 }] } },
		{ type: "custom", customType: "other", data: { items: [{ id: "b", tool: "bash", chars: 3000, ts: 2 }] } },
		{ type: "custom", customType: MASK_ENTRY, data: { items: [{ id: "a", tool: "read", chars: 9, ts: 3 }, { id: "c", tool: "read", chars: 4000, ts: 4 }, { bad: 1 }] } },
		{ type: "custom", customType: MASK_ENTRY, data: null },
	]);
	assert.deepEqual(m, [{ id: "a", tool: "bash", chars: 3000, ts: 1 }, { id: "a", tool: "read", chars: 9, ts: 3 }, { id: "c", tool: "read", chars: 4000, ts: 4 }]); // the row with no ts is not used
	const t = maskFromEntries([
		{ type: "custom", customType: MASK_ENTRY, data: { items: [{ id: "a", tool: "bash", chars: 3000, ts: 5 }] } },
		{ type: "custom", customType: MASK_ENTRY, data: { items: [{ id: "a", tool: "bash", chars: 3000, ts: 5 }, { id: "a", tool: "bash", chars: 3000, ts: "x" }] } },
	]);
	assert.deepEqual(t, [{ id: "a", tool: "bash", chars: 3000, ts: 5 }]); // the row with a bad ts is not used
});

test("logRow: counts only", () => {
	const r = logRow(5, [{ id: "a", tool: "bash", chars: 5000 }], 70000);
	assert.deepEqual(Object.keys(r).sort(), ["chars_removed", "masked", "tokens_before", "ts"]);
	assert.equal(r.chars_removed, 5000 - stubText("bash", 5000).length);
});

// ---- extension with a fake pi --------------------------------------------------------------------------------
function fakePi(throwAfterWrite = false, throwBeforeWrite = false) {
	const handlers: Record<string, Function> = {};
	const entries: any[] = [];
	const appendEntry = (customType: string, data: unknown) => {
		if (throwBeforeWrite) throw new Error("disk full");
		entries.push({ type: "custom", customType, data });
		if (throwAfterWrite) throw new Error("entry_appended subscriber failed"); // pi stores first, then notifies
	};
	const pi = { on: (n: string, f: Function) => (handlers[n] = f), appendEntry };
	ext(pi as any);
	return { handlers, entries };
}
const ctxOf = (msgs: any[], entries: any[], tokens: number | null) => ({
	getContextUsage: () => ({ tokens, contextWindow: 200000, percent: null }),
	sessionManager: { buildSessionProjection: () => ({ messages: msgs }), getBranch: () => [...msgs.map(m => ({ type: "message", message: m })), ...entries] },
});

test("extension: cold run masks once, writes one log row; later requests and a reload send the same text", async () => {
	delete process.env.APEX_COLDMASK;
	const msgs = session(15, Date.now() - 2 * H);
	const { handlers, entries } = fakePi();
	await handlers.session_start({}, ctxOf(msgs, entries, 70000));
	await handlers.before_agent_start({}, ctxOf(msgs, entries, 70000));
	assert.equal(entries.length, 1);
	assert.deepEqual(entries[0].data.items.map((i: any) => i.id), ["c0", "c1", "c2", "c3", "c4"]);
	assert.ok(!JSON.stringify(entries[0].data).includes("xxx")); // no text stored
	await handlers.before_agent_start({}, ctxOf(msgs, entries, 70000)); // same run start again: nothing new
	assert.equal(entries.length, 1);
	const r1 = await handlers.context_with_system({ messages: structuredClone(msgs) }, ctxOf(msgs, entries, 70000));
	const r2 = await handlers.context_with_system({ messages: structuredClone(msgs) }, ctxOf(msgs, entries, 70000));
	const again = fakePi(); // new extension instance = restart or /reload; the mask comes from the session entries
	const r3 = await again.handlers.context_with_system({ messages: structuredClone(msgs) }, ctxOf(msgs, entries, 70000));
	assert.equal(JSON.stringify(r1), JSON.stringify(r2));
	assert.equal(JSON.stringify(r1), JSON.stringify(r3));
	assert.equal(r1.messages[2].content[0].text, stubText("bash", 5000));
	assert.equal(r1.messages[24].content[0].text.length, 5000); // last 10 turns unchanged
	const dir = join(HOME, ".apex-router", "pi-coldmask");
	const files = readdirSync(dir);
	assert.equal(files.length, 1);
	assert.match(files[0], /^\d{4}-\d{2}-\d{2}-\d+\.jsonl$/);
	assert.equal(statSync(join(dir, files[0])).mode & 0o777, 0o600);
	const rows = readFileSync(join(dir, files[0]), "utf8").trim().split("\n").map(l => JSON.parse(l));
	assert.equal(rows.length, 1);
	assert.equal(rows[0].masked, 5);
	assert.equal(rows[0].tokens_before, 70000);
	assert.equal(handlers.context, undefined); // only context_with_system: no move of system patches
});

test("extension: warm session after a mask; a new result with an old masked id stays unchanged", async () => {
	const t0 = Date.now() - 3 * H;
	const msgs = session(15, t0);
	const { handlers, entries } = fakePi();
	await handlers.before_agent_start({}, ctxOf(msgs, entries, 70000));
	assert.equal(entries.length, 1);
	// warm: a new call and result with the same id c0 and other text
	const now = Date.now();
	msgs.push({ role: "assistant", content: [{ type: "toolCall", id: "c0", name: "bash", arguments: {} }], timestamp: now });
	msgs.push({ role: "toolResult", toolCallId: "c0", toolName: "bash", content: [{ type: "text", text: "y".repeat(5000) }], isError: false, timestamp: now + 1 });
	await handlers.before_agent_start({}, ctxOf(msgs, entries, 70000)); // warm: no new entry
	assert.equal(entries.length, 1);
	const r = await handlers.context_with_system({ messages: structuredClone(msgs) }, ctxOf(msgs, entries, 70000));
	assert.equal(r.messages[2].content[0].text, stubText("bash", 5000)); // old c0 masked
	assert.deepEqual(r.messages.at(-1), msgs.at(-1)); // new c0 unchanged
});

test("extension: system messages keep their place (leading prompt and a later patch)", async () => {
	const msgs = session(15, Date.now() - 2 * H);
	const { handlers, entries } = fakePi();
	await handlers.before_agent_start({}, ctxOf(msgs, entries, 70000));
	const head = { role: "system", content: "", sections: { preamble: "p" }, timestamp: 0 };
	const patch = { role: "system", content: "", sections: { skills: "s" }, toolsRemoved: [{ name: "write" }], timestamp: 5 };
	const full = [head, ...msgs.slice(0, 8), patch, ...msgs.slice(8)];
	const r = await handlers.context_with_system({ messages: structuredClone(full) }, ctxOf(msgs, entries, 70000));
	assert.equal(r.messages.length, full.length);
	assert.deepEqual(r.messages[0], head);
	assert.deepEqual(r.messages[9], patch);
	assert.deepEqual(r.messages.map((m: any) => m.role), full.map(m => m.role));
	assert.equal(r.messages[2 + 1].content[0].text, stubText("bash", 5000)); // c0 after the head
});

test("extension: appendEntry error after the write = mask stored and logged; error before = no mask", async () => {
	const dir = join(HOME, ".apex-router", "pi-coldmask");
	const rowsNow = () => readdirSync(dir).flatMap(f => readFileSync(join(dir, f), "utf8").trim().split("\n"));
	const n0 = rowsNow().length;
	const msgs = session(15, Date.now() - 2 * H);
	const a = fakePi(true);
	assert.equal(await a.handlers.before_agent_start({}, ctxOf(msgs, a.entries, 70000)), undefined);
	assert.equal(a.entries.length, 1);
	assert.equal(rowsNow().length, n0 + 1); // log row written
	assert.ok(hasEntry(a.entries, a.entries[0].data.items));
	const r = await a.handlers.context_with_system({ messages: structuredClone(msgs) }, ctxOf(msgs, a.entries, 70000));
	assert.equal(r.messages[2].content[0].text, stubText("bash", 5000));
	const b = fakePi(false, true);
	assert.equal(await b.handlers.before_agent_start({}, ctxOf(msgs, b.entries, 70000)), undefined);
	assert.equal(b.entries.length, 0);
	assert.equal(rowsNow().length, n0 + 1); // no row for a mask that is not stored
});

test("extension: warm session, small context and off switch do nothing", async () => {
	const warm = session(15, Date.now() - 10 * 60_000);
	const cold = session(15, Date.now() - 2 * H);
	for (const [msgs, tokens, off] of [[warm, 70000, false], [cold, 50000, false], [cold, 70000, true]] as const) {
		if (off) process.env.APEX_COLDMASK = "0";
		const { handlers, entries } = fakePi();
		await handlers.before_agent_start({}, ctxOf(msgs as any[], entries, tokens));
		assert.equal(entries.length, 0);
		delete process.env.APEX_COLDMASK;
	}
});

test("extension: a failure never throws and leaves the context unchanged", async () => {
	const { handlers, entries } = fakePi();
	const bad = { getContextUsage: () => { throw new Error("x"); }, sessionManager: { getBranch: () => { throw new Error("y"); } } };
	assert.equal(await handlers.before_agent_start({}, bad), undefined);
	assert.equal(entries.length, 0);
	assert.equal(await handlers.context_with_system({ messages: session(15, 0) }, bad), undefined);
});
