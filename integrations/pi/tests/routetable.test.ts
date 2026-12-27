// node --test integrations/pi/tests/routetable.test.ts — route table as data (models.json route_arms).
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import {
	DEFAULT_ROUTE_TABLE, MODEL_FABLE, MODEL_HAIKU, MODEL_OPUS, MODEL_SONNET, P_GPT_OPUS, P_OPUS, P_SCOUT_HAIKU, P_SCOUT_SONNET, P_NOTES, P_THINK_MEDIUM, P_TOOL_LIMIT, P_TURN_STEER, P_WORKER_SONNET_TEST,
	pickRouteArm, pickThinkArm, resolveRouteTable, type RouteInput,
} from "../lib/routearm.ts";
import { loadRouteTable, registryPath } from "../lib/routetable.ts";

const REPO = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");

function inp(over: Partial<RouteInput> = {}): RouteInput {
	return {
		agent: "worker", kind: "pi", task: "Fix the parser.",
		parentModel: MODEL_FABLE, parentProvider: "foundry", parentThinking: "high",
		random: 0, env: {}, ...over,
	};
}

test("routetable: the TypeScript defaults are equal to model_registry.DEFAULTS['route_arms'] (Python)", () => {
	const out = execFileSync("python3", ["-c", "import json; from apex_router.model_registry import DEFAULTS; print(json.dumps(DEFAULTS['route_arms']))"], {
		encoding: "utf8", env: { ...process.env, PYTHONPATH: join(REPO, "src") },
	});
	assert.deepEqual(JSON.parse(out), { ...DEFAULT_ROUTE_TABLE });
});

test("routetable: the built-in table uses the old constants", () => {
	assert.deepEqual({ ...DEFAULT_ROUTE_TABLE }, {
		model_sonnet: MODEL_SONNET, model_opus: MODEL_OPUS, model_fable: MODEL_FABLE, model_haiku: MODEL_HAIKU,
		scout_haiku: P_SCOUT_HAIKU, scout_sonnet: P_SCOUT_SONNET, worker_sonnet_test: P_WORKER_SONNET_TEST, heavy_opus: P_OPUS, gpt_heavy_opus: P_GPT_OPUS, worker_think_medium: P_THINK_MEDIUM,
		worker_turn_steer: P_TURN_STEER, worker_tool_limit: P_TOOL_LIMIT, worker_notes: P_NOTES,
	});
	assert.ok(Object.isFrozen(DEFAULT_ROUTE_TABLE));
});

test("routetable: resolveRouteTable keeps good fields and uses the built-in value for each bad or missing field", () => {
	for (const raw of [undefined, null, 1, "x", true, [], [0.1]]) assert.deepEqual(resolveRouteTable(raw), { ...DEFAULT_ROUTE_TABLE }, JSON.stringify(raw));
	const good = { model_sonnet: "s", model_opus: "o", model_fable: "f", model_haiku: "h", scout_haiku: 0.5, scout_sonnet: 0, worker_sonnet_test: 1, heavy_opus: 0.25, gpt_heavy_opus: 0.6, worker_think_medium: 0.75, worker_turn_steer: 0.1, worker_tool_limit: 0.2, worker_notes: 0.3 };
	assert.deepEqual(resolveRouteTable(good), good);
	const bad = {
		model_sonnet: "", model_opus: "   ", model_fable: 42, model_haiku: "",
		scout_haiku: 1.01, scout_sonnet: -0.1, worker_sonnet_test: 1.0001, heavy_opus: "0.2", gpt_heavy_opus: 1.2, worker_think_medium: Number.NaN, worker_turn_steer: 1.5, worker_tool_limit: -1, worker_notes: 2,
	};
	assert.deepEqual(resolveRouteTable(bad), { ...DEFAULT_ROUTE_TABLE });
	for (const v of [Number.POSITIVE_INFINITY, null, true, [0.5], { v: 0.5 }]) {
		assert.equal(resolveRouteTable({ heavy_opus: v }).heavy_opus, P_OPUS, String(v));
	}
	assert.deepEqual(resolveRouteTable({ heavy_opus: 0.1, extra: "ignored" }), { ...DEFAULT_ROUTE_TABLE, heavy_opus: 0.1 });
	const evil = new Proxy({}, { get() { throw new Error("boom"); } });
	assert.deepEqual(resolveRouteTable(evil), { ...DEFAULT_ROUTE_TABLE });
	// the result is a new object (a caller cannot change the built-in table)
	const t = resolveRouteTable(undefined);
	t.heavy_opus = 0.9;
	assert.equal(DEFAULT_ROUTE_TABLE.heavy_opus, P_OPUS);
});

test("routetable: loadRouteTable reads route_arms; a read failure, bad JSON or a bad shape gives the built-in table", () => {
	const dir = mkdtempSync(join(tmpdir(), "routetable-"));
	try {
		const p = join(dir, "models.json");
		assert.deepEqual(loadRouteTable(join(dir, "missing.json")), { ...DEFAULT_ROUTE_TABLE });
		writeFileSync(p, "{not json");
		assert.deepEqual(loadRouteTable(p), { ...DEFAULT_ROUTE_TABLE });
		for (const body of ["null", "[]", "42", "{}", "{\"route_arms\": null}", "{\"route_arms\": [1]}", "{\"route_arms\": \"x\"}"]) {
			writeFileSync(p, body);
			assert.deepEqual(loadRouteTable(p), { ...DEFAULT_ROUTE_TABLE }, body);
		}
		writeFileSync(p, JSON.stringify({ tiers: {}, route_arms: { heavy_opus: 0.2, model_opus: "my-opus", scout_sonnet: 2, model_sonnet: "" } }));
		assert.deepEqual(loadRouteTable(p), { ...DEFAULT_ROUTE_TABLE, heavy_opus: 0.2, model_opus: "my-opus" });
		assert.deepEqual(loadRouteTable("x", () => { throw new Error("EACCES"); }), { ...DEFAULT_ROUTE_TABLE });
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});

test("routetable: registryPath honours APEX_MODEL_REGISTRY", () => {
	assert.equal(registryPath({ APEX_MODEL_REGISTRY: "/tmp/x.json" }), "/tmp/x.json");
	assert.match(registryPath({}), /\.apex-router\/models\.json$/);
	assert.match(registryPath({ APEX_MODEL_REGISTRY: "" }), /\.apex-router\/models\.json$/);
});

test("routetable: pickRouteArm and pickThinkArm use the table; a bad table field gives the built-in value", () => {
	const t = { model_sonnet: "S", model_opus: "O", scout_haiku: 0, scout_sonnet: 0.2, worker_sonnet_test: 0.1, heavy_opus: 0.3, worker_think_medium: 0.9 };
	// scout boundary 0.2
	assert.deepEqual(pickRouteArm(inp({ agent: "scout", random: 0.1999999 }), t), { arm: "scout-sonnet", model: "S", provider: "foundry", thinking: "medium", eligible: false });
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.2 }), t).arm, "scout-inherit");
	// eligible worker: f below 0.1, then r' = (r - 0.1) / 0.9 against 0.3, so the opus edge is r = 0.37
	const task = "run pytest";
	assert.equal(pickRouteArm(inp({ task, random: 0.0999999 }), t).model, "S");
	assert.equal(pickRouteArm(inp({ task, random: 0.1 }), t).model, "O");
	assert.equal(pickRouteArm(inp({ task, random: 0.3699999 }), t).arm, "worker-opus");
	assert.equal(pickRouteArm(inp({ task, random: 0.3700001 }), t).arm, "worker-inherit");
	// a parent model equal to model_fable counts as fable
	assert.equal(pickRouteArm(inp({ random: 0, parentModel: "my-top" }), { model_fable: "my-top" }).arm, "worker-opus");
	assert.equal(pickRouteArm(inp({ random: 0, parentModel: "my-top" })).arm, "inherit");
	// probability 0 and 1
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0 }), { scout_haiku: 0, scout_sonnet: 0 }).arm, "scout-inherit");
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.9999 }), { scout_sonnet: 1 }).arm, "scout-sonnet");
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.9999 }), { scout_haiku: 1 }).arm, "scout-haiku");
	assert.equal(pickRouteArm(inp({ task, random: 0.9999 }), { worker_sonnet_test: 1 }).arm, "worker-sonnet-test");
	// bad fields: the built-in values
	const bad = { scout_sonnet: 7, model_sonnet: "", scout_haiku: -1, model_haiku: 3 } as never;
	for (const random of [0.1, 0.4999999, 0.6699999, 0.67]) {
		assert.deepEqual(pickRouteArm(inp({ agent: "scout", random }), bad), pickRouteArm(inp({ agent: "scout", random })), String(random));
	}
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.1 }), null).model, MODEL_HAIKU);
	assert.equal(pickRouteArm(inp({ agent: "scout", random: 0.4 }), null).model, MODEL_SONNET);
	// thinking arm boundary 0.9
	const tin = { agent: "worker", kind: "pi", thinking: "high", env: {} };
	assert.equal(pickThinkArm({ ...tin, random: 0.8999999 }, t).arm, "think-medium");
	assert.equal(pickThinkArm({ ...tin, random: 0.9 }, t).arm, "think-keep");
	assert.equal(pickThinkArm({ ...tin, random: 0.5 }, { worker_think_medium: -1 }).arm, "think-keep");
	assert.equal(pickThinkArm({ ...tin, random: 0.4999999 }, { worker_think_medium: "x" } as never).arm, "think-medium");
});
