/**
 * toollimit — limit for long bash results (head, tail and a file path). No pi import; the extension is
 * apex-toollimit.ts.
 *
 * Measured in 14 days: tool results of 8,000 characters or more were 12 % of the results and 54 % of the result
 * characters; bash gave 77 % of the characters. Each result character goes to the prompt cache once and is read
 * again in each later turn.
 *
 * Active only when APEX_TOOL_LIMIT is a whole number N >= TOOL_LIMIT_MIN. A bash result with more than N text
 * characters: the full text goes to a file (mode 0600), and the result becomes the first 40 % of N, one marker line,
 * and the last 40 % of N. A cut moves to a line end when one is within LINE_SNAP characters before the head cut (or
 * after the tail cut), so the head and the tail never pass 40 % of N. A cut never splits a surrogate pair.
 * A failure (no file) gives null: the caller keeps the result unchanged. No function here throws.
 */
import { chmodSync, mkdirSync, readdirSync, rmdirSync, statSync, unlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";

export const TOOL_LIMIT_ENV = "APEX_TOOL_LIMIT";
export const TOOL_LIMIT_MIN = 2000;
export const HEAD_SHARE = 0.4;
export const TAIL_SHARE = 0.4;
export const LINE_SNAP = 200;
export const TOOLOUT_KEEP_DAYS = 14;
const DAY_MS = 86_400_000;

/** N of APEX_TOOL_LIMIT, or undefined (off): only digits, a whole number from TOOL_LIMIT_MIN to 1e9. */
export function parseToolLimit(v: unknown): number | undefined {
	if (typeof v !== "string" || !/^[0-9]{1,10}$/.test(v.trim())) return undefined;
	const n = Number(v.trim());
	return Number.isSafeInteger(n) && n >= TOOL_LIMIT_MIN && n <= 1_000_000_000 ? n : undefined;
}

const isHigh = (c: number) => c >= 0xd800 && c <= 0xdbff;
const isLow = (c: number) => c >= 0xdc00 && c <= 0xdfff;

/** End index of the head (exclusive), at most `want`. */
export function headCut(text: string, want: number): number {
	let h = Math.max(0, Math.min(Math.floor(want), text.length));
	if (h >= text.length) return text.length;
	const nl = text.lastIndexOf("\n", h - 1);
	if (nl >= 0 && h - (nl + 1) <= LINE_SNAP) return nl + 1;
	if (h > 0 && isHigh(text.charCodeAt(h - 1)) && isLow(text.charCodeAt(h))) h--;
	return h;
}

/** Start index of the tail, at least text.length - `want`. */
export function tailCut(text: string, want: number): number {
	let t = Math.max(0, text.length - Math.max(0, Math.floor(want)));
	if (t === 0) return 0;
	if (text.charCodeAt(t - 1) === 10) return t; // already at a line start
	const nl = text.indexOf("\n", t);
	if (nl >= 0 && nl + 1 < text.length && nl + 1 - t <= LINE_SNAP) return nl + 1;
	if (t < text.length && isLow(text.charCodeAt(t)) && isHigh(text.charCodeAt(t - 1))) t++;
	return t;
}

/** Lines of a text: a last line without "\n" counts; a final "\n" starts no new line. */
export function countLines(text: string): number {
	if (text === "") return 0;
	let n = 0;
	for (let i = text.indexOf("\n"); i >= 0; i = text.indexOf("\n", i + 1)) n++;
	return text.endsWith("\n") ? n : n + 1;
}

const fmt = (n: number) => n.toLocaleString("en-US");

export function markerLine(chars: number, lines: number, path: string, headLines: number, tailFrom: number): string {
	return `[apex-toollimit: output cut. Total ${fmt(chars)} characters, ${fmt(lines)} lines. Shown: lines 1-${headLines} and ${tailFrom}-${lines}. `
		+ `Full text: ${path} . Read a part with the read tool (offset, limit) or with grep.]`;
}

/** The limited text, or null when the text is at or below the limit. */
export function limitText(text: string, limit: number, path: string): string | null {
	if (typeof text !== "string" || !(limit >= TOOL_LIMIT_MIN) || text.length <= limit) return null;
	const h = headCut(text, limit * HEAD_SHARE);
	const t = Math.max(h, tailCut(text, limit * TAIL_SHARE));
	const head = text.slice(0, h);
	const tail = text.slice(t);
	const lines = countLines(text);
	const headLines = countLines(head);
	const tailFrom = Math.min(lines, countLines(text.slice(0, t)) + (text.charCodeAt(t - 1) === 10 || t === 0 ? 1 : 0));
	const marker = markerLine(text.length, lines, path, headLines, tailFrom);
	return `${head}${head === "" || head.endsWith("\n") ? "" : "\n"}${marker}\n${tail}`;
}

type Part = { type: string; text?: string; [k: string]: unknown };

/** The text parts of a result content, joined with "\n", or null when there is no text part. */
export function contentText(content: unknown): string | null {
	if (!Array.isArray(content)) return null;
	const texts = content.filter((p): p is Part => !!p && typeof p === "object" && (p as Part).type === "text" && typeof (p as Part).text === "string");
	return texts.length ? texts.map(p => p.text as string).join("\n") : null;
}

const safeName = (s: unknown, fb: string) => {
	const v = typeof s === "string" ? s.replace(/[^A-Za-z0-9._-]/g, "_").slice(0, 80) : "";
	return v && v !== "." && v !== ".." ? v : fb;
};

/** Folder of the full texts: <root>/<session id>, for a job too (its session id is apexjob-<job id>). One root for
 *  all: the path in a marker line stays valid when the job folder moves to the archive, and one prune of the root
 *  covers each folder (xval wpdy P2: a path below the job folder broke after 7 days, and old job folders were never
 *  pruned). */
export function toolOutDir(root: string, sessionId: unknown): string {
	return join(root, safeName(sessionId, "no-session"));
}

let seq = 0;
/** Write the full text to a new file (dir 0700, file 0600). The path, or null on a failure. Never throws. */
export function writeFull(dir: string, text: string, now: number, callId: unknown): string | null {
	try {
		mkdirSync(dir, { recursive: true, mode: 0o700 });
		const p = join(dir, `${now}-${process.pid}-${++seq}-${safeName(callId, "call")}.txt`);
		writeFileSync(p, text, { flag: "wx", mode: 0o600 });
		chmodSync(p, 0o600);
		return p;
	} catch {
		return null;
	}
}

/** Delete files older than keepDays in `dir` and in its sub folders (one level); remove a sub folder that is then
 *  empty. Never throws. */
export function pruneToolOut(dir: string, now: number, keepDays: number = TOOLOUT_KEEP_DAYS): void {
	const old = (p: string) => now - statSync(p).mtimeMs > keepDays * DAY_MS;
	const sweep = (d: string, depth: number) => {
		let names: string[] = [];
		try {
			names = readdirSync(d);
		} catch {
			return;
		}
		for (const f of names) {
			const p = join(d, f);
			try {
				const st = statSync(p);
				if (st.isDirectory()) {
					if (depth > 0) {
						sweep(p, depth - 1);
						if (readdirSync(p).length === 0 && old(p)) rmdirSync(p);
					}
				} else if (st.isFile() && old(p)) unlinkSync(p);
			} catch {
				/* gone already */
			}
		}
	};
	sweep(dir, 1);
}

export type LimitOutcome = { content: Part[]; before: number; after: number };

/** The new content of a bash result, or null (keep the result). Never throws. */
export function limitResult(
	ev: { toolName?: unknown; content?: unknown; toolCallId?: unknown },
	limit: number | undefined,
	dir: string,
	now: number,
	write: typeof writeFull = writeFull,
): LimitOutcome | null {
	try {
		if (!ev || ev.toolName !== "bash" || limit === undefined || !(limit >= TOOL_LIMIT_MIN)) return null;
		const text = contentText(ev.content);
		if (text === null || text.length <= limit) return null;
		const path = write(dir, text, now, ev.toolCallId);
		if (!path) return null;
		const cut = limitText(text, limit, path);
		if (cut === null) return null;
		const rest = (ev.content as Part[]).filter(p => !(p && p.type === "text" && typeof p.text === "string"));
		return { content: [{ type: "text", text: cut }, ...rest], before: text.length, after: cut.length };
	} catch {
		return null;
	}
}
