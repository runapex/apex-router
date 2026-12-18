// node --test integrations/pi/tests/routearm.test.ts — route arm A/B test (pure; no pi, no model).
import assert from "node:assert/strict";
import { test } from "node:test";

import {
	DEFAULT_ROUTE_TABLE, legacyRoute, MODEL_FABLE, MODEL_HAIKU, MODEL_OPUS, MODEL_SONNET, namesTestCommand, P_SCOUT_HAIKU, P_SCOUT_SONNET, pickRouteArm, pickThinkArm, routeNote, thinkNote,
	type RouteInput, type ThinkInput,
} from "../lib/routearm.ts";

const BELOW_ONE = 1 - Number.EPSILON / 2; // largest double below 1

function inp(over: Partial<RouteInput> = {}): RouteInput {
	return {
		agent: "worker", kind: "pi", task: "Fix the parser.",
		parentModel: MODEL_FABLE, parentProvider: "foundry", parentThinking: "high",
		random: 0, env: {}, ...over,
	};
}

test("routearm a: xval gives arm none and the old behaviour (no parent model, no thinking)", () => {
	const r = pickRouteArm(inp({ kind: "xval", agent: "xval", random: 0 }));
	assert.deepEqual(r, { arm: "none", model: undefined, provider: undefined, thinking: undefined, eligible: false });
	const r2 = pickRouteArm(inp({ kind: "xval", agent: "xval", callerModel: "gpt-x", defProvider: "codex" }));
	assert.equal(r2.arm, "none");
	assert.equal(r2.model, "gpt-x");
	assert.equal(r2.provider, "codex");
	// xval wins over the env switch
	assert.equal(pickRouteArm(inp({ kind: "xval", env: { APEX_ROUTE_AB: "0" } })).arm, "none");
});

test("routearm b: APEX_ROUTE_AB=0 gives arm off and changes nothing; other values keep the test on", () => {
	const r = pickRouteArm(inp({ agent: "scout", env: { APEX_ROUTE_AB: "0" } }));
	assert.equal(r.arm, "off");
	assert.equal(r.model, MODEL_FABLE);
	assert.equal(r.provider, "foundry");
	assert.equal(r.thinking, "high");
	assert.equal(pickRouteArm(inp({ agent: "scout", env: { APEX_ROUTE_AB: "1" } })).arm, "scout-haiku");
	assert.equal(pickRouteArm(inp({ agent: "scout", env: { APEX_ROUTE_AB: "" } })).arm, "scout-haiku");
	assert.equal(pickRouteArm(inp({ agent: "scout", env: {} })).arm, "scout-haiku");
});

test("routearm c: a caller or definition model (or provider) gives arm explicit and changes nothing", () => {
	for (const over of [{ callerModel: "m1" }, { defModel: "m2" }, { callerProvider: "anthropic" }, { defProvider: "foundry" }]) {
		const r = pickRouteArm(inp({ agent: "scout", ...over }));
		assert.equal(r.arm, "explicit", JSON.stringify(over));
		assert.deepEqual({ model: r.model, provider: r.provider, thinking: r.thinking }, legacyRoute(inp({ agent: "scout", ...over })));
	}
	assert.equal(pickRouteArm(inp({ callerModel: "m1" })).model, "m1");
	assert.equal(pickRouteArm(inp({ defModel: "m2" })).model, "m2");
	assert.equal(pickRouteArm(inp({ callerModel: "m1", defModel: "m2" })).model, "m1");
});

test("routearm d: a parent provider other than foundry gives arm inherit-other", () => {
	for (const prov of ["anthropic", "openai", undefined]) {
		const r = pickRouteArm(inp({ agent: "scout", parentProvider: prov, parentModel: "claude-x" }));
		assert.equal(r.arm, "inherit-other");
		assert.equal(r.model, "claude-x");
		assert.equal(r.provider, prov);
	}
});

test("routearm e: scout splits into haiku below 0.34, sonnet below 0.67, else inherit; thinking medium unless the caller set it", () => {
	const lo = pickRouteArm(inp({ agent: "scout", random: 0 }));
	assert.deepEqual(lo, { arm: "scout-haiku", model: MODEL_HAIKU, provider: "foundry", thinking: "medium", eligible: false });
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.3399999 })).arm, "scout-haiku");
	// r' = (r - 0.34) / 0.66
	const s = pickRouteArm(inp({ agent: "scout", random: 0.34 }));
	assert.deepEqual(s, { arm: "scout-sonnet", model: MODEL_SONNET, provider: "foundry", thinking: "medium", eligible: false });
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.6699999 })).arm, "scout-sonnet");
	const half = pickRouteArm(inp({ agent: "scout", random: 0.67 }));
	assert.deepEqual(half, { arm: "scout-inherit", model: MODEL_FABLE, provider: "foundry", thinking: "high", eligible: false });
	assert.equal(pickRouteArm(inp({ agent: "scout", random: BELOW_ONE })).arm, "scout-inherit");
	for (const random of [0.1, 0.5]) {
		assert.equal(pickRouteArm(inp({ agent: "scout", random, callerThinking: "low" })).thinking, "low");
		assert.equal(pickRouteArm(inp({ agent: "scout", random, callerThinking: "off" })).thinking, "off");
		// a definition thinking does not override "medium" (only the caller does)
		assert.equal(pickRouteArm(inp({ agent: "scout", random, defThinking: "xhigh" })).thinking, "medium");
		// scout ignores the test-command rule
		assert.equal(pickRouteArm(inp({ agent: "scout", random, task: "run pytest" })).eligible, false);
	}
	// a caller "max" becomes "high" on the haiku arm too
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.1, callerThinking: "max" })).thinking, "high");
});

test("routearm e: exact shares of the 3 scout arms (haiku 0.34, sonnet 0.33, inherit 0.33)", () => {
	const n = 100_000;
	const count: Record<string, number> = {};
	for (let k = 0; k < n; k++) {
		const a = pickRouteArm(inp({ agent: "scout", random: (k + 0.5) / n })).arm;
		count[a] = (count[a] ?? 0) + 1;
	}
	assert.deepEqual(count, { "scout-haiku": 34_000, "scout-sonnet": 33_000, "scout-inherit": 33_000 });
});

test("routearm e: table fields model_haiku and scout_haiku", () => {
	assert.equal(MODEL_HAIKU, "it-entra-claude-haiku-5-5");
	assert.equal(P_SCOUT_HAIKU, 0.34);
	assert.equal(DEFAULT_ROUTE_TABLE.model_haiku, MODEL_HAIKU);
	assert.equal(DEFAULT_ROUTE_TABLE.scout_haiku, P_SCOUT_HAIKU);
	assert.equal(DEFAULT_ROUTE_TABLE.scout_sonnet, P_SCOUT_SONNET);
	// the table model id is used
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0 }), { model_haiku: "my-haiku" }).model, "my-haiku");
	// a bad field gets the built-in value
	for (const v of [-0.1, 1.5, Number.NaN, "0.2", null]) {
		assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.3399999 }), { scout_haiku: v } as never).arm, "scout-haiku", String(v));
		assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.34 }), { scout_haiku: v } as never).arm, "scout-sonnet", String(v));
	}
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0 }), { model_haiku: "" }).model, MODEL_HAIKU);
	// other table values move the limits: haiku 0.2, then r' = (r - 0.2) / 0.8 against 0.25, so the sonnet edge is 0.4
	const t = { scout_haiku: 0.2, scout_sonnet: 0.25 };
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.1999999 }), t).arm, "scout-haiku");
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.2 }), t).arm, "scout-sonnet");
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.3999999 }), t).arm, "scout-sonnet");
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.4 }), t).arm, "scout-inherit");
});

test("routearm e: scout_haiku 0 and 1 (no division by zero)", () => {
	// 0: no haiku; the old split at scout_sonnet
	for (const [random, arm] of [[0, "scout-sonnet"], [0.4999999, "scout-sonnet"], [0.5, "scout-inherit"], [BELOW_ONE, "scout-inherit"]] as const) {
		assert.equal(pickRouteArm(inp({ agent: "scout", random }), { scout_haiku: 0 }).arm, arm, String(random));
	}
	// 1: only haiku, also at the largest r
	for (const random of [0, 0.5, BELOW_ONE]) {
		assert.equal(pickRouteArm(inp({ agent: "scout", random }), { scout_haiku: 1 }).arm, "scout-haiku", String(random));
	}
	// scout_sonnet 1 after the haiku part: no inherit, also at the largest r
	assert.equal(pickRouteArm(inp({ agent: "scout", random: BELOW_ONE }), { scout_sonnet: 1 }).arm, "scout-sonnet");
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.9 }), { scout_haiku: 0.9999999, scout_sonnet: 1 }).arm, "scout-haiku");
	assert.equal(pickRouteArm(inp({ agent: "scout", random: BELOW_ONE }), { scout_haiku: 0.9999999, scout_sonnet: 1 }).arm, "scout-sonnet");
	// both 0: only inherit
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0 }), { scout_haiku: 0, scout_sonnet: 0 }).arm, "scout-inherit");
});

test("routearm e: the change-nothing rules also hold for a scout in the haiku range", () => {
	const r = 0.1; // haiku range
	const legacy = (over: Partial<RouteInput>) => legacyRoute(inp({ agent: "scout", random: r, ...over }));
	const pick = (over: Partial<RouteInput>) => pickRouteArm(inp({ agent: "scout", random: r, ...over }));
	const same = (res: ReturnType<typeof pickRouteArm>, over: Partial<RouteInput>) =>
		assert.deepEqual({ model: res.model, provider: res.provider, thinking: res.thinking }, legacy(over), JSON.stringify(over));
	// xval
	assert.equal(pick({ kind: "xval" }).arm, "none");
	same(pick({ kind: "xval" }), { kind: "xval" });
	// APEX_ROUTE_AB=0
	assert.equal(pick({ env: { APEX_ROUTE_AB: "0" } }).arm, "off");
	same(pick({ env: { APEX_ROUTE_AB: "0" } }), {});
	// a named model or provider
	for (const over of [{ callerModel: "m1" }, { defModel: "m2" }, { callerProvider: "anthropic" }, { defProvider: "foundry" }]) {
		assert.equal(pick(over).arm, "explicit", JSON.stringify(over));
		same(pick(over), over);
	}
	// a parent provider that is not foundry
	for (const parentProvider of ["anthropic", "openai", undefined]) {
		const over = { parentProvider, parentModel: "claude-x" };
		assert.equal(pick(over).arm, "inherit-other", String(parentProvider));
		same(pick(over), over);
	}
	// never throws: a bad random number gives arm error
	for (const random of [Number.NaN, -0.1, 1]) assert.equal(pickRouteArm(inp({ agent: "scout", random }), { scout_haiku: 1 }).arm, "error");
	const env = new Proxy({}, { get() { throw new Error("boom"); } }) as RouteInput["env"];
	assert.equal(pickRouteArm(inp({ agent: "scout", env }), { scout_haiku: 1 }).arm, "error");
});

test("routearm f: an eligible worker takes sonnet-test below 0.5; thinking stays", () => {
	const t = "Run pytest -q and fix the failures.";
	const r = pickRouteArm(inp({ task: t, random: 0 }));
	assert.deepEqual(r, { arm: "worker-sonnet-test", model: MODEL_SONNET, provider: "foundry", thinking: "high", eligible: true });
	assert.equal(pickRouteArm(inp({ task: t, random: 0.4999999 })).arm, "worker-sonnet-test");
	assert.equal(pickRouteArm(inp({ task: t, random: 0.5 })).arm, "worker-opus"); // r' = 0
	assert.equal(pickRouteArm(inp({ task: t, random: 0.5, callerThinking: "low" })).arm, "worker-opus"); // thinking alone is not explicit
	assert.equal(pickRouteArm(inp({ task: t, random: 0.1, callerThinking: "low" })).thinking, "low");
	// eligible but the parent is not fable: rule g does not apply, rule h gives inherit
	const nf = pickRouteArm(inp({ task: t, random: 0.5, parentModel: MODEL_OPUS }));
	assert.deepEqual(nf, { arm: "inherit", model: MODEL_OPUS, provider: "foundry", thinking: "high", eligible: true });
	assert.equal(pickRouteArm(inp({ task: t, random: 0.1, parentModel: MODEL_OPUS })).arm, "worker-sonnet-test");
	// the reviewer never takes rule f
	const rv = pickRouteArm(inp({ agent: "reviewer", task: t, random: 0.1 }));
	assert.equal(rv.arm, "reviewer-opus");
	assert.equal(rv.eligible, false);
});

test("routearm f+g: split of one random number keeps exact probabilities (r' = (r-0.5)/0.5)", () => {
	const t = "Then run node --test integrations/pi/tests/*.test.ts.";
	// r' < 0.5  <=>  r < 0.75
	assert.equal(pickRouteArm(inp({ task: t, random: 0.7499999 })).arm, "worker-opus");
	assert.equal(pickRouteArm(inp({ task: t, random: 0.75 })).arm, "worker-inherit");
	assert.equal(pickRouteArm(inp({ task: t, random: BELOW_ONE })).arm, "worker-inherit");
	// a grid count: 50 % sonnet-test, 25 % opus, 25 % inherit
	const n = 100_000;
	const count: Record<string, number> = {};
	for (let k = 0; k < n; k++) {
		const a = pickRouteArm(inp({ task: t, random: (k + 0.5) / n })).arm;
		count[a] = (count[a] ?? 0) + 1;
	}
	assert.deepEqual(count, { "worker-sonnet-test": 50_000, "worker-opus": 25_000, "worker-inherit": 25_000 });
});

test("routearm g: worker and reviewer under a fable parent split at 0.5; thinking stays", () => {
	for (const agent of ["worker", "reviewer"]) {
		const lo = pickRouteArm(inp({ agent, random: 0.4999999 }));
		assert.deepEqual(lo, { arm: `${agent}-opus`, model: MODEL_OPUS, provider: "foundry", thinking: "high", eligible: false });
		const hi = pickRouteArm(inp({ agent, random: 0.5 }));
		assert.deepEqual(hi, { arm: `${agent}-inherit`, model: MODEL_FABLE, provider: "foundry", thinking: "high", eligible: false });
		assert.equal(pickRouteArm(inp({ agent, random: 0, defThinking: "low" })).thinking, "low");
	}
});

test("routearm h: other agents, or a parent that is not fable, give arm inherit", () => {
	assert.equal(pickRouteArm(inp({ agent: "coordinator", random: 0 })).arm, "inherit");
	assert.equal(pickRouteArm(inp({ agent: "worker", parentModel: MODEL_OPUS, random: 0 })).arm, "inherit");
	assert.equal(pickRouteArm(inp({ agent: "reviewer", parentModel: MODEL_SONNET, random: 0 })).arm, "inherit");
	assert.equal(pickRouteArm(inp({ agent: "reviewer", parentModel: undefined, random: 0 })).arm, "inherit");
	const r = pickRouteArm(inp({ agent: "mine", random: 0 }));
	assert.equal(r.model, MODEL_FABLE);
});

test("routearm D8: an exception gives the old behaviour with arm error", () => {
	const env = new Proxy({}, { get() { throw new Error("boom"); } }) as RouteInput["env"];
	const r = pickRouteArm(inp({ agent: "scout", env }));
	assert.deepEqual(r, { arm: "error", model: MODEL_FABLE, provider: "foundry", thinking: "high", eligible: false });
	for (const random of [Number.NaN, -0.1, 1, 2, "0.1" as unknown as number]) {
		assert.equal(pickRouteArm(inp({ agent: "scout", random })).arm, "error", String(random));
	}
	assert.equal(pickRouteArm(null as unknown as RouteInput).arm, "error");
	assert.equal(pickRouteArm(undefined as unknown as RouteInput).arm, "error");
});

test("routearm D4: test-command detection, positive examples", () => {
	for (const t of [
		"pytest", "Run uv run pytest -q.", "bundle exec rspec spec/x_spec.rb", "RSPEC spec", "npx jest", "npx vitest run",
		"npm test", "npm  run  test", "node --test integrations/pi/tests/*.test.ts", "go test ./...", "cargo test",
		"make test", "bundle exec rake", "python -m unittest discover", "./scripts/test.sh", "Run scripts/test.sh now.",
		"PyTest", "(pytest)", "`npm test`",
	]) assert.ok(namesTestCommand(t), t);
});

test("routearm D4: test-command detection, negative examples", () => {
	for (const t of [
		"", "Fix the parser.", "Write a test plan.", "latest contest", "jester", "jestful", "pytests", "mypytest",
		"unittests", "make tests", "go testing", "cargo tests", "npm tester", "nodetest", "node test", "scripts/test.py",
		"bundle executable", "attest", "Test the change.",
	]) assert.ok(!namesTestCommand(t), t);
});

test("routearm D7: routeNote only when the arm changed the model", () => {
	const r = pickRouteArm(inp({ agent: "scout", random: 0.4 }));
	assert.equal(routeNote(r, MODEL_FABLE), `route arm scout-sonnet: model ${MODEL_SONNET} (A/B test; set model to override, APEX_ROUTE_AB=0 to stop)`);
	assert.equal(routeNote(r, MODEL_SONNET), "");
	assert.equal(routeNote(pickRouteArm(inp({ agent: "scout", random: 0 })), MODEL_FABLE), `route arm scout-haiku: model ${MODEL_HAIKU} (A/B test; set model to override, APEX_ROUTE_AB=0 to stop)`);
	assert.equal(routeNote(pickRouteArm(inp({ agent: "scout", random: 0.7 })), MODEL_FABLE), "");
	assert.equal(routeNote({ arm: "none", eligible: false }, undefined), "");
});

test("routearm xval 3x9v: an inherited thinking level that the new model does not accept (max) becomes high; inherit arms keep it", () => {
	const fable = { parentModel: "it-entra-claude-fable-5-2", parentProvider: "foundry", parentThinking: "max" };
	// eligible worker, r < 0.5 -> sonnet
	const a = pickRouteArm(inp({ agent: "worker", task: "run pytest", random: 0.1, ...fable }));
	assert.equal(a.arm, "worker-sonnet-test");
	assert.equal(a.thinking, "high");
	// worker with no test command, r < 0.5 -> opus
	const b = pickRouteArm(inp({ agent: "worker", task: "change the file", random: 0.1, ...fable }));
	assert.equal(b.arm, "worker-opus");
	assert.equal(b.thinking, "high");
	// reviewer -> opus
	const c = pickRouteArm(inp({ agent: "reviewer", task: "review", random: 0.1, ...fable }));
	assert.equal(c.arm, "reviewer-opus");
	assert.equal(c.thinking, "high");
	// the inherit arm keeps the parent model and its level
	const d = pickRouteArm(inp({ agent: "worker", task: "change the file", random: 0.9, ...fable }));
	assert.equal(d.arm, "worker-inherit");
	assert.equal(d.thinking, "max");
	assert.equal(d.model, "it-entra-claude-fable-5-2");
	// a valid level and undefined stay as they are
	assert.equal(pickRouteArm(inp({ agent: "worker", task: "x", random: 0.1, ...fable, parentThinking: "xhigh" })).thinking, "xhigh");
	assert.equal(pickRouteArm(inp({ agent: "worker", task: "x", random: 0.1, ...fable, parentThinking: undefined })).thinking, undefined);
	// scout with a caller level outside the set
	assert.equal(pickRouteArm(inp({ agent: "scout", task: "x", random: 0.1, ...fable, callerThinking: "max" })).thinking, "high");
});

function tin(over: Partial<ThinkInput> = {}): ThinkInput {
	return { agent: "worker", kind: "pi", thinking: "high", random: 0, env: {}, ...over };
}

test("thinkarm: a worker with high, xhigh or max and no caller thinking splits at 0.5 (boundaries)", () => {
	for (const lvl of ["high", "xhigh", "max"]) {
		assert.deepEqual(pickThinkArm(tin({ thinking: lvl, random: 0 })), { arm: "think-medium", thinking: "medium" }, lvl);
		assert.deepEqual(pickThinkArm(tin({ thinking: lvl, random: 0.4999999 })), { arm: "think-medium", thinking: "medium" }, lvl);
		assert.deepEqual(pickThinkArm(tin({ thinking: lvl, random: 0.5 })), { arm: "think-keep", thinking: lvl }, lvl);
		assert.deepEqual(pickThinkArm(tin({ thinking: lvl, random: BELOW_ONE })), { arm: "think-keep", thinking: lvl }, lvl);
	}
	const n = 100_000;
	let med = 0;
	for (let k = 0; k < n; k++) if (pickThinkArm(tin({ random: (k + 0.5) / n })).arm === "think-medium") med++;
	assert.equal(med, 50_000);
});

test("thinkarm: other spawns get arm none and keep the thinking", () => {
	for (const lvl of [undefined, "off", "minimal", "low", "medium"]) {
		assert.deepEqual(pickThinkArm(tin({ thinking: lvl })), { arm: "none", thinking: lvl }, String(lvl));
	}
	for (const agent of ["scout", "reviewer", "coordinator", "xval", "mine"]) {
		assert.deepEqual(pickThinkArm(tin({ agent })), { arm: "none", thinking: "high" }, agent);
	}
	assert.deepEqual(pickThinkArm(tin({ kind: "xval" })), { arm: "none", thinking: "high" });
	// the caller set the thinking
	assert.deepEqual(pickThinkArm(tin({ callerThinking: "high" })), { arm: "none", thinking: "high" });
	assert.deepEqual(pickThinkArm(tin({ callerThinking: "xhigh", thinking: "xhigh" })), { arm: "none", thinking: "xhigh" });
	// APEX_ROUTE_AB=0 stops it; other values keep it on
	assert.deepEqual(pickThinkArm(tin({ env: { APEX_ROUTE_AB: "0" } })), { arm: "none", thinking: "high" });
	assert.equal(pickThinkArm(tin({ env: { APEX_ROUTE_AB: "1" } })).arm, "think-medium");
	// a non-eligible spawn does not need a valid random number
	assert.equal(pickThinkArm(tin({ agent: "scout", random: Number.NaN })).arm, "none");
});

test("thinkarm: the arm follows the model arm output (an opus or inherit worker under fable max)", () => {
	const fable = { parentModel: MODEL_FABLE, parentProvider: "foundry", parentThinking: "max", task: "change the file" };
	const opus = pickRouteArm(inp({ ...fable, random: 0.1 }));
	assert.equal(opus.thinking, "high");
	assert.deepEqual(pickThinkArm(tin({ thinking: opus.thinking, random: 0.2 })), { arm: "think-medium", thinking: "medium" });
	const keep = pickRouteArm(inp({ ...fable, random: 0.9 }));
	assert.deepEqual(pickThinkArm(tin({ thinking: keep.thinking, random: 0.7 })), { arm: "think-keep", thinking: "max" });
});

test("thinkarm: an exception gives arm error and keeps the thinking; never throws", () => {
	for (const random of [Number.NaN, -0.1, 1, 2, "0.1" as unknown as number]) {
		assert.deepEqual(pickThinkArm(tin({ random })), { arm: "error", thinking: "high" }, String(random));
	}
	const env = new Proxy({}, { get() { throw new Error("boom"); } }) as ThinkInput["env"];
	assert.deepEqual(pickThinkArm(tin({ env })), { arm: "error", thinking: "high" });
	assert.equal(pickThinkArm(null as unknown as ThinkInput).arm, "error");
	assert.equal(pickThinkArm(undefined as unknown as ThinkInput).arm, "error");
});

test("thinkarm: thinkNote only for think-medium", () => {
	assert.match(thinkNote({ arm: "think-medium", thinking: "medium" }), /^think arm think-medium: thinking medium \(A\/B test; set thinking to override, APEX_ROUTE_AB=0 to stop\)$/);
	for (const arm of ["think-keep", "none", "error"]) assert.equal(thinkNote({ arm, thinking: "high" }), "", arm);
	assert.equal(thinkNote(undefined as never), "");
});
