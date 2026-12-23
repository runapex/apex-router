/**
 * apex-coldmask — after a long gap the provider prompt cache is lost, and the next request writes the full
 * context again. At the start of that run this extension replaces old long tool results with a short stub, so
 * the new cache is written for a smaller context (arXiv 2508.21433). In a warm session it does nothing: a cut
 * in a warm context writes the cache again and can raise the cost (arXiv 2607.12161).
 *
 * Method: a stored boundary entry plus a `context_with_system` handler.
 *   - pi persists `context_edit` entries, but an extension can only propose them from the `turn_end` and
 *     `agent_before_settle` boundaries. Both come after a provider response, so the first request after the
 *     gap would still send (and cache) the full context. `ctx.sessionManager` is read-only, and
 *     `pi.appendEntry` writes only `custom` entries.
 *   - So `before_agent_start` (before the first request of the run) writes one `custom` entry
 *     "apex-coldmask" with one row for each masked result: toolCallId, tool name, character count and message
 *     timestamp (no text). It is in the session file, on the branch, so it survives a restart of pi and
 *     `/reload`, and it follows /tree.
 *   - The `context_with_system` handler reads all "apex-coldmask" entries of the active branch at each request
 *     and puts the same stub on each masked tool result. A request message has no entry id, so a row masks only
 *     the first result that matches all its fields; a new result with an old toolCallId stays unchanged.
 *     The stub depends only on the stored row: each later request sends the same bytes.
 *   - Why not `context`: when a `context` handler returns a changed list, pi moves later system patches into the
 *     leading system message, and the prompt prefix changes. `context_with_system` sends the list as returned;
 *     the handler changes only tool results, so each system message keeps its place.
 *   - `pi.appendEntry` stores the entry and then calls the `entry_appended` subscribers. When it throws, the
 *     handler reads the branch: if the entry is there, the mask is active and gets its log row.
 * Cold = last assistant message older than APEX_COLDMASK_GAP_S AND ctx.getContextUsage().tokens > 60000.
 * Rule (lib/coldmask.ts): tool result older than the last APEX_COLDMASK_KEEP_TURNS assistant turns, more than
 * APEX_COLDMASK_MIN_CHARS text characters, no error flag, no image.
 * Log: ~/.apex-router/pi-coldmask/YYYY-MM-DD-<pid>.jsonl, one row for each mask (time, count, characters
 * removed, context tokens before; no text; mode 0600; 14 days).
 * Env (defaults): APEX_COLDMASK=0 off · APEX_COLDMASK_GAP_S 3600 · APEX_COLDMASK_KEEP_TURNS 10 ·
 * APEX_COLDMASK_MIN_CHARS 2000. The off switch stops new masks and the stub of old masks.
 * Each handler catches all errors; a failure leaves the context unchanged.
 */
import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

import { applyMask, config, hasEntry, isCold, logRow, MASK_ENTRY, maskFromEntries, select } from "./lib/coldmask.ts";
import { appendLog, pruneLogs } from "./lib/hangguard.ts";

const logDir = () => join(homedir(), ".apex-router", "pi-coldmask");

export default function (pi: ExtensionAPI) {
	let pruned = false;

	pi.on("session_start", async () => {
		if (pruned) return;
		pruned = true;
		try {
			pruneLogs(logDir(), Date.now());
		} catch {
			/* no log dir */
		}
	});

	pi.on("before_agent_start", async (_event, ctx) => {
		try {
			const cfg = config();
			if (cfg.off) return;
			const now = Date.now();
			const tokens = ctx.getContextUsage()?.tokens;
			const messages = ctx.sessionManager.buildSessionProjection().messages;
			if (!isCold(messages, tokens, now, cfg)) return;
			const items = select(messages, cfg, maskFromEntries(ctx.sessionManager.getBranch()));
			if (!items.length) return;
			try {
				pi.appendEntry(MASK_ENTRY, { items });
			} catch {
				// the error can come from an entry_appended subscriber, after the entry is stored
				if (!hasEntry(ctx.sessionManager.getBranch(), items)) return;
			}
			appendLog(logDir(), logRow(now, items, tokens as number), now);
		} catch {
			/* no mask; the context stays unchanged */
		}
		return undefined;
	});

	pi.on("context_with_system", async (event, ctx) => {
		try {
			if (config().off) return;
			const out = applyMask(event.messages, maskFromEntries(ctx.sessionManager.getBranch()));
			return out ? { messages: out } : undefined;
		} catch {
			return undefined;
		}
	});
}
