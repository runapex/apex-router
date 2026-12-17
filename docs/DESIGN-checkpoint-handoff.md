# DESIGN: checkpoint and hand-off for long pi sub-agent jobs

Status: design only, no code. Base: `main` at `9913195`. Date: 2026-12-17.

Number marks: **[M: source]** = measured. **[A]** = assumption. **[C]** = computed from measured numbers.

## 1. Data

### 1.1 Worker outcome by turns

Source: `~/.apex-router/labels/job_outcomes.jsonl`, 842 worker rows on 2026-12-17 (the brief counted 818).

| Turns | Jobs | Success rate |
|---|---|---|
| 1-15 | 105 | 0.56 |
| 16-30 | 148 | 0.55 |
| 31-60 | 292 | 0.51 |
| 61-100 | 222 | 0.31 |
| 101+ | 75 | 0.19 |

Jobs above 40 turns: 476, success 0.34, 416 of them difficulty 3 [M: labels]. The cost share (57 %) and cost per success ($19, $144) come from the brief [M: brief].

### 1.2 Five long jobs

Jobs: `wnyh`, `njgz`, `2agt`, `ufq3`, `qtua` (worker, model `it-entra-claude-fable-5-2`, 133 to 215 turns). Labels: 0 success, 3 partial, 2 fail. Counts only. [M: meta.json, events.jsonl]

| Measure | Range over 5 jobs |
|---|---|
| Tool calls that are `bash` | 127 to 215 (91 % to 100 %) |
| bash: search or list (`rg`, `grep`, `find`, `ls`) | 66 to 121 |
| bash: file read (`cat`, `sed -n`, `head`, `tail`) | 28 to 47 |
| Same file read again through bash | 13 to 58 |
| `sleep` total in commands | 0 to 1,045 s |
| Context at turn 1 / turn 40 | 10.9K to 12.3K / 196K to 251K tokens |
| Context growth, turns 1-40 | 4.7K to 6.2K tokens per turn |
| pi compaction | 1 per job, at turn 60 to 84 |
| Cost share after turn 40 | 0.62 to 0.81 |

Search and re-reads take most turns. Waits do not.

### 1.3 Cost per turn

Means of the 5 jobs, USD per turn [M: events.jsonl usage.cost]:

| Turns | Cache read | Cache write | Output | Total |
|---|---|---|---|---|
| 1-40 | 0.035 | 0.113 | 0.048 | 0.197 |
| 41+ | 0.050 | 0.062 | 0.066 | 0.178 |

Measured price ratios on fable: write 2.0, output 5.0, cache read 0.025 of input [M: usage.cost / tokens].

**Finding.** The cost per turn does not rise after turn 40. Cache write and output are 0.68 to 0.79 of the cost [M]. A long job is expensive because it has many turns at low success, not because of the context re-read. So a hand-off pays only through fewer turns or a higher success rate. The A/B test (section 4) must show this.

## 2. Design

### 2.1 Checkpoint file

| Item | Value |
|---|---|
| Path | `<job dir>/checkpoint.json`; a copy `checkpoint.s<n>.json` at each hand-off |
| Writer | The child, only through a new tool `job_checkpoint` (atomic write) |
| When | After each step of the brief (system prompt rule), and once after the hand-off steer |
| Limit | 8 KB [A]; the tool refuses a larger one |

Format (version 1):

```json
{ "v": 1, "segment": 0, "at": 0, "turn": 37,
  "steps": [{ "n": 1, "state": "done|partial|open", "note": "<= 120 chars" }],
  "files": ["<paths changed>"], "commits": ["<sha>"],
  "facts": ["<= 20 lines, <= 160 chars each"],
  "bg": [{ "pid": 123, "cmd": "<= 80 chars" }],
  "next": "<= 300 chars" }
```

No checkpoint text goes into `meta.json` or labels.

### 2.2 Trigger

Fire at the first of:

1. Turns in this segment `>= HANDOFF_TURNS = 40`.
2. Context tokens of the last assistant message `>= HANDOFF_CTX = 200_000`.

Reasons:

| Signal | Decision | Reason |
|---|---|---|
| Turns | primary | Success falls after 60 turns [M: labels]. A 40-turn segment stays in the 31-60 band. The value is the same for each model. |
| Context | backup | Turn 40 is at 196K-251K [M]. Big tool results reach it earlier. |
| Cost | no | The soft cap uses cost. Cost per turn is flat [M], so cost follows turns. A cost value changes with the price class. |

The cost soft cap has priority. No hand-off after `soft_cap_at`.

### 2.3 Hand-off sequence

1. `JobManager.tick()` sees the trigger. It writes `steer.json` with `kind: "handoff"` and records `handoff_at`.
2. The child gate blocks every tool except `job_checkpoint`. The steer tells the model to write the checkpoint and a short hand-off report.
3. The child ends. `finish()` calls `handoffable()`, then `queueHandoff()`.
4. `queueHandoff()` sets the same job id to `queued` with a new session id `apexjob-<id>-s<n>`.
5. The new process starts with a fresh context. Usage, wall clock and budget stay cumulative.

One job id for the chain: `agent_wait`, `agent_result`, `agent_cancel` and notify do not change. The parent gets one notification.

### 2.4 Start of the next segment

The new task line holds, in this order:

| Part | Source |
|---|---|
| Fixed text: continue job `<id>`, segment n+1; do not repeat done steps | `HANDOFF_TASK` |
| Original brief, unchanged | `meta.task` |
| Checkpoint JSON | `checkpoint.json`, or the last final message (8 KB, marked "unchecked") when no valid checkpoint exists |
| Git state | Manager, bounded `runGit()`: branch, HEAD, `git status --porcelain` count and first 50 paths, `git diff --stat <spawn head>` |
| Background processes | `bg` pids that are still alive |

`meta.task` stays the original brief. The labeler judges the chain against it.

### 2.5 Limits and safe behaviour

| Case | Behaviour |
|---|---|
| Hand-offs | `HANDOFF_MAX = 2` (3 segments, 120 turns) [A]. The last segment has no trigger. |
| No progress | Stop the chain when a later segment adds no `done` step. |
| Wall clock | No hand-off when less than 600 s [A] stay. The clock counts from `first_started`. |
| Worktree | Same `cwd`. The manager never commits, stashes or resets. Uncommitted changes stay for the next segment. |
| Background process | The steer tells the child to stop it or list it in `bg`. Live `bg` pids go into the next task. |
| Open edit | The gate blocks only new calls; a running `edit` finishes. A half-done change is a `partial` step plus the git diff. The manager never reverts. |
| Cancel | A queued segment ends `killed`, existing path. |

## 3. Alternatives and cost model

Cost of one turn in input-price units `p`:
`p · (r·C + 2·n + 5·k)`. C = context read from cache, n = new tokens written, k = output tokens. r = 0.05 for opus [brief], 0.025 for fable [M].

| Option | Read term | Write term | Extra cost |
|---|---|---|---|
| One context (today) | C grows ~5.5K/turn to ~350K [M] | 2·n per turn | One compaction call |
| Hand-off at 40 | C resets to ~12K + brief + checkpoint | 2·n plus re-orientation in each segment | 1 checkpoint turn per step |
| Compaction inside the job | C until compaction, then the summary | 2·summary, once | Summary call reads all of C |
| Split by the caller | Like hand-off | Like hand-off | Parent turns at parent price; the cut is fixed before the work |

Break-even [C, from table 1.3]: a fresh segment saves 0.015 USD per turn of read on fable (0.050 - 0.035). With r = 0.05, the read saving doubles relative to the write term [C]. A first segment writes 0.051 more per turn (0.113 - 0.062). So on cost per turn alone, a hand-off loses when the next segment explores like a first segment. It pays if re-orientation stays under ~30 % (fable) or ~60 % (opus) of a first-segment write, or if it cuts turns.

Compaction inside the job is the cheapest change. Compaction at turn 60-84 did not prevent low success [M: 5 jobs]. A caller split needs no manager code but moves the planning cost to the parent model.

## 4. Measurement

| Item | Definition |
|---|---|
| Arm | `handoff_arm` = `handoff` or `control`, P = 0.5 at spawn, own random number. Eligible: `worker`, kind `pi`, `APEX_HANDOFF_AB != "0"`. |
| Analysis set | Jobs that reach the trigger in segment 0. The control arm records `handoff_would_at`, so both arms use the same set. |
| Primary | Success rate: `outcome == "success"` in `job_outcomes.jsonl`. |
| Secondary | Cost per success, turns, `killed(cost)` rate; stratify by `route_arm` and model |
| Minimum sample | 169 per arm: detects 0.34 → 0.49, alpha 0.05 two-sided, power 0.8 [C]. 373 per arm for +0.10 [C]. |
| Duration | 223 eligible jobs per 28 days [M: labels, 2026-11-19 to 2026-12-17]. 169 per arm takes about 6 weeks [C, same rate assumed]. |

Stop rule:

1. Make sure at least 90 % of eligible jobs have a label before a decision.
2. At each 50 jobs per arm: stop the hand-off arm if success is lower by 0.10 or more (Fisher one-sided p < 0.05) [A thresholds].
3. Stop it also if cost per eligible job is higher by 30 % or more [A].
4. At 169 per arm: keep the feature only if the success CI lower bound > 0 and cost per success is not higher. Else set `APEX_HANDOFF_AB=0`.

## 5. Implementation plan

### 5.1 Functions this design depends on (main)

`JobManager.tick`, `finish`, `resumable`, `queueResume`, `ingest`, `syncSteer`, `renderResult`, `spawn`; `resumeArgv`, `defaultArgv`, `childEnv`, `writeSteer`, `readSteer`, `softCapGate`, `childSelfSteer`, `headInfo`, `runGit`. The parallel job changes `finish`, `resumable`, `queueResume`, `renderResult` and the head fields. Rebase on it first. The resume check stays before the hand-off check.

### 5.2 Changes

| File | Function | Change |
|---|---|---|
| `integrations/pi/lib/handoff.ts` (new, pure) | `pickHandoffArm`, `handoffAction`, `validateCheckpoint`, `writeCheckpoint`, `handoffTask`, `handoffArgv` | Constants `HANDOFF_TURNS`, `HANDOFF_CTX`, `HANDOFF_MAX`, `CKPT_MAX_BYTES` |
| `lib/agents.ts` | `writeSteer` | Add `kind` (`soft_cap` default, `handoff`) |
| | `softCapGate` | Take `toolName`; `handoff` allows `job_checkpoint` |
| | `syncSteer` | `soft_cap_at` only for `kind: "soft_cap"` |
| | `childSelfSteer` | Cost steer replaces a `handoff` steer |
| | `ingest`, `tick` | Record `ctx_tokens`; call `handoffAction` after the cost check |
| | `finish`, new `handoffable`, `queueHandoff` | Chain logic, file renames |
| | `childEnv` | `APEX_AGENT_HANDOFF=1` for the arm; never inherit |
| | `renderResult` | One line: turns per segment |
| `apex-agents.ts` | new `checkpointTool` | Register `job_checkpoint` before the depth return |
| | `costSoftCap`, `systemPrompt`, `agent_spawn` | Pass `event.toolName`; checkpoint rule; pick and record the arm |
| `scripts/job_outcome_labels.py` | `pending` | Copy `handoff_arm`, `handoffs` into facts |
| `scripts/handoff_ab_report.py` (new) | `main` | Section 4 tables |

### 5.3 New `meta.json` fields

`handoff_arm`, `handoffs`, `segment_start_turns`, `handoff_at`, `handoff_reason` (`turns|context`), `handoff_would_at`, `handoff_stop` (`max|no_progress|wall|cost|no_checkpoint`), `ctx_tokens`, `checkpoint_writes`, `handoff_log` (per segment: turns, cost, head, dirty count, done steps, stale flag). No text.

### 5.4 Tests to write first (`node --test`, fake child)

1. `handoffAction`: 39 turns none; 40 turns or 200K context fire; none after the soft cap.
2. `validateCheckpoint`: refuses bad JSON, over 8 KB, no `v`.
3. `softCapGate`: `handoff` allows only `job_checkpoint`; `soft_cap` blocks it.
4. `syncSteer`: a `handoff` steer does not set `capped`.
5. Chain: same id, new session id, cumulative usage, one notification.
6. `HANDOFF_MAX`: the third segment gets no trigger.
7. No progress, short wall clock, soft cap: stop with the `handoff_stop` code.
8. Cancel between segments: `killed`, no new process.
9. Transient error after a hand-off steer: resume first.
10. `handoffTask`: brief, checkpoint, git state; `meta.task` unchanged.
11. Control arm: no tool, no steer, `handoff_would_at` set.

### 5.5 Failure modes

| Failure | Safe behaviour |
|---|---|
| No or bad checkpoint | Use the last final message, marked "unchecked"; `handoff_stop=no_checkpoint` after a second miss |
| Child ignores the steer | Tools stay blocked. The child ends with text. Normal hand-off. |
| `git` fails or times out | Hand off without git lines; add one warning line |
| Parent restart during a hand-off | `adopt()` takes the queued job |
| Old steer file at a segment start | `queueHandoff` renames it; `start()` deletes a stale `handoff` steer |
| Loop of hand-offs | `HANDOFF_MAX` and the no-progress rule |
| Any exception in hand-off code | Fall back to normal `finish()` (job ends `done`) |

## 6. Open questions for the owner

1. Data shows flat cost per turn. Do you accept success rate as the primary measure?
2. Do you accept `HANDOFF_TURNS = 40`, `HANDOFF_MAX = 2` and the 8 KB limit?
3. Run a cheaper arm first: compaction at about 200K context?
4. Do you accept 169 per arm (+0.15 effect), or must the test detect +0.10 (373 per arm, ~13 weeks)?
5. Must the child commit finished steps before a hand-off, or keep the "never commit" rule?

## Addendum (coordinator, 2026-12-17): cost for each turn on a wider sample

Source: `events.jsonl` of worker jobs with 81 turns or more (60 fable, 60 opus, 6 sonnet), token counts of each
`turn_end`, priced with the list prices of 2026-12-17. [M]

| Model | Turns 1-20 | 21-40 | 41-60 | 61-80 | 81-120 | Cost parts (output / cache read / cache write) |
|---|---|---|---|---|---|---|
| fable-5-2 | $0.138 | $0.135 | $0.153 | $0.148 | $0.140 | 33 % / 26 % / 41 % |
| opus-5-5 | $0.045 | $0.052 | $0.055 | $0.064 | $0.090 | 22 % / 38 % / 40 % |
| sonnet-5-5 (6 jobs) | $0.025 | $0.035 | $0.039 | $0.048 | $0.068 | 22 % / 32 % / 45 % |

1. On fable, the cost for each turn is flat. A fresh context saves no money there.
2. On opus and sonnet, a late turn costs about 2 times an early turn. A hand-off at turn 40 can save a part of
   the cache-read share (38 % and 32 %) of the later turns, minus the cost of the new start. The upper limit is
   small against the cost of a failed job.
3. A fable worker turn costs about 3 times an opus worker turn.
4. Decision of the coordinator: do not build the hand-off now. The first levers are fewer turns in each job
   (brief size advice, `wait_until`, no fable workers) and the thinking arm. Build the hand-off only if the
   success rate of jobs above 60 turns stays low after these changes. The design stays as a proposal.
