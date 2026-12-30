/** Detect successful bash pipelines that can hide a failed earlier stage. */

export const MASKED_PIPE_ENV = "APEX_MASKED_PIPE_WARN";
export const MASKED_PIPE_WARNING = "[apex-maskedpipe: a pipeline returned exit code 0, but its output has an error line. Check the pipeline stages.]";

// Bare markers at a line start, or shell and coreutils errors with "prog: [path: ]" prefixes.
const ERROR_LINE = /^(?:Traceback(?: \(most recent call last\):)?|fatal:|error:)(?:\s|$)|^(?:[^\s:]+: )*(?:No such file or directory|command not found|Permission denied)[ \t]*$/m;
// Stages that print text from files or search results: their output can contain marker words as data.
const SEARCH = new Set(["rg", "grep", "egrep", "fgrep", "ag", "ack", "zgrep"]);
const READERS = new Set(["cat", "tail", "head", "less", "more", "zcat", "bat", "sed", "awk", "jq", "journalctl", "strings"]);
const WRAPPERS = new Set(["sudo", "env", "command", "nice", "nohup", "time", "exec"]);

/** One command list item: its pipeline stages (1 or more) and the operator after it ("&&", "||", ";", "\\n" or "" at the end). */
export type Segment = { stages: string[]; op: string };

/** Command list items of a command, in order. Quotes, `||`, `>|` and `|&` handled. Never throws. */
export function segments(command: unknown): Segment[] {
	if (typeof command !== "string") return [];
	try {
		if (/\bcase\b[\s\S]*\besac\b/.test(command)) return []; // a|b) in a case pattern is no pipe
		const out: Segment[] = [];
		let stages: string[] = [];
		let quote = "";
		let start = 0;
		const endSegment = (i: number, op: string) => {
			stages.push(command.slice(start, i).trim());
			out.push({ stages, op });
			stages = [];
		};
		for (let i = 0; i < command.length; i++) {
			const c = command[i]!;
			if (quote === "'") {
				if (c === "'") quote = "";
				continue;
			}
			if (c === "\\") {
				i++;
				continue;
			}
			if (quote) {
				if (c === quote) quote = "";
				continue;
			}
			if (c === "'" || c === '"' || c === "`") {
				quote = c;
				continue;
			}
			if (c === "|") {
				if (command[i + 1] === "|") { endSegment(i, "||"); start = ++i + 1; continue; }
				if (command[i - 1] === ">") continue;
				stages.push(command.slice(start, i).trim());
				if (command[i + 1] === "&") i++;
				start = i + 1;
				continue;
			}
			if (c === ";" || c === "\n") { endSegment(i, c); start = i + 1; continue; }
			if (c === "&" && command[i + 1] === "&") { endSegment(i, "&&"); start = ++i + 1; }
		}
		endSegment(command.length, "");
		return out;
	} catch {
		return [];
	}
}

/** Pipelines of a command: each is the list of its stages (2 or more). Never throws. */
export function pipelines(command: unknown): string[][] {
	return segments(command).filter(s => s.stages.length > 1).map(s => s.stages);
}

/** First stage of the first pipeline, or null. */
export function firstPipelineStage(command: unknown): string | null {
	return pipelines(command)[0]?.[0] ?? null;
}

/** Command word of one stage: skips VAR=x, wrappers and `timeout N`; basename of a path; `git ... grep|log|show` gives "git read". */
export function stageCommand(stage: string): string {
	const words = stage.replace(/^[({\s]+/, "").split(/\s+/).filter(Boolean);
	let i = 0;
	while (i < words.length) {
		const w = words[i]!;
		if (/^[A-Za-z_][A-Za-z0-9_]*=/.test(w) || WRAPPERS.has(w)) { i++; continue; }
		if (w === "timeout") { i += 2; continue; }
		break;
	}
	const cmd = (words[i] ?? "").replace(/^.*\//, "");
	if (cmd === "git" && words.slice(i + 1).some(w => w === "grep" || w === "log" || w === "show")) return "git read";
	return cmd;
}

/** True when a pipeline prints file or search text: any search stage, or a reader as the first stage. */
export function hasSearchFirstStage(command: unknown): boolean {
	return pipelines(command).some(stages => {
		const cmds = stages.map(stageCommand);
		return cmds.some(c => SEARCH.has(c) || c === "git read") || READERS.has(cmds[0]!);
	});
}

/** True when a successful pipeline shows an error line. Never throws. */
export function hasMaskedPipelineFailure(command: unknown, exitCode: unknown, output: unknown): boolean {
	try {
		return exitCode === 0
			&& typeof output === "string"
			&& pipelines(command).length > 0
			&& !hasSearchFirstStage(command)
			&& ERROR_LINE.test(output);
	} catch {
		return false;
	}
}

/** Text that the model sees: the text parts of a tool result content. */
export function visibleText(content: unknown): string {
	if (!Array.isArray(content)) return "";
	return content.map(p => (p && typeof p === "object" && (p as TextPart).type === "text" && typeof (p as TextPart).text === "string" ? (p as TextPart).text : "")).join("\n");
}

type TextPart = { type: "text"; text: string };
type Part = TextPart | { type: string; [key: string]: unknown };

/** Append one warning line to a result content. Return null when it cannot append. Never throws. */
export function appendMaskedPipelineWarning(content: unknown): Part[] | null {
	return appendWarningLine(content, MASKED_PIPE_WARNING);
}

// ---- G3 false-green chain: `<tests> | tail -2 && git commit` (incident 2026-12-30) ----------------------------

export const FALSE_GREEN_TAG = "apex-maskedpipe";
export const NO_TESTS_WARNING = "[apex-maskedpipe: pytest ran no test (\"no tests ran\", \"collected 0 items\" or \"file or directory not found\"). An exit code 0 here proves nothing. Check the test path and the -k filter.]";

const RUNNERS = new Set(["pytest", "py.test", "jest", "vitest", "rspec", "tox", "nox", "mocha", "ava", "phpunit", "ctest", "trial"]);
const LAUNCHERS = new Set(["uv", "poetry", "pipenv", "pdm", "hatch", "npx", "pnpx", "bunx", "bundle", "uvx", "pipx"]);
const PKG = new Set(["npm", "pnpm", "yarn", "bun"]);
const TEST_SUB = new Set(["go", "cargo", "make", "mvn", "gradle", "gradlew", "dotnet", "mix", "deno", "swift", "rake", "zig"]);
const NO_TESTS_LINE = /^=*\s*no tests ran\b|^collected 0 items\b|^ERROR: file or directory not found:/m;

/** Words of one stage from its command word on: skips VAR=x, wrappers and `timeout N`; the command word is a basename. */
function stageWords(stage: string): string[] {
	const words = stage.replace(/^[({!\s]+/, "").split(/\s+/).filter(Boolean);
	let i = 0;
	while (i < words.length) {
		const w = words[i]!;
		if (/^[A-Za-z_][A-Za-z0-9_]*=/.test(w) || WRAPPERS.has(w)) { i++; continue; }
		if (w === "timeout") { i += 2; continue; }
		break;
	}
	const out = words.slice(i);
	if (out.length) out[0] = out[0]!.replace(/^.*\//, "");
	return out;
}

/** True when the words start a test run: pytest, `python -m pytest`, scripts/test.sh, `npm test`, `go test`, `node --test` and more. */
export function isTestRunner(words: string[], depth = 0): boolean {
	const [cmd = "", ...args] = words;
	if (RUNNERS.has(cmd)) return true;
	if (/^(?:run[-_]?)?tests?(?:[-_.][\w.-]*)?\.sh$/.test(cmd) || /[-_]tests?\.sh$/.test(cmd)) return true;
	if (/^python[\d.]*$/.test(cmd)) {
		const m = args.indexOf("-m");
		return m >= 0 && /^(?:pytest|unittest|tox|nox)$/.test(args[m + 1] ?? "");
	}
	if (cmd === "node") return args.includes("--test");
	const first = args.find(a => !a.startsWith("-")) ?? "";
	if (PKG.has(cmd)) {
		if (/^test(?::|$)/.test(first)) return true;
		const i = args.indexOf(first);
		return (first === "run" || first === "run-script") && /^test(?::|$)/.test(args[i + 1] ?? "");
	}
	if (TEST_SUB.has(cmd)) return /^(?:test|tests|check|spec)(?::|$)/.test(first);
	if (LAUNCHERS.has(cmd) && depth < 3) {
		let rest = args;
		while (rest.length && (rest[0]!.startsWith("-") || rest[0] === "run" || rest[0] === "exec" || rest[0] === "x")) rest = rest.slice(1);
		return isTestRunner(rest.length ? [rest[0]!.replace(/^.*\//, ""), ...rest.slice(1)] : [], depth + 1);
	}
	return false;
}

/** True when the stage is `git [options] commit|push|merge`. */
function isGitPublish(stage: string): boolean {
	const w = stageWords(stage);
	if (w[0] !== "git") return false;
	for (let i = 1; i < w.length; i++) {
		const a = w[i]!;
		if (a === "-C" || a === "-c" || a === "--git-dir" || a === "--work-tree" || a === "--namespace") { i++; continue; }
		if (a.startsWith("-")) continue;
		return a === "commit" || a === "push" || a === "merge";
	}
	return false;
}

/** Command text without here-document bodies: their lines are data, not commands. */
export function stripHeredocs(command: string): string {
	const lines = command.split("\n");
	const out: string[] = [];
	let end: string | null = null;
	let dash = false;
	for (const line of lines) {
		if (end !== null) {
			if ((dash ? line.replace(/^\t+/, "") : line) === end) end = null;
			continue;
		}
		out.push(line);
		const m = /(?<!<)<<(-?)\s*(['"]?)([A-Za-z_][A-Za-z0-9_]*)\2/.exec(line);
		if (m) { end = m[3]!; dash = m[1] === "-"; }
	}
	return out.join("\n");
}

/**
 * Command text as the shell parses it: backslash-newline joined, unquoted comments and here-document bodies removed.
 * Quotes stay. Never throws (returns "" for a non-string).
 */
export function shellText(command: unknown): string {
	if (typeof command !== "string") return "";
	let out = "";
	let quote = "";
	const docs: { end: string; dash: boolean }[] = [];
	for (let i = 0; i < command.length; i++) {
		const c = command[i]!;
		if (quote === "'") {
			out += c;
			if (c === "'") quote = "";
			continue;
		}
		if (c === "\\") {
			if (command[i + 1] === "\n") { i++; continue; }
			out += command.slice(i, i + 2);
			i++;
			continue;
		}
		if (quote) {
			out += c;
			if (c === quote) quote = "";
			continue;
		}
		if (c === "'" || c === '"' || c === "`") { quote = c; out += c; continue; }
		if (c === "#" && (i === 0 || /[\s;&|()<>]/.test(command[i - 1]!))) {
			while (i + 1 < command.length && command[i + 1] !== "\n") i++;
			continue;
		}
		if (c === "<" && command[i + 1] === "<" && command[i + 2] !== "<" && command[i - 1] !== "<") {
			const m = /^<<(-?)[ \t]*(['"]?)([A-Za-z_][A-Za-z0-9_]*)\2/.exec(command.slice(i));
			if (m) {
				docs.push({ end: m[3]!, dash: m[1] === "-" });
				out += m[0];
				i += m[0].length - 1;
				continue;
			}
		}
		out += c;
		if (c === "\n" && docs.length) {
			// skip the bodies of the here-documents that started on this line
			let j = i + 1;
			while (docs.length && j <= command.length) {
				const nl = command.indexOf("\n", j);
				const line = command.slice(j, nl < 0 ? command.length : nl);
				const doc = docs[0]!;
				if ((doc.dash ? line.replace(/^\t+/, "") : line) === doc.end) docs.shift();
				j = nl < 0 ? command.length + 1 : nl + 1;
			}
			i = j - 1;
		}
	}
	return out;
}

/** Pipefail state after one `set` command (null when the words are no `set` command or do not name pipefail). */
function setPipefail(words: string[]): boolean | null {
	if ((words[0] === "builtin" || words[0] === "command") && words[1] === "set") words = words.slice(1);   // xval jas3 P2
	if (words[0] !== "set") return null;
	let state: boolean | null = null;
	for (let k = 1; k < words.length; k++) {
		const w = words[k]!;
		if (w === "--" || w === "-" || !/^[-+][A-Za-z]+$/.test(w)) break;
		for (const ch of w.slice(1)) {
			if (ch !== "o") continue;
			const name = words[++k];
			if (name === "pipefail") state = w[0] === "-";
		}
	}
	return state;
}

/**
 * Block reason when a bash command pipes a test run into head or tail without pipefail and then chains to
 * git commit, push or merge; else null. The exit code of such a pipeline is the exit code of head or tail.
 * Protection: only a real `set` command with pipefail before the pipeline. A hand-written ${PIPESTATUS[...]} test
 * is NOT parsed (xval 0rnq and jas3: each parse rule had a bypass or a false block); the block reason gives the fix.
 * Never throws.
 */
export function falseGreenChainReason(command: unknown): string | null {
	try {
		if (typeof command !== "string") return null;
		const segs = segments(shellText(command));
		let masked = -1;
		let pipefail = false;
		for (let i = 0; i < segs.length; i++) {
			const s = segs[i]!;
			const prevOp = i > 0 ? segs[i - 1]!.op : "";
			if (s.stages.length === 1 && !/^\(/.test(s.stages[0]!)) {
				const state = setPipefail(stageWords(s.stages[0]!));
				if (state !== null && masked < 0) pipefail = state;
			}
			if (masked >= 0) {
				if (prevOp !== "||" && isGitPublish(s.stages[0]!)) {
					const fixed = command.length <= 600 ? ` Fixed command: set -o pipefail; ${command.trim()}` : "";
					return `[${FALSE_GREEN_TAG}] Blocked: the test run is piped into head or tail and then chains to git commit, push or merge. `
						+ "Without pipefail the pipeline returns the exit code of head or tail, so a failed or empty test run (\"no tests ran\") still commits (G3)."
						+ `${fixed} Or run the tests in one call, read the result, and run git in a separate call.`;
				}
				continue;
			}
			if (pipefail || s.stages.length < 2) continue;
			const words = s.stages.map(stageWords);
			const cut = words.findIndex((w, k) => k > 0 && (w[0] === "head" || w[0] === "tail"));
			if (cut > 0 && words.slice(0, cut).some(w => isTestRunner(w))) masked = i;
		}
		return null;
	} catch {
		return null;
	}
}

/**
 * True when a bash result shows that pytest ran no test. Reader or search pipelines (file text) skip the
 * warning only when no pipeline of the command runs tests. Never throws.
 */
export function hasNoTestsRan(command: unknown, output: unknown): boolean {
	try {
		if (typeof output !== "string" || !NO_TESTS_LINE.test(output)) return false;
		const segs = segments(shellText(command));
		if (segs.some(s => s.stages.some(st => isTestRunner(stageWords(st))))) return true;
		return !segs.some(s => {
			const cmds = s.stages.map(stageCommand);
			return cmds.some(c => SEARCH.has(c) || c === "git read") || READERS.has(cmds[0]!);
		});
	} catch {
		return false;
	}
}

/** Append one line to the last text part of a result content. Return null when it cannot append. Never throws. */
export function appendWarningLine(content: unknown, line: string): Part[] | null {
	try {
		if (!Array.isArray(content)) return null;
		for (let i = content.length - 1; i >= 0; i--) {
			const part = content[i];
			if (part && typeof part === "object" && (part as TextPart).type === "text" && typeof (part as TextPart).text === "string") {
				const out = content.slice() as Part[];
				const t = (part as TextPart).text;
				out[i] = { ...(part as TextPart), text: `${t}${t.endsWith("\n") || t === "" ? "" : "\n"}${line}` };
				return out;
			}
		}
		return null;
	} catch {
		return null;
	}
}
