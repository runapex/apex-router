/** D21 C-narrow rules. Direct visible REST writes never use shell approval evidence. */
import { posix } from "node:path";
import { scan } from "./hangguard.ts";

export const C_NARROW_RULES = [
	"## Autonomy: D21 C-narrow (2026-12-30)",
	"1. R-a: Run X0 and X1 work without a question. Report X1 writes.",
	"2. R-b: Post a Stash PR comment without a question only through apex-router post-comment after an xval GO on the exact text.",
	"Use apex-router post-comment --draft FILE --target <PR comments path> --xval JOB_ID. Record the xval job id in the report.",
	"Start the xval after the draft. The xval task must hold DRAFT-SHA256: <sha256 of the exact payload> and TARGET: <PR comments path> on separate lines.",
	"Use each GO once for that target. Never use a symlinked draft file. The command reads, hashes and sends the same bytes.",
	"Never use curl, wget, http or eval for direct Stash, Jira or Confluence REST writes.",
	"POST to /rest/api/2/search or /rest/api/latest/search is a Jira JQL read, not a text post.",
	"3. R-c: Write Jira and Confluence text to a draft file. Stop for the owner. Never post it.",
	"4. R-d: Do not auto-pick an option. Collect all open questions. Ask them in one batch at task end.",
	"5. R-e: Stop and ask before push, merge, approve, delete or deploy.",
	"The PR merge gate and the approved-PR scope lock in ~/.pi/agent/AGENTS.md stay unchanged.",
	"Those gates win over these rules.",
].join("\n");

export function withCNarrow(prompt: string): string {
	return prompt.includes(C_NARROW_RULES) ? prompt : `${prompt}\n\n${C_NARROW_RULES}`;
}

/** Tokenize literal shell words. Never execute expansion. */
function words(raw: string): string[] {
	const out: string[] = [];
	let word = "", quote = "", active = false;
	for (let i = 0; i < raw.length; i++) {
		const c = raw[i]!;
		if (c === "\\" && quote !== "'") {
			const next = raw[++i] ?? "";
			if (next !== "\n") word += next;
			active = true;
		} else if (quote) {
			if (c === quote) quote = "";
			else word += c;
		} else if (c === "'" || c === '"') { quote = c; active = true; }
		else if (c === "#" && !active) break;
		else if (/\s/.test(c)) {
			if (active) out.push(word);
			word = ""; active = false;
		} else { word += c; active = true; }
	}
	if (active) out.push(word);
	return out;
}

export type Post = { kind: "draft-only" | "stash-comment"; target?: string };
// Keep the context type for callers. Approval evidence no longer belongs to the shell guard.
export type PostingContext = { sessionId: string; cwd: string; entries: any[]; jobsRoot?: string; now?: number };
// Lower case: macOS file systems resolve CURL to curl (xval n6ym P2).
const clientName = (v: string) => v.split("/").pop()!.toLowerCase();
const clients = /^(curl|wget|http|https)$/;

function commandWords(command: string): string[][] {
	const pending = [command], out: string[][] = [], seen = new Set<string>();
	while (pending.length) {
		const source = pending.pop()!;
		if (seen.has(source)) continue;
		seen.add(source);
		const parsed = scan(source);
		for (let index = 0; index < parsed.raw.length; index++) {
			const raw = parsed.raw[index]!;
			// Inspect command substitutions even in echo arguments. Literal echo text stays allowed.
			for (const match of raw.matchAll(/\$\(([^)]*)\)|`([^`]*)`/g)) pending.push(match[1] ?? match[2]!);
			const w = words(raw.replace(/^\s*(?:[\w-]+\s*\(\)\s*)?[({\s]*/, ""));
			let first = 0;
			while (/^\w+=/.test(w[first] ?? "")) first++;
			// Wrappers do not turn literal echo arguments into executable commands.
			let program = first;
			while (/^(command|exec|env|nohup|time)$/.test(clientName(w[program] ?? ""))) {
				const wrapper = clientName(w[program++]!);
				while (w[program]?.startsWith("-") || /^\w+=/.test(w[program] ?? "")) {
					const option = w[program++]!;
					if (wrapper === "env" && /^(?:-C|--chdir|-u|--unset)$/.test(option)) program++;
				}
			}
			if (/^(echo|printf)$/.test(clientName(w[program] ?? ""))) continue;
			if (parsed.seps[index - 1] === "|" || /(?:^|\s)\d*</.test(raw)) w.push("__apex_stdin__");
			out.push(w);
			for (let i = first; i < w.length; i++) {
				const name = clientName(w[i]!);
				if (name === "eval") {
					pending.push(w.slice(i + 1).join(" "));
					// Literal assignments can hide the client in eval's variable argument.
					for (const part of scan(command).raw) {
						for (const assignment of words(part)) {
							if (/^\w+=/.test(assignment)) pending.push(assignment.slice(assignment.indexOf("=") + 1));
						}
					}
				}
				if (name === "watch") for (const arg of w.slice(i + 1)) if (arg.includes(" ")) pending.push(arg);
				if (/^(bash|sh|dash|zsh|ksh)$/.test(name)) {
					for (let j = i + 1; j < w.length && w[j]!.startsWith("-"); j++) {
						if (/^-[^-]*c/.test(w[j]!) && w[j + 1]) { pending.push(w[j + 1]!); break; }
					}
				}
			}
		}
	}
	return out;
}

function classify(value: string, method: string): Post | undefined {
	if (!/\/(?:rest\/(?:api|servicedeskapi)\/|wiki\/rest\/)/i.test(value)) return;
	const host = /^[a-z][a-z\d+.-]*:\/\/([^/]+)/i.exec(value)?.[1] ?? "";
	const rawPath = value.replace(/^[a-z][a-z\d+.-]*:\/\/[^/]+/i, "").split(/[?#]/)[0]!;
	let path = posix.normalize(rawPath);
	try { path = posix.normalize(decodeURIComponent(path)); } catch { /* Keep malformed paths literal. */ }
	const stash = /(^|\.)stash\./i.test(host) || /\/rest\/api\/1\.0\//i.test(path);
	if (!stash && method === "POST" && /^(?:\/[^/]+)?\/rest\/api\/(2|latest)\/search\/?$/.test(path)) return;
	return { kind: stash ? "stash-comment" : "draft-only", target: path };
}

/** Parse each client's flags separately. Unknown request methods fail closed on REST paths. */
export function postingRequests(command: string): Post[] {
	const posts: Post[] = [];
	const segments = commandWords(command).flatMap(segment => {
		const start = segment.findIndex(v => clientName(v) === "curl");
		if (start < 0 || !segment.includes("--next")) return [segment];
		const requests: string[][] = [];
		let current = segment.slice(0, start + 1);
		for (const arg of segment.slice(start + 1)) {
			if (arg === "--next") { requests.push(current); current = ["curl"]; }
			else current.push(arg);
		}
		requests.push(current);
		return requests;
	});
	for (const segment of segments) {
		const start = segment.findIndex(v => clients.test(clientName(v)));
		if (start < 0) continue;
		const client = clientName(segment[start]!);
		const args = segment.slice(start + 1);
		let method = "", body = /^(http|https)$/.test(client) && args.includes("__apex_stdin__") && !args.includes("--ignore-stdin"), get = false, upload = false;
		const paths: string[] = [];
		for (let i = 0; i < args.length; i++) {
			let arg = args[i]!;
			if (client === "curl") {
				// Fused short flags (-sid, -siX DELETE, -nd): the first value flag in the cluster counts (xval n6ym P2).
				const combined = /^-([a-zA-Z]+?)([XdTFGIK])(.*)$/.exec(arg);
				if (combined && !arg.startsWith("--")) arg = `-${combined[2]}${combined[3]}`;
				if (arg === "-X" || arg === "--request") { method = (args[++i] ?? "?").toUpperCase(); continue; }
				if (/^-X.+|^--request=/.test(arg)) { method = arg.replace(/^-X|^--request=/, "").toUpperCase(); continue; }
				if (/^(-G|--get|-I|--head)$/.test(arg)) { get = true; continue; }
				if (arg === "-T" || arg === "--upload-file") { upload = true; i++; continue; }
				if (/^-T.+|^--upload-file=/.test(arg)) { upload = true; continue; }
				if (/^(-d|-F|--data(?:-raw|-binary|-ascii|-urlencode)?|--json|--form(?:-string)?)$/.test(arg)) { body = true; i++; continue; }
				if (/^-[dF].+|^--(?:data(?:-raw|-binary|-ascii|-urlencode)?|json|form(?:-string)?)=/.test(arg)) { body = true; continue; }
				if (arg === "-K" || arg === "--config" || /^-K.+|^--config=/.test(arg)) {
					// Config files can set a write method. Do not treat a visible REST target as a read.
					method ||= "?";
					if (arg === "-K" || arg === "--config") i++;
					continue;
				}
				if (/^(-H|--header|-u|--user|-o|--output|-A|--user-agent|-e|--referer)$/.test(arg)) { i++; continue; }
			} else if (client === "wget") {
				if (arg === "--method") { method = (args[++i] ?? "?").toUpperCase(); continue; }
				if (arg.startsWith("--method=")) { method = arg.slice(9).toUpperCase(); continue; }
				if (/^--(?:post|body)-(data|file)$/.test(arg)) { body = true; i++; continue; }
				if (/^--(?:post|body)-(data|file)=/.test(arg)) { body = true; continue; }
				if (/^(-T|--timeout|-O|--output-document|--header|--user|--password)$/.test(arg)) { i++; continue; }
				// wget -d is debug. wget -T is timeout. Neither changes the method.
			} else {
				if (/^(POST|PUT|PATCH|DELETE|GET|HEAD|OPTIONS)$/i.test(arg)) { method = arg.toUpperCase(); continue; }
				if (/^[\w.-]+:?=(?!=)|^@|^[\w.-]+@/.test(arg)) { body = true; continue; }
				if (arg === "--raw") { body = true; i++; continue; }
				if (arg.startsWith("--raw=")) { body = true; continue; }
			}
			if (arg === "--url") { paths.push(args[++i] ?? ""); continue; }
			if (arg.startsWith("--url=")) { paths.push(arg.slice(6)); continue; }
			if (!arg.startsWith("-")) paths.push(arg);
		}
		method ||= get ? "GET" : upload ? "PUT" : body ? "POST" : "GET";
		if (/^(GET|HEAD|OPTIONS)$/.test(method)) continue;
		for (const path of paths) {
			const post = classify(path, method);
			if (post) posts.push(post);
		}
	}
	return posts;
}

export function postingGuard(command: string, _ctx?: PostingContext): { block: true; reason: string } | undefined {
	// post-comment trusts PI_SESSION_ID, APEX_HOME and the hosts file; an override can point it to forged evidence (xval n6ym P2).
	if (/\bpost-comment\b/.test(command) && /\b(PI_SESSION_ID|APEX_HOME|APEX_STASH_URL)=|\benv\b|\bexport\b/.test(command)) return {
		block: true, reason: "R-b: run apex-router post-comment with no PI_SESSION_ID, APEX_HOME or APEX_STASH_URL override and no env or export.",
	};
	const posts = postingRequests(command);
	if (posts.some(p => p.kind === "draft-only")) return {
		block: true, reason: "R-c: Jira and Confluence REST writes are blocked. Keep text in a draft file. Stop for the owner.",
	};
	if (posts.length) return {
		block: true, reason: "R-b: Direct Stash REST writes are blocked. Use apex-router post-comment with a draft file and xval job id.",
	};
	return undefined;
}
