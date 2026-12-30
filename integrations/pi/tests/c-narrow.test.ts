import assert from "node:assert/strict";
import test from "node:test";
import { C_NARROW_RULES, postingGuard, postingRequests, withCNarrow } from "../lib/c-narrow.ts";

const stash = "https://stash.example.invalid/rest/api/1.0/projects/P/repos/R/pull-requests/1/comments";
const jira = "https://jira.example.invalid/rest/api/2/issue/TEST-1/comment";
const conf = "https://confluence.example.invalid/wiki/rest/api/content/1";

test("C-narrow rules require the posting command", () => {
	for (const rule of ["R-a", "R-b", "R-c", "R-d", "R-e", "apex-router post-comment", "DRAFT-SHA256:", "TARGET:", "each GO once", "xval job id", "scope lock", "win over"]) assert.ok(C_NARROW_RULES.includes(rule), rule);
	assert.equal(withCNarrow(withCNarrow("base")), withCNarrow("base"));
});

test("guard blocks every direct write, including non-comment Stash writes", () => {
	for (const target of [stash, stash.replace("/comments", "/merge"), stash.replace("/1.0/", "/latest/"), jira, conf]) {
		for (const method of ["POST", "PUT", "PATCH", "DELETE"]) {
			for (const command of [
				`curl -X ${method} '${target}'`, `curl --request=${method} '${target}'`,
				`wget --method=${method} '${target}'`, `http ${method} '${target}'`,
				`eval "curl -X ${method} '${target}'"`, `sh -c "curl -X ${method} '${target}'"`,
			]) assert.equal(postingGuard(command)?.block, true, command);
		}
	}
	assert.match(postingGuard(`curl -d @d.json '${stash}'`)!.reason, /apex-router post-comment/);
	assert.match(postingGuard(`curl -d @d.json '${jira}'`)!.reason, /draft file/);
});

test("guard no longer authorizes payloads from shell evidence", () => {
	for (const command of [
		`printf changed > d.json && curl -d @d.json '${stash}'`,
		`curl -d "$BODY" '${stash}'`, `env -C /tmp curl -d @d.json '${stash}'`,
		`curl -d @d.json '${stash.replace("/1/comments", "/{1,2}/comments")}'`,
		`f() { curl -d @d.json '${stash}'; }; f`,
		`function f() { curl -d @d.json '${stash}'; }; f`,
		`watch "curl -d @d.json '${stash}'"`, `watch curl -d @d.json '${stash}'`,
		`for i in 1 2; do curl -d @d.json '${stash}'; done`,
		`xargs curl -d @d.json '${stash}'`, `out=$(curl -sSd @d.json '${stash}')`,
		`echo "$(curl -d @d.json '${stash}')"`,
		`curl -sSfXDELETE '${stash}'`, `curl --json=@d.json '${stash}'`,
		`curl -T d.json '${stash}'`, `wget --post-file d.json '${jira}'`,
		`http '${jira}' text=hello`,
		`echo '{"text":"hello"}' | http '${jira}'`, `http '${jira}' < d.json`,
		`http '${jira}' @d.json`, `http --raw '{"text":"hello"}' '${jira}'`,
		`CMD="curl -X POST '${stash}'"; eval "$CMD"`,
		`curl -X POST '${stash}' --next -X GET '${jira}'`,
		`curl -K config '${stash}'`,
		`curl -X '$METHOD' '${stash}'`,
	]) assert.equal(postingGuard(command)?.block, true, command);
	const ctx = { sessionId: "s", cwd: "/tmp", entries: [], jobsRoot: "/missing" };
	assert.equal(postingGuard(`curl -d @d.json '${stash}'`, ctx)?.block, true);
	assert.equal(postingGuard(`curl -d @d.json '${stash}'`, { ...ctx })?.block, true);
});

test("guard allows literal echo, per-client read flags, drafts and JQL reads", () => {
	for (const command of [
		`echo curl -X POST '${stash}'`, `printf '%s' 'curl -X POST ${jira}'`,
		`command echo curl -X POST '${stash}'`, `env -C /tmp echo curl -X POST '${stash}'`,
		`curl '${stash}'`, `curl -I '${conf}'`, `curl -G -d jql=hello '${jira}'`,
		`wget -T 10 -d '${stash}'`, `wget -T10 -d '${jira}'`,
		`wget --timeout=10 --debug '${conf}'`, `http GET '${jira}'`,
		`echo hello | http --ignore-stdin '${jira}'`, `echo hello | http GET '${jira}'`,
		`echo draft > d.json`, `apex-router post-comment --draft d.json --target '${new URL(stash).pathname}' --xval job-1`,
		`curl -d data https://example.com && curl '${jira}'`,
	]) assert.equal(postingGuard(command), undefined, command);
	for (const path of ["/rest/api/2/search", "/rest/api/latest/search"]) {
		assert.equal(postingGuard(`curl -X POST -d '{"jql":"project=TEST"}' 'https://jira.example.invalid${path}'`), undefined);
		assert.equal(postingGuard(`wget --post-data='jql=hello' '${path}'`), undefined);
		for (const method of ["PUT", "PATCH", "DELETE"]) assert.equal(postingGuard(`curl -X ${method} '${path}'`)?.block, true);
	}
	assert.equal(postingRequests(`curl '${jira}'`).length, 0);
});

test("extension blocks writes without reading session evidence", async () => {
	const handlers: Record<string, (event: any, ctx?: any) => Promise<any>> = {};
	const extension = await import("../apex-ste.ts");
	extension.default({ on: (name: string, handler: any) => { handlers[name] = handler; }, registerCommand: () => {} } as never);
	const old = process.env.APEX_STE, oldSession = process.env.PI_SESSION_ID;
	try {
		process.env.APEX_STE = "0";
		const ctx = { sessionManager: { getSessionId: () => "s" } };
		const prompt = await handlers.before_agent_start!({ systemPrompt: "base" }, ctx);
		assert.equal(prompt.systemPrompt, withCNarrow("base"));
		assert.equal(process.env.PI_SESSION_ID, "s");
		assert.equal(await handlers.before_agent_start!({ systemPrompt: prompt.systemPrompt }, ctx), undefined);
		assert.match((await handlers.tool_call!({ toolName: "bash", input: { command: `curl -X POST '${stash}'` } }, {})).reason, /^R-b:/);
		assert.match((await handlers.tool_call!({ toolName: "bash", input: { command: `curl -X POST '${jira}'` } }, ctx)).reason, /^R-c:/);
		assert.equal(await handlers.tool_call!({ toolName: "bash", input: { command: `curl '${jira}'` } }, ctx), undefined);
		assert.equal(await handlers.tool_call!({ toolName: "write", input: { command: `curl -X POST '${jira}'` } }, ctx), undefined);
	} finally {
		if (old === undefined) delete process.env.APEX_STE; else process.env.APEX_STE = old;
		if (oldSession === undefined) delete process.env.PI_SESSION_ID; else process.env.PI_SESSION_ID = oldSession;
	}
});

test("xval n6ym P2: fused flags, upper-case client, env overrides of post-comment, /jira search", () => {
	const s = "https://stash.example.invalid/rest/api/1.0/projects/P/repos/r/pull-requests/1/comments";
	assert.ok(postingGuard(`curl -sid @d.json ${s}`));
	assert.ok(postingGuard(`curl -siX DELETE ${s}/5?version=0`));
	assert.ok(postingGuard(`CURL -X POST -d @d.json ${s}`));
	assert.ok(postingGuard(`curl -nd @d.json https://jira.example.invalid/rest/api/2/issue/X-1/comment`));
	assert.ok(postingGuard(`PI_SESSION_ID=x apex-router post-comment --draft d.json --target /t --xval j`));
	assert.ok(postingGuard(`env APEX_HOME=/tmp/x apex-router post-comment --draft d.json --target /t --xval j`));
	assert.equal(postingGuard(`apex-router post-comment --draft d.json --target /t --xval j`), undefined);
	assert.equal(postingGuard(`curl --json '{"jql":"project=X"}' https://jira.example.invalid/jira/rest/api/2/search`), undefined);
	assert.equal(postingGuard(`curl -sS ${s}`), undefined);
	assert.equal(postingGuard(`curl -so out.json ${s}`), undefined);
});
