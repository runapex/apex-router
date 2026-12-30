/**
 * D19 read-time cost correction for old GPT pi jobs. TS twin of src/apex_router/gpt_cost.py; keep both in step.
 * Until 2026-12-29 14:45 local (PST, UTC-8) models.json priced every GPT model at 15 / 1.5 / 60 USD per 1M
 * (input / cache read / output). meta.json has fresh input and output but not the cache read tokens:
 *   cache_read = (cost - input * 15e-6 - output * 60e-6) / 1.5e-6
 * The corrected cost uses the D19 estimate price of the model tier. Read-time only: meta.json is never written.
 */
import { readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";

export const D19_CUTOFF_MS = 1798584300000; // 2026-12-29 14:45 PST = 22:45 UTC
const OLD = [15e-6, 1.5e-6, 60e-6] as const;
const NEW: Record<string, readonly [number, number, number]> = {
	sol: [1.25e-6, 0.125e-6, 10e-6],
	astra: [0.6e-6, 0.06e-6, 4.5e-6],
	terra: [0.25e-6, 0.025e-6, 2e-6],
	luna: [0.1e-6, 0.01e-6, 0.5e-6],
};
export type CostFlag = "same" | "d19" | "kept:no_tokens" | "kept:unknown_tier" | "kept:negative_cache" | "kept:no_meta";

const num = (v: unknown): number | undefined => (typeof v === "number" && Number.isFinite(v) ? v : undefined);

export function tierOf(model: unknown): string | undefined {
	return /(?<![a-z])(sol|astra|terra|luna)(?![a-z])/.exec(String(model ?? "").toLowerCase())?.[1];
}
const isGpt = (model: unknown): boolean => String(model ?? "").toLowerCase().includes("gpt");

export function modelOf(meta: any): string | undefined {
	const a = meta?.argv;
	if (Array.isArray(a)) {
		const i = a.indexOf("--model");
		if (i >= 0 && i + 1 < a.length) return String(a[i + 1]);
	}
	return typeof meta?.model === "string" ? meta.model : undefined;
}

/** Corrected cost of one job meta: {cost, flag}. Never throws, never writes. */
export function correctedCost(meta: any): { cost: number | undefined; flag: CostFlag } {
	const u = meta?.usage && typeof meta.usage === "object" ? meta.usage : {};
	const cost = num(u.cost);
	const model = modelOf(meta);
	const ended = num(meta?.ended);
	if (!isGpt(model) || ended === undefined || ended >= D19_CUTOFF_MS) return { cost, flag: "same" };
	const tier = tierOf(model);
	if (!tier) return { cost, flag: "kept:unknown_tier" };
	const inp = num(u.input);
	const out = num(u.output);
	if (cost === undefined || inp === undefined || out === undefined) return { cost, flag: "kept:no_tokens" };
	if (cost === 0 && inp === 0 && out === 0) return { cost, flag: "same" };
	const cache = (cost - inp * OLD[0] - out * OLD[2]) / OLD[1];
	if (cache < -0.5) return { cost, flag: "kept:negative_cache" };
	const [pi, pc, po] = NEW[tier]!;
	return { cost: inp * pi + Math.max(cache, 0) * pc + out * po, flag: "d19" };
}

export function findMeta(id: unknown, homes: string[] = defaultHomes()): any | undefined {
	if (typeof id !== "string" || !/^[A-Za-z0-9_.-]+$/.test(id)) return undefined;
	for (const h of homes) {
		try {
			const m = JSON.parse(readFileSync(join(h, id, "meta.json"), "utf8"));
			if (m && typeof m === "object") return m;
		} catch {
			/* next */
		}
	}
	return undefined;
}
export const defaultHomes = (): string[] => [join(homedir(), ".apex-router", "pi-jobs"), join(homedir(), ".apex-router", "pi-jobs-archive")];

/** Corrected cost_usd of a stored agent_runs row (same rule as gpt_cost.row_cost). */
export function rowCost(row: any, homes?: string[]): { cost: number | undefined; flag: CostFlag } {
	const stored = num(row?.cost_usd);
	if (!isGpt(row?.model)) return { cost: stored, flag: "same" };
	const ts = num(row?.ts);
	if (ts !== undefined && ts >= D19_CUTOFF_MS) return { cost: stored, flag: "same" };
	const meta = findMeta(row?.id, homes);
	if (!meta) return { cost: stored, flag: "kept:no_meta" };
	const old = num(meta.usage?.cost);
	if (stored === undefined || old === undefined || Math.abs(stored - old) > 1e-5) return { cost: stored, flag: "same" };
	return correctedCost(meta);
}
