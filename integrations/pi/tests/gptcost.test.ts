import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { D19_CUTOFF_MS, correctedCost, rowCost } from "../lib/gptcost.ts";
import { costAdvice } from "../lib/agents.ts";

const BEFORE = D19_CUTOFF_MS - 3_600_000;
const AFTER = D19_CUTOFF_MS + 3_600_000;
const meta = (model: string, inp: number, out: number, cache: number, ended: number | null = BEFORE) => ({
	id: "j1", ended, argv: ["pi", "--model", model], usage: { input: inp, output: out, cost: inp * 15e-6 + out * 60e-6 + cache * 1.5e-6 },
});

test("correctedCost: sol before the cutoff gets the D19 price", () => {
	const r = correctedCost(meta("it-entra-gpt-6.1-sol", 100, 10000, 1_000_000));
	assert.equal(r.flag, "d19");
	assert.ok(Math.abs(r.cost! - (100 * 1.25e-6 + 1_000_000 * 0.125e-6 + 10000 * 10e-6)) < 1e-9);
});
test("correctedCost: Claude, newer and running jobs stay", () => {
	for (const m of [meta("it-entra-claude-opus-5-5", 10, 1000, 5000), meta("it-entra-gpt-6.1-sol", 10, 1000, 5000, AFTER), meta("it-entra-gpt-6.1-sol", 10, 1000, 5000, null)]) {
		assert.deepEqual(correctedCost(m), { cost: m.usage.cost, flag: "same" });
	}
});
test("correctedCost: negative cache and unknown tier keep the stored cost and mark it", () => {
	const m = meta("it-entra-gpt-6.1-sol", 100, 10000, 0);
	m.usage.cost = 0.01;
	assert.deepEqual(correctedCost(m), { cost: 0.01, flag: "kept:negative_cache" });
	const u = meta("it-entra-gpt-7-nova", 10, 1000, 5000);
	assert.deepEqual(correctedCost(u), { cost: u.usage.cost, flag: "kept:unknown_tier" });
});
test("costAdvice reads corrected cost for old GPT rows", () => {
	const root = mkdtempSync(join(tmpdir(), "d19-"));
	const rows: any[] = [];
	for (let i = 0; i < 8; i++) {
		const m = { ...meta("it-entra-gpt-6.1-sol", 10, 1000, 400_000 + i), id: `j${i}` };
		mkdirSync(join(root, m.id));
		writeFileSync(join(root, m.id, "meta.json"), JSON.stringify(m));
		rows.push({ id: m.id, state: "done", agent: "worker", model: "it-entra-gpt-6.1-sol", thinking: "high", ts: BEFORE, cost_usd: m.usage.cost });
	}
	assert.equal(rowCost(rows[0], [root]).flag, "d19");
	const a = costAdvice(rows, "worker", "it-entra-gpt-6.1-sol", "high", [root]);
	assert.equal(a.n, 8);
	assert.ok(a.p75! < 1);
});
