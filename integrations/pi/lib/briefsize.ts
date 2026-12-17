/**
 * briefsize — brief size advice for agent_spawn. Pure: no I/O, no clock. Never throws; never refuses a spawn.
 *
 * Measured on 818 worker jobs: briefs with 11 or more numbered steps had success 0.33 (4 to 6 steps: 0.49).
 * Briefs above 5,000 characters had success 0.28 (1,500 to 3,000 characters: 0.55).
 *
 * A numbered step is a line that starts with a number and "." or ")" (leading spaces are allowed), followed by
 * a space or the line end. "3.14 is pi" and "2026-12-17" do not count.
 */

export const BRIEF_MAX_STEPS = 10;
export const BRIEF_MAX_CHARS = 5000;
/** Agents that get the advice line (pi jobs only). */
export const BRIEF_AGENTS = new Set(["worker", "coordinator"]);

const STEP_RE = /^[ \t]*\d+[.)](?:[ \t]|$)/;

export type BriefSize = { steps: number; chars: number };

/** Number of numbered steps and characters of a task. A bad input gives zero counts. */
export function briefSize(task: unknown): BriefSize {
	try {
		const t = typeof task === "string" ? task : "";
		let steps = 0;
		for (const l of t.split(/\r?\n/)) if (STEP_RE.test(l)) steps++;
		return { steps, chars: t.length };
	} catch {
		return { steps: 0, chars: 0 };
	}
}

/** One advice line for a pi job of agent worker or coordinator with a large brief, else "". Never throws. */
export function briefAdvice(agent: string, kind: string, size: BriefSize | undefined): string {
	try {
		if (kind !== "pi" || !BRIEF_AGENTS.has(agent) || !size) return "";
		if (!(size.steps > BRIEF_MAX_STEPS || size.chars > BRIEF_MAX_CHARS)) return "";
		return `brief size: ${size.steps} numbered steps, ${size.chars} characters. Measured on 818 worker jobs: `
			+ `11 or more steps had success 0.33 (4 to 6 steps: 0.49); above 5,000 characters had success 0.28 `
			+ `(1,500 to 3,000: 0.55). Split the task into jobs of 6 steps or fewer.`;
	} catch {
		return "";
	}
}
