// node --test integrations/pi/tests/*.test.ts — turn arm (A/B test): one turn-check steer at turn 60.
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import {
	childEnv, childTurnSteer, childTurnSteerAt, JobManager, makeTurnSteer, readTurnSteer, TURN_STEER_ENV, TURN_STEER_FILE, turnCheckMessage,
	type Meta, type Spec,
} from "../lib/agents.ts";
import { DEFAULT_ROUTE_TABLE, P_TURN_STEER, pickTurnArm, resolveRouteTable, TURN_STEER_AT, turnNote, type TurnInput } from "../lib/routearm.ts";

const FAKE = join(dirname(fileURLToPath(import.meta.url)), "fixtures", "fake-pi.mjs");
const tin = (over: Partial<TurnInput> = {}): TurnInput => ({ agent: "worker", kind: "pi", random: 0, env: {}, ...over });

// ------------------------------------------------------------------ arm choice

test("pickTurnArm: a pi worker gets turn-steer below worker_turn_steer, else turn-keep", () => {
	assert.equal(P_TURN_STEER, 0.5);
	assert.equal(DEFAULT_ROUTE_TABLE.worker_turn_steer, 0.5);
	assert.deepEqual(pickTurnArm(tin({ random: 0 })), { arm: "turn-steer", turnSteer: TURN_STEER_AT });
	assert.deepEqual(pickTurnArm(tin({ random: 0.4999999 })), { arm: "turn-steer", turnSteer: 60 });
	assert.deepEqual(pickTurnArm(tin({ random: 0.5 })), { arm: "turn-keep" });
	assert.deepEqual(pickTurnArm(tin({ random: 0.9999999 })), { arm: "turn-keep" });
});

test("pickTurnArm: none for a scout, a reviewer, an xval, a pi job of another agent, and APEX_ROUTE_AB=0", () => {
	for (const agent of ["scout", "reviewer", "coordinator", "xval"]) assert.deepEqual(pickTurnArm(tin({ agent })), { arm: "none" }, agent);
	assert.deepEqual(pickTurnArm(tin({ kind: "xval" })), { arm: "none" });
	assert.deepEqual(pickTurnArm(tin({ env: { APEX_ROUTE_AB: "0" } })), { arm: "none" });
	assert.equal(pickTurnArm(tin({ env: { APEX_ROUTE_AB: "1" } })).arm, "turn-steer");
});

test("pickTurnArm: a bad random number or a bad input gives error; never throws", () => {
	for (const random of [1, -0.1, Number.NaN, "0.2" as never, undefined as never]) assert.deepEqual(pickTurnArm(tin({ random })), { arm: "error" }, String(random));
	assert.deepEqual(pickTurnArm(null as never), { arm: "error" });
	assert.deepEqual(pickTurnArm(tin({ env: null as never })), { arm: "error" });
});

test("pickTurnArm: table limits 0 and 1; a bad value gives the default", () => {
	assert.equal(pickTurnArm(tin({ random: 0 }), { worker_turn_steer: 0 }).arm, "turn-keep");
	assert.equal(pickTurnArm(tin({ random: 0.9999999 }), { worker_turn_steer: 1 }).arm, "turn-steer");
	assert.equal(pickTurnArm(tin({ random: 0.2999999 }), { worker_turn_steer: 0.3 }).arm, "turn-steer");
	assert.equal(pickTurnArm(tin({ random: 0.3 }), { worker_turn_steer: 0.3 }).arm, "turn-keep");
	for (const bad of [-1, 1.5, Number.NaN, "0.9", null]) {
		assert.equal(resolveRouteTable({ worker_turn_steer: bad }).worker_turn_steer, 0.5, String(bad));
		assert.equal(pickTurnArm(tin({ random: 0.4999999 }), { worker_turn_steer: bad } as never).arm, "turn-steer", String(bad));
		assert.equal(pickTurnArm(tin({ random: 0.5 }), { worker_turn_steer: bad } as never).arm, "turn-keep", String(bad));
	}
});

test("turnNote: one line only for turn-steer", () => {
	assert.match(turnNote({ arm: "turn-steer", turnSteer: 60 }), /^turn arm turn-steer: one check message at turn 60 \(A\/B test; APEX_ROUTE_AB=0 to stop\)$/);
	for (const arm of ["turn-keep", "none", "error"]) assert.equal(turnNote({ arm }), "", arm);
	assert.equal(turnNote(null as never), "");
});

// ------------------------------------------------------------------ env

test("childEnv: APEX_AGENT_TURN_STEER only for a turn-steer job; a grandchild never inherits it", () => {
	assert.equal(childEnv({}, "j", undefined, "/x/j", undefined, 60)[TURN_STEER_ENV], "60");
	assert.equal(childEnv({}, "j", undefined, "/x/j")[TURN_STEER_ENV], undefined);
	// the child (a turn-steer job) starts its own sub-agent: the value of the child is not passed on
	const child = childEnv({}, "c", 2, "/x/c", undefined, 60);
	assert.equal(childEnv(child, "g", undefined, "/x/g")[TURN_STEER_ENV], undefined);
	assert.equal(TURN_STEER_ENV in childEnv(child, "g", undefined, "/x/g"), false);
	// the grandchild can get its own arm
	assert.equal(childEnv(child, "g", undefined, "/x/g", undefined, 60)[TURN_STEER_ENV], "60");
	for (const bad of [0, -5, 1.5, Number.NaN]) assert.equal(childEnv(child, "g", undefined, "/x/g", undefined, bad)[TURN_STEER_ENV], undefined, String(bad));
});

test("childTurnSteerAt: a whole number 1 to 10000 with an owned job dir; else undefined", () => {
	const ok = { APEX_AGENT_JOB: "j1", APEX_AGENT_JOB_DIR: "/x/j1" };
	assert.equal(childTurnSteerAt({ ...ok, [TURN_STEER_ENV]: "60" }), 60);
	assert.equal(childTurnSteerAt({ ...ok, [TURN_STEER_ENV]: "1" }), 1);
	for (const bad of ["", "0", "-60", "60.5", "6e1", " 60", "60 ", "abc", "0x3c", "99999", "10001"]) {
		assert.equal(childTurnSteerAt({ ...ok, [TURN_STEER_ENV]: bad }), undefined, JSON.stringify(bad));
	}
	assert.equal(childTurnSteerAt(ok), undefined);
	// a value copied by an old parent: the job dir is not this job's
	assert.equal(childTurnSteerAt({ APEX_AGENT_JOB: "j2", APEX_AGENT_JOB_DIR: "/x/j1", [TURN_STEER_ENV]: "60" }), undefined);
	assert.equal(childTurnSteerAt({ APEX_AGENT_JOB: "j1", [TURN_STEER_ENV]: "60" }), undefined);
});

// ------------------------------------------------------------------ child side

function jobDir(id = "j1"): string {
	const d = join(mkdtempSync(join(tmpdir(), "apexturn-")), id);
	mkdirSync(d, { recursive: true });
	return d;
}
const asst = (stopReason = "toolUse") => ({ role: "assistant", stopReason });

test("turnCheckMessage: the exact text with the real turn number", () => {
	assert.equal(turnCheckMessage(60),
		"TURN CHECK: this job is at turn 60. Jobs that go above 60 turns succeed less often. If you can complete the task in 10 turns or fewer, complete it. "
		+ "If not, stop the work now and write your final report: DONE, NOT DONE, NEXT STEP. The caller then splits the rest.");
	assert.match(turnCheckMessage(63), /^TURN CHECK: this job is at turn 63\. Jobs that go above 60 turns/);
});

test("makeTurnSteer: one steer at turn 60, one time; turn_steer.json {at, turn} written once", () => {
	const d = jobDir();
	const sent: string[] = [];
	const h = makeTurnSteer({ APEX_AGENT_JOB: "j1", APEX_AGENT_JOB_DIR: d, [TURN_STEER_ENV]: "60" }, c => sent.push(c), () => 777)!;
	assert.ok(h);
	for (let i = 1; i <= 59; i++) {
		h(asst());
		h({ role: "user" }); // not a turn
		h({ role: "toolResult" });
	}
	assert.equal(sent.length, 0);
	assert.equal(existsSync(join(d, TURN_STEER_FILE)), false);
	h(asst()); // turn 60
	assert.deepEqual(sent, [turnCheckMessage(60)]);
	assert.deepEqual(JSON.parse(readFileSync(join(d, TURN_STEER_FILE), "utf8")), { at: 777, turn: 60 });
	for (let i = 0; i < 100; i++) h(asst());
	assert.equal(sent.length, 1);
	// a second handler (a new process) sees the file: no second steer
	const sent2: string[] = [];
	const h2 = makeTurnSteer({ APEX_AGENT_JOB: "j1", APEX_AGENT_JOB_DIR: d, [TURN_STEER_ENV]: "60" }, c => sent2.push(c), () => 999)!;
	for (let i = 0; i < 80; i++) h2(asst());
	assert.equal(sent2.length, 0);
	assert.equal(readTurnSteer(d)!.at, 777);
});

test("makeTurnSteer: a final message at turn 60 sends nothing; the next tool-use turn sends the steer", () => {
	const d = jobDir();
	const sent: string[] = [];
	const h = makeTurnSteer({ APEX_AGENT_JOB: "j1", APEX_AGENT_JOB_DIR: d, [TURN_STEER_ENV]: "60" }, c => sent.push(c), () => 5)!;
	for (let i = 1; i <= 59; i++) h(asst());
	h(asst("stop")); // turn 60: the run ends here
	h(asst("error")); // turn 61
	assert.equal(sent.length, 0);
	h(asst()); // turn 62
	assert.deepEqual(sent, [turnCheckMessage(62)]);
	assert.deepEqual(readTurnSteer(d), { at: 5, turn: 62 });
});

test("makeTurnSteer: a resumed child continues the turn count of meta.json", () => {
	const d = jobDir();
	writeFileSync(join(d, "meta.json"), JSON.stringify({ usage: { turns: 58 } }));
	const sent: string[] = [];
	const h = makeTurnSteer({ APEX_AGENT_JOB: "j1", APEX_AGENT_JOB_DIR: d, [TURN_STEER_ENV]: "60" }, c => sent.push(c))!;
	h(asst());
	assert.equal(sent.length, 0);
	h(asst());
	assert.deepEqual(sent, [turnCheckMessage(60)]);
});

test("makeTurnSteer: no handler without the variable, with a bad value, or without an owned job dir", () => {
	const d = jobDir();
	const send = () => assert.fail("no steer");
	assert.equal(makeTurnSteer({ APEX_AGENT_JOB: "j1", APEX_AGENT_JOB_DIR: d }, send), null);
	for (const bad of ["0", "x", "60.5", "-1", ""]) assert.equal(makeTurnSteer({ APEX_AGENT_JOB: "j1", APEX_AGENT_JOB_DIR: d, [TURN_STEER_ENV]: bad }, send), null, bad);
	assert.equal(makeTurnSteer({ APEX_AGENT_JOB: "zz", APEX_AGENT_JOB_DIR: d, [TURN_STEER_ENV]: "60" }, send), null);
	assert.equal(makeTurnSteer({ [TURN_STEER_ENV]: "60" }, send), null);
	assert.equal(existsSync(join(d, TURN_STEER_FILE)), false);
});

test("makeTurnSteer: the turn check also goes out after the cost soft cap (steer.json exists)", () => {
	const d = jobDir();
	writeFileSync(join(d, "steer.json"), JSON.stringify({ kind: "soft_cap", message: "COST LIMIT", at: 1 }));
	const sent: string[] = [];
	const h = makeTurnSteer({ APEX_AGENT_JOB: "j1", APEX_AGENT_JOB_DIR: d, [TURN_STEER_ENV]: "1" }, c => sent.push(c))!;
	for (let i = 0; i < 5; i++) h(asst());
	assert.equal(sent.length, 1);                                    // owner decision 2026-12-22: one check, one time
	assert.equal(existsSync(join(d, TURN_STEER_FILE)), true);
	assert.equal(JSON.parse(readFileSync(join(d, "steer.json"), "utf8")).kind, "soft_cap");   // the soft cap file is not changed
});

test("makeTurnSteer: a send failure or a bad message never throws; one try only", () => {
	const d = jobDir();
	let calls = 0;
	const h = makeTurnSteer({ APEX_AGENT_JOB: "j1", APEX_AGENT_JOB_DIR: d, [TURN_STEER_ENV]: "2" }, () => {
		calls++;
		throw new Error("send failed");
	})!;
	for (const bad of [null, undefined, 5, "x", {}]) h(bad);
	h(asst());
	h(asst());
	h(asst());
	assert.equal(calls, 1);
});

test("childTurnSteer: only at or after the turn, only once, no dir or no turn gives false", () => {
	const d = jobDir();
	assert.equal(childTurnSteer(undefined, 60, 60, 1), false);
	assert.equal(childTurnSteer(d, 60, undefined, 1), false);
	assert.equal(childTurnSteer(d, 59, 60, 1), false);
	assert.equal(childTurnSteer(d, 60, 60, 2), true);
	assert.equal(childTurnSteer(d, 61, 60, 3), false);
	assert.deepEqual(readTurnSteer(d), { at: 2, turn: 60 });
	assert.equal(readTurnSteer(undefined), null);
	writeFileSync(join(d, TURN_STEER_FILE), "{bad json");
	assert.equal(readTurnSteer(d), null);
});

// ------------------------------------------------------------------ manager (fake child)

function mgr() {
	const root = mkdtempSync(join(tmpdir(), "apexturnm-"));
	const m = new JobManager({ root, argv: (spec: Spec) => [process.execPath, FAKE, spec.task], pressure: () => "GREEN", tickMs: 100, graceMs: 1000 });
	return { m, root };
}
const meta = (root: string, id: string) => JSON.parse(readFileSync(join(root, id, "meta.json"), "utf8")) as Meta;

test("manager: a turn-steer job gets APEX_AGENT_TURN_STEER=60; turn_arm and turn_steer_at go to meta.json", async () => {
	const { m, root } = mgr();
	const j = m.spawn({ task: "turn-env", agent: "worker", turn_arm: "turn-steer" });
	const [r] = await m.wait([j.id], 10_000);
	m.stop();
	assert.equal(r!.state, "done");
	assert.equal(readFileSync(join(root, j.id, "turn_env.txt"), "utf8"), "60");
	const d = meta(root, j.id);
	assert.equal(d.turn_arm, "turn-steer");
	assert.equal(d.turn_steer_at, 4343);
});

test("manager: turn-keep, none and error jobs get no variable, also when the parent has one (no steer)", async () => {
	const old = process.env[TURN_STEER_ENV];
	process.env[TURN_STEER_ENV] = "60"; // this parent is itself a turn-steer child
	try {
		const { m, root } = mgr();
		const ids = ["turn-keep", "none", "error", undefined].map(turn_arm => m.spawn({ task: "turn-env", agent: "worker", ...(turn_arm ? { turn_arm } : {}) }).id);
		await m.wait(ids, 10_000);
		m.stop();
		for (const id of ids) {
			assert.equal(readFileSync(join(root, id, "turn_env.txt"), "utf8"), "-", id);
			assert.equal(meta(root, id).turn_steer_at, undefined, id);
			assert.equal(existsSync(join(root, id, TURN_STEER_FILE)), false, id);
		}
		assert.deepEqual(ids.map(id => meta(root, id).turn_arm), ["turn-keep", "none", "error", undefined]);
	} finally {
		if (old === undefined) delete process.env[TURN_STEER_ENV];
		else process.env[TURN_STEER_ENV] = old;
	}
});
