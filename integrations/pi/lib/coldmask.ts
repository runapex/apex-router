/**
 * Cold mask (pure; no pi import). Selects old long tool results after a long gap, makes the stub text, and
 * applies a stored mask to the messages of one request. apex-coldmask.ts gives the pi data.
 *
 * Rule: a tool result is masked when it is older than the last KEEP assistant turns, has more than MIN_CHARS
 * text characters, has no error flag and has no image. Only role "toolResult" is changed; user, assistant,
 * compaction summary, branch summary and custom messages are never changed.
 * Stable text: the stub depends only on the stored row (tool name, character count), so each request after the
 * mask sends the same bytes.
 */

export const MASK_ENTRY = "apex-coldmask";
export const DEFAULT_GAP_S = 3600;
export const DEFAULT_KEEP_TURNS = 10;
export const DEFAULT_MIN_CHARS = 2000;
export const MIN_CONTEXT_TOKENS = 60000;

export type MaskItem = { id: string; tool: string; chars: number };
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

/** Tool results to mask. `done` holds the ids that a stored mask has already. */
export function select(messages: Msg[], cfg: Config, done: ReadonlySet<string> = new Set()): MaskItem[] {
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
	const out: MaskItem[] = [];
	const ids = new Set<string>();
	for (let i = 0; i < cut; i++) {
		const m = messages[i];
		if (m?.role !== "toolResult" || m.isError === true) continue;
		const id = m.toolCallId;
		if (typeof id !== "string" || !id || done.has(id) || ids.has(id)) continue;
		const chars = textChars(m);
		if (!(chars > cfg.minChars)) continue;
		ids.add(id);
		out.push({ id, tool: typeof m.toolName === "string" && m.toolName ? m.toolName : "tool", chars });
	}
	return out;
}

/** Mask map from the custom entries of one branch (oldest first; the first row for an id wins, so the stub
 *  text does not change later). */
export function maskFromEntries(entries: Msg[]): Map<string, MaskItem> {
	const map = new Map<string, MaskItem>();
	for (const e of entries ?? []) {
		if (e?.type !== "custom" || e.customType !== MASK_ENTRY || !Array.isArray(e.data?.items)) continue;
		for (const it of e.data.items) {
			if (typeof it?.id !== "string" || typeof it.tool !== "string" || typeof it.chars !== "number" || map.has(it.id)) continue;
			map.set(it.id, { id: it.id, tool: it.tool, chars: it.chars });
		}
	}
	return map;
}

/** Returns a new list with the masked tool results replaced, or undefined when nothing changes. */
export function applyMask(messages: Msg[], mask: ReadonlyMap<string, MaskItem>): Msg[] | undefined {
	if (!mask.size || !Array.isArray(messages)) return undefined;
	let changed = false;
	const out = messages.map(m => {
		if (m?.role !== "toolResult" || m.isError === true) return m;
		const it = mask.get(m.toolCallId);
		if (!it) return m;
		changed = true;
		return { ...m, content: [{ type: "text", text: stubText(it.tool, it.chars) }] };
	});
	return changed ? out : undefined;
}

/** One log row: counts only, no text. chars_removed = original characters minus stub characters. */
export function logRow(ts: number, items: MaskItem[], tokensBefore: number): Record<string, unknown> {
	const removed = items.reduce((s, it) => s + Math.max(0, it.chars - stubText(it.tool, it.chars).length), 0);
	return { ts, masked: items.length, chars_removed: removed, tokens_before: tokensBefore };
}
