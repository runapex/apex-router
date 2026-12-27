// node --test integrations/pi/tests/reviewer.test.ts — xval reviewer selection (pure; no pi, no model).
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { defaultArgv, JobManager, type Meta, type Spec } from "../lib/agents.ts";
import { DEFAULT_ROUTE_TABLE, MODEL_OPUS } from "../lib/routearm.ts";
import { backendOf, familyOf, newestWorkerModel, pickReviewer, reviewerNote, XVAL_DEFAULT_MODEL } from "../lib/reviewer.ts";

const GPT = "it-entra-gpt-6-astra";
const CLAUDE = "it-entra-claude-sonnet-5-5";

test("a caller model wins over each author", () => {
	for (const workerModel of [GPT, CLAUDE, undefined]) {
		const r = pickReviewer({ callerModel: "it-entra-gpt-6-x", parentModel: GPT, workerModel });
		assert.equal(r.model, "it-entra-gpt-6-x");
		assert.equal(r.rule, "caller");
		assert.equal(r.backend, "codex");
	}
	const c = pickReviewer({ callerModel: CLAUDE, parentModel: CLAUDE });
	assert.deepEqual([c.model, c.backend, c.author_family], [CLAUDE, "pi-claude", "claude"]);
});

test("a GPT worker author gets model_opus (Claude), also under a Claude parent", () => {
	const r = pickReviewer({ parentModel: CLAUDE, workerModel: GPT });
	assert.deepEqual(r, { model: MODEL_OPUS, backend: "pi-claude", author_family: "gpt", rule: "author-gpt" });
});

test("no worker: the parent model is the author", () => {
	assert.equal(pickReviewer({ parentModel: GPT }).model, MODEL_OPUS);
	const r = pickReviewer({ parentModel: CLAUDE });
	assert.deepEqual(r, { model: undefined, backend: "codex", author_family: "claude", rule: "default" });
});

test("a Claude worker under a GPT parent: the worker wins, the GPT default reviews", () => {
	const r = pickReviewer({ parentModel: GPT, workerModel: CLAUDE });
	assert.deepEqual([r.model, r.backend, r.author_family], [undefined, "codex", "claude"]);
});

test("other and unknown authors get the GPT default of today (the definition model when set)", () => {
	assert.deepEqual(pickReviewer({ parentModel: "kimi-k3" }), { model: undefined, backend: "codex", author_family: "other", rule: "default" });
	assert.deepEqual(pickReviewer({}), { model: undefined, backend: "codex", author_family: "none", rule: "default" });
	assert.equal(pickReviewer({ parentModel: "", workerModel: "  " }).author_family, "none");
	assert.equal(pickReviewer({ parentModel: CLAUDE, defModel: "gpt-x" }).model, "gpt-x");
});

test("the route table gives model_opus; a bad table field gives the built-in value", () => {
	assert.equal(pickReviewer({ parentModel: GPT, table: { model_opus: "it-entra-claude-opus-9" } }).model, "it-entra-claude-opus-9");
	assert.equal(pickReviewer({ parentModel: GPT, table: { model_opus: 7 as unknown as string } }).model, DEFAULT_ROUTE_TABLE.model_opus);
	assert.equal(pickReviewer({ parentModel: "GPT-UPPER" }).model, MODEL_OPUS); // case does not count
});

test("a failure gives the GPT default of today", () => {
	const bad = { get parentModel(): string { throw new Error("boom"); } };
	assert.deepEqual(pickReviewer(bad as never), { model: undefined, backend: "codex", author_family: "none", rule: "error" });
	assert.deepEqual(pickReviewer(null as never), { model: undefined, backend: "codex", author_family: "none", rule: "error" });
});

test("backendOf and familyOf", () => {
	assert.equal(backendOf(undefined), "codex");
	assert.equal(backendOf(XVAL_DEFAULT_MODEL), "codex");
	assert.equal(backendOf("X-CLAUDE-Y"), "pi-claude");
	assert.deepEqual([familyOf(GPT), familyOf(CLAUDE), familyOf("x"), familyOf(undefined)], ["gpt", "claude", "other", "none"]);
});

test("newestWorkerModel: newest worker pi job of the same cwd, its --model", () => {
	const job = (o: Record<string, unknown>) => ({ agent: "worker", kind: "pi", cwd: "/r/a", created: 1, argv: ["pi", "--model", GPT], ...o });
	const jobs = [
		job({ created: 1, argv: ["pi", "--model", "old"] }),
		job({ created: 5, argv: ["pi", "--model", "new"] }),
		job({ created: 9, cwd: "/r/b", argv: ["pi", "--model", "other-cwd"] }),
		job({ created: 9, agent: "scout", argv: ["pi", "--model", "scout"] }),
		job({ created: 9, kind: "xval", argv: ["apex-router", "xval", "-m", "x"] }),
	];
	assert.equal(newestWorkerModel(jobs, "/r/a"), "new");
	assert.equal(newestWorkerModel(jobs, "/r/a/"), "new");
	assert.equal(newestWorkerModel(jobs, "/r/c"), undefined);
	assert.equal(newestWorkerModel([job({ argv: ["pi", "Task: x"] })], "/r/a"), undefined); // no --model: unknown
	assert.equal(newestWorkerModel([null as never, job({ created: "x" })], "/r/a"), undefined);
	assert.equal(newestWorkerModel(null as never, "/r/a"), undefined);
});

test("reviewerNote: only for the Claude switch; tokens only", () => {
	assert.equal(reviewerNote(pickReviewer({ parentModel: CLAUDE })), "");
	assert.equal(reviewerNote(pickReviewer({ callerModel: CLAUDE })), "");
	assert.match(reviewerNote(pickReviewer({ parentModel: GPT })), /^xval reviewer: it-entra-claude-opus-5-5 \(backend pi-claude; the author family is gpt\)/);
});

test("defaultArgv for xval: the GPT command is unchanged; a Claude model goes in -m", () => {
	const meta = { session_id: "s" } as Meta;
	const spec = (model?: string): Spec => ({ task: "T", kind: "xval", ...(model ? { model } : {}) });
	assert.deepEqual(defaultArgv(spec(), meta, "/nonexistent"), ["apex-router", "xval", "-m", XVAL_DEFAULT_MODEL, "-s", "read-only", "--skip-git-repo-check", "T"]);
	assert.deepEqual(defaultArgv(spec(MODEL_OPUS), meta, "/nonexistent"), ["apex-router", "xval", "-m", MODEL_OPUS, "-s", "read-only", "--skip-git-repo-check", "T"]);
});

test("JobManager.spawn writes review_backend and review_author_family into meta.json (tokens only)", () => {
	const root = mkdtempSync(join(tmpdir(), "reviewer-jobs-"));
	const m = new JobManager({ root, argv: () => [process.execPath, "-e", ""], pressure: () => "GREEN", tickMs: 60_000 });
	try {
		const j = m.spawn({ task: "t", agent: "xval", kind: "xval", model: MODEL_OPUS, review_backend: "pi-claude", review_author_family: "gpt" });
		const meta = JSON.parse(readFileSync(join(root, j.id, "meta.json"), "utf8"));
		assert.deepEqual([meta.review_backend, meta.review_author_family], ["pi-claude", "gpt"]);
		const k = m.spawn({ task: "t" });
		const meta2 = JSON.parse(readFileSync(join(root, k.id, "meta.json"), "utf8"));
		assert.equal("review_backend" in meta2 || "review_author_family" in meta2, false);
	} finally {
		m.stop();
		rmSync(root, { recursive: true, force: true });
	}
});

test("apex-agents.ts: the xval spawn uses pickReviewer and records the tokens; no new random draw", () => {
	const src = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "..", "apex-agents.ts"), "utf8");
	const at = src.indexOf("pickReviewer({ callerModel: p.model, parentModel: ctx.model?.id, workerModel, defModel: def.model, table })");
	assert.ok(at > 0 && at > src.indexOf("route = pickRouteArm(routeIn, table)"), "after the route arm");
	assert.ok(src.includes("newestWorkerModel(manager().list(), cwd)"));
	assert.ok(src.includes("route = { ...route, model: reviewer.model };"));
	assert.ok(src.includes("review_backend: reviewer.backend, review_author_family: reviewer.author_family"));
	const block = src.slice(src.indexOf("let reviewer: ReviewerResult"), src.indexOf("// Thinking arm"));
	assert.ok(block.includes('if (kind === "xval")') && !block.includes("Math.random"), "xval only, no draw");
});
