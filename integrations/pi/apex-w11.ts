/** Opt-in, per-request PR review strategy. Custom entries hold ids and counts only. */
import { randomUUID } from "node:crypto";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { ARM_ENTRY, END_ENTRY, armLine, detectReview, pickArm, requestMetrics, storedAssignment, type Assignment } from "./lib/w11.ts";

export default function (pi: ExtensionAPI) {
	let active: Assignment | undefined;
	pi.on("session_start", () => { active = undefined; });
	pi.on("session_tree", () => { active = undefined; });
	pi.on("before_agent_start", async (event, ctx) => {
		try {
			if (process.env.APEX_W11 !== "1" || process.env.APEX_AGENT_JOB || Number(process.env.APEX_AGENT_DEPTH ?? "0") !== 0) return;
			if (event.messageType === "custom") {
				const message = event.message as any;
				const children = active ? requestMetrics(ctx.sessionManager.getBranch(), active, Date.now()).children : [];
				if (active && message?.customType === "apex-agent-done" &&
					(message.details?.ids ?? [message.details?.id]).some((id: string) => children.includes(id))) {
					return { systemPrompt: `${event.systemPrompt}\n${armLine(active.arm)}` };
				}
				active = undefined;
				return;
			}
			active = undefined;
			if (!event.prompt) return;
			// Pi stores the starting user message after this hook. Use an independent request id.
			const request = randomUUID();
			let assignment: Assignment;
			{
				let key = detectReview(event.prompt);
				if (!key) {
					if (!/\bPR\s+#?[0-9]+\b/i.test(event.prompt)) return;
					const remote = await pi.exec("git", ["remote", "get-url", "origin"], { cwd: ctx.cwd, timeout: 1000 });
					if (remote.code === 0) key = detectReview(event.prompt, remote.stdout);
				}
				if (!key) return;
				assignment = { schema: 1, request, pr_key: key, arm: pickArm(), started: Date.now() };
				try { pi.appendEntry(ARM_ENTRY, assignment); }
				catch {
					if (!storedAssignment(ctx.sessionManager.getBranch(), request)) return;
				}
			}
			active = assignment;
			return { systemPrompt: `${event.systemPrompt}\n${armLine(assignment.arm)}` };
		} catch { return; }
	});

	pi.on("agent_settled", async (event, ctx) => {
		try {
			if (process.env.APEX_W11 !== "1" || process.env.APEX_AGENT_JOB) return;
			const branch = ctx.sessionManager.getBranch();
			if (!active || !storedAssignment(branch, active.request)) return;
			// Job-done notices can start a later verdict run. Replace the join value at each settlement.
			pi.appendEntry(END_ENTRY, { ...requestMetrics(branch, active, Date.now()), aborted: event.aborted });
		} catch { /* An incomplete request stays visible in the join. */ }
	});
}
