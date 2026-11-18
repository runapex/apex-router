"""Dispatch tier-conformance log — write-only, fail-safe.

Records, per dispatch, whether the model that actually ran matches the tier it was routed to.
Companion to route_log (which measures ESCALATION); this measures CONFORMANCE. Same load-bearing
property: a logging failure NEVER raises into or blocks a dispatch — log_conformance returns False.

Honesty invariant: where the resolved model is unobservable (Claude Code Agent subagents), the row
carries resolved_model=None / matched=None (intent only). read_conformance keeps those out of the
drift-rate denominator so an un-observable dispatch can never fake a conformance number.
The log path resolves arg > env (APEX_CONFORMANCE_LOG) > home (~/.apex-router/conformance.jsonl).
"""
from __future__ import annotations

import json
import math
import os
import stat
import time
from pathlib import Path

_SURFACES = ("pi", "resolve", "agent")
DEFAULT_SINCE_DAYS = 30.0  # route-check window; --since-days 0 = all history


def default_conformance_path() -> Path:
    env = os.environ.get("APEX_CONFORMANCE_LOG")
    if env:
        return Path(env)
    return Path.home() / ".apex-router" / "conformance.jsonl"


def log_conformance(surface, task_type, requested_tier, resolved_model=None,
                    matched=None, *, log_path=None, ts=None, note="",
                    context_size=None, session_id=None,
                    reusable_tokens=None, cache_compat_id=None) -> bool:
    """Append one conformance row. Returns True on success, False on ANY failure (never raises).

    Δ2 (LLM Systems Digest, Unified AI Gateway): cache availability is part of ROUTE STATE, not an
    afterthought. Two OPTIONAL fields make the continuation state a route decision preserves/destroys
    observable per dispatch: `reusable_tokens` (the cached prefix a route could reuse — the value a
    switch would forfeit) and `cache_compat_id` (an identity for which cached prefix is compatible).
    Additive + fail-safe like context_size/session_id: absent unless supplied, never enters the
    drift-rate denominator. Cross-model cache MAPPING stays experimental (digest caveat) — this only
    RECORDS availability, it does not act on it."""
    try:
        if ts is None:
            ts = time.time()
        # strict types — a non-str key would alias in read_conformance; a non-finite ts isn't JSON.
        if not (isinstance(surface, str) and surface in _SURFACES):
            return False
        if not (isinstance(task_type, str) and task_type):
            return False
        if not (isinstance(requested_tier, str) and requested_tier):
            return False
        if resolved_model is not None and not isinstance(resolved_model, str):
            return False
        if matched is not None and not isinstance(matched, bool):
            return False
        if not isinstance(ts, (int, float)) or not math.isfinite(ts):
            return False
        if context_size is not None:
            if isinstance(context_size, bool) or not isinstance(context_size, int) or context_size < 0:
                return False
        if session_id is not None and not isinstance(session_id, str):
            return False
        # Δ2 route-state fields: reusable_tokens is a non-negative int (like context_size — a bool is
        # NOT an int here); cache_compat_id is a str (like session_id). A bad type rejects the whole
        # row rather than logging a mistyped field that a reader would trip on.
        if reusable_tokens is not None:
            if isinstance(reusable_tokens, bool) or not isinstance(reusable_tokens, int) or reusable_tokens < 0:
                return False
        if cache_compat_id is not None and not isinstance(cache_compat_id, str):
            return False
        record = {"ts": ts, "surface": surface, "task_type": task_type,
                  "requested_tier": requested_tier, "resolved_model": resolved_model,
                  "matched": matched, "note": note if isinstance(note, str) else ""}
        if context_size is not None:
            record["context_size"] = context_size
        if session_id is not None:
            record["session_id"] = session_id
        if reusable_tokens is not None:
            record["reusable_tokens"] = reusable_tokens
        if cache_compat_id is not None:
            record["cache_compat_id"] = cache_compat_id
        line = json.dumps(record, allow_nan=False) + "\n"
        p = Path(log_path) if log_path is not None else default_conformance_path()
        if p.exists() and not stat.S_ISREG(p.stat().st_mode):
            return False
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a") as f:
            f.write(line)
        return True
    except Exception:
        return False


def expected_models(tier, *, registry=None, surface=None) -> set:
    """Allowed model id(s) for a frontier tier name, from model_registry. Unknown tier → empty set
    (the emitter then logs matched=None rather than a false mismatch).

    When no registry is supplied, load the ACTIVE registry (DEFAULTS + the user's models.json
    overlay) — the same registry resolve_text routes with. Using the hardcoded DEFAULTS instead
    would falsely flag an overlay-overridden tier id as drift (P1-a).

    surface="pi": the requested tier is a pi FAMILY name, so the expected model is that family's
    resolved id from the active registry's pi_families (on the subscription overlay `sonnet` →
    gpt-5.6-terra), not the Claude tier id — a remapped family is not drift. A family the
    registry does not define falls back to the tier id."""
    try:
        from . import model_registry
        reg = model_registry.load() if registry is None else registry
        if surface == "pi" and isinstance(tier, str):
            spec = (reg.get("pi_families") or {}).get(tier)
            if isinstance(spec, dict):
                fam = model_registry.families(registry={**reg, "pi_families": {tier: spec}})
                mid = (fam.get(tier) or {}).get("id")
                if isinstance(mid, str) and mid:
                    return {mid}
        m = model_registry.tier_model(tier, registry=reg)
        return {m} if isinstance(m, str) and m else set()
    except Exception:
        return set()


def log_agent_dispatch(task_type, requested_tier, *, log_path=None, note="",
                       context_size=None, session_id=None) -> bool:
    """Log a Claude Code Agent dispatch. The harness does NOT expose the subagent's resolved model,
    so this is INTENT ONLY (resolved_model=None, matched=None) — read_conformance keeps it out of the
    drift denominator. Honest by construction: we never claim a conformance verdict we can't observe."""
    return log_conformance("agent", task_type, requested_tier, log_path=log_path, note=note,
                           context_size=context_size, session_id=session_id)


def log_resolve_conformance(task_type, requested_tier, resolved_model, *,
                            log_path=None, note="", context_size=None,
                            session_id=None) -> bool:
    """Log a resolve()-surface conformance row. matched = resolved_model ∈ expected_models(tier);
    an unknown tier (empty expected set) logs matched=None (no false mismatch). Fail-safe."""
    try:
        exp = expected_models(requested_tier)
        matched = (resolved_model in exp) if exp else None
        return log_conformance("resolve", task_type, requested_tier,
                               resolved_model=resolved_model, matched=matched,
                               log_path=log_path, note=note,
                               context_size=context_size, session_id=session_id)
    except Exception:
        return False


def _accumulate(agg: dict, line: str, since_ts: float | None = None) -> None:
    try:
        rec = json.loads(line)
    except Exception:
        return
    # A valid non-object JSON (null / [] / "str") parses fine but has no .get — guard the type
    # so read_conformance can never raise on it (fail-safe invariant, P2-c).
    if not isinstance(rec, dict):
        return
    if since_ts is not None:
        ts = rec.get("ts")
        if (not isinstance(ts, (int, float)) or isinstance(ts, bool) or not math.isfinite(ts)
                or ts < since_ts):
            return
    surface = rec.get("surface")
    task_type = rec.get("task_type")
    if not (isinstance(surface, str) and isinstance(task_type, str)):
        return
    matched = rec.get("matched")
    key = f"{surface}\t{task_type}"
    cell = agg.setdefault(key, {"n": 0, "observed": 0, "mismatches": 0, "drift_rate": 0.0})
    cell["n"] += 1
    if isinstance(matched, bool):          # only observed rows enter the denominator
        cell["observed"] += 1
        if not matched:
            cell["mismatches"] += 1
        cell["drift_rate"] = cell["mismatches"] / cell["observed"]


def read_conformance(*, log_path=None, since_ts: float | None = None) -> dict:
    """Aggregate to {'surface\\ttask_type': {n, observed, mismatches, drift_rate}}. Fail-safe:
    a missing/unreadable log yields {}; a malformed line is skipped, never fatal. `since_ts` keeps
    only rows at or after it (a row without a numeric ts is then skipped); None = all history."""
    agg: dict = {}
    p = Path(log_path) if log_path is not None else default_conformance_path()
    try:
        text = p.read_text()
    except Exception:
        return agg
    for line in text.splitlines():
        if line.strip():
            _accumulate(agg, line, since_ts)
    return agg


def main(argv=None) -> int:
    """Read-only conformance readout — fail-safe, never raises. --json dumps the aggregate;
    the human table labels any row with observed==0 (agent-surface / intent-only) 'unobservable'
    so an un-observable dispatch can never display a fake drift number."""
    import argparse
    ap = argparse.ArgumentParser(prog="route-check",
                                 description="per-(surface,task_type) tier-conformance drift rate")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--record")
    # Default window: 30 days. All-history drift kept a fixed bug alive: 59 rows from one day
    # (2026-08-24) logged tier letters ('S'/'H') as the resolved model, and refactor read 0.90 drift
    # for months after the fix. 0 = all history.
    ap.add_argument("--since-days", type=float, default=DEFAULT_SINCE_DAYS)
    a = ap.parse_args(argv)
    if a.record:
        # Hidden write-path: a caller (e.g. the pi extension) hands us one JSON row to
        # append. Fail-open — malformed JSON or a bad dict is a no-op, never a raise, and
        # log_conformance's own type checks reject a malformed dict.
        try:
            d = json.loads(a.record)
            if isinstance(d, dict):
                matched = d.get("matched")
                if matched is None and d.get("surface") == "pi" \
                        and isinstance(d.get("resolved_model"), str):
                    # pi left the verdict to us: judge against the family's ACTIVE-registry model.
                    exp = expected_models(d.get("requested_tier"), surface="pi")
                    matched = (d["resolved_model"] in exp) if exp else None
                log_conformance(d.get("surface"), d.get("task_type"), d.get("requested_tier"),
                                resolved_model=d.get("resolved_model"), matched=matched,
                                note=d.get("note", ""), context_size=d.get("context_size"),
                                session_id=d.get("session_id"),
                                reusable_tokens=d.get("reusable_tokens"),
                                cache_compat_id=d.get("cache_compat_id"))
        except Exception:
            pass
        return 0
    try:
        since = time.time() - a.since_days * 86400 if a.since_days and a.since_days > 0 else None
        agg = read_conformance(since_ts=since)
    except Exception:
        agg = {}
    if a.json:
        print(json.dumps(agg, indent=2, sort_keys=True))
        return 0
    if not agg:
        print("route-check: no conformance data in the window" if a.since_days and a.since_days > 0
              else "route-check: no conformance data yet")
        return 0
    print(f"{'surface':8} {'task_type':20} {'n':>4} {'obs':>4} {'drift':>6}")
    for key in sorted(agg):
        surface, task_type = key.split("\t", 1)
        c = agg[key]
        if c["observed"] == 0:
            print(f"{surface:8} {task_type:20} {c['n']:>4} {'-':>4} {'unobservable':>6}")
        else:
            print(f"{surface:8} {task_type:20} {c['n']:>4} {c['observed']:>4} {c['drift_rate']:>6.2f}")
    return 0
