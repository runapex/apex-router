import { escapeRe, hostValue } from "./hosts.ts";

function remoteRe(host: string): RegExp {
	return new RegExp(String.raw`^(?:ssh:\/\/[^@/]+@|https:\/\/(?:[^@/]+@)?|[^@/]+@)` + escapeRe(host)
		+ String.raw`(?::[0-9]+)?[:/](?:scm\/)?([A-Za-z0-9_.~-]+)\/([A-Za-z0-9_.-]+?)(?:\.git)?\/?$`);
}

export const ARM_ENTRY = "apex-w11-arm";
export const END_ENTRY = "apex-w11-end";
export type Arm = "solo" | "spawn";
export type Assignment = { schema: 1; request: string; pr_key: string; arm: Arm; started: number };

/** A bare PR number uses the Stash origin. Ambiguous requests do not enter the test.
 * The Stash host comes from ~/.apex-router/hosts.json (key stash) or APEX_STASH_URL. No host: no detection. */
export function detectReview(prompt: string, remote = "", host = hostValue("stash")): string | undefined {
	if (!host) return;
	const urlRe = new RegExp("https:\\/\\/" + escapeRe(host)
		+ String.raw`\/projects\/([A-Za-z0-9_.~-]+)\/repos\/([A-Za-z0-9_.-]+)\/pull-requests\/([0-9]+)(?=[/?#\s)]|$)`, "gi");
	const urls = [...prompt.matchAll(urlRe)];
	const keys = new Set(urls.map(m => `${m[1].toUpperCase()}/${m[2]}#${BigInt(m[3])}`));
	if (keys.size) return keys.size === 1 ? [...keys][0] : undefined;
	if (!/\b(review|reviews|reviewing|reviewed|verdict|approve|approval)\b/i.test(prompt)) return;
	const ids = new Set([...prompt.matchAll(/\bPR\s+#?([0-9]+)\b/gi)].map(m => String(BigInt(m[1]))));
	const repo = remoteRe(host).exec(remote.trim());
	if (ids.size === 1 && repo) return `${repo[1].toUpperCase()}/${repo[2]}#${[...ids][0]}`;
}

export function pickArm(r = Math.random()): Arm {
	if (!Number.isFinite(r) || r < 0 || r >= 1) throw new Error("Invalid random draw");
	return r < 0.5 ? "solo" : "spawn";
}

export function armLine(arm: Arm): string {
	return arm === "solo"
		? "W11 arm solo: Use pr-bundle for this review; do not start helpers except the required xval."
		: "W11 arm spawn: Start scouts for pr-bundle parts at once; use their results, then write the verdict.";
}

export function storedAssignment(entries: any[], request: string): Assignment | undefined {
	return entries.find(e => e.type === "custom" && e.customType === ARM_ENTRY && e.data?.request === request)?.data;
}

export function requestMetrics(entries: any[], assignment: Assignment, ended: number) {
	const start = entries.findIndex(e => e.type === "custom" && e.customType === ARM_ENTRY && e.data?.request === assignment.request);
	const slice = entries.slice(start + 1);
	let cost = 0;
	let costKnown = true;
	const children = new Set<string>();
	for (const e of slice) {
		const m = e.message;
		if (m?.role === "assistant" || e.usage || m?.usage) {
			const v = (m?.usage ?? e.usage)?.cost?.total;
			if (typeof v === "number" && Number.isFinite(v) && v >= 0 && Number.isFinite(cost + v)) cost += v;
			else costKnown = false;
		}
		if (m?.role === "toolResult" && m.toolName === "agent_spawn" && typeof m.details?.id === "string") children.add(m.details.id);
	}
	return { ...assignment, ended, wall_ms: Math.max(0, ended - assignment.started), main_cost_usd: costKnown ? cost : null, children: [...children] };
}
