/**
 * reviewer — pick the model of an xval review: the reviewer family must not be the family of the author. Pure.
 *
 * Owner order: GPT becomes the main model. A GPT review of GPT work is not independent, so a Claude model reviews it.
 * `apex-router xval` runs Codex for a GPT id and pi in a read-only sandbox for an id that contains "claude".
 *
 * Rule (first match wins):
 *   1. The caller names a model                        -> that model.
 *   2. author = the model of the newest worker job in the cwd of the xval, else the parent model.
 *      The author id contains "gpt"                    -> model_opus of the route table (a Claude reviewer).
 *   3. All other cases (Claude author, other, unknown) -> the GPT default of today (definition model, else
 *      XVAL_DEFAULT_MODEL in defaultArgv).
 * Each failure gives the GPT default of today.
 */
import { DEFAULT_ROUTE_TABLE, resolveRouteTable, type RouteTable } from "./routearm.ts";

/** The model of defaultArgv when an xval spawn names none (Codex, GPT). */
export const XVAL_DEFAULT_MODEL = "it-entra-gpt-6-astra";

export type ReviewBackend = "codex" | "pi-claude";
export type AuthorFamily = "gpt" | "claude" | "other" | "none";

export type ReviewerInput = {
	callerModel?: string;
	parentModel?: string;
	/** Model of the newest worker job whose cwd is the cwd of the xval; undefined when there is none. */
	workerModel?: string;
	/** Model of the xval agent definition (the GPT default of today when set). */
	defModel?: string;
	table?: Partial<RouteTable> | null;
};

export type ReviewerResult = {
	/** The model for the spawn; undefined = the defaultArgv default (XVAL_DEFAULT_MODEL). */
	model?: string;
	backend: ReviewBackend;
	author_family: AuthorFamily;
	/** caller | author-gpt | default | error */
	rule: string;
};

const str = (v: unknown): string | undefined => (typeof v === "string" && v.trim() !== "" ? v : undefined);

/** Backend of a model id, the same rule as xval_pi.is_claude: the id contains "claude" (any case). */
export function backendOf(model: string | undefined): ReviewBackend {
	return (model ?? XVAL_DEFAULT_MODEL).toLowerCase().includes("claude") ? "pi-claude" : "codex";
}

export function familyOf(model: string | undefined): AuthorFamily {
	const m = (str(model) ?? "").toLowerCase();
	if (!m) return "none";
	if (m.includes("gpt")) return "gpt";
	if (m.includes("claude")) return "claude";
	return "other";
}

/** The GPT default of today: the definition model, else undefined (defaultArgv uses XVAL_DEFAULT_MODEL). */
function gptDefault(defModel: unknown, family: AuthorFamily, rule: string): ReviewerResult {
	const model = str(defModel);
	return { model, backend: backendOf(model), author_family: family, rule };
}

/** Pick the reviewer model. Never throws. */
export function pickReviewer(i: ReviewerInput): ReviewerResult {
	try {
		const family = familyOf(str(i.workerModel) ?? str(i.parentModel));
		const caller = str(i.callerModel);
		if (caller) return { model: caller, backend: backendOf(caller), author_family: family, rule: "caller" };
		if (family === "gpt") {
			// A bad or missing table field gets the built-in value (resolveRouteTable, the rule of each table reader).
			// It is not a failure: a GPT author then still gets a Claude reviewer (decision after xval 31ii).
			const opus = (i.table == null ? DEFAULT_ROUTE_TABLE : resolveRouteTable(i.table)).model_opus;
			return { model: opus, backend: backendOf(opus), author_family: family, rule: "author-gpt" };
		}
		return gptDefault(i.defModel, family, "default");
	} catch {
		try {
			return gptDefault(i?.defModel, "none", "error");
		} catch {
			return { model: undefined, backend: "codex", author_family: "none", rule: "error" };
		}
	}
}

export type JobLike = { agent?: unknown; kind?: unknown; cwd?: unknown; created?: unknown; argv?: unknown };

/** The --model of the newest worker job (agent "worker", kind "pi") whose cwd is `cwd`; undefined when there is none.
 *  A trailing slash does not count. Never throws. */
export function newestWorkerModel(jobs: readonly JobLike[], cwd: string): string | undefined {
	try {
		const norm = (p: string) => (p.length > 1 ? p.replace(/\/+$/, "") : p);
		const want = norm(cwd);
		let best: JobLike | undefined;
		for (const j of jobs) {
			if (!j || j.agent !== "worker" || (j.kind ?? "pi") !== "pi" || typeof j.cwd !== "string" || norm(j.cwd) !== want) continue;
			if (typeof j.created !== "number") continue;
			if (!best || j.created > (best.created as number)) best = j;
		}
		if (!best || !Array.isArray(best.argv)) return undefined;
		const k = best.argv.indexOf("--model");
		return k >= 0 ? str(best.argv[k + 1]) : undefined;
	} catch {
		return undefined;
	}
}

/** One advice line for the spawn result: only when the reviewer is not the GPT default. Tokens only. */
export function reviewerNote(r: ReviewerResult): string {
	if (r.rule !== "author-gpt") return "";
	return `xval reviewer: ${r.model} (backend ${r.backend}; the author family is ${r.author_family}). Set model to override.`;
}
