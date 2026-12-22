import assert from "node:assert/strict";
import { test } from "node:test";
import { NoticeGate } from "../lib/notice.ts";

const gate = () => {
	const sent: [string, boolean][] = [];
	return { sent, g: new NoticeGate<{ id: string }>((m, trigger) => sent.push([m.id, trigger])) };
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
