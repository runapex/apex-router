/**
 * apex-agents — sub-agents for pi (DESIGN-pi-subagents.md P2/P3).
 *
 * Tools: agent_spawn, agent_status, agent_wait, agent_cancel, agent_result.
 * A job is a separate `pi --mode json -p` process (or `apex-router xval` for the xval agent) with its own context.
 * agent_spawn returns at once. The parent gets a message when the job ends, so it never polls with sleep.
 * Each job ends in a known state: done, failed, killed, timed_out(idle), timed_out(wall), killed(cost).
 * Cost: at 85 % of max_cost the child gets one "write the final report now" message and new tool calls are
 * blocked; the hard stop killed(cost) is at 110 %. A clean end after that is "done" with capped: true.
 * Briefs and the child system prompt use ASD-STE100 (apex-router default format).
 *
 * Env: APEX_AGENT_CAP (4), APEX_AGENTS_KILL_ON_EXIT=1. Nesting: a child gets APEX_AGENT_MAX_DEPTH from its agent
 * definition only (max_depth; default leaf), never from the parent env; hard ceiling depth 3.
 */
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve as resolvePath } from "node:path";
import { fileURLToPath } from "node:url";
import { Type } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { matchesKey, truncateToWidth, visibleWidth } from "@earendil-works/pi-tui";

import { loadAgents, THINKING, type AgentDef } from "./lib/agentdefs.ts";
import { childCostCap, childSelfSteer, codeHash, costAdviceLine, effectiveMaxCost, FINAL, GIT_META_TIMEOUT_MS, JobManager, runGit, softCapGate, spawnGate, STALE_CODE_NOTE, makeTurnSteer, parentSessionOf, withEvidence, withPolicy, XCLASS_HELP, type Meta } from "./lib/agents.ts";
import { briefAdvice, briefSize, type BriefSize } from "./lib/briefsize.ts";
import { InboxOverlay, InboxStore, makeCliRunner, overlayOptionsFor, REFRESH_MS, startPoller, TOGGLE_KEY, widgetLine, widgetText, type TuiFns } from "./lib/inbox.ts";
import { DEFAULT_ROUTE_TABLE, legacyRoute, notesNote, pickNotesArm, pickRouteArm, pickThinkArm, pickToolArm, pickTurnArm, routeNote, thinkNote, toolNote, turnNote, type NotesResult, type RouteInput, type RouteResult, type RouteTable, type ThinkResult, type ToolResult, type TurnResult } from "./lib/routearm.ts";
import { notesPrompt, notesRepo, readNotesSelection } from "./lib/notes.ts";
import { newestWorkerModel, pickReviewer, reviewerNote, type ReviewerResult } from "./lib/reviewer.ts";
import { NoticeGate, noticeText } from "./lib/notice.ts";
import { loadRouteTable } from "./lib/routetable.ts";
import { loadHelperRoutes, pickHelperRoute, type HelperRouteSelection } from "./lib/helperpolicy.ts";
import { helperPolicyDigest, makeHelperRouteRecord, writeHelperRouteRecord } from "./lib/helperrecord.ts";
import { predictBrief, type Prediction } from "./lib/routeclassifier.ts";
import { briefText, rulesText, steEnabled } from "./lib/ste.ts";

const MAX_WAIT_S = 600;
// C1b: pi loads an extension once per session. Hash the code at load; agent_spawn warns when the files changed.
const HERE = dirname(fileURLToPath(import.meta.url));
const CODE_FILES = [join(HERE, "apex-agents.ts"), join(HERE, "lib", "agents.ts"), join(HERE, "lib", "routearm.ts"), join(HERE, "lib", "briefsize.ts"), join(HERE, "lib", "routetable.ts"), join(HERE, "lib", "routeclassifier.ts"), join(HERE, "lib", "toollimit.ts"), join(HERE, "lib", "notes.ts"), join(HERE, "lib", "reviewer.ts"), join(HERE, "lib", "helperpolicy.ts"), join(HERE, "lib", "helperrecord.ts")];
const LOAD_HASH = codeHash(CODE_FILES);
// A bad depth value (junk, NaN, negative, fraction) counts as "at the ceiling": it can never spawn.
const depth = () => {
	const n = Number(process.env.APEX_AGENT_DEPTH ?? "0");
	return Number.isInteger(n) && n >= 0 ? n : 3;
};
// Clamp: a bad or huge env value never allows more than 3 levels.
const maxDepth = () => {
	const n = Number(process.env.APEX_AGENT_MAX_DEPTH ?? "1");
	return Number.isInteger(n) && n >= 0 ? Math.min(n, 3) : 1;
};

/** Value of a flag in the child argv (the model and thinking the job really uses). */
const argOf = (argv: string[], flag: string): string | undefined => {
	const i = argv.indexOf(flag);
	return i >= 0 ? argv[i + 1] : undefined;
};

const text = (t: string, details: Record<string, unknown> = {}) => ({ content: [{ type: "text" as const, text: t }], details });

function line(m: Meta): string {
	const secs = Math.round(((m.ended ?? Date.now()) - (m.started ?? m.created)) / 1000);
	const age = m.last_event ? Math.round((Date.now() - m.last_event) / 1000) : null;
	return `${m.id} ${m.agent} ${m.state}${m.reason ? ` (${m.reason})` : ""} · ${secs}s · ${m.usage.turns} turns · $${m.usage.cost.toFixed(3)}`
		+ (m.state === "running" && age !== null ? ` · last event ${age}s ago` : "")
		+ (m.state === "running" && m.last_tool ? ` · now: ${m.last_tool.slice(0, 80)}` : "");
}

/** `notes`: the notes text of lib/notes.ts notesPrompt ("" for each job that is not a pi worker). */
function systemPrompt(def: AgentDef, notes = ""): string {
	return [def.prompt, steEnabled() ? rulesText() : "", notes, "Give your final answer as the last message. Keep it short. The parent agent reads only the final message."]
		.filter(Boolean).join("\n\n");
}

function worktree(cwd: string, id: string): string {
	const dir = join(homedir(), ".apex-router", "pi-jobs-wt", id);
	mkdirSync(join(homedir(), ".apex-router", "pi-jobs-wt"), { recursive: true });
	execFileSync("git", ["-C", cwd, "worktree", "add", "-q", "-b", `apexjob/${id}`, dir, "HEAD"], { stdio: "pipe" });
	return dir;
}

/** Child side of the cost soft cap (A1). The parent manager writes <job dir>/steer.json at 85 % of max_cost.
 *  C1a: the child also sums its own assistant cost and writes the same steer.json at 85 % of APEX_AGENT_MAX_COST
 *  (a parent with old code never writes it). F1: dir and budget come from childCostCap (old parents pass only
 *  APEX_AGENT_JOB; the budget then comes from meta.json, read once here). This child then blocks every new tool
 *  call (the block reason tells the model to report) and steers the model once. Runs in every job child, also a
 *  leaf, so it is wired before the depth return. */
function costSoftCap(pi: ExtensionAPI) {
	const { dir, maxCost } = childCostCap(process.env);
	if (!dir) return;
	let spent = 0;
	let selfSteered = false;
	if (maxCost !== undefined) {
		pi.on("message_end", async event => {
			const msg = event.message as { role?: string; usage?: { cost?: { total?: number } } };
			if (msg?.role !== "assistant") return;
			spent += msg.usage?.cost?.total ?? 0;
			if (!selfSteered) selfSteered = childSelfSteer(dir, spent, maxCost, Date.now());
		});
	}
	let steered = false;
	pi.on("tool_call", async () => {
		const g = softCapGate(dir, steered);
		if (!g.block) return;
		if (g.steer) {
			steered = true;
			try {
				pi.sendMessage({ customType: "apex-cost-cap", content: g.reason, display: true }, { deliverAs: "steer" });
			} catch {
				/* the block reason alone still reaches the model */
			}
		}
		return { block: true, reason: g.reason };
	});
}

/** Child side of the turn arm (lib/routearm.ts pickTurnArm, lib/agents.ts makeTurnSteer). Only a "turn-steer" child
 *  has APEX_AGENT_TURN_STEER. At that turn it writes <job dir>/turn_steer.json and sends one steer, one time. It never
 *  blocks a tool call. Runs in every job child, also a leaf, so it is wired before the depth return. */
function turnSteer(pi: ExtensionAPI) {
	const onMessage = makeTurnSteer(process.env, content => {
		pi.sendMessage({ customType: "apex-turn-check", content, display: true }, { deliverAs: "steer" });
	});
	if (!onMessage) return;
	pi.on("message_end", async event => onMessage(event.message));
}

export default function (pi: ExtensionAPI) {
	costSoftCap(pi);
	turnSteer(pi);
	// A sub-agent at the depth limit gets no tools and no manager: it cannot start jobs or take a parent's messages.
	if (depth() >= maxDepth()) return;
	let jobs: JobManager | null = null;
	const waiting = new Map<string, number>(); // job id -> active waits; a waited job gets its result from the wait, not a push
	const holdWait = async <T>(ids: string[], fn: () => Promise<T>): Promise<T> => {
		ids.forEach(id => waiting.set(id, (waiting.get(id) ?? 0) + 1));
		try {
			return await fn();
		} finally {
			ids.forEach(id => (waiting.get(id)! <= 1 ? waiting.delete(id) : waiting.set(id, waiting.get(id)! - 1)));
		}
	};

	// In a run, the notice waits for the settle of the run; a result that agent_wait or agent_result gave to the model
	// gets no notice (lib/notice.ts: 100 of 257 notices in 14 days were late and each started one more turn).
	const gate = new NoticeGate<Meta>((ms, trigger) => {
		// size budget for all jobs of the message (lib/notice.ts noticeText); 1 to 3 jobs keep the old text
		const content = noticeText(ms.map(m => ({ status: `Sub-agent job ${line(m)}`, text: jobs?.result(m.id)?.text, id: m.id })));
		pi.sendMessage(
			// one message for all jobs of the call: 2 messages ask for 2 runs (xval stgi P1). details.id = the first job (as before for one job)
			{ customType: "apex-agent-done", content, display: true, details: { id: ms[0].id, state: ms[0].state, ids: ms.map(m => m.id) } },
			{ deliverAs: "followUp", triggerTurn: trigger },
		);
		for (const m of ms) jobs?.markDelivered(m.id); // sent: now the parent session holds the notice
	});
	const notify = (m: Meta) => {
		if (waiting.has(m.id)) return; // a waited job gets its result from the wait
		gate.notify(m);
	};
	pi.on("agent_start", async () => gate.runStart());
	pi.on("agent_settled", async event => {
		gate.settled((event as { aborted?: boolean })?.aborted === true);
	});

	// The manager notifies only the jobs it owns (it started them, or adopted them after their owner ended).
	const manager = () => (jobs ??= new JobManager({ cap: Number(process.env.APEX_AGENT_CAP ?? "4"), onDone: notify }));

	pi.on("session_start", async () => {
		manager().adopt(); // jobs of a pi process that ended (restart): continue to watch them and deliver their results
	});
	pi.on("session_shutdown", async () => {
		if (!jobs) return;
		if (process.env.APEX_AGENTS_KILL_ON_EXIT === "1") for (const m of jobs.managed()) if (!FINAL.has(m.state)) await jobs.cancel(m.id);
		jobs.stop();
		jobs = null;
	});

	const agentNames = () => loadAgents().map(a => `${a.name}: ${a.description}`).join("\n");

	pi.registerTool({
		name: "agent_spawn",
		label: "Spawn sub-agent",
		description: `Start a sub-agent with its own context. Returns a job id at once. You get a message when the job ends: do not poll with sleep.\nAgents:\n${agentNames()}\nWrite the task as an ASD-STE100 brief:\n${briefText()}`,
		promptSnippet: "Start a sub-agent job (own context, background, deadline, cancel)",
		promptGuidelines: [
			"Use agent_spawn to delegate an independent task. Use agent_wait or the completion message to get the result; do not use bash sleep loops, nohup pi -p, or nohup codex exec.",
			"Use agent_spawn with agent=xval for an independent review (a model of another family than the author) instead of running codex exec in bash.",
			"Before an xval, pick the task class (cross-validate-codex skill, Step 0) and set xclass. X0 (read-only, local) and X1 (one reversible write on one fixed object of a test box) get no xval. X2 gets 1 round, and round 2 only after a P1. X3 gets a maximum of 3 rounds. No open P1 = GO.",
		],
		parameters: Type.Object({
			task: Type.String({ description: "The brief, in ASD-STE100 (TASK / CONTEXT / STEPS / LIMITS / RESULT)" }),
			agent: Type.Optional(Type.String({ description: "scout | worker | reviewer | xval | a name from ~/.pi/agent/agents" })),
			cwd: Type.Optional(Type.String()),
			worktree: Type.Optional(Type.Boolean({ description: "run in a new git worktree on branch apexjob/<id>" })),
			model: Type.Optional(Type.String()),
			provider: Type.Optional(Type.String()),
			thinking: Type.Optional(Type.String({ description: "off | minimal | low | medium | high | xhigh (default: the agent's, else yours)" })),
			timeout_s: Type.Optional(Type.Number({ description: "wall-clock limit (default 3600)" })),
			idle_s: Type.Optional(Type.Number({ description: "no-event limit (default 900; keep above the child's bash timeout)" })),
			max_cost: Type.Optional(Type.Number({ description: "cost budget in USD: at 85 % the job must write its final report; hard stop above 110 %. Not for agent=xval (no USD usage)" })),
			wait_s: Type.Optional(Type.Number({ description: "wait up to this many seconds for the result (max 600); 0 = background" })),
			override: Type.Optional(Type.String({ description: "reason (10 characters or more) to pass one spawn-gate refusal (pending branches, open decisions, xval review rounds, xval task class); recorded in meta.json" })),
			xclass: Type.Optional(Type.String({ description: "agent=xval only, necessary: task class X2 (1 round, round 2 only after a P1) or X3 (not reversible or wide: maximum 3 rounds). X0 and X1 work gets no xval" })),
		}),
		async execute(_id, p, signal, _onUpdate, ctx: ExtensionContext) {
			if (depth() >= maxDepth()) return text(`agent_spawn refused: this is a sub-agent at depth ${depth()} (max ${maxDepth()}). Do the task yourself.`);
			const def = loadAgents().find(a => a.name === (p.agent ?? "worker"));
			if (!def) return text(`Unknown agent "${p.agent}". Agents:\n${agentNames()}`);
			let cwd = p.cwd ? resolvePath(p.cwd.replace(/^~(?=$|\/)/, homedir())) : ctx.cwd;
			if (!existsSync(cwd) || !statSync(cwd).isDirectory()) return text(`agent_spawn refused: cwd ${cwd} is not a folder.`);
			if (p.thinking && !THINKING.has(p.thinking)) return text(`agent_spawn refused: thinking must be one of ${[...THINKING].join(", ")}.`);
			const kind = def.kind ?? "pi";
			// Spawn gates (owner order 2026-10-27): before the worktree, so a refusal leaves no branch. Fail open.
			const xclass = kind === "xval" ? (p.xclass ?? "").trim().toUpperCase() : undefined;
			if (kind === "xval" && !xclass) return text(`agent_spawn refused: an xval needs a task class. ${XCLASS_HELP}`, { refused: "xclass" });
			const gate = spawnGate({ agent: def.name, kind, cwd, override: p.override, ...(xclass ? { xclass } : {}) });
			if (!gate.allow) return text([gate.message, ...gate.warnings].join("\n"), { refused: "spawn_gate" });
			if (p.worktree) {
				try {
					cwd = worktree(cwd, `${Date.now().toString(36)}`);
				} catch (e) {
					return text(`worktree failed: ${(e as Error).message}`);
				}
			}
			const place = gate.head; // xval: record the branch the gate counted (also with worktree), so rounds add up
			const budget = effectiveMaxCost(kind, p.max_cost); // M1: no silent budget on xval
			// Route arm (A/B test, lib/routearm.ts). D8: a failure never stops the spawn; it gives the old behaviour.
			const routeIn: RouteInput = {
				agent: def.name, kind, callerModel: p.model, callerProvider: p.provider, callerThinking: p.thinking,
				defModel: def.model, defProvider: def.provider, defThinking: def.thinking,
				parentModel: ctx.model?.id, parentProvider: ctx.model?.provider, parentThinking: ctx.thinkingLevel,
				task: p.task, random: Math.random(), env: process.env,
			};
			let table: RouteTable = DEFAULT_ROUTE_TABLE; // route_arms in ~/.apex-router/models.json; a failure gives the built-in table
			try {
				table = loadRouteTable();
			} catch {
				table = DEFAULT_ROUTE_TABLE;
			}
			let route: RouteResult;
			let helperSelection: HelperRouteSelection | undefined;
			let legacyModel: string | undefined;
			try {
				// Opt-in task tiers use the existing route draw. No valid available candidate keeps the existing route policy.
				route = pickHelperRoute(routeIn, loadHelperRoutes(), (provider, model) => ctx.modelRegistry.find(provider, model), selection => { helperSelection = selection; })
					?? pickRouteArm(routeIn, table);
				legacyModel = legacyRoute(routeIn).model;
			} catch {
				helperSelection = undefined;
				legacyModel = p.model ?? def.model ?? (kind === "xval" ? undefined : ctx.model?.id);
				route = {
					arm: "error", eligible: false, model: legacyModel,
					provider: p.provider ?? def.provider ?? (kind === "xval" ? undefined : ctx.model?.provider),
					thinking: kind === "xval" ? undefined : (p.thinking ?? def.thinking ?? ctx.thinkingLevel),
				};
			}
			// xval reviewer (lib/reviewer.ts): the reviewer family must not be the family of the author. A GPT author
			// (newest worker job in this cwd, else the parent) gets model_opus; a caller model wins. A failure gives the
			// GPT default of today. No random number: the other draws do not change.
			let reviewer: ReviewerResult | undefined;
			if (kind === "xval") {
				try {
					let workerModel: string | undefined;
					try {
						workerModel = newestWorkerModel(manager().list(), cwd);
					} catch {
						workerModel = undefined;
					}
					reviewer = pickReviewer({ callerModel: p.model, parentModel: ctx.model?.id, workerModel, defModel: def.model, table });
				} catch {
					reviewer = pickReviewer({ defModel: def.model });
				}
				route = { ...route, model: reviewer.model };
				legacyModel = reviewer.model; // the route note is for the A/B arm only; reviewerNote tells the reviewer
			}
			// Thinking arm (A/B test, lib/routearm.ts): a second, independent random number. A failure keeps the thinking.
			let think: ThinkResult;
			try {
				think = pickThinkArm({ agent: def.name, kind, callerThinking: p.thinking, thinking: route.thinking, random: Math.random(), env: process.env }, table);
			} catch {
				think = { arm: "error", thinking: route.thinking };
			}
			// Turn arm (A/B test, lib/routearm.ts): a third, independent random number. A failure gives "error" (no steer).
			let turnArm: TurnResult;
			try {
				turnArm = pickTurnArm({ agent: def.name, kind, random: Math.random(), env: process.env }, table);
			} catch {
				turnArm = { arm: "error" };
			}
			// Tool arm (A/B test, lib/routearm.ts): a fourth, independent random number, drawn after the other three, so
			// it changes no other draw. A failure gives "error" (no limit).
			let toolArm: ToolResult;
			try {
				toolArm = pickToolArm({ agent: def.name, kind, random: Math.random(), env: process.env }, table);
			} catch {
				toolArm = { arm: "error" };
			}
			// Notes arm (A/B test, lib/routearm.ts, lib/notes.ts): a fifth, independent random number, drawn after the tool arm,
			// so it changes no other draw. Only a pi worker reads its repo notes. A failure gives "none" and no notes.
			// The note text goes to the system prompt only: meta.json gets the arm and the count.
			let notesArm: NotesResult = { arm: "none", n: 0 };
			let notesLines: string[] = [];
			let notesStale = 0;
			let jobRepo: string | undefined;
			let notesOk = false; // true only when the repo is known and the notes reader did not fail
			try {
				const r5 = Math.random();
				if (kind === "pi" && def.name === "worker") {
					const notesDeadline = Date.now() + 1500;
					jobRepo = notesRepo(cwd, runGit, Math.min(GIT_META_TIMEOUT_MS, 1500));
					const read = jobRepo ? readNotesSelection(jobRepo, process.env, {
						task: p.task, cwd, git: runGit, deadlineMs: notesDeadline,
					}) : null;
					notesOk = read !== null;
					notesLines = read?.lines ?? [];
					notesStale = read?.stale ?? 0;
				}
				notesArm = pickNotesArm({ agent: def.name, kind, repo: jobRepo, notes: notesLines.length, random: r5, env: process.env }, table);
			} catch {
				notesArm = { arm: "none", n: 0 };
				notesOk = false;
			}
			let notesText = "";
			try {
				// a reader failure (or no repo) changes nothing in the system prompt: no notes and no NOTE request (xval dcfq P2)
				notesText = notesOk ? notesPrompt(kind, def.name, notesArm.arm, notesLines) : "";
				if (!notesOk) notesArm = { arm: "none", n: 0 };
			} catch {
				notesArm = { arm: "none", n: 0 };
				notesText = "";
			}
			// Brief size (lib/briefsize.ts): counts for meta.json and one advice line. A failure never stops the spawn.
			let brief: BriefSize | undefined;
			try {
				if (kind === "pi") brief = briefSize(p.task);
			} catch {
				brief = undefined;
			}
			// Local brief classifier (lib/routeclassifier.ts), SHADOW MODE: recorded in meta.json, used by no decision.
			// Loopback only, 400 ms limit. A failure gives no fields and never stops the spawn.
			let pred: Prediction | null = null;
			try {
				if (kind === "pi") pred = await predictBrief(def.name, p.task);
			} catch {
				pred = null;
			}
			const m = manager().spawn({
				task: kind === "xval" ? withPolicy(withEvidence(p.task), xclass) : p.task, agent: def.name, kind, cwd,
				gate_override: gate.override,
				...(xclass ? { xclass } : {}),
				...(kind === "xval" && place ? { repo: place.repo, branch: place.branch, head: place.head } : {}),
				...(kind === "pi" && jobRepo ? { repo: jobRepo } : {}),
				notes_arm: notesArm.arm, notes_n: notesArm.n, notes_stale: notesStale,
				model: route.model, provider: route.provider, thinking: think.thinking, think_arm: think.arm, turn_arm: turnArm.arm, tool_arm: toolArm.arm,
				route_arm: route.arm, route_eligible: route.eligible, parent_model: ctx.model?.id,
				...parentSessionOf(ctx.sessionManager),
				...(brief ? { brief_steps: brief.steps, brief_chars: brief.chars } : {}),
				...(pred ?? {}),
				...(reviewer ? { review_backend: reviewer.backend, review_author_family: reviewer.author_family } : {}),
				maxDepth: def.kind === "xval" ? undefined : def.max_depth,
				tools: def.tools, systemPrompt: def.kind === "xval" ? undefined : systemPrompt(def, notesText),
				timeout_s: p.timeout_s, idle_s: p.idle_s, max_cost: budget.maxCost,
			});
			try {
				if (helperSelection) {
					const record = makeHelperRouteRecord({
						policy_sha256: helperPolicyDigest(helperSelection.policy),
						code_sha256: LOAD_HASH,
						tier: helperSelection.tier,
						eligible_candidates: helperSelection.eligibleCandidates,
						selected_probability: helperSelection.selectedProbability,
						selected_index: helperSelection.selectedIndex,
						policy_selected: helperSelection.selected,
						selected: { model: argOf(m.argv, "--model"), provider: argOf(m.argv, "--provider"), thinking: argOf(m.argv, "--thinking") },
					});
					if (record) void writeHelperRouteRecord(manager().root, m.id, record);
				}
			} catch {
				// Evidence failure must not hide the job that already started.
			}
			const advice0 = m.kind === "pi" ? costAdviceLine(m.max_cost, m.agent, argOf(m.argv, "--model"), argOf(m.argv, "--thinking")) : "";
			const stale = codeHash(CODE_FILES) !== LOAD_HASH ? STALE_CODE_NOTE : ""; // C1b: warn only; no reload, no block
			const routeLine = routeNote(route, legacyModel); // D7: only when the arm changed the model
			const briefLine = briefAdvice(def.name, kind, brief); // never refuses; "" for a small brief
			const thinkLine = thinkNote(think);
			const turnLine = turnNote(turnArm);
			const toolLine = toolNote(toolArm);
			const notesLine = notesNote(notesArm);
			const reviewerLine = reviewer ? reviewerNote(reviewer) : "";
			const advice = [routeLine, reviewerLine, thinkLine, turnLine, toolLine, notesLine, briefLine, advice0, budget.note, stale, ...gate.warnings].filter(Boolean).join("\n");
			const wait = Math.min(Math.max(p.wait_s ?? 0, 0), MAX_WAIT_S);
			if (wait > 0) {
				const [r] = await holdWait([m.id], () => manager().wait([m.id], wait * 1000, "all", signal));
				if (r && FINAL.has(r.state)) return text(manager().result(m.id)!.text + (advice ? `\n${advice}` : ""), { id: m.id, state: r.state });
				return text(`Job still runs after ${wait}s: ${line(r ?? m)}. You get a message when it ends.${advice ? `\n${advice}` : ""}`, { id: m.id });
			}
			const oneShot = ctx.mode === "print" || ctx.mode === "json";
			const next = oneShot
				? "This run is non-interactive (-p): it ends when you stop, so no completion message can arrive. Call agent_wait on this job before your final answer."
				: "You get a message when it ends. Use agent_wait to block with a limit.";
			return text(`Started ${line(m)}${p.worktree ? `\nworktree: ${cwd}` : ""}${advice ? `\n${advice}` : ""}\n${next}`, { id: m.id });
		},
	});

	pi.registerTool({
		name: "agent_status",
		label: "Sub-agent status",
		description: "Show the state of one sub-agent job, or of all jobs: state, time, turns, cost, last event, current tool.",
		parameters: Type.Object({ job_id: Type.Optional(Type.String()) }),
		async execute(_id, p) {
			const ms = manager().status(p.job_id);
			return text(ms.length ? ms.slice(-20).map(line).join("\n") : "No jobs.");
		},
	});

	pi.registerTool({
		name: "agent_wait",
		label: "Wait for sub-agents",
		description: `Wait for jobs to end, with a time limit (max ${MAX_WAIT_S}s). mode all (default) or any. Returns the states and, for ended jobs, the results.`,
		parameters: Type.Object({
			job_ids: Type.Array(Type.String()),
			timeout_s: Type.Number({ description: `max ${MAX_WAIT_S}` }),
			mode: Type.Optional(Type.String({ description: "all | any" })),
		}),
		async execute(_id, p, signal) {
			const ms = await holdWait(p.job_ids, () => manager().wait(p.job_ids, Math.min(p.timeout_s, MAX_WAIT_S) * 1000, p.mode === "any" ? "any" : "all", signal));
			for (const m of ms) if (FINAL.has(m.state)) {
				gate.markDelivered(m.id);
				manager().markDelivered(m.id);
			}
			const body = ms.map(m => (FINAL.has(m.state) ? `${manager().result(m.id)!.text.slice(0, 20_000)}` : line(m))).join("\n\n---\n\n");
			return text(body || "No such jobs.");
		},
	});

	pi.registerTool({
		name: "agent_cancel",
		label: "Cancel sub-agent",
		description: "Stop a job and every process it started (SIGTERM, then SIGKILL after 10 s). The session stays resumable.",
		parameters: Type.Object({ job_id: Type.String() }),
		async execute(_id, p) {
			const m = await manager().cancel(p.job_id);
			if (m && !FINAL.has(m.state) && !manager().manages(m)) return text(`Not cancelled: job ${m.id} belongs to another live pi session (pid ${m.parent_pid}). Cancel it there.`);
			return text(m ? line(m) : `No job ${p.job_id}.`);
		},
	});

	pi.registerTool({
		name: "agent_result",
		label: "Sub-agent result",
		description: "Get the final answer of a job (max 50 KB), the result file path and the resume command.",
		parameters: Type.Object({ job_id: Type.String() }),
		async execute(_id, p) {
			const r = manager().result(p.job_id);
			if (r && FINAL.has(r.meta.state)) {
				gate.markDelivered(r.meta.id);
				manager().markDelivered(r.meta.id);
			}
			return text(r ? `${r.text}\n\nresult file: ${r.path}` : `No job ${p.job_id}.`);
		},
	});

	// ---- Agent inbox (docs/design/AGENTS-INBOX.md section 6): overlay, shortcut, widget ----
	// Data only from `apex-router agents --json` (execFile, no shell, 3 s, 2 MiB). One CLI call in flight at most.
	const TUI: TuiFns = { matchesKey: (d, k) => matchesKey(d, k as Parameters<typeof matchesKey>[1]), truncateToWidth, visibleWidth };
	const inbox = new InboxStore({ run: makeCliRunner() });
	let uiCtx: ExtensionContext | undefined;
	let stopPoll: (() => void) | undefined;
	let widgetKey = "";
	let closeOverlay: (() => void) | undefined;
	const paintWidget = () => {
		const ui = uiCtx?.ui;
		if (!ui) return;
		const w = widgetText(inbox);
		const k = w ? `${w.tone}|${w.text}` : "";
		if (k === widgetKey) return;
		widgetKey = k;
		try {
			ui.setWidget("apex-inbox", w ? (_tui, theme) => ({ render: (width: number) => widgetLine(w, theme, TUI, width), invalidate: () => {} }) : undefined);
		} catch {
			/* a stale ctx after a session change: the next session_start sets a new one */
		}
	};
	pi.on("session_start", async (_e, ctx) => {
		if (!ctx.hasUI) return;
		uiCtx = ctx;
		widgetKey = "";
		stopPoll?.();
		// Refresh every 5 s; no call while pi streams (isIdle false). The poller never starts a second call.
		stopPoll = startPoller({ store: inbox, intervalMs: REFRESH_MS, isBusy: () => !ctx.isIdle(), onUpdate: paintWidget });
	});
	pi.on("session_shutdown", async () => {
		stopPoll?.();
		stopPoll = undefined;
		closeOverlay?.();
		try {
			uiCtx?.ui.setWidget("apex-inbox", undefined);
		} catch {
			/* ignore */
		}
		uiCtx = undefined;
		widgetKey = "";
	});

	/** Open the inbox overlay; the same key (or /agents) closes it. Never throws into pi. */
	const openInbox = async (ctx: ExtensionContext): Promise<void> => {
		if (closeOverlay) return closeOverlay();
		void inbox.refresh().then(paintWidget);
		let overlayTimer: ReturnType<typeof setInterval> | undefined;
		try {
			await ctx.ui.custom<void>(
				(tui, theme, _kb, done) => {
					const o = new InboxOverlay({
						store: inbox, theme, tui: TUI, toggleKey: TOGGLE_KEY,
						rows: () => tui.terminal.rows,
						requestRender: () => tui.requestRender(),
						onClose: () => done(undefined),
					});
					closeOverlay = () => done(undefined);
					// While open: refresh every 5 s also during streaming (one bounded call; the chat does not wait).
					overlayTimer = setInterval(() => void inbox.refresh().then(() => (paintWidget(), tui.requestRender())), REFRESH_MS);
					overlayTimer.unref?.();
					void inbox.refresh().then(() => tui.requestRender());
					// The left edge only when the panel does not take the whole terminal width.
					return {
						render: (width: number) => o.renderFramed(width, width < (tui.terminal.columns || process.stdout.columns || width)),
						handleInput: (data: string) => o.handleInput(data),
						invalidate: () => o.invalidate(),
					};
				},
				{ overlay: true, overlayOptions: overlayOptionsFor(() => process.stdout.columns || 80) },
			);
		} catch (e) {
			ctx.ui.notify(`Inbox not loaded: ${(e as Error)?.message ?? e}`, "warning");
		} finally {
			if (overlayTimer) clearInterval(overlayTimer);
			closeOverlay = undefined;
		}
	};

	pi.registerShortcut(TOGGLE_KEY, {
		description: "Agent inbox (open / close)",
		handler: ctx => {
			void openInbox(ctx); // do not wait: the overlay stays open until Esc or the same key
		},
	});

	pi.registerCommand("agents", {
		description: "Agent inbox: running / needs you / done (ctrl+shift+a). Without a UI: list sub-agent jobs",
		handler: async (_a, ctx) => {
			if (ctx.hasUI) {
				void openInbox(ctx);
				return;
			}
			const ms = manager().status();
			ctx.ui.notify(ms.length ? ms.slice(-20).map(line).join("\n") : "No jobs.", "info");
		},
	});
}
