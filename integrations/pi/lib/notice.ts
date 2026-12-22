/**
 * Job-done notice gate. Pure Node: no pi imports.
 *
 * Fault (measured 2026-12-22, 14 days, all pi sessions): 157 of 357 job-done notices were late. The job ended while
 * the session was in a run, so the notice went into the follow-up queue. The model then got the result from
 * agent_wait or agent_result. The queued notice came after that, started one more turn that read the full context,
 * and gave no new data (estimated USD 89.57 in 14 days).
 *
 * Rule: while the session is in a run, hold the notice. At the settle of the run, send each held notice whose result
 * did not go to the model through a tool. Out of a run, send at once (as before).
 */
export class NoticeGate<M extends { id: string }> {
	private busy = false;
	private held = new Map<string, M>();
	private delivered = new Set<string>();
	/** send(m, trigger): trigger false = show the notice, start no turn (after an abort by the user). */
	private send: (m: M, trigger: boolean) => void;
	constructor(send: (m: M, trigger: boolean) => void) {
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
		this.send(m, true);
		return "sent";
	}

	/** The run is settled (agent_settled): pi starts no more work by itself. Sends the held notices. After an abort
	 *  the notices start no turn: the user stopped the run. Returns the count of sent notices. */
	settled(aborted = false): number {
		this.busy = false;
		const ms = [...this.held.values()];
		this.held.clear();
		for (const m of ms) this.send(m, !aborted);
		return ms.length;
	}

	heldIds(): string[] {
		return [...this.held.keys()];
	}
}
