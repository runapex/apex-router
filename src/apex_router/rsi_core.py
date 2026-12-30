"""RSI core, step S1: lever registry, evidence, level and next requirement for each lever. Report only.

Design: docs/research/2026-12-21-rsi-core.md. This command reads ``labels/job_record.jsonl``. It changes no
route table and no share. The only file that it writes is the ledger ``labels/rsi_ledger.jsonl`` (one row for
each lever whose level or kind of next requirement changed; ``--no-ledger`` writes nothing).

Lever kinds:
  arm     the harness picks one arm for each job with a fixed share (route arm, think arm, turn arm).
  shadow  the harness records a value; no decision uses it (brief classifier: ``pred_xclass`` against ``xclass``).

Levels of an arm lever (S1 never applies a change):
  L1        an arm has fewer than MIN_LABELLED jobs with an inside label (``outcome``)
  L2        each arm has MIN_LABELLED or more labelled jobs
  L3-ready  each arm also has MIN_OUTSIDE or more jobs with an outside label
A shadow lever is L0. ``same_judge`` (route_bandit) is a flag only; the L3 gate counts outside labels only.
Worker family (roadmap 2026-12-23, section 9.3 item 5): the think, turn, tool and notes levers count only the jobs
of one family of the job model (``job_record.worker_family``): no suffix = Claude, ``_gpt`` = GPT. A job of no known
family is in no such lever. The spawn and the shares do not change.

Outside sources, in order (design section 4). A job is outside-labelled when it has 1 or more of them:
  outcome:git   ``git``: kept, reverted, fixed_later
  outcome:xval  ``xval_first``: GO, NO-GO
  judge:gpt     ``outcome_out``, only when ``labeler_out`` is not the family of the model of the job
                (the rule of ``route_bandit._same_judge``)
  outcome:pr    ``merge_ready``: true or false (Stash PR of the job; ``pr_outcomes``). Null (open PR) is no source.
An outside success: the first source of the job, in this order, says kept, GO, success or merge_ready true.
Graded reward (``reward``, report only; no gate uses it): outcome:xval gives 1.0 for a GO at review round 1, 0.5
for a GO at round 2, else 0.0 (the chain must end in GO); outcome:git, judge:gpt and outcome:pr give 1.0 or 0.0. Each arm
shows the mean reward (``reward_mean``) and the median ``search_turns``.
``agree`` (each arm lever): of the jobs with an inside label and a judge:gpt label, the count where both are equal.

Next requirement (code): ``need_labelled:<arm>:<k>``, ``need_outside:<arm>:<k>``, ``owner_decision``, ``none``.
The arm in a need code is the arm with the largest gap (the first arm on a tie).

No text: each value comes through ``job_record._key`` or is a constant of this module. Codes and numbers only.

Usage:  apex-router rsi status [--since DAYS] [--json] [--no-ledger]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

from . import job_record as jr
from . import route_bandit as rb

MIN_LABELLED = 10                    # L1 -> L2 gate (inside label, each arm)
MIN_OUTSIDE = 30                     # L2 -> L3 gate (outside label, each arm)
OUTSIDE_VALUES = ("kept", "reverted", "fixed_later")
XVAL_VALUES = jr.XVAL_VERDICTS
OUTSIDE_SOURCES = ("outcome:git", "outcome:xval", "judge:gpt", "outcome:pr")
OUTSIDE_SOURCE = ",".join(OUTSIDE_SOURCES)
LEDGER_NAME = "rsi_ledger.jsonl"

_POINT_SCOPE = {"scout": ("scout",), "worker_test": ("worker",), "heavy": ("worker", "reviewer"), "think": ("worker",),
                "scout_gpt": ("scout",), "worker_test_gpt": ("worker",), "heavy_gpt": ("worker", "reviewer"),
                "think_gpt": ("worker",)}


def _arm_test(field: str, value: str, fam: str | None = None):
    if fam is None:
        return lambda r: jr._key(r.get(field)) == value
    return lambda r: jr._key(r.get(field)) == value and jr.worker_family(r) == fam


def _levers() -> tuple[dict, ...]:
    out = []
    for name, field, arms in rb.POINTS:          # the route points of the route bandit (arm tests reused)
        out.append({"name": name, "kind": "arm", "scope": _POINT_SCOPE.get(name, ("worker",)), "field": field,
                    "arms": tuple(a for a, _t in arms), "_tests": tuple(t for _a, t in arms), "point": name})
    # The turn, tool and notes arms: one lever for each worker family (EXPERIMENT_LEVERS). The lever with no suffix
    # is the Claude lever: its name, ledger rows and old (Claude) rows stay the same. A job of no known family is in no lever.
    exp = (("turn", "turn_arm", ("turn-steer", "turn-keep")), ("tool", "tool_arm", ("tool-limit", "tool-keep")),
           ("notes", "notes_arm", ("notes-on", "notes-off")))
    for fam, suffix in rb.WORKER_FAMILIES:
        for name, field, arms in exp:
            out.append({"name": name + suffix, "kind": "arm", "scope": ("worker",), "field": field, "arms": arms,
                        "family": fam, "_tests": tuple(_arm_test(field, a, fam) for a in arms), "point": None})
    out.append({"name": "brief_xclass", "kind": "shadow", "scope": ("all",), "field": "pred_xclass", "label": "xclass",
                "arms": (), "_tests": (), "point": None})
    return tuple(out)


# Lever registry: name, kind (arm or shadow), scope (agents), record field, arm values.
LEVERS = _levers()


# The family of a job model: the word as its own token (no letter and no digit before or after it). The rule is
# in job_record (family): the experiment levers and the job record report use it too.
_FAMILY_RES = jr._FAMILY_RES
# The outside judges, by exact model id, with their family. A judge that is not in this table never counts.
# Why a table and not a pattern (xval n8sb, s8tx): two review rounds each found a string that a pattern let pass.
OUTSIDE_JUDGES = {"it-entra-gpt-6.1-sol": "gpt", "it-entra-claude-sonnet-5-5": "claude"}
_GUIDE_RE = re.compile(r"guide-v[0-9]{1,3}")


family = jr.family


def outside_judge_ok(model, labeler) -> bool:
    """True only when the label is proved to come from another model family. Fail closed: the labeler must be
    exactly `<judge id>/guide-vN` with a judge id of OUTSIDE_JUDGES, the family of the job model must be known,
    and the two families must differ."""
    if not isinstance(labeler, str):
        return False
    parts = labeler.split("/")
    if len(parts) != 2 or not _GUIDE_RE.fullmatch(parts[1]):
        return False
    fj, fm = OUTSIDE_JUDGES.get(parts[0]), family(model)
    return fj is not None and fm is not None and fj != fm


def _gpt(r: dict) -> bool:
    """A judge:gpt label that counts: a valid outcome and a labeler of another, known family than the job model."""
    return r.get("outcome_out") in jr.OUTCOME_VALUES and outside_judge_ok(r.get("model"), r.get("labeler_out"))


def _pr(r: dict) -> bool:
    """An outcome:pr value: ``merge_ready`` is a bool (an open PR has null: no value)."""
    return isinstance(r.get("merge_ready"), bool)


def _sources(r: dict) -> tuple[bool, bool, bool, bool]:
    """(git, xval, gpt, pr): the outside sources of a row, in the order of the design. outcome:pr is last."""
    return r.get("git") in OUTSIDE_VALUES, r.get("xval_first") in XVAL_VALUES, _gpt(r), _pr(r)


def _outside(r: dict) -> bool:
    return any(_sources(r))


def _outside_success(r: dict) -> bool | None:
    """The first source of the row says kept, GO, success or merge_ready true. None when the row has no outside source."""
    git, xval, gpt, pr = _sources(r)
    if git:
        return r["git"] == "kept"
    if xval:
        return r["xval_first"] == "GO"
    if gpt:
        return r["outcome_out"] == "success"
    if pr:
        return r["merge_ready"] is True
    return None


def reward(r: dict) -> float | None:
    """Graded outside reward of a row, from the first outside source (the order of ``_sources``).
    outcome:xval: 1.0 for a GO at review round 1, 0.5 for a GO at round 2, else 0.0. The chain must end in GO
    (``xval_last``): a GO that a later round takes back is 0.0. Each other source: 1.0 or 0.0 as ``_outside_success``.
    None when the row has no outside source. Report only: no gate uses it."""
    git, xval, _gpt_ok, _pr_ok = _sources(r)
    if xval and not git:
        g = _count(r.get("xval_go_round"))
        if r.get("xval_last") != "GO" or g not in (1, 2):
            return 0.0
        return 1.0 if g == 1 else 0.5
    ok = _outside_success(r)
    return None if ok is None else (1.0 if ok else 0.0)


def _usd(r: dict):
    """cost_usd of a job_record row; an old GPT row at the D19 estimate price (read time)."""
    from .gpt_cost import row_cost
    return row_cost(r)[0]


def _r(v, d=3):
    return None if v is None else round(v, d)


def _arm_evidence(arm: str, rs: list[dict]) -> dict:
    lab = [r for r in rs if r.get("outcome") in jr.OUTCOME_VALUES]
    ok = [r for r in lab if r["outcome"] == "success"]
    bad = [r for r in lab if r["outcome"] != "success"]
    cost = [_usd(r) for r in rs if jr._is_num(_usd(r))]
    lab_cost = sum(_usd(r) for r in lab if jr._is_num(_usd(r)))
    ci = jr.wilson(len(ok), len(lab))
    src = [_sources(r) for r in rs]
    out = [r for r, s in zip(rs, src) if any(s)]
    out_ok = sum(1 for r in out if _outside_success(r))
    rew = [x for x in (reward(r) for r in out) if x is not None]
    search = [r["search_turns"] for r in rs if jr._is_num(r.get("search_turns"))]
    return {
        "arm": arm, "n": len(rs), "labelled": len(lab), "success": len(ok),
        "success_share": _r(len(ok) / len(lab)) if lab else None,
        "ci": [round(ci[0], 3), round(ci[1], 3)] if ci else None,
        "cost_median": _r(jr._median(cost)),
        "cost_per_success": round(lab_cost / len(ok), 2) if ok else None,
        "cost_not_success": round(sum(_usd(r) for r in bad if jr._is_num(_usd(r))), 2),
        "outside": len(out),
        "outside_kept": sum(1 for r in out if r.get("git") == "kept"),
        "out_git": sum(1 for s in src if s[0]), "out_xval": sum(1 for s in src if s[1]), "out_gpt": sum(1 for s in src if s[2]),
        "out_pr": sum(1 for s in src if s[3]),
        "outside_success": out_ok, "outside_success_share": _r(out_ok / len(out)) if out else None,
        "reward_n": len(rew), "reward_mean": _r(sum(rew) / len(rew)) if rew else None,
        "search_n": len(search), "search_turns_median": jr._median(search),
    }


def evidence(lever: dict, rows: list[dict]) -> dict:
    """Pure: the evidence of one lever. ``rows`` are dicts (filtered before)."""
    if lever["kind"] == "shadow":
        pred = [(jr._key(r.get(lever["field"])), jr._key(r.get(lever["label"]))) for r in rows]
        pred = [(p, l) for p, l in pred if p != "-"]
        both = [(p, l) for p, l in pred if l != "-"]
        agree = sum(1 for p, l in both if p == l)
        return {"n_pred": len(pred), "n": len(both), "agree": agree, "agree_share": _r(agree / len(both)) if both else None}
    arms, lab_rows = [], []
    for arm, test in zip(lever["arms"], lever["_tests"]):
        rs = [r for r in rows if test(r)]
        lab_rows += [r for r in rs if r.get("outcome") in jr.OUTCOME_VALUES]
        arms.append(_arm_evidence(arm, rs))
    both = [r for r in lab_rows if _gpt(r)]
    agree = sum(1 for r in both if r["outcome"] == r["outcome_out"])
    return {"arms": arms, "same_judge": any(rb._same_judge(r) for r in lab_rows),
            "agree_n": len(both), "agree": agree, "agree_share": _r(agree / len(both)) if both else None}


def level(lever: dict, ev: dict) -> tuple[str, str]:
    """(level, next requirement code) from the gates of section 3 of the design. S1 never goes above L3-ready."""
    if lever["kind"] == "shadow":
        return "L0", "none"
    arms = ev["arms"]
    if not arms:
        return "L1", "none"
    gap = lambda key, lim: max(arms, key=lambda a: lim - a[key])   # noqa: E731  (max keeps the first on a tie)
    a = gap("labelled", MIN_LABELLED)
    if a["labelled"] < MIN_LABELLED:
        return "L1", f"need_labelled:{a['arm']}:{MIN_LABELLED - a['labelled']}"
    a = gap("outside", MIN_OUTSIDE)
    if a["outside"] < MIN_OUTSIDE:
        return "L2", f"need_outside:{a['arm']}:{MIN_OUTSIDE - a['outside']}"
    return "L3-ready", "owner_decision"


NUM_LIMIT = 1e15                     # a number above this is not a cost in USD and not a time in ms
_NUM_FIELDS = ("cost_usd", "ts", "xval_usd_est")


def _clean(r: dict) -> dict:
    """The row with each number field that float arithmetic cannot use removed (not finite, bool, or a JSON integer
    such as 10**400, which raises OverflowError in a sum or a division). Other fields stay as they are."""
    bad = [k for k in _NUM_FIELDS if k in r and not (jr._is_num(r[k]) and -NUM_LIMIT <= r[k] <= NUM_LIMIT)]
    return {k: v for k, v in r.items() if k not in bad} if bad else r


# ---- reward check (S4a): the inside label against outcomes. Report only ---------------------------------

MAX_ROUNDS = 10 ** 6                 # a round count above this is not a count of xval jobs


def _count(v) -> int | None:
    """An int count 0..MAX_ROUNDS, else None (a bool, a float, a list, an int too large for a float)."""
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_ROUNDS else None


def _share_block(pairs: list[tuple[str, str]]) -> dict:
    """pairs: (label, verdict). Counts for each label and verdict, and GO of the label success with a Wilson interval."""
    counts = {lab: {v: sum(1 for l, x in pairs if l == lab and x == v) for v in XVAL_VALUES} for lab in jr.OUTCOME_VALUES}
    go, n = counts["success"]["GO"], counts["success"]["GO"] + counts["success"]["NO-GO"]
    ci = jr.wilson(go, n)
    return {"n": len(pairs), "counts": counts,
            "success": {"go": go, "n": n, "share": _r(go / n) if n else None,
                        "ci": [round(ci[0], 3), round(ci[1], 3)] if ci else None}}


def _div(a, b):
    return round(a / b, 2) if b else None


def _chains(rows: list[dict]) -> dict:
    groups: dict[str, list[dict]] = {}
    for r in rows:
        key = r.get("branch_key")   # the job branch: the reviews of one branch are nested by the join rule
        if r.get("worktree") is True and isinstance(key, str) and jr._key(key) != "-":
            groups.setdefault(key, []).append(r)
    chains = []
    for key in sorted(groups):
        rs = groups[key]
        rounds = [(_count(r.get("xval_rounds")) or 0, r) for r in rs]
        if not any(n >= 1 for n, _r0 in rounds):
            continue
        # the join sets of the rows of one worktree are nested: the row with the most rounds holds the last verdict
        n_max, widest = max(rounds, key=lambda x: (x[0], -jr._ts_ms(x[1])))
        last = widest.get("xval_last") if widest.get("xval_last") in XVAL_VALUES else None
        first = min(rs, key=lambda r: (jr._ts_ms(r), jr._key(r.get("id"))))
        cost = sum(_usd(r) for r in rs if jr._is_num(_usd(r)))
        # xval cost (estimate from the proxy telemetry): the widest row joins all the xval jobs of the chain
        xusd = widest.get("xval_usd_est")
        xusd = xusd if jr._is_num(xusd) and xusd >= 0 else None
        chains.append({"rounds": n_max, "last": last, "first_success": first.get("outcome") == "success", "cost": cost, "xval": xusd})
    total = sum(c["cost"] for c in chains)
    xtotal = sum(c["xval"] for c in chains if c["xval"] is not None)
    n_go = sum(1 for c in chains if c["last"] == "GO")
    n_ok = sum(1 for c in chains if c["first_success"])
    return {"n": len(chains), "last_go": n_go, "last_no_go": sum(1 for c in chains if c["last"] == "NO-GO"),
            "first_label_success": n_ok, "rounds_median": jr._median([c["rounds"] for c in chains]),
            "usd": round(total, 2), "usd_per_go": _div(total, n_go), "usd_per_label_success": _div(total, n_ok),
            "xval_cost_n": sum(1 for c in chains if c["xval"] is not None), "xval_usd_est": round(xtotal, 2),
            "usd_per_go_with_xval": _div(total + xtotal, n_go)}


CTX_KEYS = ("ctx-full", "ctx-lean", "mixed")


def _ctx_block(rows: list[dict]) -> list[dict]:
    """The jobs with 1 or more xval rounds, by ``xval_ctx_arm`` (a job with no valid arm: "-", never ctx-full).
    reviews = the sum of xval_rounds; usd median = the median xval_usd_est; GO, NO-GO and no-verdict shares of
    ``xval_first`` (the earliest verdict) over the jobs."""
    groups: dict[str, list[dict]] = {}
    for r in rows:
        n = _count(r.get("xval_rounds"))
        if not n:
            continue
        key = r.get("xval_ctx_arm") if r.get("xval_ctx_arm") in CTX_KEYS else "-"
        groups.setdefault(key, []).append(r)
    out = []
    for key in [*CTX_KEYS, "-"]:
        rs = groups.get(key)
        if not rs:
            continue
        usd = [r["xval_usd_est"] for r in rs if jr._is_num(r.get("xval_usd_est")) and r["xval_usd_est"] >= 0]
        med = jr._median(usd)
        go = sum(1 for r in rs if r.get("xval_first") == "GO")
        nogo = sum(1 for r in rs if r.get("xval_first") == "NO-GO")
        out.append({"ctx_arm": key, "jobs": len(rs), "reviews": sum(_count(r.get("xval_rounds")) for r in rs),
                    "usd_n": len(usd), "usd_median": round(med, 4) if med is not None else None,
                    "go_share": _r(go / len(rs)), "no_go_share": _r(nogo / len(rs)),
                    "no_verdict_share": _r((len(rs) - go - nogo) / len(rs))})
    return out


def _safe_test(test, r) -> bool:
    try:
        return bool(test(r))
    except Exception:  # noqa: BLE001 — a bad row is in no arm
        return False


def reward_check(rows) -> dict:
    """Pure: the inside label (``outcome``) against outcomes (xval verdict, git class, chain cost). Report only:
    no gate, no ledger row and no lever uses it. Never raises on a bad row. Codes and numbers only."""
    rows = [_clean(r) for r in (rows or []) if isinstance(r, dict)]
    xv = [r for r in rows if r.get("xval_first") in XVAL_VALUES]
    review = _share_block([(r["outcome"], r["xval_first"]) for r in xv if r.get("outcome") in jr.OUTCOME_VALUES])
    review_out = _share_block([(r["outcome_out"], r["xval_first"]) for r in xv if _gpt(r)])
    ok = [r for r in rows if r.get("outcome") == "success"]
    git = {c: sum(1 for r in ok if r.get("git") == c) for c in jr.GIT_CLASSES}
    git["-"] = sum(1 for r in ok if r.get("git") not in jr.GIT_CLASSES)
    coverage = []
    for lv in LEVERS:
        if lv["kind"] != "arm":
            continue
        rs = [r for r in rows if any(_safe_test(t, r) for t in lv["_tests"])]
        coverage.append({"lever": lv["name"], "n": len(rs), "git_repo": sum(1 for r in rs if r.get("git_repo") is True),
                         "xval_first": sum(1 for r in rs if r.get("xval_first") in XVAL_VALUES)})
    return {"review": review, "review_out": review_out, "git": git, "chains": _chains(rows), "coverage": coverage,
            "ctx": _ctx_block(rows)}


def format_reward_check(rc: dict) -> list[str]:
    f = lambda v, spec="%.3f": "-" if v is None else spec % v   # noqa: E731
    lines = ["reward check (report only; no gate, no ledger row):"]
    for name, label in (("review", "inside"), ("review_out", "judge:gpt")):
        b = rc[name]
        cells = "  ".join(f"{lab} GO {b['counts'][lab]['GO']} NO-GO {b['counts'][lab]['NO-GO']}" for lab in jr.OUTCOME_VALUES)
        s = b["success"]
        ci = f"{s['ci'][0]:.2f}-{s['ci'][1]:.2f}" if s["ci"] else "-"
        lines.append(f"  {label} label x xval_first: n {b['n']}  {cells}")
        lines.append(f"  {label} success -> GO {s['go']} of {s['n']}  share {f(s['share'])}  ci95 {ci}")
    lines.append("  inside success by git: " + "  ".join(f"{k} {v}" for k, v in rc["git"].items()))
    c = rc["chains"]
    lines.append(f"  chains: n {c['n']}  last GO {c['last_go']}  last NO-GO {c['last_no_go']}  first label success {c['first_label_success']}"
                 f"  rounds median {f(c['rounds_median'], '%.1f')}  usd {c['usd']:.2f}  usd/GO {f(c['usd_per_go'], '%.2f')}"
                 f"  usd/label success {f(c['usd_per_label_success'], '%.2f')}")
    lines.append(f"  chains xval cost (estimate, proxy telemetry): chains with cost {c['xval_cost_n']} of {c['n']}"
                 f"  xval usd {c['xval_usd_est']:.2f}  usd/GO with xval {f(c['usd_per_go_with_xval'], '%.2f')}")
    lines.append("  coverage: " + "  ".join(f"{e['lever']} n {e['n']} git_repo {e['git_repo']} xval {e['xval_first']}" for e in rc["coverage"]))
    lines.append("  xval by ctx_arm (jobs with xval; verdict = xval_first; '-' = no arm):")
    for e in rc.get("ctx") or []:
        lines.append(f"    {e['ctx_arm']:<9} jobs {e['jobs']}  reviews {e['reviews']}  usd median {f(e['usd_median'], '%.2f')} (n {e['usd_n']})"
                     f"  GO {f(e['go_share'], '%.2f')}  NO-GO {f(e['no_go_share'], '%.2f')}  no verdict {f(e['no_verdict_share'], '%.2f')}")
    if not rc.get("ctx"):
        lines.append("    none")
    lines.append("  chain cost counts the pi jobs of the worktree only; the work of the main session is not counted.")
    return lines


def status(rows, since_days: float | None = None, now: float | None = None) -> dict:
    """Pure: the state of each lever. Raises ValueError only for a bad ``since_days``."""
    if since_days is not None and not (jr._is_num(since_days) and since_days >= 0):
        raise ValueError("since must be a finite number, 0 or more")
    now = time.time() if now is None else now
    rows = [_clean(r) for r in (rows or []) if isinstance(r, dict)]
    if since_days is not None:
        rows = [r for r in rows if jr._ts_ms(r) / 1000 >= now - since_days * 86400]
    try:   # the proposed share of the route points (route bandit, report only)
        prop = {p["point"]: p for p in rb.propose(rows, {}, None, MIN_LABELLED, now=now)["points"]}
    except Exception:  # noqa: BLE001 — a proposal error must not stop the status
        prop = {}
    levers = []
    for lv in LEVERS:
        ev = evidence(lv, rows)
        lvl, nxt = level(lv, ev)
        e = {"lever": lv["name"], "kind": lv["kind"], "scope": list(lv["scope"]), "field": lv["field"],
             "level": lvl, "next": nxt, **ev}
        if lv["kind"] == "arm":
            p = prop.get(lv["point"]) if lv["point"] else None
            # A thin, same-judge or shared-key point gives no applicable proposal.
            shares = {a["arm"]: a["share"] for a in p["arms"]} if p and p.get("state") == "ok" and lv["point"] not in rb.SHARED_KEY else {}
            e["bandit_state"] = p.get("state") if p else None
            for a in e["arms"]:
                a["proposed_share"] = shares.get(a["arm"])
        levers.append(e)
    try:
        reward = reward_check(rows)
    except Exception:  # noqa: BLE001 — the reward check must not stop the status
        reward = None
    return {"since_days": since_days, "jobs": len(rows), "outside_source": OUTSIDE_SOURCE, "outside_sources": list(OUTSIDE_SOURCES),
            "min_labelled": MIN_LABELLED, "min_outside": MIN_OUTSIDE, "levers": levers, "reward_check": reward}


def format_status(rep: dict) -> str:
    f = lambda v, spec="%.3f": "-" if v is None else spec % v   # noqa: E731
    lines = [f"rsi status: {rep['jobs']} jobs" + (f", last {rep['since_days']:g} days" if rep["since_days"] is not None else "")
             + f", gates labelled {rep['min_labelled']} outside {rep['min_outside']} ({rep['outside_source']})"]
    for e in rep["levers"]:
        flag = " same_judge" if e.get("same_judge") else ""
        bs = f" bandit {e['bandit_state']}" if e.get("bandit_state") else ""
        lines.append(f"{e['lever']}: {e['kind']} {e['field']} level {e['level']} next {e['next']}{flag}{bs}")
        if e["kind"] == "shadow":
            lines.append(f"  pred {e['n_pred']}  pred+label {e['n']}  agree {e['agree']}  share {f(e['agree_share'])}")
            continue
        lines.append(f"  {'arm':<22}{'n':>6}{'lab':>6}{'succ':>6}{'share':>7}{'ci95':>12}{'$med':>8}{'$/succ':>8}"
                     f"{'$notsucc':>10}{'out':>5}{'kept':>5}{'git':>5}{'xval':>5}{'gpt':>5}{'osucc':>7}{'prop':>8}{'rew':>7}{'search':>7}")
        for a in e["arms"]:
            ci = f"{a['ci'][0]:.2f}-{a['ci'][1]:.2f}" if a["ci"] else "-"
            lines.append(f"  {a['arm']:<22}{a['n']:>6}{a['labelled']:>6}{a['success']:>6}{f(a['success_share']):>7}{ci:>12}"
                         f"{f(a['cost_median'], '%.2f'):>8}{f(a['cost_per_success'], '%.2f'):>8}{f(a['cost_not_success'], '%.2f'):>10}"
                         f"{a['outside']:>5}{a['outside_kept']:>5}{a['out_git']:>5}{a['out_xval']:>5}{a['out_gpt']:>5}"
                         f"{f(a['outside_success_share']):>7}{f(a['proposed_share'], '%.4f'):>8}"
                         f"{f(a['reward_mean']):>7}{f(a['search_turns_median'], '%.1f'):>7}")
        lines.append(f"  agree inside/judge:gpt {e['agree']} of {e['agree_n']}  share {f(e['agree_share'])}")
    if rep.get("reward_check"):
        lines += format_reward_check(rep["reward_check"])
    else:
        lines.append("reward check: none")
    lines.append("report only: no route table changed. L1 < 10 labelled, L2 >= 10 labelled, L3-ready >= 30 outside for each arm. "
                 "out = jobs with 1 or more outside sources; osucc = share where the first source (git, xval, gpt, pr) says kept, GO, "
                 "success or merge-ready. rew = mean graded reward (xval: GO at round 1 = 1.0, round 2 = 0.5, else 0.0; git, gpt, pr: 1.0 or 0.0). "
                 "search = median assistant turns before the first file change. same_judge is a flag only.")
    return "\n".join(lines)


# ---- ledger --------------------------------------------------------------------------------------------

def ledger_path() -> Path:
    return jr.LABELS / LEDGER_NAME


def _last_states(path: Path) -> dict[str, tuple]:
    last: dict[str, tuple] = {}
    for r in jr._read_jsonl(path):
        lv = r.get("lever")
        if isinstance(lv, str) and isinstance(r.get("level"), str) and isinstance(r.get("next"), str):
            last[lv] = _state_key(r["level"], r["next"])      # a row with no valid state does not replace a valid one
    return last


def _state_key(lvl, nxt) -> tuple:
    """The state that makes a new ledger row: the level and the kind of the next requirement. The arm and the
    count k of a need code are not part of it: each new labelled job changes k, and that is not a change of state."""
    return (lvl, nxt.split(":", 1)[0] if isinstance(nxt, str) else nxt)


def ledger_rows(rep: dict, last: dict[str, tuple], now: float | None = None) -> list[dict]:
    """Pure: the new ledger rows (one for each lever whose level or kind of next requirement differs from its last
    row; see _state_key). ``last`` comes from _last_states."""
    ts = int((time.time() if now is None else now) * 1000)
    out = []
    for e in rep["levers"]:
        if last.get(e["lever"]) == _state_key(e["level"], e["next"]):
            continue
        row = {"ts": ts, "lever": e["lever"], "level": e["level"], "next": e["next"]}
        if e["kind"] == "shadow":
            row["n"] = e["n"]
            row["arms"] = {}
        else:
            row["arms"] = {a["arm"]: {"n": a["n"], "labelled": a["labelled"], "outside": a["outside"]} for a in e["arms"]}
        out.append(row)
    return out


def write_ledger(rep: dict, path: Path | None = None, now: float | None = None) -> int:
    """Append the new rows (mode 0600). Returns the number of rows, or -1 on a write error. Never raises."""
    path = ledger_path() if path is None else path
    try:
        rows = ledger_rows(rep, _last_states(path), now)
        if not rows:
            if path.is_file():
                os.chmod(path, 0o600)            # also a run with no new row keeps the mode
            return 0
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.fchmod(fd, 0o600)
            size = os.fstat(fd).st_size
            # a last line with no line end (a cut write) must not join the first new row
            sep = "\n" if size and os.pread(fd, 1, size - 1) != b"\n" else ""
            os.write(fd, (sep + "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)).encode())
        finally:
            os.close(fd)
        return len(rows)
    except Exception:  # noqa: BLE001
        return -1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="apex-router rsi", description="RSI core: lever level and evidence. Report only.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status", help="level, next requirement and evidence for each lever")
    s.add_argument("--since", type=float, default=None, metavar="DAYS")
    s.add_argument("--json", action="store_true")
    s.add_argument("--no-ledger", action="store_true", help="write no ledger row")
    a = ap.parse_args(argv)
    try:
        rep = status(jr._read_jsonl(jr.OUT), a.since)
    except ValueError as e:
        print(f"rsi: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 — a bad record must give an error code, not a traceback
        print(f"rsi: status failed ({type(e).__name__})", file=sys.stderr)
        return 1
    # The ledger holds the state of the full record. A --since window gives another state, so it writes no row.
    wrote = None if (a.no_ledger or a.since is not None) else write_ledger(rep)
    if a.json:
        rep["ledger_rows"] = wrote
        print(json.dumps(rep))
    else:
        print(format_status(rep))
        print("ledger: " + ("not written" if wrote is None else ("write error" if wrote < 0 else f"{wrote} new rows")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
