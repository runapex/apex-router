// node --test integrations/pi/tests/routearm_gptmain.test.ts — route rule d2: GPT main session, Claude sub-agents.
import assert from "node:assert/strict";
import { test } from "node:test";

import {
	DEFAULT_ROUTE_TABLE, GPT_PROVIDER, MODEL_FABLE, MODEL_HAIKU, MODEL_OPUS, MODEL_SONNET, P_GPT_OPUS, pickRouteArm, pickThinkArm,
	pickToolArm, pickTurnArm, resolveRouteTable, type RouteInput,
} from "../lib/routearm.ts";

const BELOW_ONE = 1 - Number.EPSILON / 2;
const GPT = "it-entra-gpt-6.1-sol";
const TEST_TASK = "Run pytest -q and fix the failures.";

function gin(over: Partial<RouteInput> = {}): RouteInput {
	return { agent: "worker", kind: "pi", task: "Fix the parser.", parentModel: GPT, parentProvider: "foundry-gpt", parentThinking: "xhigh", random: 0, env: {}, ...over };
}

function count(over: Partial<RouteInput>, n = 100_000, table?: Parameters<typeof pickRouteArm>[1]): Record<string, number> {
	const c: Record<string, number> = {};
	for (let k = 0; k < n; k++) {
		const a = pickRouteArm(gin({ ...over, random: (k + 0.5) / n }), table).arm;
		c[a] = (c[a] ?? 0) + 1;
	}
	return c;
}

test("d2: table key gpt_heavy_opus is 0.5 and separate from heavy_opus", () => {
	assert.equal(GPT_PROVIDER, "foundry-gpt");
	assert.equal(DEFAULT_ROUTE_TABLE.gpt_heavy_opus, P_GPT_OPUS);
	assert.equal(P_GPT_OPUS, 0.5);
	assert.equal(resolveRouteTable({ gpt_heavy_opus: 0.2 }).heavy_opus, DEFAULT_ROUTE_TABLE.heavy_opus);
	for (const v of [-0.1, 1.5, Number.NaN, "0.2", null]) assert.equal(resolveRouteTable({ gpt_heavy_opus: v }).gpt_heavy_opus, 0.5, String(v));
});

test("d2: scout arms, models, provider and thinking", () => {
	assert.deepEqual(pickRouteArm(gin({ agent: "scout", random: 0 })), { arm: "gptmain-scout-haiku", model: MODEL_HAIKU, provider: "foundry", thinking: "medium", eligible: false });
	assert.deepEqual(pickRouteArm(gin({ agent: "scout", random: 0.34 })), { arm: "gptmain-scout-sonnet", model: MODEL_SONNET, provider: "foundry", thinking: "medium", eligible: false });
	assert.deepEqual(pickRouteArm(gin({ agent: "scout", random: 0.67 })), { arm: "gptmain-scout-inherit", model: GPT, provider: "foundry-gpt", thinking: "xhigh", eligible: false });
	assert.equal(pickRouteArm(gin({ agent: "scout", random: 0.3399999 })).arm, "gptmain-scout-haiku");
	assert.equal(pickRouteArm(gin({ agent: "scout", random: 0.6699999 })).arm, "gptmain-scout-sonnet");
	assert.equal(pickRouteArm(gin({ agent: "scout", random: BELOW_ONE })).arm, "gptmain-scout-inherit");
	assert.equal(pickRouteArm(gin({ agent: "scout", random: 0, callerThinking: "low" })).thinking, "low");
	assert.equal(pickRouteArm(gin({ agent: "scout", random: 0.5, callerThinking: "low" })).thinking, "low");
});

test("d2: exact scout shares (haiku 0.34, sonnet 0.33, inherit 0.33)", () => {
	assert.deepEqual(count({ agent: "scout" }), { "gptmain-scout-haiku": 34_000, "gptmain-scout-sonnet": 33_000, "gptmain-scout-inherit": 33_000 });
});

test("d2: eligible worker: sonnet-test below 0.5, then opus below 0.75, else inherit (exact shares)", () => {
	assert.deepEqual(pickRouteArm(gin({ task: TEST_TASK, random: 0 })), { arm: "gptmain-worker-sonnet-test", model: MODEL_SONNET, provider: "foundry", thinking: "xhigh", eligible: true });
	assert.equal(pickRouteArm(gin({ task: TEST_TASK, random: 0.4999999 })).arm, "gptmain-worker-sonnet-test");
	assert.deepEqual(pickRouteArm(gin({ task: TEST_TASK, random: 0.5 })), { arm: "gptmain-worker-opus", model: MODEL_OPUS, provider: "foundry", thinking: "xhigh", eligible: true });
	assert.equal(pickRouteArm(gin({ task: TEST_TASK, random: 0.7499999 })).arm, "gptmain-worker-opus");
	assert.deepEqual(pickRouteArm(gin({ task: TEST_TASK, random: 0.75 })), { arm: "gptmain-worker-inherit", model: GPT, provider: "foundry-gpt", thinking: "xhigh", eligible: true });
	assert.equal(pickRouteArm(gin({ task: TEST_TASK, random: BELOW_ONE })).arm, "gptmain-worker-inherit");
	assert.deepEqual(count({ task: TEST_TASK }), { "gptmain-worker-sonnet-test": 50_000, "gptmain-worker-opus": 25_000, "gptmain-worker-inherit": 25_000 });
});

test("d2: worker (not eligible) and reviewer split at gpt_heavy_opus; each GPT parent model, not only fable", () => {
	for (const agent of ["worker", "reviewer"]) {
		assert.deepEqual(pickRouteArm(gin({ agent, random: 0.4999999 })), { arm: `gptmain-${agent}-opus`, model: MODEL_OPUS, provider: "foundry", thinking: "xhigh", eligible: false });
		assert.deepEqual(pickRouteArm(gin({ agent, random: 0.5 })), { arm: `gptmain-${agent}-inherit`, model: GPT, provider: "foundry-gpt", thinking: "xhigh", eligible: false });
		assert.deepEqual(count({ agent }), { [`gptmain-${agent}-opus`]: 50_000, [`gptmain-${agent}-inherit`]: 50_000 });
		assert.equal(pickRouteArm(gin({ agent, random: 0, parentModel: "it-entra-gpt-other" })).arm, `gptmain-${agent}-opus`);
	}
	// the reviewer never takes the test arm
	assert.equal(pickRouteArm(gin({ agent: "reviewer", task: TEST_TASK, random: 0.1 })).arm, "gptmain-reviewer-opus");
});

test("d2: gpt_heavy_opus sets the opus share; heavy_opus has no effect under a GPT parent", () => {
	assert.deepEqual(count({ agent: "reviewer" }, 1000, { gpt_heavy_opus: 0.2 }), { "gptmain-reviewer-opus": 200, "gptmain-reviewer-inherit": 800 });
	assert.deepEqual(count({ agent: "reviewer" }, 1000, { heavy_opus: 0.2 }), { "gptmain-reviewer-opus": 500, "gptmain-reviewer-inherit": 500 });
	assert.deepEqual(count({ agent: "reviewer" }, 1000, { gpt_heavy_opus: 0 }), { "gptmain-reviewer-inherit": 1000 });
	assert.deepEqual(count({ agent: "reviewer" }, 1000, { gpt_heavy_opus: 1 }), { "gptmain-reviewer-opus": 1000 });
	// the Claude rule g keeps heavy_opus and ignores gpt_heavy_opus
	const fab = { agent: "reviewer", parentModel: MODEL_FABLE, parentProvider: "foundry", parentThinking: "high", random: 0.3 };
	assert.equal(pickRouteArm(gin(fab), { gpt_heavy_opus: 0 }).arm, "reviewer-opus");
	assert.equal(pickRouteArm(gin(fab), { heavy_opus: 0 }).arm, "reviewer-inherit");
});

test("d2: all other agents give gptmain-inherit and keep the parent", () => {
	for (const agent of ["coordinator", "mine", "xvalish"]) {
		assert.deepEqual(pickRouteArm(gin({ agent, random: 0 })), { arm: "gptmain-inherit", model: GPT, provider: "foundry-gpt", thinking: "xhigh", eligible: false });
	}
});

test("d2: a parent thinking max becomes high for a Claude model; an inherit arm keeps max", () => {
	const mx = { parentThinking: "max" };
	assert.equal(pickRouteArm(gin({ ...mx, random: 0 })).thinking, "high");                       // gptmain-worker-opus
	assert.equal(pickRouteArm(gin({ ...mx, task: TEST_TASK, random: 0 })).thinking, "high");      // gptmain-worker-sonnet-test
	assert.equal(pickRouteArm(gin({ ...mx, agent: "reviewer", random: 0 })).thinking, "high");
	assert.equal(pickRouteArm(gin({ ...mx, random: 0.9 })).thinking, "max");                     // gptmain-worker-inherit
	assert.equal(pickRouteArm(gin({ ...mx, agent: "scout", random: 0.9 })).thinking, "max");     // gptmain-scout-inherit
	assert.equal(pickRouteArm(gin({ ...mx, agent: "scout", random: 0 })).thinking, "medium");
	assert.equal(pickRouteArm(gin({ ...mx, agent: "scout", random: 0, callerThinking: "max" })).thinking, "high");
	assert.equal(pickRouteArm(gin({ random: 0, parentThinking: undefined })).thinking, undefined);
});

test("d2: the rules before d2 still win: xval none, APEX_ROUTE_AB=0 off, a named model or provider explicit", () => {
	assert.equal(pickRouteArm(gin({ kind: "xval", agent: "xval" })).arm, "none");
	const off = pickRouteArm(gin({ agent: "scout", env: { APEX_ROUTE_AB: "0" } }));
	assert.deepEqual(off, { arm: "off", model: GPT, provider: "foundry-gpt", thinking: "xhigh", eligible: false });
	for (const over of [{ callerModel: "m1" }, { defModel: "m2" }, { callerProvider: "foundry" }, { defProvider: "foundry-gpt" }]) {
		for (const agent of ["scout", "worker", "reviewer"]) assert.equal(pickRouteArm(gin({ agent, ...over })).arm, "explicit", JSON.stringify(over));
	}
	assert.equal(pickRouteArm(gin({ callerModel: "m1" })).model, "m1");
});

test("d2: a third provider stays inherit-other; foundry results do not change", () => {
	for (const prov of ["openai", "anthropic", "foundry-gpt2", "FOUNDRY-GPT", undefined]) {
		const r = pickRouteArm(gin({ agent: "scout", parentProvider: prov }));
		assert.deepEqual(r, { arm: "inherit-other", model: GPT, provider: prov, thinking: "xhigh", eligible: false }, String(prov));
	}
	const claude = { parentModel: MODEL_OPUS, parentProvider: "foundry", parentThinking: "high" };
	assert.equal(pickRouteArm(gin({ ...claude, agent: "scout", random: 0 })).arm, "scout-haiku");
	assert.equal(pickRouteArm(gin({ ...claude, random: 0 })).arm, "inherit");
	assert.equal(pickRouteArm(gin({ ...claude, task: TEST_TASK, random: 0 })).arm, "worker-sonnet-test");
});

test("d2: a bad random number gives arm error and the parent route", () => {
	for (const random of [1, -0.1, Number.NaN]) {
		assert.deepEqual(pickRouteArm(gin({ random })), { arm: "error", model: GPT, provider: "foundry-gpt", thinking: "xhigh", eligible: false });
	}
});

test("rest of a split stays below 1: a next share of 1 always wins (xval jf6n P1)", () => {
	const r = BELOW_ONE;
	for (const p of [0.1, 0.3, 0.34, 0.5, 0.7, 0.9]) {
		// GPT parent (rule d2)
		assert.equal(pickRouteArm(gin({ task: TEST_TASK, random: r }), { worker_sonnet_test: p, gpt_heavy_opus: 1 }).arm, "gptmain-worker-opus", `d2 worker p=${p}`);
		assert.equal(pickRouteArm(gin({ agent: "scout", random: r }), { scout_haiku: p, scout_sonnet: 1 }).arm, "gptmain-scout-sonnet", `d2 scout p=${p}`);
		// Claude parent (rules f and g): the same helper
		const fable = { parentModel: MODEL_FABLE, parentProvider: "foundry" };
		assert.equal(pickRouteArm(gin({ ...fable, task: TEST_TASK, random: r }), { worker_sonnet_test: p, heavy_opus: 1 }).arm, "worker-opus", `g worker p=${p}`);
		assert.equal(pickRouteArm(gin({ ...fable, agent: "scout", random: r }), { scout_haiku: p, scout_sonnet: 1 }).arm, "scout-sonnet", `e scout p=${p}`);
	}
	// a share of 0 never wins
	assert.equal(pickRouteArm(gin({ task: TEST_TASK, random: 0.3 }), { worker_sonnet_test: 0.3, gpt_heavy_opus: 0 }).arm, "gptmain-worker-inherit");
});

test("experiment arms under a GPT parent do not look at the worker family (roadmap 9.3 item 5: split at report time)", () => {
	const opus = pickRouteArm(gin({ random: 0 }));
	const inh = pickRouteArm(gin({ random: BELOW_ONE }));
	assert.equal(opus.model, MODEL_OPUS);
	assert.equal(inh.model, GPT);
	for (const r2 of [0, 0.25, 0.49, 0.5, 0.75, BELOW_ONE]) {
		// the pick inputs carry the route thinking only, no model: a Claude and a GPT worker get the same arm
		const arms = [opus, inh].map((route) => [
			pickThinkArm({ agent: "worker", kind: "pi", thinking: route.thinking, random: r2, env: {} }).arm,
			pickTurnArm({ agent: "worker", kind: "pi", random: r2, env: {} }).arm,
			pickToolArm({ agent: "worker", kind: "pi", random: r2, env: {} }).arm,
		].join(","));
		assert.equal(arms[0], arms[1], `r2 ${r2}`);
	}
	assert.equal(pickThinkArm({ agent: "worker", kind: "pi", thinking: "xhigh", random: 0.49, env: {} }).arm, "think-medium");
	assert.equal(pickThinkArm({ agent: "worker", kind: "pi", thinking: "xhigh", random: 0.5, env: {} }).arm, "think-keep");
});
