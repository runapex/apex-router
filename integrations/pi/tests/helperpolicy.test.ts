import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import {
	HELPER_TIERS, MAX_HELPER_CANDIDATES, MAX_HELPER_CONFIG_BYTES, MAX_HELPER_MODEL_CHARS,
	MAX_HELPER_TASK_CHARS, loadHelperRoutes, pickHelperRoute, resolveHelperRoutes,
	type HelperCandidate, type HelperRoutes,
} from "../lib/helperpolicy.ts";
import { BUILTIN } from "../lib/agentdefs.ts";
import { defaultArgv } from "../lib/agents.ts";
import { MODEL_FABLE, MODEL_OPUS, pickRouteArm, pickThinkArm, type RouteInput } from "../lib/routearm.ts";

const claude: HelperCandidate = { provider: "foundry", model: "it-entra-claude-sonnet-5-5", thinking: "medium", weight: 1 };
const gpt: HelperCandidate = { provider: "foundry-gpt", model: "it-entra-gpt-6-astra", thinking: "high", weight: 1 };
const routes: HelperRoutes = Object.fromEntries(HELPER_TIERS.map(tier => [tier, [claude, gpt]]));
const available = () => ({});
const input = (over: Partial<RouteInput> = {}): RouteInput => ({
	agent: "worker", kind: "pi", task: "Fix the parser.", parentProvider: "foundry",
	parentModel: MODEL_FABLE, parentThinking: "high", random: 0, env: {}, ...over,
});

test("validation keeps only valid candidates and known tiers without defaults", () => {
	for (const raw of [null, undefined, 42, "x", [], true]) assert.deepEqual(resolveHelperRoutes(raw), {});
	const bad = [null, [], {}, { ...gpt, provider: "openai" }, { ...gpt, provider: null },
		...["", " bad", "bad/path", "--model", "a\n", "a".repeat(MAX_HELPER_MODEL_CHARS + 1), 7].map(model => ({ ...gpt, model })),
		...["max", "HIGH", null, 7].map(thinking => ({ ...gpt, thinking })),
		...[0, -1, NaN, Infinity, -Infinity, "1", null, true, 1e400].map(weight => ({ ...gpt, weight }))];
	for (const c of bad) assert.deepEqual(resolveHelperRoutes({ worker: [c, gpt] }), { worker: [gpt] });
	assert.deepEqual(resolveHelperRoutes({ worker: [claude, gpt], unknown: [gpt], xval: [gpt] }), { worker: [claude, gpt] });
	assert.deepEqual(resolveHelperRoutes({ scout: [], worker: "bad" }), {});
	for (const thinking of [undefined, "off", "minimal", "low", "medium", "high", "xhigh"]) {
		assert.equal(resolveHelperRoutes({ scout: [{ ...gpt, thinking }] }).scout?.length, 1);
	}
	assert.equal(resolveHelperRoutes({ scout: [{ ...gpt, model: "a".repeat(MAX_HELPER_MODEL_CHARS) }] }).scout?.length, 1);
	assert.equal(resolveHelperRoutes({ scout: Array(MAX_HELPER_CANDIDATES).fill(gpt) }).scout?.length, MAX_HELPER_CANDIDATES);
	assert.deepEqual(resolveHelperRoutes({ scout: Array(MAX_HELPER_CANDIDATES + 1).fill(gpt), worker: [claude] }), { worker: [claude] });
	assert.deepEqual(resolveHelperRoutes(new Proxy({}, { get() { throw new RangeError("bad"); } })), {});
});

test("configuration reads are bounded and preserve valid values after a file round trip", () => {
	const dir = mkdtempSync(join(tmpdir(), "helper-policy-"));
	try {
		const path = join(dir, "models.json");
		const body = JSON.stringify({ helper_routes: routes });
		writeFileSync(path, body);
		assert.deepEqual(loadHelperRoutes(path), routes);
		writeFileSync(path, body + " ".repeat(MAX_HELPER_CONFIG_BYTES - Buffer.byteLength(body)));
		assert.deepEqual(loadHelperRoutes(path), routes);
		writeFileSync(path, body + " ".repeat(MAX_HELPER_CONFIG_BYTES - Buffer.byteLength(body) + 1));
		assert.deepEqual(loadHelperRoutes(path), {});
		for (const body of ["{", "null", "[]", "42", "{}", '{"helper_routes":null}']) {
			writeFileSync(path, body);
			assert.deepEqual(loadHelperRoutes(path), {});
		}
		assert.deepEqual(loadHelperRoutes(join(dir, "missing")), {});
		assert.deepEqual(loadHelperRoutes(dir), {});
		assert.deepEqual(loadHelperRoutes("x", () => { throw new Error("read failed"); }), {});
		assert.deepEqual(loadHelperRoutes("x", () => "é".repeat(MAX_HELPER_CONFIG_BYTES)), {});
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});

test("equal weights split at one half for each tier and each parent provider", () => {
	for (const parentProvider of ["foundry", "foundry-gpt"]) {
		for (const agent of ["scout", "worker", "reviewer"]) {
			for (const task of ["Fix code.", "Run node --test tests/parser.test.ts."]) {
				for (const random of [0, 0.5 - Number.EPSILON, 0.5, 1 - Number.EPSILON / 2]) {
					const r = pickHelperRoute(input({ parentProvider, agent, task, random }), routes, available)!;
					const c = random < 0.5 ? claude : gpt;
					const tier = agent === "worker" && task.includes("--test") ? "worker-test" : agent;
					assert.deepEqual(r, { arm: `helper-${tier}-${c.provider}-${c.model}`, model: c.model,
						provider: c.provider, thinking: c.thinking, eligible: tier === "worker-test" });
				}
			}
		}
	}
});

test("unequal and extreme finite weights use the existing draw without overflow", () => {
	for (const weight of [1, Number.MAX_VALUE / 4]) {
		const unequal = { worker: [{ ...claude, weight }, { ...gpt, weight: weight * 3 }] };
		for (const random of [0, 0.25 - Number.EPSILON, 0.25, 0.999]) {
			assert.equal(pickHelperRoute(input({ random }), unequal, available)?.model, random < 0.25 ? claude.model : gpt.model);
		}
	}
	const huge = { worker: [{ ...claude, weight: Number.MAX_VALUE }, { ...gpt, weight: Number.MAX_VALUE }] };
	assert.equal(pickHelperRoute(input({ random: 0.5 }), huge, available)?.model, gpt.model);
	const tiny = { worker: [{ ...claude, weight: Number.MIN_VALUE }, { ...gpt, weight: Number.MIN_VALUE }] };
	assert.equal(pickHelperRoute(input({ random: 0.5 }), tiny, available)?.model, gpt.model);
});

test("test-command word boundaries select only the worker_test tier", () => {
	for (const task of ["pytest", "npm test", "node --test", "go test", "cargo test", "Run RSpec."]) {
		assert.match(pickHelperRoute(input({ task }), routes, available)!.arm, /^helper-worker-test-/);
		assert.match(pickHelperRoute(input({ agent: "reviewer", task }), routes, available)!.arm, /^helper-reviewer-/);
	}
	for (const task of ["pytestish", "mypytest", "node --testing", "npm tests", "Fix the tests."]) {
		assert.match(pickHelperRoute(input({ task }), routes, available)!.arm, /^helper-worker-foundry-/);
	}
	assert.equal(pickHelperRoute(input({ task: "pytest" }), { worker: [claude] }, available), undefined);
});

test("unavailable candidates are removed and exact provider/model pairs go to the registry", () => {
	const seen: string[][] = [];
	const find = (provider: string, model: string) => {
		seen.push([provider, model]);
		return provider === gpt.provider && model === gpt.model ? gpt : undefined;
	};
	assert.equal(pickHelperRoute(input(), routes, find)?.model, gpt.model);
	assert.deepEqual(seen, [[claude.provider, claude.model], [gpt.provider, gpt.model]]);
	assert.equal(pickHelperRoute(input(), routes, () => undefined), undefined);
	assert.equal(pickHelperRoute(input(), routes, () => { throw new Error("registry failed"); }), undefined);
	assert.equal(pickHelperRoute(input(), routes, (p) => { if (p === claude.provider) throw new Error("missing"); return gpt; })?.provider, gpt.provider);
	const shared = { worker: [claude, { ...gpt, model: claude.model }] };
	assert.equal(pickHelperRoute(input(), shared, p => p === gpt.provider)?.provider, gpt.provider);
});

test("observer records probability and unavailable candidates without changing selection", () => {
	let observed: any;
	const weighted = { worker: [{ ...claude, weight: 1 }, { ...gpt, weight: 3 }] };
	const selected = pickHelperRoute(input({ random: 0.5 }), weighted, available, selection => {
		observed = selection;
		selection.selected.model = "observer-change";
	});
	assert.equal(selected?.model, gpt.model);
	assert.deepEqual(observed.eligibleCandidates, weighted.worker);
	assert.equal(observed.tier, "worker");
	assert.equal(observed.selectedProbability, 0.75);
	let unavailable: any;
	assert.equal(pickHelperRoute(input(), weighted, provider => provider === gpt.provider, selection => { unavailable = selection; })?.model, gpt.model);
	assert.deepEqual(unavailable.eligibleCandidates, [{ ...gpt, weight: 3 }]);
	assert.equal(unavailable.selectedProbability, 1);
	assert.equal(pickHelperRoute(input(), routes, available, () => { throw new Error("audit unavailable"); })?.model, claude.model);
	let observerCalled = false;
	assert.equal(pickHelperRoute(input(), routes, () => undefined, () => { observerCalled = true; }), undefined);
	assert.equal(observerCalled, false);
});

test("caller and definition thinking win over candidate thinking", () => {
	for (const callerThinking of ["off", "minimal", "low", "medium", "high", "xhigh"]) {
		assert.equal(pickHelperRoute(input({ callerThinking, defThinking: "low" }), routes, available)?.thinking, callerThinking);
	}
	assert.equal(pickHelperRoute(input({ defThinking: "low" }), routes, available)?.thinking, "low");
	assert.equal(pickHelperRoute(input(), { worker: [{ ...claude, thinking: undefined }] }, available)?.thinking, "high");
	assert.equal(pickHelperRoute(input({ parentThinking: "max" }), { worker: [{ ...claude, thinking: undefined }] }, available)?.thinking, "high");
});

test("gates, bounded tasks, and malformed inputs keep legacy fallback", () => {
	for (const over of [
		{ kind: "xval" }, { kind: "other" }, { env: { APEX_ROUTE_AB: "0" } },
		{ callerModel: "explicit" }, { callerProvider: "explicit" }, { defModel: "explicit" }, { defProvider: "explicit" },
		{ callerModel: "" }, { callerProvider: "" }, { agent: "coordinator" }, { agent: "worker_test" },
		{ parentProvider: "openai" }, { parentProvider: undefined }, { task: "x".repeat(MAX_HELPER_TASK_CHARS + 1) },
		...[NaN, Infinity, -Infinity, -0.1, 1, "0", null, {}].map(random => ({ random })),
		{ task: null },
	]) {
		assert.equal(pickHelperRoute(input(over as Partial<RouteInput>), routes, available), undefined);
	}
	assert.ok(pickHelperRoute(input({ task: "x".repeat(MAX_HELPER_TASK_CHARS) }), routes, available));
	assert.equal(pickHelperRoute(null as never, routes, available), undefined);
	assert.equal(pickHelperRoute(input(), new Proxy({}, { get() { throw new Error("bad"); } }), available), undefined);
	for (const agent of ["scout", "worker", "reviewer", "xval", "coordinator"]) {
		for (const parentProvider of ["foundry", "foundry-gpt", "other"]) {
			for (const random of [0, 0.34, 0.5, 0.67, 0.999]) {
				const i = input({ agent, parentProvider, random, kind: agent === "xval" ? "xval" : "pi" });
				const baseline = pickRouteArm(i);
				assert.deepEqual(pickHelperRoute(i, {}, available) ?? pickRouteArm(i), baseline);
				assert.deepEqual(pickHelperRoute(i, routes, () => undefined) ?? pickRouteArm(i), baseline);
				const off = { ...i, env: { APEX_ROUTE_AB: "0" } };
				assert.deepEqual(pickHelperRoute(off, routes, available) ?? pickRouteArm(off), pickRouteArm(off));
			}
		}
	}
});

test("shipped overlay gives equal family shares and task-sized thinking", () => {
	const raw = JSON.parse(readFileSync(new URL("../registry-overlay.helpers.json", import.meta.url), "utf8")).helper_routes;
	const configured = resolveHelperRoutes(raw);
	assert.deepEqual(configured, raw);
	assert.deepEqual(Object.keys(configured), [...HELPER_TIERS]);
	for (const parentProvider of ["foundry", "foundry-gpt"]) {
		for (const tier of HELPER_TIERS) {
			const agent = tier === "worker_test" ? "worker" : tier;
			const task = tier === "worker_test" ? "Run node --test." : "Do the task.";
			const counts = { foundry: 0, "foundry-gpt": 0 };
			const level = tier === "scout" ? "low" : tier === "reviewer" ? "high" : "medium";
			assert.equal(configured[tier]!.length, 2);
			assert.ok(configured[tier]!.every(c => c.weight === 1));
			for (let n = 0; n < 1000; n++) {
				const r = pickHelperRoute(input({ agent, task, parentProvider, random: (n + 0.5) / 1000 }), configured, available)!;
				counts[r.provider as keyof typeof counts]++;
				assert.equal(r.thinking, level);
				assert.match(r.arm, /^helper-/);
				assert.equal(pickThinkArm({ agent, kind: "pi", thinking: r.thinking, random: 0, env: {} }).arm, "none");
			}
			assert.deepEqual(counts, { foundry: 500, "foundry-gpt": 500 });
		}
	}
});

// Load the actual extension with host-package and manager seams. No process or home-folder write runs.
test("actual agent_spawn wiring keeps model pairs, xval selection, and all five route draws", async t => {
	const dir = mkdtempSync(join(tmpdir(), "helper-wiring-"));
	const path = join(dir, "models.json");
	const state: any = { specs: [], defs: BUILTIN, defaultArgv, root: dir, writes: [], writeCount: 0 };
	mkdirSync(join(dir, "mock"));
	(globalThis as any).__helperPolicyTest = state;
	const agentsUrl = new URL("../lib/agents.ts", import.meta.url).href;
	const defsUrl = new URL("../lib/agentdefs.ts", import.meta.url).href;
	const recordUrl = new URL("../lib/helperrecord.ts", import.meta.url).href;
	const routeUrl = new URL("../lib/routearm.ts", import.meta.url).href;
	const sources: Record<string, string> = {
		"helper:ai": 'export const Type = new Proxy({}, { get: () => () => ({}) });',
		"helper:tui": 'export const matchesKey = () => false; export const truncateToWidth = s => s; export const visibleWidth = s => s.length;',
		"helper:defs": `export * from ${JSON.stringify(defsUrl)}; export const loadAgents = () => globalThis.__helperPolicyTest.defs;`,
		"helper:record": `export * from ${JSON.stringify(recordUrl)};
			import { writeHelperRouteRecord as write } from ${JSON.stringify(recordUrl)};
			export const writeHelperRouteRecord = (...args) => {
				const state = globalThis.__helperPolicyTest;
				state.writeCount++;
				const pending = state.failWrite ? Promise.resolve(false) : write(...args);
				state.writes.push(pending); return pending;
			};`,
		"helper:routearm": `export * from ${JSON.stringify(routeUrl)};
			import { legacyRoute as legacy } from ${JSON.stringify(routeUrl)};
			export const legacyRoute = (...args) => {
				if (globalThis.__helperPolicyTest.failLegacy) throw new Error("legacy failed");
				return legacy(...args);
			};`,
		"helper:agents": `export * from ${JSON.stringify(agentsUrl)};
			export const spawnGate = () => ({ allow: true, warnings: [] });
			export class JobManager {
				root = globalThis.__helperPolicyTest.root;
				list() { return []; }
				stop() {}
				spawn(spec) {
					const state = globalThis.__helperPolicyTest; state.specs.push(spec);
					const meta = { id: "mock", agent: spec.agent, kind: spec.kind, state: "running", created: Date.now(), usage: { turns: 0, cost: 0 } };
					meta.argv = state.defaultArgv(spec, { session_id: "test" }, "/nonexistent");
					state.argv = meta.argv; return meta;
				}
			}`,
	};
	const hooks = registerHooks({
		resolve(specifier, context, next) {
			let url: string | undefined;
			if (specifier === "@earendil-works/pi-ai") url = "helper:ai";
			if (specifier === "@earendil-works/pi-tui") url = "helper:tui";
			if (context.parentURL?.includes("/apex-agents.ts")) {
				if (specifier === "./lib/agents.ts") url = "helper:agents";
				if (specifier === "./lib/agentdefs.ts") url = "helper:defs";
				if (specifier === "./lib/helperrecord.ts") url = "helper:record";
				if (specifier === "./lib/routearm.ts") url = "helper:routearm";
			}
			return url ? { url, shortCircuit: true } : next(specifier, context);
		},
		load(url, context, next) {
			return sources[url] ? { format: "module", source: sources[url], shortCircuit: true } : next(url, context);
		},
	});
	t.after(() => { hooks.deregister(); delete (globalThis as any).__helperPolicyTest; rmSync(dir, { recursive: true, force: true }); });
	const saved = new Map<string, string | undefined>();
	const setEnv = (key: string, value: string | undefined) => {
		if (!saved.has(key)) saved.set(key, process.env[key]);
		if (value === undefined) delete process.env[key];
		else process.env[key] = value;
	};
	t.after(() => { for (const [key, value] of saved) setEnv(key, value); });
	for (const [key, value] of Object.entries({ APEX_AGENT_DEPTH: "0", APEX_AGENT_MAX_DEPTH: "1", APEX_MODEL_REGISTRY: path, APEX_CLASSIFIER: "0" })) setEnv(key, value);
	for (const key of ["APEX_AGENT_JOB", "APEX_AGENT_TURN_STEER", "APEX_ROUTE_AB"]) setEnv(key, undefined);
	const { default: install } = await import("../apex-agents.ts");
	const tools: Record<string, any> = {};
	install({ on() {}, registerTool(tool: any) { tools[tool.name] = tool; }, registerShortcut() {}, registerCommand() {} } as any);
	let lookup = available as (provider: string, model: string) => unknown;
	const ctx: any = { cwd: dir, model: { provider: "foundry-gpt", id: gpt.model }, thinkingLevel: "high", modelRegistry: { find: (p: string, m: string) => lookup(p, m) } };
	const draws = [0.5, 0.1, 0.9, 0.1, 0.9];
	let draw = 0;
	t.mock.method(Math, "random", () => { assert.ok(draw < draws.length, "no additional draw"); return draws[draw++]; });
	const spawn = async (params: any = {}) => {
		draw = 0;
		const result = await tools.agent_spawn.execute("id", { task: "Fix parser.", ...params }, undefined, undefined, ctx);
		await Promise.all(state.writes.splice(0));
		assert.equal(draw, 5);
		assert.equal(result.details.id, "mock");
		return state.specs.at(-1);
	};
	writeFileSync(path, JSON.stringify({ helper_routes: routes }));
	const selected = await spawn();
	assert.deepEqual([selected.model, selected.provider, selected.thinking], [gpt.model, gpt.provider, "medium"]);
	assert.deepEqual([selected.think_arm, selected.turn_arm, selected.tool_arm], ["think-medium", "turn-keep", "tool-limit"]);
	assert.ok(state.argv.includes(gpt.model));
	assert.equal(state.argv[state.argv.indexOf("--provider") + 1], gpt.provider);
	const audit = JSON.parse(readFileSync(join(dir, "mock", "helper-route.json"), "utf8"));
	assert.equal(audit.schema, "apex.helper-route.v1");
	assert.match(audit.code_sha256, /^[a-f0-9]{64}$/);
	assert.equal(audit.selected_probability, 0.5);
	assert.deepEqual(audit.selected, { model: gpt.model, provider: gpt.provider, thinking: "medium" });
	state.failWrite = true;
	assert.match((await spawn()).route_arm, /^helper-worker-/);
	state.failWrite = false;
	const count = state.writeCount;
	state.failLegacy = true;
	assert.equal((await spawn()).route_arm, "error");
	assert.equal(state.writeCount, count);
	state.failLegacy = false;
	draws[0] = 0.5 - Number.EPSILON;
	const claudeSelected = await spawn({ thinking: "off" });
	assert.deepEqual([claudeSelected.model, claudeSelected.provider, claudeSelected.thinking], [claude.model, claude.provider, "off"]);
	assert.equal(state.argv[state.argv.indexOf("--provider") + 1], claude.provider);
	assert.equal(state.argv[state.argv.indexOf("--model") + 1], claude.model);
	draws[0] = 0.5;
	assert.match((await spawn({ agent: "scout" })).route_arm, /^helper-scout-/);
	const testWorker = await spawn({ task: "Run node --test parser.test.ts." });
	assert.match(testWorker.route_arm, /^helper-worker-test-/);
	assert.equal(testWorker.route_eligible, true);
	assert.equal((await spawn({ thinking: "xhigh" })).thinking, "xhigh");
	const explicit = await spawn({ model: "explicit-model", provider: "explicit-provider" });
	assert.deepEqual([explicit.model, explicit.provider, explicit.route_arm], ["explicit-model", "explicit-provider", "explicit"]);
	const providerOnly = await spawn({ provider: "explicit-provider" });
	assert.deepEqual([providerOnly.model, providerOnly.provider], [gpt.model, "explicit-provider"]);
	state.defs = BUILTIN.map(d => d.name === "worker" ? { ...d, model: "definition-model", provider: "definition-provider" } : d);
	const defined = await spawn();
	assert.deepEqual([defined.model, defined.provider], ["definition-model", "definition-provider"]);
	state.defs = BUILTIN;
	ctx.model = { provider: "foundry", id: MODEL_FABLE };
	const reviewer = await spawn({ agent: "reviewer" });
	assert.deepEqual([reviewer.model, reviewer.provider], [gpt.model, gpt.provider]);
	ctx.model = { provider: gpt.provider, id: gpt.model };
	const xval = await spawn({ agent: "xval", xclass: "X2" });
	assert.deepEqual([xval.model, xval.review_backend, xval.route_arm], [MODEL_OPUS, "pi-claude", "none"]);
	assert.equal((await spawn({ agent: "xval", xclass: "X2", model: "explicit-gpt" })).model, "explicit-gpt");
	ctx.model = { provider: claude.provider, id: claude.model };
	const gptReview = await spawn({ agent: "xval", xclass: "X2" });
	assert.deepEqual([gptReview.model, gptReview.review_backend, gptReview.route_arm], [undefined, "codex", "none"]);
	ctx.model = { provider: gpt.provider, id: gpt.model };
	for (const body of ["{}", "{bad-json", JSON.stringify({ helper_routes: { worker: [{ ...gpt, weight: 0 }] } })]) {
		writeFileSync(path, body);
		assert.equal((await spawn()).route_arm, pickRouteArm(input({ parentProvider: gpt.provider, parentModel: gpt.model, random: draws[0] })).arm);
	}
	writeFileSync(path, JSON.stringify({ helper_routes: routes }));
	lookup = () => undefined;
	assert.equal((await spawn()).route_arm, "gptmain-worker-inherit");
	lookup = () => { throw new Error("registry unavailable"); };
	assert.equal((await spawn()).route_arm, "gptmain-worker-inherit");
	lookup = available;
	setEnv("APEX_ROUTE_AB", "0");
	assert.equal((await spawn()).route_arm, "off");
});
