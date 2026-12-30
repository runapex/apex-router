// node --test integrations/pi/tests/*.test.ts — C1 typed ledger cap + session facts file, C4 five compaction
// rounds with a summary model that drops every item, C2 cold-start decision. Fake sessions only.
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import {
	capLedgerItems, coldCompactDue, coldConfig, DEFAULT_PROTECTED_TOKENS, emptyLedger, factLine, gate, isProtected, itemTokens,
	label, lastAssistantTs, ledgerTokens, PINNED_MARKER, protectedOverflow, readLedger, type Item,
} from "../lib/compact.ts";
import { appendFacts, factsPath } from "../lib/compactfacts.ts";
import { coldActive, coldStart, runCompaction, type Deps, type ModelRef } from "../lib/compactrun.ts";
import { FakeSession } from "./fixtures/fakesession.ts";

const SESSION: ModelRef = { provider: "anthropic", id: "opus", contextWindow: 200_000 };

// ---- C1 typed cap ---------------------------------------------------------------------------------------------
function ledgerOf(spec: [Item["kind"], Item["status"], string][]) {
	const l = emptyLedger();
	for (const [kind, status, text] of spec) l.items.push({ key: `${kind}:${text}`, kind, seq: l.nextSeq++, text, source: "x", scope: "session", status });
	return l;
}

test("C1 cap: active rules and open NO-GO never drop, also far over the whole cap", () => {
	const rules = Array.from({ length: 40 }, (_, k) => ["rule", "active", `never touch box devtest${k} ${"x".repeat(400)}`] as [Item["kind"], Item["status"], string]);
	const nogo = Array.from({ length: 20 }, (_, k) => ["nogo", "active", `NO-GO finding ${k} ${"y".repeat(200)}`] as [Item["kind"], Item["status"], string]);
	const l = ledgerOf([...rules, ...nogo, ["error", "active", "boom"], ["id", "active", "EYE-1"], ["nogo", "done", "NO-GO old"]]);
	const before = l.items.filter(isProtected).length;
	const gone = capLedgerItems(l, { total: 3000 });
	assert.ok(ledgerTokens(l) > 3000, "protected items alone are over the cap");
	assert.equal(l.items.filter(isProtected).length, before);
	assert.deepEqual(gone.map(i => i.text).sort(), ["EYE-1", "NO-GO old"]);
});

test("C1 cap: each class has its own budget; closed drops retired before done; oldest first", () => {
	const ids = Array.from({ length: 200 }, (_, k) => ["id", "active", `EYE-${10_000 + k}`] as [Item["kind"], Item["status"], string]);
	const l = ledgerOf([["rule", "retired", "r".repeat(300)], ["rule", "done", "d".repeat(300)], ["nogo", "done", "NO-GO closed"], ...ids, ["rule", "active", "always run the gate"]]);
	const gone = capLedgerItems(l, { total: 100_000, id: 500, closed: 120 });
	const sum = (k: (i: Item) => boolean) => l.items.filter(k).reduce((s, i) => s + itemTokens(i), 0);
	assert.ok(sum(i => i.kind === "id") <= 500, "ids are under the id budget");
	assert.ok(sum(i => i.status !== "active") <= 120, "closed items are under the closed budget");
	assert.equal(gone[0]!.status, "retired", "retired drops first");
	assert.ok(l.items.some(i => i.text === "EYE-10199") && !l.items.some(i => i.text === "EYE-10000"), "the oldest ids drop");
	assert.ok(l.items.some(i => i.text === "always run the gate"));
	// the whole cap then takes closed items, then ids; budgets of 0 move all of a class out
	const l2 = ledgerOf([["nogo", "done", "NO-GO a"], ["id", "active", "EYE-2"], ["rule", "active", "never push"]]);
	assert.equal(capLedgerItems(l2, { id: 0, closed: 0 }).length, 2);
	assert.deepEqual(l2.items.map(i => i.text), ["never push"]);
});

test("C1 facts file: path is safe, lines dedupe, mode 0600, header once", () => {
	const dir = mkdtempSync(join(tmpdir(), "apex-facts-"));
	try {
		const p = factsPath(join(dir, "sub"), "../a b/c");
		assert.ok(p.startsWith(join(dir, "sub")) && !p.slice(dir.length).includes(".."), p);
		const it: Item = { key: "id:x", kind: "id", seq: 7, text: "EYE-42\nmore", source: "a01", scope: "session", status: "active" };
		assert.equal(factLine(it), "- I7 id [entry a01]: EYE-42 more");
		assert.equal(appendFacts(p, [factLine(it), "- N2 nogo (done) [entry t1]: NO-GO x"]), 2);
		assert.equal(appendFacts(p, [factLine(it)]), 0);
		const txt = readFileSync(p, "utf8");
		assert.equal(txt.match(/# apex-compact session facts/g)!.length, 1);
		assert.equal(txt.match(/EYE-42 more/g)!.length, 1);
		assert.equal(statSync(p).mode & 0o777, 0o600);
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});

// ---- C4 five rounds -------------------------------------------------------------------------------------------
/** Lines of one pinned section ("### <title>") of a summary. */
function section(summary: string, title: string): string[] {
	const k = summary.indexOf(`### ${title}`);
	if (k < 0) return [];
	const rest = summary.slice(k).split("\n").slice(1);
	const end = rest.findIndex(x => x.startsWith("### ") || x === "");
	return (end < 0 ? rest : rest.slice(0, end)).filter(x => x.startsWith("- "));
}
const pinnedRules = (s: string) => section(s, "User rules").map(x => /: "([\s\S]*)"$/.exec(x)![1]!);
const pinnedNogo = (s: string) => section(s, "Open NO-GO findings").map(x => x.replace(/^- N\d+ \[[^\]]*\] /, ""));

test("C4: 5 compaction rounds, the summary drops all items; rule and open NO-GO recall stay exact (1.0)", async () => {
	const dir = mkdtempSync(join(tmpdir(), "apex-facts-"));
	try {
		const s = new FakeSession();
		const factsFile = factsPath(dir, "sess-1");
		const deps: Deps = {
			model: SESSION, env: {}, now: () => 1_000_000,
			// the summary model loses every rule, NO-GO, id and error
			defaultSummary: async () => ({ text: "## Goal\nContinue the work.\n\n## Next Steps\n1. Go on.", usage: { input: 10, output: 5 } }),
			saveFacts: lines => ({ path: factsFile, added: appendFacts(factsFile, lines) }),
		};
		// Old ledger format (before C1, no apexFacts) as round 0: it must stay readable and carried.
		const r0 = "must not delete the staging database";
		s.user(r0);
		const oldLedger = { v: 1, nextSeq: 2, scannedTo: s.entries.at(-1)!.id, items: [{ key: `rule:${r0}`, kind: "rule", seq: 1, text: r0, source: s.entries.at(-1)!.id, scope: "session", status: "active" }] };
		s.compaction("old summary", s.user("ok go"), { readFiles: [], modifiedFiles: [], apexLedger: oldLedger, apexPath: "budget" });

		const expectRules = new Set([r0]);
		const expectNogo = new Set<string>();
		const allIds: string[] = [];
		let prevSummary = "old summary";
		let maxProtected = 0;
		for (let round = 1; round <= 5; round++) {
			for (let k = 0; k < 6; k++) {
				const r = `never run the migration on box devtest${round}${k} without a backup; ${"keep the audit trail complete and the change window short ".repeat(8)}`.trim();
				s.user(r);
				expectRules.add(r);
			}
			for (let k = 0; k < 3; k++) {
				const n = `xval verdict: NO-GO P1 round ${round} finding ${k}: missing regression test`;
				s.tool("bash", { command: `xval ${round}.${k}` }, `${n}\nother text`, false);
				expectNogo.add(n);
			}
			for (let k = 0; k < 40; k++) {
				const id = `EYE-${round * 1000 + k}`;
				const sha = (0xabc0000 + round * 100 + k).toString(16);
				s.assistant(`commit ${sha} for ${id}`);
				allIds.push(id, sha);
			}
			if (round === 3) {
				s.assistant("review result: GO");   // closes all open NO-GO
				expectNogo.clear();
				for (let k = 0; k < 2; k++) {
					const n = `xval verdict: NO-GO P2 round 3b finding ${k}: flaky test`;
					s.tool("bash", { command: "xval 3b" }, n, false);
					expectNogo.add(n);
				}
			}
			if (round === 4) {
				// retire one rule by its label (taken from the stored ledger)
				const l = readLedger(s.entries.filter(e => e.type === "compaction").at(-1)!.details)!;
				const target = l.items.find(i => i.kind === "rule" && i.text.includes("devtest10"))!;
				s.user(`forget ${label(target)}`);
				expectRules.delete(target.text);
			}
			const keep = s.user(`now step ${round}`);
			s.assistant("ok");
			const out = await runCompaction({ preparation: s.prep(keep, prevSummary), branchEntries: s.entries, reason: "threshold" }, deps);
			assert.equal(out.row.path, "budget", `round ${round}`);
			const c = out.compaction!;
			const sum = c.summary;
			// exact rule recall: the pinned rules are exactly the active rules, verbatim
			const pr = pinnedRules(sum);
			assert.equal(pr.filter(x => expectRules.has(x)).length / expectRules.size, 1, `rule recall round ${round}`);
			assert.deepEqual(new Set(pr), expectRules, `no ended rule is pinned, round ${round}`);
			// exact open NO-GO recall
			const pn = pinnedNogo(sum);
			assert.deepEqual(new Set(pn), expectNogo, `open NO-GO round ${round}`);
			assert.equal(c.details.apexPath, "budget");
			assert.equal((out.row.ledger_dropped_by as Record<string, number>).rule, round === 4 ? 1 : 0, `only the retired rule drops, round ${round}`);
			maxProtected = Math.max(maxProtected, out.row.ledger_protected_tokens as number);
			// facts file: the path and a lookup line are in the summary once ids overflow
			if (round >= 2) {
				assert.ok(sum.includes(`### Session facts file`) && sum.includes(factsFile), `facts path, round ${round}`);
				assert.ok(sum.includes(`grep -n -i -F '<text>' ${factsFile}`), `lookup line, round ${round}`);
				assert.deepEqual((c.details as { apexFacts?: { path: string } }).apexFacts?.path, factsFile);
			}
			s.compaction(sum, c.firstKeptEntryId, c.details);
			prevSummary = sum;
		}
		assert.ok(maxProtected > 3000, `protected items (${maxProtected} tokens) are over the old single cap of 3000`);
		// every id is in the last summary or in the facts file: no id is lost
		const facts = readFileSync(factsFile, "utf8");
		const last = prevSummary;
		const lost = allIds.filter(id => !last.includes(id) && !facts.includes(id));
		assert.deepEqual(lost, []);
		// the closed NO-GO findings of round 1-3 moved to the facts file (status done)
		assert.match(facts, /nogo \(done\) \[entry t\d+\]: xval verdict: NO-GO P1 round 1 finding 0/);
		assert.match(facts, /rule \(retired\) \[entry u\d+\]: never run the migration on box devtest10 /);
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});

test("C1: no facts file when saveFacts is absent or fails; the compaction still works", async () => {
	const s = new FakeSession();
	s.user("never push to main");
	for (let k = 0; k < 300; k++) s.assistant(`EYE-${k + 100}`);
	const keep = s.user("go");
	const base: Deps = { model: SESSION, env: {}, now: () => 1, defaultSummary: async () => ({ text: "## Goal\nx" }) };
	const a = await runCompaction({ preparation: s.prep(keep), branchEntries: s.entries }, base);
	assert.ok(!a.compaction!.summary.includes("Session facts file") && !("apexFacts" in a.compaction!.details));
	const b = await runCompaction({ preparation: s.prep(keep), branchEntries: s.entries }, { ...base, saveFacts: () => { throw new Error("EACCES"); } });
	assert.equal(b.row.facts_error, true);
	assert.ok(b.compaction!.summary.includes("never push to main"));
	const c = await runCompaction({ preparation: s.prep(keep), branchEntries: s.entries }, { ...base, env: { APEX_COMPACT_FACTS: "0" }, saveFacts: () => assert.fail("off") });
	assert.ok(c.compaction);
});

// ---- C2 cold start ------------------------------------------------------------------------------------------------
test("C2 cold start: off by default; due only when idle, gap above 3600 s and a large context", () => {
	assert.equal(coldConfig({}).on, false);
	assert.equal(coldConfig({ APEX_COMPACT_COLD: "1", APEX_COMPACT: "0" }).on, false);
	const cfg = coldConfig({ APEX_COMPACT_COLD: "1" });
	assert.deepEqual(cfg, { on: true, gapS: 3600, minTokens: 100_000 });
	const now = 10_000_000;
	const base = { idle: true, streaming: false, lastAssistantAt: now - 3601_000, tokens: 150_000, now };
	assert.equal(coldCompactDue(cfg, base), true);
	assert.equal(coldCompactDue(coldConfig({}), base), false);
	assert.equal(coldCompactDue(cfg, { ...base, lastAssistantAt: now - 3600_000 }), false);
	assert.equal(coldCompactDue(cfg, { ...base, idle: false }), false);
	assert.equal(coldCompactDue(cfg, { ...base, streaming: true }), false);
	assert.equal(coldCompactDue(cfg, { ...base, tokens: 90_000 }), false);
	assert.equal(coldCompactDue(cfg, { ...base, tokens: null }), false);
	assert.equal(coldCompactDue(cfg, { ...base, lastAssistantAt: undefined }), false);
	assert.equal(lastAssistantTs([{ role: "assistant", timestamp: 5 }, { role: "user", timestamp: 9 }, { role: "toolResult", timestamp: 8 }]), 5);
	assert.equal(coldCompactDue(coldConfig({ APEX_COMPACT_COLD: "1", APEX_COMPACT_COLD_GAP_S: "60", APEX_COMPACT_COLD_MIN_TOKENS: "1000" }), { ...base, lastAssistantAt: now - 61_000, tokens: 1001 }), true);
});

// ---- xval mgmj fixes ---------------------------------------------------------------------------------------------
test("mgmj P1 cold lock: two cold inputs in one chunk start one compaction; the second waits for its end", async () => {
	const cfg = coldConfig({ APEX_COMPACT_COLD: "1" });
	const now = 10_000_000;
	let calls = 0;
	let finish!: () => void;
	const done = new Promise<void>(r => (finish = r));
	const order: string[] = [];
	const input = (name: string) => ({
		cfg, now, streaming: false, idle: () => true, lastAssistantAt: () => now - 3601_000, tokens: () => 150_000,
		compact: async () => {
			calls++;
			order.push(`${name}:start`);
			await done;
			order.push(`${name}:end`);
		},
	});
	assert.equal(coldActive(), false);
	const a = coldStart(input("a"));
	const b = coldStart(input("b"));   // same chunk: pi is still idle for both
	assert.equal(coldActive(), true);
	await new Promise(r => setTimeout(r, 5));
	assert.equal(calls, 1, "one compaction only");
	finish();
	const [ra, rb] = await Promise.all([a, b]);
	order.push("b:continue");
	assert.deepEqual([ra, rb], ["ran", "waited"]);
	assert.deepEqual(order, ["a:start", "a:end", "b:continue"]);
	assert.equal(coldActive(), false, "the lock is free after the end");
	// a failed compaction frees the lock; off and not-due take no lock
	assert.equal(await coldStart({ ...input("c"), compact: async () => { throw new Error("x"); } }), "error");
	assert.equal(coldActive(), false);
	assert.equal(await coldStart({ ...input("d"), cfg: coldConfig({}) }), "off");
	assert.equal(await coldStart({ ...input("e"), idle: () => false }), "not-due");
	assert.equal(coldActive(), false);
});

test("mgmj P1 facts write fails: dropped items stay in the ledger under the whole cap only; facts_error is set", async () => {
	const s = new FakeSession();
	s.user("never push to main");
	const ids = Array.from({ length: 150 }, (_, k) => `EYE-${k + 100}`);   // about 1,800 tokens: over the id budget, under the whole cap
	for (const id of ids) s.assistant(id);
	const keep = s.user("go");
	const base: Deps = { model: SESSION, env: {}, now: () => 1, defaultSummary: async () => ({ text: "## Goal\nx" }) };
	const ok = await runCompaction({ preparation: s.prep(keep), branchEntries: s.entries }, { ...base, saveFacts: l => ({ path: "/srv/x/f.md", added: l.length }) });
	assert.ok((ok.row.ledger_dropped as number) > 0, "with a facts file the id budget moves ids out");
	const b = await runCompaction({ preparation: s.prep(keep), branchEntries: s.entries }, { ...base, saveFacts: () => { throw new Error("EACCES"); } });
	assert.equal(b.row.facts_error, true);
	assert.equal(b.row.ledger_dropped, 0);
	assert.equal(b.row.ledger_restored, ok.row.ledger_dropped);
	const kept = readLedger(b.compaction!.details)!;
	assert.deepEqual(ids.filter(id => !kept.items.some(i => i.text === id)), [], "no id is lost");
	assert.deepEqual(ids.filter(id => !b.compaction!.summary.includes(id)), [], "each id is in the summary");
	assert.equal(kept.scannedTo, s.entries.at(-1)!.id);
	// over the whole cap: the old cap rule drops the oldest ids, the rule stays
	for (let k = 0; k < 200; k++) s.assistant(`EYE-${k + 5000}`);
	const keep2 = s.user("go on");
	const c = await runCompaction({ preparation: s.prep(keep2), branchEntries: s.entries }, { ...base, saveFacts: () => { throw new Error("EACCES"); } });
	const l2 = readLedger(c.compaction!.details)!;
	assert.ok(ledgerTokens(l2) <= 3000 && (c.row.ledger_dropped as number) > 0);
	assert.ok(l2.items.some(i => i.text === "EYE-5199") && !l2.items.some(i => i.text === "EYE-100"));
	assert.ok(l2.items.some(i => i.text === "never push to main"));
	assert.equal(c.row.ledger_tokens, ledgerTokens(l2));
});

const longRule = (k: number) => `never touch the box devtest${k} without the owner; ${"keep the audit trail complete and the change window short ".repeat(9)}`.trim();

test("mgmj P2 protected ceiling: 1,400 long rules give a block of 12,000 tokens or less; the overflow goes to the facts file", async () => {
	const dir = mkdtempSync(join(tmpdir(), "apex-facts-"));
	try {
		const s = new FakeSession();
		for (let k = 0; k < 1400; k++) s.user(longRule(k));
		s.tool("bash", { command: "xval" }, "xval verdict: NO-GO P1 open finding", false);
		const keep = s.user("go");
		const factsFile = factsPath(dir, "sess-ceiling");
		const deps: Deps = {
			model: SESSION, env: {}, now: () => 1, defaultSummary: async () => ({ text: "## Goal\nx" }),
			saveFacts: lines => ({ path: factsFile, added: appendFacts(factsFile, lines) }),
		};
		const out = await runCompaction({ preparation: s.prep(keep), branchEntries: s.entries }, deps);
		const sum = out.compaction!.summary;
		const block = sum.slice(sum.indexOf(PINNED_MARKER));
		assert.ok(block.length / 4 <= DEFAULT_PROTECTED_TOKENS + 500, `block ${Math.round(block.length / 4)} tokens`);
		const over = out.row.protected_over as number;
		assert.ok(over > 1000, `over ${over}`);
		assert.match(sum, new RegExp(`### Over the pinned ceiling\\n${over} older active item\\(s\\)`));
		assert.ok(sum.includes(factsFile));
		// the newest rules and the open NO-GO stay pinned; the oldest rule is in the file
		const pr = pinnedRules(sum);
		assert.ok(pr.includes(longRule(1399)) && !pr.includes(longRule(0)));
		assert.deepEqual(pinnedNogo(sum), ["xval verdict: NO-GO P1 open finding"]);
		const facts = readFileSync(factsFile, "utf8");
		assert.ok(facts.includes(longRule(0)) && !facts.includes(longRule(1399)));
		assert.equal(facts.split("\n").filter(x => / rule \[entry /.test(x)).length, over);
		// the ledger keeps all rules active: a later compaction can show them again
		const l = readLedger(out.compaction!.details)!;
		assert.equal(l.items.filter(i => i.kind === "rule" && i.status === "active").length, 1400);
		// env setting
		const small = await runCompaction({ preparation: s.prep(keep), branchEntries: s.entries }, { ...deps, env: { APEX_COMPACT_PROTECTED_TOKENS: "3000" } });
		assert.equal(small.row.protected_ceiling, 3000);
		const sb = small.compaction!.summary;
		assert.ok(pinnedRules(sb).reduce((t, r) => t + r.length + 40, 0) / 4 <= 3000);
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});

test("mgmj P2 protected ceiling: no facts file keeps the newest protected items and logs the count", async () => {
	const s = new FakeSession();
	for (let k = 0; k < 400; k++) s.user(longRule(k));
	const keep = s.user("go");
	const base: Deps = { model: SESSION, env: {}, now: () => 1, defaultSummary: async () => ({ text: "## Goal\nx" }) };
	for (const deps of [{ ...base, saveFacts: () => { throw new Error("EACCES"); } }, base, { ...base, env: { APEX_COMPACT_FACTS: "0" } }] as Deps[]) {
		const out = await runCompaction({ preparation: s.prep(keep), branchEntries: s.entries }, deps);
		const sum = out.compaction!.summary;
		const over = out.row.protected_over as number;
		assert.ok(over > 0);
		assert.equal(out.row.protected_unsaved, over);
		assert.ok(sum.slice(sum.indexOf(PINNED_MARKER)).length / 4 <= DEFAULT_PROTECTED_TOKENS + 500);
		assert.ok(pinnedRules(sum).includes(longRule(399)) && !pinnedRules(sum).includes(longRule(0)));
		assert.match(sum, /They are not in a file/);
		assert.ok(!sum.includes(longRule(0)), "the final check does not add the overflow back");
	}
});

test("mgmj P2 protectedOverflow: the error is kept first; at the exact ceiling no item is over", () => {
	const l = ledgerOf([["rule", "active", "a".repeat(400)], ["nogo", "active", "NO-GO b"], ["rule", "retired", "c".repeat(4000)], ["error", "active", "boom"], ["rule", "active", "never d"]]);
	const prot = l.items.filter(i => i.status === "active" && isProtected(i));
	const sum = prot.reduce((t, i) => t + itemTokens(i), 0);
	assert.deepEqual(protectedOverflow(l, sum), []);
	assert.deepEqual(protectedOverflow(l, sum - 1).map(i => i.text), ["a".repeat(400)], "the oldest goes first");
	const err = l.items.find(i => i.kind === "error")!;
	assert.ok(!protectedOverflow(l, itemTokens(err)).includes(err));
	assert.equal(protectedOverflow(l, itemTokens(err)).length, 3);
	// gate default: the ceiling applies also with no option
	const g = gate("x", l);
	assert.equal(g.text.includes("Over the pinned ceiling"), false);
});
