/** apex-stop: block every new tool call after an owner STOP, until the next real owner input. */
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { PINNED_HEADER, PINNED_MARKER } from "./lib/compact.ts";
import { isOwnerStop, knownRunningJobs, restoreStopState, STOP_ENTRY, STOP_JOB_RULE, STOP_REASON, STOP_SECTION, writeStopState, type StopState } from "./lib/stop.ts";

export default function (pi: ExtensionAPI) {
	let state: StopState | undefined;
	const restore = (ctx: ExtensionContext) => {
		state = restoreStopState(ctx.sessionManager.getSessionId(), ctx.sessionManager.getEntries());
		if (ctx.hasUI) ctx.ui.setStatus("apex-stop", state.stopped ? "STOP active" : undefined);
	};
	const active = (ctx: ExtensionContext): boolean => {
		if (!state || state.sessionId !== ctx.sessionManager.getSessionId()) restore(ctx);
		return state!.stopped;
	};
	const save = (ctx: ExtensionContext) => {
		// Try each store independently. A persistence failure must not disable the in-memory gate.
		let failures = 0;
		try { writeStopState(state!); } catch { failures++; }
		try { pi.appendEntry(STOP_ENTRY, state!); } catch { failures++; }
		if (ctx.hasUI) {
			ctx.ui.setStatus("apex-stop", state!.stopped ? "STOP active" : undefined);
			if (failures) ctx.ui.notify(`Owner STOP: ${failures} state store(s) failed. Keep this session open until storage works.`, "warning");
		}
	};
	const report = (ctx: ExtensionContext) => {
		const jobs = knownRunningJobs(ctx.sessionManager.getEntries());
		pi.sendMessage({
			customType: "apex-stop-notice", display: true,
			content: `${STOP_REASON}\n${STOP_JOB_RULE}${jobs.length ? `\nKnown jobs without a completion notice: ${jobs.join(", ")}.` : ""}`,
		}, { triggerTurn: false });
	};

	pi.on("session_start", (_event, ctx) => restore(ctx));
	// STOP is session-wide. Tree navigation must not undo an owner input from another branch.
	pi.on("session_tree", (_event, ctx) => {
		active(ctx);
		if (state!.stopped) save(ctx);
	});
	pi.on("input", (event, ctx) => {
		// Only typed input and RPC owner prompts count. sendUserMessage has source "extension".
		if (event.source !== "interactive" && event.source !== "rpc") return { action: "continue" };
		if (!event.text.trim() && !event.images?.length) return { action: "continue" };
		active(ctx);
		const stopped = isOwnerStop(event.text);
		if (stopped || state!.stopped) {
			state = { v: 1, sessionId: state!.sessionId, stopped, updatedAt: Math.max(Date.now(), state!.updatedAt + 1) };
			save(ctx);
		}
		if (!stopped) return { action: "continue" };
		// Do not abort tools or jobs that already started. Do not start a model turn for STOP.
		report(ctx);
		return { action: "handled" };
	});
	pi.on("tool_call", (_event, ctx) => {
		if (active(ctx)) return { block: true, reason: STOP_REASON, terminate: true };
	});
	pi.on("tool_result", (event, ctx) => {
		// An agent_spawn call that passed preflight before STOP can finish after STOP.
		if (event.toolName !== "agent_spawn" || !active(ctx)) return;
		const id = (event.details as { id?: unknown } | undefined)?.id;
		if (typeof id !== "string") return;
		pi.sendMessage({ customType: "apex-stop-notice", display: true,
			content: `Job ${id} passed tool preflight before STOP. ${STOP_JOB_RULE}`,
		}, { triggerTurn: false });
	});
	pi.on("session_compact", (_event, ctx) => {
		// Keep machine state after both extension and built-in compaction. Do not parse the model summary.
		active(ctx);
		if (state!.stopped) save(ctx);
	});
	pi.on("before_agent_start", (_event, ctx) => {
		if (!active(ctx)) return;
		return { message: { customType: "apex-stop-notice", content: `${STOP_REASON}\n${STOP_JOB_RULE}`, display: true } };
	});
	pi.on("context", (event, ctx) => {
		const stopped = active(ctx);
		let changed = false;
		// Pin built-in summaries too. Remove a saved STOP section after real owner input clears the state.
		const messages = event.messages.map(message => {
			if (message.role !== "compactionSummary") return message;
			let summary = message.summary;
			if (!stopped && summary.includes(STOP_SECTION)) summary = summary.replaceAll(STOP_SECTION, "").trimEnd();
			else if (stopped && !summary.includes(STOP_SECTION)) {
				const header = summary.includes(PINNED_MARKER) ? "" : `\n\n${PINNED_MARKER}\n${PINNED_HEADER}`;
				summary = `${summary}${header}\n\n${STOP_SECTION}`;
			}
			if (summary === message.summary) return message;
			changed = true;
			return { ...message, summary };
		});
		if (changed) return { messages };
	});
}
