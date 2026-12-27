import assert from "node:assert/strict";
import { test } from "node:test";
import { NOTICE_BUDGET, NOTICE_CUT_LINE, NOTICE_JOB_MAX, NOTICE_JOB_MIN, NOTICE_LAST_LINE, NoticeGate, cutText, noticeText } from "../lib/notice.ts";

const gate = () => {
	const sent: [string, boolean][] = []; // one item = one message: the job ids (joined with "+"), the trigger
	return { sent, g: new NoticeGate<{ id: string }>((ms, trigger) => sent.push([ms.map(m => m.id).join("+"), trigger])) };
};

test("NoticeGate: out of a run, the notice goes out at once and starts a turn", () => {
	const { g, sent } = gate();
	assert.equal(g.notify({ id: "a" }), "sent");
	assert.deepEqual(sent, [["a", true]]);
});

test("NoticeGate: in a run the notice is held; agent_wait gives the result; no late notice at the settle", () => {
	const { g, sent } = gate();
	g.runStart();
	assert.equal(g.notify({ id: "a" }), "held");
	assert.equal(g.notify({ id: "b" }), "held");
	g.markDelivered("a"); // the model got the result of a from agent_wait
	assert.deepEqual(sent, []);
	assert.equal(g.settled(), 1);
	assert.deepEqual(sent, [["b", true]]); // b was not read: its notice goes out, one time
	assert.equal(g.settled(), 0);
	assert.deepEqual(g.heldIds(), []);
});

test("NoticeGate: a result that a tool delivered before the job-done call gets no notice", () => {
	const { g, sent } = gate();
	g.markDelivered("a");
	assert.equal(g.notify({ id: "a" }), "dropped");
	g.runStart();
	assert.equal(g.notify({ id: "a" }), "dropped");
	assert.equal(g.settled(), 0);
	assert.deepEqual(sent, []);
});

test("NoticeGate: after an abort the held notices go out and start no turn", () => {
	const { g, sent } = gate();
	g.runStart();
	g.notify({ id: "a" });
	assert.equal(g.settled(true), 1);
	assert.deepEqual(sent, [["a", false]]);
	assert.equal(g.notify({ id: "b" }), "sent"); // the session is idle again
	assert.deepEqual(sent[1], ["b", true]);
});

test("NoticeGate: a second run holds again; one job gives one notice", () => {
	const { g, sent } = gate();
	g.runStart();
	g.notify({ id: "a" });
	g.notify({ id: "a" });
	g.settled();
	g.runStart();
	g.notify({ id: "c" });
	assert.deepEqual(sent, [["a", true]]);
	g.settled();
	assert.deepEqual(sent, [["a", true], ["c", true]]);
});

test("NoticeGate: 2 or more held notices go out as one message (one run, not one run for each job)", () => {
	const { g, sent } = gate();
	g.runStart();
	g.notify({ id: "a" });
	g.notify({ id: "b" });
	g.notify({ id: "c" });
	g.markDelivered("b");
	assert.equal(g.settled(), 2);
	assert.deepEqual(sent, [["a+c", true]]);
	g.runStart();
	g.notify({ id: "d" });
	g.notify({ id: "e" });
	assert.equal(g.settled(true), 2);
	assert.deepEqual(sent[1], ["d+e", false]);
});

// The text before the size budget (apex-agents.ts until 2026-12-27): status, the first 4,000 characters, the Full result line.
const oldText = (ps: { status: string; text: string; id: string }[]) =>
	ps.map(p => `${p.status}\n\n${p.text.slice(0, 4000)}\n\nFull result: agent_result ${p.id}`).join("\n\n---\n\n");
const jobs = (n: number, text: (i: number) => unknown) =>
	Array.from({ length: n }, (_, i) => ({ status: `Sub-agent job j${i} reviewer done · 10s · 3 turns · $0.100`, text: text(i), id: `j${i}` }));

test("noticeText: the constants", () => {
	assert.deepEqual([NOTICE_BUDGET, NOTICE_JOB_MAX, NOTICE_JOB_MIN, NOTICE_LAST_LINE], [12_000, 4_000, 400, 200]);
});

test("noticeText: 1 job and 3 jobs give the same text as before, also with a long result", () => {
	for (const n of [1, 2, 3]) {
		const ps = jobs(n, i => `line ${i}\n` + "x".repeat(i === 0 ? 9_000 : 100));
		assert.equal(noticeText(ps), oldText(ps as { status: string; text: string; id: string }[]));
		assert.ok(!noticeText(ps).includes(NOTICE_CUT_LINE));
	}
});

test("noticeText: 4 jobs get 3,000 characters each and the cut line", () => {
	const ps = jobs(4, i => String(i).repeat(5_000));
	const t = noticeText(ps);
	const parts = t.split("\n\n---\n\n");
	assert.equal(parts.length, 4);
	for (let i = 0; i < 4; i++) {
		assert.ok(parts[i].includes(`\n\n${String(i).repeat(3_000)}\n\nFull result: agent_result j${i}`));
		assert.ok(!parts[i].includes(String(i).repeat(3_001)));
	}
	assert.ok(t.endsWith(`\n\n${NOTICE_CUT_LINE}`));
});

test("noticeText: 4 short results are not cut and get no cut line", () => {
	const ps = jobs(4, i => `ok ${i}`);
	assert.equal(noticeText(ps), oldText(ps as { status: string; text: string; id: string }[]));
});

test("noticeText: 40 jobs get the short form with the last line that is not empty", () => {
	const ps = jobs(40, i => `finding 1\nfinding 2\n\nVERDICT: GO ${i}\n  \n\n`);
	const t = noticeText(ps);
	const parts = t.replace(`\n\n${NOTICE_CUT_LINE}`, "").split("\n\n---\n\n");
	assert.equal(parts.length, 40);
	parts.forEach((p, i) => assert.equal(p, `${ps[i].status}\n\nVERDICT: GO ${i}`));
	assert.ok(!t.includes("Full result:"));
	assert.ok(!t.includes("finding 1"));
	assert.ok(t.endsWith(`\n\n${NOTICE_CUT_LINE}`));
});

test("noticeText: the short form cuts the last line to 200 characters", () => {
	const t = noticeText(jobs(40, () => "y".repeat(500)));
	assert.ok(t.includes("y".repeat(200)));
	assert.ok(!t.includes("y".repeat(201)));
	assert.ok(t.endsWith(NOTICE_CUT_LINE));
});

test("noticeText: a result of spaces only gives an empty text", () => {
	assert.equal(noticeText(jobs(1, () => "   ")), oldText(jobs(1, () => "   ") as { status: string; text: string; id: string }[]));
	const t = noticeText(jobs(40, () => "  \n   \n"));
	assert.equal(t.split("\n\n---\n\n")[0], `${jobs(1, () => "")[0].status}\n\n`);
	assert.ok(t.endsWith(`\n\n${NOTICE_CUT_LINE}`)); // the white space is left out: the cut line says so (xval qvz3 P1)
	assert.ok(noticeText(jobs(31, () => "\r\n\r\n")).endsWith(NOTICE_CUT_LINE));
	assert.ok(!noticeText(jobs(40, () => "")).includes(NOTICE_CUT_LINE)); // an empty result: nothing is left out
	assert.ok(!noticeText(jobs(40, () => "VERDICT: GO")).includes(NOTICE_CUT_LINE)); // the full result is shown
});

test("noticeText: 1 to 3 jobs keep the text of before for each budget", () => {
	const mk = () => jobs(3, () => "x".repeat(199) + "\u{1F600}" + "y".repeat(5000));
	for (const budget of [0, 1, 399, 1200, NaN]) {
		assert.equal(noticeText(mk(), budget), oldText(mk() as { status: string; text: string; id: string }[]));
	}
});

test("noticeText: a cut does not split a surrogate pair (more than 3 jobs)", () => {
	const face = "\u{1F600}";
	assert.equal(cutText("ab" + face, 3), "ab");
	assert.equal(cutText("ab" + face, 4), "ab" + face);
	assert.equal(cutText("abc", 5), "abc");
	const short = noticeText(jobs(31, () => "x".repeat(199) + face)); // short form, cut at 200
	const long = noticeText(jobs(4, () => "x".repeat(2999) + face + "tail")); // share 3,000
	for (const t of [short, long]) {
		assert.ok((t as unknown as { isWellFormed(): boolean }).isWellFormed());
		assert.ok(t.endsWith(NOTICE_CUT_LINE));
	}
	assert.ok(short.includes(`\n\n${"x".repeat(199)}\n\n---`));
	assert.ok(long.includes(`\n\n${"x".repeat(2999)}\n\nFull result:`));
});

test("noticeText: a result that is not a string counts as an empty text; bad input does not throw", () => {
	for (const v of [undefined, null, 42, { a: 1 }, ["x"]]) {
		assert.equal(noticeText(jobs(1, () => v)), oldText(jobs(1, () => "") as { status: string; text: string; id: string }[]));
		assert.doesNotThrow(() => noticeText(jobs(40, () => v)));
	}
	assert.doesNotThrow(() => noticeText(null as never));
	assert.doesNotThrow(() => noticeText([null, undefined] as never));
	assert.doesNotThrow(() => noticeText(jobs(5, () => "x"), NaN));
});

test("noticeText: 116 jobs stay below 40,000 characters", () => {
	const t = noticeText(jobs(116, i => "r".repeat(4_000) + `\nVERDICT: NO-GO (P1) job ${i} ` + "z".repeat(300)));
	console.log(`116 jobs: ${t.length} characters`);
	assert.ok(t.length < 40_000, String(t.length));
});
