# Metrics check, public research and roadmap

Date: 2026-12-23. Owner order: "check metrics, see for errors/warnings and improvements. propose new roadmap of changes. do public research to find most significant improvements in terms of cost reduction, better local models/tools quality".

USD values are price-table estimates. "Checked" = I ran the command or read the source page. "Reported" = a scout job gave the value and I did not check it.

## 1. Metrics (14 days by message time, pi sessions of this machine)

| Metric | Value | State |
|---|---|---|
| Cost | USD 3,745 for 22,006 turns | checked |
| Main sessions | 9,201 turns, USD 1,930 (USD 0.210 for each turn) | checked |
| Sub-agent jobs | 12,805 turns, USD 1,815 (USD 0.142 for each turn) | checked |
| Cost parts | cache write 40 % (USD 1,497), cache read 31 % (USD 1,161), output 29 % (USD 1,086) | checked |
| Context for each turn | median 127,797 tokens, p90 289,128 | checked |
| Turns after a gap above 60 minutes (full context written again) | 65 turns, USD 287 | checked |
| Tool results | 86.6 M characters; bash 77 %, read 20 % | checked |
| Tool results of 8,000 characters or more | 12 % of the results, 54 % of the characters | checked |
| Worker turns before the first file change | 1,700 of 4,450 (38 %) | checked |
| Cache read share of input tokens (proxy, 7 days) | 91.87 %, 0 cache busts in 15,494 requests | reported |

## 2. Faults in the metrics

| # | Fault | Evidence | Effect |
|---|---|---|---|
| M1 | The price table (`~/.pi/agent/models.json`) has `cacheWrite` = 2 x input. This is the price of the 1-hour cache. pi uses the 5-minute cache (`PI_CACHE_RETENTION` is not set; no `ttl: "1h"` in the code). The public price of a 5-minute write is 1.25 x input. | pi code, public price page | The cache write cost is too high by a factor of 1.6. With 1.25 x: write about USD 936, total about USD 3,184, parts: read 36 %, output 34 %, write 29 %. Not checked against a bill. |
| M2 | The cost of an xval job is not recorded: each xval job shows USD 0. | Proxy telemetry, 7 days, client `codex`: 2,873 requests, 97.3 M input tokens (84.5 M from the cache), 1.3 M output tokens | At the table price of `it-entra-gpt-6.1-sol`: about USD 400 in 7 days (my estimate; `it-entra-gpt-6-astra` has no price in the table). "USD for each GO" does not hold this cost. |
| M3 | `scripts/cache_report.py` counts the cached input of `codex` as fresh input. | Same telemetry rows | "Fresh input share 5.8 %" is wrong. |
| M4 | The inside label `success` is too generous. | 5 of 11 jobs with the label got GO at the first review; public result: stronger tests reject 19.71 % of passing patches (arXiv 2603.00520) | A lever that learns from the label learns the wrong thing. |

## 3. Errors and warnings

| # | Item | Value | State |
|---|---|---|---|
| E1 | `apex-router brief-value --help` gave a ValueError | corrected in commit `e8001eb` | checked |
| E2 | `apex-router telemetry-reservoir` fails: module `httpx` is missing in the installed tool | open | checked |
| E3 | launchd job `com.apex-router.serve` (the proxy): last exit -9; it runs now. Its error log holds `httpx.ReadError` lines (2 events in 7 days). | cause not known | checked (exit code), reported (counts) |
| E4 | `az-token-keepwarm`: 589 "refresh failed" lines from 2026-12-16 to 2026-12-21 10:18; no line after that | no action now | checked |
| E5 | `com.apex.ollama-keepwarm.plist` is in `~/Library/LaunchAgents` and is not loaded | owner decision | reported |
| E6 | Ollama log: 127 WARN or ERROR lines in 7 days | cause not known | reported |
| E7 | Agent inbox: 116 items in the state "need you" | most are old | reported |
| E8 | Sub-agent jobs, 7 days: 6 stopped at the cost limit, 2 at the time limit | cause not known | reported |
| E9 | `retry-ab`: 0 randomised rows; no result is possible | open | reported |

## 4. Public research

Read on 2026-12-23. A number is from the source page or abstract. I checked the rows marked "checked"; the other rows are from scout jobs that read the abstract or the page.

### 4.1 Cost

| Method | Result in the source | Source | State | Fit for this harness |
|---|---|---|---|---|
| Cache prices | 5-minute write 1.25 x, 1-hour write 2 x; read 0.1 x, 0.05 x for Opus 5.5 and Sonnet 5.5, 0.025 x for Fable 5.2 | platform.claude.com/docs/en/build-with-claude/prompt-caching | checked | Fault M1. A read is cheap; a write is not. |
| Hide old tool output (observation masking) | Halves the cost of the agent, with the solve rate of an LLM summary | arXiv 2508.21433 | checked | High, if the change does not break the cache. |
| Token cut is not a cost cut | Tool output -38.4 %, billed cost +6.8 % | arXiv 2607.12161 | title checked | Rule: measure billed cost, not tokens. A cut in the middle of the context writes the cache again. |
| Grep with ranking and no repeated hits | Cost 40.3 % of plain grep, calls -42.2 % (LocBench) | arXiv 2612.13150 | checked | Medium: acts on the search phase. |
| Lower effort for easy phases | -17 to -40 % cost | arXiv 2612.11850 | reported | The lever `think` exists and is at L1. |
| Server-side tool result clearing (`clear_tool_uses`) | -84 % tokens in one 100-turn test; no cost number | anthropic.com/news/context-management | reported | Not known if the provider has it. |
| Batch API | -50 % for work that can wait | vendor batch page | reported | Labels, judge and nightly work only. Not known if the provider has it. |
| Code that calls tools (one call for a loop of calls) | -21.8 % and -16.6 % on one suite, no gain on another, +101 % for one model | arXiv 2612.15434 | reported | Mixed. Pilot only. |
| Multi-agent | about 15 x the tokens of a chat, for research work | anthropic.com/engineering/multi-agent-research-system | reported | Start a sub-agent for wide parallel reading only. |

### 4.2 Quality and tools

| Method | Result in the source | Source | State | Fit |
|---|---|---|---|---|
| Stronger tests before "solved" | 19.71 % of passing patches rejected; top score 78.80 % to 62.20 % | arXiv 2603.00520 | checked | Fault M4. Hold-out tests before the label. |
| Stored procedures and failure notes | +24.6 % and +51.1 % (web tasks); +10.6 % (AppWorld) | arXiv 2409.07429, 2510.04618 | reported | Supports the notes loop. No number for code work. |
| Code graph or repo map for search | 92.7 % file-level hit, about 86 % lower cost (with a tuned model) | arXiv 2503.09089 | reported | Medium. |
| Edit format | Exact replace is good for large models; the best format changes with the model | arXiv 2510.12487 | reported | No change. |
| LLM summary of the context | Not better than masking | arXiv 2508.21433 | checked | Do not add more summary steps. |

No source found for: language-server tools, AST search, bandits over prompts, test impact selection, self-review before an outside review.

### 4.3 Local models (Apple M4 Pro, 48 GB)

No public speed number for this machine was found. Each speed and each 4-bit size below is an estimate of the scout job. Quality numbers are from vendor model cards.

| Job | Now | Candidate | Note |
|---|---|---|---|
| Route class, job label (JSON) | `ornith-1.5:9b` | the same model with the Ollama `format` JSON schema | Valid output by construction. No download. |
| Code search and summary | none local | `Qwen4-35B-A3B` or `Nemotron-Labs-Cascade-3-30B-A3B` (3B active) | About 19 to 21 GB at 4-bit (estimate): above the 16 GB target, below the 24 GB limit. |
| Embeddings | `nomic-embed-text` (2024) | `Qwen3-Embedding-0.6B`, plus `Qwen3-Reranker-0.6B` | Needs a new index. Measure on the own notes first. |
| Server | Ollama | Ollama v0.40.25 (MLX runner, conversation cache) | Release notes claim more speed on Apple silicon. |

## 5. Roadmap

Each change needs a measure that the loop did not write (billed cost, review result, hold-out tests). A token count is not a measure (arXiv 2607.12161).

### Phase 0: correct the measures (first, small)

| Id | Change | Why |
|---|---|---|
| R0.1 | Price table: `cacheWrite` = 1.25 x input (decision D4) | M1 |
| R0.2 | Record the tokens and an estimated cost of each xval job (join the proxy telemetry by session); correct `cache_report.py` for cached GPT input | M2, M3 |
| R0.3 | Install `httpx` for the tool; find the cause of the proxy exit -9; decide on `ollama-keepwarm` | E2, E3, E5 |

### Phase 1: lower the cost of each turn (low risk)

| Id | Change | Upper limit of the saving | Test |
|---|---|---|---|
| R1.1 | Cold resume: after a gap above the cache life, compact or mask old tool output before the first request | USD 287 in 14 days (65 turns) | cost of the first turn after a gap |
| R1.2 | Tool output limit: a bash result above 8,000 characters gives the head, the tail and a file path | results of 8,000 characters or more are 54 % of the result characters | arm on and off: billed cost and review result |
| R1.3 | At compaction, mask old tool results; keep the LLM summary only as a second step | source: halves cost; own value not known | cost for each session-day, review result |
| R1.4 | Lever `think`: a test arm with lower effort for scout jobs and for the search phase | source: -17 to -40 % | `rsi status`, outside result |
| R1.5 | xval: send the diff and the claims only; measure the input tokens for each review | 34,000 input tokens for each request now | tokens and findings for each review |

### Phase 2: fewer turns (the 38 % search phase)

| Id | Change | Test |
|---|---|---|
| R2.1 | Notes for each repo in the brief, as the arm `notes-on` against `notes-off` (decision D1) | turns before the first change, cost, outside result |
| R2.2 | Search tool that ranks hits and does not show a hit two times | calls and cost in the search phase |
| R2.3 | Store entries from `playbook mine`, 5 each week, each with a use count | `playbook report` |

### Phase 3: reward that can be trusted

| Id | Change | Test |
|---|---|---|
| R3.1 | Hold-out tests before the label `success` (tests that the job did not write) | share of label `success` with GO at the first review (now 5 of 11) |
| R3.2 | Larger paired replay (owner order, 20 units) with the tool as a store entry | sign test at task level |
| R3.3 | Lever `notes` in `rsi status`; L3 only with 30 outside results for each arm | `rsi status` |

### Phase 4: local models

| Id | Change | Test |
|---|---|---|
| R4.1 | JSON schema output for the classifier and the label job | share of valid outputs, agreement with the current labels |
| R4.2 | Bench on this machine: 2 code models (3B active) and 1 embedding model against the current models (decision D6) | tokens/s at a 2,000-token prompt, memory, task score of `skill-bench` |
| R4.3 | Local model for the first search pass of a worker, only if R4.2 passes | cost and review result |

## 6. Owner decisions

| Id | Question | Proposal |
|---|---|---|
| D4 | Correct `cacheWrite` in the price table to 1.25 x input? Each USD value and each cost limit of a job changes (a job gets more work for the same limit). | Yes, after one check against a bill or the provider usage page |
| D5 | Start order: Phase 0, then R1.1 and R1.2? | Yes |
| D6 | Permit the download of 3 models (about 20 GB + 20 GB + 1 GB) and the Ollama update for the bench R4.2? | Yes, after Phase 1 |

Decisions P, D1, D2 and D3 of 2026-12-22 are still open.

## 6a. Owner answers and state (2026-12-23)

| Id | Answer | State |
|---|---|---|
| P | Push; push each change after the checks | done (`origin/main` holds each change of this page) |
| D4 | Correct the table | done in `~/.pi/agent/models.json` for 5 models (`cacheWrite` = 1.25 x input). Costs recorded before the change keep the old price. |
| D5 | Start | Phase 0 done; R1.1 and R1.2 built |
| D1, D2 | Build the notes loop; workers write `NOTE:` lines; the coordinator accepts | built (R2.1); 10 notes of this repo are active |
| D3 | Graded reward | built: review GO at round 1 = 1.0, at round 2 = 0.5, else 0.0; 0.0 when the last review is not GO |
| D6 | Permitted; large models do not show good performance on this machine | not started; the bench starts with the small candidates |

| Roadmap item | State | First result |
|---|---|---|
| R0.1 price table | done | see D4 |
| R0.2 xval cost | done | 7 days: 257 of 257 xval jobs joined, estimated USD 356.69. Review chains: worker cost USD 110.18, review cost USD 79.28 (27 chains); USD for each GO 4.41 without and 7.58 with the review cost. |
| R0.3 tool and proxy | done in part | `httpx` installed for the tool. The proxy exit -9 is from before 2026-12-18 10:49; the proxy has run since then. Cause not known. |
| R1.1 cold mask | built, on by default (`APEX_COLDMASK=0` is the off switch) | no value yet: needs a session that continues after 60 minutes |
| R1.2 tool output limit | built; test arm `tool-limit` against `tool-keep` for worker jobs; off in a main session unless `APEX_TOOL_LIMIT` is set | no value yet |
| R2.1 notes arm | built; arm `notes-on` against `notes-off` for worker jobs in a repo with active notes | no value yet. Base value: median `search_turns` 7 (973 worker jobs). |
| R1.5 shorter review input | built (2026-12-23): arm `ctx-lean` against `ctx-full`, share 0.5, off switch `APEX_XVAL_LEAN=0` | 2 days (`apex-router xval stats --days 2`): 38 `ctx-lean` and 36 `ctx-full` reviews; 72 of the 74 are replay reviews. Median first input 7,092 against 16,151 tokens. Median cost 56,949 against 78,352 effective tokens (lower by 27 %). Final-answer share 1.00 for each arm. NO-GO share of the 72 replay reviews: 0.82 against 0.94. The rule of section 6b needs 40 reviews for each arm: no decision yet. |
| R1.4 lower effort for search work | not built; see section 6c | no cache-safe way inside a job; the scout jobs are too small a cost |
| D6 local bench | done: `docs/research/2026-12-24-local-bench.md` | keep `ornith-1.5:9b` and `nomic-embed-text` |
| Larger paired replay | done: sections 14 and 15 of `2026-12-21-rsi-core.md` | 9 tasks, 18 units, 72 reviews: no difference shown in P1 findings between opus-5-5 and fable-5-2 as worker (sign test p = 1.0; not a proof that the models are equal). fable-5-2 cost 1.85 times as much (median of the units). No lever change. |
| R1.3, R2.2, R2.3, Phase 3, Phase 4 | open | |

The arms get their first jobs after `/reload` in the open sessions. `apex-router rsi status` shows the levers `tool` and `notes` (level L1, 0 jobs).

## 6b. R1.5: what makes the input of a review (measured 2026-12-23)

Source: 266 codex rollouts of the last 7 days (`~/.codex/sessions`), joined to `xval_runs.jsonl`.

| Measure for each review (median) | Value |
|---|---|
| Requests | 9 |
| Input of the first request | 16,400 tokens, 0 from the cache |
| Fresh input, all requests | 41,800 tokens |
| Cached input, all requests | 234,000 tokens |
| Output | 4,500 tokens (2,200 are reasoning) |
| Tool output | 74,000 characters in 16 tool calls |

| Part of the first request (one-word prompt, codex 0.146.1) | Tokens |
|---|---|
| All | 14,535 |
| Skill list (25 skills of the caller) | 3,923 |
| Plugins | 237 |
| Multi agent | 161 |
| Web search tool | about 4,200 |
| Rest (base instructions, shell tools) | about 6,000 |

| Tool output by kind | Share of characters |
|---|---|
| File read | 30.4 % |
| Skill file (785 reads of `cross-validate-codex/SKILL.md` in 249 reviews) | 23.8 % |
| Search | 17.0 % |
| `git show` and `git diff` | 20.5 % |
| Other | 8.3 % |

Findings:
1. The task text is about 1,000 tokens. The other 15,400 tokens of the first request are the same for each review, and each later request sends them again.
2. The reviewer read the skill file of the caller in 249 of 266 reviews. That file tells the caller how to start a review. It is no input for the reviewer.
3. 21 of 5,835 tool calls were web searches.
4. The first request of a review gets a cache hit only when another review started a short time before.

Change: the arm `ctx-lean` removes the skill list, the plugins, the multi-agent tools and the web search tool. Web search stays when the prompt has a URL.
The estimate of the saving for each review is 20 % to 30 % of the cost units (fresh + 0.1 x cached + 4 x output). This is an estimate from the parts above, not a measured result.

Decision rule, written before the first lean review: after 40 reviews for each arm, the owner gets the table of `apex-router xval stats` and the reward-check block.
`ctx-lean` becomes the default only if (a) its median estimated cost is lower by 10 % or more, (b) its share of runs with a final answer is not lower by more than 5 points, and (c) its NO-GO share differs by less than 15 points.
Limit: the NO-GO share is a check of the reviewer by its own verdicts. It is a guard, not an outside score. The paired replay gives 2 reviews of the same commits; pairs with one review in each arm show if the verdicts agree.

## 6c. R1.4: lower effort for search work (checked 2026-12-23, not built)

| Question | Fact | Source |
|---|---|---|
| Can a job change the effort after its search phase and keep the cache? | No. A new top-level effort value can invalidate the cached prefix. | public page "Effort", section on the top-level value |
| Can the per-message effort change do it? | No. The new level starts at a user turn with new input. A turn with only tool results does not count. A job has one user turn. | public page "Effort per message" (beta `mid-conversation-output-config-2026-07-01`) |
| Is the per-message change set up here? | No. `supportsMidConvoEffort` is not set for the `foundry` models in `models.json`. It was not tested through the proxy. | `models.json`, pi docs `models-configuration.md` |
| What is the cost of the scout jobs? | 14 days: 164 jobs, USD 122. Workers: 248 jobs, USD 1,409. | job record |
| What can a lower-effort arm for scout jobs save? | At the source value of -17 % to -40 %: USD 21 to 49 in 14 days, below 1.5 % of the cost. A scout job has no git or review outcome, so the arm gets no outside score. | estimate |

Decision: no build. The lever `think` (whole-job effort for worker jobs, level L2, 11 more outside results needed) stays the test for lower effort.
Option for later: the per-message effort change can lower the effort of a main session at a user turn. It needs a test through the proxy first.

## 7. Limits

1. The 14-day numbers are for one machine and one user.
2. The saving limits of Phase 1 are upper limits from counts. The real saving is not known before the test.
3. Most research rows are from abstracts. Vendor posts and model cards are not independent.
4. No public speed number for the M4 Pro was found: Phase 4 needs the own bench.
5. The research did not find if the provider has the batch API, tool result clearing or the 1-hour cache.

## 8. Owner decisions D7 to D12 and second data review (2026-12-27)

Owner order of 2026-12-27: take the recommended option for each decision, analyse the data again, continue with the improvements.
USD values are price-table estimates. Each number in this section is from a command that I ran, unless the row says "estimate". The 14-day window moves: the session numbers are of the morning run, and the lever numbers are of `apex-router rsi status` after the label run of the same day.

### 8.1 Decisions

| Id | Decision | State |
|---|---|---|
| D7 | Raise the `opus-5-5` share of rule g (worker or reviewer job with no named model under a `fable` parent) | applied: `route_arms.heavy_opus` = 0.8 in `~/.apex-router/models.json` (the live table; the built-in value stays 0.5). The spawn code reads the table at each spawn. After the label run of 2026-12-27, the lever `heavy` is at `L3-ready` (30 and 35 jobs with an outside label), and its next requirement is the owner decision, which D7 is. To go back: delete the key `route_arms`. |
| D8 | `ctx-lean` as the default review input, with a `ctx-full` control | applied: `LEAN_DEFAULT` = 0.9. Rule of section 6b with 40 reviews for each arm: (a) median cost 56,949 against 80,462 effective tokens (lower by 29 %); (b) final-answer share 1.00 against 1.00; (c) NO-GO share 0.775 against 0.825 (5 points). With only the reviews that have a verdict line: 31 of 39 against 33 of 35 (14.8 points, below the limit of 15 by a small margin). On 18 replay sides with one review of each arm, 17 verdicts were equal. |
| D9 | Remove `gemma4:12b` and `qwen3-embedding:0.6b` | done |
| D10 | Default of the label judge model and of the mail rewrite model | done: each follows the active local tier at each call (`labels.judge_model()`, `mail.plain_model()`). The env values still win. No stored judge vote changes: the 781 stored votes are of an older judge configuration. |
| D11 | Run the task `zg2g` above the USD 60 limit | not run |
| D12 | `/reload` in the open sessions | done by the owner before 2026-12-27 (the spawns of that day drew a tool arm). The merges of 2026-12-27 change the extension code again: one more `/reload` is necessary. |

Evidence for D7 from the lever `heavy` (`apex-router rsi status`, 2026-12-27), in addition to section 15 of `2026-12-21-rsi-core.md`:

| Arm | Jobs | Inside label `success` | Outside label (`judge:gpt`) success share | Median cost | Bandit proposal |
|---|---|---|---|---|---|
| `opus` | 30 | 20 (0.667) | 0.767 | USD 2.88 | 0.84 |
| `inherit` (fable-5-2) | 35 | 19 (0.543) | 0.571 | USD 7.51 | 0.16 |

### 8.2 Metrics (14 days to 2026-12-27; no work from 2026-12-24 to 2026-12-26)

| Metric | Value |
|---|---|
| Cost | USD 2,387 for 18,503 turns |
| Main sessions | 6,864 turns, USD 1,205 (USD 0.176 for each turn) |
| Sub-agent jobs | 11,639 turns, USD 1,182 (USD 0.102 for each turn) |
| Cost parts | cache write 44 %, output 31 %, cache read 25 % |
| By model | fable-5-2: 12,803 turns, USD 1,935 (81 % of the cost). opus-5-5: 4,851 turns, USD 417. |
| Turns that call only `bash` | main: 4,964 turns, USD 885 (73 % of the main cost). Jobs: 9,886 turns, USD 975 (82 % of the job cost). |
| Output tokens for each turn | main, fable-5-2, high: 1,114. Job, fable-5-2, high: 1,070. Job, opus-5-5, high: 833. Job, opus-5-5, medium: 911. |
| Thinking share of the output tokens (estimate: output less text and tool arguments at 3.3 characters for each token) | 0.53 to 0.69 for the Claude models; main sessions 0.59 |
| Turns after a gap of 5 to 60 minutes (main) | 498 turns, 6 full cache rewrites, cache write share 0.004 to 0.021 |
| Turns after a gap above 60 minutes (main) | 51 turns, 49 full cache rewrites, cache write cost USD 199.5 |
| Compactions (main) | 49. Context before: median 349,896 tokens. After: median 60,149. Write cost of the first turn after: median USD 0.85. |
| Job-done notice messages | 435 messages, 1,352,078 characters. One message: 116 jobs, 245,366 characters. |
| Review results | 203. In 102, the reviewer says that it could not run the tests (read-only sandbox, no temporary folder). |

The commands are cases of the store entry `session-stats`: `default`, `split`, `gaps`, `tools`, `output`.

### 8.3 Findings

| # | Finding | Effect |
|---|---|---|
| F1 | The cost unit is a `bash` turn. The main sessions do 4,964 such turns at USD 0.178 each; a job turn costs USD 0.099. | Hands-on work in the main session costs about 1.8 times the same turn in a job. |
| F2 | The cache stays for gaps up to 60 minutes and is lost after that. pi asks for the 5-minute cache and has no cache lifetime for the `foundry` models (no warm-up requests in the session files). The cause of the longer life is not known. | A keep-warm for waits below 60 minutes has no value. The reason of fault M1 ("pi uses the 5-minute cache") does not agree with this measure: the write price class (1.25 or 2 times the input price) is open again. An owner check against a bill is necessary. |
| F3 | A context cut in a session with a warm cache does not pay: the write price is 50 times the read price for fable-5-2. A cut of 100,000 tokens costs about USD 1.00 and saves about USD 0.02 for each later turn (estimate). | Cut the context only where the cache is lost: after a gap above 60 minutes (R1.1, built) and at a compaction. |
| F4 | A compaction leaves 60,149 tokens (median). | R1.3 (mask old tool results at compaction) can save little. Its priority goes down. |
| F5 | `notes collect` refused 22 of 22 NOTE lines of worker jobs: each line had backticks, and 9 were too long. | The notes loop (R2.1) got no candidate. Corrected on 2026-12-27 (17 of the 22 lines pass now). |
| F6 | One notice message for 116 jobs put 245,366 characters into the main session (18 % of all notice characters of 14 days). | Corrected on 2026-12-27: budget of 12,000 characters of result text for each message. |
| F7 | 63 of the 72 replay reviews gave NO-GO. My reading of the P1 findings gives about 35 different faults in 5 classes. The largest class (about 10) is behaviour that the brief did not ask for: a cap, a minimum, an exemption, an added code. | 5 notes of these classes are active for this repo (the store limit of 12 holds: 3 pairs of older notes are merged). The arm `notes-on` against `notes-off` measures the effect on the first review. |
| F8 | Turn arm: 13 of 38 `turn-steer` jobs came to turn 60, the check message went to 12, and the longest job had 67 turns. 7 of 31 `turn-keep` jobs came to turn 60, and the longest had 105 turns. Inside label `success` at 60 turns or more: 7 of 13 against 5 of 7. | The check message stops long jobs. The counts are too small for a result on success. Over all jobs, `turn-keep` has the higher success share (inside 0.742 against 0.486; outside 0.704 against 0.567). The message can touch only the 13 jobs that came to turn 60, so most of this difference is not an effect of the message. The cause is not known; the task mix of the 2 arms was not compared. |
| F9 | Think arm (`apex-router rsi status`): `think-medium` 24 jobs, inside label `success` 15 (0.625), median cost USD 4.00, outside success share 0.625. `think-keep` 25 jobs, 7 (0.280), USD 5.04, outside 0.560. The bandit proposes 0.90 for `think-medium`. | See decision D13. |

### 8.4 Roadmap changes

| Item | Change |
|---|---|
| R1.3 | Priority down (F4). |
| R1.6 (new) | Size budget for the job-done notice message. Built 2026-12-27. |
| R2.1 | `notes collect` corrected (F5). The run of 2026-12-27 gave 19 candidates from 24 NOTE lines (4 too long, 1 with a forbidden character). The coordinator accepted 7 notes for 2 other repos (6 and 1) and none for this repo, which is at the limit of 12. 5 notes from review findings are active (F7). Check after 30 jobs for each notes arm: share of GO at the first review. |
| R2.2, R2.3, R3.1 | Open, order not changed. |
| R3.4 (new) | Tests in a review: see decision D15. |

### 8.5 Decisions for the owner

| Id | Question | Proposal | Evidence |
|---|---|---|---|
| D13 | Raise `worker_think_medium` from 0.5 to 0.8? | Yes | F9. The lever `think` is at L2: `think-medium` needs 6 more jobs with an outside label for `L3-ready`. The inside label and the `judge:gpt` label both prefer `think-medium`. |
| D14 | Run the main sessions for one week with thinking `medium`, then compare the cost for each turn? | Yes | Main sessions are 50 % of the cost. About 59 % of their output tokens are thinking (estimate). No data on quality: the owner judges it. |
| D15 | Build a review arm that runs the tests in a copy of the tree (the real tree stays read-only)? | Yes, design first | 102 of 203 reviews could not run the tests. The review cost can go up. |
| D16 | Compact the main session at 200,000 tokens, not at 350,000 (`compaction.reserveTokens`)? | Test for one week | Estimate from the 14-day numbers: about USD 100 in 14 days (4 %). There are about 2 times as many compactions. |
| D17 | Check the cache write price against a bill (F2). | Owner check | The price table uses 1.25 times the input price since D4. |

## 9. GPT as the main model: trial setup (2026-12-27)

Owner order of 2026-12-27: try GPT as the main model in place of fable-5-2, keep the routing strategy, use Claude sub-agents to diversify. Check which GPT models are available and update the configs.

### 9.1 Models (probe of 2026-12-27)

The gateway has no list endpoint. The probe sent one small request for each of 110 candidate ids (store entry `gpt-probe`).

| Result | Ids |
|---|---|
| Live (7) | `it-entra-gpt-6.1-sol`, `it-entra-gpt-6-sol`, `it-entra-gpt-6-astra`, `it-entra-gpt-6-luna`, `it-entra-gpt-5.6-sol`, `it-entra-gpt-5.6-terra`, `it-entra-gpt-5.6-luna` |
| 404 | each other id of the versions 5.6, 6, 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.8, 7, 7.1, 7.5 and 8 that the probe tried |

The newest live model is `it-entra-gpt-6.1-sol`. A model with a name that the probe did not try can exist.

Config changes on this machine (not in the repo):

| File | Change | Backup |
|---|---|---|
| `~/.pi/agent/models.json` | provider `foundry-gpt`: 6 models added (7 in total). Each answered a request through pi. | `/tmp/pi-models.json.before-20261227-gpt` |
| `~/.apex-router/models.json` | `pi_families`: `gpt-luna`, `gpt-terra`, `gpt-sol` now use `foundry-gpt` (this machine has no `openai-codex` login, so the built-in entries did not resolve); new family `gpt-astra`. | `~/.apex-router/models.json.bak-20261227-gpt` |
| `~/.codex/model_catalog.json` | no change: it has the 7 ids. | - |

### 9.2 What was built

| Part | Before | Now |
|---|---|---|
| Sub-agent routing under a GPT parent | rule d: each sub-agent got the GPT model of the parent (`inherit-other`) | rule d2: the split of rules e, f and g with Claude models. Arms `gptmain-*`. Scout: haiku 0.34, sonnet 0.33, GPT 0.33. Worker and reviewer: opus 0.5, GPT 0.5 (new key `gpt_heavy_opus`). |
| Levers | - | `scout_gpt`, `worker_test_gpt`, `heavy_gpt` in `route-bandit` and `rsi status`. The data of a GPT parent and of a Claude parent stay apart. |
| Review (`agent=xval`) | Codex with a GPT model for each review | The reviewer is of the other family than the author. A GPT author gets Claude opus-5-5; a Claude author gets Codex GPT as before. |
| Claude review sandbox | - | pi in a macOS `sandbox-exec` profile: no file write but a private folder, no network but the local proxy port, an environment allowlist, fail closed. |

Checks that I ran:

| Check | Result |
|---|---|
| GPT main session (headless, `it-entra-gpt-6.1-sol`) starts 4 scouts | 4 jobs done on `it-entra-claude-haiku-5-5`, arm `gptmain-scout-haiku` |
| 30,000 draws of rule d2 with the live table | scout 0.36 / 0.33 / 0.32; worker opus 0.50; reviewer opus 0.50 |
| GPT main session starts `agent=xval` with no model | backend `pi-claude`, author family `gpt`, model `it-entra-claude-opus-5-5`, verdict NO-GO on a seeded fault |
| Claude review with a `curl` to a public host | exit code 6 (no name resolution); no file left; private folder deleted |

Reviews: rule d2 NO-GO then GO (1 P1: a rounding edge of the split, corrected in each rule with one helper). Claude review path NO-GO, NO-GO, GO (4 P1 corrected: raw stderr of pi in the log, a cleanup that left data, the text of an earlier message as the result, a free word in a log line).

### 9.3 Limits and open items

| # | Item |
|---|---|
| 1 | Cost is not known. Each GPT price in the tables is a placeholder (input 15, cache read 1.5, output 60 USD for each 1M tokens). With these values and the tokens of the fable-5-2 sessions, the cost is about 3.3 times (the cache read part is 7.5 times). The real price and the real token use of GPT can differ. |
| 2 | The Claude review sandbox starts from `allow default`; Codex starts from `deny default`. Reads are not limited (the same as Codex). A request to the proxy port is possible from a command. The token command can read a cached token but cannot renew it. |
| 3 | The outside label `judge:gpt` does not count for a GPT job. The `gptmain-*-inherit` arms get outside labels only from git and xval. A Claude judge for GPT jobs is not built. |
| 4 | The cost of a Claude review is in `xval_runs.jsonl` (`cost_usd`), not in the job record. |
| 5 | The thinking, turn, tool and notes arms keep their names under a GPT parent: their data mixes GPT and Claude workers. |
| 6 | The context window of the GPT models is 272,000 tokens (fable-5-2: 400,000): a GPT main session compacts earlier. |
| 7 | The author rule uses the newest worker job of the same cwd. A correction that the main session wrote after the worker is not counted. |

### 9.4 Decisions for the owner

| Id | Question | Proposal |
|---|---|---|
| D18 | Make `it-entra-gpt-6.1-sol` the start model of each session (`defaultProvider`, `defaultModel`), or start trial sessions with `--model`? | Trial sessions for one week, then decide with the numbers. |
| D19 | What are the price ratios of the GPT tiers (sol, astra, terra, luna) against fable-5-2? | Owner input. Without it, each USD value of a GPT turn is a placeholder. |
| D20 | Share of Claude opus for workers under a GPT parent (`gpt_heavy_opus`, now 0.5). | Keep 0.5 until 30 jobs for each arm have an outside label. |
