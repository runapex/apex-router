# Work store and reward learning (design and first slice)

Date: 2026-12-22. State: slice 1 is built. Slices 2 to 4 wait for owner decisions (section 7).

## 1. Owner orders

1. "apex-router needs to start accumulation of work that's been done before: notes, script, adjust over time, branching for different cases. that must help to reduce cost"
2. "we need introduce some rewards learning for agents as well"

## 2. Measured (all pi sessions of this machine)

USD values are price-table estimates.
Scope "14 days": messages with a time stamp in the last 14 days.
Scope "files": all calls of the 471 session files that changed in the last 14 days (a long session holds older calls).

| Item | Scope | Value |
|---|---|---|
| Assistant turns | 14 days | 21,935 |
| Cost | 14 days | USD 3,751 (USD 0.171 for each turn) |
| Job-done notices | 14 days | 257; 100 came after `agent_wait` gave the same result (USD 53.14 for the turns they started) |
| Bash calls | files | 22,727; 4,889 hold an inline script (11.6 M characters) |
| Inline scripts written again in the same masked form (3 or more calls, 2 or more sessions) | files | 33 forms, 217 calls, 0.15 M characters |
| Helper functions written again by name (`rep` 322 calls in 49 sessions, `walk`, `show`, `get`) | files | 86 names, 1,152 calls, 0.31 M characters |
| Brief lines used 10 or more times | files | 102 lines, 5.1 % of the brief characters |
| Worker jobs with an event log | 14 days (job folder time) | 146 jobs, 4,450 turns, USD 490 |
| Worker turns before the first file change | same jobs | 1,700 of 4,450 (0.38); the median job makes its first change at turn 8 of 23.5 |

## 3. What the numbers say

1. Characters are not the cost. The scripts that were written again are at most 0.46 M of 11.6 M inline characters (4 %).
2. Turns are the cost. Each turn reads the full context. A stored script helps when it changes a routine of many turns into one call.
3. The largest known block is the search phase of a worker: 38 % of its turns come before the first file change. Notes (facts of a repo, known faults) aim at this block. A script does not.
4. The late job-done notice was pure loss. It is corrected (section 4).

## 4. Slice 1 (built)

| Part | Code | Function |
|---|---|---|
| No late notice | `integrations/pi/lib/notice.ts` | Holds a job-done notice in a run. Drops it when `agent_wait` or `agent_result` gave the result. |
| Script store | `src/apex_router/playbook.py`, CLI `apex-router playbook` | Entry = scripts + notes. Cases = variants. Version = hash of the script. Old versions stay in `old/`. |
| Use log | `labels/playbook_uses.jsonl` | One row for each run: name, case, version, exit code, time, size, job id. No text. |
| Report | `apex-router playbook report` | For each version: runs, exit 0 share, outside result of the jobs that used it. |
| Candidates | `apex-router playbook mine` | Inline scripts and helpers that the sessions wrote again. Counts only. |
| Index in the prompt | `integrations/pi/apex-playbook.ts` | One line for each entry in the system prompt of each session and sub-agent. Off: `APEX_PLAYBOOK=0`. |

How the four words of order 1 map to the store:

| Word | In the store |
|---|---|
| notes | `notes.md` of an entry (`playbook note`): one dated line for each fact or fault |
| script | the script file of a case (`playbook add`, `playbook run`) |
| adjust over time | `add` on an entry that exists makes a new version; the report compares the versions |
| branching for different cases | cases (`--case`): one entry, one script for each case |

## 5. Reward learning

### 5.1 Reward

The reward of a job is its outside result: `rsi_core._outside_success(row)`.
The sources, in order: `outcome:git`, `outcome:xval`, `judge:gpt`.
The inside label (`success`) is not a reward. The reward check of 2026-12-22 showed: 5 of 11 jobs with the label `success` got GO at the first review.
Cost is a second value (USD for each job). It is not mixed into the reward: a lower cost must not pay for a lower quality.

### 5.2 Three loops

| Loop | What learns | Signal | State |
|---|---|---|---|
| A. Store items | Which version and which case of a script stays | exit 0 share (gate), outside result of the jobs that used it | report built; no automatic action |
| B. Notes for agents | Which notes a brief gets | arm `notes-on` against `notes-off`: turns before the first file change, cost, outside result | not built (slice 2) |
| C. Levers | Route share, think share, turn check | outside result for each arm (`rsi status`) | built before; no lever is at L3 |

Loop B is the reward learning for agents:

1. Each ended job with an outside result gives one reward row (this is in the job record now).
2. A job with reward 0 has a cause: the P1 findings of its review, or a revert. `apex-router preflight` already groups such findings into fault types for a set of files.
3. A notes file for each repo holds facts (test command, layout, known traps) and the fault types with the highest count.
4. At spawn, a job of the arm `notes-on` gets the notes of its repo in the brief. A job of the arm `notes-off` gets the brief as it is.
5. `rsi status` shows the lever `notes` as each other lever: L1 report, L2 inside gate, L3 only with 30 outside results for each arm.
6. A note line that goes with no gain in 3 loops is deleted (rule R8: the notes file must not grow).

### 5.3 Rules that stay

1. R1, R2: the inside score is a gate. The outside score decides.
2. R9: no loop changes a safety gate. The store and the notes are not safety gates.
3. A replay job is no evidence for a lever.
4. No bandit on store items now: one entry has too few runs. The report is the decision aid; a person or the coordinator decides.

## 6. Slices

| Slice | Content | State |
|---|---|---|
| 1 | No late notice; script store; use log; report; `mine`; index in the prompt | built, reviewed |
| 2 | Notes for each repo; arm `notes-on` / `notes-off` at spawn; lever `notes` in `rsi status` | needs decision D1 |
| 3 | Nightly line: store runs, new candidates of `mine`, versions with a lower exit 0 share | needs slice 1 in use for 7 days |
| 4 | Replay tool as a store entry (`replay-pairs`), then the larger paired replay | owner order of 2026-12-22, not started |

## 7. Owner decisions

| Id | Question | Proposal |
|---|---|---|
| D1 | Build slice 2 (notes in the brief as a 50/50 arm)? It changes the brief of half of the worker jobs. | Yes |
| D2 | Who writes a note line? (a) the coordinator only; (b) each worker adds a line `NOTE:` to its report, and the nightly job collects the lines as candidates. | (b), with a person or the coordinator to accept a candidate |
| D3 | Reward value: binary outside result (as built), or graded (GO at round 1 = 1, at round 2 = 0.5, else 0)? | Binary now; graded needs 30 or more review chains |

## 8. Limits

1. The saving of the script store is not measured. It shows in the report only after real runs.
2. The 38 % search share is a count of turns, not a cost. Early turns read less context, so their cost share is below 38 %.
3. The rule that finds "the first file change" uses a pattern on the bash command. It can be wrong for some jobs.
4. The index adds about 150 to 700 tokens to each system prompt (5 rule lines, 30 entry lines maximum). The prompt cache holds them.
5. One user and one machine: each agent can write a script that another agent runs. The store adds no new right.
