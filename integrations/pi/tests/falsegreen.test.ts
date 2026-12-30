// node --test integrations/pi/tests/*.test.ts — G3 guards: false-green test chain block and "no tests ran" warning.
import assert from "node:assert/strict";
import { test } from "node:test";

import { falseGreenChainReason, hasNoTestsRan, isTestRunner, MASKED_PIPE_ENV, NO_TESTS_WARNING, segments, shellText, stripHeredocs } from "../lib/maskedpipe.ts";

const BLOCK = [
	// the G3 incident command
	"scripts/test.sh tests/test_nomatch*.py -q 2>&1 | tail -2 && git commit -am 'x'",
	"APEX_TEST_PYTHON=/srv/x/.venv/bin/python PYTHONPATH=src scripts/test.sh -q | tail -2 && git add -A && git commit -m x",
	"pytest -q | tail -1 && git push",
	"python -m pytest tests | head -20; git commit -m x",
	"/srv/x/.venv/bin/python3 -m pytest -q 2>&1 | tail -3\ngit merge feature",
	"uv run pytest -q | tail -2 && git commit -m x",
	"node --test integrations/pi/tests/*.test.ts 2>&1 | tail -5 && git -C /srv/x commit -m x",
	"npm test | tail && git push origin HEAD",
	"npm run test:unit | tail -3 && git commit -m x",
	"go test ./... | tail -1 && git commit -m x",
	"cargo test 2>&1 | tail -5 && git commit -m x",
	"make test |& tail -5 && git commit -m x",
	"bundle exec rspec | tail -3 && git commit -m x",
	"cd /srv/x && timeout 600 pytest -q | tail -2 && git commit -m x",
	"pytest -q | grep -v warn | tail -2 && git commit -m x",
	"pytest -q | tail -2 || true && git commit -m x",
	"set +o pipefail; pytest | tail -2 && git commit -m x",
	// xval 0rnq P1-3: quoted text and PIPESTATUS words are no protection
	'echo "set -o pipefail"; pytest -q | tail -2 && git commit -m x',
	"echo set -o pipefail; pytest -q | tail -2 && git commit -m x",
	"(set -o pipefail); pytest -q | tail -2 && git commit -m x",
	"pytest -q | tail -2 && echo PIPESTATUS && git commit -m x",
	"pytest -q | tail -2; echo ${PIPESTATUS[0]}; git commit -m x",
	"pytest -q | tail -2; [ ${PIPESTATUS[0]} -eq 0 ]; git commit -m x",
	"pytest -q | tail -2; [ ${PIPESTATUS[0]} -eq 0 ] && echo ok; git commit -m x",
	"pytest -q | tail -2; echo x; [ ${PIPESTATUS[0]} -eq 0 ] && git commit -m x",
	"pytest -q | tail -2 && set -o pipefail && git commit -m x",
	// xval 0rnq P1-4: backslash-newline continuation
	"pytest -q | tail -2 && \\\n  git commit -m x",
	"pytest -q | tail -2 \\\n && git commit -m x",
	// a comment does not hide a later line
	"pytest -q | tail -2 # check\ngit commit -m x",
	"# cat <<EOF\npytest -q | tail -2 && git commit -m x",                // a here-document marker in a comment
];

const ALLOW = [
	"set -o pipefail; pytest -q | tail -2 && git commit -m x",
	"set -euo pipefail\nscripts/test.sh -q 2>&1 | tail -2 && git commit -m x",
	"pytest -q && git commit -m x",                                         // no pipe
	"pytest -q | tail -2",                                                  // no git step
	"pytest -q | tail -2; echo done",
	"git commit -m x && pytest -q | tail -2",                               // git before the tests
	"pytest -q | tail -2 || git commit -m x",                               // commit only when tail fails
	"pytest -q | tail -2 && git status && git diff --stat",                 // read-only git
	"pytest -q | tail -2 && git log --oneline -3",
	"git log --oneline | head -5 && git push",                              // no test runner
	"echo pytest | tail -1 && git commit -m x",                             // pytest is an argument
	"grep -rn pytest . | head && git commit -m x",
	"cat test.log | tail -2 && git commit -m x",
	"pytest -q > out.txt; tail -2 out.txt && git commit -m x",              // tail is not in the pipe
	"pytest -q 2>&1 | tee log.txt && git commit -m x",                      // tee is not head or tail
	"git commit -m 'run pytest | tail -2 && git push'",                     // all in quotes
	"cat > run.sh <<'EOF'\npytest -q | tail -2 && git commit -m x\nEOF\nchmod +x run.sh",  // here-document data
	"bash -o pipefail -c 'pytest | tail -2' && git commit -m x",
	"",
	// xval 0rnq P1-1: other forms of set with pipefail
	"set -o errexit -o pipefail; pytest -q | tail -2 && git commit -m x",
	"set -euo pipefail; pytest -q | tail -2 && git commit -m x",
	"set -eo pipefail; pytest -q | tail -2 && git commit -m x",
	"set -e -u -o pipefail\npytest -q | tail -2 && git commit -m x",
	"set -o pipefail -o errexit; pytest -q | tail -2 && git commit -m x",
	"{ set -o pipefail; pytest -q | tail -2; } && git commit -m x",
	// xval 0rnq P1-2: comment text is no command
	"pytest -q | tail -2 # && git commit -m x",
	"pytest -q | tail -2 #git commit -m x",
	"# pytest -q | tail -2 && git commit -m x\necho ok",
	"pytest -q | tail -2 && echo '#' && git status",
	// xval jas3 P2: builtin and command forms of set
	"builtin set -o pipefail; pytest -q | tail -2 && git commit -m x",
	"command set -o pipefail; pytest -q | tail -2 && git commit -m x",
];

// xval jas3: PIPESTATUS tests are not parsed (each parse rule had a bypass or a false block). They are blocked on
// purpose; the reason gives `set -o pipefail` or separate calls. Documented limit, not a defect.
const BLOCK_PIPESTATUS = [
	"pytest -q | tail -2; [ ${PIPESTATUS[0]} -eq 0 ] && git commit -m x",
	"pytest -q | tail -2; test ${PIPESTATUS[0]} -eq 0 && git commit -m x",
	"pytest -q | tail -2; [[ ${PIPESTATUS[0]} == 0 ]] && git add -A && git commit -m x",
	"pytest -q | tail -2; [ \"${PIPESTATUS[0]}\" -eq 0 ] || exit 1; git commit -m x",
	"pytest -q | tail -2 && [ \"${PIPESTATUS[0]}\" -eq 0 ] && git commit -m x",
	"pytest -q | tail -2; test -n '${PIPESTATUS[0]}' && git commit -m x",       // jas3 P1-2 bypass: now blocked
];

test("false-green chain: a PIPESTATUS test is no protection (documented limit)", () => {
	for (const c of BLOCK_PIPESTATUS) assert.ok(falseGreenChainReason(c), c);
});

test("false-green chain: blocks a piped test run that chains to git commit, push or merge", () => {
	for (const c of BLOCK) {
		const r = falseGreenChainReason(c);
		assert.ok(r, c);
		assert.match(r!, /set -o pipefail/);
		assert.match(r!, /separate call/);
	}
});

test("false-green chain: commands that must not be blocked", () => {
	for (const c of ALLOW) assert.equal(falseGreenChainReason(c), null, c);
	for (const v of [null, undefined, 42, {}, ["pytest | tail && git commit"]]) assert.equal(falseGreenChainReason(v), null);
});

test("false-green chain: the reason holds the fixed command, and the fixed command is not blocked", () => {
	const c = "scripts/test.sh tests/x.py -q 2>&1 | tail -2 && git commit -m x";
	const r = falseGreenChainReason(c)!;
	const fixed = `set -o pipefail; ${c}`;
	assert.ok(r.includes(`Fixed command: ${fixed}`));
	assert.equal(falseGreenChainReason(fixed), null);
	// a very long command gives no copy, only the instruction
	const long = `pytest ${"a".repeat(700)} | tail -2 && git commit -m x`;
	assert.ok(!falseGreenChainReason(long)!.includes("Fixed command"));
});

test("false-green chain: test runner detection", () => {
	for (const w of [["pytest"], ["py.test"], ["test.sh"], ["run-tests.sh"], ["unit_test.sh"], ["python3", "-m", "pytest"], ["python3.12", "-m", "unittest"],
		["node", "--test", "x"], ["npm", "test"], ["yarn", "run", "test"], ["go", "test", "./..."], ["cargo", "test"], ["make", "test"],
		["uv", "run", "--frozen", "pytest"], ["npx", "jest"], ["bundle", "exec", "rspec"], ["poetry", "run", "python", "-m", "pytest"]]) {
		assert.ok(isTestRunner(w), w.join(" "));
	}
	for (const w of [[], ["python3", "run.py"], ["node", "x.js"], ["npm", "install"], ["make"], ["go", "build"], ["echo", "pytest"], ["attest"],
		["uv", "sync"], ["contest.sh"], ["git", "status"]]) {
		assert.ok(!isTestRunner(w), w.join(" "));
	}
});

test("false-green chain: segments keep order and operators; here-documents are removed", () => {
	assert.deepEqual(segments("a | b && c; d || e"), [
		{ stages: ["a", "b"], op: "&&" }, { stages: ["c"], op: ";" }, { stages: ["d"], op: "||" }, { stages: ["e"], op: "" },
	]);
	assert.equal(stripHeredocs("cat <<-EOF\n\tx | y\n\tEOF\nz"), "cat <<-EOF\nz");
	assert.equal(stripHeredocs("cat <<< 'a' && b"), "cat <<< 'a' && b");
	assert.equal(shellText("a && \\\n b # c && d\ne"), "a &&  b \ne");
	assert.equal(shellText("echo '#x' \"#y\" $# a#b"), "echo '#x' \"#y\" $# a#b");
	assert.equal(shellText("echo 'a\\\nb'"), "echo 'a\\\nb'");                              // no join in single quotes
	assert.equal(shellText("cat <<-EOF # c\n\tx | y\n\tEOF\nz"), "cat <<-EOF \nz");
	assert.equal(shellText("cat <<'A' <<B\n1\nA\n2\nB\nz"), "cat <<'A' <<B\nz");
	assert.equal(shellText("cat <<< 'a' && b"), "cat <<< 'a' && b");
	assert.equal(shellText(42), "");
});

test("no tests ran: warns on pytest lines at line start", () => {
	for (const out of ["============================ no tests ran in 0.01s =============================",
		"collected 0 items\n\nno tests ran", "ERROR: file or directory not found: tests/test_zz.py\n", "no tests ran in 0.02s"]) {
		assert.equal(hasNoTestsRan("scripts/test.sh tests/test_zz.py -q 2>&1 | tail -2", out), true, out);
		assert.equal(hasNoTestsRan("pytest -q", `x\n${out}`), true, out);
	}
});

test("no tests ran: commands and outputs that give no warning", () => {
	assert.equal(hasNoTestsRan("pytest -q", "3 passed in 0.1s"), false);
	assert.equal(hasNoTestsRan("pytest -q", "collected 10 items\n10 passed"), false);
	assert.equal(hasNoTestsRan("pytest -q", "log: no tests ran in 0.01s"), false);              // not at line start
	assert.equal(hasNoTestsRan("rg 'no tests ran' .", "no tests ran in 0.01s"), false);         // search output
	assert.equal(hasNoTestsRan("cat log.txt", "collected 0 items"), false);                     // file text
	assert.equal(hasNoTestsRan("tail -5 log.txt", "no tests ran in 0.01s"), false);
	assert.equal(hasNoTestsRan("git show HEAD | head", "no tests ran"), false);
	assert.equal(hasNoTestsRan("cat log.txt # pytest -q", "no tests ran"), false);         // pytest in a comment
});

test("no tests ran: a reader pipeline does not skip a test pipeline in the same command (xval 0rnq P2-5)", () => {
	assert.equal(hasNoTestsRan("cat pyproject.toml; pytest -q | tail -2", "no tests ran in 0.01s"), true);
	assert.equal(hasNoTestsRan("rg x src && scripts/test.sh -q", "collected 0 items"), true);
	assert.equal(hasNoTestsRan("pytest -q | grep -v warn", "no tests ran in 0.01s"), true);
	assert.equal(hasNoTestsRan("pytest -q", null), false);
	assert.equal(hasNoTestsRan(null, 42), false);
});

type Handler = (event: any) => Promise<any>;

async function loadExtension(): Promise<Record<string, Handler>> {
	const handlers: Record<string, Handler> = {};
	const mod = await import("../apex-maskedpipe.ts");
	mod.default({ on: (name: string, handler: Handler) => { handlers[name] = handler; } } as never);
	return handlers;
}

test("extension: tool_call blocks the G3 chain and passes other calls", async () => {
	const handlers = await loadExtension();
	const old = process.env[MASKED_PIPE_ENV];
	try {
		delete process.env[MASKED_PIPE_ENV];
		const bad = { type: "tool_call", toolName: "bash", toolCallId: "1", input: { command: "pytest -q | tail -2 && git commit -m x" } };
		const r = await handlers.tool_call!(bad);
		assert.equal(r.block, true);
		assert.match(r.reason, /set -o pipefail; pytest -q \| tail -2 && git commit -m x/);
		assert.equal(bad.input.command, "pytest -q | tail -2 && git commit -m x");                // input unchanged
		assert.equal(await handlers.tool_call!({ ...bad, input: { command: "pytest -q && git commit -m x" } }), undefined);
		assert.equal(await handlers.tool_call!({ ...bad, toolName: "read", input: { path: "x" } }), undefined);
		assert.equal(await handlers.tool_call!({ ...bad, input: undefined }), undefined);
		process.env[MASKED_PIPE_ENV] = "0";
		assert.equal(await handlers.tool_call!(bad), undefined);
	} finally {
		if (old === undefined) delete process.env[MASKED_PIPE_ENV];
		else process.env[MASKED_PIPE_ENV] = old;
	}
});

test("extension: tool_result warns after a run with no tests and keeps structured output", async () => {
	const handlers = await loadExtension();
	const old = process.env[MASKED_PIPE_ENV];
	try {
		delete process.env[MASKED_PIPE_ENV];
		const event = {
			type: "tool_result", toolName: "bash", input: { command: "scripts/test.sh tests/zz*.py -q 2>&1 | tail -2" }, isError: false,
			content: [{ type: "text", text: "\nno tests ran in 0.01s" }], details: {},
			structuredContent: { output: "\nno tests ran in 0.01s\n", exit_code: 0 },
		};
		const r = await handlers.tool_result!(event);
		assert.equal(r.content[0].text, `\nno tests ran in 0.01s\n${NO_TESTS_WARNING}`);
		assert.deepEqual(r.structuredContent, event.structuredContent);
		// both warnings: an error line and no tests
		const both = await handlers.tool_result!({ ...event, content: [{ type: "text", text: "ERROR: file or directory not found: tests/zz.py\nerror: x" }] });
		assert.equal((both.content[0].text.match(/\[apex-maskedpipe:/g) ?? []).length, 2);
		assert.equal(await handlers.tool_result!({ ...event, content: [{ type: "text", text: "5 passed" }] }), undefined);
		process.env[MASKED_PIPE_ENV] = "0";
		assert.equal(await handlers.tool_result!(event), undefined);
	} finally {
		if (old === undefined) delete process.env[MASKED_PIPE_ENV];
		else process.env[MASKED_PIPE_ENV] = old;
	}
});

test("G5: the built-in worker prompt tells the worker to use a temp APEX_HOME", async () => {
	const { BUILTIN } = await import("../lib/agentdefs.ts");
	const worker = BUILTIN.find(a => a.name === "worker")!;
	const lines = worker.prompt.split("\n");
	assert.equal(lines.filter(l => /temp APEX_HOME/.test(l)).length, 1);
	assert.ok(lines.some(l => l.includes("export APEX_HOME=$(mktemp -d)")));
	assert.ok(lines.indexOf(lines.find(l => /temp APEX_HOME/.test(l))!) < lines.findIndex(l => l.startsWith("Return:")));
});
