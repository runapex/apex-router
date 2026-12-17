/**
 * apex-route — per-task model/family switching for pi, on top of apex-router.
 *
 * Families come from the SHARED model registry `~/.apex-router/models.json` (the same
 * file codeqa/tier_router reads — one edit moves every component). Resolution:
 *   1. models.json `pi_families` (a family pins {"provider","id"} or {"provider","tier"},
 *      tier resolved via the registry's `tiers` map plus `provider_id_prefix[provider]`
 *      — e.g. foundry's "it-entra-"; "local" follows ornith.env — the
 *      ACTIVE tier, so >>local never triggers a second resident model load)
 *   2. ~/.apex-router/pi-routes.json overlay (back-compat)
 *   3. built-in defaults
 *
 *   >>local    fix this flaky test         -> active local family/tier (ollama, direct)
 *                                             (built-in fallback: the shipped default local family,
 *                                              Ornith; a machine overlay may point `local` at another
 *                                              family via `local_families` in ~/.apex-router/models.json)
 *   >>kimi     summarise this diff         -> Kimi (via the apex proxy)
 *   >>frontier  design the migration plan   -> sonnet tier (via the apex proxy)
 *   >>deep      audit this for race hazards -> opus tier (via the apex proxy)
 *   >>haiku     grep/summarise cheaply       -> Claude light tier via foundry (no effort knob)
 *   >>sonnet    explore/implement            -> Claude mid tier via foundry (medium effort)
 *   >>opus      code/review/cross-validate   -> Claude heavy tier via foundry (high effort)
 *   >>fable     hardest pure reasoning only  -> Fable ceiling (max effort)
 *   >>gpt-luna  find the config loader      -> GPT-5.6 Luna (Codex)
 *   >>gpt-terra implement the feature       -> GPT-5.6 Terra (Codex)
 *   >>gpt-sol   audit this for race hazards -> GPT-5.6 Sol (Codex)
 *   >>review    cross-validate this diff     -> GPT-6.1 Sol via foundry-gpt (high effort)
 *   >>auto      <task>                      -> apex-router resolve picks the model
 *                                             (adaptive core; static floor until cells promote)
 *
 * Also on board:
 *  - SESSION IDENTITY: every provider request carries x-claude-code-session-id =
 *    pi's session id, so the apex proxy telemetry attributes pi traffic per session
 *    (previously session_id=null for pi — the most expensive sessions were anonymous).
 *  - PER-FAMILY EFFORT: a family may set "effort" in the registry; it is applied to the
 *    anthropic payload per request (output_config.effort) — the cache-free cost dial.
 *  - ESCALATION AUTO-LOG: a one-shot >>cue turn logs its outcome (ok/escalated) to
 *    apex-router route-log, closing the measure→advise loop without human bookkeeping.
 *
 * A bare `>><family>` (no task) is a sticky switch, same as /apex-route.
 * `/apex-route` with no argument lists the families and shows which one is active.
 *
 * Install:  pi install ~/.apex-router/integrations/pi/apex-route.ts
 */

import { execFile } from "node:child_process";
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

const execFileP = promisify(execFile);

type ThinkingLevel = "off" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max";
type Route = { provider: string; id: string; effort?: ThinkingLevel };

const APEX_HOME = join(homedir(), ".apex-router");
const APEX_BIN = process.env.APEX_ROUTER_BIN || join(homedir(), ".local", "bin", "apex-router");

// Built-in last resort (kept in sync with apex_router.model_registry.DEFAULTS).
const DEFAULT_ROUTES: Record<string, Route> = {
	local: { provider: "ollama", id: "hf.co/ornith-ai/Ornith-1.5-9B-GGUF:Q4_K_M" },
	kimi: { provider: "moonshotai", id: "kimi-k2.6" },
	// code-specialized Kimi (DECISION-kimi-codex-routing): ~3x cheaper than k3 for <=262k ctx
	"kimi-code": { provider: "moonshotai", id: "kimi-k2.7-code" },
	"kimi-deep": { provider: "moonshotai", id: "kimi-k3" },  // 1M ctx — long sessions (K1)
	// Claude tiers go through the `foundry` provider (Azure deployments named it-entra-<id>):
	// pi's built-in `anthropic` catalog lags the live ids. Fable is on foundry since claude-fable-5-2.
	frontier: { provider: "foundry", id: "it-entra-claude-sonnet-5-5", effort: "medium" },
	deep: { provider: "foundry", id: "it-entra-claude-opus-5-5", effort: "high" },
	haiku: { provider: "foundry", id: "it-entra-claude-haiku-4-5" },
	sonnet: { provider: "foundry", id: "it-entra-claude-sonnet-5-5", effort: "medium" },
	opus: { provider: "foundry", id: "it-entra-claude-opus-5-5", effort: "high" },
	fable: { provider: "foundry", id: "it-entra-claude-fable-5-2", effort: "max" },
	"gpt-luna": { provider: "openai-codex", id: "gpt-5.6-luna", effort: "low" },
	"gpt-terra": { provider: "openai-codex", id: "gpt-5.6-terra", effort: "medium" },
	// gpt-6.1-sol is not in pi's openai-codex catalog yet — keep 5.6 until it is.
	"gpt-sol": { provider: "openai-codex", id: "gpt-5.6-sol", effort: "high" },
	// Independent cross-validation reviewer (different vendor than the Claude author):
	// GPT-6.1 Sol via the proxy's Azure GPT path — pi provider `foundry-gpt` (RUNBOOK).
	review: { provider: "foundry-gpt", id: "it-entra-gpt-6.1-sol", effort: "high" },
};

// Prefix for TIER-resolved family ids, by provider (mirrors model_registry.DEFAULTS):
// foundry names Azure deployments `it-entra-<claude id>`.
const DEFAULT_PROVIDER_ID_PREFIX: Record<string, string> = { foundry: "it-entra-" };

// Frontier tier ids (mirrors model_registry.DEFAULTS["tiers"]); overlay `tiers` win.
const DEFAULT_TIERS: Record<string, string> = {
	haiku: "claude-haiku-4-5",
	sonnet: "claude-sonnet-5-5",
	opus: "claude-opus-5-5",
	fable: "claude-fable-5-2",
};

/** The tier name whose id is `id` (e.g. claude-sonnet-5-5 -> "sonnet"), else undefined. */
function tierOf(id: string): string | undefined {
	const reg = readJson(join(APEX_HOME, "models.json"));
	const tiers = { ...DEFAULT_TIERS, ...(reg?.tiers && typeof reg.tiers === "object" ? reg.tiers : {}) };
	return Object.keys(tiers).find((t) => tiers[t] === id);
}

function readJson(path: string): any | undefined {
	try {
		return JSON.parse(readFileSync(path, "utf8"));
	} catch {
		return undefined;
	}
}

function isThinkingLevel(value: unknown): value is ThinkingLevel {
	return typeof value === "string" && ["off", "minimal", "low", "medium", "high", "xhigh", "max"].includes(value);
}

function activeOrnithModel(): string | undefined {
	// The ACTIVE local tier is written here by `apex-router ornith-tier` — following it
	// means >>local never asks ollama to load a second, non-resident tier.
	try {
		const env = readFileSync(join(APEX_HOME, "ornith.env"), "utf8");
		const m = /^ORNITH_API_MODEL=(.+)$/m.exec(env);
		return m?.[1]?.trim() || undefined;
	} catch {
		return undefined;
	}
}

function loadRoutes(): Record<string, Route> {
	const routes: Record<string, Route> = { ...DEFAULT_ROUTES };
	const reg = readJson(join(APEX_HOME, "models.json"));
	const tiers = reg?.tiers && typeof reg.tiers === "object" ? reg.tiers : {};
	const fams = reg?.pi_families && typeof reg.pi_families === "object" ? reg.pi_families : {};
	const prefixes: Record<string, unknown> =
		reg?.provider_id_prefix && typeof reg.provider_id_prefix === "object"
			? reg.provider_id_prefix
			: DEFAULT_PROVIDER_ID_PREFIX;
	for (const [name, spec] of Object.entries<any>(fams)) {
		if (!spec || typeof spec.provider !== "string") continue;
		const entry: Partial<Route> = { provider: spec.provider };
		if (spec.source === "ornith.env") {
			const id = activeOrnithModel();
			if (!id) continue;
			entry.id = id;
		} else if (typeof spec.id === "string" && spec.id) {
			// A pinned id beats a tier left beside it (e.g. by a deep-merged models.json).
			entry.id = spec.id;
		} else if (typeof spec.tier === "string") {
			const id = tiers[spec.tier];
			if (typeof id !== "string" || !id) continue;
			const prefix = prefixes[spec.provider];
			entry.id = (typeof prefix === "string" ? prefix : "") + id;
		} else {
			continue;
		}
		if (isThinkingLevel(spec.effort)) entry.effort = spec.effort;
		routes[name] = entry as Route;
	}
	// Back-compat overlay: an explicit pi-routes.json still wins per family.
	const overlay = readJson(join(APEX_HOME, "pi-routes.json"));
	if (overlay && typeof overlay === "object") {
		for (const [name, r] of Object.entries<any>(overlay)) {
			if (r && typeof r.provider === "string" && typeof r.id === "string") {
				routes[name] = { ...routes[name], provider: r.provider, id: r.id };
			}
		}
	}
	return routes;
}

/** `apex-router resolve --text <task> --json` → {model, task_type} | undefined. Fail-open. */
async function resolveTask(task: string): Promise<{ model?: string; task_type?: string } | undefined> {
	try {
		const { stdout } = await execFileP(APEX_BIN, ["resolve", "--text", task, "--json"], {
			timeout: 15_000,
			maxBuffer: 1024 * 1024,
		});
		return JSON.parse(stdout);
	} catch {
		return undefined;
	}
}

function routeKeys(event: unknown): { agent_id?: string; tool_use_id?: string } {
	const e = event as Record<string, unknown>;
	const valid = (...values: unknown[]) => values.find(v => typeof v === "string" && v.length > 0);
	const agent = valid(e.agent_id, e.agentId, process.env.PI_AGENT_ID);
	const tool = valid(e.tool_use_id, e.toolUseId);
	return {
		agent_id: typeof agent === "string" && agent ? agent : undefined,
		tool_use_id: typeof tool === "string" && tool ? tool : undefined,
	};
}

function isAbort(message: any): boolean {
	return message?.stopReason === "aborted"
		|| /\b(abort(?:ed)?|cancel(?:led|ed)?)\b/i.test(message?.errorMessage ?? "");
}

function failureCause(message: any): "infra" | "capability" | undefined {
	if (isAbort(message) || !(message?.stopReason === "error" || message?.errorMessage)) return undefined;
	return /provider|transport|rate[ -]?limit|overload|timeout|timed out|network|connection|\b(?:429|502|503|504)\b/i
		.test(message?.errorMessage ?? "") ? "infra" : "capability";
}

/** Fail-safe outcome log — must never break a turn (route-log exits 0 by contract). */
function logOutcome(
	taskType: string,
	startTier: string,
	outcome: "ok" | "escalated",
	note = "",
	sessionId?: string,
	contextSize?: number,
	family?: string,
	keys?: { agent_id?: string; tool_use_id?: string },
	cause?: "infra" | "capability",
): void {
	// startTier is the RESOLVED model id (it decides the tier: gpt-5.6-terra -> gpt-terra);
	// family is the cued family name (e.g. "sonnet", remapped to GPT on a subscription overlay).
	const args = [
		"route-log", "--task-type", taskType, "--start-tier", startTier,
		"--outcome", outcome, "--note", note,
	];
	if (cause) args.push("--cause", cause);
	if (keys?.agent_id) args.push("--agent-id", keys.agent_id);
	if (keys?.tool_use_id) args.push("--tool-use-id", keys.tool_use_id);
	if (family) args.push("--family", family);
	if (sessionId) args.push("--session-id", sessionId);
	if (typeof contextSize === "number" && Number.isFinite(contextSize) && contextSize >= 0) {
		args.push("--context-size", String(Math.floor(contextSize)));
	}
	try {
		execFile(APEX_BIN, args, { timeout: 10_000 }, () => {});
	} catch {
		// spawning must never break the turn
	}
}

/** Fail-safe conformance row — shell to route-check --record so Python owns the JSONL schema.
 * A logging failure must NEVER block the cue: swallow every error (same pattern as logOutcome).
 *
 * Δ2 (route+cache state): the schema accepts `reusable_tokens` (cached prefix a route could reuse —
 * the value a switch would forfeit) and `cache_compat_id` (which cached prefix is compatible). They
 * are OPTIONAL and left UNSET here: pi exposes no cache-read-token signal at the switch point (same
 * documented limitation as apex-nudges.ts's turn-count fallback), so populating them would be a
 * fabricated number. The contract is wired end-to-end; a surface that CAN observe reuse fills them. */
function recordConformance(row: {
	surface: string; task_type: string; requested_tier: string;
	resolved_model?: string; matched?: boolean;
	reusable_tokens?: number; cache_compat_id?: string;
}): void {
	try {
		execFile(APEX_BIN, ["route-check", "--record", JSON.stringify(row)],
			{ timeout: 10_000 }, () => {});
	} catch {
		// spawning itself failed — never surface into the cue
	}
}

export default function (pi: ExtensionAPI) {
	const routes = loadRoutes();

	async function switchTo(family: string, ctx: ExtensionContext): Promise<boolean> {
		const route = routes[family];
		if (!route) {
			ctx.ui.notify(`apex-route: unknown family "${family}" (have: ${Object.keys(routes).join(", ")})`, "warning");
			return false;
		}
		const model = ctx.modelRegistry.find(route.provider, route.id);
		if (!model) {
			ctx.ui.notify(`apex-route: model ${route.provider}/${route.id} not found — check models.json`, "warning");
			return false;
		}
		// Tier-conformance observation (added observation only — does NOT change routing).
		// >>local is definitionally conformant (the ACTIVE local tier; no expected/resolved
		// gap possible). A frontier family pins an explicit id, so the resolved model id
		// SHOULD equal route.id; record the row for coverage and warn if it ever drifts.
		const resolvedId: string = (model as any)?.id ?? route.id;
		const matched = family === "local" ? true : resolvedId === route.id;
		if (family !== "local" && !matched) {
			ctx.ui.notify(
				`apex-route: >>${family} resolved ${resolvedId}, expected ${route.id} (tier drift)`,
				"warning");
		}
		const ok = await pi.setModel(model);
		if (!ok) {
			ctx.ui.notify(`apex-route: no API key for ${route.provider}/${route.id}`, "error");
			return false;
		}
		// Thinking level is provider-neutral in pi: this reaches OpenAI/Codex as
		// reasoning_effort and Anthropic as output_config.effort.
		if (route.effort) pi.setThinkingLevel(route.effort);
		// Record the conformance row ONLY after a REAL dispatch: a switch that fails (no API
		// key) or a bare sticky cue that never dispatches must not inflate the observation
		// count with a "conformant dispatch" that did not happen (P2-e).
		recordConformance({ surface: "pi", task_type: "cue",
			requested_tier: family === "local" ? "local" : family,
			resolved_model: resolvedId, matched });
		return true;
	}

	/** >>auto: let the adaptive core pick. Returns the family-less switch success. */
	async function switchAuto(task: string, ctx: ExtensionContext): Promise<boolean> {
		const resolved = await resolveTask(task);
		const id = resolved?.model;
		if (!id) {
			ctx.ui.notify("apex-route >>auto: resolve failed — staying on current model", "warning");
			return false;
		}
		// resolve() answers in frontier tier ids. When that tier has a family, dispatch through
		// it so the family table decides provider/id/effort — a deployment that remaps the
		// Claude families (foundry, or off Claude on a subscription setup) applies to >>auto too.
		const tier = tierOf(id);
		const famRoute = tier ? routes[tier] : undefined;
		const famModel = famRoute ? ctx.modelRegistry.find(famRoute.provider, famRoute.id) : undefined;
		if (famRoute && famModel) {
			// No fall-through to the raw-id scan: it tries `anthropic` first, which a deployment
			// that remapped this family (subscription OAuth → 400) must never silently reach.
			if (!(await pi.setModel(famModel))) {
				ctx.ui.notify(`>>auto: no API key for ${famRoute.provider}/${famRoute.id} (>>${tier}) — staying put`, "error");
				return false;
			}
			if (famRoute.effort) pi.setThinkingLevel(famRoute.effort);
			resolvedModelId = famRoute.id;
			ctx.ui.notify(`>>auto → ${famRoute.provider}/${famRoute.id} via >>${tier} (${resolved?.task_type || "unclassified"})`, "info");
			return true;
		}
		// Find the model across providers we actually have registered. Keep Codex before
		// direct OpenAI so an authenticated ChatGPT/Codex subscription is preferred.
		for (const provider of ["anthropic", "moonshotai", "ollama", "openai-codex", "openai"]) {
			const model = ctx.modelRegistry.find(provider, id);
			if (model) {
				const ok = await pi.setModel(model);
				if (ok) {
					const route = Object.values(routes).find((r) => r.provider === provider && r.id === id);
					if (route?.effort) pi.setThinkingLevel(route.effort);
					resolvedModelId = id; // for the outcome log (not the literal "auto")
					ctx.ui.notify(
						`>>auto → ${provider}/${id} (${resolved?.task_type || "unclassified"})`, "info");
					return true;
				}
			}
		}
		ctx.ui.notify(`>>auto: resolved ${id} but no provider has it — staying put`, "warning");
		return false;
	}

	// Inline task cue: `>><family> <task>` switches for JUST this task, then restores.
	let savedModel: ExtensionContext["model"] | undefined;
	let savedThinkingLevel: ExtensionContext["thinkingLevel"] | undefined;
	// Pending one-shot cue bookkeeping for the escalation auto-log.
	let pendingCue: { family: string; task: string; taskType?: string } | undefined;
	let resolvedModelId: string | undefined; // >>auto: the model resolve() picked
	// Escalation-log auto-capture (the training-data fix): route_log was empty because ONLY the
	// one-shot cue path logged, and that requires manually typing `>>`. Every REGULAR agentic turn
	// ran on a real tier and observably succeeded/failed — that is exactly the (tier, task_type,
	// ok|escalated) row the outcome-router trains on. We capture it once per user task on `agent_end`
	// (which fires ONCE per run, unlike turn_end which fires per sub-turn — logging per sub-turn would
	// over-count and mis-log tool continuations). `lastUserInput` feeds background task-type
	// classification; `cueHandledThisRun` guards against double-logging a cue run the turn_end path
	// already recorded.
	let lastUserInput: string | undefined;
	let cueHandledThisRun = false;

	async function restoreIfPending(): Promise<void> {
		const model = savedModel;
		const thinkingLevel = savedThinkingLevel;
		savedModel = undefined;
		savedThinkingLevel = undefined;
		if (model) {
			await pi.setModel(model);
			if (thinkingLevel) pi.setThinkingLevel(thinkingLevel);
		}
	}

	pi.on("input", async (event, ctx) => {
		// Remember the user's task text for background task-type classification at agent_end.
		// A bare `>>cue` line is a control command, not a task — the cue path owns those.
		if (typeof event.text === "string" && event.text.trim() && !/^>>/.test(event.text.trim())) {
			lastUserInput = event.text;
		}
		const m = /^>>\s*([a-zA-Z0-9_-]+)(?:\s+([\s\S]+))?$/.exec(event.text);
		if (!m || (m[1] !== "auto" && !routes[m[1]])) {
			await restoreIfPending();
			return { action: "continue" };
		}
		const [, family, rest] = m;
		const snapshot = ctx.model;
		const snapshotThinkingLevel = ctx.thinkingLevel;
		const switched = family === "auto" && rest?.trim()
			? await switchAuto(rest, ctx)
			: await switchTo(family, ctx);
		if (!switched) {
			return { action: "continue" }; // leave the cue visible — no silent mis-route
		}
		if (!rest || !rest.trim()) {
			savedModel = undefined; // bare cue = sticky switch
			ctx.ui.notify(`apex-route: switched to ${family} (sticky)`, "info");
			return { action: "handled" };
		}
		if (!savedModel) {
			savedModel = snapshot;
			savedThinkingLevel = snapshotThinkingLevel;
		}
		// task_type for the outcome log: reuse resolve's classification when we already
		// called it (>>auto), else classify cheaply in the background at turn end.
		pendingCue = { family, task: rest };
		return { action: "transform", text: rest };
	});

	// Escalation auto-log: when a one-shot cue turn finishes, record ok/escalated.
	// "escalated" = the cheap turn has an observable error, excluding user aborts —
	// observable failure only, never a quality judgment (that's cross-validate's job).
	pi.on("turn_end", async (event, ctx) => {
		if (!pendingCue) return;
		const cue = pendingCue;
		pendingCue = undefined;
		cueHandledThisRun = true; // the agent_end auto-capture must NOT double-log this run
		const msg: any = event.message;
		// POSITIVE failure signals only (model-routing doctrine): a provider error. A
		// tool-call-only message legitimately has no text — that is NOT a failure (was
		// mis-logged as escalation on the first turn of every agentic run).
		if (isAbort(msg)) return;
		const cause = failureCause(msg);
		const failed = cause !== undefined;
		const startTier = cue.family === "auto"
			? (resolvedModelId ?? "auto")
			: (routes[cue.family]?.id ?? cue.family);
		// Session id and context-size are best-effort telemetry; gather them safely and
		// pass only when genuinely available. Any failure here must not stop the log.
		let sessionId: string | undefined;
		let contextSize: number | undefined;
		try {
			sessionId = ctx.sessionManager.getSessionId() || process.env.PI_SESSION_ID || undefined;
		} catch {
			sessionId = process.env.PI_SESSION_ID || undefined;
		}
		try {
			const usage = ctx.getContextUsage();
			if (usage && typeof usage.tokens === "number" && Number.isFinite(usage.tokens)) {
				contextSize = Math.max(0, Math.floor(usage.tokens));
			}
		} catch {
			// context usage is advisory; leave unset if unavailable
		}
		const keys = routeKeys(event);
		const note = failed ? `auto: ${cause} error` : "auto";
		if (cue.taskType) {
			logOutcome(cue.taskType, startTier, failed ? "escalated" : "ok", note, sessionId, contextSize,
				cue.family, keys, cause);
		} else {
			// classify once, then log — both fail-safe CLI calls.
			resolveTask(cue.task).then((r) =>
				logOutcome(r?.task_type || "adhoc", startTier, failed ? "escalated" : "ok",
					note, sessionId, contextSize, cue.family, keys, cause));
		}
	});

	// Escalation auto-capture on EVERY regular agentic turn (the route_log training-data fix).
	// Fires ONCE per user task (agent_end), only when the tier that ran is a KNOWN apex-route family
	// (a turn on an unmanaged model tells us nothing about apex's tiers). Records (tier, task_type,
	// ok|escalated) so per-tier outcome rates actually accumulate — the label the outcome-router
	// trains on. All fail-safe / fire-and-forget: nothing here can delay or break a turn.
	pi.on("agent_end", async (event, ctx) => {
		// A cue run already logged via turn_end — don't double-count it. Reset the guard either way.
		if (cueHandledThisRun) { cueHandledThisRun = false; return; }
		// Only log turns that ran on a tier apex-route manages (else no signal about our tiers).
		let family: string | undefined;
		try {
			family = Object.entries(routes).find(
				([, r]) => r.provider === ctx.model?.provider && r.id === ctx.model?.id,
			)?.[0];
		} catch {
			return; // model lookup must never break the turn
		}
		if (!family) return;
		const tier = routes[family]?.id ?? family;
		// Observable failure only (model-routing doctrine): a provider error on ANY message in the run.
		// A tool-call-only run legitimately has no text — NOT a failure. Never a quality judgment.
		const msgs: any[] = Array.isArray(event.messages) ? event.messages : [];
		if (msgs.some(isAbort)) { lastUserInput = undefined; return; }
		const causes = msgs.map(failureCause);
		const cause = causes.includes("infra") ? "infra" : causes.find(c => c !== undefined);
		const failed = cause !== undefined;
		const task = lastUserInput;
		lastUserInput = undefined;
		if (!task || !task.trim()) return; // no task text (e.g. resumed/tool-only run) → nothing to classify
		let sessionId: string | undefined;
		let contextSize: number | undefined;
		try { sessionId = ctx.sessionManager.getSessionId() || process.env.PI_SESSION_ID || undefined; }
		catch { sessionId = process.env.PI_SESSION_ID || undefined; }
		try {
			const usage = ctx.getContextUsage();
			if (usage && typeof usage.tokens === "number" && Number.isFinite(usage.tokens)) {
				contextSize = Math.max(0, Math.floor(usage.tokens));
			}
		} catch { /* advisory */ }
		const keys = routeKeys(event);
		const note = failed ? `turn: ${cause} error` : "turn";
		// Classify the task type in the background (fire-and-forget, fail-safe), then log the outcome.
		resolveTask(task).then((r) =>
			logOutcome(r?.task_type || "adhoc", tier, failed ? "escalated" : "ok",
				note, sessionId, contextSize, family, keys, cause));
	});

	// Session identity: attribute pi traffic per-session through the proxy (B1).
	pi.on("before_provider_headers", (event, ctx) => {
		if (!event.headers["x-claude-code-session-id"]) {
			try {
				event.headers["x-claude-code-session-id"] = ctx.sessionManager.getSessionId();
			} catch {
				// attribution must never break a request
			}
		}
	});

	// Per-family effort: the cache-free output-cost dial, applied to the anthropic payload.
	pi.on("before_provider_request", (event, ctx) => {
		try {
			const fam = Object.entries(routes).find(
				([, r]) => r.provider === ctx.model?.provider && r.id === ctx.model?.id,
			)?.[1];
			if (!fam?.effort || fam.provider !== "anthropic") return undefined;
			const payload: any = event.payload;
			if (payload && typeof payload === "object" && !payload.output_config?.effort) {
				return { ...payload, output_config: { ...(payload.output_config || {}), effort: fam.effort } };
			}
		} catch {
			// effort is an optimization — never break the request
		}
		return undefined;
	});

	// /apex-offload — queue a LOCAL-offload job (the gated-codegen lane is the one that
	// can book frontier savings: it runs the caller's tests and escalates on failure).
	// Usage: /apex-offload codegen <spec> --tests <tests-file>
	//        /apex-offload adhoc <task>
	pi.registerCommand("apex-offload", {
		description: "Queue a local-offload job: /apex-offload codegen <spec> --tests <file> | adhoc <task>",
		handler: async (args, ctx) => {
			const m = /^(codegen|adhoc)\s+([\s\S]+)$/.exec(args.trim());
			if (!m) {
				ctx.ui.notify("usage: /apex-offload codegen <spec> --tests <file> | adhoc <task>", "warning");
				return;
			}
			const [, lane, rest] = m;
			const py = join(homedir(), ".local", "share", "uv", "tools", "apex-router", "bin", "python");
			let cmd: string[];
			if (lane === "codegen") {
				const tm = /^([\s\S]+?)\s+--tests\s+(\S+)\s*$/.exec(rest);
				if (!tm) {
					ctx.ui.notify("codegen needs tests (the lane's correctness gate): "
						+ "/apex-offload codegen <spec> --tests <file>", "warning");
					return;
				}
				cmd = ["-m", "apex_router.ornith.queue_task", "--lane", "codegen",
					"--spec", tm[1], "--tests-file", tm[2]];
			} else {
				cmd = ["-m", "apex_router.ornith.queue_task", "--lane", "adhoc", "--task", rest];
			}
			try {
				const { stdout } = await execFileP(py, cmd, { timeout: 15_000 });
				ctx.ui.notify(`apex-offload: queued ${lane} job (${String(stdout).trim()}) — `
					+ "the worker drains within ~5s; results in ~/.apex-router/queue/jobs/done", "info");
			} catch (e) {
				ctx.ui.notify(`apex-offload: enqueue failed: ${(e as Error).message}`, "error");
			}
		},
	});

	// Sticky switch + listing.
	pi.registerCommand("apex-route", {
		description: "Switch model family (run /apex-route to list; /apex-route <family> to select)",
		handler: async (args, ctx) => {
			const family = args.trim();
			if (!family) {
				const active = ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : "none";
				const lines = Object.entries(routes).map(
					([k, r]) => `  ${k} -> ${r.provider}/${r.id}${r.effort ? ` (effort ${r.effort})` : ""}`);
				ctx.ui.notify(`apex-route families:\n${lines.join("\n")}\n  auto -> apex-router resolve (adaptive)\nactive model: ${active}`, "info");
				return;
			}
			if (family === "auto") {
				ctx.ui.notify("apex-route: auto needs a task — use >>auto <task>", "info");
				return;
			}
			if (await switchTo(family, ctx)) ctx.ui.notify(`apex-route: switched to ${family}`, "info");
		},
	});

	// Status indicator so the active family/model is always visible.
	pi.on("model_select", (event, ctx) => {
		const family = Object.entries(routes).find(
			([, r]) => r.provider === event.model.provider && r.id === event.model.id,
		)?.[0];
		ctx.ui.setStatus("apex-route", family ? `⟿ ${family}` : `⟿ ${event.model.id}`);
	});
}
