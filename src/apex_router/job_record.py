"""One record for each pi sub-agent job, and an outcome that no model decides.

Before this module the facts of one job were in separate files with no shared reader: the run row
(``labels/agent_runs.jsonl``), the spawn decision (``meta.json``: route arm, thinking arm, task class), the
outcome label of the judge model (``labels/job_outcomes.jsonl``) and the git history. ``build`` joins them
by job id and writes ``labels/job_record.jsonl``. The file is a VIEW: each build makes it again, so a new
field needs no migration.

Git outcome (no model call): for a job that recorded ``git_head_start`` and ``git_head_end``, the class is
  no_commit    the job made no commit
  not_merged   the commits are not in the main branch (a squash merge is not found: it shows as not_merged)
  reverted     a later commit in the main branch reverts one of the commits
  fixed_later  a later commit in the main branch, 14 days or less after the job, changes a file of the job
               and its subject line starts a fix (fix, revert, hotfix, regression)
  kept         merged, not reverted, no fix after it
A class is final when the job ended more than FOLLOW_DAYS ago; before that, each build computes it again.

Outside sources (design section 10):
  judge:gpt     ``labels/job_outcomes_outside.jsonl`` (same row format as the inside labels) -> ``outcome_out``,
                ``labeler_out``
  outcome:xval  the xval jobs (``kind`` xval) with the ``branch`` of the job, created after the job started ->
                ``xval_first`` (GO or NO-GO of the earliest one with a verdict), ``xval_rounds`` (count). The job
                has a branch only in a worktree: ``git_branch``, else ``apexjob/<last folder of cwd>``.
  xval cost     the proxy telemetry rows of the codex sessions of these xval jobs -> ``xval_requests``,
                ``xval_tokens_in`` (not cached), ``xval_tokens_cached``, ``xval_tokens_out``, ``xval_usd_est``,
                ``xval_price_src``, ``xval_join`` (session or time). Absent when the telemetry cannot be read.
  xval ctx      the ``ctx_arm`` of the xval_router run row (``xval_runs.jsonl``) with the codex session id of each
                joined xval job -> ``xval_ctx_arm``: ctx-full or ctx-lean when all joined jobs have that arm,
                ``mixed`` else. Absent when no joined job has an arm (a run of before the arm).

  outcome:pr    ``labels/pr_outcomes.jsonl`` (``apex-router pr-outcomes collect``, Stash, read-only) -> ``merge_ready``
                (true, false, or null for an open PR) and ``pr_n`` (count of linked PRs). Absent when no PR holds
                a commit of the job. See ``pr_outcomes``.

Search phase (no model call): ``search_turns`` = the count of assistant turns before the first file change of the job
(tool ``write`` or ``edit``, or a bash command that writes a file), from ``events.jsonl``. ``first_change``: the job
made a file change (with no change, ``search_turns`` is the count of all assistant turns). ``search_src``: ``events``,
or ``none`` when the file is missing, bad or above EVENTS_MAX_BYTES (then no ``search_turns``). A job in a final
state is read one time: the next build takes the fields from the old row.

Privacy: a row holds ids, enums, counts and numbers. No brief, answer, path, commit subject or file name.
The folder of a job is stored as a short hash (``cwd_key``), for grouping only.

Usage:  apex-router job-record build  [--json]
        apex-router job-record report [--by route_arm|think_arm|turn_arm|tool_arm|notes_arm|model|agent|xclass|end|git|pred_test_oracle|pred_xclass]
                                       [--since DAYS] [--json]
        apex-router job-record units  [--since DAYS] [--min-n N] [--all] [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOME = Path(os.environ.get("APEX_HOME", Path.home() / ".apex-router"))
JOB_DIRS = (HOME / "pi-jobs", HOME / "pi-jobs-archive")
LABELS = HOME / "labels"
RUNS = LABELS / "agent_runs.jsonl"
OUTCOMES = LABELS / "job_outcomes.jsonl"
OUTSIDE = LABELS / "job_outcomes_outside.jsonl"   # judge:gpt (a judge of another model family), same row format
OUT = LABELS / "job_record.jsonl"
XVAL_RUNS = HOME / "xval_runs.jsonl"              # xval_router run log: session_id -> ctx_arm
XVAL_RUNS_MAX_BYTES = 200 * 1024 * 1024
CTX_ARMS = ("ctx-full", "ctx-lean")
# A replay job runs a finished brief again under another arm (RSI core, design sections 12 and 14). It is a copy of a
# task, so it is no evidence for a lever of the live traffic: its row goes to this second file, not to OUT. Each reader
# of OUT (rsi status, route-bandit, brief-value, the reports) is then free of replay rows with no filter of its own.
REPLAY_OUT = LABELS / "job_record_replay.jsonl"
REPLAY_CWD_RE = re.compile(r"/pi-jobs-wt/(?:replay-[A-Za-z0-9._-]+|pair-[0-9]+-[ab])(?:/|\Z)")

SCHEMA = 1
FOLLOW_DAYS = 14
GIT_TIMEOUT_S = 5
MAX_JOB_COMMITS = 30
MAX_FOLLOW_COMMITS = 200
MAX_GIT_JOBS = 400                 # one build examines at most this many jobs in git (newest first)
FIX_RE = re.compile(r"^\s*(?:fix|bugfix|hotfix|revert)\b|\bregression\b|^\s*Revert \"", re.I)
REVERTS_RE = re.compile(r"This reverts commit ([0-9a-f]{7,40})")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
GIT_CLASSES = ("no_commit", "not_merged", "reverted", "fixed_later", "kept")
BY = ("route_arm", "think_arm", "turn_arm", "tool_arm", "notes_arm", "model", "agent", "xclass", "end", "git", "pred_test_oracle", "pred_xclass")
# The experiment arms. The spawn picks them with no look at the model, so one arm holds GPT and Claude workers.
# A report by one of these fields has one group for each worker family (the family of the job model, at report time).
FAMILY_BY = ("think_arm", "turn_arm", "tool_arm", "notes_arm")

# The family of a model id: the word as its own token (no letter and no digit before or after it).
_FAMILY_RES = (("claude", re.compile(r"(?<![a-z0-9])claude(?![a-z0-9])")), ("gpt", re.compile(r"(?<![a-z0-9])gpt(?![a-z0-9])")))


def family(name) -> str | None:
    """The model family that a model name carries as its own token (`claude`, `gpt`), or None. A name with
    both, or with none, has no known family."""
    if not isinstance(name, str):
        return None
    hit = [f for f, rx in _FAMILY_RES if rx.search(name.lower())]
    return hit[0] if len(hit) == 1 else None


def worker_family(row) -> str | None:
    """The family of the model that the job really used (``model`` of the row), not of the parent. None if not known."""
    return family(row.get("model")) if isinstance(row, dict) else None

# The no-text rule is ENFORCED, not assumed (xval waf6): a string goes to a row only when it has the form of an
# enum word or an id. A space, a path or a sentence gives None. A model id and a labeler id may have one "/".
TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:()\-]{0,63}$")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9_.:\-]{0,31})?$")
OUTCOME_VALUES = ("success", "partial", "fail")
XVAL_VERDICTS = ("GO", "NO-GO")    # outcome:xval; another verdict (GO-WITH-CHANGES, BLOCKED, none) is no verdict


FILE_NAME_RE = re.compile(r"\.[A-Za-z]{1,5}\Z")      # customer.txt, notes.md: a file name, not an id (gpt-6.1-sol passes)


def _token(v, pattern: re.Pattern = TOKEN_RE):
    """v when it is an enum word, an id, a number or a bool; else None. The full string must match (a newline at
    the end does not pass), and no part of it may have the form of a file name (xval 9l50)."""
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return v
    if not isinstance(v, str) or not pattern.fullmatch(v):
        return None
    return None if any(FILE_NAME_RE.search(part) for part in v.split("/")) else v


# meta.json fields copied when they pass _token (enums, numbers and ids only)
META_FIELDS = ("route_arm", "route_eligible", "think_arm", "turn_arm", "turn_steer_at", "tool_arm", "parent_model",
               "brief_steps", "brief_chars", "resumes", "resume_cause", "no_resume", "pred_xclass", "pred_test_oracle", "pred_task_type",
               "pred_source", "notes_arm", "notes_n", "notes_stale")


# Port of briefSize (integrations/pi/lib/briefsize.ts). A numbered step is a line that starts with a number and
# "." or ")" (leading spaces and tabs are allowed), followed by a space, a tab or the line end. [0-9] and \Z: the JS
# \d is ASCII only, and the JS $ (no m flag) is the end of the line here.
BRIEF_STEP_RE = re.compile(r"[ \t]*[0-9]+[.)](?:[ \t]|\Z)")
_LINE_RE = re.compile(r"\r?\n")


def brief_size(task) -> dict:
    """{"steps": n, "chars": n} of a task, the same counts as briefSize. chars is the JS string length (UTF-16 code
    units). A bad input gives zero counts. Never raises."""
    try:
        t = task if isinstance(task, str) else ""
        steps = sum(1 for line in _LINE_RE.split(t) if BRIEF_STEP_RE.match(line))
        return {"steps": steps, "chars": len(t.encode("utf-16-le", "surrogatepass")) // 2}
    except Exception:  # noqa: BLE001
        return {"steps": 0, "chars": 0}


def _read_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    try:
        with path.open(errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    rows.append(r)
    except OSError:
        pass
    return rows


def _d19_cost(meta: dict):
    from .gpt_cost import corrected_cost
    return corrected_cost(meta)[0]


def _d19_row_cost(run: dict | None, meta: dict):
    """cost_usd of a job row. With no run row: the corrected job cost. With a run row: its stored cost, corrected
    only when it is the job usage.cost of a GPT job (an xval or codex row keeps its own cost; xval dcz0 P2)."""
    if not run:
        return _num(_d19_cost(meta)) or None
    stored = _num(run.get("cost_usd"))
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    old = _num(usage.get("cost"))
    from .gpt_cost import is_gpt, model_of
    if stored is None or old is None or abs(stored - old) > 1e-5 or not is_gpt(run.get("model") or model_of(meta)):
        return stored
    return _num(_d19_cost(meta))


def _num(v):
    """meta.json holds numbers as numbers or as strings. None for a value that is not a finite number that float
    arithmetic can use (inf, nan, a JSON integer such as 10**400): such a value cannot be compared or summed."""
    if isinstance(v, bool):
        return None
    try:
        n = v if isinstance(v, (int, float)) else (float(v) if v is not None else None)
        return n if n is not None and math.isfinite(n) and abs(n) < 1e300 else None
    except (TypeError, ValueError, OverflowError):
        return None


# `<judge model>/guide-vN[/variant]`: the only form of a labeler that the outside label join keeps
LABELER_OUT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,79}/guide-v[0-9]{1,3}(?:/[a-z]{1,12})?")   # use fullmatch: `$` lets a line end pass


def end_class(meta: dict) -> str:
    """Why the job ended, as an enum. The reason text is read here and never stored."""
    state = str(meta.get("state") or "")
    reason = str(meta.get("reason") or "")
    if state == "done":
        return "capped" if (meta.get("capped") or meta.get("soft_cap_at") is not None) else "ok"
    if state == "killed(cost)":
        return "cost_kill"
    if state == "timed_out(idle)":
        return "idle"
    if state == "timed_out(wall)":
        return "wall"
    if state == "killed":
        return "cancelled"
    if state == "failed":
        if re.search(r"auth|API key|401|403", reason, re.I):
            return "auth"
        if re.search(r"\b429\b|rate.?limit|overloaded", reason, re.I):
            return "rate_limit"
        if re.search(r"\b50[0-9]\b|upstream|unreachable|ECONN|connection", reason, re.I):
            return "upstream"
        return "failed"
    return "open"


def _argv_opt(argv: list, name: str):
    for i, a in enumerate(argv[:-1]):
        if a == name:
            return str(argv[i + 1])
    return None


# ---- git outcome ---------------------------------------------------------------------------------------

def _git(root: str, *args: str) -> tuple[int, str]:
    try:
        p = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_S,
                           stdin=subprocess.DEVNULL, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"})
        return p.returncode, p.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _main_ref(root: str) -> str | None:
    rc, out = _git(root, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    cands = [out.strip()] if rc == 0 and out.strip() else []
    cands += ["main", "master", "origin/main", "origin/master"]
    for c in cands:
        if _git(root, "rev-parse", "-q", "--verify", f"{c}^{{commit}}")[0] == 0:
            return c
    return None


def git_outcome(meta: dict, now: float | None = None) -> dict | None:
    """The git outcome of one job, or None when the job has no git fields or the repo is gone."""
    start, end = str(meta.get("git_head_start") or ""), str(meta.get("git_head_end") or "")
    if not SHA_RE.match(start) or not SHA_RE.match(end):
        return None
    # cwd first; git_dir (the common git dir of the repo) when the worktree folder is gone
    root = next((r for r in (meta.get("cwd"), meta.get("git_dir")) if isinstance(r, str) and os.path.isabs(r) and os.path.isdir(r)), None)
    if root is None or _git(root, "rev-parse", "-q", "--verify", f"{end}^{{commit}}")[0] != 0:
        return None
    now = time.time() if now is None else now
    ended = (_num(meta.get("ended")) or 0) / 1000
    final = bool(ended) and now - ended > FOLLOW_DAYS * 86400
    out = {"commits": 0, "class": "no_commit", "merged": False, "reverted": False, "fixes_after": 0, "final": final}
    if start == end:
        return out
    rc, revs = _git(root, "rev-list", f"--max-count={MAX_JOB_COMMITS}", f"{start}..{end}")
    commits = [c for c in revs.split() if SHA_RE.match(c)] if rc == 0 else []
    if not commits:
        return out
    out["commits"] = len(commits)
    main = _main_ref(root)
    if main is None or _git(root, "merge-base", "--is-ancestor", end, main)[0] != 0:
        out["class"] = "not_merged"
        return out
    out["merged"] = True
    rc, names = _git(root, "diff", "--name-only", "-z", start, end)
    files = {n for n in names.split("\0") if n} if rc == 0 else set()
    until = f"--until={int(ended + FOLLOW_DAYS * 86400)}" if ended else "--until=now"
    # later commits of the main branch that are not commits of the job
    rc, log = _git(root, "log", f"--max-count={MAX_FOLLOW_COMMITS}", until, "--format=%x01%H%x02%s%x02%b%x03", "--name-only",
                   f"{end}..{main}")
    own = set(commits)
    for block in log.split("\x01")[1:] if rc == 0 else []:
        head, _, tail = block.partition("\x03")
        parts = head.split("\x02")
        if len(parts) < 3 or parts[0] in own:
            continue
        subject, body = parts[1], parts[2]
        if any(any(c.startswith(m) or m.startswith(c) for c in own) for m in REVERTS_RE.findall(body)):
            out["reverted"] = True
            continue
        touched = {n for n in tail.split("\n") if n.strip()}
        if FIX_RE.search(subject) and files & touched:
            out["fixes_after"] += 1
    out["class"] = "reverted" if out["reverted"] else ("fixed_later" if out["fixes_after"] else "kept")
    return out


# ---- build ---------------------------------------------------------------------------------------------

def is_replay(meta: dict) -> bool:
    """True for a job that ran in a replay clone: a folder `replay-<name>` (or `pair-<n>-<a|b>`, the pilot of
    2026-12-22) below `pi-jobs-wt`. A bad value is not a replay."""
    cwd = meta.get("cwd") if isinstance(meta, dict) else None
    return isinstance(cwd, str) and REPLAY_CWD_RE.search(cwd) is not None


def _write_rows(rows: list[dict], path: Path) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            for r in rows:
                f.write(json.dumps(r, sort_keys=True) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _metas() -> dict[str, dict]:
    return {k: m for k, (m, _d) in _scan().items()}


def _scan() -> dict[str, tuple[dict, Path]]:
    """id -> (meta, job folder)."""
    out: dict[str, tuple[dict, Path]] = {}
    for base in JOB_DIRS:
        try:
            dirs = [d for d in base.iterdir() if d.is_dir()]
        except OSError:
            continue
        for d in dirs:
            try:
                m = json.loads((d / "meta.json").read_text(errors="replace"))
            except (OSError, ValueError):
                continue
            if isinstance(m, dict):
                out.setdefault(str(m.get("id") or d.name), (m, d))
    return out


# ---- outcome:xval ---------------------------------------------------------------------------------------

def job_branch(meta: dict) -> str | None:
    """The branch of a worker job that ran in a worktree: ``git_branch``, else ``apexjob/<last folder of cwd>``.
    None for a job outside a worktree (a shared branch such as main must not join)."""
    cwd = meta.get("cwd")
    if not isinstance(cwd, str) or "/pi-jobs-wt/" not in cwd:
        return None
    b = meta.get("git_branch")
    if isinstance(b, str) and b.strip():
        return b.strip()
    name = os.path.basename(cwd.rstrip("/"))
    return f"apexjob/{name}" if name else None


class XvalIndex:
    """The xval jobs by branch. Reads a result.md only when a worker job joins it, and one time only."""

    def __init__(self, scan: dict[str, tuple[dict, Path]]):
        self.by_branch: dict[str, list[tuple[float, str, Path]]] = {}
        self._verdicts: dict[str, str | None] = {}
        self.reads = 0
        for xid, (m, d) in scan.items():
            b, created = m.get("branch"), _num(m.get("created"))   # a time that is not finite cannot be compared (xval n8sb)
            if m.get("kind") != "xval" or not isinstance(b, str) or not b.strip() or created is None:
                continue
            self.by_branch.setdefault(b.strip(), []).append((created, xid, d))
        for xs in self.by_branch.values():
            xs.sort(key=lambda x: (x[0], x[1]))

    def verdict(self, xid: str, d: Path) -> str | None:
        if xid not in self._verdicts:
            v = None
            try:
                from .agent_runs import _verdict
                self.reads += 1
                v = _verdict((d / "result.md").read_text(errors="replace"))
            except Exception:  # noqa: BLE001 — a missing or bad result.md is no verdict
                v = None
            self._verdicts[xid] = v if v in XVAL_VERDICTS else None
        return self._verdicts[xid]

    def join(self, meta: dict) -> dict | None:
        """{"first": verdict or None, "rounds": n, "last": verdict or None, "go_round": k or None} for the xval jobs of
        the branch of the job that were created after the job started. ``last``: the last GO or NO-GO in time order.
        ``go_round``: the 1-based position of the first GO among the rounds (a round with no verdict counts).
        None when the job has no branch, no start time or no such xval job."""
        b, started = job_branch(meta), _num(meta.get("started"))
        if b is None or started is None:
            return None
        xs = [x for x in self.by_branch.get(b, ()) if x[0] > started]
        if not xs:
            return None
        vs = [self.verdict(xid, d) for _c, xid, d in xs]
        hits = [v for v in vs if v]
        go = next((i + 1 for i, v in enumerate(vs) if v == "GO"), None)
        return {"first": hits[0] if hits else None, "rounds": len(xs), "last": hits[-1] if hits else None, "go_round": go,
                "ids": [xid for _c, xid, _d in xs]}


# ---- xval cost: the proxy telemetry rows of the codex session of an xval job -----------------------------
#
# An xval job runs `codex`; its meta.json has usage.cost 0. The proxy writes one telemetry row for each request
# (client "codex", session_id = the codex session id). The job prints the codex session id in stderr.log
# ("session id: <uuid>"). Join: session id first; with no session id, the codex sessions that started in the
# time window of the job (xval_join "time"). For client codex, tokens_in holds the cached tokens too:
# not cached = tokens_in - cache_read_tokens. Price: ~/.pi/agent/models.json (USD for each 1 M tokens); a model
# with no entry uses the entry of XVAL_PRICE_AS (xval_price_src "as:<model>"). Numbers and ids only.

PRICE_TABLE = Path.home() / ".pi" / "agent" / "models.json"
XVAL_PRICE_AS = "it-entra-gpt-6.1-sol"
TELEMETRY_MAX_BYTES = 500 * 1024 * 1024      # a telemetry file above this is not read
STDERR_HEAD = 16384                           # the codex header is at the start of stderr.log
TIME_SLACK_S = 2.0
TOKENS_MAX = 10 ** 10                        # tokens of one request above this are not a count (xval jrgl P2)
PRICE_MAX = 10 ** 4                          # USD for each 1 M tokens above this is not a price


def _count_tok(v) -> float:
    """A token count of one telemetry row: a number from 0 to TOKENS_MAX, else 0."""
    n = _num(v)
    return n if n is not None and 0 <= n <= TOKENS_MAX else 0


def _price(v) -> float | None:
    """A price of the table: a number from 0 to PRICE_MAX, else None (a negative price gave a negative cost)."""
    n = _num(v)
    return n if n is not None and 0 <= n <= PRICE_MAX else None
SESSION_LINE_RE = re.compile(r"^session id: ([0-9A-Za-z][0-9A-Za-z-]{7,63})[ \t\r]*$", re.M)
CODEX_ROW_RE = re.compile(r'"client"\s*:\s*"codex"')


def xval_session(d: Path) -> str | None:
    """The codex session id in the head of stderr.log of an xval job, or None."""
    try:
        with (d / "stderr.log").open(errors="replace") as f:
            m = SESSION_LINE_RE.search(f.read(STDERR_HEAD))
    except OSError:
        return None
    return m.group(1) if m else None


def _telemetry_files() -> list[Path]:
    from .telemetry_path import telemetry_files, telemetry_path
    return telemetry_files(telemetry_path(), None)


def codex_usage(since_s: float) -> dict[str, dict] | None:
    """session id -> {n, in (not cached), cached, out, first (ts), model} of the codex rows at or after since_s.
    Each file is read one time, by line. A rotated file older than since_s and a file above TELEMETRY_MAX_BYTES
    are not read. None when no telemetry file could be read."""
    out: dict[str, dict] = {}
    seen: set = set()
    ok = False
    for p in _telemetry_files():
        try:
            st = p.stat()
            if (st.st_dev, st.st_ino) in seen or st.st_size > TELEMETRY_MAX_BYTES or st.st_mtime < since_s:
                continue
            seen.add((st.st_dev, st.st_ino))
            with p.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not CODEX_ROW_RE.search(line):
                        continue
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(r, dict) or r.get("client") != "codex" or r.get("ev") == "hb":
                        continue
                    sid, ts = _token(r.get("session_id"), ID_RE), _num(r.get("ts"))
                    if not isinstance(sid, str) or ts is None or ts < since_s:
                        continue
                    tin, cached, tout = (_count_tok(r.get(k)) for k in ("tokens_in", "cache_read_tokens", "tokens_out"))
                    cached = min(cached, tin)
                    s = out.setdefault(sid, {"n": 0, "in": 0, "cached": 0, "out": 0, "first": ts, "model": None})
                    s["n"] += 1
                    s["in"] += tin - cached
                    s["cached"] += cached
                    s["out"] += tout
                    s["first"] = min(s["first"], ts)
                    s["model"] = s["model"] or _token(r.get("model_requested") or r.get("model_resolved"), ID_RE)
            ok = True
        except OSError:
            continue
    return out if ok else None


def load_prices(path: Path | None = None) -> dict[str, dict]:
    """model id -> {input, output, cacheRead} (USD for each 1 M tokens). A bad file gives {}."""
    try:
        data = json.loads(Path(path or PRICE_TABLE).read_text())
        prices = {}
        for prov in (data.get("providers") or {}).values():
            for m in (prov.get("models") or []) if isinstance(prov, dict) else []:
                c = m.get("cost") if isinstance(m, dict) else None
                if isinstance(c, dict) and isinstance(m.get("id"), str):
                    prices.setdefault(m["id"], c)
        return prices
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def price_usd(model, n_in: float, cached: float, out: float, prices: dict) -> tuple[float | None, str | None]:
    """(USD, source). source: "table", "as:<XVAL_PRICE_AS>", or None when no price is known."""
    src, c = "table", prices.get(model) if isinstance(model, str) else None
    if c is None:
        src, c = f"as:{XVAL_PRICE_AS}", prices.get(XVAL_PRICE_AS)
    if not isinstance(c, dict):
        return None, None
    pin, pout = _price(c.get("input")), _price(c.get("output"))
    pcr = _price(c.get("cacheRead")) if c.get("cacheRead") is not None else pin
    if pin is None or pout is None or pcr is None:      # a bad price gives no cost, not a wrong cost
        return None, None
    return (n_in * pin + cached * pcr + out * pout) / 1e6, src


def xval_costs(jobs: dict[str, tuple[dict, Path]], prices_path: Path | None = None) -> dict[str, dict] | None:
    """xval id -> {n, in, cached, out, usd, src, join} for each xval job of ``jobs`` with 1 or more telemetry rows.
    None when no telemetry file could be read."""
    starts = {x: _num(m.get("started")) or _num(m.get("created")) for x, (m, _d) in jobs.items()}
    starts = {x: s for x, s in starts.items() if s is not None}
    if not starts:
        return {}
    sids = {x: xval_session(jobs[x][1]) for x in starts}
    usage = codex_usage(min(starts.values()) / 1000 - 3600)
    if usage is None:
        return None
    prices = load_prices(prices_path) if usage else {}
    claimed = {s for s in sids.values() if s}

    def window(x):
        lo = starts[x] / 1000 - TIME_SLACK_S
        hi = (_num(jobs[x][0].get("ended")) or _num(jobs[x][0].get("last_event")) or starts[x]) / 1000 + TIME_SLACK_S
        return lo, hi
    # A codex session with no job by id, whose start is in the time window of 2 or more jobs with no session id,
    # goes to no job (xval jrgl P2: the first job took the cost of the two).
    timed = [x for x in starts if not sids[x]]
    hits: dict[str, list[str]] = {}
    for x in timed:
        lo, hi = window(x)
        for s, u in usage.items():
            if s not in claimed and lo <= u["first"] <= hi:
                hits.setdefault(s, []).append(x)
    out: dict[str, dict] = {}
    for x in sorted(starts, key=lambda k: (starts[k], k)):
        if sids[x]:
            got, join = [usage[sids[x]]] if sids[x] in usage else [], "session"
        else:          # no session id in the job files: the codex sessions that started in the time window of this job only
            got, join = [usage[s] for s, xs in hits.items() if xs == [x]], "time"
        if not got:
            continue
        n_in, cached, tout = (sum(u[k] for u in got) for k in ("in", "cached", "out"))
        usd, src = None, None
        for u in got:
            p, s = price_usd(u["model"], u["in"], u["cached"], u["out"], prices)
            if p is None:
                usd, src = None, None
                break
            usd, src = (usd or 0) + p, s if src in (None, s) else "mixed"
        out[x] = {"n": sum(u["n"] for u in got), "in": n_in, "cached": cached, "out": tout, "usd": usd, "src": src, "join": join}
    return out


def xval_cost_fields(ids, costs: dict[str, dict] | None) -> dict:
    """The xval_* cost fields of a worker row: the sum over its joined xval jobs that have telemetry rows.
    {} when there is no telemetry or no joined xval job with rows."""
    got = [costs[x] for x in ids or () if costs and x in costs]
    if not got:
        return {}
    usds = [c["usd"] for c in got]
    srcs = {c["src"] for c in got}
    joins = {c["join"] for c in got}
    return {"xval_requests": sum(c["n"] for c in got), "xval_tokens_in": sum(c["in"] for c in got),
            "xval_tokens_cached": sum(c["cached"] for c in got), "xval_tokens_out": sum(c["out"] for c in got),
            "xval_usd_est": round(sum(usds), 4) if None not in usds else None,
            "xval_price_src": (srcs.pop() if len(srcs) == 1 else "mixed") if None not in usds else None,
            "xval_join": joins.pop() if len(joins) == 1 else "mixed"}


def xval_ctx_arms(jobs: dict[str, tuple[dict, Path]], runs_path: Path | None = None) -> dict[str, str]:
    """xval id -> ctx_arm, joined by the codex session id of the job and the ``session_id`` of the run row.
    A job with no session id, no run row or no valid ctx_arm is absent. Never raises."""
    try:
        sids = {x: xval_session(d) for x, (_m, d) in jobs.items()}
        want = {s for s in sids.values() if s}
        if not want:
            return {}
        p = Path(runs_path or XVAL_RUNS)
        if not p.is_file() or p.stat().st_size > XVAL_RUNS_MAX_BYTES:
            return {}
        arm_of: dict[str, str] = {}
        with p.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"ctx_arm"' not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                # str checks first: a list as session_id made `in want` raise, and all joins were lost (xval 66ai P2)
                if (isinstance(r, dict) and isinstance(r.get("session_id"), str) and isinstance(r.get("ctx_arm"), str)
                        and r["session_id"] in want and r["ctx_arm"] in CTX_ARMS):
                    arm_of[r["session_id"]] = r["ctx_arm"]
        return {x: arm_of[s] for x, s in sids.items() if s in arm_of}
    except Exception:  # noqa: BLE001 — a bad run log gives no field
        return {}


def xval_ctx_field(ids, arms: dict[str, str] | None) -> dict:
    """{"xval_ctx_arm": arm} when every joined xval job has the same arm; "mixed" when they differ or 1 or more
    has no arm; {} when no joined job has an arm."""
    ids = list(ids or ())
    got = [arms[x] for x in ids if arms and x in arms]
    if not got:
        return {}
    return {"xval_ctx_arm": got[0] if len(got) == len(ids) and len(set(got)) == 1 else "mixed"}


# ---- search phase: assistant turns before the first file change ---------------------------------------

EVENTS_MAX_BYTES = 200 * 1024 * 1024      # an events.jsonl above this is not read
_EV_TYPE_RE = re.compile(r'^\{\s*"type"\s*:\s*"(message_end|tool_execution_start)"')
_HEREDOC_BODY_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n(.*?)(?:\n\2[ \t]*(?=\n|$)|\Z)", re.S)
_QUOTED_RE = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
BASH_SCAN_MAX = 200_000                      # characters of one command that the write check reads
# a redirect to a file (not to /dev/null and not to a file descriptor), tee, in-place edit, file copy or move, a patch
_SHELL_WRITE_RE = re.compile(r"(?:^|[^0-9&<>=-])>>?\s*(?!&|/dev/null\b)[^\s|;&<>]"
                             r"|(?:^|[\s;|&(])(?:tee|cp|mv|install|touch|patch|truncate)\s"
                             r"|(?:^|[\s;|&(])(?:sed|perl|ruby)\s+(?:-[A-Za-z]*\s+)*-[A-Za-z]*i"
                             r"|(?:^|[\s;|&(])git\s+(?:apply|am|checkout\s+--|restore)\b")
# a script body (heredoc) that writes a file
# `[^)\n]{0,200}`: a bound, so that a body with many `open(` and no `)` is read in linear time (xval 2dpb P1)
_SCRIPT_WRITE_RE = re.compile(r"\bopen\([^)\n]{0,200},\s*['\"](?:w|a|x|wb|ab|r\+|w\+)['\"]|\.write_(?:text|bytes)\(|\bfs\.writeFileSync\b"
                              r"|\bshutil\.(?:copy|copyfile|copy2|move)\(")


def bash_writes(cmd) -> bool:
    """True when a bash command writes a file (a heuristic: redirect, tee, cp, mv, sed -i, a script that opens a
    file for writing). The bodies of heredocs and quoted strings are not read as shell.
    Known limit: a script in a quoted argument (`python -c "..."`, `bash -c '...'`) is not read. A try to read it
    (xval kd0k P2) gave false results for quoted example text and a slow match (xval 2dpb), so it is not done."""
    if not isinstance(cmd, str):
        return False
    cmd = cmd[:BASH_SCAN_MAX]
    bodies = [m.group(3) for m in _HEREDOC_BODY_RE.finditer(cmd)]
    shell = _QUOTED_RE.sub("S", _HEREDOC_BODY_RE.sub(lambda m: m.group(0).split("\n", 1)[0] + "\n", cmd))
    return bool(_SHELL_WRITE_RE.search(shell) or any(_SCRIPT_WRITE_RE.search(b) for b in bodies))


def _file_change(ev: dict) -> bool:
    name = ev.get("toolName")
    if name in ("write", "edit"):
        return True
    args = ev.get("args")
    return name == "bash" and isinstance(args, dict) and bash_writes(args.get("command"))


def search_phase(path: Path) -> dict:
    """{"search_src": "events", "search_turns": n, "first_change": bool} from one events.jsonl, or
    {"search_src": "none"} when the file is missing, a symlink, above EVENTS_MAX_BYTES or has no assistant turn.
    A bad line is skipped. Never raises."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > EVENTS_MAX_BYTES:
            return {"search_src": "none"}
        turns, seen = 0, False
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                m = _EV_TYPE_RE.match(line)
                if not m:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if m.group(1) == "message_end":
                    msg = ev.get("message")
                    if isinstance(msg, dict) and msg.get("role") == "assistant":
                        turns += 1
                        seen = True
                elif _file_change(ev):
                    # the turn of the first change is not a search turn
                    return {"search_src": "events", "search_turns": max(0, turns - 1), "first_change": True}
        if not seen:
            return {"search_src": "none"}
        return {"search_src": "events", "search_turns": turns, "first_change": False}
    except Exception:  # noqa: BLE001 — a bad events file gives no field, it does not stop the build
        return {"search_src": "none"}


SEARCH_FIELDS = ("search_src", "search_turns", "first_change")


def _search_from_row(prev: dict) -> dict | None:
    """The search fields of an old row, when it was computed for a job in a final state."""
    if prev.get("search_src") not in ("events", "none") or prev.get("end") in (None, "open"):
        return None
    if prev["search_src"] == "none":
        return {"search_src": "none"}
    n, fc = prev.get("search_turns"), prev.get("first_change")
    if not (isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= 10 ** 6 and isinstance(fc, bool)):
        return None
    return {"search_src": "events", "search_turns": n, "first_change": fc}


def record(meta: dict, run: dict | None, label: dict | None, git: dict | None,
           out: dict | None = None, xval: dict | None = None, xcost: dict | None = None,
           search: dict | None = None, pr: dict | None = None) -> dict:
    argv = [str(a) for a in meta.get("argv") or []]
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    started, ended = _num(meta.get("started")), _num(meta.get("ended"))
    cwd = str(meta.get("cwd") or "")
    row = {
        "schema": SCHEMA,
        "id": str(meta.get("id") or ""),
        "ts": ended or started or _num(meta.get("created")),
        "agent": _token(meta.get("agent")),
        "kind": _token(meta.get("kind")),
        "model": _token((run or {}).get("model") or _argv_opt(argv, "--model"), ID_RE),
        "thinking": _token((run or {}).get("thinking") or _argv_opt(argv, "--thinking")),
        "state": _token(meta.get("state")),
        "end": end_class(meta),
        "turns": _num((run or {}).get("turns") if run else usage.get("turns")),
        "tool_calls": _num((run or {}).get("tool_calls")),
        "cost_usd": _d19_row_cost(run, meta),
        "max_cost": _num(meta.get("max_cost")),
        "wall_s": round((ended - started) / 1000, 1) if started and ended else None,
        "xclass_spawn": _token(meta.get("xclass")),
        "worktree": "/pi-jobs-wt/" in cwd,
        "cwd_key": hashlib.sha256(cwd.encode()).hexdigest()[:10] if cwd else None,
        "verdict": _token((run or {}).get("verdict")),
    }
    row["id"] = _token(row["id"]) or ""
    for k in META_FIELDS:
        v = _token(meta.get(k), ID_RE if k == "parent_model" else TOKEN_RE)
        if k in ("notes_n", "notes_stale") and (not isinstance(v, int) or isinstance(v, bool) or v < 0):
            continue
        if v is not None:
            row[k] = v
    # A job before 2026-12-17 has no brief size in meta.json: count it from the task. Numbers only go to the row.
    if isinstance(meta.get("task"), str) and (meta.get("brief_steps") is None or meta.get("brief_chars") is None):
        size = brief_size(meta["task"])
        for k in ("steps", "chars"):
            if meta.get(f"brief_{k}") is None:
                row[f"brief_{k}"] = size[k]
    if label:
        row["outcome"] = label.get("outcome") if label.get("outcome") in OUTCOME_VALUES else None
        for k in ("evidence", "task_type", "difficulty", "xclass", "has_test_oracle"):
            row[k] = _token(label.get(k))
        row["conf"] = _num(label.get("conf"))
        row["labeler"] = _token(label.get("labeler"), ID_RE)
    if out:
        # a labeler that is not `<judge model>/guide-vN[/variant]` is not kept, and its label is not kept (xval n8sb:
        # a token-shaped string such as a branch name passed the token check)
        lab_out = out.get("labeler") if isinstance(out.get("labeler"), str) and LABELER_OUT_RE.fullmatch(out["labeler"]) else None
        row["labeler_out"] = lab_out
        row["outcome_out"] = out.get("outcome") if lab_out and out.get("outcome") in OUTCOME_VALUES else None
    if xval:
        row["xval_first"] = xval.get("first") if xval.get("first") in XVAL_VERDICTS else None
        n = xval.get("rounds")
        row["xval_rounds"] = n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else None
        row["xval_last"] = xval.get("last") if xval.get("last") in XVAL_VERDICTS else None
        g = xval.get("go_round")
        row["xval_go_round"] = g if isinstance(g, int) and not isinstance(g, bool) and 1 <= g <= 10 ** 6 else None
    for k, v in (xcost or {}).items():
        if k in ("xval_price_src", "xval_join"):
            row[k] = _token(v)
        elif k == "xval_ctx_arm":
            row[k] = v if v in (*CTX_ARMS, "mixed") else None
        elif k.startswith("xval_"):
            row[k] = _num(v)
    if search and search.get("search_src") in ("events", "none"):
        row["search_src"] = search["search_src"]
        n, fc = search.get("search_turns"), search.get("first_change")
        if search["search_src"] == "events" and isinstance(n, int) and not isinstance(n, bool) and isinstance(fc, bool):
            row["search_turns"], row["first_change"] = n, fc
    # branch_key: a hash of the job branch (a job in a job worktree only). The chain key of the reward check:
    # two jobs in one worktree folder with two branches are two chains (xval z4r1). No branch name in the record.
    b = job_branch(meta)
    row["branch_key"] = hashlib.sha256(b.encode()).hexdigest()[:10] if b else None
    # git_repo: the job started in a git repo (meta.json has a commit id as git_head_start)
    hs = meta.get("git_head_start")
    row["git_repo"] = isinstance(hs, str) and SHA_RE.fullmatch(hs) is not None
    if git:
        row["git"] = git["class"]
        row["git_commits"] = git["commits"]
        row["git_fixes_after"] = git["fixes_after"]
        row["git_final"] = git["final"]
    if pr:
        mr, n = pr.get("merge_ready"), pr.get("pr_n")
        row["merge_ready"] = mr if mr in (True, False) and isinstance(mr, bool) else None
        row["pr_n"] = n if isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= 10 ** 6 else None
    return row


def build(now: float | None = None) -> dict:
    """Join the sources and write the view. Returns the counts. The rows of replay jobs go to REPLAY_OUT."""
    now = time.time() if now is None else now
    runs = {str(r.get("id")): r for r in _read_jsonl(RUNS)}
    labels = {str(r.get("job")): r for r in _read_jsonl(OUTCOMES)}
    outside = {str(r.get("job")): r for r in _read_jsonl(OUTSIDE)}
    old = {str(r.get("id")): r for r in _read_jsonl(OUT) + _read_jsonl(REPLAY_OUT)}
    try:
        from .pr_outcomes import load_job_values
        prs = load_job_values(LABELS / "pr_outcomes.jsonl")
    except Exception:  # noqa: BLE001 — a bad PR file gives no PR field, it does not stop the build
        prs = {}
    scan = _scan()
    metas = {k: m for k, (m, _d) in scan.items()}
    xvals = XvalIndex(scan)
    rows: list[dict] = []
    replay: list[dict] = []
    jobs: list[tuple] = []
    examined = events_read = 0
    for jid, meta in sorted(metas.items(), key=lambda kv: -(_num(kv[1].get("created")) or 0)):
        if meta.get("kind") != "pi":
            continue
        git = None
        prev = old.get(jid) or {}
        if prev.get("git_final") and prev.get("git") in GIT_CLASSES:      # a final class is not computed again
            git = {"class": prev["git"], "commits": prev.get("git_commits") or 0, "fixes_after": prev.get("git_fixes_after") or 0, "final": True}
        elif meta.get("git_head_start") and examined < MAX_GIT_JOBS:
            examined += 1
            try:
                git = git_outcome(meta, now)
            except Exception:  # noqa: BLE001 — one repo in a bad state must not stop the build
                git = None
        try:
            xv = xvals.join(meta)
        except Exception:  # noqa: BLE001 — a bad xval meta must not stop the build
            xv = None
        search = _search_from_row(prev) if end_class(meta) != "open" else None
        if search is None:
            events_read += 1
            search = search_phase(scan[jid][1] / "events.jsonl")
        jobs.append((jid, meta, git, xv, search))
    # xval cost: one read of the telemetry for the xval jobs that join a worker job
    need = {x for _j, _m, _g, xv, _s in jobs for x in (xv or {}).get("ids") or () if x in scan}
    try:
        costs = xval_costs({x: scan[x] for x in need}) if need else {}
    except Exception:  # noqa: BLE001 — bad telemetry or a bad price table must not stop the build: no cost fields
        costs = None
    ctx = xval_ctx_arms({x: scan[x] for x in need}) if need else {}
    for jid, meta, git, xv, search in jobs:
        xc = {**xval_cost_fields((xv or {}).get("ids"), costs), **xval_ctx_field((xv or {}).get("ids"), ctx)}
        (replay if is_replay(meta) else rows).append(record(meta, runs.get(jid), labels.get(jid), git, outside.get(jid), xv, xc, search, prs.get(jid)))
    LABELS.mkdir(parents=True, exist_ok=True)
    for part, path in ((rows, OUT), (replay, REPLAY_OUT)):
        part.sort(key=lambda r: (r.get("ts") or 0, r["id"]))
        if part or path == OUT or path.exists():       # no empty replay file on a home that never had a replay job
            _write_rows(part, path)
    return {"replay_jobs": len(replay), "jobs": len(rows), "with_label": sum(1 for r in rows if r.get("outcome")), "with_git": sum(1 for r in rows if r.get("git")),
            "git_examined": examined, "with_outside_label": sum(1 for r in rows if r.get("outcome_out")),
            "with_xval": sum(1 for r in rows if r.get("xval_rounds")), "xval_reads": xvals.reads,
            "xval_jobs_joined": len(need), "xval_jobs_with_cost": len(costs) if costs is not None else None,
            "with_xval_cost": sum(1 for r in rows if r.get("xval_requests")), "events_read": events_read,
            "with_xval_ctx": sum(1 for r in rows if r.get("xval_ctx_arm")),
            "with_search": sum(1 for r in rows if r.get("search_turns") is not None),
            "with_merge_ready": sum(1 for r in rows if r.get("merge_ready") in (True, False)), "path": str(OUT)}


# ---- report --------------------------------------------------------------------------------------------

def _median(xs: list[float]) -> float | None:
    xs = sorted(xs)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def report(by: str = "route_arm", since_days: float | None = None, now: float | None = None, rows: list[dict] | None = None) -> dict:
    if by not in BY:
        raise ValueError(f"--by must be one of {', '.join(BY)}")
    now = time.time() if now is None else now
    rows = _read_jsonl(OUT) if rows is None else rows
    if since_days is not None:
        rows = [r for r in rows if _ts_ms(r) / 1000 >= now - since_days * 86400]
    groups: dict[tuple, list[dict]] = {}
    split = by in FAMILY_BY
    for r in rows:
        fam = (worker_family(r) or "-") if split else ""
        groups.setdefault((str(r.get("agent")), str(r.get(by) if r.get(by) is not None else "-"), fam), []).append(r)
    out = []
    for (agent, key, fam), rs in sorted(groups.items()):
        lab = [r for r in rs if r.get("outcome") in ("success", "partial", "fail")]
        git = [r for r in rs if r.get("git") in GIT_CLASSES and r.get("git") != "no_commit"]
        cost = [r["cost_usd"] for r in rs if isinstance(r.get("cost_usd"), (int, float))]
        ok = sum(1 for r in lab if r["outcome"] == "success")
        lab_cost = sum(r["cost_usd"] for r in lab if isinstance(r.get("cost_usd"), (int, float)))
        out.append({
            "agent": agent, by: key, "n": len(rs), "labelled": len(lab),
            "success": round(ok / len(lab), 3) if lab else None,
            "partial": round(sum(1 for r in lab if r["outcome"] == "partial") / len(lab), 3) if lab else None,
            "fail": round(sum(1 for r in lab if r["outcome"] == "fail") / len(lab), 3) if lab else None,
            "cost_median": round(_median(cost), 3) if cost else None,
            "cost_per_success": round(lab_cost / ok, 2) if ok else None,
            "turns_median": _median([r["turns"] for r in rs if isinstance(r.get("turns"), (int, float))]),
            "search_median": _median([r["search_turns"] for r in rs if _is_num(r.get("search_turns"))]),
            "git_n": len(git),
            "git_kept": round(sum(1 for r in git if r["git"] == "kept") / len(git), 3) if git else None,
            "git_bad": sum(1 for r in git if r["git"] in ("reverted", "fixed_later")),
        })
        if by == "notes_arm":
            delivered = [r["notes_n"] for r in rs if _is_num(r.get("notes_n")) and r["notes_n"] >= 0]
            reviewed = [r for r in rs if _is_num(r.get("xval_rounds")) and r["xval_rounds"] > 0]
            first_go = sum(1 for r in reviewed if r.get("xval_go_round") == 1)
            out[-1].update(notes_jobs=len(delivered), notes_sent=sum(delivered),
                           notes_per_job=round(sum(delivered) / len(delivered), 3) if delivered else None,
                           notes_stale=sum(r["notes_stale"] for r in rs if _is_num(r.get("notes_stale"))
                                           and r["notes_stale"] >= 0),
                           first_review_n=len(reviewed), first_review_go=first_go,
                           first_review_go_share=round(first_go / len(reviewed), 3) if reviewed else None)
        if split:
            out[-1]["family"] = fam
    return {"by": by, "since_days": since_days, "jobs": len(rows), "groups": out}


def format_report(rep: dict) -> str:
    by = rep["by"]
    f = lambda v, spec="%.2f": "-" if v is None else spec % v   # noqa: E731
    split = any("family" in g for g in rep["groups"]) or by in FAMILY_BY
    fam = lambda g: f"{g.get('family', '-')[:7]:<8}" if split else ""   # noqa: E731
    lines = [f"job record: {rep['jobs']} jobs" + (f", last {rep['since_days']:g} days" if rep["since_days"] is not None else "") + f", by {by}",
             f"{'agent':<12}" + (f"{'family':<8}" if split else "") + f"{by:<30}{'n':>5}{'lab':>5}{'succ':>6}{'part':>6}{'fail':>6}{'$med':>8}{'$/succ':>8}{'turns':>6}{'git n':>6}{'kept':>6}{'bad':>4}{'search':>7}"]
    for g in rep["groups"]:
        lines.append(f"{g['agent'][:11]:<12}{fam(g)}{str(g[by])[:29]:<30}{g['n']:>5}{g['labelled']:>5}{f(g['success']):>6}{f(g['partial']):>6}{f(g['fail']):>6}"
                     f"{f(g['cost_median']):>8}{f(g['cost_per_success']):>8}{f(g['turns_median'], '%.0f'):>6}{g['git_n']:>6}{f(g['git_kept']):>6}{g['git_bad']:>4}"
                     f"{f(g['search_median'], '%.0f'):>7}")
    if by == "notes_arm":
        lines.append("Notes delivery and first-review GO (counts only):")
        lines.append("agent        family   arm          count jobs   sent  sent/job  stale review n  GO share")
        for g in rep["groups"]:
            lines.append(f"{g['agent']:<12} {g.get('family', '-'):<8} {g[by]:<12} {g['notes_jobs']:>10}"
                         f" {g['notes_sent']:>6g} {f(g['notes_per_job']):>9} {g['notes_stale']:>6g}"
                         f" {g['first_review_n']:>8} {f(g['first_review_go_share']):>9}")
        lines.append("sent/job uses jobs with delivery counts. GO share uses jobs with at least one review; round 1 must be GO.")
    lines.append("succ/part/fail: share of the labelled jobs (judge model). git: commits of the job in the main branch; "
                 "bad = reverted or fixed later (no model). search: median assistant turns before the first file change. A group below 30 jobs is not evidence.")
    if split:
        lines.append("family: the family of the worker model of the job (claude, gpt; '-' = not known). Compare arms only inside one family.")
    return "\n".join(lines)


# ---- unit record -------------------------------------------------------------------------------------
# A unit is (agent, model, thinking). A cell is a unit with one task_type. Report only: no level, no reward, no routing.

CAUSE_CLASSES = {"capped": "plan", "cost_kill": "plan", "idle": "plan", "wall": "plan", "ok": "unit",
                 "auth": "infra", "upstream": "infra", "rate_limit": "infra", "cancelled": "infra"}
MIN_N = 30


def cause_class(row: dict) -> str | None:
    """plan, unit, infra or other for a labelled job that is not a success; None for a success or no label."""
    if row.get("outcome") not in ("partial", "fail"):
        return None
    end = row.get("end")
    return CAUSE_CLASSES.get(end, "other") if isinstance(end, str) else "other"


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """Wilson score interval (95 %) of the share k/n. None for n = 0."""
    if n <= 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return (max(0.0, c - h), min(1.0, c + h))


def _rank(cells: list[dict]) -> None:
    groups: dict[tuple, list[dict]] = {}
    for c in cells:
        c["rank"] = "-"
        if not c["thin"] and c["_ci"] is not None:
            groups.setdefault((c["agent"], c["task_type"]), []).append(c)
    for cs in groups.values():
        if len(cs) < 2:
            continue
        for c in cs:
            others = [o for o in cs if o is not c]
            if all(c["_ci"][0] > o["_ci"][1] for o in others):      # the unrounded interval (xval a9nc)
                c["rank"] = "best"
            elif all(c["_ci"][1] < o["_ci"][0] for o in others):
                c["rank"] = "worst"
            else:
                c["rank"] = "same"


def _key(v, pattern: re.Pattern = TOKEN_RE) -> str:
    """A group key of the unit record: the value when it is a token string (xval a9nc: a hand-made row must not
    put text in the report), else "-"."""
    t = _token(v, pattern) if isinstance(v, str) else None
    return t if t else "-"


def _ts_ms(row: dict) -> float:
    """The time of a row in ms; 0 for a missing or bad value (the row is then older than each --since limit)."""
    v = row.get("ts")
    return float(v) if _is_num(v) else 0.0


def _is_num(v) -> bool:
    """True for a finite number that is not a bool."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf")


def units(since_days: float | None = None, min_n: int = MIN_N, now: float | None = None, rows: list[dict] | None = None) -> dict:
    """One entry for each cell (agent, model, thinking, task_type). Numbers and tokens only."""
    now = time.time() if now is None else now
    rows = _read_jsonl(OUT) if rows is None else rows
    rows = [r for r in rows if isinstance(r, dict)]
    if since_days is not None:
        rows = [r for r in rows if _ts_ms(r) / 1000 >= now - since_days * 86400]
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault((_key(r.get("agent")), _key(r.get("model"), ID_RE), _key(r.get("thinking")), _key(r.get("task_type"))), []).append(r)
    share = lambda k, n: round(k / n, 3) if n else None   # noqa: E731
    cells = []
    for (agent, model, thinking, task_type), rs in groups.items():
        lab = [r for r in rs if r.get("outcome") in OUTCOME_VALUES]
        git = [r for r in rs if r.get("git") in GIT_CLASSES and r.get("git") != "no_commit"]
        cost = [r["cost_usd"] for r in rs if _is_num(r.get("cost_usd"))]
        ok = sum(1 for r in lab if r["outcome"] == "success")
        lab_cost = sum(r["cost_usd"] for r in lab if _is_num(r.get("cost_usd")))
        causes = [cause_class(r) for r in lab]
        ci = wilson(ok, len(lab))
        cells.append({
            "agent": agent, "model": model, "thinking": thinking, "task_type": task_type,
            "n": len(rs), "labelled": len(lab), "success": share(ok, len(lab)),
            "ci": [round(ci[0], 3), round(ci[1], 3)] if ci else None, "_ci": ci,
            "partial": share(sum(1 for r in lab if r["outcome"] == "partial"), len(lab)),
            "fail": share(sum(1 for r in lab if r["outcome"] == "fail"), len(lab)),
            **{f"cause_{c}": share(causes.count(c), len(lab)) for c in ("plan", "unit", "infra", "other")},
            "cost_median": round(_median(cost), 3) if cost else None,
            "cost_per_success": round(lab_cost / ok, 2) if ok else None,
            "turns_median": _median([r["turns"] for r in rs if _is_num(r.get("turns"))]),
            "git_n": len(git),
            "git_kept": share(sum(1 for r in git if r["git"] == "kept"), len(git)),
            "thin": len(lab) < min_n,
        })
    _rank(cells)
    for c in cells:
        del c["_ci"]
    cells.sort(key=lambda c: (c["thin"], c["agent"], c["task_type"], -c["labelled"], c["model"], c["thinking"]))
    return {"since_days": since_days, "min_n": min_n, "jobs": len(rows), "cells": cells}


def format_units(rep: dict, show_all: bool = False) -> str:
    f = lambda v, spec="%.2f": "-" if v is None else spec % v   # noqa: E731
    shown = [c for c in rep["cells"] if show_all or not c["thin"]]
    thin = sum(1 for c in rep["cells"] if c["thin"])
    lines = [f"unit record: {rep['jobs']} jobs, {len(rep['cells'])} cells" + (f", last {rep['since_days']:g} days" if rep["since_days"] is not None else "")
             + f", thin below {rep['min_n']} labelled",
             f"{'agent':<12}{'task_type':<12}{'model':<30}{'think':<8}{'n':>5}{'lab':>5}{'succ':>6}{'ci95':>12}{'part':>6}{'fail':>6}"
             f"{'plan':>6}{'unit':>6}{'infra':>6}{'$med':>7}{'$/succ':>8}{'turns':>6}{'git n':>6}{'kept':>6}  rank"]
    for c in shown:
        ci = f"{c['ci'][0]:.2f}-{c['ci'][1]:.2f}" if c["ci"] else "-"
        lines.append(f"{c['agent'][:11]:<12}{c['task_type'][:11]:<12}{c['model'][:29]:<30}{c['thinking'][:7]:<8}{c['n']:>5}{c['labelled']:>5}"
                     f"{f(c['success']):>6}{ci:>12}{f(c['partial']):>6}{f(c['fail']):>6}{f(c['cause_plan']):>6}{f(c['cause_unit']):>6}"
                     f"{f(c['cause_infra']):>6}{f(c['cost_median']):>7}{f(c['cost_per_success']):>8}{f(c['turns_median'], '%.0f'):>6}"
                     f"{c['git_n']:>6}{f(c['git_kept']):>6}  {c['rank']}{' (thin)' if c['thin'] else ''}")
    if not show_all and thin:
        lines.append(f"{thin} thin cells hidden (below {rep['min_n']} labelled jobs); --all shows them.")
    lines.append("succ/part/fail and plan/unit/infra: shares of the labelled jobs. plan = capped, cost_kill, idle, wall; unit = ended ok "
                 "but partial or fail; infra = auth, upstream, rate_limit, cancelled. rank: Wilson 95 % interval against the other "
                 "cells of the same agent and task_type that are not thin.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="apex-router job-record", description="One record for each pi sub-agent job (no text).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="join the sources and write labels/job_record.jsonl")
    b.add_argument("--json", action="store_true")
    r = sub.add_parser("report", help="outcome by a spawn field")
    r.add_argument("--by", default="route_arm", choices=BY)
    r.add_argument("--since", type=float, default=None, metavar="DAYS")
    r.add_argument("--json", action="store_true")
    u = sub.add_parser("units", help="unit record: outcome for each (agent, model, thinking) and task_type")
    u.add_argument("--since", type=float, default=None, metavar="DAYS")
    u.add_argument("--min-n", type=int, default=MIN_N, metavar="N")
    u.add_argument("--all", action="store_true", help="show the thin cells too")
    u.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "units":
        rep = units(a.since, a.min_n)
        print(json.dumps(rep) if a.json else format_units(rep, a.all))
        return 0
    if a.cmd == "build":
        res = build()
        print(json.dumps(res) if a.json else f"job record: {res['jobs']} jobs ({res['with_label']} with an outcome label, {res['with_git']} with a git outcome) -> {res['path']}")
        if not a.json and res.get("replay_jobs"):
            print(f"replay jobs: {res['replay_jobs']} -> {REPLAY_OUT} (not in the job record)")
        return 0
    rep = report(a.by, a.since)
    print(json.dumps(rep) if a.json else format_report(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
