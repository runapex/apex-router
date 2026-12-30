// node --test integrations/pi/tests/parentsession.test.ts — parent link of a job (apex-router arena reads it).
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { JobManager, parentSessionOf, type Meta, type Spec } from "../lib/agents.ts";

const HERE = dirname(fileURLToPath(import.meta.url));
const FAKE = join(HERE, "fixtures", "fake-pi.mjs");

test("parentSessionOf: session file and session id; a missing value or an error gives no field", () => {
	const sm = { getSessionFile: () => "/srv/x/sessions/s/2026-01-01T00-00-00-000Z_abcd.jsonl", getSessionId: () => "abcd" };
	assert.deepEqual(parentSessionOf(sm), { parentSession: "/srv/x/sessions/s/2026-01-01T00-00-00-000Z_abcd.jsonl", parent_session_id: "abcd" });
	assert.deepEqual(parentSessionOf({ getSessionFile: () => undefined, getSessionId: () => "abcd" }), { parent_session_id: "abcd" });
	assert.deepEqual(parentSessionOf({ getSessionFile: () => { throw new Error("x"); }, getSessionId: () => "" }), {});
	assert.deepEqual(parentSessionOf(undefined), {});
	assert.deepEqual(parentSessionOf({}), {});
});

test("spawn writes parentSession and parent_session_id to meta.json; a reload gives the same values", async () => {
	const root = mkdtempSync(join(tmpdir(), "apexjobs-ps-"));
	const m = new JobManager({
		root, argv: (_spec: Spec) => [process.execPath, FAKE, "normal"], pressure: () => "GREEN", tickMs: 200, graceMs: 1500,
		onDone: (_x: Meta) => {},
	});
	try {
		const link = parentSessionOf({ getSessionFile: () => "/srv/x/sessions/s/t_main-1.jsonl", getSessionId: () => "main-1" });
		const j = m.spawn({ task: "mode:normal", ...link });
		const [r] = await m.wait([j.id], 10_000);
		assert.equal(r!.state, "done");
		const meta = JSON.parse(readFileSync(join(root, j.id, "meta.json"), "utf8"));
		assert.equal(meta.parentSession, link.parentSession);
		assert.equal(meta.parent_session_id, link.parent_session_id);
		const none = m.spawn({ task: "mode:normal" });
		await m.wait([none.id], 10_000);
		const meta2 = JSON.parse(readFileSync(join(root, none.id, "meta.json"), "utf8"));
		assert.equal("parent_session_id" in meta2, false);
	} finally {
		m.stop();
		rmSync(root, { recursive: true, force: true });
	}
});

test("apex-agents.ts: agent_spawn passes parentSessionOf(ctx.sessionManager) to JobManager.spawn", () => {
	const src = readFileSync(join(HERE, "..", "apex-agents.ts"), "utf8");
	const spawn = src.slice(src.indexOf("const m = manager().spawn({"));
	const call = spawn.slice(0, spawn.indexOf("});"));
	assert.match(call, /\.\.\.parentSessionOf\(ctx\.sessionManager\)/);
});
