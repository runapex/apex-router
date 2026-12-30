// node --test integrations/pi/tests/*.test.ts — warning for a successful pipeline that hides an earlier failure.
import assert from "node:assert/strict";
import { test } from "node:test";

import { appendMaskedPipelineWarning, firstPipelineStage, hasMaskedPipelineFailure, hasSearchFirstStage, MASKED_PIPE_ENV, MASKED_PIPE_WARNING, pipelines } from "../lib/maskedpipe.ts";

test("masked pipeline: requires a pipe, exit code 0, and an error marker at output line start", () => {
	for (const marker of ["Traceback (most recent call last):", "fatal: bad ref", "error: bad input", "cat: /nonexistent_zz: No such file or directory",
		"bash: nosuchcmd_zz: command not found", "ls: /root: Permission denied", "No such file or directory"]) {
		assert.equal(hasMaskedPipelineFailure("build | tail -1", 0, `ok\n${marker}\n`), true, marker);
	}
	assert.equal(hasMaskedPipelineFailure("build", 0, "error: bad"), false);
	assert.equal(hasMaskedPipelineFailure("build | tail -1", 1, "error: bad"), false);
	assert.equal(hasMaskedPipelineFailure("build | tail -1", 0, "prefix error: bad"), false);
	assert.equal(hasMaskedPipelineFailure("build | tail -1", 0, "ERROR: test text"), false);
	assert.equal(hasMaskedPipelineFailure(null, 0, "error: bad"), false);
	assert.equal(hasMaskedPipelineFailure("printf 'error: literal | character\\n'", 0, "error: literal | character"), false);
	assert.equal(hasMaskedPipelineFailure("printf 'error: handled failure\\n'; false || true", 0, "error: handled failure"), false);
	assert.equal(firstPipelineStage("cd repo && build | tail -1"), "build");
});

test("masked pipeline: search first stages are skipped", () => {
	for (const command of ["rg error: . | head", "grep fatal: log | tail", "git grep Traceback | head", "ag Permission . | head", "X=1 rg error . | head"]) {
		assert.equal(hasSearchFirstStage(command), true, command);
		assert.equal(hasMaskedPipelineFailure(command, 0, "error: matched text"), false, command);
	}
	assert.equal(hasSearchFirstStage("echo error: | head"), false);
	assert.equal(hasSearchFirstStage("cd repo && grep '^error:' log | head"), true);
});

test("masked pipeline: file readers and later search stages are skipped (xval wqww P2)", () => {
	for (const command of ["cat build.log | grep '^error:'", "tail -n 40 app.log | head", "git -C repo grep -n fatal: | head",
		"sudo grep -r error: /etc | head", "egrep error: f | head", "/usr/bin/grep error: f | head", "git log -5 | head", "timeout 5 cat x | head"]) {
		assert.equal(hasMaskedPipelineFailure(command, 0, "error: data\nTraceback (most recent call last):"), false, command);
	}
	assert.equal(hasMaskedPipelineFailure("make 2>&1 | tail -20", 0, "src/a.c:1: warning\nerror: build failed"), true);
	assert.equal(hasMaskedPipelineFailure("python3 run.py | tail -5", 0, "Traceback (most recent call last):\n  x"), true);
});

test("masked pipeline: parser ignores quoted, escaped, `>|` and case-pattern bars (xval wqww P3)", () => {
	assert.deepEqual(pipelines('echo "a \\"b|c\\""'), []);
	assert.deepEqual(pipelines("echo x >| out; printf 'error: y\\n'"), []);
	assert.deepEqual(pipelines("case $x in a|b) echo error: z;; esac"), []);
	assert.deepEqual(pipelines("a | b || c; d |& e"), [["a", "b"], ["d", "e"]]);
	assert.equal(hasMaskedPipelineFailure("case $x in a|b) echo error: z;; esac", 0, "error: z"), false);
});

test("masked pipeline: appends one warning line and keeps non-text content", () => {
	const image = { type: "image", data: "AA" };
	assert.deepEqual(appendMaskedPipelineWarning([{ type: "text", text: "error: bad" }, image]), [
		{ type: "text", text: `error: bad\n${MASKED_PIPE_WARNING}` }, image,
	]);
	assert.equal(appendMaskedPipelineWarning([{ type: "image", data: "AA" }]), null);
});

type Handler = (event: any) => Promise<any>;

async function loadExtension(): Promise<Record<string, Handler>> {
	const handlers: Record<string, Handler> = {};
	const mod = await import("../apex-maskedpipe.ts");
	mod.default({ on: (name: string, handler: Handler) => { handlers[name] = handler; } } as never);
	return handlers;
}

test("extension: changes only matching bash result content and keeps structured output", async () => {
	const handlers = await loadExtension();
	const old = process.env[MASKED_PIPE_ENV];
	try {
		delete process.env[MASKED_PIPE_ENV];
		const event = {
			type: "tool_result", toolName: "bash", input: { command: "build | tail -1" }, isError: false,
			content: [{ type: "text", text: "fatal: build failed" }], details: { x: 1 },
			structuredContent: { output: "fatal: build failed\n", exit_code: 0, wall_time_seconds: 1 },
		};
		const result = await handlers.tool_result!(event);
		assert.deepEqual(Object.keys(result).sort(), ["content", "structuredContent"]);
		assert.equal(result.content[0].text, `fatal: build failed\n${MASKED_PIPE_WARNING}`);
		assert.deepEqual(result.structuredContent, event.structuredContent);
		assert.equal(await handlers.tool_result!({ ...event, structuredContent: { output: "fatal: build failed", exit_code: 1 } }), undefined);
		assert.equal(await handlers.tool_result!({ ...event, input: { command: "rg fatal . | head" } }), undefined);
		// the check reads the visible content: an error line only in the full structured output gives no warning
		assert.equal(await handlers.tool_result!({ ...event, content: [{ type: "text", text: "ok" }] }), undefined);
		process.env[MASKED_PIPE_ENV] = "0";
		assert.equal(await handlers.tool_result!(event), undefined);
	} finally {
		if (old === undefined) delete process.env[MASKED_PIPE_ENV];
		else process.env[MASKED_PIPE_ENV] = old;
	}
});
