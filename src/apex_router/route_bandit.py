"""Route bandit: proposed route arm probabilities from the job record (Thompson sampling). Report only.

The pi extension picks a route arm for each sub-agent job with fixed probabilities (``route_arms`` in the
model registry). This command reads ``labels/job_record.jsonl`` and proposes new values. It writes no file
and changes no route. The owner applies a value by hand.

Reward: outcome ``success`` = 1, ``partial`` and ``fail`` = 0. A row with no outcome label counts in n only.
Posterior of an arm: Beta(1 + successes, 1 + labelled - successes).
A decision point is a list of arms, cheapest first. For each draw, one value comes from each arm posterior;
the draw picks the cheapest arm whose value is at least (largest value - margin). raw = picks / draws.
Floor: share = floor + (1 - k * floor) * raw, with k = number of arms. Each arm keeps traffic.
State: "thin" when an arm has fewer labelled rows than min-n; "same_judge" when a labelled row of the point has
a model that the labeler names (labeler = model, or model + "/" + guide), or has no valid model or labeler; else "ok". For a state that is not "ok",
proposed = current. Why: the nightly judge is the model of the scout-haiku arm, and a loop must not promote
an arm with its own judge.

No text: arm names and models are read through ``job_record._key``; the output holds numbers and tokens only.

Usage:  apex-router route-bandit [--since DAYS] [--min-n N] [--margin M] [--floor F] [--json]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time

from . import job_record as jr

MARGIN = 0.05
DRAWS = 20000
SEED = 20261218
FLOOR = 0.1
MIN_N = 10
STATES = ("ok", "thin", "same_judge")


def _is_worker_rest(r: dict) -> bool:
    return (jr._key(r.get("agent")) == "worker" and r.get("route_eligible") is True
            and jr._key(r.get("route_arm")) in ("worker-opus", "worker-inherit", "inherit"))


def _is_gpt_worker_rest(r: dict) -> bool:
    return (jr._key(r.get("agent")) == "worker" and r.get("route_eligible") is True
            and jr._key(r.get("route_arm")) in ("gptmain-worker-opus", "gptmain-worker-inherit"))


# The worker families of the experiment arms (think, turn, tool, notes), with the suffix of the point or lever name.
# The spawn picks these arms with no look at the model: a GPT parent can start a Claude worker and the reverse. The
# family is the family of the job model (job_record.worker_family), not of the parent. "" keeps the old (Claude) name.
# A job with no known family is in no point and no lever.
WORKER_FAMILIES = (("claude", ""), ("gpt", "_gpt"))


def _think(value: str, fam: str):
    return lambda r: jr._key(r.get("think_arm")) == value and jr.worker_family(r) == fam


# Each point: (name, row field, [(arm name, row test)], cheapest arm first). The arm names are constants.
# The *_gpt points are rule d2 (GPT main session, routearm.ts): other arm names, so the Claude rows stay out.
# They come after "think": the draws of the older points stay the same. think_gpt is the think arm of the GPT workers.
POINTS = (
    ("scout", "route_arm", (
        ("scout-haiku", lambda r: jr._key(r.get("route_arm")) == "scout-haiku"),
        ("scout-sonnet", lambda r: jr._key(r.get("route_arm")) == "scout-sonnet"),
        ("scout-inherit", lambda r: jr._key(r.get("route_arm")) == "scout-inherit"),
    )),
    ("worker_test", "route_arm", (
        ("worker-sonnet-test", lambda r: jr._key(r.get("route_arm")) == "worker-sonnet-test"),
        ("worker-eligible-rest", _is_worker_rest),
    )),
    ("heavy", "route_arm", (
        ("opus", lambda r: jr._key(r.get("route_arm")) in ("worker-opus", "reviewer-opus")),
        ("inherit", lambda r: jr._key(r.get("route_arm")) in ("worker-inherit", "reviewer-inherit")),
    )),
    ("think", "think_arm", (
        ("think-medium", _think("think-medium", "claude")),
        ("think-keep", _think("think-keep", "claude")),
    )),
    ("scout_gpt", "route_arm", (
        ("gptmain-scout-haiku", lambda r: jr._key(r.get("route_arm")) == "gptmain-scout-haiku"),
        ("gptmain-scout-sonnet", lambda r: jr._key(r.get("route_arm")) == "gptmain-scout-sonnet"),
        ("gptmain-scout-inherit", lambda r: jr._key(r.get("route_arm")) == "gptmain-scout-inherit"),
    )),
    ("worker_test_gpt", "route_arm", (
        ("gptmain-worker-sonnet-test", lambda r: jr._key(r.get("route_arm")) == "gptmain-worker-sonnet-test"),
        ("gptmain-worker-eligible-rest", _is_gpt_worker_rest),
    )),
    ("heavy_gpt", "route_arm", (
        ("gptmain-heavy-opus", lambda r: jr._key(r.get("route_arm")) in ("gptmain-worker-opus", "gptmain-reviewer-opus")),
        ("gptmain-heavy-inherit", lambda r: jr._key(r.get("route_arm")) in ("gptmain-worker-inherit", "gptmain-reviewer-inherit")),
    )),
    ("think_gpt", "think_arm", (
        ("think-medium", _think("think-medium", "gpt")),
        ("think-keep", _think("think-keep", "gpt")),
    )),
)
# The table key of each point that is not "scout". A point that shares a table key with a Claude point (scout_gpt,
# worker_test_gpt, think_gpt) gives no proposal: one value cannot follow two populations. worker_think_medium sets the
# think arm of each worker family; its proposal follows the Claude workers only.
_FIELDS = {"worker_test": "worker_sonnet_test", "heavy": "heavy_opus", "think": "worker_think_medium",
           "heavy_gpt": "gpt_heavy_opus"}
SHARED_KEY = ("scout_gpt", "worker_test_gpt", "think_gpt")


def _reward(r: dict):
    """1 for success, 0 for partial or fail, None for no label (or a bad value)."""
    o = r.get("outcome")
    if not isinstance(o, str) or o not in jr.OUTCOME_VALUES:
        return None
    return 1 if o == "success" else 0


def _same_judge(r: dict) -> bool:
    """True unless the row proves another judge. Fail closed (xval ozh3): the model must be a valid id, and the
    full labeler must be 1 to 4 token parts with "/" between them (judge model, guide, variant; a model id can hold
    one "/"). A missing or bad model or labeler counts as the same judge. The labeler names the model when it is
    equal to the model or starts with the model and a "/"."""
    model = jr._key(r.get("model"), jr.ID_RE)
    lab = r.get("labeler")
    if model == "-" or not isinstance(lab, str):
        return True
    parts = lab.split("/")
    if not 1 <= len(parts) <= 4 or any(jr._key(p) == "-" for p in parts):
        return True
    return lab == model or lab.startswith(model + "/")


def _current(table, field: str):
    v = table.get(field) if isinstance(table, dict) else None
    return float(v) if jr._is_num(v) and 0 <= v <= 1 else None


def _thompson(post: list[tuple[int, int]], margin: float, draws: int, rng: random.Random) -> list[float]:
    picks = [0] * len(post)
    for _ in range(draws):
        vals = [rng.betavariate(a, b) for a, b in post]
        top = max(vals) - margin
        picks[next(i for i, v in enumerate(vals) if v >= top)] += 1
    return [p / draws for p in picks]


def propose(rows, table, since_days: float | None = None, min_n: int = MIN_N, margin: float = MARGIN,
            floor: float = FLOOR, draws: int = DRAWS, seed: int = SEED, now: float | None = None) -> dict:
    """Pure: the proposal for each decision point. ``table`` is ``route_arms`` of the model registry."""
    if not (0 <= margin <= 1):
        raise ValueError("margin must be in [0, 1]")
    if not (0 <= floor <= 1 / 3):
        raise ValueError("floor must be in [0, 1/3]")
    if draws < 1:
        raise ValueError("draws must be 1 or more")
    if min_n < 0:
        raise ValueError("min-n must be 0 or more")
    if since_days is not None and not (jr._is_num(since_days) and since_days >= 0):
        raise ValueError("since must be a finite number, 0 or more")
    now = time.time() if now is None else now
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    if since_days is not None:
        rows = [r for r in rows if jr._ts_ms(r) / 1000 >= now - since_days * 86400]
    rng = random.Random(seed)
    points = []
    for name, _field, arms in POINTS:
        out_arms, post, point_rows = [], [], []
        for arm, test in arms:
            rs = [r for r in rows if test(r)]
            point_rows += rs
            rew = [x for x in (_reward(r) for r in rs) if x is not None]
            ok = sum(rew)
            a, b = 1 + ok, 1 + len(rew) - ok
            post.append((a, b))
            out_arms.append({"arm": arm, "n": len(rs), "labelled": len(rew), "success": ok,
                             "post_mean": round(a / (a + b), 3)})
        raw = _thompson(post, margin, draws, rng)
        k = len(arms)
        share = [floor + (1 - k * floor) * x for x in raw]
        for e, x, s in zip(out_arms, raw, share):
            e["raw"] = round(x, 4)
            e["share"] = round(s, 4)
        if any(e["labelled"] < min_n for e in out_arms):
            state = "thin"
        elif any(_same_judge(r) for r in point_rows if _reward(r) is not None):
            state = "same_judge"
        else:
            state = "ok"
        if name in SHARED_KEY:
            fields = {}
        elif name == "scout":
            rest = 1 - share[0]
            fields = {"scout_haiku": share[0], "scout_sonnet": share[1] / rest if rest > 1e-12 else None}
        else:
            fields = {_FIELDS[name]: share[0]}
        values = []
        for f, v in fields.items():
            cur = _current(table, f)
            if state != "ok" or v is None:
                prop = cur
            else:
                prop = round(v, 3)
            values.append({"field": f, "current": cur, "sampled": None if v is None else round(v, 3), "proposed": prop})
        points.append({"point": name, "state": state, "arms": out_arms, "values": values})
    return {"since_days": since_days, "min_n": min_n, "margin": margin, "floor": floor, "draws": draws, "seed": seed,
            "jobs": len(rows), "points": points}


def format_proposal(rep: dict) -> str:
    f = lambda v, spec="%.3f": "-" if v is None else spec % v   # noqa: E731
    lines = [f"route bandit: {rep['jobs']} jobs" + (f", last {rep['since_days']:g} days" if rep["since_days"] is not None else "")
             + f", margin {rep['margin']:g}, floor {rep['floor']:g}, min-n {rep['min_n']}, draws {rep['draws']}, seed {rep['seed']}"]
    for p in rep["points"]:
        lines.append(f"{p['point']}: state {p['state']}")
        lines.append(f"  {'arm':<22}{'n':>6}{'lab':>6}{'succ':>6}{'mean':>7}{'raw':>8}{'share':>8}")
        for a in p["arms"]:
            lines.append(f"  {a['arm']:<22}{a['n']:>6}{a['labelled']:>6}{a['success']:>6}{f(a['post_mean']):>7}"
                         f"{f(a['raw'], '%.4f'):>8}{f(a['share'], '%.4f'):>8}")
        if not p["values"]:
            lines.append("  no proposal: the table key is shared with a Claude point")
        for v in p["values"]:
            lines.append(f"  {v['field']:<22} current {f(v['current'])}  sampled {f(v['sampled'])}  proposed {f(v['proposed'])}")
    lines.append("report only: no file written, no route changed. proposed = current when state is thin or same_judge.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="apex-router route-bandit",
                                 description="Proposed route arm probabilities from the job record (Thompson sampling). Report only.")
    ap.add_argument("--since", type=float, default=None, metavar="DAYS")
    ap.add_argument("--min-n", type=int, default=MIN_N, metavar="N")
    ap.add_argument("--margin", type=float, default=MARGIN, metavar="M")
    ap.add_argument("--floor", type=float, default=FLOOR, metavar="F")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    from .model_registry import load
    table = load().get("route_arms")
    try:
        rep = propose(jr._read_jsonl(jr.OUT), table, a.since, a.min_n, a.margin, a.floor)
    except ValueError as e:
        print(f"route-bandit: {e}", file=sys.stderr)
        return 2
    print(json.dumps(rep) if a.json else format_proposal(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
