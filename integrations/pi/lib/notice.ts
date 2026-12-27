/**
 * Job-done notice gate. Pure Node: no pi imports.
 *
 * Fault (measured 2026-12-22, 14 days by message time, all pi sessions): 100 of 257 job-done notices were late. The job ended while
 * the session was in a run, so the notice went into the follow-up queue. The model then got the result from
 * agent_wait or agent_result. The queued notice came after that, started one more turn that read the full context,
 * and gave no new data (estimated USD 53.14 in 14 days).
 *
 * Rule: while the session is in a run, hold the notice. At the settle of the run, send each held notice whose result
 * did not go to the model through a tool. Out of a run, send at once (as before).
 * The held notices go out as ONE message (xval stgi P1: 2 messages asked for 2 runs, and a stop of the first run by
 * the user did not stop the second).
 *
 * Size (measured 14 days, 435 notice messages): the median is 2,429 characters. One message held 116 jobs and
 * 245,366 characters (18 % of all notice characters). Rule (noticeText): the result text of all jobs in one message
 * gets a budget of NOTICE_BUDGET characters. A job gets min(NOTICE_JOB_MAX, floor(NOTICE_BUDGET / count)) characters.
 * With 1 to 3 jobs, the text does not change. Below NOTICE_JOB_MIN, a job gets only its status line and the last
 * line of its result that is not empty (for a review job, the verdict), cut to NOTICE_LAST_LINE characters.
 * With more than 3 jobs, a cut or a left-out text adds the line NOTICE_CUT_LINE at the end.
 */

export const NOTICE_BUDGET = 12_000;
export const NOTICE_JOB_MAX = 4_000;
export const NOTICE_JOB_MIN = 400;
export const NOTICE_LAST_LINE = 200;
export const NOTICE_SEP = "\n\n---\n\n";
export const NOTICE_CUT_LINE = "Results are cut. Use agent_result <id> for the full text.";

export interface NoticePart {
	status: string;
	text: unknown;
	id: string;
}

/** The first n characters of s. A cut between the 2 halves of a surrogate pair drops the first half: the text stays
 *  well formed (xval qvz3 P1). */
export function cutText(s: string, n: number): string {
	if (s.length <= n) return s;
	const c = s.slice(0, Math.max(0, n));
	const last = c.charCodeAt(c.length - 1);
	return last >= 0xd800 && last <= 0xdbff ? c.slice(0, -1) : c;
}

/** The message text of a job-done notice for the jobs ps. Pure; never throws. A text that is not a string is empty. */
export function noticeText(ps: NoticePart[], budget: number = NOTICE_BUDGET): string {
	try {
		const list = Array.isArray(ps) ? ps : [];
		const n = Math.max(1, list.length);
		const b = Number.isFinite(budget) && budget >= 0 ? budget : NOTICE_BUDGET;
		const many = list.length > 3;
		// 1 to 3 jobs: the text of before for each budget (xval 6dzn P2), so the short form is only for more jobs.
		const share = many ? Math.min(NOTICE_JOB_MAX, Math.floor(b / n)) : NOTICE_JOB_MAX;
		let cut = false;
		const parts = list.map(p => {
			const status = String(p?.status ?? "");
			const id = String(p?.id ?? "");
			const t = typeof p?.text === "string" ? p.text : "";
			if (share >= NOTICE_JOB_MIN) {
				if (t.length > share) cut = true;
				// 1 to 3 jobs: the cut of before (slice). More jobs: a cut that does not split a surrogate pair.
				const shown = many ? cutText(t, share) : t.slice(0, share);
				return `${status}\n\n${shown}\n\nFull result: agent_result ${id}`;
			}
			const last = cutText(t.split("\n").map(l => l.trim()).filter(l => l !== "").pop() ?? "", NOTICE_LAST_LINE);
			if (last !== t) cut = true; // each character of the result that the message does not show is a cut (also white space)
			return `${status}\n\n${last}`;
		});
		const body = parts.join(NOTICE_SEP);
		// 1 to 3 jobs: the text stays as before (no cut line), also when a result is longer than NOTICE_JOB_MAX.
		return cut && many ? `${body}\n\n${NOTICE_CUT_LINE}` : body;
	} catch {
		return NOTICE_CUT_LINE;
	}
}
export class NoticeGate<M extends { id: string }> {
	private busy = false;
	private held = new Map<string, M>();
	private delivered = new Set<string>();
	/** send(ms, trigger): one message for the jobs ms (1 or more). trigger false = show the notice, start no turn
	 *  (after an abort by the user). */
	private send: (ms: M[], trigger: boolean) => void;
	constructor(send: (ms: M[], trigger: boolean) => void) {
		this.send = send;
	}

	/** A run of the session starts (agent_start). */
	runStart(): void {
		this.busy = true;
	}

	/** The final result of the job went to the model through a tool (agent_wait, agent_result). */
	markDelivered(id: string): void {
		this.delivered.add(id);
		this.held.delete(id);
	}

	/** The job ended. Returns "sent", "held" or "dropped" (the model has the result). */
	notify(m: M): "sent" | "held" | "dropped" {
		if (this.delivered.has(m.id)) return "dropped";
		if (this.busy) {
			this.held.set(m.id, m);
			return "held";
		}
		this.send([m], true);
		return "sent";
	}

	/** The run is settled (agent_settled): pi starts no more work by itself. Sends the held notices as one message.
	 *  After an abort the message starts no turn: the user stopped the run. Returns the count of jobs in it. */
	settled(aborted = false): number {
		this.busy = false;
		const ms = [...this.held.values()];
		this.held.clear();
		if (ms.length) this.send(ms, !aborted);
		return ms.length;
	}

	heldIds(): string[] {
		return [...this.held.keys()];
	}
}
