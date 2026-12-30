"""Read-only W11 join. The unit is a request UUID, not a session or child job."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import job_record as jr
from . import pr_outcomes as po

MIN_PER_ARM = 30


def _number(value):
    try:
        n = jr._num(value)
        return n if n is not None and n >= 0 else None
    except (OverflowError, RecursionError):
        return None


def join(sessions: list[Path], outcomes: Path | None = None, scan: dict | None = None) -> dict:
    """Join explicit PR keys to W5 rows. Missing costs and outcomes stay unknown."""
    labels = {}
    for row in jr._read_jsonl(outcomes or po.out_path()):
        value = row.get("merge_ready")
        if type(value) is bool and row.get("state") in po.FINAL_STATES:
            labels[f"{row.get('repo')}#{row.get('pr')}"] = value
    jobs = jr._scan() if scan is None else scan
    requests = {}
    xval = jr.xval_costs({j: item for j, item in jobs.items()
                          if item[0].get("kind") == "xval"
                          and item[0].get("review_backend") in (None, "codex")
                          and not item[0].get("xval_run_id")})
    for path in sessions:
        rows = jr._read_jsonl(path)
        header = next((r for r in rows if r.get("type") == "session"), {})
        session = header.get("id")
        if not isinstance(session, str):
            continue
        for row in rows:
            data = row.get("data")
            if row.get("type") != "custom" or not isinstance(data, dict):
                continue
            if row.get("customType") not in ("apex-w11-arm", "apex-w11-end"):
                continue
            if (data.get("arm") not in ("solo", "spawn") or not isinstance(data.get("request"), str)
                    or not isinstance(data.get("pr_key"), str)):
                continue
            key = data["request"]  # UUID survives a fork or clone; copied entries are the same request.
            complete = row["customType"] == "apex-w11-end"
            previous = requests.get(key)
            newer = previous is None or not previous["complete"] or (
                (_number(data.get("ended")) or _number(data.get("wall_ms")) or 0)
                >= (_number(previous.get("ended")) or _number(previous.get("wall_ms")) or 0))
            if previous is None or (complete and newer):
                requests[key] = {**data, "complete": complete}

    def child_cost(ids):
        pending = list(ids)
        seen = set()
        total = 0.0
        while pending:
            jid = pending.pop()
            if not isinstance(jid, str) or jid in seen:
                continue
            seen.add(jid)
            if jid not in jobs:
                return None
            meta = jobs[jid][0]
            usage = meta.get("usage")
            if meta.get("kind") == "xval":
                if meta.get("review_backend") != "codex" and isinstance(meta.get("xval_run_id"), str):
                    cost = _number(usage.get("cost")) if isinstance(usage, dict) else None
                else:
                    cost = _number((xval or {}).get(jid, {}).get("usd"))
            else:
                cost = _number(usage.get("cost")) if isinstance(usage, dict) else None
            if cost is None or meta.get("ended") is None:
                return None
            total = _number(total + cost)
            if total is None:
                return None
            pending.extend(j for j, (m, _d) in jobs.items() if m.get("parentSession") == f"apexjob-{jid}")
            # pi events hold the actual spawn ids; parentSession is absent in older jobs.
            for event in jr._read_jsonl(jobs[jid][1] / "events.jsonl"):
                message = event.get("message")
                if (event.get("type") == "message_end" and isinstance(message, dict)
                        and message.get("role") == "toolResult" and message.get("toolName") == "agent_spawn"):
                    details = message.get("details")
                    if isinstance(details, dict) and isinstance(details.get("id"), str):
                        pending.append(details["id"])
        return total

    arms = []
    for arm in ("solo", "spawn"):
        rows = [r for r in requests.values() if r["arm"] == arm]
        walls, costs, values = [], [], []
        for row in rows:
            value = labels.get(row["pr_key"])
            if type(value) is bool:
                values.append(value)
            if not row["complete"]:
                continue
            wall = _number(row.get("wall_ms"))
            if wall is not None:
                walls.append(wall / 1000)
            main = _number(row.get("main_cost_usd"))
            children = row.get("children")
            child = child_cost(children) if isinstance(children, list) else None
            cost = _number(main + child) if main is not None and child is not None else None
            if cost is not None:
                costs.append(cost)
        arms.append({"arm": arm, "n": len(rows), "completed": sum(r["complete"] for r in rows),
                     "merge_ready": sum(values), "merge_ready_n": len(values),
                     "merge_ready_unknown": len(rows) - len(values),
                     "wall_n": len(walls), "wall_s_mean": sum(walls) / len(walls) if walls else None,
                     "cost_n": len(costs), "cost_usd_mean": sum(costs) / len(costs) if costs else None,
                     "minimum": MIN_PER_ARM, "need": max(0, MIN_PER_ARM - len(rows))})
    return {"arms": arms, "minimum_met": all(a["need"] == 0 for a in arms)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="apex-router w11")
    parser.add_argument("--sessions", type=Path, required=True, help="pi session directory; scan JSONL files recursively")
    parser.add_argument("--outcomes", type=Path, help="W5 pr_outcomes.jsonl")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = join(sorted(args.sessions.rglob("*.jsonl")), args.outcomes)
    if args.json:
        print(json.dumps(result, allow_nan=False))
    else:
        print("arm | n | merge_ready/known | wall_s_mean | cost_usd_mean | need to 30")
        for a in result["arms"]:
            print(f"{a['arm']} | {a['n']} | {a['merge_ready']}/{a['merge_ready_n']} | "
                  f"{a['wall_s_mean']} | {a['cost_usd_mean']} | {a['need']}")
        print(f"30 per arm minimum met: {result['minimum_met']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
