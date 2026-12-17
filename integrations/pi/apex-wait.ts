/**
 * apex-wait — tool wait_until: wait for a condition with no model calls.
 *
 * A sleep-and-check loop in bash costs one model call for each poll. wait_until runs the check in the tool:
 * run the check, wait interval_s, repeat, until the check passes, the time limit, or an abort (Esc).
 * After each check (and every HEARTBEAT_MS during a long check) it sends a progress update. In
 * `pi --mode json` each update is a tool_execution_update line in events.jsonl, so a parent apex-agents job
 * does not count the wait as idle. The time limit is 3300 s at most: the prompt cache of the large models lives
 * 1 hour, so a shorter wait keeps it. Pure logic: lib/waituntil.ts.
 */
import { Type } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

import { DEFAULTS, LIMITS, makeShellRunner, plan, realClock, report, tail, waitUntil, type Progress } from "./lib/waituntil.ts";

/** A progress update at least this often, also during one long check. */
const HEARTBEAT_MS = 60_000;

type Details = { state?: string; checks: number; elapsed_s: number; code?: number | null; met?: boolean; error?: string };
const result = (t: string, details: Details, isError = false) => ({ content: [{ type: "text" as const, text: t }], details, ...(isError ? { isError: true } : {}) });

export default function (pi: ExtensionAPI) {
	pi.registerTool({
		name: "wait_until",
		label: "Wait until",
		description:
			`Wait for a condition with no model calls. Runs the shell check \`command\` (exit code 0 = true; with \`pattern\`, the output must also match), ` +
			`waits interval_s, and repeats. Stops when the condition is true, at timeout_s, or on abort. One check at a time. ` +
			`Returns the state (met, timeout, aborted), the number of checks, the time and the last 2000 characters of the last output. ` +
			`Limits: interval_s ${LIMITS.interval_min_s}-${LIMITS.interval_max_s} (default ${DEFAULTS.interval_s}), timeout_s up to ${LIMITS.timeout_max_s} ` +
			`(default ${DEFAULTS.timeout_s}; below 55 minutes the prompt cache stays), check_timeout_s ${LIMITS.check_min_s}-${LIMITS.check_max_s} (default ${DEFAULTS.check_timeout_s}).`,
		promptSnippet: "Wait for a build, a deploy or a box with a shell check (no model calls while it waits)",
		promptGuidelines: [
			"Use wait_until to wait for a build, a deploy, a CI run or a box (a shell check that exits 0 when ready); do not poll with bash sleep loops, because each poll costs one model call.",
			"Use agent_wait (not wait_until) to wait for an apex sub-agent job. Keep wait_until timeout_s at 3300 or less so the prompt cache stays.",
		],
		parameters: Type.Object({
			command: Type.String({ description: "shell check; exit code 0 means the condition is true (example: curl -fsS http://box:8443/health)" }),
			pattern: Type.Optional(Type.String({ description: "regular expression; the output (stdout + stderr) must also match it" })),
			interval_s: Type.Optional(Type.Number({ description: `seconds between checks (default ${DEFAULTS.interval_s}, minimum ${LIMITS.interval_min_s}, maximum ${LIMITS.interval_max_s})` })),
			timeout_s: Type.Optional(Type.Number({ description: `time limit for the whole wait (default ${DEFAULTS.timeout_s}, maximum ${LIMITS.timeout_max_s})` })),
			check_timeout_s: Type.Optional(Type.Number({ description: `time limit for one check (default ${DEFAULTS.check_timeout_s}); the check and its children are stopped` })),
		}),
		async execute(_id, params, signal, onUpdate, ctx: ExtensionContext) {
			const pl = plan(params);
			if (!pl.ok) return result(`wait_until refused: ${pl.error}`, { checks: 0, elapsed_s: 0, error: pl.error }, true);
			const p = pl.plan;
			const started = Date.now();
			let last: Progress | undefined;
			const send = (why: string) => {
				const secs = Math.round((Date.now() - started) / 1000);
				const st = last ? (last.met ? "met" : last.timedOut ? "check timed out" : `exit ${last.code ?? "none"}`) : "first check runs";
				try {
					onUpdate?.(result(`wait_until ${why}: ${last?.checks ?? 0} check(s) · ${secs}s · ${st}\n${tail(last?.output ?? "", 300)}`, { checks: last?.checks ?? 0, elapsed_s: secs, code: last?.code, met: last?.met }));
				} catch {
					/* an update error never stops the wait */
				}
			};
			const beat = setInterval(() => send("waiting"), HEARTBEAT_MS);
			beat.unref?.();
			try {
				const r = await waitUntil(p, {
					run: makeShellRunner({ cwd: ctx.cwd }),
					clock: realClock,
					signal,
					onCheck: pr => {
						last = pr;
						send("check");
					},
				});
				return result(report(r, p), { state: r.state, checks: r.checks, elapsed_s: r.elapsed_s, code: r.code, met: r.state === "met", ...(r.error ? { error: r.error } : {}) }, r.state === "error");
			} finally {
				clearInterval(beat);
			}
		},
	});
}
