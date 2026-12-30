/**
 * apex-compact — compaction that keeps user rules, ids, NO-GO findings and the last error, and a tool_call
 * guard for hard limits (docs/research/2026-10-26-pi-compaction-precision-cost.md, options P0-P6).
 *
 * session_before_compact (P1 P2 P4, opt-in P3 P5 P6): lib/compactrun.ts makes the summary, then appends the
 *   "## Pinned (verbatim)" block from the ledger (carried in CompactionEntry.details.apexLedger). On any
 *   failure it returns nothing and pi compacts as before. Telemetry: ~/.apex-router/pi-compact/
 *   YYYY-MM-DD-<pid>.jsonl (counts and reason codes only, never text; mode 0600; 14 days).
 * before_provider_request (P3, default on; APEX_COMPACT_CACHE=0 off): keeps a reference to the last payload and
 *   the branch leaf id. session_start, session_tree and model_select clear it (no replay of another branch or
 *   model). A replay that misses the provider cache stops P3 for the session (row field p3_miss).
 * tool_call (P0): blocks a call that matches an active deny rule of ~/.apex-router/pi-guardrules.json or of
 *   /guard (session). Example rules: integrations/pi/guardrules.example.json.
 *
 * Env (defaults): APEX_COMPACT=0 off · APEX_COMPACT_SUMMARY_TOKENS 6000 · APEX_COMPACT_LEDGER_TOKENS 3000 ·
 * APEX_COMPACT_CACHE unset (P3 on) · APEX_COMPACT_CACHE_MAX_AGE_S 3000 · APEX_COMPACT_CACHE_TIMEOUT_S 180 ·
 * APEX_COMPACT_MODEL unset (P5 off) ·
 * APEX_COMPACT_KEEP_TOKENS unset (P6 off) · APEX_GUARD=0 off · APEX_GUARDRULES_FILE ~/.apex-router/pi-guardrules.json ·
 * APEX_COMPACT_LEDGER_ID_TOKENS 1200 · APEX_COMPACT_LEDGER_CLOSED_TOKENS 400 · APEX_COMPACT_FACTS=0 off ·
 * APEX_COMPACT_FACTS_DIR ~/.apex-router/pi-compact-facts · APEX_COMPACT_COLD=1 on (default off) ·
 * APEX_COMPACT_COLD_GAP_S 3600 · APEX_COMPACT_COLD_MIN_TOKENS 100000 · APEX_COMPACT_PROTECTED_TOKENS 12000.
 *
 * input (C2, opt-in APEX_COMPACT_COLD=1): at the first user message after a gap above APEX_COMPACT_COLD_GAP_S,
 *   with pi idle and the context above APEX_COMPACT_COLD_MIN_TOKENS, the handler starts ctx.compact() and waits
 *   for its end. Then the run starts. The input event comes before before_agent_start, so this compaction
 *   comes before apex-coldmask and before the first request writes the cache. A failed compaction does not
 *   stop the message. Telemetry row reason: "cold". A module lock (coldStart) is taken before the idle check:
 *   a second input in the same chunk waits for the running compaction and starts none.
 */
import { readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import {
	compact, estimateTokens, sessionEntryToContextMessages,
	type ExtensionAPI, type ExtensionContext, type SessionEntry,
} from "@earendil-works/pi-coding-agent";

import { coldConfig, lastAssistantTs, type EntryLike, type PrepLike } from "./lib/compact.ts";
import { appendFacts, factsPath, pruneFacts } from "./lib/compactfacts.ts";
import { coldActive, coldStart, runCompaction, type Captured, type ModelRef, type Reply } from "./lib/compactrun.ts";
import { applyGuardCmd, check, compileRules, formatRules, GUARD_HELP, liveRules, parseGuardCmd, selfProtect, type Compiled, type GuardRule } from "./lib/guardrules.ts";
import { appendLog, pruneLogs } from "./lib/hangguard.ts";
import { registerHandoff } from "./lib/handoff.ts";
import { restoreStopState } from "./lib/stop.ts";

const COMPACT_LOG = join(homedir(), ".apex-router", "pi-compact");
const GUARD_LOG = join(homedir(), ".apex-router", "pi-guard");
const GUARD_ENTRY = "apex-guard";
const factsDir = () => process.env.APEX_COMPACT_FACTS_DIR || join(homedir(), ".apex-router", "pi-compact-facts");
const rulesFile = () => process.env.APEX_GUARDRULES_FILE || join(homedir(), ".apex-router", "pi-guardrules.json");

// eslint-disable-next-line @typescript-eslint/no-explicit-any
type AnyModel = any;

export default function (pi: ExtensionAPI) {
	let captured: Captured | undefined;
	let p3Off = false; // set by a replay that missed the provider cache; session_start clears it
	let sessionRules: GuardRule[] = [];
	let fileCache: { file: string; mtime: number; rules: Compiled[] } | undefined;
	let warned = "";
	let pruned = false;

	// ---- P0 guard -------------------------------------------------------------------------------------------
	const fileRules = (ctx: ExtensionContext): Compiled[] => {
		const file = rulesFile();
		let mtime = -1;
		try {
			mtime = statSync(file).mtimeMs;
		} catch {
			fileCache = { file, mtime, rules: [] };
			return [];
		}
		if (fileCache && fileCache.file === file && fileCache.mtime === mtime) return fileCache.rules;
		let rules: Compiled[] = [], errors: string[] = [];
		try {
			({ rules, errors } = compileRules(JSON.parse(readFileSync(file, "utf8")), "file"));
		} catch {
			errors = [`${file}: not valid JSON (no file rules are active)`];
		}
		fileCache = { file, mtime, rules };
		const w = errors.join("; ");
		if (w && w !== warned && ctx.hasUI) ctx.ui.notify(`apex guard: ${w}`, "warning");
		warned = w;
		return rules;
	};
	// the file cache key is the mtime: a rule with "expires" stays in the cache, so expiry is checked at each
	// call (liveRules here, and again in check())
	const activeRules = (ctx: ExtensionContext): Compiled[] => {
		const now = Date.now();
		const fromFile = liveRules(fileRules(ctx), now);
		const fromSession = compileRules(sessionRules, "session", now).rules;
		const all = [...fromFile, ...fromSession];
		return all.length && fromFile.length ? [...all, ...selfProtect(rulesFile(), homedir())] : all;
	};
	const restoreSession = (ctx: ExtensionContext) => {
		sessionRules = [];
		for (const e of ctx.sessionManager.getBranch()) {
			if (e.type === "custom" && e.customType === GUARD_ENTRY && Array.isArray((e.data as { rules?: unknown })?.rules)) {
				sessionRules = (e.data as { rules: GuardRule[] }).rules;
			}
		}
	};

	// C3: command and daily nudge stay off unless APEX_HANDOFF=1.
	registerHandoff(pi, { factsDir, activeGuardRules: ctx => process.env.APEX_GUARD === "0" ? "(guard disabled)" : formatRules(activeRules(ctx)) });

	pi.on("session_start", async (_e, ctx) => {
		captured = undefined;
		p3Off = false;
		restoreSession(ctx);
		if (!pruned) {
			pruned = true;
			pruneLogs(COMPACT_LOG, Date.now());
			pruneLogs(GUARD_LOG, Date.now());
			pruneFacts(factsDir(), Date.now());
		}
	});

	// ---- C2 compaction at a cold start (opt-in) --------------------------------------------------------------
	pi.on("input", async (event, ctx) => {
		try {
			const cfg = coldConfig(process.env);
			if (!cfg.on) return;
			// coldStart takes the module lock before the idle check (xval mgmj P1). ctx.compact() first aborts the
			// active run: only an idle pi with no queued message may start it.
			await coldStart({
				cfg,
				now: Date.now(),
				streaming: !!event.streamingBehavior,
				idle: () => ctx.isIdle() && !ctx.hasPendingMessages(),
				lastAssistantAt: () => lastAssistantTs(ctx.sessionManager.buildSessionProjection().messages),
				tokens: () => ctx.getContextUsage()?.tokens,
				notify: () => {
					if (ctx.hasUI) ctx.ui.notify("apex-compact: long gap, compaction before the first request", "info");
				},
				compact: () => new Promise<void>(resolve => {
					ctx.compact({ onComplete: () => resolve(), onError: () => resolve() });
				}),
			});
		} catch {
			/* the message goes on without a compaction */
		}
		return { action: "continue" as const };
	});
	pi.on("session_tree", async (_e, ctx) => {
		captured = undefined; // the capture holds the old branch
		restoreSession(ctx);
	});
	pi.on("model_select", async () => {
		captured = undefined;
		p3Off = false; // another model has another cache
	});

	pi.on("tool_call", async (event, ctx) => {
		if (process.env.APEX_GUARD === "0") return;
		let v;
		try {
			v = check(activeRules(ctx), event.toolName, event.input);
		} catch {
			const now = Date.now();
			appendLog(GUARD_LOG, { ts: now, rule: null, error: "guard-exception", tool: event.toolName }, now);
			return; // fail open: a guard bug must not stop all tools (documented: guard against mistakes, not a sandbox)
		}
		if (!v.block) return;
		const now = Date.now();
		appendLog(GUARD_LOG, { ts: now, rule: v.rule.id, source: v.rule.source, tool: event.toolName }, now); // no input text
		return { block: true, reason: v.reason };
	});

	pi.registerCommand("guard", {
		description: "apex guard rules for this session: /guard list | add <id> [tool=x] <regex> -- <reason> | rm <id>",
		handler: async (args, ctx) => {
			const cmd = parseGuardCmd(args ?? "");
			if (cmd.op === "list") {
				ctx.ui.notify(formatRules(activeRules(ctx)), "info");
				return;
			}
			if (cmd.op === "help") {
				ctx.ui.notify(cmd.error ? `${cmd.error}\n${GUARD_HELP}` : GUARD_HELP, cmd.error ? "warning" : "info");
				return;
			}
			if (cmd.op === "rm" && !sessionRules.some(r => r.id === cmd.id)) {
				ctx.ui.notify(`apex guard: no session rule "${cmd.id}" (file rules are changed in ${rulesFile()})`, "warning");
				return;
			}
			sessionRules = applyGuardCmd(sessionRules, cmd);
			pi.appendEntry(GUARD_ENTRY, { rules: sessionRules });
			ctx.ui.notify(cmd.op === "add" ? `apex guard: rule "${cmd.rule.id}" is active for this session` : `apex guard: rule "${cmd.id}" removed`, "info");
		},
	});

	// ---- P3 capture -----------------------------------------------------------------------------------------
	pi.on("before_provider_request", (event, ctx) => {
		if (process.env.APEX_COMPACT_CACHE === "0" || process.env.APEX_COMPACT === "0" || p3Off || !ctx.model) return;
		captured = { payload: event.payload, provider: ctx.model.provider, id: ctx.model.id, at: Date.now(), leafId: ctx.sessionManager.getLeafId() };
		return undefined; // never changes the request
	});

	// ---- P1 P2 P4 P5 P6 compaction --------------------------------------------------------------------------
	pi.on("session_before_compact", async (event, ctx) => {
		if (process.env.APEX_COMPACT === "0") return;
		const reg = ctx.modelRegistry;
		const sessionModel = ctx.model as AnyModel;
		const summarize = async (model: AnyModel, prep: PrepLike, instr: string | undefined, signal?: AbortSignal) => {
			const auth = await reg.getApiKeyAndHeaders(model);
			if (!auth.ok) throw new Error("no auth");
			const m = auth.baseUrl ? { ...model, baseUrl: auth.baseUrl } : model;
			const provider = reg.getProvider(model.provider) as AnyModel;
			// the provider's own streamSimple (as pi does for the session); else the registry stream
			const streamFn = provider?.streamSimple
				? (mm: AnyModel, c: AnyModel, o: AnyModel) => provider.streamSimple(mm, c, o)
				: (mm: AnyModel, c: AnyModel, o: AnyModel) => {
					const { reasoning: _r, ...rest } = o ?? {};
					const p = reg.complete(mm, c, rest);
					return { result: () => p };
				};
			const thinking = model === sessionModel ? ctx.thinkingLevel : undefined;
			// a null header value means "delete this default header" (pi drops them the same way)
			const headers = auth.headers ? Object.fromEntries(Object.entries(auth.headers).filter((kv): kv is [string, string] => typeof kv[1] === "string")) : undefined;
			const r = await compact(prep as AnyModel, m, auth.apiKey, headers, instr, signal, thinking as AnyModel, streamFn as AnyModel, auth.env);
			return { text: r.summary, usage: r.usage as AnyModel, details: r.details as AnyModel };
		};
		const ref = (m: AnyModel): ModelRef | undefined => (m ? { provider: m.provider, id: m.id, contextWindow: m.contextWindow, _m: m } as ModelRef : undefined);
		const real = (m: ModelRef): AnyModel => (m as AnyModel)._m;
		let out;
		try {
			out = await runCompaction(
				{ preparation: event.preparation as unknown as PrepLike, branchEntries: event.branchEntries as unknown as EntryLike[], customInstructions: event.customInstructions, reason: coldActive() ? "cold" : event.reason, signal: event.signal },
				{
					model: ref(sessionModel),
					env: process.env,
					now: Date.now,
					stopActive: () => restoreStopState(ctx.sessionManager.getSessionId(), ctx.sessionManager.getEntries()).stopped,
					defaultSummary: (m, prep, instr, signal) => summarize(real(m), prep, instr, signal),
					findModel: spec => {
						const k = spec.indexOf("/");
						return k > 0 ? ref(reg.find(spec.slice(0, k), spec.slice(k + 1))) : undefined;
					},
					captured: () => captured,
					p3Off: () => p3Off,
					replay: async (m, payload, maxTokens, signal): Promise<Reply> =>
						(await reg.complete(real(m), { systemPrompt: "", messages: [{ role: "user", content: [{ type: "text", text: "." }], timestamp: Date.now() }] }, {
							maxTokens, signal, cacheRetention: "short", sessionId: ctx.sessionManager.getSessionId(),
							onPayload: () => payload,
						} as AnyModel)) as unknown as Reply,
					toMessage: e => sessionEntryToContextMessages(e as unknown as SessionEntry)[0],
					tokens: m => estimateTokens(m as AnyModel),
					saveFacts: lines => {
						const path = factsPath(factsDir(), ctx.sessionManager.getSessionId());
						return { path, added: appendFacts(path, lines) };
					},
				},
			);
		} catch {
			return; // pi default
		}
		if ((out.row as { p3_miss?: boolean }).p3_miss) {
			p3Off = true;
			captured = undefined;
		}
		appendLog(COMPACT_LOG, out.row, Date.now());
		if (!out.compaction) return;
		if (ctx.hasUI) {
			const r = out.row as { path?: string; missed?: { rule: number; id: number } };
			ctx.ui.notify(`apex-compact: ${r.path}; pinned ledger added (summary missed ${r.missed?.rule ?? 0} rule(s), ${r.missed?.id ?? 0} id(s))`, "info");
		}
		return { compaction: out.compaction as AnyModel };
	});
}
