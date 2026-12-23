/**
 * apex-toollimit — limit for long bash results (lib/toollimit.ts). Active only when APEX_TOOL_LIMIT is a whole number
 * N >= 2000. A bash result with more than N text characters becomes: the first 40 % of N, one marker line (total
 * characters, total lines, the file path), and the last 40 % of N. The full text goes to a file (mode 0600):
 * $APEX_AGENT_JOB_DIR/tool-out for a job, else ~/.apex-router/pi-toolout/<session id>. Files older than 14 days are
 * deleted at session start. The error flag, `details` and each result at or below N stay unchanged. A write failure
 * keeps the result. The handler never throws.
 * Log: ~/.apex-router/pi-toollimit/YYYY-MM-DD-<pid>.jsonl (mode 0600, 14 days): time, characters before and after.
 * No text, no path.
 * A child job gets APEX_TOOL_LIMIT only from its tool arm (lib/routearm.ts pickToolArm, lib/agents.ts childEnv).
 */
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

import { appendLog, pruneLogs } from "./lib/hangguard.ts";
import { limitResult, parseToolLimit, pruneToolOut, TOOL_LIMIT_ENV, toolOutDir } from "./lib/toollimit.ts";

const ROOT = join(homedir(), ".apex-router");
const OUT_ROOT = join(ROOT, "pi-toolout");
const LOG_DIR = join(ROOT, "pi-toollimit");

export default function (pi: ExtensionAPI) {
	pi.on("session_start", async () => {
		try {
			const now = Date.now();
			pruneLogs(LOG_DIR, now);
			pruneToolOut(OUT_ROOT, now);
			const jobDir = toolOutDir(process.env, OUT_ROOT, "");
			if (jobDir.startsWith(`${process.env.APEX_AGENT_JOB_DIR ?? "\0"}`)) pruneToolOut(jobDir, now);
		} catch {
			/* never blocks the session */
		}
	});
	pi.on("tool_result", async (event, ctx) => {
		try {
			if (event.toolName !== "bash") return undefined;
			const limit = parseToolLimit(process.env[TOOL_LIMIT_ENV]);
			if (limit === undefined) return undefined;
			let sid: unknown = "";
			try {
				sid = ctx?.sessionManager?.getSessionId();
			} catch {
				sid = "";
			}
			const now = Date.now();
			const r = limitResult(event, limit, toolOutDir(process.env, OUT_ROOT, sid), now);
			if (!r) return undefined;
			appendLog(LOG_DIR, { ts: now, chars_before: r.before, chars_after: r.after }, now);
			return event.structuredContent !== undefined ? { content: r.content as never, structuredContent: event.structuredContent } : { content: r.content as never };
		} catch {
			return undefined;
		}
	});
}
