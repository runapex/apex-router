/**
 * apex-maskedpipe — guards against a green exit code that hides a failed or empty run.
 * 1. tool_call: blocks a bash command that pipes a test run into head or tail without pipefail and then chains
 *    to git commit, push or merge (G3). The reason gives the fixed command.
 * 2. tool_result: warns after a successful bash pipeline shows an error line. A shell pipeline can return the
 *    last stage exit code and hide an earlier failure. Pipelines that search or print file text are skipped.
 * 3. tool_result: warns when pytest output says "no tests ran", "collected 0 items" or "file or directory not found".
 * Set APEX_MASKED_PIPE_WARN=0 to stop all three. The result handler changes only the displayed result content.
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

import {
	appendWarningLine, falseGreenChainReason, hasMaskedPipelineFailure, hasNoTestsRan, MASKED_PIPE_ENV, MASKED_PIPE_WARNING,
	NO_TESTS_WARNING, visibleText,
} from "./lib/maskedpipe.ts";

export default function (pi: ExtensionAPI) {
	pi.on("tool_call", async event => {
		try {
			if (process.env[MASKED_PIPE_ENV] === "0" || event.toolName !== "bash") return undefined;
			const reason = falseGreenChainReason((event.input as { command?: unknown } | undefined)?.command);
			return reason ? { block: true, reason } : undefined;
		} catch {
			return undefined;
		}
	});
	pi.on("tool_result", async event => {
		try {
			if (process.env[MASKED_PIPE_ENV] === "0" || event.toolName !== "bash") return undefined;
			const structured = event.structuredContent;
			const exitCode = structured && typeof structured === "object" && !Array.isArray(structured)
				? (structured as Record<string, unknown>).exit_code
				: undefined;
			// Check the text that the model sees, not the full structured output (it can hold more lines).
			const text = visibleText(event.content);
			let content: unknown = event.content;
			if (hasMaskedPipelineFailure(event.input.command, exitCode, text)) content = appendWarningLine(content, MASKED_PIPE_WARNING) ?? content;
			if (hasNoTestsRan(event.input.command, text)) content = appendWarningLine(content, NO_TESTS_WARNING) ?? content;
			return content === event.content ? undefined : { content: content as never, structuredContent: structured };
		} catch {
			return undefined;
		}
	});
}
