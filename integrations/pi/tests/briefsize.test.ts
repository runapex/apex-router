// node --test integrations/pi/tests/briefsize.test.ts — brief size advice (pure; no pi, no model).
import assert from "node:assert/strict";
import { test } from "node:test";

import { BRIEF_MAX_CHARS, BRIEF_MAX_STEPS, briefAdvice, briefSize } from "../lib/briefsize.ts";

const steps = (n: number) => Array.from({ length: n }, (_, k) => `${k + 1}. Do step ${k + 1}.`).join("\n");

test("briefsize: counts numbered steps with '.' or ')' and leading spaces", () => {
	assert.deepEqual(briefSize(""), { steps: 0, chars: 0 });
	assert.equal(briefSize("1. a\n2) b\n  3. c\n\t10) d\n11.\n").steps, 5);
	assert.equal(briefSize("TASK: x\r\n1. a\r\n2. b").steps, 2);
	// not steps: no number at the start, a decimal, a date, a number with no mark, a mark in the text
	assert.equal(briefSize("a 1. b\n3.14 is pi\n2026-12-17 date\n12 items\nstep 1) here\n1.5 GB\n-1. x").steps, 0);
	assert.equal(briefSize(steps(12)).steps, 12);
	assert.equal(briefSize("x".repeat(5001)).chars, 5001);
});

test("briefsize: a bad input gives zero counts and never throws", () => {
	for (const v of [undefined, null, 42, {}, ["1. a"]]) assert.deepEqual(briefSize(v), { steps: 0, chars: 0 });
});

test("briefsize: advice only for pi worker or coordinator above the limits (boundaries 10 steps, 5000 characters)", () => {
	assert.equal(BRIEF_MAX_STEPS, 10);
	assert.equal(BRIEF_MAX_CHARS, 5000);
	assert.equal(briefAdvice("worker", "pi", { steps: 10, chars: 5000 }), "");
	const s = briefAdvice("worker", "pi", { steps: 11, chars: 100 });
	assert.match(s, /^brief size: 11 numbered steps, 100 characters\./);
	assert.match(s, /0\.33/);
	assert.match(s, /0\.49/);
	assert.match(s, /0\.28/);
	assert.match(s, /0\.55/);
	assert.match(s, /Split the task into jobs of 6 steps or fewer\.$/);
	assert.equal(s.split("\n").length, 1);
	assert.match(briefAdvice("coordinator", "pi", { steps: 2, chars: 5001 }), /^brief size: 2 numbered steps, 5001 characters\./);
	for (const agent of ["scout", "reviewer", "xval", "mine"]) assert.equal(briefAdvice(agent, "pi", { steps: 30, chars: 9000 }), "", agent);
	assert.equal(briefAdvice("worker", "xval", { steps: 30, chars: 9000 }), "");
	assert.equal(briefAdvice("worker", "pi", undefined), "");
	assert.equal(briefAdvice("worker", "pi", briefSize(steps(11))).startsWith("brief size: 11 numbered steps"), true);
	assert.equal(briefAdvice("worker", "pi", briefSize(steps(10))), "");
});

test("briefsize: a bad size never throws", () => {
	assert.equal(briefAdvice("worker", "pi", null as never), "");
	const evil = new Proxy({}, { get() { throw new Error("boom"); } }) as never;
	assert.equal(briefAdvice("worker", "pi", evil), "");
});
