"""apex-router CLI — status / self-check entry point.

Kept intentionally tiny: the library is the product; this is the command the installer
calls to verify a working install and to report what's live (routing always; embedding
and local Ornith only if their services are up).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path


def _service_up(url: str, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return 200 <= r.status < 500
    except Exception:
        return False


def _status() -> dict:
    # Routing is ALWAYS available (pure-stdlib core). The two optional services are
    # probed, not required.
    # Both the embedding classifier and the local Ornith tiers are now served by the SAME ollama
    # instance (the MLX server on :8080 is retired), so one probe answers for both — but they stay
    # separate lines because a live ollama with no Ornith tier pulled is a real, distinct state.
    from .ornith import local_tier
    base = os.environ.get("ORNITH_URL") or local_tier.DEFAULT_URL
    ollama = _service_up("http://127.0.0.1:11434/api/tags")
    ornith = _service_up(f"{base.rstrip('/')}/v1/models")
    import apex_router  # noqa: F401 — import proves the package loads
    return {
        "package": "apex-router",
        "routing": "available",              # request-signal classifier + gate + table, 0 services
        "embedding_classifier": "available" if ollama else "unavailable (ollama/nomic not running)",
        "local_ornith_bench": (f"available (tier={local_tier.resolve().name})" if ornith
                               else "unavailable (ollama not running)"),
    }


def _dedup_bench_rows(rows: list) -> list:
    """Drop exact-duplicate bench rows by their identity tuple (astra F8), preserving order.
    A rerun that re-reads its own output must not multiply history."""
    seen = set()
    out = []
    for r in rows:
        key = (r.get("step_id"), r.get("model"), r.get("cell_id"), r.get("split"),
               r.get("window_id"), r.get("bench_run_id"), r.get("corpus_snapshot"))
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def _skill_bench(args) -> int:
    """Run the skill-quality benchmark (the SkillOpt borrow): paired A/B rollout of a skill
    doc vs the no-skill baseline on a task set, graded by executable tests, verdict behind
    apex's gate. Measure-only — reports whether the skill lifts quality; never deploys it.
    The frozen target model is the local Ornith tier (offline, free, deterministic-enough)."""
    from . import skillopt_bench as sb

    skill_path = Path(args.skill)
    skill_text = skill_path.read_text()
    skill_id = args.skill_id or f"skill:{skill_path.stem}"
    tasks = sb.load_tasks(args.tasks)

    # The FROZEN target model id — bound into the campaign identity (astra F5), so a changed
    # model can't merge into an old campaign. Resolve the resident local tier's model.
    from .ornith import local_tier
    model_id = args.model_id or local_tier.resolve().api_model

    def model_call(messages, arm):
        # Same model for both arms; only the injected skill differs. Pass model=model_id so the
        # ACTUAL model matches the one bound into the campaign snapshot (pass2 F3 — hashing the
        # id but sending the client default would let a changed model keep an old snapshot). A
        # transport failure must RAISE so run_bench DROPS the row (astra F1) — never scored as a
        # wrong answer, which would poison the deltas with fake evidence of the skill failing.
        from .ornith.ornith_client import chat_messages
        return chat_messages(messages, max_tokens=2048, enable_thinking=False,
                             raise_on_truncation=False, model=model_id).answer

    rows = sb.run_skill_bench(tasks, skill_id=skill_id, skill_text=skill_text,
                              model_id=model_id, model_call=model_call, window_id=args.window)
    # Persistence (astra F8): merge prior rows, DEDUP, and write only the UNIQUE set — so a
    # rerun with rows_in==rows_out can't triple-count history (which would eventually trip the
    # base bench's duplicate guard and block promotion). Dedup key = the identity tuple.
    if args.rows_in:
        p = Path(args.rows_in)
        if p.exists():
            prior = [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
            rows = _dedup_bench_rows(prior + rows)
    if args.rows_out:
        existing = []
        po = Path(args.rows_out)
        if po.exists():
            existing = [json.loads(x) for x in po.read_text().splitlines() if x.strip()]
        merged = _dedup_bench_rows(existing + rows)
        po.write_text("".join(json.dumps(r) + "\n" for r in merged))

    verdict = sb.grade_skill(rows, skill_id=skill_id, k=args.k, m_windows=args.m_windows)
    if args.ledger:
        sb.append_ledger(args.ledger, verdict, window_id=args.window)

    if args.json:
        from dataclasses import asdict
        print(json.dumps(asdict(verdict), indent=2))
    else:
        print(sb.format_verdict(verdict))
    return 0


def main(argv=None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["post-comment"]:
        from .post_comment import main as _post_comment
        return _post_comment(raw[1:])
    if raw[:1] == ["xval"]:
        # Adaptive `codex exec` wrapper for cross-validation. Dispatched BEFORE argparse: its args are
        # codex's (-m/-s/-c/review …), which this parser must not try to interpret.
        from .xval_router import main as _xval
        return _xval(raw[1:])
    if raw[:1] == ["labels"]:
        # Task outcome labels (weak rules + local judge + gold). Own subcommands, like zeno.
        from .labels import main as _labels
        return _labels(raw[1:])
    if raw[:1] == ["mesh"]:
        # Opt-in LAN mesh (docs/DESIGN-lan-mesh.md): discovery, leader, pooled metrics. Own subcommands.
        from .mesh.cli import main as _mesh
        return _mesh(raw[1:])
    if raw[:1] == ["zeno"]:
        # Zeno frontier report (diminishing reliability returns, horizon compounding, failure-mode
        # discovery). Own subcommands, so it parses its own args like xval.
        from .zeno import main as _zeno
        return _zeno(raw[1:])
    if raw[:1] == ["ste"]:
        # ASD-STE100 format: the rules block, the brief template, the mechanical checker. Own subcommands.
        from .ste import main as _ste
        return _ste(raw[1:])
    if raw[:1] == ["agent-runs"]:
        # Routing and band-alert data from this machine (no text). Own subcommands.
        from .agent_runs import main as _agent_runs
        return _agent_runs(raw[1:])
    if raw[:1] == ["job-record"]:
        # One record for each pi sub-agent job (spawn decision, run, outcome label, git outcome; no text).
        from .job_record import main as _job_record
        return _job_record(raw[1:])
    if raw[:1] == ["w11"]:
        from .w11 import main as _w11
        return _w11(raw[1:])
    if raw[:1] == ["pr-outcomes"]:
        # outcome:pr: merge-ready value of the Stash PRs of pi jobs (GET requests only; no text in a row).
        from .pr_outcomes import main as _pr_outcomes
        return _pr_outcomes(raw[1:])
    if raw[:1] == ["route-bandit"]:
        # Proposed route arm probabilities from the job record (Thompson sampling). Report only, no file.
        from .route_bandit import main as _route_bandit
        return _route_bandit(raw[1:])
    if raw[:1] == ["rsi"]:
        # RSI core: level, next requirement and evidence for each lever (report only; ledger of level changes).
        from .rsi_core import main as _rsi
        return _rsi(raw[1:])
    if raw[:1] == ["brief-value"]:
        # RSI core S3a: value model for briefs in shadow mode (time split test against two baselines). Report only.
        from .brief_value import main as _brief_value
        return _brief_value(raw[1:])
    if raw[:1] == ["playbook"]:
        # Local store of scripts and notes that agents use again; use log has no argument or script text.
        from .playbook import main as _playbook
        return _playbook(raw[1:])
    if raw[:1] == ["notes"]:
        # Notes store: facts about a repo for the next worker jobs (NOTE lines of the reports, coordinator accepts).
        from .notes import main as _notes
        return _notes(raw[1:])
    if raw[:1] == ["wave2-score"]:
        # Each deployed Wave 2 item before and after the deploy. Read only: opens each source for reading.
        from .wave2_score import main as _wave2_score
        return _wave2_score(raw[1:])
    if raw[:1] == ["preflight"]:
        # Pre-analysis before a build: earlier fault types, jobs and review rounds for the files. Read only.
        from .preflight import main as _preflight
        return _preflight(raw[1:])
    if raw[:1] == ["login-check"]:
        # Read-only login check at task start: az, tsh, stash, jenkins, jira, confluence.
        from .login_check import main as _login_check
        return _login_check(raw[1:])
    if raw[:1] == ["review-gate"]:
        # Advisory review acceptance gate + review-loop records (no text). Own subcommands.
        from .review_gate import main as _review_gate
        return _review_gate(raw[1:])
    if raw[:1] == ["decisions"]:
        # Open owner decisions (append-only jsonl); the pi agent_spawn gate counts the open rows.
        from .decisions import main as _decisions
        return _decisions(raw[1:])
    if raw[:1] == ["telemetry-reservoir"]:
        # Stratified sample of telemetry kept before rotation deletes it. Own subcommands.
        from .telemetry_reservoir import main as _tres
        return _tres(raw[1:])
    if raw[:1] == ["retry-ab"]:
        # Retry-action A/B readout (telemetry v11): per-arm P(retry recovers). Own subcommands.
        from .retry_ab import main as _retry_ab
        return _retry_ab(raw[1:])
    if raw[:1] == ["ask"]:
        # One advisory question to DeepSeek or the local model, booked for $ accounting. Own parser.
        from .remote.ask import main_ask as _ask
        return _ask(raw[1:])
    if raw[:1] == ["offload-verdict"]:
        from .remote.ask import main_verdict as _verdict
        return _verdict(raw[1:])
    if raw[:1] == ["offload-report"]:
        from .ornith.offload_report import main_cli as _offload_report
        return _offload_report(raw[1:])
    if raw[:1] == ["explore"]:
        # Discovery harness (docs/research/2026-10-27-p99-discovery-harness.md). Own subcommands.
        from .explore.cli import main as _explore
        return _explore(raw[1:])
    if raw[:1] == ["arena"]:
        # Read-only live map of one pi main session and its agents (docs/DESIGN-arena.md). Own options.
        from .arena.cli import main as _arena
        return _arena(raw[1:])
    if raw[:1] == ["worldmodel"]:
        # P6 world model (docs/DESIGN-worldmodel-P6.md): one dispatcher; numpy/mlx load lazily inside commands.
        from .worldmodel.cli import main as _worldmodel
        return _worldmodel(raw[1:])
    ap = argparse.ArgumentParser(prog="apex-router", description="Adaptive model routing.")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("status", help="report which components are live")
    verify = sub.add_parser("verify", help="self-check: import + report; exit 0 if routing works")
    verify.add_argument("--json", action="store_true")
    watch = sub.add_parser("watch",
                           help="manage background services (watchers: drain+daily; proxy: serve; "
                                "transcript mirror: snapshot)")
    watch.add_argument("action", nargs="?", default="status",
                       choices=["install", "uninstall", "status",
                                "install-serve", "uninstall-serve",
                                "install-snapshot", "uninstall-snapshot"])
    watch.add_argument("--no-drain", action="store_true",
                       help="on 'install', skip the drain worker (Ornith stack drains instead)")
    setup_proxy = sub.add_parser(
        "setup-proxy",
        help="merge proxy client env into ~/.claude/settings.json (from --config/env)")
    setup_proxy.add_argument("--config", type=Path)
    setup_proxy.add_argument("--dry-run", action="store_true")
    # Phase-1 escalation outcome log (fail-safe, write-only). Records whether a
    # cheap-started subtask succeeded or escalated — the measurement half of the
    # escalation on-ramp. NOT a router.
    route_log_p = sub.add_parser(
        "route-log", help="record a cheap-start subtask outcome (ok|escalated)")
    route_log_p.add_argument("--task-type", required=True)
    route_log_p.add_argument("--start-tier", required=True,
                             help="the model the cheap attempt ran on")
    route_log_p.add_argument("--outcome", required=True,
                             help="ok = cheap succeeded; escalated = re-dispatched heavy")
    route_log_p.add_argument("--note", default="")
    route_log_p.add_argument("--cause", choices=("infra", "capability"), default=None)
    route_log_p.add_argument("--context-size", type=int, default=None)
    route_log_p.add_argument("--session-id", type=str, default=None)
    # Dispatch-surface fields (claude-code hook rows; any surface may pass them). With
    # --label-pending the outcome is ok|error|empty|async and escalation is inferred offline
    # by route-join; without it the classic ok|escalated contract is unchanged.
    route_log_p.add_argument("--surface", type=str, default=None)
    route_log_p.add_argument("--agent-id", type=str, default=None)
    route_log_p.add_argument("--tool-use-id", type=str, default=None)
    route_log_p.add_argument("--description", type=str, default=None)
    route_log_p.add_argument("--family", type=str, default=None,
                             help="pi family name cued (e.g. sonnet); --start-tier stays the "
                                  "resolved model id, which decides the tier")
    route_log_p.add_argument("--label-pending", action="store_true",
                             help="dispatch row; escalation inferred later by route-join")
    # Readout: aggregate the outcome log into per-task-type escalation rates — the
    # Phase-1 payoff ("when we start explore cheap, how often does it bounce to opus?").
    readout_p = sub.add_parser(
        "route-readout", help="show per-task-type escalation rate from the outcome log")
    readout_p.add_argument("--json", action="store_true")
    # Conformance readout: per-(surface,task_type) tier-conformance drift rate from the
    # conformance log. Agent-surface rows are intent-only (resolved model unobservable), so the
    # human table labels them 'unobservable' rather than showing a fabricated drift number.
    check_p = sub.add_parser(
        "route-check",
        help="per-(surface,task_type) tier-conformance drift rate (agent surface is intent-only)")
    check_p.add_argument("--json", action="store_true")
    check_p.add_argument("--since-days", type=float, default=None,
                         help="only rows from the last N days (default 30; 0 = all history)")
    # Hidden write-path (single schema owner): a caller shells `route-check --record <json>`
    # to append one conformance row via log_conformance, fail-open.
    check_p.add_argument("--record", help=argparse.SUPPRESS)
    # Phase-0 training-table join: route_log outcomes x conformance features. Produces the
    # labeled table used by the router learner. Read-only and fail-safe like route-check.
    join_p = sub.add_parser(
        "route-join",
        help="Phase-0 labeled training table: route_log x conformance join")
    join_p.add_argument("--json", action="store_true")
    join_p.add_argument("--out", type=Path, help="write joined table JSONL to PATH")
    join_p.add_argument("--telemetry", type=Path,
                        help="proxy telemetry JSONL for the claude-code join "
                             "(default $APEX_TELEMETRY, else $APEX_HOME/telemetry.jsonl, "
                             "else ~/.apex/telemetry.jsonl)")
    join_p.add_argument("--no-write", action="store_true",
                        help="don't refresh labeled_table.jsonl beside the route log")
    # Advise: turn the escalation rates into an evidence-backed routing recommendation per
    # task-type, gated on statistical significance (Wilson CI + a sample floor). Recommends only;
    # it never mutates a config or a skill — the caller reads the advice and decides.
    advise_p = sub.add_parser(
        "route-advise",
        help="cost-efficiency verdict per task-type (cheap-start vs heavy-start) when significant")
    advise_p.add_argument("--json", action="store_true")
    advise_p.add_argument("--min-n", type=int, default=None,
                          help="minimum samples before a verdict (default 30)")
    advise_p.add_argument("--cost-ratio", type=float, default=None,
                          help="C_heavy / C_cheap; sets the cost break-even escalation rate (default 5.0)")
    # Live resolve — the first wired consumer of the routing core (classify → cell →
    # route table → static fallback). `resolve` prints the decision; `route-explain`
    # adds the why (cell, confidence, table state, fallback reason).
    for name, helptext in (("resolve", "resolve a task to a model (adaptive core, static-floor safe)"),
                           ("route-explain", "resolve + show cell/evidence/why for the decision")):
        rp = sub.add_parser(name, help=helptext)
        rp.add_argument("--text", required=True, help="the task description to route")
        rp.add_argument("--json", action="store_true", help="machine-readable output")
        rp.add_argument("--venue", default="skill",
                        help="routing venue: skill (Claude tiers, default) | kimi | codex (Kimi policy)")
        rp.add_argument("--ctx", type=int, default=None,
                        help="current session context tokens (kimi venues: >= deep floor routes k3)")
        rp.add_argument("--no-embed", action="store_true",
                        help="skip the ollama embedding refinement (request prior only)")
    # The measuring proxy engine (optional `[proxy]` extra). `serve`/`doctor`/`compile`/… are
    # delegated to apex_router.proxy_engine.cli; all args after the subcommand are forwarded.
    sub.add_parser("serve", help="run the measuring proxy (needs the [proxy] extra)",
                   add_help=False)
    # Adaptive learning-chains + nightly RAG (args after the subcommand are forwarded).
    sub.add_parser("rag-nightly", help="nightly RAG harvest + L1 gate + QLoRA trigger", add_help=False)
    sub.add_parser("nightly", help="nightly adaptivity pass (route-advise, handoff threshold, "
                                   "memory index, judge probe) — the digest lands in offload_daily.md")
    sub.add_parser("chain-bench", help="learning-chain gate verdicts + aggregates (per slot:task_class)",
                   add_help=False)
    sub.add_parser("chain-planner", help="propose a model chain for a task_class (metrics rationale)",
                   add_help=False)
    sub.add_parser("review-preread", help="local-model pre-read of a diff -> claims to verify "
                                          "(args forwarded; see --help)", add_help=False)
    sub.add_parser("proxy", help="proxy engine CLI: serve/doctor/compile/readout (needs [proxy])",
                   add_help=False)
    # Skill-quality benchmark (the SkillOpt borrow): does a skill document raise a frozen
    # model's answer quality, proven over time behind apex's promotion gate? Measure-only.
    sk_p = sub.add_parser("skill-bench",
                          help="benchmark whether a skill doc lifts answer quality (measure-only)")
    sk_p.add_argument("--skill", required=True, help="path to the skill .md document")
    sk_p.add_argument("--tasks", required=True, help="benchmark tasks JSONL ({id,spec,tests})")
    sk_p.add_argument("--skill-id", default=None, help="id for this skill (default: skill:<filename>)")
    sk_p.add_argument("--model-id", default=None,
                      help="frozen target model id (default: resident local tier); bound into "
                           "the campaign identity so a changed model can't merge evidence")
    sk_p.add_argument("--window", default=None, help="capture-window id (default: today's date)")
    sk_p.add_argument("--ledger", default=None, help="append the verdict to this over-time JSONL")
    sk_p.add_argument("--rows-in", default=None,
                      help="prior runs' bench rows JSONL to include (accumulate windows over time)")
    sk_p.add_argument("--rows-out", default=None, help="write this run's bench rows JSONL")
    sk_p.add_argument("--k", type=int, default=5, help="gate sample floor per candidate (default 5)")
    sk_p.add_argument("--m-windows", type=int, default=2,
                      help="gate replication: distinct windows required (default 2)")
    sk_p.add_argument("--json", action="store_true", help="machine-readable verdict")
    # Local-model tier: which Ornith size is resident. Bare `ornith-tier` reports; a positional
    # name switches. Switching is never implicit — it costs a multi-GB model load.
    tier_p = sub.add_parser("ornith-tier",
                            help="show or switch the resident local model (family/tier); "
                                 "default family is ornith")
    tier_p.add_argument("tier", nargs="?", help="tier to switch to (omit to report status)")
    tier_p.add_argument("--family",
                        help="local family to switch to (default: the active/committed family)")
    tier_p.add_argument("--json", action="store_true", help="machine-readable status")
    tier_p.add_argument("--unload", action="store_true",
                        help="unload every resident tier and exit (frees RAM; changes no config)")
    tier_p.add_argument("--no-warm", action="store_true",
                        help="write the tier without waiting for it to load")
    tier_p.add_argument("--no-reload", action="store_true",
                        help="skip restarting the launchd consumers")
    # Upstream pressure: 429/transport-error rates from proxy telemetry -> GREEN/AMBER/RED +
    # a recommendation; `--check` exits 0/1/2/3 (UNKNOWN=3, usage=4) to gate a fan-out. Args forwarded to pressure.main.
    sub.add_parser("pressure", help="upstream rate-limit pressure (GREEN/AMBER/RED) before a "
                                    "fan-out; --check exits 0/1/2/3 (4=usage)", add_help=False)
    sub.add_parser("xval", help="adaptive `codex exec` for cross-validation (per-category P2C over "
                                "output-cap/scope arms; random context arm ctx-lean/ctx-full, APEX_XVAL_LEAN); "
                                "`xval stats [--days N]`, `xval feedback <run> ok|bad`",
                   add_help=False)
    sub.add_parser("labels", help="task outcome labels: rules + local judge + hand-labeled gold; "
                                  "`labels build [--judge N] [--rejudge]|report|review [-n N]|"
                                  "export-review --k N --out FILE|import-gold FILE --by NAME|"
                                  "judge-bench [--models a,b] [--contexts] [--prompts]|"
                                  "calibrate [--holdout 0.5] [--seed N] [--json]|relabel`",
                   add_help=False)
    sub.add_parser("mesh", help="opt-in LAN mesh: `mesh init|up|peers|leader|pick|status|collect|advise` "
                                "(signed, default OFF)", add_help=False)
    sub.add_parser("zeno", help="Zeno frontier: cost per extra nine, p^n horizon vs observed sessions, "
                                "failure-mode discovery + per-stratum coverage; `zeno report|horizon|"
                                "ladder|frontier`", add_help=False)
    sub.add_parser("agent-runs", help="routing + band-alert data from this machine, no text; "
                                      "`agent-runs collect|report [--json]`", add_help=False)
    sub.add_parser("agents", help="agent inbox: pi jobs, Claude Code sub-agents and background agents; "
                                  "`agents [--json|--line|--new-blockers]`, `agents show <id>`, "
                                  "`agents resolve <id> [<key>|--all|--undo]`", add_help=False)
    sub.add_parser("wave2-score", help="each deployed Wave 2 item before and after the deploy (read only); "
                                       "`wave2-score [--json] [--days N] [--now ISO]`", add_help=False)
    sub.add_parser("preflight", help="pre-analysis before a build: earlier fault types, jobs, review rounds "
                                     "and tests to write first for the given files (read only)", add_help=False)
    sub.add_parser("login-check", help="read-only login check of az, tsh, stash, jenkins, jira, confluence; "
                                       "`login-check [--json] [--only SYSTEMS]`", add_help=False)
    sub.add_parser("job-record", help="one record for each pi sub-agent job (spawn arm, run, outcome label, git outcome), "
                                      "no text; `job-record build|report [--by FIELD] [--since DAYS] [--json]`, "
                                      "`job-record units [--since DAYS] [--min-n N] [--all] [--json]`", add_help=False)
    sub.add_parser("w11", help="per-request solo/spawn PR review join; `w11 --sessions DIR [--json]`", add_help=False)
    sub.add_parser("pr-outcomes", help="outcome:pr: merge-ready value of the Stash PRs of pi jobs (read-only GET requests), "
                                       "no text; `pr-outcomes collect [--max-jobs N] [--json]`", add_help=False)
    sub.add_parser("route-bandit", help="proposed route arm probabilities from the job record (Thompson sampling), "
                                        "report only; `route-bandit [--since DAYS] [--min-n N] [--margin M] [--floor F] [--json]`",
                   add_help=False)
    sub.add_parser("rsi", help="RSI core: level, next requirement and evidence for each lever, report only; "
                               "`rsi status [--since DAYS] [--json] [--no-ledger]`", add_help=False)
    sub.add_parser("brief-value", help="value model for briefs (shadow): success from spawn facts, time split test "
                                       "against two baselines; `brief-value fit|report [--json]`", add_help=False)
    sub.add_parser("playbook", help="local store of scripts and notes that agents use again; "
                                    "`playbook list|find|show|add|note|run|index|report [--json]`", add_help=False)
    sub.add_parser("notes", help="notes store: facts about a repo for the next worker jobs; "
                                 "`notes collect|list|accept|retire|add|show [--json]`", add_help=False)
    sub.add_parser("review-gate", help="advisory review gate (ACCEPT/HOLD) + review-loop records, no text; "
                                       "`review-gate record|tests|regress|post-go|check|report`", add_help=False)
    sub.add_parser("telemetry-reservoir", help="stratified sample of proxy telemetry kept before "
                                               "rotation deletes it; `telemetry-reservoir fold "
                                               "[--backfill]|report [--json]`", add_help=False)
    sub.add_parser("arena", help="read-only live map of one pi main session and its agents: "
                                 "`arena <id | 4+ char prefix | latest> [--once] [--replay SPEED]`", add_help=False)
    sub.add_parser("retry-ab", help="retry-action A/B readout: per-arm P(transport retry recovers) "
                                    "with Wilson CIs; `retry-ab report [--json]`", add_help=False)
    sub.add_parser("mail", help="mail bus between a fan-out's agents and the owner: `mail post|read` "
                                "(agent side), `mail send|inbox [--follow]|runs|agents|brief|widget`",
                   add_help=False)
    sub.add_parser("explore", help="discovery harness: `explore run --task DIR --arm explore|baseline "
                                   "--budget B`, `explore table RESULTS.jsonl`", add_help=False)
    sub.add_parser("worldmodel", help="P6 world model: `worldmodel build|stats|snapshot|baseline|chains|progress|"
                                      "train|probe|evaluate` (needs [worldmodel])",
                   add_help=False)
    args, extra = ap.parse_known_args(argv)

    if args.cmd == "watch":
        from . import watch as watch_mod
        return watch_mod.main([args.action] + (["--no-drain"] if args.no_drain else []))

    if args.cmd in ("serve", "proxy"):
        # `serve` is shorthand for `proxy serve`; `proxy <sub> …` forwards the rest verbatim.
        # The proxy engine's heavy deps (starlette/uvicorn/…) load lazily inside its subcommands, so
        # a missing dep surfaces here — catch it and point at the extra instead of dumping a traceback.
        forwarded = (["serve"] if args.cmd == "serve" else []) + extra
        try:
            from .proxy_engine import cli as proxy_cli
            return proxy_cli.main(forwarded)
        except ImportError as e:
            print("the proxy engine needs the [proxy] extra: "
                  f"pip install 'apex-router[proxy]'  (missing: {e.name or e})")
            return 1

    if args.cmd == "route-log":
        # Fail-safe by contract: logging must never break a dispatch, so this always
        # exits 0 — a rejected/failed write is reported on stderr, not via exit code.
        from . import route_log
        ok = route_log.log_outcome(args.task_type, args.start_tier, args.outcome,
                                   note=args.note,
                                   context_size=args.context_size,
                                   session_id=args.session_id,
                                   label_pending=args.label_pending,
                                   surface=args.surface,
                                   agent_id=args.agent_id,
                                   tool_use_id=args.tool_use_id,
                                   start_tier=args.start_tier if args.label_pending else None,
                                   description=args.description,
                                   family=args.family,
                                   cause=args.cause)
        if not ok:
            try:
                print(f"route-log: not recorded (outcome={args.outcome!r} invalid or "
                      "log unwritable)", file=sys.stderr)
            except Exception:
                pass  # a broken stderr must not turn a swallowed failure into a raise
        return 0

    if args.cmd in ("resolve", "route-explain"):
        from . import route_resolve
        out = route_resolve.resolve_text(args.text, venue=args.venue, ctx_tokens=args.ctx,
                                         embed_fn=None if args.no_embed else "auto")
        if args.json:
            print(json.dumps(out, indent=2, sort_keys=True))
        elif args.cmd == "resolve":
            print(out["model"])
        else:
            print(f"model:      {out['model']}")
            print(f"task_type:  {out['task_type'] or '(unclassified)'} "
                  f"(confidence {out['confidence']:.2f}, embedding {out['embedding']})")
            print(f"decision:   {out['source']}")
            print(f"cell:       {out['cell'] or '-'}  (table: {out['table']})")
            cell = out["table_cell"]
            if cell is None:
                print("table cell: absent → static floor (CANNOT-DECIDE is the safe default)")
            else:
                print(f"table cell: promoted={cell['promoted']} chosen={cell['chosen']}")
            reasons = {
                "route_table": "promoted, FDR-gated cell — evidence earned this route",
                "static_default": "cell not promoted / cannot-decide → static floor",
                "static_default_low_confidence": "classification below the confidence floor "
                                                 "→ static floor for the best-guess class",
                "static_default_error": "classifier/reader error → safe default",
                "static_default_invalid_class": "unusable task class → safe default",
            }
            print(f"why:        {reasons.get(out['source'], out['source'])}")
            vp = out.get("venue_policy")
            if vp:
                print(f"venue:      {out['venue']} — routed {vp['routed_model']}: {vp['route_reason']}")
        return 0

    if args.cmd == "route-readout":
        # Read-only observability — must never break a caller. read_rates is fail-safe
        # (str-only keys, so sort/format can't choke); the prints are wrapped so a
        # broken/closed stdout can't turn a readout into a nonzero exit either.
        from . import route_log
        try:
            rates = route_log.read_rates()
            if args.json:
                print(json.dumps(rates, indent=2, sort_keys=True))
            elif not rates:
                print("route-readout: no outcomes logged yet "
                      "(start cheap-eligible subtasks and run route-log)")
            else:
                # Headline row = Claude-priced rate (GPT excluded); indented rows = per tier.
                print(f"{'task_type':<12} {'n':>5} {'escalated':>10} {'rate':>7}")
                for tt in sorted(rates):
                    r = rates[tt]
                    print(f"{tt:<12} {r['n']:>5} {r['escalated']:>10} {r['rate']:>7.2f}")
                    by_tier = r.get("by_tier") or {}
                    for tier in sorted(by_tier, key=lambda t: (route_log.tier_family(t) or "~",
                                                                route_log.ALL_TIER_RANK.get(t, 99), t)):
                        b = by_tier[tier]
                        print(f"  {tier:<11}{b['n']:>5} {b['escalated']:>10} {b['rate']:>7.2f}")
                        if b.get("models"):
                            print(f"    models: {route_log.format_models(b['models'])}")
        except Exception:
            pass
        return 0

    if args.cmd == "route-check":
        from . import route_conformance
        argv = []
        if getattr(args, "record", None):
            argv = ["--record", args.record]
        else:
            if args.json:
                argv = ["--json"]
            if args.since_days is not None:
                argv += ["--since-days", str(args.since_days)]
        return route_conformance.main(argv)

    if args.cmd == "route-join":
        from . import route_join
        argv = []
        if args.json:
            argv.append("--json")
        if args.out:
            argv += ["--out", str(args.out)]
        if args.telemetry:
            argv += ["--telemetry", str(args.telemetry)]
        if args.no_write:
            argv.append("--no-write")
        return route_join.main(argv)

    if args.cmd == "route-advise":
        # Read-only, fail-safe (same contract as route-readout): never break a caller. Emits a
        # per-task-type recommendation gated on significance; HOLD (keep the static default) is the
        # safe common case. Exit is always 0 — this is advice, not a gate.
        from . import route_advise
        try:
            kw = {}
            if getattr(args, "min_n", None) is not None:
                kw["min_n"] = args.min_n
            if getattr(args, "cost_ratio", None) is not None:
                kw["cost_ratio"] = args.cost_ratio
            recs = route_advise.advise(**kw)
            if args.json:
                print(json.dumps(recs, indent=2, sort_keys=True))
            elif not recs:
                print("route-advise: no outcomes logged yet "
                      "(start cheap-eligible subtasks and run route-log)")
            else:
                be = next(iter(recs.values()))["break_even"]
                print(f"cost break-even escalation rate = {be:.2f} "
                      f"(cheap-first cheaper below it). COST-ONLY — assumes kept cheap output is acceptable.")
                print(f"n = cheap Claude starts ({'/'.join(route_advise.CHEAP_CLAUDE_TIERS)}) only; "
                      "opus/fable and GPT starts are not in the sample.")
                print(f"{'task_type':<12} {'n':>5} {'rate':>6} {'95% CI':>13}  verdict")
                for tt in sorted(recs):
                    r = recs[tt]
                    ci = f"[{r['ci_low']:.2f},{r['ci_high']:.2f}]"
                    tag = r["verdict"].upper() + ("" if r["significant"] else " (keep default)")
                    print(f"{tt:<12} {r['n']:>5} {r['rate']:>6.2f} {ci:>13}  {tag}")
                    print(f"{'':<12} {'':>5} {'':>6} {'':>13}  ↳ {r['reason']}")
        except Exception:
            pass
        return 0

    if args.cmd == "setup-proxy":
        from . import proxy_setup
        pa = []
        if args.config:
            pa += ["--config", str(args.config)]
        if args.dry_run:
            pa.append("--dry-run")
        return proxy_setup.main(pa)

    if args.cmd == "nightly":
        from .nightly import main as _ng
        return _ng()
    if args.cmd == "rag-nightly":
        from .rag_nightly import main as _rn
        return _rn(extra)
    if args.cmd == "chain-bench":
        from .chain_bench import main as _cb
        return _cb(extra)
    if args.cmd == "chain-planner":
        from .chain_planner import _cli as _cp
        return _cp(extra)
    if args.cmd == "review-preread":
        from .ornith.review_preread import main as _rpr
        return _rpr(extra)

    if args.cmd == "skill-bench":
        return _skill_bench(args)

    if args.cmd == "pressure":
        from .pressure import main as _pressure
        return _pressure(extra)
    if args.cmd == "agents":
        from . import agent_inbox
        return agent_inbox.main(extra)
    if args.cmd == "mail":
        from .mail import main as _mail
        return _mail(extra)
    if args.cmd == "ornith-tier":
        from .ornith import tier_switch
        if args.unload:
            freed = tier_switch.unload_all_tiers()
            print(f"unloaded: {', '.join(freed) if freed else 'nothing resident'}")
            return 0
        if args.tier:
            return tier_switch.switch(args.tier, family=args.family,
                                      warm_after=not args.no_warm,
                                      reload_units=not args.no_reload)
        st = tier_switch.status()
        if args.json:
            print(json.dumps(st, indent=2))
            return 0
        print(f"configured: {st['configured_tier']} -> {st['configured_model']}")
        print(f"  endpoint:  {st['url']}   ({st['ram_gb']:.0f} GB RAM)")
        print(f"  pulled:    {st['configured_is_pulled']}   resident: {st['configured_is_resident']}")
        print(f"  loaded now: {', '.join(st['resident_models']) or 'nothing'}")
        for n, t in st["tiers"].items():
            mark = "*" if n == st["configured_tier"] else " "
            fit = "fits" if t["fits"] else "TOO BIG"
            print(f"  {mark} {n:<6} {t['weights_gb']:>5.1f} GB  {fit:<7} {t['note']}")
        return 0

    if args.cmd in (None, "status", "verify"):
        st = _status()
        if getattr(args, "json", False):
            print(json.dumps(st, indent=2))
        else:
            print(f"apex-router: routing={st['routing']}; "
                  f"embedding={st['embedding_classifier']}; "
                  f"ornith={st['local_ornith_bench']}")
        # routing being available is the only hard requirement for a green install.
        return 0 if st["routing"] == "available" else 1
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
