/**
 * Cold mask (pure; no pi import). Selects old long tool results after a long gap, makes the stub text, and
 * applies a stored mask to the messages of one request. apex-coldmask.ts gives the pi data.
 *
 * Rule: a tool result is masked when it is older than the last KEEP assistant turns, has more than MIN_CHARS
 * text characters, has no error flag and has no image. Only role "toolResult" is changed; user, assistant,
 * compaction summary, branch summary and custom messages are never changed.
 * Stable text: the stub depends only on the stored row (tool name, character count), so each request after the
 * mask sends the same bytes.
 * Match: a request message has no session entry id. A stored row therefore names one result by toolCallId,
 * tool name, character count and message timestamp (`ts`). A row with no `ts`, or a result with no timestamp,
 * is never masked: such a row has no anchor and can take a new result with a reused id (xval cneg P1). Each
 * row masks only the first result in the list that matches. A new result with the same toolCallId as an old
 * masked result stays unchanged.
 */

export const MASK_ENTRY = "apex-coldmask";
export const DEFAULT_GAP_S = 3600;
export const DEFAULT_KEEP_TURNS = 10;
export const DEFAULT_MIN_CHARS = 2000;
export const MIN_CONTEXT_TOKENS = 60000;

export type MaskItem = { id: string; tool: string; chars: number; ts?: number };
export type Config = { off: boolean; gapS: number; keepTurns: number; minChars: number };
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Msg = any;

const envNum = (v: string | undefined, d: number, min: number): number => {
	const n = Number(v);
	return v !== undefined && v.trim() !== "" && Number.isFinite(n) && n >= min ? Math.floor(n) : d;
};

export function config(env: Record<string, string | undefined> = process.env): Config {
	return {
		off: env.APEX_COLDMASK === "0",
		gapS: envNum(env.APEX_COLDMASK_GAP_S, DEFAULT_GAP_S, 1),
		keepTurns: envNum(env.APEX_COLDMASK_KEEP_TURNS, DEFAULT_KEEP_TURNS, 0),
		minChars: envNum(env.APEX_COLDMASK_MIN_CHARS, DEFAULT_MIN_CHARS, 0),
	};
}

export function stubText(tool: string, chars: number): string {
	return `[apex-coldmask] ${tool} output (${chars} characters) removed after a long gap; run the command again if you need the output.`;
}

/** Text characters of a tool result, or -1 if the result has a non-text block (an image). */
export function textChars(m: Msg): number {
	if (typeof m?.content === "string") return m.content.length;
	if (!Array.isArray(m?.content)) return -1;
	let n = 0;
	for (const b of m.content) {
		if (b?.type !== "text" || typeof b.text !== "string") return -1;
		n += b.text.length;
	}
	return n;
}

/** Time (ms) of the last assistant message, or undefined. */
export function lastAssistantAt(messages: Msg[]): number | undefined {
	for (let i = messages.length - 1; i >= 0; i--) {
		const m = messages[i];
		if (m?.role === "assistant" && typeof m.timestamp === "number" && Number.isFinite(m.timestamp)) return m.timestamp;
	}
	return undefined;
}

/** True when the session is cold: the gap and the context size are both above the limits. */
export function isCold(messages: Msg[], tokens: number | null | undefined, now: number, cfg: Config): boolean {
	if (cfg.off || typeof tokens !== "number" || !(tokens > MIN_CONTEXT_TOKENS)) return false;
	const at = lastAssistantAt(messages);
	return at !== undefined && (now - at) / 1000 > cfg.gapS;
}

const toolOf = (m: Msg): string => (typeof m?.toolName === "string" && m.toolName ? m.toolName : "tool");
const keyOf = (it: MaskItem): string => JSON.stringify([it.id, it.tool, it.chars, it.ts ?? null]);

function matches(m: Msg, it: MaskItem): boolean {
	if (m?.role !== "toolResult" || m.isError === true || m.toolCallId !== it.id || toolOf(m) !== it.tool) return false;
	if (typeof it.ts !== "number" || !Number.isFinite(it.ts) || m.timestamp !== it.ts) return false; // no anchor: no mask
	return textChars(m) === it.chars;
}

/** Index of the masked message -> row. Each row takes only the first message that matches. */
export function matchIndexes(messages: Msg[], items: readonly MaskItem[]): Map<number, MaskItem> {
	const out = new Map<number, MaskItem>();
	const used = new Set<MaskItem>();
	if (!Array.isArray(messages) || !items?.length) return out;
	for (let i = 0; i < messages.length && used.size < items.length; i++) {
		if (messages[i]?.role !== "toolResult") continue;
		for (const it of items) {
			if (used.has(it) || !matches(messages[i], it)) continue;
			used.add(it);
			out.set(i, it);
			break;
		}
	}
	return out;
}

/** Tool results to mask. `done` holds the rows of the stored masks; the results they match are skipped. */
export function select(messages: Msg[], cfg: Config, done: readonly MaskItem[] = []): MaskItem[] {
	// index of the oldest of the last keepTurns assistant messages; results at or after it are kept
	let seen = 0, cut = messages.length;
	if (cfg.keepTurns > 0) {
		cut = -1;
		for (let i = messages.length - 1; i >= 0; i--) {
			if (messages[i]?.role !== "assistant") continue;
			if (++seen === cfg.keepTurns) {
				cut = i;
				break;
			}
		}
		if (cut < 0) return []; // fewer assistant turns than keepTurns: nothing is old enough
	}
	const skip = matchIndexes(messages, done);
	const out: MaskItem[] = [];
	const keys = new Set<string>();
	for (let i = 0; i < cut; i++) {
		const m = messages[i];
		if (m?.role !== "toolResult" || m.isError === true || skip.has(i)) continue;
		const id = m.toolCallId;
		if (typeof id !== "string" || !id) continue;
		const chars = textChars(m);
		if (!(chars > cfg.minChars)) continue;
		if (typeof m.timestamp !== "number" || !Number.isFinite(m.timestamp)) continue; // no anchor: not masked
		const it: MaskItem = { id, tool: toolOf(m), chars, ts: m.timestamp };
		const k = keyOf(it);
		if (keys.has(k)) continue; // two results with the same row: an ambiguous match, mask the first only
		keys.add(k);
		out.push(it);
	}
	return out;
}

/** Mask rows from the custom entries of one branch (oldest first; the first copy of a row wins, so the stub
 *  text does not change later). */
export function maskFromEntries(entries: Msg[]): MaskItem[] {
	const out: MaskItem[] = [];
	const keys = new Set<string>();
	for (const e of entries ?? []) {
		if (e?.type !== "custom" || e.customType !== MASK_ENTRY || !Array.isArray(e.data?.items)) continue;
		for (const r of e.data.items) {
			if (typeof r?.id !== "string" || typeof r.tool !== "string" || typeof r.chars !== "number") continue;
			if (typeof r.ts !== "number" || !Number.isFinite(r.ts)) continue; // a row with no anchor is not used
			const it: MaskItem = { id: r.id, tool: r.tool, chars: r.chars, ts: r.ts };
			const k = keyOf(it);
			if (keys.has(k)) continue;
			keys.add(k);
			out.push(it);
		}
	}
	return out;
}

/** Returns a new list with the masked tool results replaced, or undefined when nothing changes. Other
 *  messages (also system messages) keep their object and their place. */
export function applyMask(messages: Msg[], items: readonly MaskItem[]): Msg[] | undefined {
	const hit = matchIndexes(messages, items);
	if (!hit.size) return undefined;
	return messages.map((m, i) => {
		const it = hit.get(i);
		return it ? { ...m, content: [{ type: "text", text: stubText(it.tool, it.chars) }] } : m;
	});
}

/** True when `entries` holds a mask entry with these rows (used after an appendEntry error). */
export function hasEntry(entries: Msg[], items: readonly MaskItem[]): boolean {
	const want = JSON.stringify(items);
	for (const e of entries ?? []) {
		if (e?.type === "custom" && e.customType === MASK_ENTRY && JSON.stringify(e.data?.items) === want) return true;
	}
	return false;
}

/** One log row: counts only, no text. chars_removed = original characters minus stub characters. */
export function logRow(ts: number, items: MaskItem[], tokensBefore: number): Record<string, unknown> {
	const removed = items.reduce((s, it) => s + Math.max(0, it.chars - stubText(it.tool, it.chars).length), 0);
	return { ts, masked: items.length, chars_removed: removed, tokens_before: tokensBefore };
}
