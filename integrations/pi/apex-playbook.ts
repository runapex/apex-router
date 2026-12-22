/**
 * apex-playbook — puts the index of the playbook store (`apex-router playbook`) into the system prompt as the section
 * `playbooks`, so that an agent uses a stored script and does not write it again. Sub-agents load this extension too.
 * The index is read one time for each session (session_start), so the prompt text is stable in a session.
 * Off: APEX_PLAYBOOK=0. Command: /playbooks (show the section).
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

import { playbookSection } from "./lib/playbook.ts";

export default function (pi: ExtensionAPI) {
	let section: string | null = null;
	const load = () => (section ??= playbookSection());
	pi.on("session_start", async () => {
		section = null;
		load();
	});
	pi.on("before_agent_start", async event => {
		const text = load();
		const sections = event.systemPromptOptions?.sections;
		if (!text || !sections || sections.playbooks === text) return;
		sections.playbooks = text;
	});
	pi.registerCommand("playbooks", {
		description: "Show the stored scripts of earlier work (apex-router playbook)",
		handler: async (_args, ctx) => {
			ctx.ui.notify(playbookSection() || "No playbook entry (or APEX_PLAYBOOK=0).", "info");
		},
	});
}
