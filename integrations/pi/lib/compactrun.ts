/**
 * Compaction runner (P1 P2 P3 P4 P5 P6). Orchestrates ONE session_before_compact event. All pi calls come in
 * through `deps`, so the tests run it with fakes. apex-compact.ts gives the real pi functions.
 *
 * Order of the summary text (first that works wins; each failure is a reason code in telemetry):
 *   P3 replay   — default on (APEX_COMPACT_CACHE=0 off): the last captured provider payload + one instruction (cache prefix).
 *                 Only when the capture's branch leaf id is the leaf at compaction (the last branch entry):
 *                 a capture of another branch, or one with a user message after it, is not used (p3-branch-changed). The /compact
 *                 custom instructions are appended to the replay instruction (as pi does: "Additional focus").
 *   P5 model    — APEX_COMPACT_MODEL=<provider/model>: pi compact() with that model.
 *   P4 budget   — pi compact() with the session model and the summary budget (APEX_COMPACT_SUMMARY_TOKENS).
 *   no budget   — pi compact() with the session model and the user's reserveTokens (a length stop at P4).
 *   pi default  — return undefined: pi compacts as before (no ledger in this compaction; the next one finds the
 *                 ledger of the compaction before it).
 * The ledger (P1) and the gate (P2) are added to each summary that this runner makes.
 * C1: the typed cap (capLedgerItems) keeps active rules and open NO-GO findings. Dropped items go to the
 * session facts file (deps.saveFacts); its path is carried in details.apexFacts and shown in each pinned block.
 * When saveFacts throws (row facts_error), the dropped items go back to the ledger under the whole-ledger cap
 * only (the cap rule before C1; row ledger_restored). The protected items over APEX_COMPACT_PROTECTED_TOKENS
 * also go to the facts file; with no facts file the block shows the newest only (row protected_unsaved).
 * C2: coldStart() takes a process lock before the idle check; a second input waits for the running compaction.
 */
import {
	budgetInstruction, buildReplayPayload, capLedgerItems, coldCompactDue, DEFAULT_CLOSED_TOKENS, DEFAULT_ID_TOKENS,
	DEFAULT_LEDGER_TOKENS, DEFAULT_PROTECTED_TOKENS, DEFAULT_SUMMARY_TOKENS, envInt, factLine, fileLists, gate, handoffSeed, isProtected,
	itemTokens, ledgerTokens, mergeFileOps, moveCutEarlier, protectedOverflow, readLedger, replayInstruction, replyText,
	reserveForBudget, stripPinned, updateLedger,
	type ColdConfig, type EntryLike, type Item, type Kind, type Ledger, type PrepLike,
} from "./compact.ts";

export type Usage = { input?: number; output?: number; cacheRead?: number; cacheWrite?: number; cost?: { total?: number } };
export type Reply = { content?: unknown; stopReason?: string; usage?: Usage; errorMessage?: string };
export type ModelRef = { provider: string; id: string; contextWindow?: number };
export type Summary = { text: string; usage?: Usage; details?: { readFiles?: string[]; modifiedFiles?: string[] } };
/** leafId: the session leaf (getLeafId) when the payload was sent. The extension clears the capture on
 *  session_start, session_tree and model_select. */
export type Captured = { payload: unknown; provider: string; id: string; at: number; leafId?: string | null };

export type CompactEventLike = {
	preparation: PrepLike;
	branchEntries: EntryLike[];
	customInstructions?: string;
	reason?: string;
	signal?: AbortSignal;
};

export type Deps = {
	model?: ModelRef;
	env: Record<string, string | undefined>;
	now: () => number;
	/** Read live owner STOP state after the summary call. A STOP can arrive during compaction. */
	stopActive?: () => boolean;
	/** pi compact() for `model` with `prep` (it appends file lists). Throws on any failure. */
	defaultSummary: (model: ModelRef, prep: PrepLike, instructions: string | undefined, signal?: AbortSignal) => Promise<Summary>;
	/** P5: resolve "provider/model" (undefined = not found). */
	findModel?: (spec: string) => ModelRef | undefined;
	/** P3: true when an earlier replay of this session missed the cache (no more replays). */
	p3Off?: () => boolean;
	/** P3: the last captured payload of the session model. */
	captured?: () => Captured | undefined;
	/** P3: send `payload` unchanged for `model` (ctx.modelRegistry.complete with onPayload). */
	replay?: (model: ModelRef, payload: Record<string, unknown>, maxTokens: number, signal?: AbortSignal) => Promise<Reply>;
	/** P6: entry -> context message, and its token estimate. */
	toMessage?: (e: EntryLike) => unknown | undefined;
	tokens?: (m: unknown) => number;
	/** C1: append fact lines to the session facts file; returns its path and the count of new lines. Throws on
	 *  an I/O error. Absent = no facts file. */
	saveFacts?: (lines: string[]) => { path: string; added: number };
};

export type FactsRef = { path: string; items: number };
const readFacts = (details: unknown): FactsRef | undefined => {
	const f = (details as { apexFacts?: FactsRef } | undefined)?.apexFacts;
	return f && typeof f.path === "string" && f.path ? { path: f.path, items: Number.isFinite(f.items) ? f.items : 0 } : undefined;
};

export type CompactOut = {
	compaction?: { summary: string; firstKeptEntryId: string; tokensBefore: number; usage?: Usage; details: Record<string, unknown> };
	row: Record<string, unknown>;
};

const countBy = (xs: Item[]): Record<Kind, number> => {
	const o: Record<Kind, number> = { rule: 0, id: 0, nogo: 0, error: 0 };
	for (const i of xs) o[i.kind]++;
	return o;
};

const n = (x: unknown): number | null => (typeof x === "number" && Number.isFinite(x) ? x : null);

/** P3 defaults. The provider cache of the large models lives 1 hour; 50 minutes keeps a margin. */
export const DEFAULT_P3_MAX_AGE_S = 3000;
export const DEFAULT_P3_TIMEOUT_S = 180;
/** P3 miss: less than half of a prefix of 20,000 tokens or more came from the cache. */
export const P3_MISS_MIN_TOKENS = 20_000;
export const P3_MISS_RATIO = 0.5;

/** A reason code for telemetry. The message text is never stored. */
export function errorClass(message: string): string {
	const m = String(message);
	if (/abort/i.test(m)) return "abort";
	if (/time.?out|timed out|ETIMEDOUT/i.test(m)) return "timeout";
	const http = /\b([45]\d\d)\b/.exec(m);
	if (http) return `http-${http[1]}`;
	if (/ECONN|socket|network|fetch failed|connection/i.test(m)) return "network";
	return "other";
}

/** The newest compaction or C3 handoff seed with a ledger, and the newest compaction at all. */
export function previousCompactions(entries: EntryLike[]): { last?: EntryLike; ledger: Ledger | null; facts?: FactsRef } {
	let last: EntryLike | undefined;
	for (let k = entries.length - 1; k >= 0; k--) {
		const e = entries[k]!;
		const imported = handoffSeed(e);
		if (imported) return { last, ledger: imported.apexLedger };
		const seed = e as EntryLike & { customType?: string; data?: unknown };
		if (e.type !== "compaction" && !(e.type === "custom" && seed.customType === "apex-handoff")) continue;
		if (e.type === "compaction") last ??= e;
		const details = e.type === "compaction" ? e.details : seed.data;
		const l = readLedger(details);
		if (l) return { last, ledger: l, facts: readFacts(details) };
	}
	return { last, ledger: null };
}

export async function runCompaction(ev: CompactEventLike, deps: Deps): Promise<CompactOut> {
	const env = deps.env;
	const t0 = deps.now();
	const prep0 = ev.preparation;
	const row: Record<string, unknown> = { ts: t0, v: 1, reason: ev.reason ?? null, split: !!prep0.isSplitTurn, tokens_before: prep0.tokensBefore };
	if (env.APEX_COMPACT === "0") return { row: { ...row, path: "off" } };

	// P1 ledger: carried from the newest compaction with a ledger, then the new entries
	const prev = previousCompactions(ev.branchEntries);
	const ledger = updateLedger(prev.ledger, ev.branchEntries);
	const full = ledger.items.slice();   // before the cap: the items go back when the facts write fails
	const total = envInt(env, "APEX_COMPACT_LEDGER_TOKENS", DEFAULT_LEDGER_TOKENS, 200)!;
	const dropped = capLedgerItems(ledger, {
		total,
		id: envInt(env, "APEX_COMPACT_LEDGER_ID_TOKENS", DEFAULT_ID_TOKENS, 0)!,
		closed: envInt(env, "APEX_COMPACT_LEDGER_CLOSED_TOKENS", DEFAULT_CLOSED_TOKENS, 0)!,
	});
	row.ledger_dropped = dropped.length;
	row.ledger_dropped_by = countBy(dropped);
	row.ledger_tokens = ledgerTokens(ledger);
	row.ledger_protected_tokens = ledger.items.filter(isProtected).reduce((s, i) => s + itemTokens(i), 0);
	row.carried = !!prev.ledger;

	// P6: keep more recent tokens (opt-in)
	let prep: PrepLike = prep0;
	let firstKeptEntryId = prep0.firstKeptEntryId;
	const keep = envInt(env, "APEX_COMPACT_KEEP_TOKENS", undefined, 1000);
	if (keep !== undefined && deps.toMessage && deps.tokens) {
		const window = deps.model?.contextWindow ?? 0;
		const maxKeep = window > 0 ? Math.floor((window - prep0.settings.reserveTokens) / 2) : Number.POSITIVE_INFINITY;
		const moved = keep > prep0.settings.keepRecentTokens ? moveCutEarlier(ev.branchEntries, prep0, keep, deps.toMessage, deps.tokens, maxKeep) : null;
		if (moved) {
			prep = moved.prep;
			firstKeptEntryId = moved.firstKeptEntryId;
		}
		row.p6 = moved ? "moved" : "kept";
	}

	// the earlier pinned block is not fed back to the model; earlier file lists stay cumulative
	prep = { ...prep, previousSummary: stripPinned(prep.previousSummary), fileOps: mergeFileOps(prep.fileOps, prev.last?.details) };

	// P4 budget
	const budget = envInt(env, "APEX_COMPACT_SUMMARY_TOKENS", DEFAULT_SUMMARY_TOKENS, 500)!;
	row.budget = budget;
	const instr = [ev.customInstructions, budgetInstruction(budget)].filter(Boolean).join("\n\n");
	const budgeted = (p: PrepLike): PrepLike => ({ ...p, settings: { ...p.settings, reserveTokens: reserveForBudget(budget) } });
	const fails: string[] = [];
	const aborted = () => !!ev.signal?.aborted;
	let out: Summary | undefined;
	let path = "pi-default";

	// P3: replay the cached prefix (default on; APEX_COMPACT_CACHE=0 turns it off)
	// With no explicit "1", a caller that gives no replay function gets no P3 and no fail code.
	const p3Wanted = env.APEX_COMPACT_CACHE === "1" || (env.APEX_COMPACT_CACHE !== "0" && !!deps.model && !!deps.replay);
	if (p3Wanted && !deps.p3Off?.()) {
		row.p3 = "skip";
		const cap = deps.captured?.();
		const maxAge = envInt(env, "APEX_COMPACT_CACHE_MAX_AGE_S", DEFAULT_P3_MAX_AGE_S, 1)! * 1000;
		const limitMs = envInt(env, "APEX_COMPACT_CACHE_TIMEOUT_S", DEFAULT_P3_TIMEOUT_S, 1)! * 1000;
		// The capture must be on THIS branch, and only the reply to it (assistant + tool results) may follow:
		// a new user message, or a leaf of another branch, means the payload does not cover the context.
		const at = cap?.leafId ? ev.branchEntries.findIndex(e => e.id === cap.leafId) : -1;
		const after = at >= 0 ? ev.branchEntries.slice(at + 1) : [];
		const replyOnly = (e: EntryLike): boolean => {
			const m = (e as { type?: string; message?: { role?: string } });
			return m.type === "message" && (m.message?.role === "assistant" || m.message?.role === "toolResult");
		};
		const onBranch = at >= 0 && after.every(replyOnly);   // custom_message, bashExecution, user: not covered
		// The capture is taken BEFORE the request. Only a good assistant reply after it proves that the request
		// passed and that the provider wrote the prefix to its cache (xval eswo: a 429 leaves a cold prefix).
		const goodReply = (e: EntryLike): boolean => {
			const m = (e as { type?: string; message?: { role?: string; stopReason?: string } });
			return m.type === "message" && m.message?.role === "assistant" && m.message.stopReason !== "error" && m.message.stopReason !== "aborted";
		};
		const confirmed = onBranch && after.some(goodReply);
		if (!deps.model || !deps.replay) fails.push("p3-no-deps");
		else if (!cap) fails.push("p3-no-capture");
		else if (cap.provider !== deps.model.provider || cap.id !== deps.model.id) fails.push("p3-model-changed");
		else if (!onBranch) fails.push("p3-branch-changed");
		else if (!confirmed) fails.push("p3-unconfirmed");
		else if (t0 - cap.at > maxAge) fails.push("p3-stale");
		else if (aborted()) fails.push("p3-aborted"); // no replay call for a compaction that is already aborted
		else {
			const ri = replayInstruction(budget) + (ev.customInstructions ? `\n\nAdditional focus: ${ev.customInstructions}` : "");
			const payload = buildReplayPayload(cap.payload, ri, budget);
			if (!payload) fails.push("p3-shape");
			else {
				// One time limit for the replay: a stream that hangs must not hold the compaction (measured: 318 s).
				const ac = new AbortController();
				const onAbort = () => ac.abort();
				if (ev.signal?.aborted) ac.abort();
				else ev.signal?.addEventListener("abort", onAbort, { once: true });
				let timedOut = false;
				let timer: ReturnType<typeof setTimeout> | undefined;
				const limit = new Promise<never>((_, reject) => {
					timer = setTimeout(() => {
						timedOut = true;
						ac.abort();
						reject(new Error("p3 time limit"));
					}, limitMs);
				});
				try {
					const call = deps.replay(deps.model, payload, budget, ac.signal);
					call.catch(() => {}); // a late rejection after the time limit must not be unhandled
					const reply = await Promise.race([call, limit]);
					const text = replyText(reply);
					row.p3_input = n(reply.usage?.input);
					row.p3_cache_read = n(reply.usage?.cacheRead);
					row.p3_cache_write = n(reply.usage?.cacheWrite);
					row.p3_stop = reply.stopReason ?? null;
					if (reply.errorMessage) row.p3_error = errorClass(reply.errorMessage);
					// A cold prefix makes the replay cost more than the default path: the extension stops P3 for the session.
					const read = n(reply.usage?.cacheRead) ?? 0;
					const sent = read + (n(reply.usage?.input) ?? 0) + (n(reply.usage?.cacheWrite) ?? 0);
					if (sent >= P3_MISS_MIN_TOKENS && read < sent * P3_MISS_RATIO) row.p3_miss = true;
					if (text) {
						const fl = fileLists(prep.fileOps);
						out = { text: text + fl.text, usage: reply.usage, details: { readFiles: fl.readFiles, modifiedFiles: fl.modifiedFiles } };
						path = "p3-replay";
						row.p3 = "ok";
					} else fails.push("p3-bad-reply");
				} catch (e) {
					fails.push(timedOut ? "p3-timeout" : "p3-error");
					if (!timedOut) row.p3_error = errorClass(e instanceof Error ? e.message : String(e));
				} finally {
					if (timer) clearTimeout(timer);
					ev.signal?.removeEventListener("abort", onAbort);
				}
			}
		}
		if (!out) row.p3 = "fallback";
	}

	// P5: another model for the summary text (opt-in)
	const spec = env.APEX_COMPACT_MODEL?.trim();
	if (!out && spec && !aborted()) {
		const m = deps.findModel?.(spec);
		if (!m) fails.push("p5-no-model");
		else {
			try {
				out = await deps.defaultSummary(m, budgeted(prep), instr, ev.signal);
				path = "p5-model";
				row.p5_model = `${m.provider}/${m.id}`;
			} catch {
				fails.push("p5-error");
			}
		}
	}

	// P4 with the session model, then once without the budget
	if (!out && deps.model && !aborted()) {
		try {
			out = await deps.defaultSummary(deps.model, budgeted(prep), instr, ev.signal);
			path = "budget";
		} catch {
			fails.push("budget-error");
			if (!aborted()) {
				try {
					out = await deps.defaultSummary(deps.model, prep, ev.customInstructions, ev.signal);
					path = "no-budget";
				} catch {
					fails.push("no-budget-error");
				}
			}
		}
	}
	row.path = out ? path : "pi-default";
	row.fails = fails;
	if (!out) return { row: { ...row, ms: deps.now() - t0 } };

	// C1 facts file: the dropped items and the protected overflow, then the path in the pinned block (also when
	// this round dropped none)
	const ceiling = envInt(env, "APEX_COMPACT_PROTECTED_TOKENS", DEFAULT_PROTECTED_TOKENS, 1000)!;
	const over = protectedOverflow(ledger, ceiling);
	row.protected_ceiling = ceiling;
	row.protected_over = over.length;
	let facts = prev.facts;
	let saved = false;
	const toFile = [...dropped, ...over];
	if (toFile.length && deps.saveFacts && env.APEX_COMPACT_FACTS !== "0") {
		try {
			const r = deps.saveFacts(toFile.map(factLine));
			facts = { path: r.path, items: (facts?.path === r.path ? facts.items : 0) + r.added };
			row.facts_added = r.added;
			saved = true;
		} catch {
			row.facts_error = true;
		}
	}
	if (row.facts_error && dropped.length) {
		// xval mgmj P1: the dropped items have no copy. Put them back; only the whole-ledger cap applies (pre-C1 rule).
		ledger.items = full;
		const lost = capLedgerItems(ledger, { total, id: Number.POSITIVE_INFINITY, closed: Number.POSITIVE_INFINITY });
		row.ledger_restored = dropped.length - lost.length;
		row.ledger_dropped = lost.length;
		row.ledger_dropped_by = countBy(lost);
		row.ledger_tokens = ledgerTokens(ledger);
	}
	if (over.length && !saved) row.protected_unsaved = over.length;

	// P2 gate + P1 render
	if (deps.stopActive) ledger.ownerStop = deps.stopActive();
	const g = gate(out.text, ledger, facts, { ceiling, overflowSaved: saved });
	const k = (o: Record<Kind, number>) => ({ rule: o.rule, id: o.id, nogo: o.nogo, error: o.error });
	Object.assign(row, {
		items: k(g.counts), missed: k(g.missed), appended: k(g.appended),
		summary_chars: out.text.length, final_chars: g.text.length,
		usage_input: n(out.usage?.input), usage_output: n(out.usage?.output), usage_cache_read: n(out.usage?.cacheRead),
		cost: n(out.usage?.cost?.total), p6_first_kept_moved: firstKeptEntryId !== prep0.firstKeptEntryId, ms: deps.now() - t0,
	});
	return {
		compaction: {
			summary: g.text,
			firstKeptEntryId,
			tokensBefore: prep0.tokensBefore,
			usage: out.usage,
			details: { readFiles: out.details?.readFiles ?? [], modifiedFiles: out.details?.modifiedFiles ?? [], apexLedger: ledger, apexPath: path, ...(facts ? { apexFacts: facts } : {}) },
		},
		row,
	};
}

// ---- C2 cold start lock (xval mgmj P1) --------------------------------------------------------------------------
/** The running cold-start compaction of this process, or null. One lock for the module: all sessions of the process. */
let coldHeld: Promise<void> | null = null;
/** True while a cold-start compaction runs (telemetry reason "cold"). */
export const coldActive = (): boolean => coldHeld !== null;

export type ColdInput = {
	cfg: ColdConfig;
	now: number;
	streaming: boolean;
	idle: () => boolean;
	lastAssistantAt: () => number | undefined;
	tokens: () => number | null | undefined;
	/** ctx.compact(); resolves at the end (success or error). */
	compact: () => Promise<void>;
	notify?: () => void;
};

/**
 * C2 at the input event. The lock is taken before the idle check, in the same synchronous step: two inputs in one
 * chunk both see an idle pi, but only the first starts a compaction. The second waits for its end and then goes
 * on with no compaction ("waited"). Never throws.
 */
export async function coldStart(c: ColdInput): Promise<"off" | "waited" | "not-due" | "ran" | "error"> {
	if (!c.cfg.on) return "off";
	if (coldHeld) {
		await coldHeld;
		return "waited";
	}
	let release!: () => void;
	coldHeld = new Promise<void>(r => (release = r));
	try {
		const due = coldCompactDue(c.cfg, { idle: c.idle(), streaming: c.streaming, lastAssistantAt: c.lastAssistantAt(), tokens: c.tokens(), now: c.now });
		if (!due) return "not-due";
		c.notify?.();
		await c.compact();
		return "ran";
	} catch {
		return "error";
	} finally {
		coldHeld = null;
		release();
	}
}
