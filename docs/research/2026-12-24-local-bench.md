# Local model bench: small candidates against the active local models (2026-12-24)

Machine: Apple M4 Pro, 48 GB. Ollama 0.40.23 (no update was necessary).
Active models: chat tier `ornith-1.5:9b`, embedding `nomic-embed-text`. This bench changed no active setting.
Script: `scripts/bench/local_bench.py`. Raw rows stay in `/tmp/local-bench` (they hold local text).

## 1. Lanes, eval sets and metrics

| Lane | Model it uses | Code | Eval set | Metric | Measured |
|---|---|---|---|---|---|
| Codegen offload | local chat tier | `ornith/offload_lanes.py:codegen_lane` | `benchmarks/codegen_probe.jsonl` (3), `benchmarks/codegen_hard.jsonl` (8), `state_bench.BUILTIN_SUITE` (6), plus HumanEval rows 0-39 (public, 40) | pass rate of the caller tests (`run_python_tests`) | yes, n=57 |
| Outcome-label judge | `APEX_LABEL_JUDGE` (default `ornith:35b`) | `labels.py:judge_call` | `~/.apex-router/labels/gold/consensus.csv` + `sheet.csv`: 84 rows with outcome success/partial/fail | accuracy, votes at confidence >= 0.9, bad-task recall | yes, n=84 |
| Review pre-filter | local chat tier | `offload_lanes.review_lane`, `ornith/review_preread.py` | none with ground truth | precision / recall of findings | no |
| Mail plain text | `APEX_MAIL_PLAIN_MODEL` (default `ornith:35b`) | `mail.py` | none | none | no |
| Explore / codeqa / remote ask | local chat tier | `explore/backends.py`, `codeqa/`, `remote/ask.py` | none with a local-model metric | none | no |
| Route classifier (brief -> xclass, oracle, task type) | `nomic-embed-text` | `scripts/train_route_classifier.py` | `~/dev/ml/rsi/route_labels`: 300 briefs, reference = sonnet and gpt agree | logistic regression, 5-fold CV grouped by folder, accuracy | yes, n=235-256 per head |
| Task-type refine, world model, memory search, booksearch, exemplars | `nomic-embed-text` | `classify.py`, `route_resolve.py`, `worldmodel/embed.py`, `scripts/memory_search.py`, `scripts/booksearch.py`, `ornith/exemplars.py` | none with labels | none | no |

## 2. Models

| Model | Role | Quant | Disk | Pulled now | Note |
|---|---|---|---|---|---|
| `ornith-1.5:9b` | active chat | Q4_K_M | 6.6 GB | no | |
| `gemma4:12b` | chat candidate | nvfp4 (4-bit) | 7.7 GB | yes | 12.4B parameters, thinking default on; bench sends `think: false` |
| `nomic-embed-text` | active embedding | F16 | 274 MB | no | |
| `qwen3-embedding:0.6b` | embedding candidate | Q8 (default tag) | 639 MB | yes | |
| `Qwen3-Reranker-0.6B` | reranker candidate | - | 0 | no | Ollama library has no official tag. `ollama pull dengcao/Qwen3-Reranker-0.6B` failed: "file does not exist". |

Disk space used by new models: `~/.ollama/models` went from 6.4 GiB to 14 GiB (+7.6 GiB; 7.7 GB + 0.64 GB).

## 3. Chat models: speed and JSON schema

Same 5 prompts, `num_predict` 256, `num_ctx` 8192, temperature 0, `think: false`. Cold load: model unloaded before each run.

| Model | Size in `ollama ps` | Cold load s (ornith n=5, gemma4 n=4) | Cold TTFT s (same n) | Warm TTFT s, median (n=5) | Decode tok/s, median (n=5) | Prompt tok/s, median (n=5) |
|---|---|---|---|---|---|---|
| `ornith-1.5:9b` | 4.9 GB | 3.84 / 3.86 / 5.10 / 5.88 / 10.79 | 3.94 / 3.96 / 5.22 / 6.00 / 11.41 | 0.166 | 38.0 | 170.9 |
| `gemma4:12b` | 7.7 GB | 2.82 / 2.91 / 4.02 / 4.22 | 2.98 / 3.06 / 4.23 / 5.36 | 0.235 | 52.8 | 240.8 |

The 5.88 s ornith load ran during the gemma4 download. The 10.79 s ornith load ran directly after the gemma4 download. Disk load can have made it slow.

JSON validity, judge prompt, 84 rows. "Valid" = parses and matches the judge schema (outcome enum, confidence 0-1, evidence enum).

| Model | `format: "json"` valid | `format: <JSON schema>` valid | n |
|---|---|---|---|
| `ornith-1.5:9b` | 0.952 (80/84; 4 rows had an `evidence` value outside the enum) | 1.000 | 84 |
| `gemma4:12b` | 1.000 | 1.000 | 84 |

## 4. Chat models: lane metrics

### Codegen lane (prompt and gate of `codegen_lane`; `num_predict` 1200)

| Model | Repo sets (n=11) | Builtin (n=6) | HumanEval 0-39 (n=40) | All (n=57) | Mean wall s per task |
|---|---|---|---|---|---|
| `ornith-1.5:9b` | 10 | 6 | 37 | 53 (0.93) | 4.16 |
| `gemma4:12b` | 11 | 6 | 38 | 55 (0.96) | 2.61 |

Discordant tasks: ornith only 1, gemma4 only 3. The difference (+2 of 57) is in the noise.

### Outcome-label judge lane (prompt v2; context built from the gold sheet columns, not from `context_export`)

Gold: 73 success, 8 partial, 3 fail. Always-success scores 0.869.

| Model | Format | Accuracy (n=84) | Votes at conf >= 0.9 | Vote accuracy | Bad tasks flagged (n=11) | Success called bad | Unknown | Mean s/row |
|---|---|---|---|---|---|---|---|---|
| `ornith-1.5:9b` | json | 0.810 | 29 | 0.931 | 2 | 0 | 10 | 2.49 |
| `ornith-1.5:9b` | schema | 0.667 | 61 | 0.885 | 3 | 2 | 20 | 2.50 |
| `gemma4:12b` | json | 0.631 | 64 | 0.828 | 6 | 6 | 20 | 1.38 |
| `gemma4:12b` | schema | 0.631 | 64 | 0.828 | 6 | 6 | 20 | 1.35 |

Paired (json): ornith right and gemma4 wrong on 21 rows; the opposite on 6 rows.

## 5. Embedding models: route classifier

Same 300 briefs, same labels, same grouped 5-fold CV as `train_route_classifier.py`. Time: `/api/embed` batches of 10.

| Model | Prefix | Dim | `ollama ps` | s per 100 texts | ms per single call (n=30) | xclass (n=239) | test oracle (n=235) | task type (n=256) | difficulty (n=235) |
|---|---|---|---|---|---|---|---|---|---|
| `nomic-embed-text` | `classification: ` | 768 | 335 MB | 3.77 | 35.7 | 0.904 | 0.949 | 0.797 | 0.804 |
| `qwen3-embedding:0.6b` | none | 1024 | 3.0 GB | 11.0 | 101.6 | 0.858 | 0.906 | 0.738 | 0.740 |
| `qwen3-embedding:0.6b` | `Instruct: ... Query: ` | 1024 | 3.0 GB | 11.26 | 105.7 | 0.858 | 0.915 | 0.781 | 0.783 |

Majority baselines: xclass 0.556, oracle 0.655, task type 0.207, difficulty 0.757.
The nomic numbers agree with the earlier bench (0.89 / 0.95 / 0.80).

## 6. Recommendation for each lane

| Lane | Decision | Measured difference (candidate - active) |
|---|---|---|
| Codegen offload | keep `ornith-1.5:9b`; `gemma4:12b` is a candidate for a larger codegen set | pass +2/57 (+0.035, noise); wall per task -1.55 s; decode +14.8 tok/s; resident +2.8 GB |
| Outcome-label judge | keep (do not use `gemma4:12b`) | accuracy -0.179 (json); vote accuracy -0.103; success called bad +6. Bad-task recall +4/11. |
| Judge `format` option | keep `"json"` for ornith | schema format: validity 0.952 -> 1.000, but accuracy 0.810 -> 0.667 |
| Route classifier embedding | keep `nomic-embed-text` | xclass -0.046, oracle -0.034 to -0.043, task type -0.016 to -0.059; 3x slower; 9x memory |
| Reranker | not measured | no repo lane reranks; Ollama has no rerank endpoint; pull failed |

## 7. Not measured

| Item | Cause |
|---|---|
| Review, mail, explore, codeqa, remote ask lanes | no eval set with ground truth in the repo |
| Task-type refine, world model, memory search, booksearch embeddings | no labelled retrieval set |
| Judge lane with the production `context_export` | `~/.apex-router/labels/gold.jsonl` does not exist, so `labels judge-bench` finds 0 gold tasks |
| `Qwen3-Reranker-0.6B` | no official Ollama tag; community pull failed; no rerank lane |
| `gemma4:e4b` / `e2b` | brief asked for one gemma4 tag; `12b` was used |
| Peak memory over a run | `ollama ps` gives the resident size after load only |
| Significance tests | n is small; the report gives paired counts only |

## 8. Notes

NOTE: `labels.py` `JUDGE_MODEL` and `mail.py` `PLAIN_MODEL` default to `ornith:35b`. `ollama list` has no `ornith:35b`. No override was found in `~/Library/LaunchAgents`.
NOTE: `labels judge-bench` needs `~/.apex-router/labels/gold.jsonl`. It does not exist. The gold rows are in `~/.apex-router/labels/gold/consensus.csv` (84 decided).
NOTE: the repo codegen eval sets hold 17 rows only (`benchmarks/` 11 + `BUILTIN_SUITE` 6). A lane decision needs a larger set.
NOTE: `ornith-1.5:9b` with `format: "json"` gives an `evidence` value outside the enum on about 5 % of judge rows. `judge_call` maps it to "other", so the lane accepts it.
NOTE: with `num_ctx` 8192, `ollama ps` shows `ornith-1.5:9b` at 4.9 GB, not the 7.4 GB in `models.json`.
