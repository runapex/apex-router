import assert from "node:assert/strict";
import { existsSync, mkdtempSync, mkdirSync, readFileSync, readdirSync, rmSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import { helperPolicyDigest, HELPER_ROUTE_RECORD_FILE, HELPER_ROUTE_RECORD_SCHEMA, makeHelperRouteRecord, MAX_HELPER_ROUTE_RECORD_BYTES, writeHelperRouteRecord } from "../lib/helperrecord.ts";
import type { HelperRoutes } from "../lib/helperpolicy.ts";

const routes: HelperRoutes = {
	worker: [
		{ provider: "foundry", model: "claude", thinking: "medium", weight: 1 },
		{ provider: "foundry-gpt", model: "gpt", thinking: "high", weight: 3 },
	],
};

const record = () => makeHelperRouteRecord({
	policy_sha256: helperPolicyDigest(routes), code_sha256: "a".repeat(64), tier: "worker", eligible_candidates: routes.worker!, selected_probability: 0.75,
	selected_index: 1,
	policy_selected: { model: "gpt", provider: "foundry-gpt", thinking: "high" },
	selected: { model: "gpt", provider: "foundry-gpt", thinking: "medium" },
})!;

test("policy digest is canonical and changes for configuration versions", () => {
	assert.equal(helperPolicyDigest(routes), helperPolicyDigest(JSON.parse(JSON.stringify(routes))));
	assert.notEqual(helperPolicyDigest(routes), helperPolicyDigest({ ...routes, worker: [{ ...routes.worker![0], weight: 2 }, routes.worker![1]] }));
	assert.notEqual(helperPolicyDigest(routes), helperPolicyDigest({ ...routes, scout: routes.worker }));
});

test("record has a bounded task-free schema", () => {
	const r = record();
	assert.equal(r.schema, HELPER_ROUTE_RECORD_SCHEMA);
	assert.equal(r.code_sha256, "a".repeat(64));
	assert.equal(r.selected_probability, 0.75);
	assert.equal(r.selected_index, 1);
	assert.deepEqual(r.policy_selected, { model: "gpt", provider: "foundry-gpt", thinking: "high" });
	assert.deepEqual(r.selected, { model: "gpt", provider: "foundry-gpt", thinking: "medium" });
	const extra = { ...r, selected: { ...r.selected, task: "private text" }, policy_selected: { ...r.policy_selected, secret: "private" } };
	assert.equal(JSON.stringify(makeHelperRouteRecord(extra)).includes("private"), false);
	assert.equal("task" in r, false);
	assert.ok(Buffer.byteLength(JSON.stringify(r), "utf8") <= MAX_HELPER_ROUTE_RECORD_BYTES);
	assert.equal(makeHelperRouteRecord({ ...r, eligible_candidates: Array(32).fill({ provider: "foundry", model: "x".repeat(2000), weight: 1 }) }), undefined);
});

test("write is asynchronous, best effort, and never creates a missing job folder", async () => {
	const root = mkdtempSync(join(tmpdir(), "helper-record-"));
	try {
		assert.equal(await writeHelperRouteRecord(root, "missing", record()), false);
		assert.equal(existsSync(join(root, "missing")), false);
		mkdirSync(join(root, "job-1"));
		assert.equal(await writeHelperRouteRecord(root, "job-1", record()), true);
		assert.deepEqual(JSON.parse(readFileSync(join(root, "job-1", HELPER_ROUTE_RECORD_FILE), "utf8")), record());
		assert.equal(statSync(join(root, "job-1", HELPER_ROUTE_RECORD_FILE)).mode & 0o777, 0o600);
		assert.equal(await writeHelperRouteRecord(root, "../escape", record()), false);
	} finally {
		rmSync(root, { recursive: true, force: true });
	}
});

test("concurrent writes stay complete and failed renames leave no temporary file", async () => {
	const root = mkdtempSync(join(tmpdir(), "helper-record-races-"));
	try {
		const dir = join(root, "job-1");
		mkdirSync(dir);
		assert.deepEqual(await Promise.all(Array.from({ length: 8 }, () => writeHelperRouteRecord(root, "job-1", record()))), Array(8).fill(true));
		assert.deepEqual(readdirSync(dir), [HELPER_ROUTE_RECORD_FILE]);
		assert.deepEqual(JSON.parse(readFileSync(join(dir, HELPER_ROUTE_RECORD_FILE), "utf8")), record());
		rmSync(join(dir, HELPER_ROUTE_RECORD_FILE));
		mkdirSync(join(dir, HELPER_ROUTE_RECORD_FILE));
		assert.equal(await writeHelperRouteRecord(root, "job-1", record()), false);
		assert.deepEqual(readdirSync(dir), [HELPER_ROUTE_RECORD_FILE]);
	} finally {
		rmSync(root, { recursive: true, force: true });
	}
});
