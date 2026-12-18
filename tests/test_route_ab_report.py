"""scripts/route_ab_report.py: the pairs of the route-arm readout (no file read, no job text)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "route_ab_report.py"
spec = importlib.util.spec_from_file_location("route_ab_report", SCRIPT)
rab = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rab)


def _row(arm: str, clean: bool = True, agent: str = "scout", cost: float | None = 0.1) -> dict:
    return {"arm": arm, "think_arm": None, "eligible": False, "agent": agent, "model": "", "done": clean,
            "capped": False, "clean": clean, "turns": 3, "cost": cost}


def _pair(out: dict, a: str, b: str) -> dict:
    hits = [p for p in out["pairs"] if p["a"] == a and p["b"] == b]
    assert len(hits) == 1, (a, b)
    return hits[0]


def test_pairs_hold_the_scout_haiku_comparisons():
    assert ("scout-haiku", "scout-inherit") in rab.PAIRS
    assert ("scout-haiku", "scout-sonnet") in rab.PAIRS
    assert ("scout-sonnet", "scout-inherit") in rab.PAIRS
    # the old pairs stay
    assert ("worker-opus", "worker-inherit") in rab.PAIRS
    assert ("reviewer-opus", "reviewer-inherit") in rab.PAIRS
    assert len(set(rab.PAIRS)) == len(rab.PAIRS)


def test_haiku_pairs_are_inconclusive_below_30_jobs_in_each_arm():
    rows = [_row("scout-haiku")] * 29 + [_row("scout-inherit")] * 40 + [_row("scout-sonnet")] * 40
    out = rab.build(rows, "2026-12-17")
    for b in ("scout-inherit", "scout-sonnet"):
        p = _pair(out, "scout-haiku", b)
        assert p["a_stats"]["n"] == 29 and p["b_stats"]["n"] == 40
        assert p["verdict"].startswith("INCONCLUSIVE (needs 30 jobs")
    assert out["arms"]["scout-haiku"]["n"] == 29


def test_haiku_pairs_give_a_verdict_with_30_jobs_in_each_arm():
    rows = ([_row("scout-haiku", clean=k < 10) for k in range(30)] + [_row("scout-inherit")] * 30
            + [_row("scout-sonnet", clean=k < 28) for k in range(30)])
    out = rab.build(rows, "2026-12-17")
    assert _pair(out, "scout-haiku", "scout-inherit")["verdict"] == "scout-haiku finishes clean LESS often"
    assert _pair(out, "scout-haiku", "scout-sonnet")["verdict"] == "scout-haiku finishes clean LESS often"
    same = [_row("scout-haiku")] * 30 + [_row("scout-inherit")] * 30 + [_row("scout-sonnet")] * 30
    out = rab.build(same, "2026-12-17")
    assert _pair(out, "scout-haiku", "scout-inherit")["verdict"].startswith("no difference")
    assert _pair(out, "scout-haiku", "scout-sonnet")["verdict"].startswith("no difference")


def test_haiku_5_5_has_a_price():
    assert rab.price("it-entra-claude-haiku-5-5") == rab.PRICES["haiku-5-5"]


def test_build_with_no_rows():
    out = rab.build([], "2026-12-17")
    assert out["jobs"] == 0
    assert all(p["verdict"].startswith("INCONCLUSIVE") for p in out["pairs"])
