"""RSI core, step S3a: a value model for briefs, in shadow mode (level L0). No decision uses it. Report only.

Design: docs/research/2026-12-21-rsi-core.md (section 2: value model; section 8: step S3).

Input: ``labels/job_record.jsonl``. A row is used when ``outcome`` is success, partial or fail and ``ts`` is a
finite number. Target: success = 1, partial or fail = 0.

Features: only facts known at spawn. One indicator for each value of
  agent, tier (model tier from the model id), thinking, steps (bucket of ``brief_steps``),
  chars (bucket of ``brief_chars``), worktree, route_eligible, max_cost (bucket of ``max_cost``).
No run fact (turns, cost_usd, state, end, git, xval) and no label field is a feature.
The vocabulary is the indicators seen in the train part (sorted). An indicator not in it adds nothing.

Model: logistic regression with an L2 penalty, Newton steps (a fixed count, step halving when the loss
goes up), plain Python. Newton has no random part. The seed is used by the paired bootstrap only.

Test (the main result): sort the rows by (ts, id). Fit on the oldest 70 %. Test on the newest 30 %.
Scores on the test part: Brier and log loss of the model, of baseline A (success share of the train part) and of
baseline B (success share of the train part for each agent; an agent not in the train part gets A).
Verdict: ``better`` when the mean Brier of the model is lower than that of B and the model is lower in
BOOT_SHARE or more of BOOT_N paired bootstrap samples of the test rows. Else ``not better``.

Second verdict, ``brief_adds`` (why: on the first live fit the model was better than B, but most of the gain came
from the unit, not from the brief). Two more models of the same kind, on the same split: ``unit`` (agent, tier,
thinking) and ``unit_brief`` (the unit groups and steps, chars). ``brief_adds`` is ``yes`` only when ``unit_brief``
has a lower Brier than ``unit`` with the same bootstrap rule. Else it is ``not_established``: the test part did not
show more predictive value from the brief size. That is not a proof that the brief size has no effect. The part ``worker`` gives the same test for the rows
of agent worker only (their own time split): the brief advice is for worker briefs.

Status: ``ok``; ``too_few`` (below MIN_TRAIN train rows or MIN_TEST test rows); ``one_class`` (the train part has
one outcome class only). Only ``ok`` can give ``better`` or ``yes``.

``fit`` writes ``labels/brief_value.json`` (mode 0600; codes and numbers only). ``report`` reads it.
The same input gives the same file, except ``fit_time``.

The fit uses the newest MAX_ROWS labelled rows (1,320 rows take about 0.5 s).
The nightly step (``nightly._brief_value_section``) runs the fit after the job record build and puts
``status_line`` in the report.

Usage:  apex-router brief-value fit [--json]
        apex-router brief-value report [--json]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sys
import tempfile
import time
from pathlib import Path

from . import job_record as jr

SCHEMA = 1
FILE_NAME = "brief_value.json"
TRAIN_SHARE = 0.7
L2 = 1.0                 # penalty on the sum of the log loss (the intercept gets L2 * INTERCEPT_L2)
INTERCEPT_L2 = 0.001
NEWTON_STEPS = 25
SEED = 20261221
BOOT_N = 1000
BOOT_SHARE = 0.95
MIN_TRAIN = 20
MAX_ROWS = 20000          # the fit uses the newest MAX_ROWS labelled rows: a bound for the time of the nightly step
MIN_TEST = 10
EPS = 1e-6
BINS = 4
ROUND = 6

# Fields that the model reads. A run fact or a label field must never be in this list (test_brief_value).
SPAWN_FIELDS = ("agent", "model", "thinking", "brief_steps", "brief_chars", "worktree", "route_eligible", "max_cost")
FEATURE_GROUPS = ("agent", "tier", "thinking", "steps", "chars", "worktree", "route_eligible", "max_cost")
UNIT_GROUPS = ("agent", "tier", "thinking")       # the unit of the game model
BRIEF_GROUPS = ("steps", "chars")                 # the order (the brief)
TIERS = ("opus", "sonnet", "haiku", "fable", "gpt")
STEP_EDGES = (0, 3, 6, 10)            # 0 | 1-3 | 4-6 | 7-10 | 11+ (briefsize.ts: 11 or more is large)
CHAR_EDGES = (1500, 3000, 5000)       # <=1500 | 1501-3000 | 3001-5000 | 5001+
COST_EDGES = (2, 8, 15, 25)           # <=2 | <=8 | <=15 | <=25 | 25+


def model_path() -> Path:
    return jr.LABELS / FILE_NAME


def _tier(model) -> str:
    if not isinstance(model, str) or not model:
        return "none"
    m = model.lower()
    hit = [t for t in TIERS if re.search(rf"(?<![a-z]){t}(?![a-z])", m)]
    return hit[0] if len(hit) == 1 else "other"


def _num(v) -> float | None:
    """v as a finite float, else None. An int too large for a float (10**400) is not a number here: float() of it
    raises OverflowError, and one such row stopped the whole fit (xval 6v36)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except (OverflowError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _bucket(v, edges: tuple) -> str:
    """'le<edge>' for the first edge that v is not above, 'gt<last>' above all, 'none' for no valid number."""
    v = _num(v)
    if v is None or v < 0:
        return "none"
    for e in edges:
        if v <= e:
            return f"le{e:g}"
    return f"gt{edges[-1]:g}"


def _flag(v) -> str:
    return "true" if v is True else ("false" if v is False else "none")


def features(row: dict, groups: tuple | None = None) -> list[str]:
    """The indicator names of one row (one for each group). Reads SPAWN_FIELDS only. Codes only.
    ``groups`` keeps only the indicators of these feature groups (None: all)."""
    out = _features(row)
    return out if groups is None else [f for f in out if f.split("=", 1)[0] in groups]


def _features(row: dict) -> list[str]:
    g = row.get
    return [
        f"agent={jr._key(g('agent'))}",
        f"tier={_tier(g('model'))}",
        f"thinking={jr._key(g('thinking'))}",
        f"steps={_bucket(g('brief_steps'), STEP_EDGES)}",
        f"chars={_bucket(g('brief_chars'), CHAR_EDGES)}",
        f"worktree={_flag(g('worktree'))}",
        f"route_eligible={_flag(g('route_eligible'))}",
        f"max_cost={_bucket(g('max_cost'), COST_EDGES)}",
    ]


def usable(rows) -> list[dict]:
    """Labelled rows with a valid ts, sorted by (ts, id). A bad row is skipped: a row is used only when its ts is a
    finite float and its indicators can be made. Each later step reads only rows that passed here."""
    keyed = []
    for r in rows if isinstance(rows, list) else []:
        try:
            if not isinstance(r, dict) or r.get("outcome") not in jr.OUTCOME_VALUES:
                continue
            ts = _num(r.get("ts"))
            if ts is None:
                continue
            features(r)
            keyed.append((ts, str(r.get("id")), r))
        except Exception:  # noqa: BLE001 — a value of a type that no rule expects: the row is not used
            continue
    keyed.sort(key=lambda k: (k[0], k[1]))
    return [k[2] for k in keyed]


def _sigmoid(z: float) -> float:
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    e = math.exp(z)
    return e / (1.0 + e)


def _clip(p: float) -> float:
    return min(1.0 - EPS, max(EPS, p))


def _solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Gaussian elimination with partial pivoting. None for a singular matrix."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-12:
            return None
        m[c], m[p] = m[p], m[c]
        for r in range(c + 1, n):
            f = m[r][c] / m[c][c]
            if f:
                for k in range(c, n + 1):
                    m[r][k] -= f * m[c][k]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (m[r][n] - sum(m[r][k] * x[k] for k in range(r + 1, n))) / m[r][r]
    return x


def _loss(w: list[float], xs: list[list[int]], ys: list[int], pen: list[float]) -> float:
    s = 0.0
    for x, y in zip(xs, ys):
        p = _clip(_sigmoid(w[0] + sum(w[j] for j in x)))
        s -= math.log(p) if y else math.log(1 - p)
    return s + 0.5 * sum(pen[j] * w[j] * w[j] for j in range(len(w)))


def fit_logreg(xs: list[list[int]], ys: list[int], d: int) -> list[float]:
    """Weights (index 0 = intercept) for sparse 0/1 rows (each row: the indexes 1..d-1 that are 1)."""
    pen = [L2 * INTERCEPT_L2] + [L2] * (d - 1)
    w = [0.0] * d
    cur = _loss(w, xs, ys, pen)
    for _ in range(NEWTON_STEPS):
        grad = [pen[j] * w[j] for j in range(d)]
        hess = [[0.0] * d for _ in range(d)]
        for j in range(d):
            hess[j][j] = pen[j]
        for x, y in zip(xs, ys):
            idx = [0] + x
            p = _sigmoid(w[0] + sum(w[j] for j in x))
            r, h = p - y, p * (1 - p)
            for a in idx:
                grad[a] += r
                ha = hess[a]
                for b in idx:
                    ha[b] += h
        step = _solve(hess, grad)
        if step is None:
            break
        t = 1.0
        for _half in range(20):
            nw = [w[j] - t * step[j] for j in range(d)]
            nl = _loss(nw, xs, ys, pen)
            if nl <= cur:
                break
            t /= 2
        else:
            break
        w, cur = nw, nl
    return w


def _scores(ps: list[float], ys: list[int]) -> dict:
    n = len(ys)
    if not n:
        return {"brier": None, "log_loss": None}
    brier = sum((p - y) ** 2 for p, y in zip(ps, ys)) / n
    ll = -sum(math.log(_clip(p)) if y else math.log(1 - _clip(p)) for p, y in zip(ps, ys)) / n
    return {"brier": round(brier, ROUND), "log_loss": round(ll, ROUND)}


def _bins(ps: list[float], ys: list[int], ids: list[str]) -> list[dict]:
    """BINS groups of equal count by predicted value (ties by id): mean prediction, real share, n."""
    order = sorted(range(len(ps)), key=lambda i: (ps[i], ids[i]))
    out = []
    for b in range(BINS):
        part = order[b * len(order) // BINS:(b + 1) * len(order) // BINS]
        if not part:
            out.append({"bin": b + 1, "n": 0, "pred": None, "real": None, "lo": None, "hi": None})
            continue
        out.append({"bin": b + 1, "n": len(part), "pred": round(sum(ps[i] for i in part) / len(part), 4),
                    "real": round(sum(ys[i] for i in part) / len(part), 4),
                    "lo": round(ps[part[0]], 4), "hi": round(ps[part[-1]], 4)})
    return out


def _boot_share(pm: list[float], pb: list[float], ys: list[int]) -> float:
    """Share of paired bootstrap samples where the mean Brier of the model is lower than that of baseline B."""
    n = len(ys)
    diff = [(a - y) ** 2 - (b - y) ** 2 for a, b, y in zip(pm, pb, ys)]
    rng = random.Random(SEED)
    wins = 0
    for _ in range(BOOT_N):
        if sum(diff[rng.randrange(n)] for _i in range(n)) < 0:
            wins += 1
    return wins / BOOT_N


def predict(model: dict, row: dict) -> float | None:
    """Predicted success of a row with the weights of a model file. None for a bad model. Never raises."""
    try:
        w = model["weights"]
        z = float(model["intercept"]) + sum(float(w[f]) for f in features(row) if f in w)
        return _sigmoid(z)
    except Exception:  # noqa: BLE001
        return None


def _fit_part(train: list[dict], test: list[dict], y_tr: list[int], groups: tuple | None):
    """One model on the train part with the indicators of ``groups``: (names, weights, test predictions)."""
    names = sorted({f for r in train for f in features(r, groups)})
    index = {f: i + 1 for i, f in enumerate(names)}
    enc = lambda r: sorted(index[f] for f in features(r, groups) if f in index)   # noqa: E731
    w = fit_logreg([enc(r) for r in train], y_tr, len(names) + 1)
    return names, w, [_sigmoid(w[0] + sum(w[j] for j in enc(r))) for r in test]


def _split(lab: list[dict]):
    """(status, train, test, y_train, y_test). ``too_few``: below MIN_TRAIN or MIN_TEST rows. ``one_class``: the train
    part has only success or only not-success; a logistic model of it has no meaning (a larger model then gets a lower
    Brier score only because it moves faster to the one class)."""
    n_train = int(len(lab) * TRAIN_SHARE)
    train, test = lab[:n_train], lab[n_train:]
    y_tr = [1 if r["outcome"] == "success" else 0 for r in train]
    y_te = [1 if r["outcome"] == "success" else 0 for r in test]
    if len(train) < MIN_TRAIN or len(test) < MIN_TEST:
        return "too_few", train, test, y_tr, y_te
    return ("ok" if 0 < sum(y_tr) < len(y_tr) else "one_class"), train, test, y_tr, y_te


def brief_adds(lab: list[dict]) -> dict:
    """Does the brief size add information to the unit? ``lab``: usable rows in time order. Two models on the same
    time split: unit, and unit with the brief groups. ``brief_adds`` is "yes" only with the bootstrap rule, else
    "not_established"."""
    status, train, test, y_tr, y_te = _split(lab)
    res: dict = {"n": len(lab), "n_train": len(train), "n_test": len(test)}
    if status != "ok":
        res.update(status=status, brief_adds="not_established", unit={}, unit_brief={}, delta_brier=None, boot_better=None)
        return res
    p_u = _fit_part(train, test, y_tr, UNIT_GROUPS)[2]
    p_ub = _fit_part(train, test, y_tr, UNIT_GROUPS + BRIEF_GROUPS)[2]
    bu = sum((p - y) ** 2 for p, y in zip(p_u, y_te)) / len(y_te)
    bub = sum((p - y) ** 2 for p, y in zip(p_ub, y_te)) / len(y_te)
    boot = _boot_share(p_ub, p_u, y_te)
    res.update(status="ok", unit=_scores(p_u, y_te), unit_brief=_scores(p_ub, y_te), delta_brier=round(bub - bu, ROUND),
               boot_better=round(boot, 4), brief_adds="yes" if bub < bu and boot >= BOOT_SHARE else "not_established")
    return res


def fit(rows) -> dict:
    """The time split test and the model. Pure: no file, no clock."""
    lab = usable(rows)[-MAX_ROWS:]
    status, train, test, y_tr, y_te = _split(lab)
    res: dict = {"schema": SCHEMA, "max_rows": MAX_ROWS, "n_rows": len(rows) if isinstance(rows, list) else 0, "n": len(lab),
                 "n_train": len(train), "n_test": len(test), "train_share": TRAIN_SHARE, "l2": L2, "newton_steps": NEWTON_STEPS, "seed": SEED,
                 "boot_n": BOOT_N, "boot_share_min": BOOT_SHARE, "feature_groups": list(FEATURE_GROUPS),
                 "unit_groups": list(UNIT_GROUPS), "brief_groups": list(BRIEF_GROUPS),
                 "ablation": brief_adds(lab),
                 "ablation_worker": brief_adds([r for r in lab if jr._key(r.get("agent")) == "worker"])}
    if status != "ok":
        res.update(status=status, verdict="not better", features=[], weights={}, intercept=None,
                   train_ts_max=None, test={}, bins=[], delta_brier=None, delta_brier_pct=None, boot_better=None)
        return res
    names, w, p_m = _fit_part(train, test, y_tr, None)
    a = sum(y_tr) / len(y_tr)
    by_agent: dict[str, list[int]] = {}
    for r, y in zip(train, y_tr):
        by_agent.setdefault(jr._key(r.get("agent")), []).append(y)
    share_b = {k: sum(v) / len(v) for k, v in by_agent.items()}
    p_b = [share_b.get(jr._key(r.get("agent")), a) for r in test]
    sc = {"model": _scores(p_m, y_te), "baseline_a": _scores([a] * len(y_te), y_te), "baseline_b": _scores(p_b, y_te),
          "success_share": round(sum(y_te) / len(y_te), ROUND)}
    # the verdict uses the unrounded means
    bm = sum((p - y) ** 2 for p, y in zip(p_m, y_te)) / len(y_te)
    bb = sum((p - y) ** 2 for p, y in zip(p_b, y_te)) / len(y_te)
    boot = _boot_share(p_m, p_b, y_te)
    res.update(status="ok", features=names, intercept=round(w[0], ROUND),
               weights={f: round(w[i + 1], ROUND) for i, f in enumerate(names)},
               train_ts_max=train[-1]["ts"], test_ts_min=test[0]["ts"], train_success_share=round(a, ROUND),
               baseline_b_shares={k: round(v, ROUND) for k, v in sorted(share_b.items())}, test=sc,
               bins=_bins(p_m, y_te, [str(r.get("id")) for r in test]),
               delta_brier=round(bm - bb, ROUND), delta_brier_pct=round(100 * (bm - bb) / bb, 2) if bb else None,
               boot_better=round(boot, 4), verdict="better" if bm < bb and boot >= BOOT_SHARE else "not better")
    return res


def write_model(res: dict, path: Path | None = None, now: float | None = None) -> Path:
    """Write the model file atomically, mode 0600."""
    path = model_path() if path is None else path
    out = dict(res, fit_time=int(time.time() if now is None else now))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".brief_value.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(out, sort_keys=True, indent=1) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def read_model(path: Path | None = None) -> dict | None:
    try:
        m = json.loads((model_path() if path is None else path).read_text(errors="replace"))
        return m if isinstance(m, dict) else None
    except (OSError, ValueError):
        return None


def _fmt(v, spec: str = ".4f") -> str:
    """A number in the format ``spec``; "-" for a value that is not a finite number (a baseline with Brier 0 gives
    no percentage). A model file with a missing part still raises in the report; ``main`` gives code 1 for it."""
    v = _num(v)
    return "-" if v is None else format(v, spec)


def verdict_line(m: dict) -> str:
    """One line: the model against baseline B on the test part."""
    t = m.get("test")
    if m.get("status") != "ok" or not isinstance(t, dict) or not t:
        return f"verdict: not better (status {m.get('status')}: n_train {m.get('n_train')}, n_test {m.get('n_test')})"
    verdict = "better" if m.get("verdict") == "better" else "not better"
    return (f"verdict: {verdict} than baseline B on the test part: Brier {_fmt(t['model']['brier'])} against "
            f"{_fmt(t['baseline_b']['brier'])} (delta {_fmt(m.get('delta_brier'), '+.4f')}, "
            f"{_fmt(m.get('delta_brier_pct'), '+.2f')} %), log loss {_fmt(t['model']['log_loss'])} "
            f"against {_fmt(t['baseline_b']['log_loss'])}, bootstrap share model lower "
            f"{_fmt(m.get('boot_better'), '.3f')} (need {BOOT_SHARE})")


def brief_line(name: str, a) -> str:
    """One line: unit with the brief groups against the unit only, for one part of the rows."""
    if not isinstance(a, dict) or a.get("status") != "ok":
        a = a if isinstance(a, dict) else {}
        return (f"brief adds ({name}): not established (status {a.get('status')}: n_train {a.get('n_train')}, "
                f"n_test {a.get('n_test')})")
    word = "yes" if a.get("brief_adds") == "yes" else "not established"
    return (f"brief adds ({name}): {word}. Unit with brief size: Brier {_fmt(a['unit_brief']['brier'])}; unit only "
            f"{_fmt(a['unit']['brier'])} (delta {_fmt(a.get('delta_brier'), '+.4f')}), bootstrap share lower "
            f"{_fmt(a.get('boot_better'), '.3f')} (need {BOOT_SHARE}), n_test {a.get('n_test')}")


def status_line(m: dict) -> str:
    """One line for the nightly report: status, sizes, the Brier score against baseline B, the verdict and the two
    ``brief adds`` values. Codes and numbers only."""
    word = lambda a: "yes" if isinstance(a, dict) and a.get("brief_adds") == "yes" else "not established"   # noqa: E731
    head = (f"brief value (shadow, no decision uses it): status {jr._key(m.get('status'))}, n {_fmt(m.get('n'), '.0f')} "
            f"(train {_fmt(m.get('n_train'), '.0f')}, test {_fmt(m.get('n_test'), '.0f')})")
    t = m.get("test")
    if m.get("status") != "ok" or not isinstance(t, dict) or not t:
        return head + "; verdict not better"
    verdict = "better" if m.get("verdict") == "better" else "not better"
    return (f"{head}; Brier {_fmt(t['model']['brier'])} against baseline B {_fmt(t['baseline_b']['brier'])}: {verdict}; "
            f"brief adds: all agents {word(m.get('ablation'))}, workers only {word(m.get('ablation_worker'))}")


def format_report(m: dict) -> str:
    f = _fmt
    lines = [f"brief value model (shadow, L0): n {m.get('n')} labelled, train {m.get('n_train')}, test {m.get('n_test')}, "
             f"train ts max {m.get('train_ts_max')}, status {m.get('status')}"]
    t = m.get("test")
    if isinstance(t, dict) and t:
        lines.append(f"{'test part':<12}{'brier':>9}{'logloss':>9}")
        for k, name in (("model", "model"), ("baseline_a", "baseline A"), ("baseline_b", "baseline B")):
            lines.append(f"{name:<12}{f(t[k]['brier']):>9}{f(t[k]['log_loss']):>9}")
        lines.append(f"test success share {f(t.get('success_share'))}")
        lines.append(f"{'bin':<5}{'n':>5}{'pred':>8}{'real':>8}{'lo':>8}{'hi':>8}")
        for b in m.get("bins") or []:
            lines.append(f"{b['bin']:<5}{b['n']:>5}{f(b['pred']):>8}{f(b['real']):>8}{f(b['lo']):>8}{f(b['hi']):>8}")
    lines.append(verdict_line(m))
    lines.append(brief_line("all agents", m.get("ablation")))
    lines.append(brief_line("workers only", m.get("ablation_worker")))
    lines.append("Unit = agent, model tier, thinking. 'not established' means: this test part did not show more "
                 "predictive value from the brief size. It does not show that the brief size has no effect.")
    lines.append("Shadow mode: no decision uses this model. Bins: equal count by predicted value.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="apex-router brief-value", description="Value model for briefs (shadow, report only).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, hlp in (("fit", "fit on the oldest 70 %%, test on the newest 30 %%, write labels/brief_value.json"),
                      ("report", "show labels/brief_value.json")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "fit":
            res = fit(jr._read_jsonl(jr.OUT))
            write_model(res)
            m = read_model() or res
        else:
            m = read_model()
            if m is None:
                print(f"brief-value: no model file; run `apex-router brief-value fit`", file=sys.stderr)
                return 1
    except Exception as e:  # noqa: BLE001 — a bad record or a write error gives an error code, not a traceback
        print(f"brief-value: {a.cmd} failed ({type(e).__name__})", file=sys.stderr)
        return 1
    try:
        print(json.dumps(m, sort_keys=True) if a.json else format_report(m))
    except Exception as e:  # noqa: BLE001 — a hand-edited model file
        print(f"brief-value: bad model file ({type(e).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
