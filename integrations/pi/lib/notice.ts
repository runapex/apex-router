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
 */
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
