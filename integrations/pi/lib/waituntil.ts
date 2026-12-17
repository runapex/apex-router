/**
 * wait_until core (apex-wait.ts). Waits for a condition with no model calls.
 *
 * Problem: agents wait for builds and boxes with sleep loops; each poll is one model call. On 818 worker jobs,
 * briefs that wait or poll were 35 % of the cost, and 26 jobs ended on the idle time-out.
 * The prompt cache of the large models lives 1 hour, so the time limit stays below 55 minutes (3300 s).
 *
 * Loop: run the check, wait interval_s, repeat. Stop when the condition is true (exit code 0, and the output
 * matches `pattern` when it is set), on the time limit, or on abort. Only one check runs at a time.
 * Pure: the clock and the check runner are injected. makeShellRunner is the real runner (bash, own process group).
 */
import { spawn } from "node:child_process";
import { runInNewContext } from "node:vm";

export const DEFAULTS = { interval_s: 30, timeout_s: 1800, check_timeout_s: 60 } as const;
export const LIMITS = { interval_min_s: 10, interval_max_s: 600, timeout_min_s: 10, timeout_max_s: 3300, check_min_s: 1, check_max_s: 600 } as const;
/** Characters of the last output in the result. */
export const OUTPUT_CHARS = 2000;
/** The runner keeps only this many characters of a check's output in memory. */
export const CAPTURE_CHARS = 64_000;
/** A pattern is tested on the last PATTERN_TEXT_CHARS of the output, for PATTERN_LIMIT_MS at most (xval waf6: a
 *  pattern such as ^(a+)+$ blocked the event loop of the agent process; no timer and no abort ran). */
export const PATTERN_MAX_CHARS = 500;
export const PATTERN_TEXT_CHARS = 20_000;
export const PATTERN_LIMIT_MS = 250;
/** Grace from SIGTERM to SIGKILL for the check process group. */
export const KILL_GRACE_MS = 2000;

export type WaitInput = { command?: unknown; pattern?: unknown; interval_s?: unknown; timeout_s?: unknown; check_timeout_s?: unknown };
export type WaitPlan = { command: string; pattern?: RegExp; intervalMs: number; timeoutMs: number; checkTimeoutMs: number; notes: string[] };
export type CheckResult = { code: number | null; output: string; timedOut?: boolean; aborted?: boolean };
export type Runner = (command: string, timeoutMs: number, signal?: AbortSignal) => Promise<CheckResult>;
export type Clock = { now(): number; sleep(ms: number, signal?: AbortSignal): Promise<void> };
export type WaitState = "met" | "timeout" | "aborted" | "error";
export type Progress = { checks: number; elapsed_s: number; code: number | null; timedOut: boolean; met: boolean; output: string };
export type WaitResult = { state: WaitState; checks: number; elapsed_s: number; code: number | null; checkTimedOut: boolean; output: string; notes: string[]; error?: string };

/** The last `n` characters. */
export const tail = (s: string, n: number = OUTPUT_CHARS): string => (s.length > n ? s.slice(s.length - n) : s);

function num(name: string, v: unknown, def: number, min: number, max: number, notes: string[]): number | string {
	if (v === undefined || v === null) return def;
	if (typeof v !== "number" || !Number.isFinite(v)) return `${name} must be a number`;
	if (v < min) {
		notes.push(`${name} ${v} is below the minimum; used ${min}`);
		return min;
	}
	if (v > max) {
		notes.push(`${name} ${v} is above the maximum; used ${max}`);
		return max;
	}
	return v;
}

/** Check and normalise the parameters. A value out of range is clamped (with a note); a wrong type is an error. */
export function plan(p: WaitInput): { ok: true; plan: WaitPlan } | { ok: false; error: string } {
	if (typeof p.command !== "string" || !p.command.trim()) return { ok: false, error: "command must be a shell command that is not empty" };
	const notes: string[] = [];
	let pattern: RegExp | undefined;
	if (p.pattern !== undefined && p.pattern !== null && p.pattern !== "") {
		if (typeof p.pattern !== "string") return { ok: false, error: "pattern must be a string" };
		if (p.pattern.length > PATTERN_MAX_CHARS) return { ok: false, error: `pattern must have ${PATTERN_MAX_CHARS} characters or fewer` };
		try {
			pattern = new RegExp(p.pattern, "m");
		} catch (e) {
			return { ok: false, error: `pattern is not a valid regular expression: ${(e as Error).message}` };
		}
	}
	const iv = num("interval_s", p.interval_s, DEFAULTS.interval_s, LIMITS.interval_min_s, LIMITS.interval_max_s, notes);
	const to = num("timeout_s", p.timeout_s, DEFAULTS.timeout_s, LIMITS.timeout_min_s, LIMITS.timeout_max_s, notes);
	const ct = num("check_timeout_s", p.check_timeout_s, DEFAULTS.check_timeout_s, LIMITS.check_min_s, LIMITS.check_max_s, notes);
	for (const v of [iv, to, ct]) if (typeof v === "string") return { ok: false, error: v };
	return { ok: true, plan: { command: p.command, pattern, intervalMs: (iv as number) * 1000, timeoutMs: (to as number) * 1000, checkTimeoutMs: (ct as number) * 1000, notes } };
}

/** Test `re` on the tail of `text` with a time limit. The test runs in a V8 context with a timeout, so a slow
 *  pattern is stopped and cannot block the event loop. "slow" = the limit was reached (or the test failed). */
export function matchLimited(re: RegExp, text: string, limitMs: number = PATTERN_LIMIT_MS): boolean | "slow" {
	try {
		const t = text.length > PATTERN_TEXT_CHARS ? text.slice(text.length - PATTERN_TEXT_CHARS) : text;
		return runInNewContext("re.test(t)", { re: new RegExp(re.source, re.flags), t }, { timeout: limitMs }) === true;
	} catch {
		return "slow";
	}
}

/** The condition is true: the check ended by itself with exit code 0, and the output matches the pattern (if set).
 *  "slow": the pattern passed its time limit; the wait then stops with an error. */
export function isMet(r: CheckResult, pattern?: RegExp, limitMs: number = PATTERN_LIMIT_MS): boolean | "slow" {
	if (r.timedOut || r.aborted || r.code !== 0) return false;
	return pattern ? matchLimited(pattern, r.output, limitMs) : true;
}

/** Run the check, wait, repeat. One check at a time. `onCheck` gets the progress after each check. */
export async function waitUntil(p: WaitPlan, deps: { run: Runner; clock: Clock; signal?: AbortSignal; onCheck?: (pr: Progress) => void }): Promise<WaitResult> {
	const { run, clock, signal } = deps;
	const start = clock.now();
	const deadline = start + p.timeoutMs;
	let checks = 0;
	let last: CheckResult = { code: null, output: "" };
	const done = (state: WaitState, error?: string): WaitResult => ({
		state, checks, elapsed_s: Math.round((clock.now() - start) / 1000), code: last.code, checkTimedOut: !!last.timedOut, output: tail(last.output), notes: p.notes,
		...(error ? { error } : {}),
	});
	for (;;) {
		if (signal?.aborted) return done("aborted");
		// No check starts at or after the time limit, and no check runs past it (xval waf6).
		const left = deadline - clock.now();
		if (left <= 0) return done("timeout");
		const limit = Math.min(p.checkTimeoutMs, left);
		last = await run(p.command, limit, signal);
		checks++;
		if (signal?.aborted || last.aborted) return done("aborted");
		const m = isMet(last, p.pattern);
		if (m === "slow") return done("error", `the pattern did not finish in ${PATTERN_LIMIT_MS} ms on the output; use a simpler pattern (no nested repeats)`);
		const met = m;
		try {
			deps.onCheck?.({ checks, elapsed_s: Math.round((clock.now() - start) / 1000), code: last.code, timedOut: !!last.timedOut, met, output: tail(last.output) });
		} catch {
			/* a progress error never stops the wait */
		}
		if (met) return done("met");
		const rest = deadline - clock.now();
		if (rest <= 0) return done("timeout");
		await clock.sleep(Math.min(p.intervalMs, rest), signal);
	}
}

/** One-line summary plus the last output, for the model. */
export function report(r: WaitResult, p: Pick<WaitPlan, "command">): string {
	const what = r.state === "met" ? "condition met" : r.state === "timeout" ? "time limit reached, condition not met"
		: r.state === "error" ? `stopped: ${r.error ?? "error"}` : "aborted";
	const code = r.checkTimedOut ? "last check timed out" : `last exit code ${r.code ?? "none"}`;
	return [
		`wait_until: ${what} · ${r.checks} check(s) · ${r.elapsed_s}s · ${code}`,
		...r.notes.map(n => `note: ${n}`),
		`command: ${p.command.slice(0, 200)}`,
		`last output (last ${OUTPUT_CHARS} characters):`,
		r.output || "(no output)",
	].join("\n");
}

/** Real clock. sleep() ends early on abort. */
export const realClock: Clock = {
	now: () => Date.now(),
	sleep: (ms, signal) =>
		new Promise<void>(resolve => {
			if (signal?.aborted) return resolve();
			const t = setTimeout(() => (signal?.removeEventListener("abort", onAbort), resolve()), ms);
			const onAbort = () => (clearTimeout(t), resolve());
			signal?.addEventListener("abort", onAbort, { once: true });
		}),
};

/** Send `sig` to the process group of `pid` (and to the pid itself if the group is gone). Never throws. */
function killGroup(pid: number, sig: NodeJS.Signals): void {
	try {
		process.kill(-pid, sig);
	} catch {
		try {
			process.kill(pid, sig);
		} catch {
			/* gone */
		}
	}
}

/**
 * Real runner: `bash -c command` in its own process group (detached), stdin closed, stdout and stderr merged.
 * On a check time-out or an abort: SIGTERM to the whole group, SIGKILL after KILL_GRACE_MS.
 * A child that leaves the group (setsid) is out of reach; its open pipes do not block the result (close grace).
 */
export function makeShellRunner(opts: { cwd?: string; env?: NodeJS.ProcessEnv; shell?: string } = {}): Runner {
	return (command, timeoutMs, signal) =>
		new Promise<CheckResult>(resolve => {
			let out = "";
			let timedOut = false;
			let aborted = false;
			let finished = false;
			const add = (b: Buffer) => {
				out += b.toString("utf8");
				if (out.length > CAPTURE_CHARS * 2) out = tail(out, CAPTURE_CHARS);
			};
			let child: ReturnType<typeof spawn>;
			try {
				child = spawn(opts.shell ?? "bash", ["-c", command], { cwd: opts.cwd, env: opts.env ?? process.env, detached: true, stdio: ["ignore", "pipe", "pipe"] });
			} catch (e) {
				return resolve({ code: null, output: `check did not start: ${(e as Error).message}` });
			}
			child.stdout?.on("data", add);
			child.stderr?.on("data", add);
			let killTimer: ReturnType<typeof setTimeout> | undefined;
			const stop = () => {
				if (!child.pid || finished) return;
				killGroup(child.pid, "SIGTERM");
				killTimer = setTimeout(() => child.pid && killGroup(child.pid, "SIGKILL"), KILL_GRACE_MS);
			};
			const timer = setTimeout(() => ((timedOut = true), stop()), timeoutMs);
			const onAbort = () => ((aborted = true), stop());
			if (signal?.aborted) onAbort();
			else signal?.addEventListener("abort", onAbort, { once: true });
			const finish = (code: number | null) => {
				if (finished) return;
				finished = true;
				clearTimeout(timer);
				signal?.removeEventListener("abort", onAbort);
				// the shell is gone: stop what is left of its group (a background child of the check)
				// group only: the pid itself is gone and can belong to another process now
				try {
					if (child.pid) process.kill(-child.pid, "SIGKILL");
				} catch {
					/* no group left */
				}
				if (killTimer) clearTimeout(killTimer);
				child.stdout?.destroy();
				child.stderr?.destroy();
				const output = tail(out, CAPTURE_CHARS) + (timedOut ? `\n[check stopped after ${Math.round(timeoutMs / 1000)}s]` : "");
				resolve({ code: timedOut || aborted ? null : code, output, timedOut, aborted });
			};
			child.on("error", e => {
				out += `check error: ${e.message}`;
				finish(null);
			});
			// 'close' waits for the pipes; a child outside the group can hold them open, so 'exit' + a short grace
			child.on("close", code => finish(code));
			child.on("exit", code => setTimeout(() => finish(code), 200).unref?.());
		});
}
