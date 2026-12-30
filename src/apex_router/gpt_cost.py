"""D19 read-time cost correction for old GPT pi jobs.

Until 2026-12-29 14:45 local (PST, UTC-8) ``~/.pi/agent/models.json`` priced every GPT model at the placeholder
15 / 1.5 / 60 USD per 1M (input / cache read / output). The jobs stored ``usage.cost`` at that price. meta.json
keeps fresh ``input`` and ``output`` but not the cache read tokens, so they come from the stored cost:

    cache_read = (cost - input * 15e-6 - output * 60e-6) / 1.5e-6

The corrected cost uses the D19 estimate price of the model tier. This is a READ-TIME view: meta.json is never
written. Claude jobs, jobs that ended at or after the cutoff and jobs that did not end stay unchanged.
Flags: ``same`` (no change needed), ``d19`` (corrected), ``kept:no_tokens``, ``kept:unknown_tier``,
``kept:negative_cache`` (stored cost kept; the number is not trusted), ``kept:no_meta`` (row without a job).
The TS twin is ``integrations/pi/lib/gptcost.ts``; keep both in step.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

# 2026-12-29 14:45 PST (UTC-8) = 22:45 UTC, in epoch ms.
D19_CUTOFF_MS = 1798584300000
OLD = (15e-6, 1.5e-6, 60e-6)                         # USD per token: input, cache read, output
NEW = {                                              # D19 estimate prices, USD per token
    "sol": (1.25e-6, 0.125e-6, 10e-6),
    "astra": (0.60e-6, 0.06e-6, 4.50e-6),
    "terra": (0.25e-6, 0.025e-6, 2e-6),
    "luna": (0.10e-6, 0.01e-6, 0.50e-6),
}
_TIER = re.compile(r"(?<![a-z])(sol|astra|terra|luna)(?![a-z])")


def _num(v):
    """A finite number; a numeric string counts too (meta.json holds both; xval dcz0 P2)."""
    if isinstance(v, bool):
        return None
    try:
        n = v if isinstance(v, (int, float)) else (float(v) if isinstance(v, str) else None)
    except (ValueError, OverflowError):
        return None
    return n if n is not None and n == n and abs(n) != float("inf") and abs(n) < 1e300 else None


def model_of(meta: dict) -> str | None:
    argv = meta.get("argv")
    if isinstance(argv, list) and "--model" in argv:
        i = argv.index("--model")
        if i + 1 < len(argv):
            return str(argv[i + 1])
    m = meta.get("model")
    return m if isinstance(m, str) else None


def tier_of(model) -> str | None:
    m = _TIER.search(str(model or "").lower())
    return m.group(1) if m else None


def is_gpt(model) -> bool:
    return "gpt" in str(model or "").lower()


def corrected_cost(meta: dict) -> tuple[float | None, str]:
    """(cost, flag) of one job meta (dict with argv/model, ended, usage). Never raises, never writes."""
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    cost = _num(usage.get("cost"))
    model = model_of(meta)
    ended = _num(meta.get("ended"))
    if not is_gpt(model) or ended is None or ended >= D19_CUTOFF_MS:
        return cost, "same"
    tier = tier_of(model)
    if tier is None:
        return cost, "kept:unknown_tier"
    inp, out = _num(usage.get("input")), _num(usage.get("output"))
    if cost is None or inp is None or out is None:
        return cost, "kept:no_tokens"
    if cost == 0 and inp == 0 and out == 0:
        return cost, "same"
    cache = (cost - inp * OLD[0] - out * OLD[2]) / OLD[1]
    if cache < -0.5:                                  # float noise only; a real negative is not a placeholder cost
        return cost, "kept:negative_cache"
    pi, pc, po = NEW[tier]
    return inp * pi + max(cache, 0.0) * pc + out * po, "d19"


def find_meta(job_id, home: Path | None = None) -> dict | None:
    """The meta.json of a job id in pi-jobs, else pi-jobs-archive. None when not found."""
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", job_id):
        return None
    h = home or Path(os.environ.get("APEX_HOME", Path.home() / ".apex-router"))
    for sub in ("pi-jobs", "pi-jobs-archive"):
        try:
            m = json.loads((h / sub / job_id / "meta.json").read_text())
        except (OSError, ValueError):
            continue
        if isinstance(m, dict):
            return m
    return None


def row_cost(row: dict, home: Path | None = None) -> tuple[float | None, str]:
    """Corrected ``cost_usd`` of a stored row (agent_runs / job_record). Only a GPT row whose stored cost is the
    job usage.cost is corrected; an xval or codex row (own cost source) and a row without a job keep the stored value."""
    stored = _num(row.get("cost_usd"))
    if not is_gpt(row.get("model")):
        return stored, "same"
    ts = _num(row.get("ts"))
    if ts is not None and ts >= D19_CUTOFF_MS:
        return stored, "same"
    meta = find_meta(row.get("id"), home)
    if meta is None:
        return stored, "kept:no_meta"
    old = _num((meta.get("usage") or {}).get("cost")) if isinstance(meta.get("usage"), dict) else None
    if stored is None or old is None or abs(stored - old) > 1e-5:
        return stored, "same"
    return corrected_cost(meta)


def report(home: Path | None = None) -> list[dict]:
    """Read-only: old and new cost p50/p75 of DONE jobs per (agent, model). Writes nothing."""
    from .cost_advice import _pct
    h = home or Path(os.environ.get("APEX_HOME", Path.home() / ".apex-router"))
    cells: dict[tuple, dict] = {}
    for sub in ("pi-jobs", "pi-jobs-archive"):
        try:
            names = sorted(os.listdir(h / sub))
        except OSError:
            continue
        for n in names:
            try:
                m = json.loads((h / sub / n / "meta.json").read_text())
            except (OSError, ValueError):
                continue
            if not isinstance(m, dict) or m.get("state") != "done" or not is_gpt(model_of(m)):
                continue
            old = _num((m.get("usage") or {}).get("cost")) if isinstance(m.get("usage"), dict) else None
            new, flag = corrected_cost(m)
            if not old or not new:
                continue
            c = cells.setdefault((str(m.get("agent")), model_of(m)), {"old": [], "new": [], "flags": {}})
            c["old"].append(old)
            c["new"].append(new)
            c["flags"][flag] = c["flags"].get(flag, 0) + 1
    out = []
    for (agent, model), c in sorted(cells.items()):
        o, nw = sorted(c["old"]), sorted(c["new"])
        out.append({"agent": agent, "model": model, "n": len(o), "old_p50": _pct(o, 0.5), "old_p75": _pct(o, 0.75),
                    "new_p50": _pct(nw, 0.5), "new_p75": _pct(nw, 0.75), "flags": c["flags"]})
    return out


def main() -> int:
    print("| agent | model | n | old p50 | new p50 | old p75 | new p75 | flags |")
    print("|---|---|---|---|---|---|---|---|")
    for r in report():
        print(f"| {r['agent']} | {r['model']} | {r['n']} | {r['old_p50']:.3f} | {r['new_p50']:.3f} | "
              f"{r['old_p75']:.3f} | {r['new_p75']:.3f} | {r['flags']} |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
