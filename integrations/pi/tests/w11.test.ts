import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import ext from "../apex-w11.ts";
import { ARM_ENTRY, END_ENTRY, armLine, detectReview, pickArm, requestMetrics, storedAssignment } from "../lib/w11.ts";

// Hosts come from local config (lib/hosts.ts). Tests use example.invalid only and never read the real file.
process.env.APEX_HOSTS_FILE = join(mkdtempSync(join(tmpdir(), "w11-hosts-")), "hosts.json");
process.env.APEX_STASH_URL = "https://stash.example.invalid";
const url = "https://stash.example.invalid/projects/EYE/repos/avenger/pull-requests/42/overview";
const remote = "ssh://git@stash.example.invalid:7999/eye/avenger.git";

test("detect URL or PR number plus review words; reject unrelated and ambiguous prompts", () => {
	assert.equal(detectReview(url), "EYE/avenger#42");
	assert.equal(detectReview("Review PR 42", remote), "EYE/avenger#42");
	assert.equal(detectReview("PR 42 verdict", "https://stash.example.invalid/scm/eye/avenger.git"), "EYE/avenger#42");
	for (const prompt of ["Fix PR 42", "Review PR 42 and PR 43", "Review PR 42", "https://stash.example.invalid.evil/projects/EYE/repos/avenger/pull-requests/42"]) {
		assert.equal(detectReview(prompt), undefined);
	}
	assert.equal(detectReview(`${url} https://stash.example.invalid/projects/EYE/repos/thor/pull-requests/42`), undefined);
});

test("no configured Stash host: no detection; the hosts file is read when the env is not set", () => {
	assert.equal(detectReview(url, remote, ""), undefined);
	assert.equal(detectReview("Review PR 42", remote, ""), undefined);
	const previous = process.env.APEX_STASH_URL;
	try {
		delete process.env.APEX_STASH_URL;
		assert.equal(detectReview(url), undefined);
		writeFileSync(process.env.APEX_HOSTS_FILE!, JSON.stringify({ stash: "stash.example.invalid" }));
		assert.equal(detectReview(url), "EYE/avenger#42");
		assert.equal(detectReview(url, "", "other.example.invalid"), undefined);
		writeFileSync(process.env.APEX_HOSTS_FILE!, "{bad json");
		assert.equal(detectReview(url), undefined);
	} finally {
		process.env.APEX_STASH_URL = previous;
	}
});

test("independent random split and one prompt line for each arm", () => {
	assert.equal(pickArm(0), "solo");
	assert.equal(pickArm(0.499), "solo");
	assert.equal(pickArm(0.5), "spawn");
	assert.equal(pickArm(0.999), "spawn");
	assert.throws(() => pickArm(NaN));
	assert.match(armLine("solo"), /pr-bundle.*except the required xval/);
	assert.match(armLine("spawn"), /scouts.*at once.*verdict/);
	assert.equal(armLine("solo").split("\n").length, 1);
});

function harness(entries: any[] = []) {
	const handlers: Record<string, any> = {};
	const pi: any = {
		on: (name: string, fn: any) => handlers[name] = fn,
		appendEntry: (customType: string, data: any) => entries.push({ type: "custom", customType, data }),
		exec: async () => ({ code: 0, stdout: remote }),
	};
	const ctx: any = { cwd: "/srv/x", sessionManager: { getBranch: () => entries } };
	ext(pi);
	return { handlers, entries, ctx };
}

const event = { messageType: "user", prompt: url, systemPrompt: "base" };
const user = (id: string) => ({ type: "message", id, message: { role: "user", content: url } });

test("default off, main-only, custom runs and non-review requests stay unchanged", async () => {
	const previous = { ...process.env };
	try {
		delete process.env.APEX_W11;
		delete process.env.APEX_AGENT_JOB;
		delete process.env.APEX_AGENT_DEPTH;
		const h = harness([user("u1")]);
		assert.equal(await h.handlers.before_agent_start(event, h.ctx), undefined);
		process.env.APEX_W11 = "1";
		process.env.APEX_AGENT_JOB = "child";
		assert.equal(await h.handlers.before_agent_start(event, h.ctx), undefined);
		delete process.env.APEX_AGENT_JOB;
		process.env.APEX_AGENT_DEPTH = "1";
		assert.equal(await h.handlers.before_agent_start(event, h.ctx), undefined);
		delete process.env.APEX_AGENT_DEPTH;
		assert.equal(await h.handlers.before_agent_start({ ...event, messageType: "custom" }, h.ctx), undefined);
		assert.equal(await h.handlers.before_agent_start({ ...event, prompt: "Fix code" }, h.ctx), undefined);
		assert.equal(h.entries.length, 1);
	} finally { process.env = previous; }
});

test("store before the user message; reload reads the arm; settlement ends one request; next request draws again", async () => {
	const previous = { ...process.env };
	try {
		process.env.APEX_W11 = "1";
		delete process.env.APEX_AGENT_JOB;
		delete process.env.APEX_AGENT_DEPTH;
		const h = harness();
		const first = await h.handlers.before_agent_start(event, h.ctx);
		const data = h.entries[0].data;
		assert.equal(h.entries[0].customType, ARM_ENTRY);
		assert.equal(data.pr_key, "EYE/avenger#42");
		assert.equal(first.systemPrompt, `base\n${armLine(data.arm)}`);
		assert.deepEqual(Object.keys(data).sort(), ["arm", "pr_key", "request", "schema", "started"]);
		const file = join(mkdtempSync(join(tmpdir(), "w11-")), "session.jsonl");
		writeFileSync(file, h.entries.map(e => JSON.stringify(e)).join("\n"));
		const loaded = readFileSync(file, "utf8").split("\n").map(s => JSON.parse(s));
		assert.deepEqual(loaded, h.entries);
		assert.deepEqual(storedAssignment(harness(loaded).entries, data.request), data);
		const r = h;
		assert.equal(r.entries.length, 1);
		r.entries.push(user("u1"));
		r.entries.push({ type: "message", message: { role: "assistant", usage: { cost: { total: 0.5 } } } });
		await r.handlers.agent_settled({ aborted: false }, r.ctx);
		assert.equal(r.entries.at(-1).customType, END_ENTRY);
		assert.equal(r.entries.at(-1).data.main_cost_usd, 0.5);
		assert.equal(r.entries.length, 4);
		assert.ok(await r.handlers.before_agent_start(event, r.ctx));
		assert.equal(r.entries.length, 5);
		assert.notEqual(r.entries.at(-1).data.request, data.request);
	} finally { process.env = previous; }
});

test("metrics exclude previous costs; collect child ids once; unknown usage stays unknown", () => {
	const a: any = { schema: 1, request: "u", arm: "spawn", pr_key: "EYE/x#1", started: 100 };
	const entries: any[] = [
		{ message: { role: "assistant", usage: { cost: { total: 99 } } } },
		{ type: "custom", customType: ARM_ENTRY, data: a },
		{ message: { role: "assistant", usage: { cost: { total: 2 } } } },
		{ message: { role: "toolResult", toolName: "agent_spawn", details: { id: "j1" } } },
	];
	assert.deepEqual(requestMetrics(entries, a, 200), { ...a, ended: 200, wall_ms: 100, main_cost_usd: 2, children: ["j1"] });
	entries.push({ message: { role: "assistant", usage: { cost: { total: Infinity } } } });
	assert.equal(requestMetrics(entries, a, 200).main_cost_usd, null);
});


test("job-done continuation keeps the arm and updates the request cost; unrelated input stops attribution", async () => {
	const previous = { ...process.env };
	try {
		process.env.APEX_W11 = "1";
		delete process.env.APEX_AGENT_JOB;
		delete process.env.APEX_AGENT_DEPTH;
		const h = harness();
		const first = await h.handlers.before_agent_start(event, h.ctx);
		h.entries.push({ message: { role: "assistant", usage: { cost: { total: 1 } } } });
		h.entries.push({ message: { role: "toolResult", toolName: "agent_spawn", details: { id: "scout" } } });
		await h.handlers.agent_settled({ aborted: false }, h.ctx);
		assert.equal(h.entries.at(-1).data.main_cost_usd, 1);
		const notice = { messageType: "custom", systemPrompt: "base", message: { customType: "apex-agent-done", details: { ids: ["scout"] } } };
		assert.deepEqual(await h.handlers.before_agent_start(notice, h.ctx), first);
		h.entries.push({ message: { role: "assistant", usage: { cost: { total: 2 } } } });
		h.entries.push({ message: { role: "toolResult", toolName: "agent_spawn", details: { id: "xval" } } });
		await h.handlers.agent_settled({ aborted: false }, h.ctx);
		assert.equal(h.entries.at(-1).data.main_cost_usd, 3);
		assert.deepEqual(h.entries.at(-1).data.children, ["scout", "xval"]);
		const n = h.entries.length;
		await h.handlers.before_agent_start({ ...event, prompt: "Fix code" }, h.ctx);
		await h.handlers.agent_settled({ aborted: false }, h.ctx);
		assert.equal(h.entries.length, n);
		await h.handlers.session_start({}, h.ctx);
		await h.handlers.agent_settled({ aborted: false }, h.ctx);
		assert.equal(h.entries.length, n);
	} finally { process.env = previous; }
});
