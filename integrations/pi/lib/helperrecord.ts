/** Bounded, task-free audit records for selected helper routes. */
import { createHash } from "node:crypto";
import { open, rename, unlink, type FileHandle } from "node:fs/promises";
import { join } from "node:path";

import { HELPER_TIERS, type HelperCandidate, type HelperRoutes, type HelperTier } from "./helperpolicy.ts";

export const HELPER_ROUTE_RECORD_FILE = "helper-route.json";
export const HELPER_ROUTE_RECORD_SCHEMA = "apex.helper-route.v1";
export const MAX_HELPER_ROUTE_RECORD_BYTES = 16 * 1024;

export type HelperRouteRecord = {
	schema: typeof HELPER_ROUTE_RECORD_SCHEMA;
	policy_sha256: string;
	code_sha256: string;
	tier: HelperTier;
	eligible_candidates: HelperCandidate[];
	/** Candidate-slot probability, not the joint probability of later experiment arms. */
	selected_probability: number;
	selected_index: number;
	policy_selected: { model?: string; provider?: string; thinking?: string };
	selected: { model?: string; provider?: string; thinking?: string };
};

function copyCandidate(c: HelperCandidate): HelperCandidate {
	return { provider: c.provider, model: c.model, weight: c.weight, ...(c.thinking === undefined ? {} : { thinking: c.thinking }) };
}

/** Hash the normalized policy with tier and candidate order intact because both affect selection. */
export function helperPolicyDigest(routes: HelperRoutes): string {
	const canonical = HELPER_TIERS.map(tier => [tier,
		(routes[tier] ?? []).map(copyCandidate),
	]);
	return createHash("sha256").update(JSON.stringify(canonical)).digest("hex");
}

/** Make a record without task text, credentials, random input, or other sensitive job data. */
export function makeHelperRouteRecord(input: Omit<HelperRouteRecord, "schema">): HelperRouteRecord | undefined {
	try {
		const record: HelperRouteRecord = {
			schema: HELPER_ROUTE_RECORD_SCHEMA,
			policy_sha256: input.policy_sha256,
			code_sha256: input.code_sha256,
			tier: input.tier,
			eligible_candidates: input.eligible_candidates.map(copyCandidate),
			selected_probability: input.selected_probability,
			selected_index: input.selected_index,
			policy_selected: { model: input.policy_selected.model, provider: input.policy_selected.provider, thinking: input.policy_selected.thinking },
			selected: { model: input.selected.model, provider: input.selected.provider, thinking: input.selected.thinking },
		};
		return Buffer.byteLength(JSON.stringify(record), "utf8") <= MAX_HELPER_ROUTE_RECORD_BYTES ? record : undefined;
	} catch {
		return undefined;
	}
}

let writeSequence = 0;

/** Write only into an existing job folder. Failure never changes job routing or spawning. */
export async function writeHelperRouteRecord(root: string, id: string, record: HelperRouteRecord): Promise<boolean> {
	let temporary: string | undefined;
	let handle: FileHandle | undefined;
	try {
		if (!/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(id)) return false;
		const text = JSON.stringify(record);
		if (Buffer.byteLength(text, "utf8") > MAX_HELPER_ROUTE_RECORD_BYTES) return false;
		const target = join(root, id, HELPER_ROUTE_RECORD_FILE);
		temporary = `${target}.${process.pid}.${writeSequence++}.tmp`;
		handle = await open(temporary, "wx", 0o600);
		await handle.writeFile(text, "utf8");
		await handle.close();
		await rename(temporary, target);
		return true;
	} catch {
		return false;
	} finally {
		if (handle) {
			await handle.close().catch(() => {});
			await unlink(temporary!).catch(() => {});
		}
	}
}
