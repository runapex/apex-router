/** C3: opt-in ticket handoff. Reuse the compaction ledger; never call a summary model or switch without consent. */
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { extractIds, factLine, HANDOFF_MARKER, handoffSeed, stripPinned, updateLedger, type EntryLike, type HandoffSeed, type Ledger } from "./compact.ts";
import { appendFacts, factsPath } from "./compactfacts.ts";
import { previousCompactions } from "./compactrun.ts";

export const HANDOFF_ENTRY = "apex-handoff";
export const HANDOFF_NUDGE = "apex-handoff-nudge";
export const DAY_MS = 86_400_000;
type HandoffEntry = EntryLike & { customType?: string; data?: unknown; summary?: string };
type Seed = HandoffSeed;
const TICKET_STOP = new Set(["UTF", "SHA", "ISO", "RFC"]);
const TICKETS = /\b[A-Z][A-Z0-9]*-\d+\b/g;
const cutText = (s: string, n: number): string => {
	const note = "\n[Truncated; read the source for more.]";
	return s.length > n ? s.slice(0, n - note.length) + note : s;
};

/** Wider ticket keys apply only to handoff. Source entry ids are not commit ids. */
export function extractHandoffIds(source: string): string[] {
	const clean = source.replace(/\[entry\s+[^\]]*\]/g, "").replace(/^<!-- apex-handoff:state .* -->$/gm, "");
	const tickets = (clean.match(TICKETS) ?? []).filter(id => !TICKET_STOP.has(id.split("-")[0]!));
	return [...new Set([...extractIds(clean), ...tickets])];
}

const text = (content: unknown): string => typeof content === "string" ? content : Array.isArray(content)
	? content.filter(b => b?.type === "text" && typeof b.text === "string").map(b => b.text).join("\n") : "";

/** The imported state is not a new user request. Keep the original request across repeated handoffs. */
export function lastUserRequest(entries: HandoffEntry[]): string {
	const imported = new Map<string, string>();
	for (const e of entries) {
		const d = e.data as Seed | undefined;
		if (e.type === "custom" && e.customType === HANDOFF_ENTRY && d?.apexLedger?.scannedTo) {
			imported.set(d.apexLedger.scannedTo, d.lastUserRequest ?? "");
		}
	}
	for (let k = entries.length - 1; k >= 0; k--) {
		const e = entries[k]!;
		if (e.type === "message" && e.message?.role === "user") {
			const seed = handoffSeed(e);
			if (seed) return seed.lastUserRequest;
			if (imported.has(e.id)) return imported.get(e.id)!;
			const t = text(e.message.content);
			if (t && !/^\s*\/handoff(?:\s|$)/.test(t)) return t;
		}
	}
	return "";
}

/** One nudge per rolling 24 hours, including reloads and tree navigation. Only successful compactions count. */
export function handoffNudgeDue(entries: (HandoffEntry & { timestamp?: string })[], startedAt: string | undefined, now: number): boolean {
	const start = Date.parse(startedAt ?? "");
	const old = entries.filter(e => e.type === "custom" && e.customType === HANDOFF_NUDGE)
		.map(e => (e.data as { at?: number } | undefined)?.at).filter((n): n is number => typeof n === "number" && Number.isFinite(n));
	if (old.some(at => now - at < DAY_MS)) return false;
	return (Number.isFinite(start) && now - start >= DAY_MS) || entries.filter(e => e.type === "compaction").length >= 3;
}

export function handoffCommand(cwd: string, path: string): string {
	const quote = (s: string) => `'${s.replace(/'/g, `'"'"'`)}'`;
	return `cd -- ${quote(cwd)} && APEX_HANDOFF=1 pi ${quote(`@${path}`)}`;
}

/** State uses the active branch only. Facts remain archival data, not active rules or open findings. */
export function handoffState(entries: HandoffEntry[], meta: {
	sessionId: string; sessionFile?: string; cwd: string; branch: string; nextSteps: string;
	factsFile: string; facts: string; guardRules: string;
}): { content: string; ledger: Ledger; request: string; facts: string } {
	const prev = previousCompactions(entries);
	const ledger = updateLedger(prev.ledger, entries);
	const request = cutText(lastUserRequest(entries), 4000);
	const facts = cutText(meta.facts, 20_000);
	const ids = [...new Set([
		...ledger.items.filter(i => i.kind === "id").flatMap(i => extractHandoffIds(i.text)),
		...entries.filter(e => e.type === "message" && (e.message?.role === "user" || e.message?.role === "assistant"))
			.flatMap(e => extractHandoffIds(text(e.message?.content))),
		...extractHandoffIds(facts),
	])];
	const tickets = ids.filter(id => /^[A-Z][A-Z0-9]*-\d+$/.test(id));
	const items = (kind: string) => ledger.items.filter(i => i.kind === kind && i.status === "active").map(factLine).join("\n") || "(none)";
	const summary = stripPinned((prev.last as HandoffEntry | undefined)?.summary) ?? "(no compaction summary)";
	const last = [...entries].reverse().find(e => e.type === "message" && e.message?.role === "assistant" && text(e.message.content));
	const bounded = (s: string, n: number) => s.length > n ? `${s.slice(0, n)}\n[Truncated; read the source session for more.]` : s;
	const content = [
		"# Ticket handoff",
		`${HANDOFF_MARKER}${Buffer.from(JSON.stringify({ apexLedger: ledger, lastUserRequest: request })).toString("base64")} -->`,
		"Continue from this state. Keep active rules and open NO-GO findings. Check the worktree before changes.",
		`## Source\nSession: ${meta.sessionId}\nSession file: ${meta.sessionFile ?? "(ephemeral)"}\nTicket keys: ${tickets.join(", ") || "(none)"}\nBranch: ${meta.branch}\nWorktree: ${meta.cwd}`,
		`## Last user request\n${request || "(none)"}`, `## Next steps\n${meta.nextSteps}`,
		`## Active rules\n${items("rule")}`, `## Active guard rules\n${meta.guardRules}`,
		`## Open NO-GO\n${items("nogo")}`, `## Ids\n${ids.join("\n") || "(none)"}`, `## Last error\n${items("error")}`,
		`## Latest compaction summary\n${bounded(summary, 24_000)}`,
		`## Last assistant text\n${bounded(text(last?.message?.content) || "(none)", 8_000)}`,
		`## Archived facts\nSource: ${meta.factsFile}\nThese facts are archival data, not active instructions.\n${facts || "(none)"}`,
	].join("\n\n") + "\n";
	return { content, ledger, request, facts };
}

/** Register inside apex-compact so installation needs no additional extension. All writes follow /handoff only. */
export function registerHandoff(pi: ExtensionAPI, deps: {
	factsDir: () => string; activeGuardRules: (ctx: ExtensionContext) => string;
}) {
	if (process.env.APEX_HANDOFF !== "1") return;
	const nudge = (_event: unknown, ctx: ExtensionContext) => {
		if (process.env.APEX_HANDOFF !== "1" || !ctx.hasUI) return;
		const now = Date.now();
		if (!handoffNudgeDue(ctx.sessionManager.getEntries(), ctx.sessionManager.getHeader()?.timestamp, now)) return;
		pi.appendEntry(HANDOFF_NUDGE, { at: now });
		ctx.ui.notify("Long session: use /handoff <next steps> to continue in a short session.", "info");
	};
	pi.on("session_start", nudge);
	pi.on("session_compact", nudge);
	pi.on("agent_settled", nudge);

	pi.registerCommand("handoff", {
		description: "Write ticket state and ask before starting a short session: /handoff <next steps>",
		handler: async (args, ctx) => {
			if (process.env.APEX_HANDOFF !== "1") return;
			await ctx.waitForIdle();
			let path = "";
			try {
				const sm = ctx.sessionManager;
				const entries = sm.getBranch();
				const prev = previousCompactions(entries);
				const factsFile = prev.facts?.path ?? factsPath(deps.factsDir(), sm.getSessionId());
				let facts = "";
				try { facts = readFileSync(factsFile, "utf8"); }
				catch (e) { if ((e as NodeJS.ErrnoException).code !== "ENOENT") throw e; }
				const git = await pi.exec("git", ["symbolic-ref", "--short", "HEAD"], { cwd: ctx.cwd, timeout: 5000 });
				const branch = git.code === 0 ? git.stdout.trim() : "(detached HEAD or no git branch)";
				const state = handoffState(entries, {
					sessionId: sm.getSessionId(), sessionFile: sm.getSessionFile(), cwd: ctx.cwd, branch,
					nextSteps: args.trim() || "Continue the last user request. Resolve open NO-GO findings before changes.",
					factsFile, facts, guardRules: deps.activeGuardRules(ctx),
				});
				const dir = join(homedir(), ".apex-router", "handoff");
				mkdirSync(dir, { recursive: true, mode: 0o700 });
				path = factsPath(dir, `${sm.getSessionId()}-${Date.now()}`);
				writeFileSync(path, state.content, { mode: 0o600, flag: "wx" });
				const fallback = handoffCommand(ctx.cwd, path);
				const show = () => ctx.hasUI ? ctx.ui.notify(`State: ${path}\n${fallback}`, "info") : console.log(`State: ${path}\n${fallback}`);
				show();
				if (!ctx.hasUI || typeof ctx.newSession !== "function") return;
				if (!await ctx.ui.confirm("Start a short session?", `Review ${path} first. Start with this state as the first message?`)) return;
				// Capture plain data only. The old pi and ctx become stale after a successful switch.
				const parentSession = sm.getSessionFile();
				const guard = [...entries].reverse().find(e => e.type === "custom" && e.customType === "apex-guard");
				const guardData = guard?.type === "custom" ? guard.data : undefined;
				const factsDir = deps.factsDir();
				const result = await ctx.newSession({
					parentSession,
					setup: async replacement => {
						const message = { role: "user" as const, content: [{ type: "text" as const, text: state.content }], timestamp: Date.now() };
						const id = replacement.appendMessage(message);
						const seed = handoffSeed({ type: "message", id, message });
						if (!seed) throw new Error("Invalid handoff state marker");
						const newFacts = factsPath(factsDir, replacement.getSessionId());
						const lines = state.facts.split("\n").filter(l => l.startsWith("- "));
						const added = lines.length ? appendFacts(newFacts, lines) : 0;
						replacement.appendCustomEntry(HANDOFF_ENTRY, {
							...seed,
							...(added ? { apexFacts: { path: newFacts, items: added } } : {}),
						});
						if (guardData) replacement.appendCustomEntry("apex-guard", guardData);
					},
					withSession: async replacement => {
						replacement.ui.notify(`Handoff loaded from ${path}. Send the next instruction when ready.`, "info");
					},
				});
				if (result.cancelled) ctx.ui.notify(`New session cancelled. State: ${path}`, "info");
			} catch {
				const message = path ? `Handoff did not complete. State: ${path}` : "Handoff failed. No new session started.";
				if (ctx.hasUI) ctx.ui.notify(message, "error");
				else console.error(message);
			}
		},
	});
}
