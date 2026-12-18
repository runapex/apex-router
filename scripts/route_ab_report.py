#!/usr/bin/env python3
"""Route-arm A/B readout (read only, no text of any job).

Reads meta.json of the pi jobs (route_arm, route_eligible, parent_model) and the token usage of each job's
session file. Cost is in list-price units computed from tokens (not the pi `usage.cost`), so arms on
different models compare on one scale. Pairs: scout-sonnet vs scout-inherit, scout-haiku vs scout-inherit,
scout-haiku vs scout-sonnet, worker-opus vs worker-inherit,
reviewer-opus vs reviewer-inherit, worker-sonnet-test vs the eligible workers on the other arms, and the thinking
arm think-medium vs think-keep (meta.json think_arm; independent of the route arm).

Usage: python3 scripts/route_ab_report.py [--json] [--since YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import statistics
import time

HOME = os.path.expanduser("~")
JOB_GLOBS = [f"{HOME}/.apex-router/pi-jobs/*/meta.json", f"{HOME}/.apex-router/pi-jobs-archive/*/meta.json"]
SESSIONS = f"{HOME}/.pi/agent/sessions"
# USD per 1M tokens: input, cache read, cache write (1-hour), output. platform.claude.com pricing, read 2026-12-17.
PRICES = {
    "sonnet-5-5": (2.0, 0.10, 4.0, 10.0),
    "opus-5-5": (4.0, 0.20, 8.0, 20.0),
    "fable-5-2": (8.0, 0.20, 16.0, 40.0),
    "haiku-4-5": (1.0, 0.10, 2.0, 5.0),
    "haiku-5-5": (0.10, 0.01, 0.20, 0.50),
}
PAIRS = [("scout-sonnet", "scout-inherit"), ("scout-haiku", "scout-inherit"), ("scout-haiku", "scout-sonnet"),
         ("worker-opus", "worker-inherit"), ("reviewer-opus", "reviewer-inherit")]
MIN_N = 30


def price(model: str):
    for k, v in PRICES.items():
        if k in (model or ""):
            return v
    return None


def session_tokens(session_id: str) -> dict | None:
    files = glob.glob(f"{SESSIONS}/*/*_{session_id}.jsonl")
    if not files:
        return None
    t = {"input": 0, "read": 0, "write": 0, "output": 0}
    for f in files:
        with open(f, errors="ignore") as fh:
            for line in fh:
                if '"usage"' not in line:
                    continue
                try:
                    m = json.loads(line).get("message") or {}
                except ValueError:
                    continue
                if m.get("role") != "assistant":
                    continue
                u = m.get("usage") or {}
                t["input"] += u.get("input", 0)
                t["read"] += u.get("cacheRead", 0)
                t["write"] += u.get("cacheWrite", 0)
                t["output"] += u.get("output", 0)
    return t


def wilson(k: int, n: int) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    z = 1.96
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def load(since: float) -> list[dict]:
    rows = []
    for g in JOB_GLOBS:
        for path in glob.glob(g):
            try:
                with open(path) as fh:
                    m = json.load(fh)
            except (OSError, ValueError):
                continue
            arm = m.get("route_arm")
            if not arm or m.get("kind") != "pi" or m.get("created", 0) / 1000 < since:
                continue
            if m.get("state") in ("queued", "queued(pressure)", "running"):
                continue
            argv = m.get("argv") or []
            model = next((argv[i + 1] for i, x in enumerate(argv[:-1]) if x == "--model"), "")
            tok = session_tokens(m.get("session_id", ""))
            p = price(model)
            cost = None
            if tok and p:
                cost = (tok["input"] * p[0] + tok["read"] * p[1] + tok["write"] * p[2] + tok["output"] * p[3]) / 1e6
            rows.append({
                "arm": arm, "think_arm": m.get("think_arm"), "eligible": bool(m.get("route_eligible")), "agent": m.get("agent"), "model": model,
                "done": m.get("state") == "done", "capped": bool(m.get("capped")),
                "clean": m.get("state") == "done" and not m.get("capped"),
                "turns": (m.get("usage") or {}).get("turns", 0), "cost": cost,
            })
    return rows


def summary(rows: list[dict]) -> dict:
    n = len(rows)
    clean = sum(r["clean"] for r in rows)
    costs = [r["cost"] for r in rows if r["cost"] is not None]
    lo, hi = wilson(clean, n)
    return {
        "n": n, "clean": clean, "clean_rate": round(clean / n, 3) if n else None, "clean_ci": [round(lo, 3), round(hi, 3)],
        "capped": sum(r["capped"] for r in rows), "not_done": sum(not r["done"] for r in rows),
        "turns_median": statistics.median([r["turns"] for r in rows]) if rows else None,
        "cost_median": round(statistics.median(costs), 3) if costs else None,
        "cost_sum": round(sum(costs), 2) if costs else None,
    }


def verdict(x: str, sx: dict, sy: dict) -> str:
    if sx["n"] < MIN_N or sy["n"] < MIN_N:
        return f"INCONCLUSIVE (needs {MIN_N} jobs in each arm)"
    if sx["clean_ci"][1] < sy["clean_ci"][0]:
        return f"{x} finishes clean LESS often"
    if sx["clean_ci"][0] > sy["clean_ci"][1]:
        return f"{x} finishes clean MORE often"
    return "no difference in the clean-finish rate (CIs overlap); compare the cost"


def build(rows: list[dict], since: str) -> dict:
    """The readout of the rows of load(): a summary for each arm and each thinking arm, and the pairs."""
    arms: dict[str, list[dict]] = {}
    for r in rows:
        arms.setdefault(r["arm"], []).append(r)
    out = {"since": since, "jobs": len(rows), "arms": {k: summary(v) for k, v in sorted(arms.items())}, "pairs": []}
    pairs = [(x, y, arms.get(x, []), arms.get(y, [])) for x, y in PAIRS]
    elig_other = [r for r in rows if r["eligible"] and r["agent"] == "worker" and r["arm"] != "worker-sonnet-test" and r["arm"] not in ("explicit", "off", "error")]
    pairs.append(("worker-sonnet-test", "eligible workers, other arms", arms.get("worker-sonnet-test", []), elig_other))
    think: dict[str, list[dict]] = {}
    for r in rows:
        if r["think_arm"]:
            think.setdefault(r["think_arm"], []).append(r)
    out["think_arms"] = {k: summary(v) for k, v in sorted(think.items())}
    pairs.append(("think-medium", "think-keep", think.get("think-medium", []), think.get("think-keep", [])))
    for x, y, rx, ry in pairs:
        sx, sy = summary(rx), summary(ry)
        out["pairs"].append({"a": x, "b": y, "a_stats": sx, "b_stats": sy, "verdict": verdict(x, sx, sy)})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--since", default="2026-12-17")
    a = ap.parse_args()
    rows = load(time.mktime(time.strptime(a.since, "%Y-%m-%d")))
    out = build(rows, a.since)
    if a.json:
        print(json.dumps(out, indent=1))
        return 0
    print(f"route arms since {a.since}: {len(rows)} ended pi jobs with a route_arm")
    print("clean = done and not capped. cost = USD at list price from tokens. This is completion, not answer quality.")
    print(f"{'arm':24s} {'n':>4s} {'clean':>6s} {'95% CI':>14s} {'capped':>6s} {'notdone':>7s} {'turns':>6s} {'cost med':>9s} {'cost sum':>9s}")
    for k, s in out["arms"].items():
        ci = f"[{s['clean_ci'][0]:.2f},{s['clean_ci'][1]:.2f}]"
        print(f"{k:24s} {s['n']:4d} {s['clean_rate'] if s['clean_rate'] is not None else 0:6.2f} {ci:>14s} {s['capped']:6d} {s['not_done']:7d} "
              f"{s['turns_median'] or 0:6.0f} {s['cost_median'] if s['cost_median'] is not None else float('nan'):9.3f} {s['cost_sum'] if s['cost_sum'] is not None else float('nan'):9.2f}")
    for k, s in out["think_arms"].items():
        print(f"think arm {k}: n={s['n']} clean={s['clean_rate']} ci={s['clean_ci']} cost med={s['cost_median']} cost sum={s['cost_sum']}")
    for p in out["pairs"]:
        print(f"{p['a']} (n={p['a_stats']['n']}) vs {p['b']} (n={p['b_stats']['n']}): {p['verdict']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
