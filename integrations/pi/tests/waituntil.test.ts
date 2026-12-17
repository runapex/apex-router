import assert from "node:assert/strict";
import { mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { decide } from "../lib/hangguard.ts";
import { DEFAULTS, isMet, LIMITS, makeShellRunner, matchLimited, OUTPUT_CHARS, PATTERN_MAX_CHARS, plan, realClock, report, waitUntil, type CheckResult, type Clock, type Progress, type WaitPlan } from "../lib/waituntil.ts";

/** Fake clock: sleep() moves the time at once. Records each sleep. */
function fakeClock(abortAt?: { after: number; ctl: AbortController }) {
	let t = 1_000_000;
	const sleeps: number[] = [];
	const clock: Clock = {
		now: () => t,
		sleep: async (ms, signal) => {
			if (signal?.aborted) return;
			sleeps.push(ms);
			t += ms;
			if (abortAt && sleeps.length >= abortAt.after) abortAt.ctl.abort();
		},
	};
	return { clock, sleeps, advance: (ms: number) => (t += ms), now: () => t };
}

/** Fake runner: returns the scripted results in order (the last one repeats); each check takes `ms`. */
function fakeRunner(script: CheckResult[], adv: (ms: number) => void, ms = 1000) {
	const calls: number[] = [];
	let active = 0, maxActive = 0;
	const run = async (_c: string, timeoutMs: number) => {
		active++;
		maxActive = Math.max(maxActive, active);
		calls.push(timeoutMs);
		adv(ms);
		await Promise.resolve();
		active--;
		return script[Math.min(calls.length - 1, script.length - 1)]!;
	};
	return { run, calls, maxActive: () => maxActive };
}

const mk = (over: Partial<Record<string, unknown>> = {}): WaitPlan => {
	const r = plan({ command: "true", ...over });
	assert.ok(r.ok);
	return r.plan;
};

test("waituntil: met on the first check", async () => {
	const c = fakeClock();
	const r0 = fakeRunner([{ code: 0, output: "ok" }], c.advance);
	const r = await waitUntil(mk(), { run: r0.run, clock: c.clock });
	assert.equal(r.state, "met");
	assert.equal(r.checks, 1);
	assert.equal(r.output, "ok");
	assert.equal(c.sleeps.length, 0);
});

test("waituntil: met later, one update after each check, interval between checks", async () => {
	const c = fakeClock();
	const r0 = fakeRunner([{ code: 1, output: "no" }, { code: 1, output: "no" }, { code: 0, output: "up" }], c.advance);
	const seen: Progress[] = [];
	const r = await waitUntil(mk({ interval_s: 20 }), { run: r0.run, clock: c.clock, onCheck: p => seen.push(p) });
	assert.equal(r.state, "met");
	assert.equal(r.checks, 3);
	assert.deepEqual(c.sleeps, [20_000, 20_000]);
	assert.equal(r.elapsed_s, 43);
	assert.deepEqual(seen.map(s => [s.checks, s.met, s.code]), [[1, false, 1], [2, false, 1], [3, true, 0]]);
	assert.equal(r0.maxActive(), 1);
});

test("waituntil: pattern must match; exit 0 alone is not enough", async () => {
	const c = fakeClock();
	const r0 = fakeRunner([{ code: 0, output: "state: building" }, { code: 1, output: "state: SUCCESS" }, { code: 0, output: "x\nstate: SUCCESS\n" }], c.advance);
	const r = await waitUntil(mk({ pattern: "^state: SUCCESS$" }), { run: r0.run, clock: c.clock });
	assert.equal(r.state, "met");
	assert.equal(r.checks, 3);
});

test("waituntil: time limit stops the wait; the last sleep is cut to the limit", async () => {
	const c = fakeClock();
	const r0 = fakeRunner([{ code: 1, output: "down" }], c.advance, 2000);
	const r = await waitUntil(mk({ interval_s: 30, timeout_s: 100 }), { run: r0.run, clock: c.clock });
	assert.equal(r.state, "timeout");
	assert.equal(r.code, 1);
	assert.equal(r.output, "down");
	// checks at 0, 32, 64, 96 (ends 98), then sleep 2 s to the limit; no check starts at the limit (xval waf6)
	assert.deepEqual(c.sleeps, [30_000, 30_000, 30_000, 2000]);
	assert.equal(r.checks, 4);
	assert.equal(r.elapsed_s, 100);
	// a check never gets more time than the time that is left: 60 s at the start, 4 s for the check at 96 s
	assert.equal(r0.calls[0], 60_000);
	assert.equal(r0.calls.at(-1), 4000);
	assert.match(report(r, { command: "x" }), /time limit reached/);
});

test("waituntil: abort during the sleep and before the start", async () => {
	const ctl = new AbortController();
	const c = fakeClock({ after: 2, ctl });
	const r0 = fakeRunner([{ code: 1, output: "no" }], c.advance);
	const r = await waitUntil(mk(), { run: r0.run, clock: c.clock, signal: ctl.signal });
	assert.equal(r.state, "aborted");
	assert.equal(r.checks, 2);
	const r2 = await waitUntil(mk(), { run: r0.run, clock: c.clock, signal: ctl.signal });
	assert.equal(r2.state, "aborted");
	assert.equal(r2.checks, 0);
});

test("waituntil: a check that hangs counts as false; the wait goes on", async () => {
	const c = fakeClock();
	const r0 = fakeRunner([{ code: null, output: "", timedOut: true }, { code: 0, output: "ok" }], c.advance, 5000);
	const seen: Progress[] = [];
	const r = await waitUntil(mk({ check_timeout_s: 5 }), { run: r0.run, clock: c.clock, onCheck: p => seen.push(p) });
	assert.equal(r.state, "met");
	assert.equal(seen[0]!.timedOut, true);
	assert.equal(r0.calls[0], 5000);
	// exit 0 after a time-out is never "met"
	const c2 = fakeClock();
	const r1 = fakeRunner([{ code: 0, output: "", timedOut: true }], c2.advance);
	assert.equal((await waitUntil(mk({ timeout_s: 10 }), { run: r1.run, clock: c2.clock })).state, "timeout");
});

test("waituntil: bad parameters are refused; out-of-range values are clamped with a note", () => {
	for (const bad of [{}, { command: "" }, { command: "  " }, { command: 5 }, { command: "x", pattern: "(" }, { command: "x", pattern: 3 }, { command: "x", interval_s: "30" }, { command: "x", timeout_s: Number.NaN }, { command: "x", check_timeout_s: Infinity }]) {
		const r = plan(bad as never);
		assert.equal(r.ok, false, JSON.stringify(bad));
	}
	const d = plan({ command: "x" });
	assert.ok(d.ok);
	assert.deepEqual([d.plan.intervalMs, d.plan.timeoutMs, d.plan.checkTimeoutMs, d.plan.notes], [DEFAULTS.interval_s * 1000, DEFAULTS.timeout_s * 1000, DEFAULTS.check_timeout_s * 1000, []]);
	const c = plan({ command: "x", interval_s: 1, timeout_s: 99_999, check_timeout_s: 0 });
	assert.ok(c.ok);
	assert.equal(c.plan.intervalMs, LIMITS.interval_min_s * 1000);
	assert.equal(c.plan.timeoutMs, LIMITS.timeout_max_s * 1000);
	assert.equal(c.plan.checkTimeoutMs, LIMITS.check_min_s * 1000);
	assert.equal(c.plan.notes.length, 3);
	assert.ok(LIMITS.timeout_max_s * 1000 < 55 * 60_000 + 1, "the limit keeps the 1 h prompt cache");
});

test("waituntil: the result keeps only the last 2000 characters", async () => {
	const c = fakeClock();
	const big = "a".repeat(5000) + "END";
	const r0 = fakeRunner([{ code: 0, output: big }], c.advance);
	const seen: Progress[] = [];
	const r = await waitUntil(mk(), { run: r0.run, clock: c.clock, onCheck: p => seen.push(p) });
	assert.equal(r.output.length, OUTPUT_CHARS);
	assert.ok(r.output.endsWith("END"));
	assert.equal(seen[0]!.output.length, OUTPUT_CHARS);
});

test("waituntil: a progress callback that throws does not stop the wait", async () => {
	const c = fakeClock();
	const r0 = fakeRunner([{ code: 1, output: "" }, { code: 0, output: "" }], c.advance);
	const r = await waitUntil(mk(), { run: r0.run, clock: c.clock, onCheck: () => { throw new Error("x"); } });
	assert.equal(r.state, "met");
});

test("waituntil: hangguard block message names wait_until and agent_wait", () => {
	const d = decide("sleep 300; tail log", 400, { jobsRunning: 1 });
	assert.equal(d.block, true);
	assert.match(d.reason ?? "", /wait_until/);
	assert.match(d.reason ?? "", /agent_wait/);
});

// ---- real shell runner (short real processes) ----

const alive = (pid: number) => {
	try {
		process.kill(pid, 0);
		return true;
	} catch {
		return false;
	}
};

test("waituntil runner: exit code and merged output", async () => {
	const run = makeShellRunner();
	const r = await run("echo out; echo err >&2; exit 3", 5000);
	assert.equal(r.code, 3);
	assert.match(r.output, /out/);
	assert.match(r.output, /err/);
	assert.equal((await run("true", 5000)).code, 0);
});

test("waituntil runner: a check that hangs is stopped with its children", async () => {
	const dir = mkdtempSync(join(tmpdir(), "wu-"));
	const pidf = join(dir, "pid");
	const run = makeShellRunner();
	const t0 = Date.now();
	const r = await run(`sleep 60 & echo $! > ${pidf}; wait`, 1000);
	assert.equal(r.timedOut, true);
	assert.equal(r.code, null);
	assert.ok(Date.now() - t0 < 5000);
	const pid = Number(readFileSync(pidf, "utf8").trim());
	await new Promise(res => setTimeout(res, 300));
	assert.equal(alive(pid), false, "the child sleep must be gone");
});

test("waituntil runner: abort stops the check and its children; real wait ends aborted", async () => {
	const dir = mkdtempSync(join(tmpdir(), "wu-"));
	const pidf = join(dir, "pid");
	const ctl = new AbortController();
	setTimeout(() => ctl.abort(), 500);
	const p = mk({ command: `sleep 60 & echo $! > ${pidf}; wait` });
	const t0 = Date.now();
	const r = await waitUntil(p, { run: makeShellRunner(), clock: realClock, signal: ctl.signal });
	assert.equal(r.state, "aborted");
	assert.ok(Date.now() - t0 < 5000);
	const pid = Number(readFileSync(pidf, "utf8").trim());
	await new Promise(res => setTimeout(res, 300));
	assert.equal(alive(pid), false);
	// a background child that holds the pipe does not block the result of a check that ends
	const t1 = Date.now();
	const r2 = await makeShellRunner()("(sleep 30 &) ; echo done", 10_000);
	assert.equal(r2.code, 0);
	assert.ok(Date.now() - t1 < 3000);
});

// ---- xval waf6 (2026-12-17) ------------------------------------------------------------------------------------
test("waituntil: a pattern with nested repeats cannot block the process; the wait stops with an error", async () => {
	const evil = /^(a+)+$/m;
	const text = "a".repeat(40) + "!";
	const t = Date.now();
	assert.equal(matchLimited(evil, text, 100), "slow");
	assert.ok(Date.now() - t < 2000, `the test took ${Date.now() - t} ms`);
	assert.equal(matchLimited(/^state: SUCCESS$/m, "x\nstate: SUCCESS\n"), true);
	assert.equal(matchLimited(/^state: SUCCESS$/m, "state: building"), false);
	assert.equal(isMet({ code: 1, output: text }, evil), false, "the pattern is not tested when the exit code is not 0");
	// in the loop: the result is an error after the limit, not a hang
	const c = fakeClock();
	const r0 = fakeRunner([{ code: 0, output: text }], c.advance);
	const pl = plan({ command: "x", pattern: "^(a+)+$" });
	assert.ok(pl.ok);
	const r = await waitUntil((pl as { plan: WaitPlan }).plan, { run: r0.run, clock: c.clock });
	assert.equal(r.state, "error");
	assert.equal(r.checks, 1);
	assert.match(r.error!, /simpler pattern/);
	assert.match(report(r, { command: "x" }), /stopped: the pattern did not finish/);
	assert.equal(plan({ command: "x", pattern: "a".repeat(PATTERN_MAX_CHARS + 1) }).ok, false);
	assert.equal(plan({ command: "x", pattern: "a".repeat(PATTERN_MAX_CHARS) }).ok, true);
});

test("waituntil: no check starts at or after the time limit, and no check gets more than the time left", async () => {
	// timeout_s 10, interval_s 10, check_timeout_s 60: the first check fails at once; before the fix a second
	// check started at 10 s with 10 s more and the wait ended at 20 s.
	const c = fakeClock();
	const r0 = fakeRunner([{ code: 1, output: "no" }], c.advance, 0);
	const r = await waitUntil(mk({ timeout_s: 10, interval_s: 10, check_timeout_s: 60 }), { run: r0.run, clock: c.clock });
	assert.equal(r.state, "timeout");
	assert.equal(r.checks, 1);
	assert.equal(r.elapsed_s, 10);
	assert.deepEqual(r0.calls, [10_000]);
});
