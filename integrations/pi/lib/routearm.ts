/**
 * routearm — randomised model-route arm (A/B test) for agent_spawn. Pure: no I/O, no clock, no Math.random.
 *
 * Owner-approved A/B test. Price ratio classes (input, write, output): haiku 0.05, sonnet 1, opus 2, fable 4.
 * Cache read: sonnet 1, opus 2, fable 2.
 *
 * Rule order (first match wins):
 *   a. kind "xval"                                  -> arm "none" (change nothing)
 *   b. env APEX_ROUTE_AB === "0"                    -> arm "off" (change nothing)
 *   c. caller or agent definition names a model     -> arm "explicit" (change nothing)
 *      (a named provider also counts: a new model id under a caller's provider can be a wrong pair)
 *   d2. parent provider is "foundry-gpt" (GPT main session): the same random split as e, f and g, with the Claude
 *      models of the table (model_haiku, model_sonnet, model_opus) and provider "foundry". Arms:
 *      scout: "gptmain-scout-haiku" (r < scout_haiku), "gptmain-scout-sonnet" (r' < scout_sonnet), else
 *      "gptmain-scout-inherit". Thinking of a scout arm: "medium" unless the caller set it.
 *      worker, task names a test command: r < worker_sonnet_test -> "gptmain-worker-sonnet-test" (thinking unchanged).
 *      worker or reviewer (each parent model, not only fable): r' < gpt_heavy_opus (0.5) -> "gptmain-<agent>-opus",
 *      else "gptmain-<agent>-inherit". All other agents: "gptmain-inherit".
 *      An inherit arm keeps the GPT model, provider and thinking of the parent. gpt_heavy_opus is its own key: rule g
 *      uses heavy_opus. The scout and test shares are shared with e and f. Why new arm names: "inherit" under a GPT
 *      parent is a GPT model, so the data of the two parents stays apart.
 *   d. parent provider is not "foundry"             -> arm "inherit-other" (change nothing)
 *   e. agent "scout": r < scout_haiku (0.34) -> "scout-haiku" (haiku; thinking "medium" unless the caller set it).
 *      Else r' = (r - scout_haiku) / (1 - scout_haiku): r' < scout_sonnet (0.5) -> "scout-sonnet" (sonnet; thinking
 *      "medium" unless the caller set it), else "scout-inherit". Shares: haiku 0.34, sonnet 0.33, inherit 0.33.
 *      scout_haiku 1 gives only haiku; scout_haiku 0 gives r' = r (no division by zero: r >= scout_haiku there).
 *      Measured: pi accepts each thinking level for haiku-5-5, also "off".
 *   f. agent "worker", task names a test command (eligible): r < 0.5 -> "worker-sonnet-test" (sonnet;
 *      thinking unchanged)
 *   g. agent "worker" or "reviewer", parent model id contains "fable": r' < 0.5 -> "<agent>-opus" (opus;
 *      thinking unchanged), else "<agent>-inherit"
 *   h. all other cases                              -> arm "inherit"
 *
 * Random split for e, and for f and g (one number, exact probabilities): with r uniform on [0,1),
 *   an eligible worker takes rule f when r < 0.5. Else r' = (r - 0.5) / 0.5, which is uniform on [0,1)
 *   given r >= 0.5, and rule g uses r'. A worker that is not eligible uses r' = r.
 *   So P(f) = 0.5 and P(g-opus | not f) = 0.5 exactly (up to float rounding at the edge).
 *
 * D8: any exception gives the old behaviour (caller ?? definition ?? parent) with arm "error".
 *
 * Thinking arm (pickThinkArm, after the model arm; a second, independent random number r2):
 *   agent "worker", kind "pi", the caller set no thinking, the thinking after the model arm is high, xhigh or max,
 *   and APEX_ROUTE_AB is not "0": r2 < 0.5 -> thinking "medium", arm "think-medium"; else arm "think-keep".
 *   All other spawns: arm "none" (thinking unchanged). An exception gives arm "error" (thinking unchanged).
 *   Measured: opus workers at medium and high had the same success (0.40, 0.42) at half the cost for each success.
 *
 * Turn arm (pickTurnArm, a third, independent random number r3): agent "worker", kind "pi", APEX_ROUTE_AB not "0":
 *   r3 < worker_turn_steer (0.5) -> arm "turn-steer": the child gets APEX_AGENT_TURN_STEER=60 and steers itself once at
 *   turn 60 (apex-agents.ts turnSteer). Else arm "turn-keep". All other spawns: arm "none". An exception gives "error".
 *   Measured on 868 labelled worker jobs: success 0.61 below 20 turns, 0.32 at 60 to 99, 0.18 at 100 or more.
 *
 * Tool arm (pickToolArm, a fourth, independent random number r4): agent "worker", kind "pi", APEX_ROUTE_AB not "0":
 *   r4 < worker_tool_limit (0.5) -> arm "tool-limit": the child gets APEX_TOOL_LIMIT=8000 (apex-toollimit.ts cuts a
 *   longer bash result to head, tail and a file path). Else arm "tool-keep". All other spawns: arm "none". An
 *   exception gives "error". Measured in 14 days: results of 8,000 characters or more are 54 % of the characters.
 *
 * Notes arm (pickNotesArm, a fifth, independent random number r5, drawn after the tool arm): agent "worker", kind "pi",
 *   a repo value, 1 or more active notes of that repo (lib/notes.ts), APEX_ROUTE_AB not "0": r5 < worker_notes (0.5) ->
 *   arm "notes-on": the notes go into the system prompt of the child. Else arm "notes-off". All other spawns, and
 *   each failure: arm "none" (system prompt without notes).
 *
 * Route table (data): the model ids and the probabilities come from a RouteTable. The built-in constants below are
 * the defaults (DEFAULT_ROUTE_TABLE, equal to `route_arms` in apex_router.model_registry.DEFAULTS). lib/routetable.ts
 * reads `route_arms` from ~/.apex-router/models.json. resolveRouteTable uses the default for each bad or missing field.
 */

export const ROUTE_PROVIDER = "foundry";
/** Provider of the GPT main session (rule d2). */
export const GPT_PROVIDER = "foundry-gpt";
export const MODEL_SONNET = "it-entra-claude-sonnet-5-5";
export const MODEL_OPUS = "it-entra-claude-opus-5-5";
export const MODEL_FABLE = "it-entra-claude-fable-5-2";
export const MODEL_HAIKU = "it-entra-claude-haiku-5-5";

export const P_SCOUT_HAIKU = 0.34;
export const P_SCOUT_SONNET = 0.5;
export const P_WORKER_SONNET_TEST = 0.5; // owner decision 2026-12-17: 0.2 -> 0.5 (the test-command regex matches few briefs)
export const P_OPUS = 0.5;
/** Opus share of a worker or reviewer under a GPT parent (rule d2). Not heavy_opus. */
export const P_GPT_OPUS = 0.5;
export const P_THINK_MEDIUM = 0.5;
export const P_TURN_STEER = 0.5;
/** Turn of the one turn-check steer in the arm "turn-steer" (env APEX_AGENT_TURN_STEER of the child). */
export const TURN_STEER_AT = 60;
export const P_TOOL_LIMIT = 0.5;
/** APEX_TOOL_LIMIT of a child in the arm "tool-limit" (lib/toollimit.ts). */
export const TOOL_LIMIT_AT = 8000;
export const P_NOTES = 0.5;

/** Model ids and probabilities of the A/B test. Keys are equal to `route_arms` in model_registry.DEFAULTS. */
export type RouteTable = {
	model_sonnet: string;
	model_opus: string;
	model_fable: string;
	model_haiku: string;
	scout_haiku: number;
	scout_sonnet: number;
	worker_sonnet_test: number;
	heavy_opus: number;
	gpt_heavy_opus: number;
	worker_think_medium: number;
	worker_turn_steer: number;
	worker_tool_limit: number;
	worker_notes: number;
};

export const DEFAULT_ROUTE_TABLE: Readonly<RouteTable> = Object.freeze({
	model_sonnet: MODEL_SONNET,
	model_opus: MODEL_OPUS,
	model_fable: MODEL_FABLE,
	model_haiku: MODEL_HAIKU,
	scout_haiku: P_SCOUT_HAIKU,
	scout_sonnet: P_SCOUT_SONNET,
	worker_sonnet_test: P_WORKER_SONNET_TEST,
	heavy_opus: P_OPUS,
	gpt_heavy_opus: P_GPT_OPUS,
	worker_think_medium: P_THINK_MEDIUM,
	worker_turn_steer: P_TURN_STEER,
	worker_tool_limit: P_TOOL_LIMIT,
	worker_notes: P_NOTES,
});

const TABLE_MODELS = ["model_sonnet", "model_opus", "model_fable", "model_haiku"] as const;
const TABLE_PROBS = ["scout_haiku", "scout_sonnet", "worker_sonnet_test", "heavy_opus", "gpt_heavy_opus", "worker_think_medium", "worker_turn_steer", "worker_tool_limit", "worker_notes"] as const;

/** A complete, valid table from any value. A probability is a finite number from 0 to 1; a model id is a non-empty
 *  string. Each bad or missing field gets the built-in value. Never throws. */
export function resolveRouteTable(raw: unknown): RouteTable {
	const out: RouteTable = { ...DEFAULT_ROUTE_TABLE };
	try {
		if (raw === null || typeof raw !== "object" || Array.isArray(raw)) return out;
		const o = raw as Record<string, unknown>;
		for (const k of TABLE_MODELS) {
			const v = o[k];
			if (typeof v === "string" && v.trim() !== "") out[k] = v;
		}
		for (const k of TABLE_PROBS) {
			const v = o[k];
			if (typeof v === "number" && Number.isFinite(v) && v >= 0 && v <= 1) out[k] = v;
		}
		return out;
	} catch {
		return { ...DEFAULT_ROUTE_TABLE };
	}
}

/** Thinking levels that take part in the thinking arm. */
export const THINK_ARM_LEVELS = new Set(["high", "xhigh", "max"]);

/** Test commands (D4). Case-insensitive, word boundaries on both ends. */
export const TEST_CMD_RE =
	/\b(?:pytest|rspec|jest|vitest|npm\s+test|npm\s+run\s+test|node\s+--test|go\s+test|cargo\s+test|make\s+test|bundle\s+exec|unittest|scripts\/test\.sh)\b/i;

/** Thinking levels that sonnet-5-5 and opus-5-5 accept (haiku-5-5 accepts each of them too). */
export const ARM_THINKING = new Set(["off", "minimal", "low", "medium", "high", "xhigh"]);
/** undefined stays undefined (pi default); a level outside ARM_THINKING (for example "max") becomes "high". */
export function safeThinking(t: string | undefined): string | undefined {
	return t === undefined || ARM_THINKING.has(t) ? t : "high";
}

export function namesTestCommand(task: string): boolean {
	return TEST_CMD_RE.test(task);
}

export type RouteInput = {
	agent: string;
	kind: string;
	callerModel?: string;
	callerProvider?: string;
	callerThinking?: string;
	defModel?: string;
	defProvider?: string;
	defThinking?: string;
	parentModel?: string;
	parentProvider?: string;
	parentThinking?: string;
	task: string;
	/** Uniform random number in [0,1). The caller passes Math.random(). */
	random: number;
	env: Record<string, string | undefined>;
};

export type RouteResult = {
	arm: string;
	model?: string;
	provider?: string;
	thinking?: string;
	eligible: boolean;
};

/** The behaviour before the A/B test: caller ?? definition ?? parent; xval gets no parent model and no thinking. */
export function legacyRoute(i: RouteInput): Pick<RouteResult, "model" | "provider" | "thinking"> {
	const xval = i?.kind === "xval";
	return {
		model: i?.callerModel ?? i?.defModel ?? (xval ? undefined : i?.parentModel),
		provider: i?.callerProvider ?? i?.defProvider ?? (xval ? undefined : i?.parentProvider),
		thinking: xval ? undefined : (i?.callerThinking ?? i?.defThinking ?? i?.parentThinking),
	};
}

/** r' = (r - p) / (1 - p): the rest of a split, uniform on [0,1) for p <= r < 1 (so 1 - p > 0). The clamp keeps r'
 *  below 1 at float rounding: a next share of 1 then always wins (xval jf6n P1: with no clamp, r near 1 gave r' = 1). */
export function restOf(r: number, p: number): number {
	return Math.min((r - p) / (1 - p), 1 - Number.EPSILON / 2);
}

function decide(i: RouteInput, t: RouteTable): RouteResult {
	const base = legacyRoute(i);
	if (i.kind === "xval") return { arm: "none", ...base, eligible: false };
	const r = i.random;
	if (typeof r !== "number" || !(r >= 0 && r < 1)) throw new RangeError(`random must be in [0,1), got ${r}`);
	const eligible = i.agent === "worker" && namesTestCommand(String(i.task ?? ""));
	if (i.env.APEX_ROUTE_AB === "0") return { arm: "off", ...base, eligible };
	if (i.callerModel || i.defModel || i.callerProvider || i.defProvider) return { arm: "explicit", ...base, eligible };
	// A replaced model gets only a level that sonnet-5-5 and opus-5-5 accept: an inherited "max" (fable) becomes "high".
	const to = (arm: string, model: string, thinking = base.thinking): RouteResult => ({ arm, model, provider: ROUTE_PROVIDER, thinking: safeThinking(thinking), eligible });
	if (i.parentProvider === GPT_PROVIDER) return decideGptMain(i, t, r, eligible, base, to);
	if (i.parentProvider !== ROUTE_PROVIDER) return { arm: "inherit-other", ...base, eligible };
	if (i.agent === "scout") {
		if (r < t.scout_haiku) return to("scout-haiku", t.model_haiku, i.callerThinking ?? "medium");
		const rs = restOf(r, t.scout_haiku);
		return rs < t.scout_sonnet ? to("scout-sonnet", t.model_sonnet, i.callerThinking ?? "medium") : { arm: "scout-inherit", ...base, eligible };
	}
	let rg = r;
	if (i.agent === "worker" && eligible) {
		if (r < t.worker_sonnet_test) return to("worker-sonnet-test", t.model_sonnet);
		rg = restOf(r, t.worker_sonnet_test);
	}
	const pm = i.parentModel ?? "";
	if ((i.agent === "worker" || i.agent === "reviewer") && (pm.includes("fable") || pm === t.model_fable)) {
		return rg < t.heavy_opus ? to(`${i.agent}-opus`, t.model_opus) : { arm: `${i.agent}-inherit`, ...base, eligible };
	}
	return { arm: "inherit", ...base, eligible };
}

/** Rule d2 (GPT main session): the split of e, f and g with Claude sub-agent models. An inherit arm keeps the parent. */
function decideGptMain(
	i: RouteInput,
	t: RouteTable,
	r: number,
	eligible: boolean,
	base: Pick<RouteResult, "model" | "provider" | "thinking">,
	to: (arm: string, model: string, thinking?: string) => RouteResult,
): RouteResult {
	if (i.agent === "scout") {
		if (r < t.scout_haiku) return to("gptmain-scout-haiku", t.model_haiku, i.callerThinking ?? "medium");
		const rs = restOf(r, t.scout_haiku);
		return rs < t.scout_sonnet ? to("gptmain-scout-sonnet", t.model_sonnet, i.callerThinking ?? "medium") : { arm: "gptmain-scout-inherit", ...base, eligible };
	}
	if (i.agent !== "worker" && i.agent !== "reviewer") return { arm: "gptmain-inherit", ...base, eligible };
	let rg = r;
	if (i.agent === "worker" && eligible) {
		if (r < t.worker_sonnet_test) return to("gptmain-worker-sonnet-test", t.model_sonnet);
		rg = restOf(r, t.worker_sonnet_test);
	}
	return rg < t.gpt_heavy_opus ? to(`gptmain-${i.agent}-opus`, t.model_opus) : { arm: `gptmain-${i.agent}-inherit`, ...base, eligible };
}

/** Pick the route arm. Never throws (D8). `table` defaults to DEFAULT_ROUTE_TABLE; bad fields get the default. */
export function pickRouteArm(input: RouteInput, table?: Partial<RouteTable> | null): RouteResult {
	try {
		return decide(input, table == null ? DEFAULT_ROUTE_TABLE : resolveRouteTable(table));
	} catch {
		try {
			return { arm: "error", ...legacyRoute(input), eligible: false };
		} catch {
			return { arm: "error", eligible: false };
		}
	}
}

export type ThinkInput = {
	agent: string;
	kind: string;
	callerThinking?: string;
	/** The thinking after the model arm (RouteResult.thinking). */
	thinking?: string;
	/** Uniform random number in [0,1), independent of RouteInput.random. The caller passes Math.random(). */
	random: number;
	env: Record<string, string | undefined>;
};

export type ThinkResult = { arm: string; thinking?: string };

function decideThink(i: ThinkInput, t: RouteTable): ThinkResult {
	const keep = { thinking: i.thinking };
	if (i.kind !== "pi" || i.agent !== "worker") return { arm: "none", ...keep };
	if (i.env.APEX_ROUTE_AB === "0") return { arm: "none", ...keep };
	if (i.callerThinking !== undefined && i.callerThinking !== "") return { arm: "none", ...keep };
	if (i.thinking === undefined || !THINK_ARM_LEVELS.has(i.thinking)) return { arm: "none", ...keep };
	const r = i.random;
	if (typeof r !== "number" || !(r >= 0 && r < 1)) throw new RangeError(`random must be in [0,1), got ${r}`);
	return r < t.worker_think_medium ? { arm: "think-medium", thinking: "medium" } : { arm: "think-keep", ...keep };
}

/** Pick the thinking arm. Never throws: an exception gives arm "error" and the thinking unchanged. */
export function pickThinkArm(input: ThinkInput, table?: Partial<RouteTable> | null): ThinkResult {
	try {
		return decideThink(input, table == null ? DEFAULT_ROUTE_TABLE : resolveRouteTable(table));
	} catch {
		try {
			return { arm: "error", thinking: input?.thinking };
		} catch {
			return { arm: "error" };
		}
	}
}

/** The thinking arm changed the thinking: agent_spawn then adds one line to its text. */
export function thinkNote(t: ThinkResult): string {
	return t?.arm === "think-medium" ? "think arm think-medium: thinking medium (A/B test; set thinking to override, APEX_ROUTE_AB=0 to stop)" : "";
}

export type TurnInput = {
	agent: string;
	kind: string;
	/** Uniform random number in [0,1), independent of the route and thinking numbers. The caller passes Math.random(). */
	random: number;
	env: Record<string, string | undefined>;
};

/** turnSteer: the turn of the one steer (TURN_STEER_AT) in the arm "turn-steer", else undefined. */
export type TurnResult = { arm: string; turnSteer?: number };

function decideTurn(i: TurnInput, t: RouteTable): TurnResult {
	if (i.kind !== "pi" || i.agent !== "worker") return { arm: "none" };
	if (i.env.APEX_ROUTE_AB === "0") return { arm: "none" };
	const r = i.random;
	if (typeof r !== "number" || !(r >= 0 && r < 1)) throw new RangeError(`random must be in [0,1), got ${r}`);
	return r < t.worker_turn_steer ? { arm: "turn-steer", turnSteer: TURN_STEER_AT } : { arm: "turn-keep" };
}

/** Pick the turn arm. Never throws: an exception gives arm "error" (no steer). */
export function pickTurnArm(input: TurnInput, table?: Partial<RouteTable> | null): TurnResult {
	try {
		return decideTurn(input, table == null ? DEFAULT_ROUTE_TABLE : resolveRouteTable(table));
	} catch {
		return { arm: "error" };
	}
}

/** The turn arm gives the child a turn check: agent_spawn then adds one line to its text. */
export function turnNote(t: TurnResult): string {
	return t?.arm === "turn-steer" ? `turn arm turn-steer: one check message at turn ${t.turnSteer ?? TURN_STEER_AT} (A/B test; APEX_ROUTE_AB=0 to stop)` : "";
}

export type ToolInput = {
	agent: string;
	kind: string;
	/** Uniform random number in [0,1), independent of the route, thinking and turn numbers. The caller passes Math.random(). */
	random: number;
	env: Record<string, string | undefined>;
};

/** toolLimit: APEX_TOOL_LIMIT of the child (TOOL_LIMIT_AT) in the arm "tool-limit", else undefined. */
export type ToolResult = { arm: string; toolLimit?: number };

function decideTool(i: ToolInput, t: RouteTable): ToolResult {
	if (i.kind !== "pi" || i.agent !== "worker") return { arm: "none" };
	if (i.env.APEX_ROUTE_AB === "0") return { arm: "none" };
	const r = i.random;
	if (typeof r !== "number" || !(r >= 0 && r < 1)) throw new RangeError(`random must be in [0,1), got ${r}`);
	return r < t.worker_tool_limit ? { arm: "tool-limit", toolLimit: TOOL_LIMIT_AT } : { arm: "tool-keep" };
}

/** Pick the tool arm. Never throws: an exception gives arm "error" (no limit). */
export function pickToolArm(input: ToolInput, table?: Partial<RouteTable> | null): ToolResult {
	try {
		return decideTool(input, table == null ? DEFAULT_ROUTE_TABLE : resolveRouteTable(table));
	} catch {
		return { arm: "error" };
	}
}

/** The tool arm limits the bash results of the child: agent_spawn then adds one line to its text. */
export function toolNote(t: ToolResult): string {
	return t?.arm === "tool-limit" ? `tool arm tool-limit: bash results above ${t.toolLimit ?? TOOL_LIMIT_AT} characters are cut to head, tail and a file path (A/B test; APEX_ROUTE_AB=0 to stop)` : "";
}

export type NotesInput = {
	agent: string;
	kind: string;
	/** git common dir of the cwd (meta.json `repo`); undefined when the cwd is not in a git repo. */
	repo?: string;
	/** Count of active notes of the repo (lib/notes.ts readActiveNotes). */
	notes: number;
	/** Uniform random number in [0,1), independent of the route, thinking, turn and tool numbers. */
	random: number;
	env: Record<string, string | undefined>;
};

/** n: count of note lines given to the child (0 for "notes-off" and "none"). */
export type NotesResult = { arm: "notes-on" | "notes-off" | "none"; n: number };

function decideNotes(i: NotesInput, t: RouteTable): NotesResult {
	if (i.kind !== "pi" || i.agent !== "worker") return { arm: "none", n: 0 };
	if (i.env.APEX_ROUTE_AB === "0") return { arm: "none", n: 0 };
	if (typeof i.repo !== "string" || i.repo === "") return { arm: "none", n: 0 };
	const n = i.notes;
	if (typeof n !== "number" || !Number.isInteger(n) || n < 1) return { arm: "none", n: 0 };
	const r = i.random;
	if (typeof r !== "number" || !(r >= 0 && r < 1)) throw new RangeError(`random must be in [0,1), got ${r}`);
	return r < t.worker_notes ? { arm: "notes-on", n } : { arm: "notes-off", n: 0 };
}

/** Pick the notes arm. Never throws: an exception gives arm "none" (no notes). */
export function pickNotesArm(input: NotesInput, table?: Partial<RouteTable> | null): NotesResult {
	try {
		return decideNotes(input, table == null ? DEFAULT_ROUTE_TABLE : resolveRouteTable(table));
	} catch {
		return { arm: "none", n: 0 };
	}
}

/** The notes arm gives the child the repo notes: agent_spawn then adds one line to its text (the count only). */
export function notesNote(t: NotesResult): string {
	return t?.arm === "notes-on" ? `notes arm notes-on: ${t.n} repo note(s) in the system prompt (A/B test; APEX_ROUTE_AB=0 to stop)` : "";
}

/** The model changed against the old behaviour: agent_spawn then adds one line to its text (D7). */
export function routeNote(r: RouteResult, legacyModel: string | undefined): string {
	if (r.model === undefined || r.model === legacyModel) return "";
	return `route arm ${r.arm}: model ${r.model} (A/B test; set model to override, APEX_ROUTE_AB=0 to stop)`;
}
