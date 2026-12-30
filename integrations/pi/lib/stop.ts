/** Owner STOP state. Only the input hook can change this state. */
import { mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { randomUUID } from "node:crypto";

export const STOP_ENTRY = "apex-owner-stop";
export const STOP_REASON = "Owner STOP active: wait for a new owner message.";
export const STOP_JOB_RULE = "Jobs started before the owner STOP keep running. Report these jobs. Do not start new jobs while STOP is active.";
export const STOP_SECTION = `### STOP active\n${STOP_REASON}\n${STOP_JOB_RULE}`;
export type StopState = { v: 1; sessionId: string; stopped: boolean; updatedAt: number };
export type StopEntryLike = { type?: string; customType?: string; data?: unknown; details?: unknown; message?: { role?: string; toolName?: string; details?: unknown; customType?: string } };

export function isOwnerStop(text: string): boolean {
	const command = text.toLowerCase().replace(/\p{P}+/gu, " ").trim().replace(/\s+/g, " ");
	return /^(?:stop|halt|pause|stop now)$/.test(command);
}

export function stopPath(sessionId: string): string {
	if (!sessionId) throw new Error("Owner STOP: session id is missing.");
	return join(homedir(), ".apex-router", "stop", `${encodeURIComponent(sessionId)}.json`);
}

export function parseStopState(data: unknown, sessionId?: string): StopState | undefined {
	if (!data || typeof data !== "object") return;
	const s = data as StopState;
	if (s.v !== 1 || typeof s.sessionId !== "string" || !s.sessionId || (sessionId !== undefined && s.sessionId !== sessionId)
		|| typeof s.stopped !== "boolean" || !Number.isSafeInteger(s.updatedAt) || s.updatedAt < 0) return;
	return { v: 1, sessionId: s.sessionId, stopped: s.stopped, updatedAt: s.updatedAt };
}

/** Read both records. Use the newest state. Fail closed on a damaged record or an I/O error. */
export function restoreStopState(sessionId: string, entries: readonly StopEntryLike[]): StopState {
	let state: StopState = { v: 1, sessionId, stopped: false, updatedAt: 0 };
	let damaged = false;
	let damagedEntryAt = -1;
	const take = (next: StopState) => {
		if (next.updatedAt > state.updatedAt) state = next;
		else if (next.updatedAt === state.updatedAt && next.stopped) state = next;
	};
	for (const e of entries) {
		if (e.type !== "custom" || e.customType !== STOP_ENTRY) continue;
		// A fork has a new session id. Its copied STOP records belong to the old session.
		if ((e.data as { sessionId?: unknown } | undefined)?.sessionId !== sessionId) continue;
		const next = parseStopState(e.data, sessionId);
		if (next) take(next);
		else {
			const at = (e.data as { updatedAt?: unknown } | undefined)?.updatedAt;
			damagedEntryAt = Math.max(damagedEntryAt, typeof at === "number" && Number.isSafeInteger(at) && at >= 0 ? at : 0);
		}
	}
	try {
		const next = parseStopState(JSON.parse(readFileSync(stopPath(sessionId), "utf8")), sessionId);
		if (next) take(next);
		else damaged = true;
	} catch (error) {
		if ((error as NodeJS.ErrnoException).code !== "ENOENT") damaged = true;
	}
	return damaged || damagedEntryAt >= state.updatedAt ? { ...state, stopped: true } : state;
}

/** Replace the file atomically. The new file has mode 0600, including replacement of an older file. */
export function writeStopState(state: StopState): void {
	const path = stopPath(state.sessionId);
	mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
	const temp = `${path}.${randomUUID()}.tmp`;
	try {
		writeFileSync(temp, `${JSON.stringify(state)}\n`, { mode: 0o600, flag: "wx" });
		renameSync(temp, path);
	} finally {
		try { unlinkSync(temp); } catch { /* rename removed the temporary file */ }
	}
}

/** Rebuild known jobs from raw entries, including entries hidden by compaction. Do not call or cancel jobs. */
export function knownRunningJobs(entries: readonly StopEntryLike[]): string[] {
	const jobs = new Set<string>();
	for (const e of entries) {
		const m = e.message;
		const doneNotice = e.type === "custom_message" && e.customType === "apex-agent-done";
		const d = (doneNotice ? e.details : m?.details) as { id?: unknown; ids?: unknown; state?: unknown } | undefined;
		if (m?.role === "toolResult" && m.toolName === "agent_spawn" && typeof d?.id === "string") jobs.add(d.id);
		if (doneNotice || (m?.role === "toolResult" && typeof d?.state === "string" && d.state !== "running" && d.state !== "queued")) {
			if (typeof d?.id === "string") jobs.delete(d.id);
			if (Array.isArray(d?.ids)) for (const id of d.ids) if (typeof id === "string") jobs.delete(id);
		}
	}
	return [...jobs];
}
