/**
 * Message filter core (apex-filter.ts). Pure: no I/O and no clock. The caller injects `complete`, `now` and `env`.
 *
 * A final assistant report that needs the user (a decision, a question, a blocker) goes to a small model with
 * a guide (decision first, keep the facts; GUIDE_STRICT for the strict gate, the pilot GUIDE for "invented"). A strict fact gate compares the fact tokens (code spans,
 * numbers with units, ids and paths) of the reply with the original. Any invented or dropped token keeps the
 * original. Each failure keeps the original. runFilter never throws.
 * Source of the rules: the message filter pilot (guide.md, factcheck.py), ported without change, plus a drop
 * check for ids and the end-punctuation strip for ids and paths.
 */

export const DEFAULT_MODEL = "foundry/it-entra-claude-haiku-5-5";
export const MAX_TOKENS = 8000; // the reply text plus the thinking of the model (measured: thinking is 40 to 80 % of the output tokens)
export const TIMEOUT_MS = 30_000; // measured: 9 to 12 s for a report of 2,500 characters (about 240 output tokens/s)
export const MIN_CHARS = 1200;
export const MAX_CHARS = 12000;
export const MAX_WORD_RATIO = 1.3;
export const ENTRY_TYPE = "apex-filter";

/** The guide of the pilot, copied exactly (system prompt of the filter model for gate mode "invented"). */
export const GUIDE = `You edit one report that an AI coding agent wrote for its user. Rewrite it so that the user can understand it and act on it fast.

The reader: the user comes back from other work. The user does not remember the details of the task and did not see the work of the agent. The user sees only your text.

Rules:
1. Start with the result, or with the decision that the user must make. Put the reasons after it.
2. Keep each request for a decision, each question, each risk, each warning, each error and each open item. If the report has numbered decisions or questions, keep the same numbers and the same order.
3. Keep each fact that the user needs to decide or to act. Copy numbers, units, paths, commands, code, names and ids exactly as they are. Do not add a fact, a number, a cause or an opinion that is not in the report. Do not guess.
4. Remove: the story of how the agent did the work, statements that the report says two times, and details that the user does not need to decide or to act.
5. If the report uses a label or a short name that it does not explain, say the longer thing in plain words, or remove it.
6. Write full sentences. Use short sentences, the active voice and simple words. Use a numbered list for steps and for decisions. Use a table only to compare values. Do not nest lists. Use few headings.
7. Make the text shorter only when nothing from rules 2 and 3 is lost. If the report is already clear and short, change little.
8. Keep the language of the report. Write to the user as "you" and keep "I" for the agent.

Output only the rewritten report. Do not add a comment about your work.
`;

/** The guide for gate mode "strict": the same reader and style rules, but the model changes the order and the
 *  sentences only and keeps each fact token (rules 3 to 6 and 8). It does not explain a label itself (xval 58hg:
 *  an explanation that the report does not give is a guess). Measured 2026-12-21 on the 27 eligible pilot
 *  reports, 2 samples of each guide: the strict gate passed 51 of 54 with this guide and 40 of 54 with GUIDE. */
export const GUIDE_STRICT = `You edit one report that an AI coding agent wrote for its user. Rewrite it so that the user can understand it and act on it fast.

The reader: the user comes back from other work. The user does not remember the details of the task and did not see the work of the agent. The user sees only your text.

Rules:
1. Start with the result, or with the decision that the user must make. Put the reasons after it.
2. Keep each request for a decision, each question, each risk, each warning, each error and each open item. If the report has numbered decisions or questions, keep the same numbers and the same order.
3. Keep each fact. Each number (with its unit), each id (ticket key, job id, commit, "#" number), each path, each file name and each text in backticks of the report must be in your text, one time or more, written exactly as in the report. A program compares these items. If one is missing or new, your text is not used.
4. Do not add a fact, a number, a cause or an opinion that is not in the report. Do not guess. Do not put backticks around a text that has no backticks in the report. Do not change a text in backticks. Do not use a code block.
5. Change the order and the sentences, not the content. You can remove words: the story of how the agent did the work, and statements that the report says two times. When you remove or shorten a sentence, keep its numbers, ids, paths, file names and backtick texts in your text.
6. Keep each label and each short name of the report. If the report explains a label, put that explanation at the first use of the label. Do not explain a label yourself.
7. Write full sentences. Use short sentences, the active voice and simple words. Use a numbered list for steps and for decisions. Use a table only to compare values. Do not nest lists. Use few headings.
8. The text does not have to be shorter, but do not make it longer than the report. If the report is already clear and short, change little.
9. Keep the language of the report. Write to the user as "you" and keep "I" for the agent.

Output only the rewritten report. Do not add a comment about your work.
`;

/** The system prompt for a gate mode: a rewrite for the strict gate must not drop a fact token. */
export function guideFor(mode: GateMode): string {
	return mode === "invented" ? GUIDE : GUIDE_STRICT;
}

// ---- switch ---------------------------------------------------------------------------------------------------

type Env = Record<string, string | undefined>;

/** On when APEX_MSG_FILTER is "1", or when the marker file exists and APEX_MSG_FILTER is not "0". Off by default. */
export function filterEnabled(env: Env, markerExists: boolean): boolean {
	if (env.APEX_MSG_FILTER === "1") return true;
	if (env.APEX_MSG_FILTER === "0") return false;
	return markerExists;
}

/** "provider/id" from APEX_MSG_FILTER_MODEL, else the default. undefined when the value has no "/". */
export function modelSpec(env: Env): { provider: string; id: string; spec: string } | undefined {
	const spec = (env.APEX_MSG_FILTER_MODEL || DEFAULT_MODEL).trim();
	const k = spec.indexOf("/");
	if (k <= 0 || k === spec.length - 1) return undefined;
	return { provider: spec.slice(0, k), id: spec.slice(k + 1), spec };
}

export type FilterCmd = "on" | "off" | "status" | "original" | "help";
export function parseFilterCmd(args: string | undefined): FilterCmd {
	const a = (args ?? "").trim().toLowerCase();
	return a === "on" || a === "off" || a === "original" ? a : a === "" || a === "status" ? "status" : "help";
}
export const FILTER_HELP = "Usage: /filter on | off | status | original";

// ---- eligibility -----------------------------------------------------------------------------------------------

/** Attention rule of the pilot (keep equal). */
export const ATTN_TAIL = /(decisions? for you|must i\b|do you want|should i\b|which (one|option|rows?)|your (decision|call|ok|approval)|blocked|blocker|need(s)? your|please (confirm|decide|choose)|\?\s*$)/im;
export const ATTN_FULL = /decisions? for you|^#+ .*(decision|blocker|open)/im;
/** Credential rule of the pilot (keep equal). Such a text never goes to the filter model. */
export const CREDENTIAL = /passwor[dt]|passwd|secret|api[_ -]?key|private key|bearer |token\s*[=:]|onwards/i;

/** Code markup that the fact gate does not read: a fence mark (``` or ~~~, at each place in the text), a <code> or
 *  <pre> tag, a backslash before a backtick, two backticks in a row, or a backtick that is not part of a code span
 *  on one line (`...`). The filter does not touch such a text, and it refuses such a reply.
 *  The gate is a backstop against a careless rewrite, not a proof: it reads Markdown with regular expressions, and
 *  five review rounds each found a text that pi's Markdown parser reads in another way. */
export const CODE_FENCE = /```|~~~|<\/?(?:code|pre)\b/i;
export function hasCodeMarkup(text: string): boolean {
	// A backslash before a backtick and two backticks in a row pair in Markdown in another way than the span regex
	// reads them (xval idr9): `a``b` is one span in Markdown, and \`a`b`a` shows b as code.
	if (/\\`|``/.test(text)) return true;
	return CODE_FENCE.test(text) || text.replace(/`[^`\n]+`/g, "").includes("`");
}
export function needsAttention(text: string): boolean {
	return ATTN_TAIL.test(text.slice(-500)) || ATTN_FULL.test(text);
}
export function hasCredentialWord(text: string): boolean {
	return CREDENTIAL.test(text);
}

type Block = { type?: string; text?: unknown; [k: string]: unknown };
export type MessageLike = { role?: string; stopReason?: string; content?: unknown; [k: string]: unknown };

function blocks(m: MessageLike): Block[] {
	return Array.isArray(m.content) ? (m.content as Block[]) : [];
}
const isText = (b: Block) => b?.type === "text" && typeof b.text === "string";
const isToolCall = (b: Block) => b?.type === "toolCall" || b?.type === "tool_use" || b?.type === "tool_call";

/** The text of all text blocks, joined with a newline. */
export function messageText(m: MessageLike): string {
	return blocks(m).filter(isText).map(b => b.text as string).join("\n");
}

export type SkipReason =
	| "off" | "not-assistant" | "not-stop" | "tool-call" | "no-ui" | "sub-agent"
	| "too-short" | "too-long" | "no-attention" | "credential" | "code-markup";

export type Eligibility = { ok: true; text: string } | { ok: false; reason: SkipReason };

export function eligibility(m: MessageLike, opts: { hasUI: boolean; env: Env }): Eligibility {
	if (!m || m.role !== "assistant") return { ok: false, reason: "not-assistant" };
	if (m.stopReason !== "stop") return { ok: false, reason: "not-stop" };
	if (blocks(m).some(isToolCall)) return { ok: false, reason: "tool-call" };
	if (!opts.hasUI) return { ok: false, reason: "no-ui" };
	if (opts.env.APEX_AGENT_JOB !== undefined) return { ok: false, reason: "sub-agent" };
	const text = messageText(m);
	if (text.length < MIN_CHARS) return { ok: false, reason: "too-short" };
	if (text.length > MAX_CHARS) return { ok: false, reason: "too-long" };
	if (hasCredentialWord(text)) return { ok: false, reason: "credential" };
	if (!needsAttention(text)) return { ok: false, reason: "no-attention" };
	if (hasCodeMarkup(text)) return { ok: false, reason: "code-markup" };
	return { ok: true, text };
}

// ---- request and reply -----------------------------------------------------------------------------------------

export function userMessage(text: string): string {
	return `<report>\n${text}\n</report>`;
}

/** Remove a <report> tag that the reply echoes at the start and a </report> tag at the end (pilot `clean`). */
export function stripReportTags(t: string): string {
	return t.trim().replace(/^\s*<report>\s*|\s*<\/report>\s*$/g, "");
}

// ---- fact tokens (port of factcheck.py) ------------------------------------------------------------------------

const W = String.raw`[\p{L}\p{N}_]`; // Python 3 `\w` (Unicode)
const CODE = /`([^`\n]+)`/g;
const NUM = new RegExp(String.raw`(?<![\p{L}\p{N}_.])[$€]?\d[\d,]*(?:\.\d+)?\s?(?:%|GB|MB|KB|ms|s|min|h|k|x)?(?!${W})`, "gu");
const IDS = /\b[A-Z][A-Z0-9]+-\d+\b|#\d+|\b[0-9a-f]{7,40}\b|(?:~|\.{0,2})\/[\w./-]+|\b[\w-]+\.(?:py|ts|js|rb|md|json|jsonl|sh|yml|yaml|toml|log|txt|plist|env)\b/g;

export function normNum(x: string): string {
	return x.replace(/[\s,]/g, "").replace(/\.+$/, "");
}
/** Strip punctuation at the end of an id or a path (a sentence end is not part of the id). */
export function normId(x: string): string {
	return x.replace(/[.,;:!?]+$/, "");
}

export type Tokens = { code: Set<string>; nums: Set<string>; ids: Set<string> };
export function factTokens(text: string): Tokens {
	const code = new Set([...text.matchAll(CODE)].map(m => m[1]!.trim()));
	let body = text.replace(/^\s*\d+[.)]\s/gm, ""); // list markers are not facts
	body = body.replace(/^\s*\|?[\s:|-]+\|?\s*$/gm, ""); // table rules
	const nums = new Set([...body.matchAll(NUM)].map(m => normNum(m[0])).filter(Boolean));
	const ids = new Set([...body.matchAll(IDS)].map(m => normId(m[0])).filter(x => /[\p{L}\p{N}]/u.test(x))); // a bare "/" is not an id
	return { code, nums, ids };
}

export type FactDiff = {
	invCode: string[]; invNum: string[]; invIds: string[];
	dropCode: string[]; dropNum: string[]; dropIds: string[];
};

const minus = (a: Set<string>, b: Set<string>) => [...a].filter(x => !b.has(x));

const TOK_CH = /[\p{L}\p{N}_]/u;
const JOIN_CH = /[-./~]/;
/** True when a token can continue at this side: a letter, a digit or "_", or a joiner (- . / ~) with such a
 *  character behind it. So "make deploy" is not in "make deploy-prod", and "/srv/config" is not in
 *  "/srv/config-production.json"; a sentence end ("config.") does not count. */
function continues(near: string | undefined, far: string | undefined): boolean {
	if (near === undefined) return false;
	return TOK_CH.test(near) || (JOIN_CH.test(near) && far !== undefined && TOK_CH.test(far));
}
/** `needle` occurs in `hay` as a whole token (xval 3cmb: a plain substring test let "DEMO-12" pass for "DEMO-123"). */
export function occursWhole(hay: string, needle: string): boolean {
	if (!needle) return false;
	for (let i = hay.indexOf(needle); i !== -1; i = hay.indexOf(needle, i + 1)) {
		const k = i + needle.length;
		if (!continues(hay[i - 1], hay[i - 2]) && !continues(hay[k], hay[k + 1])) return true;
	}
	return false;
}
const NUM_PARTS = /^([$€]?)(\d+)((?:\.\d+)?)(%|GB|MB|KB|ms|s|min|h|k|x)?$/;
/** A normalised number token (normNum) occurs in `hay` as a whole number: optional commas in the integer part,
 *  optional space before the unit, no digit (or digit and "." or ",") before it, no digit after it, no letter
 *  after the unit. So "0 ms" is not in "40 ms", and "40 s" is not in "40 ms". */
export function numOccursWhole(hay: string, n: string): boolean {
	const m = NUM_PARTS.exec(n);
	if (!m) return false;
	const [, cur, int, frac, unit] = m;
	const esc = (x: string) => x.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
	const body = `${esc(cur!)}${int!.split("").join(",?")}${esc(frac!)}`;
	const tail = unit ? `\\s?${esc(unit)}(?![\\p{L}\\p{N}_])` : "(?!\\d)(?![.,]\\d)";
	return new RegExp(`(?<!\\d)(?<!\\d[.,])${body}${tail}`, "u").test(hay);
}
/** A token of one text that the other text does not hold: not as a token of the same class, and not as a whole
 *  token in the plain text (for example a code span that the other text has with no backticks). */
export function factDiff(original: string, rewrite: string): FactDiff {
	const o = factTokens(original), w = factTokens(rewrite);
	// Only the Markdown marks ` and * are removed. Each character of a token stays as it is (xval wee6: with "_"
	// removed, `deploy_prod` and deployprod were the same token).
	const plainO = original.replace(/[`*]/g, ""), plainW = rewrite.replace(/[`*]/g, "");
	return {
		// A code span of the rewrite must BE a code span of the original (exact, after trim). No fallback to the plain
		// text: three review rounds each found a way through a tolerant rule here (a part of a span, "_" removal,
		// text joined across a removed span). The cost: a rewrite that puts backticks on a plain word is kept out.
		// Code blocks need no rule here: a text with a fence mark is not eligible, and a reply with one is refused
		// (hasCodeMarkup). Round 4 found four ways through a hand-made fence parser, so there is none.
		invCode: minus(w.code, o.code),
		invNum: minus(w.nums, o.nums).filter(n => !numOccursWhole(original, n)),
		invIds: minus(w.ids, o.ids).filter(i => !occursWhole(plainO, i)),
		dropCode: minus(o.code, w.code).filter(c => !occursWhole(plainW, c)),
		dropNum: minus(o.nums, w.nums).filter(n => !numOccursWhole(rewrite, n)),
		dropIds: minus(o.ids, w.ids).filter(i => !occursWhole(plainW, i)),
	};
}
export function wordCount(t: string): number {
	return (t.match(/[\p{L}\p{N}_]+/gu) ?? []).length;
}

/** "strict" (default): no invented and no dropped fact token. "invented": only the invented-token rules (the gate
 *  of the pilot); the rewrite can then drop a token, for example from the story of the work. */
export type GateMode = "strict" | "invented";
export function gateMode(env: Env): GateMode {
	return env.APEX_MSG_FILTER_GATE === "invented" ? "invented" : "strict";
}
export type GateReason =
	| "invented-code" | "invented-num" | "invented-id"
	| "dropped-code" | "dropped-num" | "dropped-id";

/** First failed fact rule, or undefined when the rewrite keeps all facts and adds none. */
export function factGate(original: string, rewrite: string, mode: GateMode = "strict"): GateReason | undefined {
	const d = factDiff(original, rewrite);
	if (d.invCode.length) return "invented-code";
	if (d.invNum.length) return "invented-num";
	if (d.invIds.length) return "invented-id";
	if (mode === "invented") return undefined;
	if (d.dropCode.length) return "dropped-code";
	if (d.dropNum.length) return "dropped-num";
	if (d.dropIds.length) return "dropped-id";
	return undefined;
}

// ---- replacement -----------------------------------------------------------------------------------------------

/** Keep each block that is not text, in order; the text blocks become one text block (at the first text block). */
export function replaceText<M extends MessageLike>(m: M, text: string): M {
	const out: unknown[] = [];
	let placed = false;
	for (const b of blocks(m)) {
		if (isText(b)) {
			if (!placed) out.push({ type: "text", text });
			placed = true;
		} else out.push(b);
	}
	if (!placed) out.push({ type: "text", text });
	return { ...m, content: out };
}

// ---- run -------------------------------------------------------------------------------------------------------

export type Usage = { input?: number; output?: number; cacheRead?: number; cacheWrite?: number; reasoning?: number };
export type Reply = { content?: unknown; stopReason?: string; usage?: Usage; errorMessage?: string };
export type Request = { systemPrompt: string; user: string; maxTokens: number; signal: AbortSignal };

export type Deps = {
	enabled: boolean;
	hasUI: boolean;
	env: Env;
	now: () => number;
	/** Calls the filter model. No temperature and no thinking option. May throw. */
	complete: (req: Request) => Promise<Reply>;
	timeoutMs?: number;
};

export type KeptReason =
	| GateReason | "call-error" | "no-model" | "timeout" | "reply-stop" | "empty" | "reply-too-long" | "reply-code-markup" | "unchanged" | "internal";

export type Row = {
	ts: number; outcome: "replaced" | "kept"; reason: KeptReason | "ok"; model: string | null;
	chars_in: number; chars_out: number; ms: number; input: number | null; output: number | null;
	cache_read: number | null; cache_write: number | null; reasoning: number | null; gate: GateMode;
};

export type Result =
	| { outcome: "skip"; reason: SkipReason }
	| { outcome: "kept"; reason: KeptReason; row: Row }
	| { outcome: "replaced"; reason: "ok"; row: Row; message: MessageLike; original: string };

/** Error code that the `complete` dependency can throw to name the cause ("no-model"). */
export class FilterError extends Error {
	readonly code: "no-model";
	constructor(code: "no-model") {
		super(code);
		this.code = code;
	}
}

const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);

/** Decide and (when the gate passes) build the replacement. Never throws. */
export async function runFilter(message: MessageLike, deps: Deps): Promise<Result> {
	let t0 = 0;
	let chars_in = 0;
	const spec = modelSpec(deps.env ?? {});
	const mode = gateMode(deps.env ?? {});
	const row = (outcome: Row["outcome"], reason: Row["reason"], chars_out: number, usage?: Usage): Row => {
		let t1 = t0;
		try {
			t1 = deps.now();
		} catch {
			/* no clock: ms 0 */
		}
		return { ts: t1, outcome, reason, model: spec?.spec ?? null, chars_in, chars_out, ms: Math.max(0, t1 - t0), input: num(usage?.input), output: num(usage?.output), cache_read: num(usage?.cacheRead), cache_write: num(usage?.cacheWrite), reasoning: num(usage?.reasoning), gate: mode };
	};
	const kept = (reason: KeptReason, chars_out = 0, usage?: Usage): Result => ({ outcome: "kept", reason, row: row("kept", reason, chars_out, usage) });
	try {
		if (!deps.enabled) return { outcome: "skip", reason: "off" };
		const el = eligibility(message, { hasUI: deps.hasUI, env: deps.env ?? {} });
		if (!el.ok) return { outcome: "skip", reason: el.reason };
		const original = el.text;
		chars_in = original.length;
		t0 = deps.now();
		if (!spec) return kept("no-model");

		const ac = new AbortController();
		let timer: ReturnType<typeof setTimeout> | undefined;
		let timedOut = false;
		const limit = new Promise<"timeout">(resolve => {
			timer = setTimeout(() => {
				timedOut = true;
				ac.abort();
				resolve("timeout");
			}, deps.timeoutMs ?? TIMEOUT_MS);
		});
		let reply: Reply | "timeout";
		try {
			const call = Promise.resolve().then(() => deps.complete({ systemPrompt: guideFor(mode), user: userMessage(original), maxTokens: MAX_TOKENS, signal: ac.signal }));
			call.catch(() => undefined); // a late rejection after the time limit is not unhandled
			reply = await Promise.race([call, limit]);
		} catch (e) {
			if (timedOut) return kept("timeout");
			return kept(e instanceof FilterError ? e.code : "call-error");
		} finally {
			if (timer) clearTimeout(timer);
		}
		if (reply === "timeout" || timedOut) return kept("timeout");
		const usage = reply?.usage;
		if (reply?.stopReason !== "stop") return kept("reply-stop", 0, usage);
		const raw = Array.isArray(reply.content)
			? (reply.content as Block[]).filter(isText).map(b => b.text as string).join("\n")
			: typeof reply.content === "string" ? reply.content : "";
		const text = stripReportTags(raw);
		if (!text.trim()) return kept("empty", 0, usage);
		if (wordCount(text) > MAX_WORD_RATIO * wordCount(original)) return kept("reply-too-long", text.length, usage);
		if (hasCodeMarkup(text)) return kept("reply-code-markup", text.length, usage);
		const gate = factGate(original, text, mode);
		if (gate) return kept(gate, text.length, usage);
		if (text.trim() === original.trim()) return kept("unchanged", text.length, usage);
		return { outcome: "replaced", reason: "ok", row: row("replaced", "ok", text.length, usage), message: replaceText(message, text), original };
	} catch {
		try {
			return kept("internal");
		} catch {
			return { outcome: "skip", reason: "off" };
		}
	}
}
