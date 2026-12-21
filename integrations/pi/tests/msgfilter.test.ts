import assert from "node:assert/strict";
import { test } from "node:test";

import {
	DEFAULT_MODEL, eligibility, factDiff, factGate, hasCodeMarkup, factTokens, FilterError, filterEnabled, GUIDE, GUIDE_STRICT, guideFor, MAX_TOKENS, modelSpec,
	needsAttention, numOccursWhole, occursWhole, parseFilterCmd, replaceText, runFilter, stripReportTags, userMessage,
	type Deps, type MessageLike, type Reply, type Request,
} from "../lib/msgfilter.ts";

// Invented text only. The filler keeps the length in the 1200..12000 window.
const FILL = "The build of the demo service ran on the test box and the unit suite passed. ".repeat(16);
const REPORT = `${FILL}\nResult: 3 of 4 checks pass. The cache step took 40 ms. See \`make check\` and ./src/demo/app.py for the code. Ticket DEMO-42 tracks it.\n\nDecisions for you:\n1. Do you want me to merge the branch?`;
const REWRITE = "Decision for you: do you want me to merge the branch?\n\nResult: 3 of 4 checks pass. The cache step took 40 ms. Code: `make check`, ./src/demo/app.py. Ticket DEMO-42 tracks it.";

const msg = (text: string, extra: Partial<MessageLike> = {}): MessageLike => ({
	role: "assistant", stopReason: "stop", content: [{ type: "text", text }], provider: "p", model: "m", usage: { input: 1 }, ...extra,
});
const reply = (text: string, extra: Partial<Reply> = {}): Reply => ({ content: [{ type: "text", text }], stopReason: "stop", usage: { input: 900, output: 120 }, ...extra });

function deps(over: Partial<Deps> = {}, out: Reply | (() => Promise<Reply>) = reply(REWRITE)): Deps & { calls: Request[] } {
	const calls: Request[] = [];
	let t = 1000;
	return {
		enabled: true, hasUI: true, env: {}, now: () => (t += 5),
		complete: async (req: Request) => {
			calls.push(req);
			return typeof out === "function" ? out() : out;
		},
		calls, ...over,
	};
}

test("msgfilter: fixture sizes are in the window", () => {
	assert.ok(REPORT.length >= 1200 && REPORT.length <= 12000, String(REPORT.length));
});

test("msgfilter: switch is off by default; env 1 on; marker on; env 0 wins over the marker", () => {
	assert.equal(filterEnabled({}, false), false);
	assert.equal(filterEnabled({ APEX_MSG_FILTER: "1" }, false), true);
	assert.equal(filterEnabled({}, true), true);
	assert.equal(filterEnabled({ APEX_MSG_FILTER: "0" }, true), false);
	assert.equal(filterEnabled({ APEX_MSG_FILTER: "yes" }, false), false);
});

test("msgfilter: off makes no call and no row", async () => {
	const d = deps({ enabled: false });
	const r = await runFilter(msg(REPORT), d);
	assert.deepEqual(r, { outcome: "skip", reason: "off" });
	assert.equal(d.calls.length, 0);
});

test("msgfilter: model spec and command parse", () => {
	assert.deepEqual(modelSpec({}), { provider: "foundry", id: "it-entra-claude-haiku-5-5", spec: DEFAULT_MODEL });
	assert.deepEqual(modelSpec({ APEX_MSG_FILTER_MODEL: "a/b/c" }), { provider: "a", id: "b/c", spec: "a/b/c" });
	assert.equal(modelSpec({ APEX_MSG_FILTER_MODEL: "nomodel" }), undefined);
	assert.equal(parseFilterCmd("on"), "on");
	assert.equal(parseFilterCmd(" OFF "), "off");
	assert.equal(parseFilterCmd(""), "status");
	assert.equal(parseFilterCmd("original"), "original");
	assert.equal(parseFilterCmd("bogus"), "help");
});

test("msgfilter: each eligibility rule has its reason code", () => {
	const o = { hasUI: true, env: {} };
	assert.equal(eligibility(msg(REPORT), o).ok, true);
	assert.deepEqual(eligibility(msg(REPORT, { role: "user" }), o), { ok: false, reason: "not-assistant" });
	assert.deepEqual(eligibility(msg(REPORT, { stopReason: "length" }), o), { ok: false, reason: "not-stop" });
	const withTool = msg(REPORT, { content: [{ type: "text", text: REPORT }, { type: "toolCall", id: "1", name: "bash", arguments: {} }] });
	assert.deepEqual(eligibility(withTool, o), { ok: false, reason: "tool-call" });
	assert.deepEqual(eligibility(msg(REPORT), { hasUI: false, env: {} }), { ok: false, reason: "no-ui" });
	assert.deepEqual(eligibility(msg(REPORT), { hasUI: true, env: { APEX_AGENT_JOB: "abc" } }), { ok: false, reason: "sub-agent" });
	assert.deepEqual(eligibility(msg("Should I merge?"), o), { ok: false, reason: "too-short" });
	assert.deepEqual(eligibility(msg("x".repeat(12001) + " should i?"), o), { ok: false, reason: "too-long" });
	assert.deepEqual(eligibility(msg(FILL + "All work is done."), o), { ok: false, reason: "no-attention" });
	assert.deepEqual(eligibility(msg(REPORT + "\nThe api_key is in the vault."), o), { ok: false, reason: "credential" });
});

test("msgfilter: text length counts all text blocks joined; 1200 and 12000 are in the window", () => {
	const o = { hasUI: true, env: {} };
	const tail = "\nShould I go on?";
	const at = (n: number) => "a".repeat(n - tail.length) + tail;
	assert.equal(eligibility(msg(at(1200)), o).ok, true);
	assert.equal(eligibility(msg(at(12000)), o).ok, true);
	assert.deepEqual(eligibility(msg(at(1199)), o), { ok: false, reason: "too-short" });
	const half = "b".repeat(700);
	const two = msg("", { content: [{ type: "text", text: half }, { type: "thinking", thinking: "t".repeat(5000) }, { type: "text", text: half + tail }] });
	assert.equal(eligibility(two, o).ok, true);
});

test("msgfilter: attention rule (tail regex on the last 500 chars, full-text regex)", () => {
	assert.equal(needsAttention(`${FILL}Which option do you pick`), true);
	assert.equal(needsAttention(`${FILL}It is blocked by the gate.`), true);
	assert.equal(needsAttention(`${FILL}Is it ok?`), true);
	assert.equal(needsAttention(`## Open items\n${FILL}`), true);
	assert.equal(needsAttention(`Decisions for you are below.\n${FILL}`), true);
	assert.equal(needsAttention(`Should I go on?\n${FILL}`), false); // tail rule sees only the last 500 chars
	assert.equal(needsAttention(`${FILL}All done.`), false);
});

test("msgfilter: credential rule keeps every credential word away from the model", async () => {
	for (const w of ["password", "passwort", "passwd", "secret", "api key", "API-KEY", "apikey", "private key", "Bearer abc", "token = x", "token: y", "onwards"]) {
		const d = deps();
		const r = await runFilter(msg(`${REPORT}\n${w}`), d);
		assert.deepEqual(r, { outcome: "skip", reason: "credential" }, w);
		assert.equal(d.calls.length, 0, w);
	}
});

test("msgfilter: the guide follows the gate mode (strict guide for the strict gate, pilot guide for invented)", async () => {
	assert.equal(guideFor("strict"), GUIDE_STRICT);
	assert.equal(guideFor("invented"), GUIDE);
	assert.notEqual(GUIDE_STRICT, GUIDE);
	for (const [env, want] of [[{}, GUIDE_STRICT], [{ APEX_MSG_FILTER_GATE: "strict" }, GUIDE_STRICT], [{ APEX_MSG_FILTER_GATE: "x" }, GUIDE_STRICT], [{ APEX_MSG_FILTER_GATE: "invented" }, GUIDE]] as const) {
		const d = deps({ env });
		await runFilter(msg(REPORT), d);
		assert.equal(d.calls.length, 1);
		assert.equal(d.calls[0]!.systemPrompt, want, JSON.stringify(env));
	}
	// the strict guide names each token class of the gate, and it has no character that ends the template text
	for (const w of ["number", "id", "path", "file name", "backticks", "A program compares these items"]) assert.ok(GUIDE_STRICT.includes(w), w);
	assert.ok(!GUIDE_STRICT.includes("`") && !GUIDE.includes("`"));
	// rules 1, 2, 7 and 9 of the strict guide are rules 1, 2, 6 and 8 of the pilot guide
	const rule = (g: string, n: number) => g.split("\n").find(l => l.startsWith(`${n}. `))!.slice(3);
	assert.equal(rule(GUIDE_STRICT, 1), rule(GUIDE, 1));
	assert.equal(rule(GUIDE_STRICT, 2), rule(GUIDE, 2));
	assert.equal(rule(GUIDE_STRICT, 7), rule(GUIDE, 6));
	assert.equal(rule(GUIDE_STRICT, 9), rule(GUIDE, 8));
});

test("msgfilter: request has the guide, the report tags, maxTokens and no temperature or thinking", async () => {
	const d = deps();
	await runFilter(msg(REPORT), d);
	assert.equal(d.calls.length, 1);
	const req = d.calls[0]!;
	assert.equal(req.systemPrompt, GUIDE_STRICT); // the default gate is "strict"
	assert.ok(GUIDE.startsWith("You edit one report that an AI coding agent wrote for its user."));
	assert.ok(GUIDE_STRICT.startsWith("You edit one report that an AI coding agent wrote for its user."));
	assert.equal(req.user, `<report>\n${REPORT}\n</report>`);
	assert.equal(req.user, userMessage(REPORT));
	assert.equal(req.maxTokens, MAX_TOKENS);
	assert.deepEqual(Object.keys(req).sort(), ["maxTokens", "signal", "systemPrompt", "user"]);
});

test("msgfilter: a good rewrite replaces the text; row has no text", async () => {
	const r = await runFilter(msg(REPORT), deps());
	assert.equal(r.outcome, "replaced");
	if (r.outcome !== "replaced") return;
	assert.equal(r.original, REPORT);
	assert.deepEqual(r.message.content, [{ type: "text", text: REWRITE }]);
	assert.deepEqual(Object.keys(r.row).sort(), ["cache_read", "cache_write", "chars_in", "chars_out", "gate", "input", "model", "ms", "outcome", "output", "reason", "reasoning", "ts"]);
	assert.equal(r.row.gate, "strict");
	assert.equal(r.row.cache_write, null);
	assert.equal(r.row.cache_read, null); // the fake reply has no cacheRead and no reasoning count
	assert.equal(r.row.reasoning, null);
	const r2 = await runFilter(msg(REPORT), deps({}, reply(REWRITE, { usage: { input: 4, output: 2905, cacheRead: 1100, reasoning: 2300 } })));
	assert.deepEqual([r2.outcome === "replaced" && r2.row.cache_read, r2.outcome === "replaced" && r2.row.reasoning], [1100, 2300]);
	assert.equal(r.row.reason, "ok");
	assert.equal(r.row.chars_in, REPORT.length);
	assert.equal(r.row.chars_out, REWRITE.length);
	assert.equal(r.row.input, 900);
	assert.equal(r.row.output, 120);
	assert.equal(r.row.ms, 5);
	const json = JSON.stringify(r.row);
	for (const piece of ["merge", "DEMO-42", "make check", "demo"]) assert.ok(!json.includes(piece), piece);
});

test("msgfilter: an echoed <report> tag pair is removed", async () => {
	assert.equal(stripReportTags("<report>\nabc\n</report>\n"), "abc");
	const r = await runFilter(msg(REPORT), deps({}, reply(`<report>\n${REWRITE}\n</report>`)));
	assert.equal(r.outcome, "replaced");
	if (r.outcome === "replaced") assert.deepEqual(r.message.content, [{ type: "text", text: REWRITE }]);
});

test("msgfilter: thinking blocks stay unchanged and in order; other fields stay", async () => {
	const th1 = { type: "thinking", thinking: "plan", thinkingSignature: "sig1" };
	const th2 = { type: "thinking", thinking: "check", redacted: true };
	const m = msg("", { content: [th1, { type: "text", text: REPORT.slice(0, 600) }, th2, { type: "text", text: REPORT.slice(600) }], responseId: "r1" });
	const r = await runFilter(m, deps());
	assert.equal(r.outcome, "replaced");
	if (r.outcome !== "replaced") return;
	assert.deepEqual(r.message.content, [th1, { type: "text", text: REWRITE }, th2]);
	const { content: _a, ...restIn } = m;
	const { content: _b, ...restOut } = r.message;
	assert.deepEqual(restOut, restIn);
	assert.equal((r.message.content as unknown[])[0], th1); // same object
	assert.deepEqual(replaceText({ content: [th1] }, "x").content, [th1, { type: "text", text: "x" }]);
});

const kept = async (out: Reply | (() => Promise<Reply>), over: Partial<Deps> = {}) => {
	const r = await runFilter(msg(REPORT), deps(over, out));
	assert.equal(r.outcome, "kept");
	return r.outcome === "kept" ? r : (undefined as never);
};

test("msgfilter: gate reasons (invented and dropped fact tokens)", async () => {
	assert.equal((await kept(reply(REWRITE + " Run `make deploy`."))).reason, "invented-code");
	assert.equal((await kept(reply(REWRITE + " It took 7 s."))).reason, "invented-num");
	assert.equal((await kept(reply(REWRITE + " See ./src/demo/other.py too."))).reason, "invented-id");
	assert.equal((await kept(reply(REWRITE.replace("`make check`, ", "")))).reason, "dropped-code");
	assert.equal((await kept(reply(REWRITE.replace(" The cache step took 40 ms.", "")))).reason, "dropped-num");
	assert.equal((await kept(reply(REWRITE.replace(", ./src/demo/app.py", "")))).reason, "dropped-id");
});

test("msgfilter: gate mode 'invented' permits a dropped token, never an invented token", async () => {
	const env = { APEX_MSG_FILTER_GATE: "invented" };
	for (const drop of ["`make check`, ", " The cache step took 40 ms.", ", ./src/demo/app.py"]) {
		const r = await runFilter(msg(REPORT), deps({ env }, reply(REWRITE.replace(drop, ""))));
		assert.equal(r.outcome, "replaced", drop);
		if (r.outcome === "replaced") assert.equal(r.row.gate, "invented");
	}
	assert.equal((await kept(reply(REWRITE + " Run `make deploy`."), { env })).reason, "invented-code");
	assert.equal((await kept(reply(REWRITE + " It took 7 s."), { env })).reason, "invented-num");
	assert.equal((await kept(reply(REWRITE + " See ./src/demo/other.py too."), { env })).reason, "invented-id");
	// each other value is the strict gate
	for (const v of ["", "strict", "INVENTED", "off", "0"]) {
		assert.equal((await kept(reply(REWRITE.replace("`make check`, ", "")), { env: { APEX_MSG_FILTER_GATE: v } })).reason, "dropped-code", v);
	}
	assert.equal(factGate("See `a.sh`. It took 5 s.", "It took 5 s.", "invented"), undefined);
	assert.equal(factGate("See `a.sh`. It took 5 s.", "It took 5 s."), "dropped-code");
});

test("msgfilter: a part of a token of the original is an invented token (xval 3cmb), in each gate mode", async () => {
	const base = `${FILL}\nThe cache step took 40 ms. Run \`make deploy-prod\` with /srv/config-production.json. Ticket DEMO-123 tracks it.\n\nDecisions for you:\n1. Do you want the merge?`;
	const good = `Decisions for you:\n1. Do you want the merge?\n\nThe cache step took 40 ms. Run \`make deploy-prod\` with /srv/config-production.json. Ticket DEMO-123 tracks it.\n${FILL}`;
	for (const env of [{}, { APEX_MSG_FILTER_GATE: "invented" }]) {
		assert.equal((await runFilter(msg(base), deps({ env }, reply(good)))).outcome, "replaced");
		for (const [add, want] of [[" It took 0 ms.", "invented-num"], [" It took 40 s.", "invented-num"], [" Run \`make deploy\`.", "invented-code"],
			[" See /srv/config for it.", "invented-id"], [" See DEMO-12 too.", "invented-num"]] as const) { // "12" is also a number token: the number rule comes first
			const r = await runFilter(msg(base), deps({ env }, reply(good + add)));
			assert.equal(r.outcome, "kept", add);
			if (r.outcome === "kept") assert.equal(r.reason, want, add);
		}
	}
	assert.deepEqual(factDiff(base, good + " See DEMO-12 too.").invIds, ["DEMO-12"]);
	// A code span of the rewrite must BE a code span of the original. No fallback to the plain text (three review
	// rounds found a way through each tolerant rule: 3cmb a part of a span, wee6 "_" removal, lit4 text joined
	// across a removed span).
	for (const mode of ["strict", "invented"] as const) {
		assert.equal(factGate("Run deployprod.", "Run `deploy_prod`.", mode), "invented-code");
		assert.equal(factGate("Run deploy_prod now.", "Run `deploy_prod` now.", mode), "invented-code"); // backticks on a plain word
		assert.equal(factGate("Run `make deploy-prod` now.", "Run `make deploy-prod` now. Run `deploy-prod`.", mode), "invented-code");
		assert.equal(factGate("Run `make deploy-prod` now.", "Run `make` now. Run `make deploy-prod`.", mode), "invented-code");
		assert.equal(factGate("Command: make `--dry-run` deploy.", "Command: make `--dry-run` deploy. Run `make   deploy`.", mode), "invented-code");
		assert.equal(factGate("Command: make `--dry-run` deploy.", "Command: make `--dry-run` deploy. Run `make deploy`.", mode), "invented-code");
		assert.equal(factGate("Run `make deploy-prod` now.", "Now run `make deploy-prod`.", mode), undefined);
		assert.equal(factGate("Run **`deploy_prod`** now.", "Now run `deploy_prod`.", mode), undefined);
	}
	assert.equal(factGate("Run `deploy_prod`.", "Run deployprod."), "dropped-code");
	assert.equal(factGate("Run `deploy_prod`.", "Run deployprod.", "invented"), undefined);
	assert.equal(factGate("Run `deploy_prod`.", "Run deploy_prod."), undefined); // strict: the token is there, with no backticks
	// whole-token rules
	assert.equal(numOccursWhole("It took 40 ms.", "40ms"), true);
	assert.equal(numOccursWhole("It took 40 ms.", "0ms"), false);
	assert.equal(numOccursWhole("12.5 s", "12"), false);
	assert.equal(numOccursWhole("1,261 jobs", "1261"), true);
	assert.equal(numOccursWhole("v12 to v16", "12"), true);
	assert.equal(occursWhole("Run make deploy.", "make deploy"), true); // a sentence end is not a part of the token
	assert.equal(occursWhole("run make deploy-prod now", "make deploy"), false);
	assert.equal(occursWhole("in src/a/job_record.py", "job_record.py"), false); // a cut path is another token
	assert.equal(occursWhole("x", ""), false);
	assert.deepEqual([...factTokens("a / b and ./ and /tmp/x.").ids], ["/tmp/x"]); // a bare "/" is not an id
});

test("msgfilter: code blocks and odd backticks: the text is not eligible, and such a reply is refused (xval qhyp)", async () => {
	const yes = ["a\n```bash\nmake x\n```", "a\n````\nx\n````", "> ```bash\n> rm -rf build\n> ```", "```make check``` then", "a\n~~~sh\nx\n~~~", "    ```\n    x\n    ```",
		"see ``a`b`` here", "a `make\ndeploy` b", "one ` stray", "<code>make x</code>", "<PRE>x</pre>"];
	for (const t of [...yes, "Run \\`make check`rm -rf build`make check` now.", "Run `make ``deploy`.", "a `` b"]) assert.equal(hasCodeMarkup(t), true, t);
	for (const t of ["Run `make check` and `git push`.", "no code here", "a ~~strike~~ b", "`a` `b`\n`c`"]) assert.equal(hasCodeMarkup(t), false, t);
	// eligibility: no model call for such a report
	for (const add of ["\n```\nmake check\n```\n", "\n> ~~~\n> x\n> ~~~\n", " ``odd`` "]) {
		const d = deps();
		const r = await runFilter(msg(REPORT.replace("Result:", `${add}Result:`)), d);
		assert.deepEqual([r.outcome, r.outcome === "skip" && r.reason, d.calls.length], ["skip", "code-markup", 0], add);
	}
	// the four round-4 replies, and more: each one is refused in each gate mode
	for (const env of [{}, { APEX_MSG_FILTER_GATE: "invented" }]) {
		for (const add of ["\n````bash\nmake check\n```\nrm -rf build\n````", "\n> ```bash\n> rm -rf build\n> ```", "\n~~~sh\nmake deploy\n~~~", "\n```\nrm -rf build",
			" Run ``rm -rf build``.", " Run `rm -rf\nbuild`.", " Run <code>rm -rf build</code>.",
			" Run \\`make check`rm -rf build`make check` now.", " Run `make ``check`."]) { // the last two: xval idr9
			const r = await runFilter(msg(REPORT), deps({ env }, reply(REWRITE + add)));
			assert.deepEqual([r.outcome, r.outcome === "kept" && r.reason], ["kept", "reply-code-markup"], add);
		}
		assert.equal((await kept(reply(REWRITE + " Run `rm -rf build`."), { env })).reason, "invented-code");
	}
});

test("msgfilter: fact token rules (port of factcheck.py)", () => {
	const t = factTokens("Run `make x` at 12 GB, 3,400 ms, EYE-123, ./a/b.py. and abcdef1 #12 and\n1. item\n2) foo 5%\n|---|---|");
	assert.deepEqual([...t.code], ["make x"]);
	assert.deepEqual([...t.nums].sort(), ["12", "123", "12GB", "3400ms", "5%"]);
	assert.deepEqual([...t.ids].sort(), ["#12", "./a/b.py", "EYE-123", "abcdef1"]);
	// end punctuation of an id or path is not a difference; a code span that is plain text in the other is kept
	assert.equal(factGate("See ./a/b.py. Done.", "Done. See ./a/b.py"), undefined);
	assert.equal(factGate("Run `ls -la` now.", "Run ls -la now."), undefined);
	assert.equal(factGate("It took 1,200 ms.", "It took 1200 ms."), undefined);
	assert.equal(factGate("1. go\n2) stop", "go\nstop"), undefined); // a list marker is not a fact
});

test("msgfilter: failures keep the original (stop reason, empty, too many words, unchanged)", async () => {
	assert.equal((await kept(reply(REWRITE, { stopReason: "length" }))).reason, "reply-stop");
	assert.equal((await kept(reply(REWRITE, { stopReason: "error", errorMessage: "x" }))).reason, "reply-stop");
	assert.equal((await kept(reply("  \n "))).reason, "empty");
	assert.equal((await kept(reply("<report>\n</report>"))).reason, "empty");
	assert.equal((await kept(reply(`${REPORT} ${"extra ".repeat(200)}`))).reason, "reply-too-long");
	assert.equal((await kept(reply(REPORT))).reason, "unchanged");
});

test("msgfilter: a thrown error keeps the original; FilterError names no-model", async () => {
	const r = await kept(async () => {
		throw new Error("HTTP 500");
	});
	assert.equal(r.reason, "call-error");
	assert.equal(r.row.input, null);
	assert.ok(!JSON.stringify(r.row).includes("HTTP 500"));
	assert.equal((await kept(async () => {
		throw new FilterError("no-model");
	})).reason, "no-model");
	assert.equal((await kept(reply(REWRITE), { env: { APEX_MSG_FILTER_MODEL: "bad" } })).reason, "no-model");
});

test("msgfilter: the time limit keeps the original and aborts the call", async () => {
	let aborted = false;
	const d = deps({ timeoutMs: 20 });
	d.complete = (req: Request) => new Promise<Reply>((_res, rej) => {
		req.signal.addEventListener("abort", () => {
			aborted = true;
			rej(new Error("aborted"));
		});
	});
	const r = await runFilter(msg(REPORT), d);
	assert.equal(r.outcome, "kept");
	assert.equal(r.reason, "timeout");
	assert.equal(aborted, true);
	// a call that never ends and ignores the signal also stops at the limit
	const d2 = deps({ timeoutMs: 20 });
	d2.complete = () => new Promise<Reply>(() => undefined);
	assert.equal((await runFilter(msg(REPORT), d2)).reason, "timeout");
});

test("msgfilter: runFilter never throws (bad message, bad clock, bad reply)", async () => {
	assert.equal((await runFilter(null as unknown as MessageLike, deps())).outcome, "skip");
	assert.equal((await runFilter({ role: "assistant", stopReason: "stop", content: "text" }, deps())).reason, "too-short");
	const badClock = deps({ now: () => { throw new Error("clock"); } });
	const r = await runFilter(msg(REPORT), badClock);
	assert.equal(r.outcome, "kept");
	assert.equal(r.reason, "internal");
	assert.equal((await kept(null as unknown as Reply)).reason, "reply-stop");
	assert.equal((await kept({ stopReason: "stop", content: 42 } as unknown as Reply)).reason, "empty");
});
