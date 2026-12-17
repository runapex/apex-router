/**
 * routearm — randomised model-route arm (A/B test) for agent_spawn. Pure: no I/O, no clock, no Math.random.
 *
 * Owner-approved A/B test. Price ratio classes (input, write, output): sonnet 1, opus 2, fable 4.
 * Cache read: sonnet 1, opus 2, fable 2.
 *
 * Rule order (first match wins):
 *   a. kind "xval"                                  -> arm "none" (change nothing)
 *   b. env APEX_ROUTE_AB === "0"                    -> arm "off" (change nothing)
 *   c. caller or agent definition names a model     -> arm "explicit" (change nothing)
 *      (a named provider also counts: a new model id under a caller's provider can be a wrong pair)
 *   d. parent provider is not "foundry"             -> arm "inherit-other" (change nothing)
 *   e. agent "scout": r < 0.5 -> "scout-sonnet" (sonnet; thinking "medium" unless the caller set it),
 *      else "scout-inherit"
 *   f. agent "worker", task names a test command (eligible): r < 0.5 -> "worker-sonnet-test" (sonnet;
 *      thinking unchanged)
 *   g. agent "worker" or "reviewer", parent model id contains "fable": r' < 0.5 -> "<agent>-opus" (opus;
 *      thinking unchanged), else "<agent>-inherit"
 *   h. all other cases                              -> arm "inherit"
 *
 * Random split for f and g (one number, exact probabilities): with r uniform on [0,1),
 *   an eligible worker takes rule f when r < 0.5. Else r' = (r - 0.5) / 0.5, which is uniform on [0,1)
 *   given r >= 0.5, and rule g uses r'. A worker that is not eligible uses r' = r.
 *   So P(f) = 0.5 and P(g-opus | not f) = 0.5 exactly (up to float rounding at the edge).
 *
 * D8: any exception gives the old behaviour (caller ?? definition ?? parent) with arm "error".
 */

export const ROUTE_PROVIDER = "foundry";
export const MODEL_SONNET = "it-entra-claude-sonnet-5-5";
export const MODEL_OPUS = "it-entra-claude-opus-5-5";
export const MODEL_FABLE = "it-entra-claude-fable-5-2";

export const P_SCOUT_SONNET = 0.5;
export const P_WORKER_SONNET_TEST = 0.5; // owner decision 2026-12-17: 0.2 -> 0.5 (the test-command regex matches few briefs)
export const P_OPUS = 0.5;

/** Test commands (D4). Case-insensitive, word boundaries on both ends. */
export const TEST_CMD_RE =
	/\b(?:pytest|rspec|jest|vitest|npm\s+test|npm\s+run\s+test|node\s+--test|go\s+test|cargo\s+test|make\s+test|bundle\s+exec|unittest|scripts\/test\.sh)\b/i;

/** Thinking levels that sonnet-5-5 and opus-5-5 accept. */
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

function decide(i: RouteInput): RouteResult {
	const base = legacyRoute(i);
	if (i.kind === "xval") return { arm: "none", ...base, eligible: false };
	const r = i.random;
	if (typeof r !== "number" || !(r >= 0 && r < 1)) throw new RangeError(`random must be in [0,1), got ${r}`);
	const eligible = i.agent === "worker" && namesTestCommand(String(i.task ?? ""));
	if (i.env.APEX_ROUTE_AB === "0") return { arm: "off", ...base, eligible };
	if (i.callerModel || i.defModel || i.callerProvider || i.defProvider) return { arm: "explicit", ...base, eligible };
	if (i.parentProvider !== ROUTE_PROVIDER) return { arm: "inherit-other", ...base, eligible };
	// A replaced model gets only a level that sonnet-5-5 and opus-5-5 accept: an inherited "max" (fable) becomes "high".
	const to = (arm: string, model: string, thinking = base.thinking): RouteResult => ({ arm, model, provider: ROUTE_PROVIDER, thinking: safeThinking(thinking), eligible });
	if (i.agent === "scout") {
		return r < P_SCOUT_SONNET ? to("scout-sonnet", MODEL_SONNET, i.callerThinking ?? "medium") : { arm: "scout-inherit", ...base, eligible };
	}
	let rg = r;
	if (i.agent === "worker" && eligible) {
		if (r < P_WORKER_SONNET_TEST) return to("worker-sonnet-test", MODEL_SONNET);
		rg = (r - P_WORKER_SONNET_TEST) / (1 - P_WORKER_SONNET_TEST);
	}
	if ((i.agent === "worker" || i.agent === "reviewer") && (i.parentModel ?? "").includes("fable")) {
		return rg < P_OPUS ? to(`${i.agent}-opus`, MODEL_OPUS) : { arm: `${i.agent}-inherit`, ...base, eligible };
	}
	return { arm: "inherit", ...base, eligible };
}

/** Pick the route arm. Never throws (D8). */
export function pickRouteArm(input: RouteInput): RouteResult {
	try {
		return decide(input);
	} catch {
		try {
			return { arm: "error", ...legacyRoute(input), eligible: false };
		} catch {
			return { arm: "error", eligible: false };
		}
	}
}

/** The model changed against the old behaviour: agent_spawn then adds one line to its text (D7). */
export function routeNote(r: RouteResult, legacyModel: string | undefined): string {
	if (r.model === undefined || r.model === legacyModel) return "";
	return `route arm ${r.arm}: model ${r.model} (A/B test; set model to override, APEX_ROUTE_AB=0 to stop)`;
}
