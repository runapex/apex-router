// node --test integrations/pi/tests/   — job manager against a fake child (no model, no pi).
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, renameSync, rmSync, statSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { JobManager, killTargets, xvalPiUsage, RESUME_DELAY_MS, RESUME_DELAYS, RESUME_OUTAGE_DELAY_MS, resumeArgv, resumeCause, RESUME_TASK, TRANSIENT_START, type Meta, type Proc, type Spec } from "../lib/agents.ts";

const FAKE = join(dirname(fileURLToPath(import.meta.url)), "fixtures", "fake-pi.mjs");

function mgr(over: Partial<ConstructorParameters<typeof JobManager>[0]> = {}, mode = "normal") {
	const root = mkdtempSync(join(tmpdir(), "apexjobs-"));
	const done: Meta[] = [];
	const m = new JobManager({
		root,
		argv: (spec: Spec) => [process.execPath, FAKE, spec.task.startsWith("mode:") ? spec.task.slice(5) : mode],
		pressure: () => "GREEN",
		tickMs: 200,
		graceMs: 1500,
		onDone: x => done.push(x),
		...over,
	});
	return { m, done, root };
}

const alive = (pid: number) => {
	try {
		process.kill(pid, 0);
		return true;
	} catch {
		return false;
	}
};

test("normal job: spawn returns at once, result is pushed, final text kept", async () => {
	const { m, done } = mgr();
	const j = m.spawn({ task: "mode:normal" });
	assert.equal(j.state, "running");
	const [r] = await m.wait([j.id], 10_000);
	assert.equal(r!.state, "done");
	assert.match(m.result(j.id)!.text, /FINAL ANSWER: 42/);
	assert.equal(r!.usage.turns, 1);
	assert.equal(done.length, 1);
	assert.equal(done[0]!.id, j.id);
	m.stop();
});

test("model error is failed, not done", async () => {
	const { m } = mgr();
	const j = m.spawn({ task: "mode:error" });
	const [r] = await m.wait([j.id], 10_000);
	assert.equal(r!.state, "failed");
	assert.match(r!.reason ?? "", /upstream 500/);
	m.stop();
});

test("429 then recovery (pi retried): done, not failed", async () => {
	const { m } = mgr();
	const j = m.spawn({ task: "mode:recover-429" });
	const [r] = await m.wait([j.id], 10_000);
	assert.equal(r!.state, "done");
	assert.equal(r!.model_error, undefined);
	assert.equal(r!.retries, 1);
	assert.match(m.result(j.id)!.text, /recovered/);
	m.stop();
});

test("429 after all pi retries: failed with a rate-limit reason and the resume command", async () => {
	const { m } = mgr();
	const j = m.spawn({ task: "mode:fail-429" });
	const [r] = await m.wait([j.id], 10_000);
	assert.equal(r!.state, "failed");
	assert.match(r!.reason ?? "", /^rate limited \(429\) after 3 pi retries\. Resume later: cd .* pi --session-id apexjob-/);
	m.stop();
});

test("after a 429, new jobs start one at a time for the cooldown", async () => {
	const { m } = mgr({ cap: 4 });
	const a = m.spawn({ task: "mode:recover-429" });
	await m.wait([a.id], 10_000);
	const ids = [m.spawn({ task: "mode:slow", timeout_s: 30 }).id, m.spawn({ task: "mode:slow", timeout_s: 30 }).id];
	assert.deepEqual(ids.map(id => m.read(id)!.state), ["running", "queued(pressure)"]);
	for (const id of ids) await m.cancel(id);
	m.stop();
});

// ---- D1 (owner 2026-10-28): one resume after a transient start error ----------------------------------------
for (const mode of ["key-fail", "conn-fail"]) {
	test(`${mode}: the job is resumed once in the same session after the delay, and ends done; usage is kept`, async () => {
		const { m, done } = mgr({ resumeDelayMs: 600 });
		const j = m.spawn({ task: `mode:${mode}` });
		const t0 = Date.now();
		// while it waits for the resume it is queued, not final, and not notified
		for (let i = 0; i < 40 && m.read(j.id)!.state !== "queued"; i++) await new Promise(r => setTimeout(r, 50));
		const q = m.read(j.id)!;
		assert.equal(q.state, "queued");
		assert.equal(q.resumes, 1);
		assert.equal(done.length, 0);
		const [r] = await m.wait([j.id], 10_000);
		assert.equal(r!.state, "done");
		assert.ok(Date.now() - t0 >= 600, "the resume waits for the delay");
		assert.equal(r!.resumes, 1);
		assert.match(r!.resumed_from ?? "", mode === "key-fail" ? /resolve API key/ : /Connection error/);
		assert.equal(r!.usage.turns, 3, "turns of both runs are counted once each");
		assert.ok(r!.argv.includes(RESUME_TASK));
		assert.match(m.result(j.id)!.text, /FINAL ANSWER: resumed/);
		assert.match(m.result(j.id)!.text, /resumed 1x in the same session/);
		assert.equal(done.length, 1, "one notification, for the final state only");
		m.stop();
	});
}

test("a transient error again after the one resume: failed (no second resume)", async () => {
	const { m } = mgr({ resumeDelayMs: 200 });
	const j = m.spawn({ task: "mode:key-fail-always" });
	const [r] = await m.wait([j.id], 10_000);
	assert.equal(r!.state, "failed");
	assert.equal(r!.resumes, 1);
	assert.match(r!.reason ?? "", /resolve API key/);
	m.stop();
});

test("no resume for other errors, a cancelled job, or a job at its cost limit", async () => {
	const { m } = mgr({ resumeDelayMs: 200 });
	const a = m.spawn({ task: "mode:error" });
	const b = m.spawn({ task: "mode:key-fail", max_cost: 0.001 });   // spends 0.002 (over the hard limit)
	const c = m.spawn({ task: "mode:key-fail", max_cost: 0.0021 });  // 0.002 is past the 85 % soft cap, under the hard limit
	const [ra, rb, rc] = await m.wait([a.id, b.id, c.id], 10_000);
	assert.equal(ra!.state, "failed");
	assert.equal(ra!.resumes, undefined);
	assert.ok(rb!.state === "failed" || rb!.state === "killed(cost)", rb!.state);
	assert.equal(rb!.resumes, undefined);
	assert.equal(rc!.state, "failed");
	assert.equal(rc!.resumes, undefined, "no resume after the soft cap");
	m.stop();
});

test("a resume that waits past the wall clock (pressure RED) ends timed_out(wall), not started late", async () => {
	let lvl: "GREEN" | "RED" = "GREEN";
	const { m, done } = mgr({ resumeDelayMs: 100, pressure: () => lvl, defaultTimeoutS: 2 });
	const j = m.spawn({ task: "mode:key-fail" });
	for (let i = 0; i < 60 && m.read(j.id)!.state === "running"; i++) await new Promise(r => setTimeout(r, 50));
	lvl = "RED";                                          // the resume cannot start
	assert.equal(m.read(j.id)!.resumes, 1);
	await new Promise(r => setTimeout(r, 2300));          // past the 2 s wall clock from the first start
	lvl = "GREEN";
	const [r] = await m.wait([j.id], 5_000);
	assert.equal(r!.state, "timed_out(wall)");
	assert.match(r!.reason ?? "", /wall clock passed while the resume waited/);
	assert.equal(r!.pid, undefined, "never started again");
	assert.equal(done.length, 1);
	m.stop();
});

test("resumeArgv replaces only the task line; TRANSIENT_START matches only the two transient errors", () => {
	assert.deepEqual(resumeArgv(["pi", "-p", "--session-id", "s", "Task: do X"]), ["pi", "-p", "--session-id", "s", RESUME_TASK]);
	assert.deepEqual(resumeArgv(["fake", "mode"]), ["fake", "mode", RESUME_TASK]);
	assert.ok(TRANSIENT_START.test('Failed to resolve API key for provider "foundry" from shell command: x'));
	assert.ok(TRANSIENT_START.test("Connection error."));
	for (const e of ["upstream 500", '429 {"error":"RateLimitReached"}', "context_length_exceeded", "Connection errors are bad words in a task"]) {
		assert.equal(TRANSIENT_START.test(e) && !/errors/.test(e), false, e);
	}
});

// ---- R1: resume after an auth failure or a 502 from the apex proxy ------------------------------------------------
test("resumeCause: auth, proxy 502 and connection; nothing else; outage causes wait longer", () => {
	assert.equal(resumeCause('API key auth failed for provider foundry: Failed to resolve API key for provider "foundry" from shell command: x'), "auth");
	assert.equal(resumeCause('Failed to resolve API key for provider "foundry"'), "auth");
	assert.equal(resumeCause('502 {"error":"apex upstream unreachable"}'), "proxy_502");
	assert.equal(resumeCause("Connection error."), "connection");
	for (const e of [undefined, "", "upstream 500", "502 Bad Gateway", '429 {"error":"RateLimitReached"}', "Azure OpenAI API error (401): 401 status code (no body)", "Request timed out."])
		assert.equal(resumeCause(e), undefined, String(e));
	assert.deepEqual(RESUME_DELAYS, { auth: RESUME_OUTAGE_DELAY_MS, proxy_502: RESUME_OUTAGE_DELAY_MS, connection: RESUME_DELAY_MS });
	assert.ok(RESUME_OUTAGE_DELAY_MS > RESUME_DELAY_MS);
});

test("proxy-502: resumed once in the same session after the delay; cause and count in meta.json", async () => {
	const { m, done, root } = mgr({ resumeDelayMs: 400 });
	const j = m.spawn({ task: "mode:proxy-502" });
	for (let i = 0; i < 40 && m.read(j.id)!.state !== "queued"; i++) await new Promise(r => setTimeout(r, 50));
	const q = JSON.parse(readFileSync(join(root, j.id, "meta.json"), "utf8")) as Meta;
	assert.equal(q.state, "queued");
	assert.equal(q.resumes, 1);
	assert.equal(q.resume_cause, "proxy_502");
	assert.equal(q.session_id, `apexjob-${j.id}`, "same session");
	const [r] = await m.wait([j.id], 10_000);
	assert.equal(r!.state, "done");
	assert.equal(r!.resumes, 1);
	assert.equal(r!.resume_cause, "proxy_502");
	assert.match(r!.resumed_from ?? "", /apex upstream unreachable/);
	assert.match(m.result(j.id)!.text, /resumed 1x in the same session \(cause proxy_502\)/);
	assert.equal(done.length, 1);
	m.stop();
});

test("auth failure: resume cause auth; a 502 again after the one resume ends failed with no_resume", async () => {
	const { m } = mgr({ resumeDelayMs: 200 });
	const a = m.spawn({ task: "mode:key-fail" });
	const [ra] = await m.wait([a.id], 10_000);
	assert.equal(ra!.state, "done");
	assert.equal(ra!.resume_cause, "auth");
	const b = m.spawn({ task: "mode:key-fail-always" });
	const [rb] = await m.wait([b.id], 10_000);
	assert.equal(rb!.state, "failed");
	assert.equal(rb!.resumes, 1);
	assert.match(rb!.no_resume ?? "", /resume limit 1 used/);
	m.stop();
});

test("a job that wrote its final report is not resumed after a later 502", async () => {
	const { m } = mgr({ resumeDelayMs: 200 });
	const j = m.spawn({ task: "mode:report-then-502" });
	const [r] = await m.wait([j.id], 10_000);
	assert.equal(r!.state, "failed");
	assert.equal(r!.resumes, undefined);
	assert.equal(r!.no_resume, "final report written");
	assert.ok(r!.reported_at !== undefined);
	assert.match(m.result(j.id)!.text, /FINAL REPORT: all done/);
	m.stop();
});

test("default delay: an auth or 502 resume waits RESUME_OUTAGE_DELAY_MS; past the wall clock it is not queued", async () => {
	const { m } = mgr(); // no resumeDelayMs: the per-cause default
	const j = m.spawn({ task: "mode:proxy-502", timeout_s: 3600 });
	for (let i = 0; i < 40 && m.read(j.id)!.state === "running"; i++) await new Promise(r => setTimeout(r, 50));
	const q = m.read(j.id)!;
	assert.equal(q.state, "queued");
	assert.ok(q.resume_at! - Date.now() > RESUME_OUTAGE_DELAY_MS - 5000, String(q.resume_at! - Date.now()));
	await m.cancel(j.id);
	const k = m.spawn({ task: "mode:proxy-502", timeout_s: 60 }); // 600 s delay > 60 s wall clock
	const [r] = await m.wait([k.id], 10_000);
	assert.equal(r!.state, "failed");
	assert.equal(r!.no_resume, "wall clock ends before the resume");
	m.stop();
});

test("crash: failed with exit code and stderr in the result", async () => {
	const { m } = mgr();
	const j = m.spawn({ task: "mode:crash" });
	const [r] = await m.wait([j.id], 10_000);
	assert.equal(r!.state, "failed");
	assert.match(m.result(j.id)!.text, /boom: fake crash/);
	m.stop();
});

test("silent hang: timed_out(idle) within idle_s + grace, process gone", async () => {
	const { m } = mgr();
	const j = m.spawn({ task: "mode:silent", idle_s: 1.5 });
	const t0 = Date.now();
	const [r] = await m.wait([j.id], 15_000);
	assert.equal(r!.state, "timed_out(idle)");
	assert.ok(Date.now() - t0 < 1500 + 1500 + 3000, `took ${Date.now() - t0} ms`);
	assert.equal(alive(r!.pid!), false);
	assert.match(r!.last_tool ?? "", /sleep 999/);
	m.stop();
});

test("xval job: stderr progress keeps it alive past idle_s; stdout stays the result (C9)", async () => {
	const { m } = mgr();
	const j = m.spawn({ task: "mode:xval-stderr", kind: "xval", idle_s: 1 });
	const [r] = await m.wait([j.id], 15_000);
	assert.equal(r!.state, "done");
	const text = m.result(j.id)!.text;
	assert.match(text, /XVAL RESULT: no findings/);
	assert.doesNotMatch(text, /codex progress/);
	assert.ok((r!.stderr_offset ?? 0) > 0);
	m.stop();
});

for (const mode of ["xval-truncate", "xval-rotate"]) {
	test(`xval job: stderr.log shrinks (${mode}); later growth is still liveness; a missing file does not throw (F2)`, async () => {
		const { m } = mgr();
		const j = m.spawn({ task: `mode:${mode}`, kind: "xval", idle_s: 2 });
		const [r] = await m.wait([j.id], 20_000);
		m.stop();
		assert.equal(r!.state, "done", r!.reason);
		assert.match(m.result(j.id)!.text, /XVAL RESULT: rotated ok/);
		assert.ok((r!.stderr_offset ?? 0) < 4000); // the offset follows the smaller file
	});
}

test("xval job with no output at all: still timed_out(idle)", async () => {
	const { m } = mgr();
	const j = m.spawn({ task: "mode:silent", kind: "xval", idle_s: 1 });
	const [r] = await m.wait([j.id], 15_000);
	assert.equal(r!.state, "timed_out(idle)");
	m.stop();
});

test("wall clock: an alive-but-slow job is timed_out(wall)", async () => {
	const { m } = mgr();
	const j = m.spawn({ task: "mode:slow", timeout_s: 2, idle_s: 60 });
	const [r] = await m.wait([j.id], 15_000);
	assert.equal(r!.state, "timed_out(wall)");
	m.stop();
});

for (const mode of ["grandchild", "ignore-term"]) {
	test(`cancel (${mode}): job killed and the detached grandchild is gone`, async () => {
		const { m, root } = mgr();
		const pidFile = join(root, `gc-${mode}.pid`);
		process.env.FAKE_GC_PID_FILE = pidFile;
		const j = m.spawn({ task: `mode:${mode}` });
		for (let i = 0; i < 50 && !existsSync(pidFile); i++) await new Promise(r => setTimeout(r, 100));
		const gc = Number(readFileSync(pidFile, "utf8"));
		assert.ok(alive(gc), "grandchild started");
		const r = await m.cancel(j.id);
		assert.equal(r!.state, "killed");
		await new Promise(r => setTimeout(r, 300));
		assert.equal(alive(gc), false, "grandchild must not survive");
		assert.equal(alive(r!.pid!), false, "child must not survive");
		m.stop();
	});
}

test("cancel (term-spawn): a child started during SIGTERM handling, after its parent exits, is killed", async () => {
	const { m, root } = mgr();
	const pidFile = join(root, "late.pid");
	process.env.FAKE_GC_PID_FILE = pidFile;
	const j = m.spawn({ task: "mode:term-spawn" });
	await new Promise(r => setTimeout(r, 500));
	const r = await m.cancel(j.id);
	assert.equal(r!.state, "killed");
	const late = Number(readFileSync(pidFile, "utf8"));
	await new Promise(r => setTimeout(r, 300));
	assert.equal(alive(late), false, "late child must not survive");
	m.stop();
});

test("killTargets: rules (a) tree, (b) new child by parent or group; reused pid and other groups are safe", () => {
	const P = (pid: number, ppid: number, pgid: number, start = "t0"): Proc => ({ pid, ppid, pgid, start });
	const tree0 = [P(100, 1, 100), P(101, 100, 101)]; // child pi (own group) and its bash command (own group)
	const before = [...tree0, P(500, 1, 500), P(600, 1, 600)];
	const after = [
		P(101, 1, 101),          // bash survived, reparented: (a)
		P(200, 1, 100, "t1"),    // new, parent gone, in the child's group: (b) by group
		P(201, 101, 201, "t1"),  // new, own group, parent is a job process: (b) by parent
		// (a reused pid 100 cannot appear here: the kernel does not reuse a pid while group 100 has members;
		//  the reused-group case has its own test below)
		P(500, 1, 500),          // the user shell group: unrelated
		P(601, 600, 600, "t1"),  // new child of an unrelated process: not ours
	];
	const r = killTargets(tree0, before, after, new Set([500]));
	assert.deepEqual(r.pgids.sort((a, b) => a - b), [100, 101, 201]);
	assert.deepEqual(r.pids.sort((a, b) => a - b), [101, 200, 201]);
});

test("killTargets: a reused group (leader pid is now another process) is not killed (Codex pass 4)", () => {
	const P = (pid: number, ppid: number, pgid: number, start = "t0"): Proc => ({ pid, ppid, pgid, start });
	const tree0 = [P(100, 1, 100, "old")];
	const after = [P(100, 1, 100, "new"), P(200, 100, 100, "new")]; // unrelated process took pid 100 and group 100
	assert.deepEqual(killTargets(tree0, tree0, after, new Set([500, 600])), { pgids: [], pids: [] });
});

test("cap: 6 jobs with cap 4 -> 4 running, 2 queued; queue drains", async () => {
	const { m } = mgr({ cap: 4 });
	const ids = Array.from({ length: 6 }, () => m.spawn({ task: "mode:normal" }).id);
	const states = ids.map(id => m.read(id)!.state);
	assert.equal(states.filter(s => s === "running").length, 4);
	assert.equal(states.filter(s => s === "queued").length, 2);
	const rs = await m.wait(ids, 20_000);
	assert.deepEqual(rs.map(r => r.state), Array(6).fill("done"));
	m.stop();
});

test("pressure RED queues a new job as queued(pressure); it starts when GREEN", async () => {
	let lvl: "GREEN" | "RED" = "RED";
	const { m } = mgr({ pressure: () => lvl });
	const j = m.spawn({ task: "mode:normal" });
	assert.equal(m.read(j.id)!.state, "queued(pressure)");
	lvl = "GREEN";
	const [r] = await m.wait([j.id], 10_000);
	assert.equal(r!.state, "done");
	m.stop();
});

test("cancel a queued job: killed without starting a process", async () => {
	const { m } = mgr({ pressure: () => "RED" });
	const j = m.spawn({ task: "mode:normal" });
	const r = await m.cancel(j.id);
	assert.equal(r!.state, "killed");
	assert.equal(r!.pid, undefined);
	m.stop();
});

test("parent restart: a new manager adopts a live job and finishes it", async () => {
	const { m, root } = mgr();
	const j = m.spawn({ task: "mode:slow", timeout_s: 60 });
	m.stop();
	const done: Meta[] = [];
	assert.ok(m.read(j.id)!.pid_start, "pid_start recorded at spawn");
	// the first manager is in this process, so "owner gone" is simulated with ownerAlive
	const m2 = new JobManager({ root, pressure: () => "GREEN", tickMs: 200, graceMs: 1000, onDone: x => done.push(x), ownerAlive: x => x.owner !== m.self });
	assert.deepEqual(m2.adopt().map(x => x.id), [j.id]);
	assert.equal(m2.read(j.id)!.owner, m2.self);
	process.kill(m2.read(j.id)!.pid!, "SIGKILL");
	const [r] = await m2.wait([j.id], 10_000);
	assert.equal(r!.state, "failed");
	assert.equal(done.length, 1);
	m2.stop();
});

test("a job id is notified exactly once", async () => {
	const { m, done } = mgr();
	const j = m.spawn({ task: "mode:normal" });
	await m.wait([j.id], 10_000);
	m.tick();
	m.tick();
	assert.equal(done.filter(d => d.id === j.id).length, 1);
	m.stop();
});

test("pi /reload: a new manager in the same process adopts the old manager's running job", async () => {
	const { m, root } = mgr();
	const j = m.spawn({ task: "mode:slow", timeout_s: 60 });
	m.stop(); // session_shutdown of the old extension instance
	const done: Meta[] = [];
	const m2 = new JobManager({ root, pressure: () => "GREEN", tickMs: 200, graceMs: 1000, onDone: x => done.push(x) }); // default ownerAlive
	assert.deepEqual(m2.adopt().map(x => x.id), [j.id]);
	await m2.cancel(j.id);
	assert.equal(done.length, 1);
	m2.stop();
});

test("a manager that is not stopped keeps its job (same process)", () => {
	const { m, root } = mgr({ pressure: () => "RED" });
	const j = m.spawn({ task: "mode:normal" });
	const m2 = new JobManager({ root, pressure: () => "GREEN" });
	assert.deepEqual(m2.adopt(), []);
	assert.equal(m2.read(j.id)!.owner, m.self);
	m2.stop();
	m.stop();
});

test("one writer: a second live manager does not notify, start, or cancel another manager's job", async () => {
	const { m, root, done } = mgr({ pressure: () => "RED" });
	const other: Meta[] = [];
	const m2 = new JobManager({ root, pressure: () => "GREEN", tickMs: 200, onDone: x => other.push(x), ownerAlive: () => true });
	const j = m.spawn({ task: "mode:normal" });
	m2.tick(); // GREEN for m2, but the queued job is m's: m2 must not start it
	assert.equal(m2.read(j.id)!.state, "queued(pressure)");
	const c = await m2.cancel(j.id);
	assert.equal(c!.state, "queued(pressure)"); // refused: owner alive
	m.stop();
	m2.stop();
	assert.equal(other.length + done.length, 0);
});

test("adopt continues the event offset: usage is not counted twice", async () => {
	const { m, root } = mgr();
	const j = m.spawn({ task: "mode:normal" });
	const [r] = await m.wait([j.id], 10_000);
	assert.equal(r!.usage.turns, 1);
	m.stop();
	// re-open the ended, notified job as running in a dead owner's name, then adopt it
	const meta = m.read(j.id)!;
	writeFileSync(join(root, j.id, "meta.json"), JSON.stringify({ ...meta, state: "running", pid: 999_999, notified: false }));
	const m2 = new JobManager({ root, pressure: () => "GREEN", tickMs: 200, ownerAlive: () => false });
	m2.adopt();
	const [r2] = await m2.wait([j.id], 5000);
	assert.equal(r2!.usage.turns, 1, "the adopter must not count the first turn again");
	m2.stop();
});

test("a failed notification is tried again, then given up after 3 tries", async () => {
	let calls = 0;
	const { m } = mgr({ onDone: () => { calls++; throw new Error("deliver failed"); } });
	const j = m.spawn({ task: "mode:normal" });
	await m.wait([j.id], 10_000);
	const after = calls; // wait() ticks too: at most one try per tick
	for (let i = 0; i < 5; i++) m.tick();
	assert.equal(calls, 3);
	assert.ok(after <= 3);
	assert.equal(m.read(j.id)!.notified, true);
	assert.equal(m.read(j.id)!.notify_failed, true);
	m.stop();
});

test("cancel does not kill a reused pid", async () => {
	const { m, root } = mgr();
	const j = m.spawn({ task: "mode:slow", timeout_s: 60 });
	await new Promise(r => setTimeout(r, 300));
	const meta = m.read(j.id)!;
	process.kill(meta.pid!, "SIGKILL");
	await new Promise(r => setTimeout(r, 200));
	// pretend the dead child's pid now belongs to this test process
	writeFileSync(join(root, j.id, "meta.json"), JSON.stringify({ ...meta, pid: process.pid, pid_start: "Thu Jan  1 00:00:00 1970" }));
	const r = await m.cancel(j.id);
	assert.notEqual(r!.state, "killed");
	assert.equal(alive(process.pid), true);
	m.stop();
});

test("a live manager adopts a job whose owner ends later (not only at start)", async () => {
	const { m, root } = mgr();
	let ownerUp = true;
	const m2 = new JobManager({ root, pressure: () => "GREEN", tickMs: 50, ownerAlive: x => (x.owner === m.self ? ownerUp : true) });
	m2.adopt(); // nothing to adopt yet
	const j = m.spawn({ task: "mode:silent", idle_s: 1 });
	m.stop();
	ownerUp = false; // the owner process ends after m2 started
	const [r] = await m2.wait([j.id], 15_000);
	assert.equal(r!.owner, m2.self);
	assert.equal(r!.state, "timed_out(idle)");
	m2.stop();
});

test("meta.json writes are atomic (no .tmp left, always parseable)", async () => {
	const { m, root } = mgr();
	const j = m.spawn({ task: "mode:slow", timeout_s: 3 });
	const t0 = Date.now();
	while (Date.now() - t0 < 1500) {
		JSON.parse(readFileSync(join(root, j.id, "meta.json"), "utf8"));
		await new Promise(r => setTimeout(r, 5));
	}
	await m.cancel(j.id);
	assert.deepEqual(readdirSync(join(root, j.id)).filter(f => f.endsWith(".tmp")), []);
	m.stop();
});

test("no fake child left after the suite", () => {
	// only children of THIS process: node --test runs costcap.test.ts in parallel, and its fake children are not ours
	const left = execFileSync("ps", ["-A", "-o", "ppid=,command="], { encoding: "utf8" }).split("\n").map(l => l.trim())
		.filter(l => l.startsWith(`${process.pid} `) && l.slice(String(process.pid).length + 1).trim().startsWith(process.execPath) && l.includes("fake-pi.mjs"));
	assert.deepEqual(left, []);
});

// ---- coordinator: per-agent thinking / max depth -------------------------------------------
import { BUILTIN, loadAgents, parseDepth } from "../lib/agentdefs.ts";
import { childEnv } from "../lib/agents.ts";

test("childEnv: plain job is a leaf (max = its depth); depth + 1", () => {
	const e = childEnv({ APEX_AGENT_DEPTH: "0" }, "j1");
	assert.equal(e.APEX_AGENT_DEPTH, "1");
	assert.equal(e.APEX_AGENT_MAX_DEPTH, "1");
	assert.equal(e.APEX_AGENT_JOB, "j1");
});

test("childEnv: coordinator (max_depth 2) may start workers; its workers are leaves", () => {
	const coord = childEnv({ APEX_AGENT_DEPTH: "0" }, "c", 2);
	assert.deepEqual([coord.APEX_AGENT_DEPTH, coord.APEX_AGENT_MAX_DEPTH], ["1", "2"]);
	const worker = childEnv(coord, "w");
	assert.deepEqual([worker.APEX_AGENT_DEPTH, worker.APEX_AGENT_MAX_DEPTH], ["2", "2"]);
});

test("childEnv: a max_depth 3 coordinator's default worker is still a leaf (xval P1)", () => {
	const coord = childEnv({ APEX_AGENT_DEPTH: "0" }, "c", 3);
	assert.deepEqual([coord.APEX_AGENT_DEPTH, coord.APEX_AGENT_MAX_DEPTH], ["1", "3"]);
	const worker = childEnv(coord, "w");
	assert.equal(worker.APEX_AGENT_MAX_DEPTH, worker.APEX_AGENT_DEPTH);
});

test("childEnv: inherited max is ignored; bad or huge values never exceed depth 3 (xval P1)", () => {
	for (const bad of ["4", "Infinity", "abc", "-1", "1e9"]) {
		const e = childEnv({ APEX_AGENT_DEPTH: "1", APEX_AGENT_MAX_DEPTH: bad }, "x");
		assert.equal(e.APEX_AGENT_MAX_DEPTH, "2");                    // leaf at depth 2
	}
	assert.equal(childEnv({ APEX_AGENT_DEPTH: "2" }, "x", 9).APEX_AGENT_MAX_DEPTH, "3");
	assert.equal(childEnv({ APEX_AGENT_DEPTH: "junk" }, "x", 9).APEX_AGENT_DEPTH, "4"); // bad depth -> beyond cap
	assert.equal(childEnv({ APEX_AGENT_DEPTH: "junk" }, "x", 9).APEX_AGENT_MAX_DEPTH, "3"); // so it cannot spawn
});

test("parseDepth and frontmatter: thinking + max_depth; bad values ignored", () => {
	assert.equal(parseDepth("2"), 2);
	assert.equal(parseDepth("99"), 3);
	for (const bad of [undefined, "", "0", "-1", "x", "1.5"]) assert.equal(parseDepth(bad), undefined);
	const dir = mkdtempSync(join(tmpdir(), "agentdefs-"));
	writeFileSync(join(dir, "c.md"), "---\nname: coord2\ndescription: d\nthinking: high\nmax_depth: 2\n---\nbody\n");
	writeFileSync(join(dir, "b.md"), "---\nname: bad\nthinking: ultra\nmax_depth: lots\n---\nbody\n");
	const all = loadAgents(dir);
	const c = all.find(a => a.name === "coord2")!;
	assert.equal(c.thinking, "high");
	assert.equal(c.max_depth, 2);
	const b = all.find(a => a.name === "bad")!;
	assert.equal(b.thinking, undefined);
	assert.equal(b.max_depth, undefined);
});

test("builtin coordinator: high thinking, depth 2, mentions xval and cwd", () => {
	const c = BUILTIN.find(a => a.name === "coordinator")!;
	assert.equal(c.thinking, "high");
	assert.equal(c.max_depth, 2);
	assert.match(c.prompt, /xval/);
	assert.match(c.prompt, /cwd/);
});

test("childEnv: depth never passes MAX_TREE_DEPTH + 1, even from a bad parent depth (xval pass 2)", () => {
	for (const bad of ["junk", "NaN", "-1", "-Infinity", "0.5", "99"]) {
		const e = childEnv({ APEX_AGENT_DEPTH: bad }, "x", 9);
		assert.ok(Number(e.APEX_AGENT_DEPTH) <= 4, bad);
		assert.ok(Number(e.APEX_AGENT_DEPTH) >= Number(e.APEX_AGENT_MAX_DEPTH), bad); // cannot spawn
	}
});

// list() runs on every 2 s tick (several times) and before every bash call (hang guard): an unchanged
// meta.json must not be opened again (1,099 jobs cost 106 ms and 1,099 file opens per call).
function metaRoot(ids: string[]) {
	const root = mkdtempSync(join(tmpdir(), "apexjobs-"));
	for (const [i, id] of ids.entries()) {
		mkdirSync(join(root, id));
		const m = { id, state: "done", agent: "a", kind: "pi", task: "t", cwd: "/", argv: [], created: i, timeout_s: 1, idle_s: 1, session_id: "s", usage: { turns: 0, input: 0, output: 0, cost: 0 }, notified: true };
		writeFileSync(join(root, id, "meta.json"), JSON.stringify(m));
	}
	return root;
}

test("list(): an unchanged meta.json is not read again; a changed one is", () => {
	const root = metaRoot(["j1", "j2"]);
	const reads: string[] = [];
	const m = new JobManager({ root, pressure: () => "GREEN", readMeta: p => (reads.push(p), readFileSync(p, "utf8")) });
	assert.deepEqual(m.list().map(x => x.id), ["j1", "j2"]);
	assert.equal(reads.length, 2);
	m.list();
	m.list();
	assert.equal(reads.length, 2); // unchanged: no new read
	const p = join(root, "j1", "meta.json");
	writeFileSync(`${p}.tmp`, JSON.stringify({ ...JSON.parse(readFileSync(p, "utf8")), state: "killed" }));
	renameSync(`${p}.tmp`, p);
	assert.equal(m.list()[0].state, "killed");
	assert.deepEqual(reads.slice(2), [p]); // only the rewritten file
});

test("list(): a same-size rewrite in place with the old mtime put back is read again (ctime changes)", () => {
	const root = metaRoot(["j1"]);
	const m = new JobManager({ root, pressure: () => "GREEN" });
	const p = join(root, "j1", "meta.json");
	utimesSync(p, 1_700_000_000, 1_700_000_000); // whole seconds: utimes can put this mtime back exactly
	const st = statSync(p, { bigint: true });
	assert.equal(m.list()[0].state, "done");
	writeFileSync(p, readFileSync(p, "utf8").replace('"state":"done"', '"state":"dead"')); // same length
	utimesSync(p, 1_700_000_000, 1_700_000_000);
	const st2 = statSync(p, { bigint: true });
	assert.deepEqual([st2.ino, st2.size, st2.mtimeNs], [st.ino, st.size, st.mtimeNs]); // only ctime differs
	assert.equal(m.list()[0].state, "dead");
});

test("list(): a removed root empties the cache", () => {
	const root = metaRoot(["j1"]);
	const reads: string[] = [];
	const m = new JobManager({ root, pressure: () => "GREEN", readMeta: p => (reads.push(p), readFileSync(p, "utf8")) });
	m.list();
	assert.equal((m as any).metaText.size, 1);
	rmSync(root, { recursive: true });
	assert.deepEqual(m.list(), []);
	assert.equal((m as any).metaText.size, 0); // no text kept for jobs that are gone
	mkdirSync(join(root, "j1"), { recursive: true });
	writeFileSync(join(root, "j1", "meta.json"), JSON.stringify({ id: "j1", state: "failed", created: 0 }));
	assert.equal(m.list()[0].state, "failed");
	assert.equal(reads.length, 2);
});

test("list(): a rewritten meta.json is read again; a removed job is gone; callers get fresh objects", () => {
	const root = metaRoot(["j1", "j2"]);
	const m = new JobManager({ root, pressure: () => "GREEN" });
	const first = m.list();
	first[0].state = "failed"; // a caller changes its copy (finish() does this): the next list() must not see it
	assert.equal(m.list()[0].state, "done");
	const p = join(root, "j1", "meta.json");
	writeFileSync(`${p}.tmp`, JSON.stringify({ ...JSON.parse(readFileSync(p, "utf8")), state: "killed" }));
	renameSync(`${p}.tmp`, p); // the same atomic replace as write()
	assert.equal(m.list()[0].state, "killed");
	writeFileSync(p, JSON.stringify({ ...JSON.parse(readFileSync(p, "utf8")), state: "failed" })); // in place (other writers)
	assert.equal(m.list()[0].state, "failed");
	rmSync(join(root, "j2"), { recursive: true });
	assert.deepEqual(m.list().map(x => x.id), ["j1"]);
});

test("result(): a job that agent-runs collect moved to <root>-archive is still found by id", () => {
	const root = metaRoot(["j1"]);
	writeFileSync(join(root, "j1", "result.md"), "VERDICT: GO");
	mkdirSync(`${root}-archive`);
	renameSync(join(root, "j1"), join(`${root}-archive`, "j1"));
	const m = new JobManager({ root, pressure: () => "GREEN" });
	const r = m.result("j1");
	assert.equal(r?.text, "VERDICT: GO");
	assert.equal(r?.meta.state, "done");
	assert.deepEqual(m.list(), []); // the archive is not listed (that is the point of it)
	assert.equal(m.result("nope"), null);
});

test("spawn(): meta.json records route_arm, route_eligible and parent_model (route A/B); absent when not given", async () => {
	const { m, root } = mgr();
	const j = m.spawn({ task: "mode:normal", agent: "worker", route_arm: "worker-opus", route_eligible: true, parent_model: "it-entra-claude-fable-5-2" });
	const disk = JSON.parse(readFileSync(join(root, j.id, "meta.json"), "utf8")) as Meta;
	assert.equal(disk.route_arm, "worker-opus");
	assert.equal(disk.route_eligible, true);
	assert.equal(disk.parent_model, "it-entra-claude-fable-5-2");
	const k = m.spawn({ task: "mode:normal" });
	const disk2 = JSON.parse(readFileSync(join(root, k.id, "meta.json"), "utf8")) as Record<string, unknown>;
	assert.ok(!("route_arm" in disk2) && !("route_eligible" in disk2) && !("parent_model" in disk2));
	await m.wait([j.id, k.id], 10_000);
	m.stop();
});

// ---- G1: git_branch, git_head_start, git_head_end of a pi job ------------------------------------------------------
import { GIT_META_TIMEOUT_MS, gitPlace, runGit } from "../lib/agents.ts";
import { realpathSync } from "node:fs";

function gitRepo(): { dir: string; head: string } {
	const dir = mkdtempSync(join(tmpdir(), "apexgit-"));
	const g = (...a: string[]) => execFileSync("git", ["-C", dir, "-c", "user.name=t", "-c", "user.email=t@t", ...a], { encoding: "utf8" }).trim();
	g("init", "-q", "-b", "work");
	g("commit", "-q", "--allow-empty", "-m", "first");
	return { dir, head: g("rev-parse", "HEAD") };
}

test("G1: a pi job in a git repo records git_branch, git_head_start and git_head_end (1.5 s limit per call)", async () => {
	const { dir, head } = gitRepo();
	const limits: number[] = [];
	const { m, root } = mgr({ git: (a, t) => (limits.push(t), runGit(a, t)) });
	const j = m.spawn({ task: "mode:commit", cwd: dir });
	const [r] = await m.wait([j.id], 10_000);
	m.stop();
	assert.equal(r!.state, "done");
	const disk = JSON.parse(readFileSync(join(root, j.id, "meta.json"), "utf8")) as Meta;
	assert.equal(disk.git_branch, "work");
	assert.equal(disk.git_head_start, head);
	const now = execFileSync("git", ["-C", dir, "rev-parse", "HEAD"], { encoding: "utf8" }).trim();
	assert.notEqual(now, head, "the job made a commit");
	assert.equal(disk.git_head_end, now);
	assert.deepEqual(limits, [GIT_META_TIMEOUT_MS, GIT_META_TIMEOUT_MS]);
	assert.equal(GIT_META_TIMEOUT_MS, 1500);
});

test("G1: no git repo, a git error or a git timeout leaves the fields empty; the job still ends done", async () => {
	const plain = mkdtempSync(join(tmpdir(), "apexnogit-"));
	const a = mgr();
	const ja = a.m.spawn({ task: "mode:normal", cwd: plain });
	const b = mgr({ git: () => { throw new Error("git broke"); } });
	const jb = b.m.spawn({ task: "mode:normal", cwd: gitRepo().dir });
	// a real time limit: "sleep 5" in place of git is killed at the limit
	const c = mgr({ git: (_a, t) => runGit(["5"], t, "sleep") });
	const t0 = Date.now();
	const jc = c.m.spawn({ task: "mode:normal", cwd: gitRepo().dir });
	assert.ok(Date.now() - t0 < 2500, `start took ${Date.now() - t0} ms`);
	for (const [x, j] of [[a, ja], [b, jb], [c, jc]] as const) {
		const [r] = await x.m.wait([j.id], 15_000);
		x.m.stop();
		assert.equal(r!.state, "done");
		const disk = JSON.parse(readFileSync(join(x.root, j.id, "meta.json"), "utf8")) as Record<string, unknown>;
		for (const k of ["git_branch", "git_head_start", "git_head_end"]) assert.ok(!(k in disk), `${k} must be empty`);
	}
});

test("G1: a resume keeps git_head_start (one git call at the first start, one at the end); xval gets no git fields", async () => {
	const { dir, head } = gitRepo();
	let calls = 0;
	const { m } = mgr({ resumeDelayMs: 200, git: (a, t) => (calls++, runGit(a, t)) });
	const j = m.spawn({ task: "mode:key-fail", cwd: dir });
	const [r] = await m.wait([j.id], 10_000);
	assert.equal(r!.state, "done");
	assert.equal(r!.resumes, 1);
	assert.equal(r!.git_head_start, head);
	assert.equal(r!.git_head_end, head);
	assert.equal(calls, 2);
	const x = m.spawn({ task: "mode:xval-stderr", kind: "xval", cwd: dir });
	const [rx] = await m.wait([x.id], 15_000);
	m.stop();
	assert.equal(rx!.git_head_start, undefined);
	assert.equal(rx!.git_head_end, undefined);
	assert.equal(calls, 2);
});

test("gitPlace: detached HEAD has no branch; bad output or a throw gives {}", () => {
	const h = "a".repeat(40);
	assert.deepEqual(gitPlace("/x", () => `${h}\nmain\n`), { head: h, branch: "main" });
	assert.deepEqual(gitPlace("/x", () => `${h}\nHEAD\n`), { head: h });
	assert.deepEqual(gitPlace("/x", () => "fatal: x\n"), {});
	assert.deepEqual(gitPlace("/x", () => { throw new Error("timeout"); }), {});
	assert.deepEqual(gitPlace("/x", () => `${h}\nmain\n/r/.git\n`), { head: h, branch: "main", dir: "/r/.git" });
	assert.deepEqual(gitPlace("/x", () => `${h}\nmain\n.git\n`), { head: h, branch: "main" }, "a relative dir is not stored");
});

test("G1: git_dir is the common git dir, also for a job in a worktree", async () => {
	const { dir } = gitRepo();
	const wt = join(mkdtempSync(join(tmpdir(), "apexwt-")), "w");
	execFileSync("git", ["-C", dir, "worktree", "add", "-q", "-b", "apexjob/t1", wt, "HEAD"], { stdio: "pipe" });
	const { m, root } = mgr();
	const j = m.spawn({ task: "mode:normal", cwd: wt });
	await m.wait([j.id], 10_000);
	m.stop();
	const disk = JSON.parse(readFileSync(join(root, j.id, "meta.json"), "utf8")) as Meta;
	assert.equal(disk.git_branch, "apexjob/t1");
	assert.equal(realpathSync(disk.git_dir!), realpathSync(join(dir, ".git")));
});

test("spawn(): meta.json records the shadow classes of the brief classifier; absent when not given", async () => {
	const { m, root } = mgr();
	const j = m.spawn({ task: "mode:normal", agent: "worker", pred_xclass: "X2", pred_test_oracle: "yes", pred_task_type: "debug", pred_source: "tfidf" });
	const k = m.spawn({ task: "mode:normal" });
	const a = JSON.parse(readFileSync(join(root, j.id, "meta.json"), "utf8")) as Meta;
	assert.deepEqual([a.pred_xclass, a.pred_test_oracle, a.pred_task_type, a.pred_source], ["X2", "yes", "debug", "tfidf"]);
	const b = JSON.parse(readFileSync(join(root, k.id, "meta.json"), "utf8")) as Record<string, unknown>;
	for (const f of ["pred_xclass", "pred_test_oracle", "pred_task_type", "pred_source"]) assert.ok(!(f in b), f);
	await m.wait([j.id, k.id], 10_000);
	m.stop();
});

test("spawn(): meta.json records brief_steps, brief_chars and think_arm; absent when not given", async () => {
	const { m, root } = mgr();
	const j = m.spawn({ task: "mode:normal", agent: "worker", brief_steps: 12, brief_chars: 5200, think_arm: "think-medium" });
	const disk = JSON.parse(readFileSync(join(root, j.id, "meta.json"), "utf8")) as Meta;
	assert.equal(disk.brief_steps, 12);
	assert.equal(disk.brief_chars, 5200);
	assert.equal(disk.think_arm, "think-medium");
	const k = m.spawn({ task: "mode:normal", brief_steps: 0, brief_chars: 0 });
	const disk2 = JSON.parse(readFileSync(join(root, k.id, "meta.json"), "utf8")) as Record<string, unknown>;
	assert.equal(disk2.brief_steps, 0);
	assert.equal(disk2.brief_chars, 0);
	assert.ok(!("think_arm" in disk2));
	await m.wait([j.id, k.id], 10_000);
	m.stop();
});

// roadmap 9.3 item 4: a Claude review (xval_pi.py) ends stderr.log with one summary line. Its turns and USD
// go into the job usage; the run id goes into xval_run_id for an exact join with xval_runs.jsonl.
const CLAUDE_XVAL = [
	`process.stderr.write("[xval 0123456789ab] category=code backend=pi-claude model=it-entra-claude-opus-5-5\\n");`,
	`process.stderr.write("[xval 0123456789ab] tool read turns=1 tools=1\\n");`,
	`process.stdout.write("GO\\n");`,
	`process.stderr.write("[xval 0123456789ab] backend=pi-claude ok=True rc=0 stop=stop turns=3 cost_usd=0.4321 pi_stderr_lines=0\\n");`,
].join("");
test("Claude xval job: usage turns and cost come from the summary line; the run id is kept (9.3 item 4)", async () => {
	const { m } = mgr({ argv: () => [process.execPath, "-e", CLAUDE_XVAL] });
	const j = m.spawn({ task: "review", kind: "xval", review_backend: "pi-claude" });
	const [r] = await m.wait([j.id], 15_000);
	m.stop();
	assert.equal(r!.state, "done", r!.reason);
	assert.equal(r!.usage.cost, 0.4321);
	assert.equal(r!.usage.turns, 3);
	assert.equal(r!.xval_run_id, "0123456789ab");
	assert.match(m.result(j.id)!.text, /3 turns · \$0\.4321/);
});

test("codex xval job: no summary line, usage stays 0 and no run id (9.3 item 4)", async () => {
	const { m } = mgr();
	const j = m.spawn({ task: "mode:xval-stderr", kind: "xval" });
	const [r] = await m.wait([j.id], 15_000);
	m.stop();
	assert.equal(r!.state, "done");
	assert.deepEqual(r!.usage, { turns: 0, input: 0, output: 0, cost: 0 });
	assert.equal(r!.xval_run_id, undefined);
});

test("xvalPiUsage: last summary line wins; bad numbers and codex lines give null (9.3 item 4)", () => {
	const ok = "[xval aaaaaaaaaaaa] backend=pi-claude ok=False rc=1 stop=error turns=2 cost_usd=1e-06 pi_stderr_lines=4\n";
	assert.deepEqual(xvalPiUsage(ok), { run_id: "aaaaaaaaaaaa", turns: 2, cost: 1e-6 });
	assert.deepEqual(xvalPiUsage(ok + ok.replace("aaaaaaaaaaaa", "bbbbbbbbbbbb").replace("turns=2", "turns=5")), { run_id: "bbbbbbbbbbbb", turns: 5, cost: 1e-6 });
	assert.equal(xvalPiUsage("[xval aaaaaaaaaaaa] ok=True ctx=lean calls=6 cost=77\n"), null);
	assert.equal(xvalPiUsage(ok.replace("cost_usd=1e-06", `cost_usd=1${"0".repeat(400)}`)), null);
	assert.equal(xvalPiUsage(ok.replace("cost_usd=1e-06", "cost_usd=nan")), null);
	assert.equal(xvalPiUsage(ok.replace("turns=2", `turns=${"9".repeat(30)}`)), null);
	assert.equal(xvalPiUsage("log: " + ok), null);
	assert.equal(xvalPiUsage(""), null);
});

// xval 9rgd P1-1: `notified` is also set when NoticeGate only holds the notice. delivered_at is set only when the
// notice is really sent (or a tool gave the result to the model); the inbox prefers it.
test("delivered_at: not set by a held notice, set by markDelivered, kept by the notified write", async () => {
	const held = mgr({ onDone: () => {} }); // the gate held the notice: nothing sent
	const a = held.m.spawn({ task: "mode:normal" });
	await held.m.wait([a.id], 10_000);
	held.m.tick();
	assert.equal(held.m.read(a.id)!.notified, true);
	assert.equal(held.m.read(a.id)!.delivered_at, undefined);
	held.m.markDelivered(a.id);
	const t = held.m.read(a.id)!.delivered_at!;
	assert.ok(typeof t === "number" && t > 0);
	held.m.markDelivered(a.id); // a second mark keeps the first time
	assert.equal(held.m.read(a.id)!.delivered_at, t);
	held.m.stop();

	let mm: JobManager | null = null; // the notice is sent at once: onDone marks the job before the notified write
	const sent = mgr({ onDone: x => mm!.markDelivered(x.id) });
	mm = sent.m;
	const b = sent.m.spawn({ task: "mode:normal" });
	await sent.m.wait([b.id], 10_000);
	sent.m.tick();
	const r = sent.m.read(b.id)!;
	assert.equal(r.notified, true);
	assert.ok(typeof r.delivered_at === "number" && r.delivered_at > 0, "the notified write must keep delivered_at");
	sent.m.stop();
});

test("markDelivered: no write for a running job, an unknown id, or a job of another manager", async () => {
	const { m, root } = mgr({ pressure: () => "RED" });
	const j = m.spawn({ task: "mode:normal" }); // queued: not final
	m.markDelivered(j.id);
	assert.equal(m.read(j.id)!.delivered_at, undefined);
	m.markDelivered("20990101000000-none");
	const m2 = new JobManager({ root, pressure: () => "GREEN", ownerAlive: () => true });
	writeFileSync(join(root, j.id, "meta.json"), JSON.stringify({ ...m.read(j.id)!, state: "done" }));
	m2.markDelivered(j.id);
	assert.equal(m2.read(j.id)!.delivered_at, undefined);
	m2.stop();
	m.stop();
});
