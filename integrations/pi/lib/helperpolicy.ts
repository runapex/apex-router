/** Opt-in task-tier routes from models.json helper_routes.
 * Weights are provisional exploration weights, not evidence of efficiency.
 * No random draws: use the route draw and keep all later experiment draws unchanged.
 */
import { closeSync, openSync, readSync } from "node:fs";
import { ARM_THINKING, namesTestCommand, safeThinking, type RouteInput, type RouteResult } from "./routearm.ts";
import { registryPath } from "./routetable.ts";

export const HELPER_TIERS = ["scout", "worker_test", "worker", "reviewer"] as const;
export type HelperTier = typeof HELPER_TIERS[number];
export type HelperCandidate = {
	provider: "foundry" | "foundry-gpt";
	model: string;
	thinking?: string;
	weight: number;
};
export type HelperRoutes = Partial<Record<HelperTier, HelperCandidate[]>>;
export type HelperRouteSelection = {
	tier: HelperTier;
	eligibleCandidates: HelperCandidate[];
	/** Probability of this candidate slot, before the independent thinking arm. */
	selectedProbability: number;
	selectedIndex: number;
	selected: RouteResult;
	policy: HelperRoutes;
};
export type HelperRouteObserver = (selection: HelperRouteSelection) => void;
export const MAX_HELPER_CANDIDATES = 32;
export const MAX_HELPER_MODEL_CHARS = 256;
export const MAX_HELPER_CONFIG_BYTES = 1024 * 1024;
export const MAX_HELPER_TASK_CHARS = 1024 * 1024;

function object(raw: unknown): raw is Record<string, unknown> {
	return raw !== null && typeof raw === "object" && !Array.isArray(raw);
}

/** Reject an oversized tier. Skip invalid candidates without adding defaults. Never throw. */
export function resolveHelperRoutes(raw: unknown): HelperRoutes {
	try {
		if (!object(raw)) return {};
		const out: HelperRoutes = {};
		for (const tier of HELPER_TIERS) {
			const list = raw[tier];
			if (!Array.isArray(list) || list.length > MAX_HELPER_CANDIDATES) continue;
			const candidates: HelperCandidate[] = [];
			for (const c of list) {
				if (!object(c) || (c.provider !== "foundry" && c.provider !== "foundry-gpt")) continue;
				if (typeof c.model !== "string" || c.model.length > MAX_HELPER_MODEL_CHARS || !/^[a-zA-Z0-9][a-zA-Z0-9._:-]*$/.test(c.model)) continue;
				if (c.thinking !== undefined && (typeof c.thinking !== "string" || !ARM_THINKING.has(c.thinking))) continue;
				if (typeof c.weight !== "number" || !Number.isFinite(c.weight) || c.weight <= 0) continue;
				candidates.push({ provider: c.provider, model: c.model, weight: c.weight, ...(c.thinking !== undefined ? { thinking: c.thinking } : {}) });
			}
			if (candidates.length) out[tier] = candidates;
		}
		return out;
	} catch {
		return {};
	}
}

/** Read at most the size limit plus one byte, including when a file grows during the read. */
function readBounded(path: string): string {
	const fd = openSync(path, "r");
	try {
		const buf = Buffer.alloc(MAX_HELPER_CONFIG_BYTES + 1);
		let n = 0;
		while (n < buf.length) {
			const got = readSync(fd, buf, n, buf.length - n, null);
			if (!got) break;
			n += got;
		}
		if (n > MAX_HELPER_CONFIG_BYTES) throw new RangeError("helper configuration exceeds size limit");
		return buf.toString("utf8", 0, n);
	} finally {
		closeSync(fd);
	}
}

/** Missing, malformed or oversized configuration keeps legacy routing. `read` is a test seam. */
export function loadHelperRoutes(path = registryPath(), read: (path: string) => string = readBounded): HelperRoutes {
	try {
		const text = read(path);
		if (Buffer.byteLength(text, "utf8") > MAX_HELPER_CONFIG_BYTES) return {};
		const reg: unknown = JSON.parse(text);
		return object(reg) ? resolveHelperRoutes(reg.helper_routes) : {};
	} catch {
		return {};
	}
}

/** Return undefined to run the legacy route policy. Availability means registry presence, not a live probe. */
export function pickHelperRoute(
	i: RouteInput,
	routes: HelperRoutes,
	find: (provider: string, model: string) => unknown,
	observe?: HelperRouteObserver,
): RouteResult | undefined {
	try {
		if (i.kind !== "pi" || i.env.APEX_ROUTE_AB === "0") return undefined;
		if (i.callerModel !== undefined || i.callerProvider !== undefined || i.defModel !== undefined || i.defProvider !== undefined) return undefined;
		if (i.parentProvider !== "foundry" && i.parentProvider !== "foundry-gpt") return undefined;
		if (typeof i.task !== "string" || i.task.length > MAX_HELPER_TASK_CHARS) return undefined;
		if (typeof i.random !== "number" || !(i.random >= 0 && i.random < 1)) return undefined;
		if (i.agent !== "scout" && i.agent !== "worker" && i.agent !== "reviewer") return undefined;
		const eligible = i.agent === "worker" && namesTestCommand(i.task);
		const tier = eligible ? "worker_test" : i.agent;
		if (!HELPER_TIERS.includes(tier as HelperTier)) return undefined;
		const policy = resolveHelperRoutes(routes);
		const candidates = policy[tier as HelperTier]?.filter(c => {
			try { return Boolean(find(c.provider, c.model)); } catch { return false; }
		});
		if (!candidates?.length) return undefined;
		// Scale first to avoid overflow when finite weights have a sum above Number.MAX_VALUE.
		const max = Math.max(...candidates.map(c => c.weight));
		const weights = candidates.map(c => c.weight / max);
		const total = weights.reduce((a, b) => a + b, 0);
		const target = i.random * total;
		let sum = 0;
		let selected = candidates[candidates.length - 1];
		for (let k = 0; k < candidates.length; k++) {
			sum += weights[k];
			if (target < sum) { selected = candidates[k]; break; }
		}
		const result = {
			arm: `helper-${tier.replace("_", "-")}-${selected.provider}-${selected.model}`,
			model: selected.model, provider: selected.provider,
			thinking: safeThinking(i.callerThinking ?? i.defThinking ?? selected.thinking ?? i.parentThinking), eligible,
		};
		try {
			observe?.({
				tier: tier as HelperTier,
				eligibleCandidates: candidates.map(c => ({ ...c })),
				selectedProbability: weights[candidates.indexOf(selected)] / total,
				selectedIndex: candidates.indexOf(selected),
				selected: { ...result },
				policy,
			});
		} catch {
			// Observation never changes selection or the caller's returned route.
		}
		return result;
	} catch {
		return undefined;
	}
}
