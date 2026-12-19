/**
 * apex-filter — rewrites a final assistant report that needs the user (decision, question, blocker) with a small
 * model, so the decision comes first. A strict fact gate keeps the original when the rewrite invents or drops a
 * fact token. Logic: lib/msgfilter.ts (pure). This file does only the wiring.
 *
 * Switch: off by default. On: APEX_MSG_FILTER=1, or the marker file ~/.apex-router/pi-filter.on and
 *   APEX_MSG_FILTER is not "0". /filter on|off makes or deletes the marker file.
 * Model: APEX_MSG_FILTER_MODEL "provider/id" (default foundry/it-entra-claude-haiku-5-5); no temperature,
 *   no thinking option (measured: haiku-5-5 thinks with each option value, also "off"), maxTokens 8000,
 *   time limit 30 s. The footer status shows "apex-filter: rewrite" while the call runs.
 * Code markup: a report with a fence mark, a <code>/<pre> tag or an odd backtick is not eligible, and such a reply
 *   keeps the original. The gate compares only code spans on one line, exactly.
 * Gate: APEX_MSG_FILTER_GATE "strict" (default: no invented and no dropped fact token) or "invented" (only the
 *   invented-token rules; the rewrite can then drop a token).
 * Original: stored with pi.appendEntry("apex-filter", { original }) before the replacement; /filter original
 *   shows the last one of the session.
 * Telemetry: ~/.apex-router/pi-filter/YYYY-MM-DD-<pid>.jsonl, one row for each eligible message (outcome, reason
 *   code, sizes, ms, tokens; never text; mode 0600; 14 days).
 */
import { existsSync, mkdirSync, unlinkSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";

import { appendLog, pruneLogs } from "./lib/hangguard.ts";
import { ENTRY_TYPE, FILTER_HELP, FilterError, filterEnabled, gateMode, modelSpec, parseFilterCmd, runFilter, type Reply, type Request } from "./lib/msgfilter.ts";

const APEX_DIR = join(homedir(), ".apex-router");
const MARKER = join(APEX_DIR, "pi-filter.on");
const LOG_DIR = join(APEX_DIR, "pi-filter");
const STATUS_KEY = "apex-filter";

// eslint-disable-next-line @typescript-eslint/no-explicit-any
type AnyModel = any;

const markerExists = (): boolean => {
	try {
		return existsSync(MARKER);
	} catch {
		return false;
	}
};

export default function (pi: ExtensionAPI) {
	let pruned = false;
	let lastOriginal: string | undefined; // fallback when the session entries cannot be read

	pi.on("session_start", async () => {
		lastOriginal = undefined;
		if (!pruned) {
			pruned = true;
			pruneLogs(LOG_DIR, Date.now());
		}
	});

	pi.on("message_end", async (event, ctx) => {
		try {
			const message = event.message as AnyModel;
			if (message?.role !== "assistant") return;
			const complete = async (req: Request): Promise<Reply> => {
				const spec = modelSpec(process.env);
				const model = spec ? ctx.modelRegistry.find(spec.provider, spec.id) : undefined;
				if (!model) throw new FilterError("no-model");
				// no temperature (the default model refuses it) and no reasoning option
				return (await ctx.modelRegistry.complete(model as AnyModel, {
					systemPrompt: req.systemPrompt,
					messages: [{ role: "user", content: [{ type: "text", text: req.user }], timestamp: Date.now() }],
				} as AnyModel, { maxTokens: req.maxTokens, signal: req.signal } as AnyModel)) as unknown as Reply;
			};
			const status = (text: string | undefined) => {
				try {
					if (ctx.hasUI) ctx.ui.setStatus(STATUS_KEY, text);
				} catch {
					/* the status line is optional */
				}
			};
			let res;
			try {
				res = await runFilter(message, {
					enabled: filterEnabled(process.env, markerExists()),
					hasUI: ctx.hasUI,
					env: process.env,
					now: Date.now,
					// the status shows only while the model call runs: the user sees why the turn does not end
					complete: async req => {
						status("apex-filter: rewrite of the report (the text can change)");
						return complete(req);
					},
				});
			} finally {
				status(undefined);
			}
			if (res.outcome === "skip") return;
			appendLog(LOG_DIR, res.row, Date.now());
			if (res.outcome !== "replaced") return;
			pi.appendEntry(ENTRY_TYPE, { original: res.original });
			lastOriginal = res.original;
			try {
				ctx.ui.notify("apex-filter: the last report is a rewrite (decision first). /filter original shows the original.", "info");
			} catch {
				/* the notify line is optional */
			}
			return { message: res.message as AnyModel };
		} catch {
			return; // each failure keeps the original message
		}
	});

	const lastStored = (ctx: ExtensionContext): string | undefined => {
		let found: string | undefined;
		try {
			for (const e of ctx.sessionManager.getEntries()) {
				const d = (e as { type?: string; customType?: string; data?: { original?: unknown } });
				if (d.type === "custom" && d.customType === ENTRY_TYPE && typeof d.data?.original === "string") found = d.data.original;
			}
		} catch {
			/* use the fallback */
		}
		return found ?? lastOriginal;
	};

	pi.registerCommand("filter", {
		description: "apex message filter: /filter on | off | status | original",
		handler: async (args, ctx) => {
			const cmd = parseFilterCmd(args);
			if (cmd === "help") {
				ctx.ui.notify(FILTER_HELP, "warning");
				return;
			}
			if (cmd === "original") {
				const o = lastStored(ctx);
				ctx.ui.notify(o ?? "apex-filter: this session has no rewritten report.", "info");
				return;
			}
			if (cmd === "on" || cmd === "off") {
				try {
					if (cmd === "on") {
						mkdirSync(APEX_DIR, { recursive: true, mode: 0o700 });
						writeFileSync(MARKER, "", { mode: 0o600 });
					} else if (existsSync(MARKER)) unlinkSync(MARKER);
				} catch (e) {
					ctx.ui.notify(`apex-filter: cannot change ${MARKER} (${(e as Error).message})`, "error");
					return;
				}
			}
			const on = filterEnabled(process.env, markerExists());
			const env = process.env.APEX_MSG_FILTER;
			const why = env === "1" || env === "0" ? `APEX_MSG_FILTER=${env}` : markerExists() ? "marker file" : "default";
			const spec = modelSpec(process.env);
			ctx.ui.notify(`apex-filter: ${on ? "on" : "off"} (${why}); model ${spec?.spec ?? "not valid (use provider/id)"}; gate ${gateMode(process.env)}`, on || cmd !== "on" ? "info" : "warning");
		},
	});
}
