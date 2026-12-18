# Harness review: routing, caching, decisions, local models, cost, quality (2026-12-17)

Status: research. Task class X0 (read-only analysis, local file). No xval. No code changed.

## 1. Data used

| Source | Size | Span |
|---|---|---|
| `~/.pi/agent/sessions` (main sessions and sub-agent sessions) | 1,359 files, 94,986 model calls | 2026-08 to 2026-12-17 |
| `~/.apex-router/pi-jobs` + `pi-jobs-archive` (`meta.json`) | 2,212 jobs (1,186 pi, 1,026 xval) | 2026-10-14 to 2026-12-17 |
| `apex-router` readouts: `route-readout`, `route-advise`, `route-check`, `xval stats`, `labels report`, `agent-runs report`, `zeno report`, `retry-ab report`, `cache_report.py` | - | run 2026-12-17 |
| Docs digest (17 files in `docs/`, `POLICY.md`, `CHANGELOG.md`) | sonnet scout, job `ir5c` | - |
| Other projects (`~/dev/ml/rsi`, `logmine`, `sec`, `ornith`, `wsp_check`, `~/.apex-router/{panel,overthink,labels,...}`) | sonnet scout, job `x2s5` | - |
| Local-model search (Hugging Face API, arXiv API) | sonnet scout, job `x21x` | - |

The scout tables are not checked by hand. The numbers in sections 2 to 4 are from my own scripts on the raw files.

## 2. Findings

### F1. The two price tables disagree. The routing direction depends on which one is correct.

| Model | `~/.pi/agent/models.json` (in / cache read / out, USD per 1M) | `model_registry.py` `prices` (read 2026-10-17) |
|---|---|---|
| opus-5-5 | 15 / 1.50 / 75 | 4 / 0.20 / 20 |
| sonnet-5-5 | 3 / 0.30 / 15 | 2 / 0.10 / 10 |
| fable-5-2 | 10 / 0.25 / 50 (provisional) | 10 / 0.25 / 50 (provisional, 5.1 list price) |

Effects:
- All pi cost numbers (`usage.cost`, `agent-runs report`, `max_cost` caps) use the pi table.
- With the pi table, a fable call costs less than an opus call ($0.17 against $0.47).
- With the registry table, a fable call costs 2.0 to 3.6 times an opus call ($0.172 against $0.048 for sub-agents).
- 175 jobs hit the 85 % cost cap and 46 jobs were killed on cost. If the pi opus price is too high, the opus caps fired 3 to 4 times too early.
- An earlier doc names a third opus price: 5 / 0.50 / 25 (`2026-09-07-cache-routing.md:70`, open).
- pi prices a cache write at 1.25 x input. All writes are 1-hour writes now (`cacheWrite1h` = 100 % of `cacheWrite`). The real factor is 2 x.

### F2. Spend, last 30 days (2026-11-17 to 2026-12-17)

| Group | Calls | Cache read | Cache write | Output | USD (pi table) | USD (registry table, write at 2 x) |
|---|---|---|---|---|---|---|
| sub-agents, fable-5-2 | 19,535 | 2,779 M | 74 M | 23.6 M | 3,353 | 3,353 |
| main, fable-5-2 | 9,101 | 1,772 M | 34 M | 10.2 M | 1,637 | 1,637 |
| sub-agents, opus-5-5 | 6,302 | 523 M | 14 M | 4.3 M | 1,524 | 302 |
| main, opus-5-5 | 2,097 | 393 M | 8 M | 1.8 M | 968 | 180 |
| sub-agents, sonnet-5-5 | 97 | 4 M | 0 | 0.1 M | 5 | 3 |
| Total | | | | | 7,486 | 5,474 |

- Sub-agents are 67 % of the spend (registry table). In the full history the main sessions were 70 %.
- Fable is 91 % of the spend (registry table). It became the session model in week 47. Each child gets the parent model.
- Cost parts for fable: write 43 %, output 34 %, read 23 %.

### F3. Sub-agent routing: the rule is prose, the default is the parent model

All 1,186 pi jobs got an explicit `--model`. The value is the parent model when the caller sets none.

| Role | Model | Jobs | Done rate | Median USD (pi table) | Sum USD |
|---|---|---|---|---|---|
| worker | opus-5-5 | 485 | 0.83 | 12.15 | 6,892 |
| worker | fable-5-2 | 258 | 0.82 | 10.41 | 2,857 |
| worker | sonnet-5-5 | 65 | 0.91 | 0.90 | 128 |
| scout | fable-5-2 | 142 | 0.95 | 0.19 | 261 |
| scout | opus-5-5 | 53 | 0.94 | 4.45 | 256 |
| scout | sonnet-5-5 | 19 | 1.00 | 0.27 | 9 |
| scout | haiku-4-5 | 13 | 1.00 | 0.01 | 0.13 |
| reviewer | fable-5-2 | 30 | 1.00 | 6.48 | 218 |
| reviewer | opus-5-5 | 47 | 0.94 | 2.79 | 187 |
| reviewer | sonnet-5-5 | 41 | 1.00 | 0.33 | 15 |

- 195 of 228 scouts (86 %) ran on a heavy model. The coordinator table says haiku or sonnet.
- 92 % of the workers ran on a heavy model.
- Sonnet workers cost 4 to 6 times less at the same number of turns. The tasks are not the same (selection), so the done rate proves nothing.
- Other evidence for cheap tiers: sonnet reviewer $1.01 against $16.54 with 10 % false findings (pd_po, n=15). Haiku 8/8 = opus 8/8 on small codegen with tests (AMR bench). `route-advise`: debug (n=152) and review (n=56) favour a cheap start on cost.
- `route-readout` has 20 task types; 8 are one-off `xval-*` names. The type field has no fixed list.

### F4. Waste in sub-agent jobs (full history, pi table)

| Item | Jobs | USD | Share of sub-agent spend |
|---|---|---|---|
| Capped (85 % cap, final report written) | 175 | 3,495 | 32 % |
| Not done (all causes) | 156 | 1,672 | 15 % |
| of these: killed on cost, no report | 46 | 756 | 7 % |
| of these: idle or wall time-out | 49 | 481 | 4 % |
| of these: API key auth failed | 20 | 142 | 1 % |

The top 20 % of jobs make 53 % of the cost. A job that goes above 50 turns has a median cost of $12 to $18.

### F5. Caching

| Item | Value | State |
|---|---|---|
| Cache hit rate, all pi calls | 94 % to 98 % by model | good |
| Cold rewrite after a 5 to 60 min gap | 85 % of gaps until 2026-11-03; 1 % from 2026-11-16 | fixed (1-hour TTL) |
| Write / read token ratio | 0.05 to 0.08 before; 0.02 now | good |
| 1-hour TTL, main sessions, December | premium 10 M, saving 36 M (base-token units) | net +26 M: keep |
| 1-hour TTL, sub-agents, December | premium 52 M, saving 30 M | net -22 M: change to 5 min |
| Compaction summary calls | 82 events, $183, cache read 0 | P3 (cache-prefix summary) is open |
| Compaction trigger | 351 k tokens (400 k - 49,152) | calls above 200 k: 18 % of spend now |

Note: I found the 5 to 60 min rewrite first as "57 % of all write tokens". The split by month showed that the 1-hour TTL removed it in November.
The sub-agent result is new. Sub-agents wait more than 5 min in only 195 of 18,975 calls, but all their writes pay the 1-hour price.

### F6. Decision making

| Item | Value | Effect |
|---|---|---|
| Outcome labels | 16 of 818 tasks labelled (2 %); all 16 are "success" | No quality signal. `route-advise` is cost-only. |
| Judge | 0.90 on gold; always-success baseline 0.86 to 0.93; fail recall 1/3 | The judge adds almost nothing on failures. |
| `route_log` | `passed: null`, `label_pending: true` on agent rows | The outcome is never joined. |
| `review-gate report` | empty | No reviewer precision. |
| xval | 1,021 judge runs; 35 % NO-GO; policy X0 to X3 active since 12-10 | `xclass` is in only 19 `meta.json` files. No "defect after GO" measure. |
| xval class | from keywords; about 5 of 14 wrong in a sample | A classifier is a real use for a local model. |
| RSI outside score | 1 of 4 loops has one (pd_po, at ceiling); no held-out set for any loop (R5) | R2 and R5 are not met for 3 loops. |
| `retry-ab` | 0 randomised rows; `APEX_RETRY_AB` is off | No result possible. |
| `apex-router status` | "ornith=available (tier=27b)"; port 8080 gives no reply; owner unloaded the model on 11-03 | The status is stale. |
| Working tree | fable-5-2 change (6 files) not committed since 11-24 | Installed code and repo differ. |
| Docs | 16 statements conflict between files (list in the scout result, job `ir5c`) | Decisions are hard to find. |

### F7. Local models

Measured here:

| Model | Use | Result |
|---|---|---|
| ornith:35b | outcome judge | 0.90 (64/71), 1.3 s per task; fail recall 1/3 |
| ornith:35b | codegen, thinking off | 4/4 on small functions |
| qwen3.8:27b-mlx | security audit | 3/6; said "real" for all 6 |
| qwen3.8:27b-mlx | review pre-filter | p90 43 s; 35/35 review jobs escalated |
| gpt-oss:20b | judge | 0.46 to 0.77 |
| Qwen3.5-0.8B | maths, thinking on | loops in 86 % of items |
| nomic-embed-text | P6 world model | 1.5 % gain: rejected |
| Offload lanes | saving | 1 saving call in 92 |

Not measured: ModernBERT, bge-small, LFM2, Falcon-H1, granite, Jamba (all in the Hugging Face cache).
Correction (7.7): most of these cache entries are 8 KB stubs with no weights. Only bge-small and Ornith-1.0-35B (19 GB) are complete.

Literature (in `2026-10-12-lit-routing.md` and new arXiv ids 2612.19911, 2605.02241, 2610.07354):
1. A router that sees only the prompt gives little gain above random.
2. kNN on embeddings is as good as a trained router at about 500 labels.
3. The confidence of the cheap model on its own answer is the stronger escalation signal.

Candidates (no published latency for any; a local bench is necessary):

| Decision | First choice | Second | Why |
|---|---|---|---|
| Brief class, xval class X0 to X3 | ModernBERT-base (149 M, Apache, cached) + kNN or a linear head | LFM2.5-Encoder-350M (GLUE mean 81.0 against 78.2; LFM licence) | encoder: one forward pass, no generation |
| Embedding for memory and code search | Qwen3-Embedding-0.6B (Apache, MLX 4-bit) | embeddinggemma-300m (MLX; Gemma licence) | compare with nomic-embed-text on our queries |
| Rule or id match in a compaction summary | Qwen3-Reranker-0.6B (MLX) | NLI head on ModernBERT | the word-overlap check was wrong in both directions |
| Outcome judge | Qwen3-4B-Instruct-2507 (no thinking mode) | Qwen3.5-2B | must beat fail recall 1/3; else do not build |

The limit is labels, not the model: 16 weak labels, 84 gold rows, 19 jobs with `xclass`.

## 3. Proposals, in order of value

| # | Change | Class | Effect (30 days, estimate) | Proof needed |
|---|---|---|---|---|
| P1 | Settle the price table (D1). Use one table for pi, the registry and the caps. Price 1-hour writes at 2 x. | owner decision | Makes every cost number and cap correct. | The invoice or the gateway rate card. |
| P2 | Role defaults in `integrations/pi/lib/agentdefs.ts`: scout = sonnet-5-5 medium; reviewer and worker = opus-5-5 high; fable only when the caller names it. The parent model is no longer the default. | X2 | Registry table: about -$2,400 of $3,353 (sub-agent fable calls at the opus rate). Scout part alone: about -85 % of scout cost with both tables. | D1. Then 2 weeks of done rate and capped rate by role, before and after. |
| P3 | Cheap-start for workers with a test oracle: start on sonnet when the brief names a test command; escalate on a failed test. Randomise 1 in 5 eligible jobs first (`explore` note in `route-log`). | X2 | Unknown. Sonnet costs 4 to 6 times less at equal turns. | Randomised arm: pass rate of the named test, cost, turns. Minimum 30 jobs in each arm. |
| P4 | 5-minute cache TTL for sub-agents (`cacheRetention` short for children), 1-hour TTL for main sessions. | X2 | +22 M base-token units in 17 days: about $13 each day at the fable price. | Find where pi sets `long` now (the env var is not set). Compare write premium and gap savings one week later. |
| P5 | Join outcomes: write `state`, `capped`, turns, cost and the test result of each job into `route_log` (`passed` field). Fixed list for `task_type`. Record `xclass` on each spawn, not only on xval jobs. | X2 | No direct saving. Gives the label that P3, P7 and `route-advise` need. | `labels report` shows more than 2 % labelled after 2 weeks. |
| P6 | Cost cap from the brief: set `max_cost` from the role and the median of earlier jobs in that folder; give a turn budget in the brief. Stop "killed on cost with no report": write the report at the hard stop too. | X2 | Part of $756 (killed, no report) and of the 32 % capped spend. | Capped share and killed share by role, 30 days. |
| P7 | Local classifier bench (1 day): label 300 briefs by hand (role, tier needed, X class). Compare kNN on nomic, kNN on Qwen3-Embedding-0.6B, ModernBERT-base head. Record accuracy, p50 latency, memory. | X0 | Replaces the keyword X class (about 36 % wrong in the sample). | Held-out accuracy above the keyword rule by more than the CI; latency below 300 ms. |
| P8 | Compaction: build P3 (cache-prefix summary) and test a 250 k trigger on main sessions. | X2 | Summary cost $183 -> about $56. Trigger: up to 20 % of main input tokens (older estimate). | 5 live events for the summary; one week A/B for the trigger with the id-recall check. |
| P9 | Hygiene: commit or drop the fable-5-2 diff; correct `status` for the local model; set `APEX_RETRY_AB=1` or delete the readout; resolve the 16 doc conflicts in one decisions file. | X1/X2 | Trust in the readouts. | - |

Not proposed:
- A prompt-only difficulty router. The literature and the teacher experiment (student rho 0.71 = length only) say it does not work.
- More local generation lanes. The offload data shows 1 saving call in 92, and the 27 B model does not fit this machine.
- A keep-alive ping. It was measured as not worth it (`PLAN-system-design-optimizations.md:125`).

## 4. Owner decisions needed

| # | Decision |
|---|---|
| D1 | Which opus-5-5 and sonnet-5-5 prices are correct: 15/1.50/75 and 3/0.30/15 (pi), or 4/0.20/20 and 2/0.10/10 (registry)? What is the fable-5-2 price? |
| D2 | P2: may sub-agents stop inheriting fable? Which model is the worker default? |
| D3 | P3: OK for a randomised sonnet arm on test-verified worker jobs? |
| D4 | P7: who labels the 300 briefs (owner blind sample or a second model family)? |

## 5. Limits of this review

1. All USD values are recorded estimates from a price table, not billing.
2. Savings in section 3 are estimates. P2 assumes equal calls and tokens on the new model.
3. Done rate is not quality. No finding here measures answer correctness.
4. The three scout results were not checked line by line. The local-model table has no local latency numbers.
5. Claude Code and Codex traffic is only in the proxy readouts (7 days, $1,622 modeled), not in sections F2 to F5.

## 6. Part 2: work done after the owner decisions (2026-12-17)

Owner decisions: D1 use approximate ratios; D2 my decision, as an A/B test; D3 yes; D4 a fleet of agents with cross-validation; plus "try haiku for the labels and compare".

### 6.1 Prices (P1)

Source: the pricing page `platform.claude.com/docs/en/about-claude/pricing`, read 2026-12-17 (USD per 1M tokens).

| Model | Input | Output | Cache read | 5-min write | 1-hour write | Ratio class (input, write, output) | Ratio class (read) |
|---|---|---|---|---|---|---|---|
| haiku-5-5 | 0.10 | 0.50 | 0.01 | 0.125 | 0.20 | 0.05 | 0.1 |
| haiku-4-5 | 1 | 5 | 0.10 | 1.25 | 2 | 0.5 | 1 |
| sonnet-5-5 | 2 | 10 | 0.10 | 2.50 | 4 | 1 | 1 |
| opus-5-5 | 4 | 20 | 0.20 | 5 | 8 | 2 | 2 |
| fable-5-2 | 8 | 40 | 0.20 | 10 | 16 | 4 | 2 |

- The registry table was correct for opus and sonnet. The pi table was wrong (opus 3.75 times too high, cache read 7.5 times).
- Changed: `~/.pi/agent/models.json` cost fields of the 5 models (`cacheWrite` = the 1-hour price). Backup: `models.json.bak-20261217-prices`.
- Changed: `model_registry.py` fable-5-2 = 8 / 0.20 / 40.
- Effect: a `max_cost` value now lets an opus job do about 3 to 4 times more work than before. The cap is now in real USD.

### 6.2 Cache TTL for sub-agents (P4): not possible from the client

Probe through the proxy (one request each, new prefix of 19.8 k tokens):

| Model | `cache_control` with no ttl | with `ttl: "5m"` |
|---|---|---|
| haiku-5-5 | 5-minute write | 5-minute write |
| sonnet-5-5, opus-5-5, fable-5-2 | 1-hour write | 1-hour write |

The upstream writes a 1-hour entry for the three large models also when the request asks for 5 minutes. P4 is closed. Each write on these models costs 2 x input.

### 6.3 Labels (D4, P5, P7): 300 jobs, 4 labelers

Data: `~/dev/ml/rsi/route_labels` (`LABEL_GUIDE.md`, `batch_*.jsonl`, `labels_*`, `consensus.json`, `compare.py`, `bench_local.py`).
Sample: 300 of 1,172 pi jobs, stratified by role, model family and end state (cheap models and not-done jobs sampled 2 x). The labelers did not see the model.

Agreement and cost (reference = the items where sonnet and gpt agree):

| Labeler | task_type | difficulty | xclass | test oracle | outcome | Fail recall | List USD for 300 items |
|---|---|---|---|---|---|---|---|
| sonnet-5-5 vs gpt-6.1-sol (kappa) | 0.82 | 0.56 | 0.66 | 0.56 | 0.75 | - | 3.69 (sonnet) |
| haiku-5-5 (accuracy) | 0.89 | 0.81 | 0.91 | 0.97 | 0.96 | 57/57 | 0.22 |
| haiku-4-5 (accuracy) | 0.67 | 0.59 | 0.82 | 0.89 | 0.80 | 29/57 | 1.58 |

- haiku-5-5 agrees with gpt as well as sonnet does (outcome: 0.88 against 0.85) at 6 % of the sonnet cost.
- haiku-4-5 is not good enough: it finds half of the failures and gave "unknown" 39 times.
- haiku-5-5 is a usable outcome judge. The local judge (ornith:35b) had fail recall 1/3.
- Limit: haiku-5-5 and sonnet are one model family. The reference has no human label.

Outcome against the end state (consensus of sonnet, gpt, haiku-5-5):

| End state | n | success | partial | fail |
|---|---|---|---|---|
| done, not capped | 203 | 0.83 | 0.15 | 0.02 |
| done, capped | 41 | 0.05 | 0.93 | 0.02 |
| not done | 56 | 0.00 | 0.02 | 0.98 |

Worker outcome by model (labels weighted back to the population mix of end states):

| Model | Labels | success | partial | fail | Capped share (all jobs) |
|---|---|---|---|---|---|
| opus | 114 | 0.46 | 0.33 | 0.21 | 0.22 (+0.09 killed on cost) |
| fable | 58 | 0.47 | 0.35 | 0.18 | 0.19 |
| sonnet | 28 | 0.77 | 0.15 | 0.08 | 0.00 |

Workers that finished clean, difficulty 3: opus 0.72 (n=40), fable 0.64 (n=25), sonnet 0.71 (n=14).

- Fable workers are not better than opus workers. Fable costs 2 x on writes and output.
- Sonnet workers are not worse on the tasks they got. This is not a randomised result.
- The cost cap made the partial results: 93 % of capped jobs are "partial". The cap was in wrong USD (6.1).
- X0 work: 0.80 success. X2 work: 0.41. X3 work: 0.00 (n=7).

### 6.4 Local classifier bench (P7)

Input: the brief (2,000 characters) and the role. 5 folds, grouped by folder (no folder is in train and test). Accuracy:

| Method | task_type | difficulty | xclass | test oracle | Time per brief |
|---|---|---|---|---|---|
| Majority class | 0.21 | 0.76 | 0.56 | 0.66 | - |
| Regex for test commands (in the A/B code) | - | - | - | 0.45 | 0 |
| TF-IDF + logistic regression | 0.74 | 0.75 | 0.86 | 0.91 | below 1 ms |
| nomic-embed-text + logistic regression | 0.80 | 0.81 | 0.89 | 0.95 | 46 ms |
| Qwen3-Embedding-0.6B 4-bit (MLX) + logistic regression | 0.77 | 0.77 | 0.87 | 0.92 | 441 ms (not tuned) |
| bge-small-en-v1.5 (MLX) + logistic regression | 0.72 | 0.79 | 0.88 | 0.94 | 240 ms (not tuned) |
| haiku-5-5 (remote) | 0.89 | 0.81 | 0.91 | 0.97 | seconds |
| haiku-4-5 (remote) | 0.67 | 0.59 | 0.82 | 0.89 | seconds |

- nomic-embed-text with a logistic head is the best local method. It is in use already. No new model is necessary.
- It is better than haiku-4-5 and near haiku-5-5 for xclass and the test oracle.
- "Difficulty" has almost no signal above the majority class. This agrees with the literature.
- ModernBERT-base and embeddinggemma did not run in `mlx-embeddings` 0.1.0. They are not measured.
- The regex finds 15 % of the briefs with a test oracle (precision 0.93).

### 6.5 Route arm A/B (P2, P3)

- Code: `integrations/pi/lib/routearm.ts`, call in `apex-agents.ts`, fields `route_arm`, `route_eligible`, `parent_model` in `meta.json`. Readout: `python3 scripts/route_ab_report.py`.
- Arms: scout to sonnet 50 %; worker with a test command (regex) to sonnet 20 %; worker or reviewer under a fable parent to opus 50 %. An explicit model is never changed. `APEX_ROUTE_AB=0` stops the test.
- Review: xval X2 round 1 NO-GO (1 P1: inherited thinking `max` went to sonnet or opus). Fixed. Round 2 on the diff: GO. Tests: 260 pass (245 before).
- State: merged to local `main` (`7eb10dc`). Not pushed. It is active in each pi session that starts or reloads after the merge.

### 6.6 Open

| # | Item |
|---|---|
| 1 | The sonnet arm for workers will fill slowly: the regex matches about 18 % of worker briefs, and the arm takes 20 % of these. |
| 2 | P5: a nightly outcome label with haiku-5-5 (one job in each call is not validated; the 0.96 is for 50 jobs in one context). |
| 3 | P6: measure the capped share again after one week with the corrected prices, before a change to the cap code. |
| 4 | P8: compaction (cache-prefix summary, 250 k trigger) is not started. |
| 5 | P9: `apex-router status` for the local model, `APEX_RETRY_AB`, the 16 doc conflicts. |

### 6.7 Part 3 (2026-12-17, owner: "raise it", "push", "start now")

- Route arm: `worker-sonnet-test` is now 50 % (was 20 %). The split for an eligible worker under fable is 50 / 25 / 25. xval X2: GO.
- Outcome labels: `scripts/job_outcome_labels.py`, opt-in step in `apex-router nightly` (marker file `labels/job_outcomes.on`).

Judge in script mode (10 jobs in one call, no agent, no thinking), 300 jobs, reference = sonnet and gpt agree:

| Field | Accuracy |
|---|---|
| outcome | 0.89 (fail recall 55/57, partial 48/53, success 124/145) |
| has_test_oracle | 0.95 |
| task_type | 0.85 |
| xclass | 0.84 |
| difficulty | 0.83 |

- The agent mode (50 jobs in one context) gave 0.96. The script mode calls some "success" jobs "partial". It finds the failures as well as before.
- Group size 25 and adaptive thinking gave the same result (0.89 to 0.90).
- Cost: about $0.26 for 1,000 jobs at the list price.

## 7. Part 4 (2026-12-17): improvements and architecture changes that are in `main`

The owner ordered all items of the proposal list. The numbers below are measured on this machine. All USD
values are price-table estimates.

### 7.1 New findings

| Finding | Numbers |
|---|---|
| Task size and the harness decide more than the model | Worker jobs above 60 turns: 57 % of the worker cost, success 0.19 to 0.31. Jobs of 16 to 60 turns: 0.51 to 0.55. |
| Most failed jobs are not wrong work | Of about 160 failed worker jobs, 10 ended normally with a bad result. The others: cost kill, time-out, cancel, auth failure, 502. |
| The cost kill with no report is an old defect | 47 jobs, none after 2026-10-27. The soft cap corrected it. No cap code changed. |
| A long context is not the cost driver on fable | Cost for each turn, turns 1-20 against 81-120: fable $0.138 and $0.140; opus $0.045 and $0.090; sonnet $0.025 and $0.068 (126 jobs of 81 turns or more). |
| A fable worker turn costs about 3 times an opus worker turn | Same table. The worker success is equal (0.41 and 0.42). |
| A compaction used no cache | 80 compactions, about 213,000 full-price input tokens each. The cache-prefix summary uses 245 input tokens and reads the context from the cache. |
| Auth failures come in the middle of a run | 20 jobs, 45 turns done on average. After a failure the next good reply came 0 to 2,200 s later; 7 of 19 within 40 s. |

### 7.2 Changes

| Item | Change | Where | State |
|---|---|---|---|
| 1 | Brief size advice at `agent_spawn` (more than 10 steps or 5,000 characters); `brief_steps`, `brief_chars` in `meta.json` | `lib/briefsize.ts` | Live after `/reload` |
| 2 | Thinking arm: a worker with inherited thinking high, xhigh or max gets medium with probability 0.5 (`think_arm`) | `lib/routearm.ts` | Live after `/reload`; collects data |
| 3 | One resume after an auth failure or a proxy 502 (600 s delay, same session, not after the final report) | `lib/agents.ts` | Live after `/reload` |
| 4 | `result.md` of a cost-killed job starts with a PARTIAL line, the last assistant text and the resume command | `lib/agents.ts` | Live after `/reload` |
| 5 | Local brief classifier in shadow mode (`pred_xclass`, `pred_test_oracle`, `pred_task_type`); 22 to 70 ms | `lib/routeclassifier.ts`, `scripts/train_route_classifier.py` | Live after `/reload`; no decision uses it |
| 6 | `model-routing` skill: current model ids, price classes, measured rules | `~/.agents/skills/model-routing/SKILL.md` | Done (backup `SKILL.md.bak-20261217`) |
| A1 | Checkpoint and hand-off: design only. The addendum shows a small cost gain, so it is not built | `docs/DESIGN-checkpoint-handoff.md` | Proposal |
| A2 | Tool `wait_until`: a shell check in a loop with no model calls; progress events keep the parent job from an idle time-out | `apex-wait.ts`, `lib/waituntil.ts` | Live in new pi sessions |
| A3 | One job record: `apex-router job-record build` and `report --by <field>` | `src/apex_router/job_record.py` | Live; nightly step |
| A4 | Route table as data: `route_arms` in the model registry, built-in defaults | `lib/routetable.ts`, `model_registry.py` | Live after `/reload` |
| A5 | Decision tier: local classifier before a call (item 5), haiku-5-5 judge after a call (nightly labels) | see items 5 and A3 | Shadow mode |
| A6 | Outcome with no model: git class of each job (`no_commit`, `not_merged`, `reverted`, `fixed_later`, `kept`) from `git_head_start`, `git_head_end`, `git_dir` | `job_record.py`, `lib/agents.ts` | Collects data from now |
| A7 | Cache-prefix compaction summary is the default (time limit 180 s, stop after a cache miss, replay only after a good reply) | `apex-compact.ts`, `lib/compactrun.ts` | Live in new pi sessions |

### 7.3 Reviews

| Change | Class | Rounds | Result |
|---|---|---|---|
| Cache-prefix compaction default | X2 | 1 | GO; 2 P2 corrected (replay after a failed request; replay call for an aborted compaction) |
| All other code | X2 | 2 | Round 1 NO-GO: 2 P1 (the training script accepted a remote embedding URL; a slow `wait_until` pattern blocked the agent process) and 3 P2. Round 2 GO; 1 P2 and 1 P3 corrected. |

Tests: 324 pi tests pass (260 before). The Python suite: 4,106 passed before the review corrections; the changed
test files pass after them.

### 7.4 Not done, and why

1. The hand-off for long jobs is not built (7.1: small cost gain; the size advice and the thinking arm come first).
2. No decision uses the classifier. Compare `job-record report --by pred_test_oracle` with the regex arm first.
3. The local lanes: see 7.6 (owner order "remove if no longer needed").
4. A bandit does not replace the fixed 50 % arms. The A/B needs 30 jobs in each arm first.
5. The owner blind sample (20 jobs each week) is an owner action.

### 7.5 Read the results (after about one week)

1. `python3 scripts/route_ab_report.py` (model arms and the thinking pair).
2. `apex-router job-record build`, then `apex-router job-record report --by think_arm --since 14` and `--by git`.
3. `~/.apex-router/pi-compact/*.jsonl`: `path` must be `p3-replay`, and `p3_cache_read` must be near `tokens_before`.

### 7.6 Local lanes on this machine (owner order: "remove if no longer needed")

Use in the last 30 days, from the lane telemetry, the Ollama log and the pi sessions:

| Part | Use | Consumer of the output | Result |
|---|---|---|---|
| Review lane (`post-commit` links in 3 repos, queue, `com.apex.ornith-drain`) | 1,266 jobs since August, 16 in December; 0 gated, all escalated | None | Retired |
| Daily codeqa questions and offload report (`com.apex.ornith-daily`) | 176 questions, all from the timer; 0 from a person or an agent | A report with numbers that did not change | Retired |
| Local measure-only proxy, port 8789 (`com.apex.local-qwen-proxy`) | About 9 requests each day, all from the two parts above | None | Retired |
| Local judge (nightly judge probe, `labels judge`, skill bench) | Probe: skipped, no endpoint. `labels judge`: last run 10-07. Bench: corpus exhausted. | - | Nothing runs; nothing to stop |
| pi `ollama` provider, `qwen3.8:27b-mlx` | 19 assistant messages in 2 sessions (11-20, 12-09) | The owner | Kept |
| `nomic-embed-text` | 17,345 embedding calls in December; the brief classifier | Classifier, memory index | Kept |
| codeqa on demand | 0 questions outside the timer | Skills name it; it uses Ollama directly | Kept (no running part) |
| Mesh jobs | Active | Other machines of the owner | Kept |
| Product code `src/apex_router/ornith` | 27 files, 4,161 lines; 16 modules import it; 92 test files | codeqa, mesh, the pi `>>local` family, the install flags of the public package | Kept: parts that stay need it |

The retired parts are in `~/.apex-router/retired/local-lanes-20261217/` with a `README.md` and a `restore.sh`.
No data was deleted. Task class X1 (reversible, this machine only): no xval; self-check done (no job in launchd,
port 8789 closed, queue empty, Ollama, the classifier, the main proxy and the mesh jobs still run).

### 7.7 Local models: state and proposal (owner: "think about better, lighter and faster alternatives")

Status: proposal. No model was pulled, changed or deleted. Machine: Apple M4 Pro, 48 GB; 6.8 of 8 GB swap in
use with no chat model loaded.

Measured state of the three roles:

| Role | Model now | Measured | Verdict |
|---|---|---|---|
| Embedding and classification | `nomic-embed-text` (137 M, 370 MB loaded) | 36 to 60 ms warm, 321 ms cold; xclass 0.89, test oracle 0.95; 17,345 calls in December | Good. Best of 3 local options. haiku-5-5 is 2 points higher, so the room is small. |
| Chat, agent in pi, codeqa | `qwen3.8:27b-mlx` (27.8 B, 17 GB) | 181 calls in December: p50 86 s, p90 120 s. codeqa: p50 110 s for a 9,400-token prompt. pi session 12-09: 1 to 4 minutes for each turn, then 6 time-outs of 5 minutes at about 57,000 tokens of context. | Too heavy for this machine. This is the model to replace. |
| Judge and review | none in use | qwen 27 B: 35 of 35 reviews escalated, audit 3/6. ornith 35 B judge: fail recall 1/3. haiku-5-5: fail recall 55/57 at about $0.26 for 1,000 jobs. | No cost reason for a local judge. The only reasons are privacy and offline use. |

Candidates in the Ollama registry (read on 2026-12-17; size is the default tag; no quality number is known here):

| Role | Candidate | Size | Note from the registry |
|---|---|---|---|
| Chat and agent | `qwen3.5:9b` | 6.6 GB | same family as the model now; 256K context |
| Chat and agent | `ornith-1.5:9b` | 6.6 GB | "agentic coding"; `install.sh` names it as the small tier |
| Chat and agent | `mimo-v2.6:9b` | 6.6 GB | "code and agent workflows" |
| Chat and agent | `lfm2.5:8b` (8B-A1B) | 5.2 GB | "fast, reliable tool calling"; 1 B active parameters; 125K context |
| Chat and agent | `gemma4:12b` | 7.7 GB | 256K context |
| Chat and agent | `nemotron-3-nano:4b` | 2.8 GB | 256K context |
| Judge, decision | `tev1:0.8b`, `tev1:4b` | 0.8 GB, 2.8 to 4.4 GB | "decision model for fast classification" |
| Judge, decision | `nimble-v3:9b` | 5.6 to 9.3 GB | "classification, routing, and scoring"; 32K context |
| Embedding | `granite-embedding:30m` | 63 MB | English only |
| Embedding | `embeddinggemma-2:270m` | 304 MB | 256K context |
| Embedding, decision | `laya` | 844 MB | ModernBERT-large fine-tune |

Proposal:

1. Embedding: keep `nomic-embed-text`. Add `keep_alive` of 24 h to the classifier request (the model then stays
   loaded; 370 MB), and a TF-IDF fallback (below 1 ms, xclass 0.86, test oracle 0.91) for the time when Ollama is
   down. Bench `granite-embedding:30m` and `embeddinggemma-2:270m` only because the bench exists already.
2. Chat and agent: replace the 27 B model with a model of 9 B or less after a bench. Expected speed gain from the
   parameter count: about 3 times (assumption, not measured).
3. Judge: bench `tev1` and `nimble-v3` on the 300 labelled jobs only if job text must stay on this machine.
   Pass limit: accuracy 0.89 and fail recall 50 of 57.
4. Disk: `Ornith-1.0-35B-4bit` (19 GB, its server is retired) can go now. The 27 B model (17 GB) can go after item 2.

Bench for item 2 (all local, about 25 GB of downloads):

| Test | Input | Measure | Baseline (27 B) |
|---|---|---|---|
| Speed | prompts of 10,000 and 50,000 tokens; the same prefix two times | load time, prompt tokens/s, output tokens/s, time of the second call, memory | p50 86 s for each call |
| Agent | 10 fixed read-only tasks with `pi -p --provider ollama` | tasks done, turns, time, errors | 6 time-outs in 18 turns |
| codeqa | the 8 fixed questions | grounded and hallucinated citations, time | 300 hallucinated of 3,549 citations; p50 110 s |

Replace the 27 B model if a candidate is 2 times faster or more and not worse in the agent test and the codeqa test.

### 7.8 Local model bench: results (2026-12-17, owner order "run")

Done from 7.7: `keep_alive` 24 h and the TF-IDF fallback are in `main` (2 xval rounds, GO; the fallback gives
xclass 0.88, test oracle 0.93, task type 0.70 in the grouped CV). `Ornith-1.0-35B-4bit` is deleted (19 GB).

Method: Ollama 0.32.14, one model loaded at a time, `num_ctx` 65536, `think: false`, temperature 0. Driver and raw
results: `~/dev/ml/rsi/local_model_bench/` (`bench.py`, `results/<model>/`). `mimo-v2.6:9b` has no result: the
pull needs a newer Ollama version (HTTP 412).

Speed (cold = the first call with this prompt; the prompts are about 11,400 to 13,900 and 41,600 to 50,900 tokens,
because each tokenizer counts differently):

| Model | Memory (GB) | Prompt tokens/s, small / large | Time of the large prompt, cold (s) | Same prefix again (s) | Output tokens/s |
|---|---|---|---|---|---|
| `nemotron-3-nano:4b` | 3.9 | 476 / 367 | 140 | 7.8 | 46 |
| `lfm2.5:8b` | 6.1 | 1,501 / 918 | 46 | 4.3 | 80 |
| `qwen3.5:9b` (2 runs) | 7.2 to 7.7 | 371, 373 / 290, 296 | 145, 141 | 2.7, 9.3 | 34, 35 |
| `ornith-1.5:9b` | 7.4 | 378 / 298 | 141 | 4.9 | 36 |
| `gemma4:12b` | not reliable (Ollama shows 1.6) | 224 / 168 | 274 | 1.3 | 15 |
| `qwen3.8:27b-mlx` (now) | 25.3 | 115 / 101 | 414 | 8.6 | 26 |

Agent test (10 fixed read-only lookup tasks in pi, tools `read,grep,find,ls`, limit 300 s for each task) and codeqa
(the 9 fixed questions through `deliver`; each citation is checked against the code):

| Model | Agent: tasks correct | Agent: time for 10 tasks (s) | codeqa: grounded / hallucinated citations | codeqa: answers with no result | codeqa: median time (s) |
|---|---|---|---|---|---|
| `nemotron-3-nano:4b` | 6 of 10 | 208 | 9 / 0 | 4 with no citation, 1 failed | 30 |
| `lfm2.5:8b` | 7 of 10 | 265 | none | 9 of 9 failed | 28 |
| `qwen3.5:9b` | 10 of 10, 10 of 10 | 250, 260 | 24 / 4 (14 %) | 2 with no citation | 46 |
| `ornith-1.5:9b` | 10 of 10, 10 of 10 | 179, 148 | 40 / 6 (13 %) | 1 with no citation | 45 |
| `gemma4:12b` | 10 of 10 | 458 | 28 / 2 (7 %) | 1 with no citation | 78 |
| `qwen3.8:27b-mlx` (now) | 10 of 10, 10 of 10 | 223, 445 | 38 / 4 (10 %) | 1 with no citation, 1 failed | 114 |

Findings:

1. The 27 B model is slow on the prompt, not on the output: 101 to 115 prompt tokens/s. A cold prompt of 41,700
   tokens takes 414 s. This is above the 5-minute request limit of pi and explains the 6 time-outs of 12-09.
   The codeqa median of 114 s agrees with the 30-day value (110 s).
2. The two 9 B models read a prompt 2.9 to 3.3 times faster, answer codeqa 2.5 times faster and use 7.4 GB, not 25.3 GB.
3. In the agent test the gain depends on the context size. With small contexts the 27 B model is as fast as the
   9 B models (223 s). In its second run one task read a large file and took 176 s (445 s in total).
4. `lfm2.5:8b` is the fastest model, but it writes its thinking into the reply text and ignores `think: false`.
   All 9 codeqa answers ended with "Answer truncated", and the needle answer did not fit in 48 tokens.
   `nemotron-3-nano:4b` gave 2 empty replies and 2 wrong answers. Both fail the agent test.
5. `gemma4:12b` is 2 times slower than the 27 B model in the agent test and has the lowest output speed.

Decision by the rule of 7.7: `ornith-1.5:9b` is the candidate. It is about 3 times faster on the prompt and equal in
the agent test in 2 runs. `qwen3.5:9b` has the same speed and is second (fewer citations, slower agent runs).
`install.sh` names the same model family as the small tier (`hf.co/ornith-ai/Ornith-1.5-9B-GGUF:Q4_K_M`); the bench
used the registry tag `ornith-1.5:9b`, which can be a different build.

Limits of this result:

- The agent tasks are easy lookups. Three models got 10 of 10, so this test cannot show a quality difference between
  9 B and 27 B. Hard coding work was not measured.
- codeqa measures only if a citation is real, not if the answer is correct. The hallucinated share (13 % against
  10 %) comes from 46 and 42 citations: the difference is not above noise, and the sample cannot prove "equal".
- One run for most cells. The repeated cells show the noise: prompt speed within 2 %, agent time up to 2 times.
- Other pi sessions used the machine during the runs (load average 4 to 22). Ollama used a context of 32,768
  tokens in pi, and the models were thinking in pi also with `--thinking off`.

#### Changes after the bench (owner order, 2026-12-17)

| Change | State |
|---|---|
| Local tier | `apex-router ornith-tier 9b --family ornith` wrote `~/.apex-router/ornith.env` (`ORNITH_API_MODEL=ornith-1.5:9b`). The tier `9b` is in `local_families` of `~/.apex-router/models.json`; the family `qwen` is removed. A codeqa question with no `ORNITH_*` variable answered in 41 s with this model. |
| Deleted models | `qwen3.8:27b-mlx`, `nemotron-3-nano:4b`, `lfm2.5:8b`, `qwen3.5:9b`, `gemma4:12b`. The 27 B tag is still in the Ollama registry, so a new pull can restore it. |
| Ollama | 0.32.14 to 0.40.23 (`brew upgrade ollama`). The launchd label is now `sh.brew.ollama`. The embedding call and the classifier work as before. |
| pi | The provider `ollama` in `~/.pi/agent/models.json` has only `ornith-1.5:9b`. |

Backups: `~/.apex-router/models.json.bak-20261217-tier`, `~/.apex-router/ornith.env.bak-20261217-tier`,
`~/.pi/agent/models.json.bak-20261217-tier`.

Second bench on Ollama 0.40.23 (results in `results_0.40.23/`):

| Model | Memory (GB) | Prompt tokens/s, small / large | Output tokens/s | Agent: tasks correct, time (s) | codeqa: grounded / hallucinated | codeqa: failed, median time (s) |
|---|---|---|---|---|---|---|
| `ornith-1.5:9b` | 6.2 | 386 / 304 | 38 | 10 of 10, 145 | 42 / 10 (19 %) | 0, 43 |
| `mimo-v2.6:9b` | 11.5 | 456 / 400 | 36 | 9 of 10, 286 | 14 / 5 (26 %) | 2, 38 |

1. The upgrade did not change the speed of `ornith-1.5:9b` (2 % faster, inside the noise). The memory is 1.2 GB lower.
2. `mimo-v2.6:9b` reads a prompt 1.2 to 1.3 times faster than `ornith-1.5:9b`, but it uses 11.5 GB, failed one agent
   task after 51 turns and failed 2 codeqa answers. It does not replace `ornith-1.5:9b`.
3. Citation quality is a risk. `ornith-1.5:9b` gave 16 hallucinated citations of 98 in two runs (16 %). The 27 B model
   gave 4 of 42 in the bench (10 %; the difference is not significant, one-sided Fisher p 0.22) and 300 of 3,549
   in 30 days of daily runs (8.5 %; against this rate the 16 of 98 is significant, binomial p 0.008). The 30-day
   runs had other digest states, so the comparison is not exact. The codeqa delivery path checks each citation and
   marks a hallucinated one, so a bad citation is visible. Read the rate again after 30 days of use.

Open after the delete of the 27 B model (these defaults still name `qwen3.8:27b-mlx`):

- Done (7.9): `apex-router explore` and `scripts/explore_pilot.py` now use the active local tier as the default model.
- `~/Library/LaunchAgents/com.apex.ollama-keepwarm.plist`: `APEX_KEEPWARM_MODEL`. The job is disabled.
- Outside this repo: `~/dev/ml/sec/vuln_triage/autoloop/qwen_driver.py` (default of `QWEN_MODEL`; last used in
  September) and `~/dev/ml/ornith/codeqa/__init__.py` (it also points to the retired port 8789).

### 7.9 Pilot: the local tier with haiku-5-5 as a pair for codeqa (owner question, 2026-12-17)

Question: can the cheapest cloud model correct the citation risk of the local tier (7.8)?

Method: the 9 codeqa questions, the same prompt, the same retrieved excerpts and the same citation check, answered by
`it-entra-claude-haiku-5-5` through the local proxy, 2 runs for each setting. A "clean answer" has 1 citation or
more and no hallucinated citation. Driver and results: `~/dev/ml/rsi/local_model_bench/pair_pilot.py`,
`results_pair/`. The cost is a price-table estimate.

| Model | Citations in each answer | Hallucinated citations | Clean answers | Median time (s) |
|---|---|---|---|---|
| `qwen3.8:27b-mlx` (1 run) | 4.7 | 4 of 42 (10 %) | 5 of 9 | 114 |
| `ornith-1.5:9b` | 5.4 | 16 of 98 (16 %) | 8 of 18 | 45 |
| haiku-5-5, thinking off | 6.1 | 22 of 109 (20 %) | 8 of 18 | 8 |
| haiku-5-5, thinking on, 4,000 tokens | 6.3 | 20 of 113 (18 %) | 9 of 18 | 11 |
| haiku-5-5, thinking on, 1,200 tokens (each answer cut) | 3.8 | 4 of 69 (6 %) | 13 of 18 | 9 |

Findings:

1. A complete haiku-5-5 answer has the same hallucinated share as `ornith-1.5:9b` (18 to 20 % against 16 %). The
   cloud model does not correct the citation risk.
2. The pair "local answer first, haiku-5-5 when the local answer is not clean" gives 18 clean answers of 36 (50 %),
   against 44 % for the local model alone. The second call is necessary for 56 % of the questions.
3. The question decides more than the model. One question was not clean for each model in each run, and the same
   questions fail again in run 2. The cause is probably in the retrieval or the digest: a model cites a file that the
   digest names but that the excerpts do not contain. This also makes the citation risk of 7.8 weaker as a model finding.
4. The 6 % of the cut answers is an artifact: a short answer has fewer citations. Do not read it as quality.
5. haiku-5-5 is 4 times faster than the local model (11 s against 45 s) and costs about $0.0035 for one question.
   It refuses the `temperature` field, and with thinking on the default limit of 1,200 tokens cuts each answer.

Decision: no quality cascade for codeqa. A pair is useful only for availability (Ollama down, time limit, cut
answer) or for speed, and it sends code excerpts through the proxy to the cloud model. The better next step for
citation quality is the retrieval: look at the 3 questions that are never clean.
Limits: 9 questions, 2 runs; "clean" checks only that a citation is real, not that the answer is correct.

