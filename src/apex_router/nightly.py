"""Nightly maintenance — the measured-adaptivity loop, run on a schedule.

One fail-open pass over everything that adapts to measured evidence:

  1. ROUTE ADVISE     — per-task-type cheap-vs-heavy verdicts from the escalation log
                        (Wilson + BH gate; recommends, never mutates).
  2. HANDOFF THRESHOLD— recompute the adaptive cache-handoff threshold from telemetry
                        (scripts/handoff_threshold.py) so the Stop nudge tracks the real
                        per-session read distribution instead of a static cap.
  3. MEMORY INDEX     — refresh the L2 memory-retrieval index (scripts/memory_search.py
                        ingest) for every registered memory dir, so archived memories stay
                        queryable instead of prefix-resident.
  4. JUDGE PROBE      — if a judge endpoint is configured, drift-check the pinned chain
                        judge against its frozen probe set (scripts/judge_probe.py).

  5. JOB OUTCOMES     — opt-in (marker file labels/job_outcomes.on): outcome labels for the ended pi
                        sub-agent jobs from a cheap judge model (scripts/job_outcome_labels.py).

Every step is independently fail-open: a step's failure degrades its own section of the
digest, never the run. Pure orchestration — the measurement logic lives in the tools.

CLI: `apex-router nightly` (also invoked by `watch --run-daily`).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"


def _run_script(name: str, *args: str, timeout: int = 600) -> tuple[int, str]:
    """Run a scripts/ tool with the current interpreter; capture output. Never raises."""
    script = _SCRIPTS / name
    if not script.is_file():
        return 2, f"({name} not found at {script})"
    try:
        p = subprocess.run(
            [sys.executable, str(script), *args],
            capture_output=True, text=True, timeout=timeout,
        )
        out = (p.stdout + p.stderr).strip()
        return p.returncode, out
    except (OSError, subprocess.SubprocessError) as e:
        return 2, f"({name} failed to run: {type(e).__name__})"


def _route_join_section(labeled_path=None) -> str:
    """Refresh the labeled table (route_log x conformance x telemetry) so route-advise sees
    the claude-code dispatch rows written by hooks/agent-route-log.sh. Never raises."""
    try:
        from . import route_join, route_log
        res = route_join.join_labels()
        if not res:
            return "  (route-join: no rows)"
        path = Path(labeled_path) if labeled_path is not None else route_log.default_labeled_path()
        ok, note = route_join.refresh_labeled_table(res, path)
        st = res.get("stats", {})
        line = (f"  table_rows={len(res.get('table', []))} claude_code_rows={st.get('claude_code_rows', 0)} "
                f"telemetry_joined={st.get('telemetry_joined', 0)} "
                f"escalated_inferred={st.get('escalated_inferred', 0)} written={ok}")
        return line if ok else f"{line}\n  {note}"
    except Exception as e:  # noqa: BLE001
        return f"  (route-join unavailable: {type(e).__name__})"


def _advise_section() -> str:
    try:
        from . import route_advise
        verdicts = route_advise.advise()
    except Exception as e:  # noqa: BLE001
        return f"  (route-advise unavailable: {type(e).__name__})"
    if not verdicts:
        return "  (no escalation outcomes logged yet)"
    lines = []
    for tt in sorted(verdicts, key=str):
        v = verdicts[tt]
        lines.append(f"  {str(tt)[:24]:<24} {v['verdict']:<24} n={v['n']:<4} "
                     f"rate={v['rate']:.2f} CI=[{v['ci_low']:.2f},{v['ci_high']:.2f}]")
    return "\n".join(lines)


def _memory_dirs(env=None) -> list[Path]:
    """Registered memory dirs: APEX_MEMORY_DIRS (colon-sep) > memory_dirs.txt > auto-discover
    ~/.claude/projects/*/memory. Only existing dirs are returned."""
    e = os.environ if env is None else env
    dirs: list[Path] = []
    if e.get("APEX_MEMORY_DIRS"):
        dirs = [Path(p) for p in e["APEX_MEMORY_DIRS"].split(":") if p.strip()]
    else:
        lst = Path.home() / ".apex-router" / "memory_dirs.txt"
        try:
            if lst.is_file():
                dirs = [Path(line.strip()) for line in lst.read_text().splitlines()
                        if line.strip() and not line.startswith("#")]
        except OSError:
            dirs = []
        if not dirs:
            projects = Path.home() / ".claude" / "projects"
            try:
                dirs = [p for p in sorted(projects.glob("*/memory")) if p.is_dir()]
            except OSError:
                dirs = []
    return [d for d in dirs if d.is_dir()]


def _token_count(*values) -> int:
    """First positive integer telemetry count; zero/malformed values fall through."""
    for value in values:
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return 0


def _request_context_tokens(row: dict) -> int:
    """Prompt context on either provider wire without double-counting cached tokens.

    OpenAI reports ``input_tokens`` as the TOTAL prompt and cached tokens as a subset.
    Anthropic reports fresh input, cache reads, and cache writes as disjoint pools. This
    is the same wire invariant used by proxy_engine.readout.doctor._fresh_input.
    """
    usage = row.get("usage")
    if not isinstance(usage, dict):
        shadow = row.get("shadow")
        usage = shadow.get("usage") if isinstance(shadow, dict) else {}
    if not isinstance(usage, dict):
        usage = {}
    total_or_fresh = _token_count(row.get("tokens_in"), usage.get("input_tokens"))
    endpoint = (row.get("endpoint_id") or "").lower()
    # Codex telemetry is the OpenAI-compatible wire. Older rows can lack endpoint_id,
    # so client=codex preserves inclusive-input semantics rather than double-counting cache.
    if endpoint == "openai" or (not endpoint and row.get("client") == "codex"):
        return total_or_fresh
    cache_read = _token_count(
        row.get("cache_read_tokens"), usage.get("cache_read_tokens"),
        usage.get("cache_read_input_tokens"),
    )
    cache_write = _token_count(
        row.get("cache_write_tokens"), usage.get("cache_creation_tokens"),
        usage.get("cache_creation_input_tokens"),
    )
    return total_or_fresh + cache_read + cache_write


def _codex_context_watch(now: float, *, days: float = 14,
                         telemetry: Path | None = None) -> str:
    """Per-request context distribution for codex-venue traffic vs the venue policy:
    the % fitting under the downshift ceiling (k2.7-code-eligible and cheaper) and the
    % approaching k3's 1M ceiling. This is the codex venue's cost lever — context size,
    not cache hygiene (kimi cache writes are free; reads ~10%)."""
    import json as _json
    from . import model_registry
    tel = telemetry or (Path.home() / ".apex" / "telemetry.jsonl")
    vpol = model_registry.venue("codex") or {}
    ceiling = vpol.get("downshift_ctx_ceiling", 250_000)
    hard = vpol.get("ceiling_ctx", 1_000_000)
    ctx: list[int] = []
    try:
        lo = now - days * 86400
        with tel.open("r", errors="replace") as f:
            for line in f:
                try:
                    r = _json.loads(line)
                except ValueError:
                    continue
                if not isinstance(r, dict):
                    continue
                if r.get("ev") == "hb" or r.get("client") != "codex":
                    continue
                ts = r.get("ts")
                if not isinstance(ts, (int, float)) or ts < lo:
                    continue
                total = _request_context_tokens(r)
                if total:
                    ctx.append(total)
    except OSError:
        return "  (telemetry unavailable)"
    if not ctx:
        return "  (no codex-venue traffic in window)"
    ctx.sort()
    n = len(ctx)
    fits = sum(1 for c in ctx if c <= ceiling)
    near_hard = sum(1 for c in ctx if c > hard * 0.9)
    p50, p95 = ctx[n // 2], ctx[min(n - 1, int(n * 0.95))]
    return (f"```\nrequests={n}  ctx p50={p50:,} p95={p95:,} max={ctx[-1]:,}\n"
            f"fits downshift (<={ceiling:,} → {vpol.get('downshift_model', '?')}): "
            f"{fits}/{n} ({fits / n:.0%})  — the cheaper tier only serves these\n"
            f"near 1M ceiling: {near_hard}/{n}\n"
            f"lever: hand off / compact codex sessions under {ceiling:,} ctx to unlock "
            f"{vpol.get('downshift_model', 'the downshift model')}\n```")


def _retry_ab_section() -> str:
    """The retry-action A/B readout (`retry-ab report`) as digest lines, so the verdict is seen
    daily without anyone running the readout by hand. Never raises."""
    try:
        from . import retry_ab
        rep = retry_ab.report()
    except Exception as e:  # noqa: BLE001
        return f"  (retry-ab unavailable: {type(e).__name__})"
    arms = rep.get("arms") or {}
    if not arms:
        return ("  (no randomised rows in the window: no transport retry has run under retry_policy=ab "
                "yet, or APEX_RETRY_AB is unset on the serve unit; window = live telemetry + newest "
                "rotated file)")
    lines = []
    for name, st in arms.items():
        lines.append(f"  {name:<10} n={st['n']:<4} recovered={retry_ab._pct(st['p_recovered'])} "
                     f"{retry_ab._ci(st['recovered_ci'])}  clean={retry_ab._pct(st['p_clean'])}")
    for c in rep.get("comparisons") or []:
        r = c["recovered"]
        lines.append(f"  {c['arm']} − {c['vs']} (recovered): {retry_ab._signed(r['diff'])} "
                     f"{retry_ab._ci(r['ci'])} → {r['verdict']}")
    lines.append(f"  verdict: {rep.get('verdict')} (min {rep.get('min_n')}/arm; "
                 f"{rep.get('source', {}).get('requests', 0)} requests read from the live telemetry + "
                 f"newest rotated file)")
    return "\n".join(lines)


def _refusals_section() -> str:
    """The v12 refusal panel (`apex doctor` REFUSALS): refusals are HTTP 200, so nothing else
    in the digest shows them. Counts only rows carrying the v12 field. Never raises."""
    try:
        from .proxy_engine.readout.doctor import load_rows, refusal_panel
        from .telemetry_path import telemetry_path
        rf = refusal_panel(load_rows(str(telemetry_path())))
    except Exception as e:  # noqa: BLE001
        return f"  (refusals unavailable: {type(e).__name__})"
    if not rf.get("observed_rows"):
        return "  (no v12 rows yet: refusals are visible only from telemetry v12 on)"
    # observed_rows = every v12 row carrying the field, errored requests included (the field defaults
    # to False), so the denominator is "v12 requests", not "responses read".
    line = (f"  refusals {rf['total']} / {rf['observed_rows']} v12 requests "
            f"(live telemetry + newest rotated file, not since last night)")
    if rf["total"]:
        by = ", ".join(f"{k} x{v}" for k, v in sorted(rf.get("by_model", {}).items(), key=str))
        line += f" · ${rf['dollars']:,.2f} list on refused calls"
        if rf.get("unpriced"):
            line += f" · {rf['unpriced']} unpriced (unknown rate, counted as $0)"
        line += f" · by model: {by}"
    return line


def _job_outcomes_section(home: Path | None = None) -> str:
    """Label the ended pi jobs that have no outcome label (scripts/job_outcome_labels.py). Opt-in: the step
    sends the brief and the final report of each job to the judge model through the local proxy, so it runs
    only when the marker file <apex home>/labels/job_outcomes.on exists. Never raises."""
    try:
        base = home if home is not None else Path(os.environ.get("APEX_ROUTER_HOME") or Path.home() / ".apex-router")
        if not (base / "labels" / "job_outcomes.on").is_file():
            return "  (skipped: opt-in; create labels/job_outcomes.on in the apex-router home to start)"
        rc, out = _run_script("job_outcome_labels.py", "--limit", "400", timeout=1500)
        return "```\n" + (out or f"(exit {rc})") + "\n```"
    except Exception as e:  # noqa: BLE001
        return f"  (unavailable: {type(e).__name__})"


def _notes_section() -> str:
    """Notes store: add the NOTE lines of the worker jobs that ended in the last 3 days as candidates. Counts only
    (no note text). The coordinator accepts a candidate by hand. No model call. Never raises."""
    try:
        from . import notes
        res = notes.cmd_collect(days=3)
        return "  " + " ".join(f"{k}={v}" for k, v in res.items())
    except Exception as e:  # noqa: BLE001
        return f"  (unavailable: {type(e).__name__})"


def _job_record_section() -> str:
    """Build the job record (one row for each pi job: spawn arm, run, outcome label, git outcome) and show the
    outcome by route arm and by thinking arm for the last 30 days. No model call, no text. Never raises."""
    try:
        from . import job_record
        res = job_record.build()
        lines = [f"{res['jobs']} jobs, {res['with_label']} with an outcome label, {res['with_git']} with a git outcome"]
        for by in ("route_arm", "think_arm"):
            lines.append(job_record.format_report(job_record.report(by, since_days=30)))
        return "```\n" + "\n\n".join(lines) + "\n```"
    except Exception as e:  # noqa: BLE001
        return f"  (unavailable: {type(e).__name__})"


def _rsi_section() -> str:
    """RSI core status (S1): level and next requirement for each lever, from the job record that
    _job_record_section built. Appends the ledger rows of the levers that changed. No model call, no text. Never raises."""
    try:
        from . import job_record, rsi_core
        rep = rsi_core.status(job_record._read_jsonl(job_record.OUT))
        wrote = rsi_core.write_ledger(rep)
        return ("```\n" + rsi_core.format_status(rep) + "\nledger: "
                + ("write error" if wrote < 0 else f"{wrote} new rows") + "\n```")
    except Exception as e:  # noqa: BLE001
        return f"  (unavailable: {type(e).__name__})"


def _brief_value_section() -> str:
    """Fit the value model for briefs (RSI core S3a, shadow: no decision uses it) on the job record that
    _job_record_section built, write labels/brief_value.json, and give one line. No model call, no text. Never raises."""
    try:
        from . import brief_value, job_record
        res = brief_value.fit(job_record._read_jsonl(job_record.OUT))
        try:
            brief_value.write_model(res)
            wrote = ""
        except OSError:
            wrote = " (model file: write error)"
        return "  " + brief_value.status_line(res) + wrote
    except Exception as e:  # noqa: BLE001
        return f"  (unavailable: {type(e).__name__})"


def run(*, now: float | None = None) -> str:
    """Run all nightly steps; return the Markdown digest section. Never raises."""
    now = time.time() if now is None else now
    parts = ["\n## nightly adaptivity\n"]

    parts.append("### retry A/B (transport retry: wait vs immediate)\n```")
    parts.append(_retry_ab_section())
    parts.append("```")

    parts.append("### refusals (v12)\n```")
    parts.append(_refusals_section())
    parts.append("```")

    parts.append("### route-join (claude-code dispatch labels)\n```")
    parts.append(_route_join_section())
    parts.append("```")

    parts.append("### route-advise (cheap-start verdicts)\n```")
    parts.append(_advise_section())
    parts.append("```")

    parts.append("### handoff threshold")
    rc, out = _run_script("handoff_threshold.py")
    parts.append("```\n" + (out or f"(exit {rc})") + "\n```")

    parts.append("### memory index (L2 retrieval)")
    dirs = _memory_dirs()
    if not dirs:
        parts.append("  (no memory dirs registered or discovered)")
    for d in dirs:
        rc, out = _run_script("memory_search.py", "ingest", "--dir", str(d))
        first = out.splitlines()[0] if out else f"(exit {rc})"
        counts = " ".join(line for line in out.splitlines()
                          if line.startswith(("added:", "skipped:", "removed:")))
        parts.append(f"  {d.parent.name}/{d.name}: {counts or first}")

    parts.append("### codex venue context watch (DECISION-kimi-codex-routing)")
    parts.append(_codex_context_watch(now))

    parts.append("### job outcome labels (pi sub-agent jobs)")
    parts.append(_job_outcomes_section())

    parts.append("### notes collect (NOTE lines of worker jobs -> candidates)")
    parts.append(_notes_section())

    parts.append("### job record (outcome by route arm and thinking arm, 30 days)")
    parts.append(_job_record_section())

    parts.append("### rsi core (lever levels, report only)")
    parts.append(_rsi_section())

    parts.append("### brief value model (shadow, report only)")
    parts.append(_brief_value_section())

    parts.append("### judge drift probe")
    if not (os.environ.get("CODEQA_JUDGE_BASE") or os.environ.get("CHAIN_JUDGE_URL")):
        parts.append("  (skipped: no judge endpoint configured)")
    else:
        rc, out = _run_script("judge_probe.py")
        parts.append("```\n" + (out or f"(exit {rc})") + "\n```")

    # Skill-quality benchmark (the SkillOpt borrow) — runs each skill doc over time behind
    # apex's gate, on a rotating fresh-task slice per night. Fail-open; measure-only. Off by
    # default unless a local model is up and skills exist, so it never blocks the daily run.
    try:
        from . import skillopt_bench
        parts.append(skillopt_bench.run_nightly())
    except Exception as e:  # noqa: BLE001
        parts.append(f"\n### skill-quality bench\n  (unavailable: {type(e).__name__})\n")

    return "\n".join(parts) + "\n"


def main() -> int:
    digest = run()
    out = Path.home() / ".apex-router" / "offload_daily.md"
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "a", encoding="utf-8") as f:
            f.write(digest)
    except OSError as e:
        print(f"(nightly digest write failed: {type(e).__name__})", file=sys.stderr)
    print(digest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
