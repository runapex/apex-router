"""wave2-score: each deployed Wave 2 item, before and after the deploy. Read only.

Deploy: 2026-12-29 11:55 local (America/Los_Angeles). Proxy restart: 2026-12-29 14:26:35 local. The W2 proxy fix
runs only after the restart, so the W2 pivot is the restart; each other item has the deploy as its pivot.
Window: ``--days`` (7) before the pivot against the time from the pivot to ``--now``.

The command opens each source for reading only. It writes no file and no state. A source that is missing gives
"no data" (None), not 0. A row holds counts and ids only: no prompt text, no note text, no command text.

Sources and record formats (file:line of the writer in this repo):
  W2  proxy telemetry ``~/.apex/telemetry.jsonl[.N]``: ``ts`` (s), ``is_error``, ``error_cause``
      (``HeaderTimeout``: proxy_engine/proxy/upstream.py:55), ``transport_detail.message``
      (proxy_engine/telemetry/events.py:130), ``network_hold_end`` (upstream.py:522), ``total_ms``,
      ``model_requested``. pi sessions: assistant message ``stopReason: error`` with ``errorMessage``
      ``502 {"error":"apex upstream unreachable"}``; join rule of scripts/w2_model_errors.py:62-81.
  W3  pi sessions: bash ``toolResult`` (``isError`` false = exit 0: pi dist/core/tools/bash.js:295) and the warning
      line ``MASKED_PIPE_WARNING`` (integrations/pi/lib/maskedpipe.ts:4); detector port of maskedpipe.ts:6-118.
  C1-C4  ``~/.apex-router/pi-compact/*.jsonl`` rows (integrations/pi/lib/compactrun.ts:127-330): ``ts`` (ms),
      ``reason``, ``ledger_dropped``, ``ledger_dropped_by``, ``facts_added``, ``facts_error``, ``protected_ceiling``,
      ``missed``. Facts files ``~/.apex-router/pi-compact-facts/<session>.md`` (integrations/pi/lib/compactfacts.ts:1-33,
      one item for each ``- `` line). pi session entries ``type: compaction`` and ``custom`` ``apex-handoff``
      (integrations/pi/lib/handoff.ts:10).
  M1-M2  ``meta.json`` of ``~/.apex-router/pi-jobs[-archive]/<id>/``: ``created`` (ms), ``kind``, ``agent``,
      ``notes_arm``, ``notes_n``, ``notes_stale`` (integrations/pi/apex-agents.ts:353, lib/notes.ts:20).
  W5  ``~/.apex-router/labels/pr_outcomes.jsonl`` (pr_outcomes.py:358-360): ``merge_ready`` true/false/null,
      ``jobs`` (job ids; the id prefix is the UTC start time).
  W7  ``~/.apex-router/labels/playbook_uses.jsonl`` (playbook.py:504): ``ts`` (s), ``name``, ``exit``.
  W6  ``~/.apex-router/labels/job_record.jsonl`` (job_record.py:69): ``ts`` (ms), ``model``, ``outcome_out``,
      ``labeler_out``; a judge row counts by ``rsi_core.outside_judge_ok`` (rsi_core.py:105).

Usage: apex-router wave2-score [--json] [--days N] [--now ISO] [--telemetry FILE] [--sessions DIR] [--router-home DIR]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Los_Angeles")
DEPLOY_LOCAL = "2026-12-29T11:55:00"
RESTART_LOCAL = "2026-12-29T14:26:35"
WINDOW_DAYS = 7.0
MIN_N = 5                           # a verdict needs this many units on each side (rates: in both windows together)
JOIN_TOLERANCE_S = 1.0              # pi error end time against proxy end time (ts + total_ms)
FIX_LOOKAHEAD = 3                   # bash calls after a masked result that can show a fix
REPEAT_MIN_CHARS = 30               # an owner line shorter than this is not a fact

MASKED_PIPE_WARNING = ("[apex-maskedpipe: a pipeline returned exit code 0, but its output has an error line. "
                       "Check the pipeline stages.]")
_WARNING_LINE = re.compile(r"^" + re.escape(MASKED_PIPE_WARNING) + r"[ \t]*$", re.M)
_ERROR_LINE = re.compile(
    r"^(?:Traceback(?: \(most recent call last\):)?|fatal:|error:)(?:\s|$)"
    r"|^(?:[^\s:]+: )*(?:No such file or directory|command not found|Permission denied)[ \t]*$", re.M)
_SEARCH = {"rg", "grep", "egrep", "fgrep", "ag", "ack", "zgrep"}
_READERS = {"cat", "tail", "head", "less", "more", "zcat", "bat", "sed", "awk", "jq", "journalctl", "strings"}
_WRAPPERS = {"sudo", "env", "command", "nice", "nohup", "time", "exec"}
_DNS = re.compile(r"\[Errno -?\d+\] (?:nodename nor servname provided, or not known|"
                  r"Name or service not known|Temporary failure in name resolution)")
_PI_502 = "apex upstream unreachable"
# enabling pipefail only: `set +o pipefail` turns it off and is no fix (xval 296s P2)
_FIX_RE = re.compile(r"(?:^|[;&|(\s])(?:builtin\s+|command\s+)?(?:set|bash|sh|zsh)\s+(?:-[A-Za-z]+\s+)*-[A-Za-z]*o\s+pipefail\b"
                     r"|\$\{PIPESTATUS\[")   # xval 1gaa P2: `echo -o pipefail` is no fix
_JOB_ID = re.compile(r"\A(\d{14})-")
W7_NAMES = ("pr-bundle",)
W8_NAMES = ("devbox-suite",)


# ---- paths and windows --------------------------------------------------------------------------------------------
@dataclass
class Paths:
    telemetry: Path                   # live telemetry file; rotated generations ``<name>.<N>`` are read too
    sessions: Path                    # ~/.pi/agent/sessions
    router_home: Path                 # ~/.apex-router

    @property
    def compact(self) -> Path:
        return self.router_home / "pi-compact"

    @property
    def facts(self) -> Path:
        return self.router_home / "pi-compact-facts"

    @property
    def jobs(self) -> tuple[Path, Path]:
        return self.router_home / "pi-jobs", self.router_home / "pi-jobs-archive"

    @property
    def labels(self) -> Path:
        return self.router_home / "labels"


def default_paths() -> Paths:
    from .telemetry_path import telemetry_path
    home = Path.home()
    return Paths(telemetry_path(), home / ".pi" / "agent" / "sessions", home / ".apex-router")


def local_ts(iso_local: str) -> float:
    return datetime.fromisoformat(iso_local).replace(tzinfo=TZ).timestamp()


@dataclass
class Window:
    pivot: float
    days: float
    now: float

    @property
    def start(self) -> float:
        return self.pivot - self.days * 86400

    def side(self, ts) -> str | None:
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            return None
        if self.start <= ts < self.pivot:
            return "before"
        if self.pivot <= ts <= self.now:
            return "after"
        return None

    def span_days(self, side: str) -> float:
        return self.days if side == "before" else max(self.now - self.pivot, 0.0) / 86400


# ---- result rows --------------------------------------------------------------------------------------------------
@dataclass
class Row:
    item: str
    measure: str
    before: float | None
    after: float | None
    n_before: int | None
    n_after: int | None
    better: str | None                  # "lower", "higher" or None (info only)
    rule: str
    kind: str = "ratio"                 # "ratio": n = units on each side; "rate": n = events, per day
    source: str = ""
    note: str = ""
    verdict: str = field(default="")

    def finish(self) -> "Row":
        self.verdict = verdict(self)
        return self


def verdict(r: Row) -> str:
    if r.before is None or r.after is None:
        return "no data"
    nb, na = r.n_before or 0, r.n_after or 0
    if (r.kind == "rate" and nb + na < MIN_N) or (r.kind != "rate" and min(nb, na) < MIN_N):
        return "too few"
    if r.better is None:
        return "info"
    if r.after == r.before:
        return "same"
    up = r.after > r.before
    return "better" if up == (r.better == "higher") else "worse"


def _rule(better: str | None, extra: str = "") -> str:
    base = {"lower": "lower after is better", "higher": "higher after is better", None: "info only"}[better]
    return f"{base}{'; ' + extra if extra else ''}"


def no_data(item: str, measure: str, source: str, note: str = "source missing") -> Row:
    return Row(item, measure, None, None, None, None, None, "no data", source=source, note=note).finish()


def _ratio(num: dict, den: dict, side: str) -> float | None:
    return round(num[side] / den[side], 4) if den[side] else None


def _per_day(count: dict, w: Window, side: str) -> float | None:
    d = w.span_days(side)
    return round(count[side] / d, 3) if d > 0 else None


def _pair() -> dict:
    return {"before": 0, "after": 0}


# ---- readers --------------------------------------------------------------------------------------------------------
def read_jsonl(path: Path):
    """Rows of a jsonl file; a bad or incomplete line is skipped. Opens for reading only."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict):
                    yield d
    except OSError:
        return


def telemetry_files(p: Path) -> list[Path]:
    pat = re.compile(re.escape(p.name) + r"\.(\d+)\Z")
    out = [q for q in (p.parent.glob(p.name + ".*") if p.parent.is_dir() else []) if pat.fullmatch(q.name)]
    if p.is_file():
        out.append(p)
    return out


def _iso_ts(s) -> float | None:
    if not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def job_id_ts(job_id) -> float | None:
    m = _JOB_ID.match(job_id) if isinstance(job_id, str) else None
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


# ---- masked-pipe detector (port of integrations/pi/lib/maskedpipe.ts) -----------------------------------------------
def pipelines(command) -> list[list[str]]:
    if not isinstance(command, str):
        return []
    if re.search(r"\bcase\b[\s\S]*\besac\b", command):
        return []
    out: list[list[str]] = []
    stages: list[str] = []
    quote = ""
    start = 0
    i = 0
    n = len(command)

    def end_segment(k: int):
        nonlocal stages
        stages.append(command[start:k].strip())
        if len(stages) > 1:
            out.append(stages)
        stages = []

    while i < n:
        c = command[i]
        if quote == "'":
            if c == "'":
                quote = ""
            i += 1
            continue
        if c == "\\":
            i += 2
            continue
        if quote:
            if c == quote:
                quote = ""
            i += 1
            continue
        if c in ("'", '"', "`"):
            quote = c
            i += 1
            continue
        if c == "|":
            if i + 1 < n and command[i + 1] == "|":
                end_segment(i)
                i += 2
                start = i
                continue
            if i > 0 and command[i - 1] == ">":
                i += 1
                continue
            stages.append(command[start:i].strip())
            if i + 1 < n and command[i + 1] == "&":
                i += 1
            start = i + 1
            i += 1
            continue
        if c in (";", "\n"):
            end_segment(i)
            start = i + 1
            i += 1
            continue
        if c == "&" and i + 1 < n and command[i + 1] == "&":
            end_segment(i)
            i += 2
            start = i
            continue
        i += 1
    end_segment(n)
    return out


def stage_command(stage: str) -> str:
    words = [w for w in re.split(r"\s+", re.sub(r"^[({\s]+", "", stage)) if w]
    i = 0
    while i < len(words):
        w = words[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w) or w in _WRAPPERS:
            i += 1
            continue
        if w == "timeout":
            i += 2
            continue
        break
    cmd = re.sub(r"^.*/", "", words[i] if i < len(words) else "")
    if cmd == "git" and any(w in ("grep", "log", "show") for w in words[i + 1:]):
        return "git read"
    return cmd


def has_search_first_stage(command) -> bool:
    for stages in pipelines(command):
        cmds = [stage_command(s) for s in stages]
        if any(c in _SEARCH or c == "git read" for c in cmds) or cmds[0] in _READERS:
            return True
    return False


def masked_failure(command, exit_ok: bool, output) -> bool:
    return (exit_ok and isinstance(output, str) and bool(pipelines(command))
            and not has_search_first_stage(command) and bool(_ERROR_LINE.search(output)))


def is_fix(masked_command: str, later: str) -> bool:
    """A later bash call fixes a masked result: it sets pipefail or reads PIPESTATUS, or runs the first stage of the
    masked pipeline again with no pipe."""
    if _FIX_RE.search(later):
        return True
    first = (pipelines(masked_command) or [[""]])[0][0]
    return bool(first) and first in later and not pipelines(later)


# ---- pi sessions: one pass ------------------------------------------------------------------------------------------
@dataclass
class SessionScan:
    files: int = 0
    assistant: dict = field(default_factory=_pair)
    assistant_ts: list = field(default_factory=list)       # all assistant message times since the scan start
    pi_502: list = field(default_factory=list)            # (end ts, model)
    bash: dict = field(default_factory=_pair)
    masked: dict = field(default_factory=_pair)
    warned: dict = field(default_factory=_pair)
    masked_fixed: dict = field(default_factory=_pair)
    compactions: dict = field(default_factory=_pair)
    repeated: dict = field(default_factory=_pair)
    handoffs: dict = field(default_factory=_pair)
    fact_lookups: dict = field(default_factory=_pair)


def _texts(content) -> list[str]:
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [p["text"] for p in content if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)]


def _owner_lines(text: str) -> set[str]:
    out = set()
    for line in text.splitlines():
        s = re.sub(r"\s+", " ", line).strip().lower()
        if len(s) >= REPEAT_MIN_CHARS and not s.startswith(("[", "<", "```")):
            out.add(s)
    return out


def scan_sessions(root: Path, w: Window, since: float | None = None) -> SessionScan | None:
    """One pass over the pi session files changed since ``since`` (default: the window start). Sides use ``w``;
    ``assistant_ts`` and ``pi_502`` keep raw times for a second window (W2). None when the folder is missing."""
    if not root.is_dir():
        return None
    since = w.start if since is None else since
    s = SessionScan()
    for path in sorted(root.glob("*/*.jsonl")):
        try:
            if path.stat().st_mtime < since:
                continue
        except OSError:
            continue
        s.files += 1
        _scan_file(path, w, s, since)
    return s


def _scan_file(path: Path, w: Window, s: SessionScan, since: float) -> None:
    calls: dict[str, str] = {}                 # toolCallId -> bash command
    bash_seq: list[tuple[str, str | None, bool]] = []   # (command, side, masked) in file order
    owner: list[tuple[float, set]] = []        # (ts, lines) of user messages
    comps: list[float] = []
    for e in read_jsonl(path):
        ts = _iso_ts(e.get("timestamp"))
        side = w.side(ts)
        t = e.get("type")
        if t == "compaction":
            if ts is not None:
                comps.append(ts)
            if side:
                s.compactions[side] += 1
            continue
        if t == "custom" and e.get("customType") == "apex-handoff":
            if side:
                s.handoffs[side] += 1
            continue
        m = e.get("message")
        if t != "message" or not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "assistant":
            for p in m.get("content") or []:
                if isinstance(p, dict) and p.get("type") == "toolCall" and p.get("name") == "bash":
                    cmd = (p.get("arguments") or {}).get("command") if isinstance(p.get("arguments"), dict) else None
                    if isinstance(cmd, str) and isinstance(p.get("id"), str):
                        calls[p["id"]] = cmd
            if ts is not None and ts >= since:
                s.assistant_ts.append(ts)
                if m.get("stopReason") == "error" and _PI_502 in str(m.get("errorMessage") or ""):
                    s.pi_502.append((ts, m.get("model")))
            if side:
                s.assistant[side] += 1
        elif role == "user":
            if ts is not None:
                owner.append((ts, set().union(*[_owner_lines(x) for x in _texts(m.get("content"))] or [set()])))
        elif role == "toolResult" and m.get("toolName") == "bash":
            cmd = calls.get(m.get("toolCallId"), "")
            text = "\n".join(_texts(m.get("content")))
            warned = bool(_WARNING_LINE.search(text))
            masked = masked_failure(cmd, m.get("isError") is False, _WARNING_LINE.sub("", text))
            bash_seq.append((cmd, side, masked))
            if side:
                s.bash[side] += 1
                if "pi-compact-facts" in cmd:
                    s.fact_lookups[side] += 1
                if masked:
                    s.masked[side] += 1
                    s.warned[side] += warned
    for k, (cmd, side, masked) in enumerate(bash_seq):
        if side and masked and any(is_fix(cmd, later) for later, _, _ in bash_seq[k + 1:k + 1 + FIX_LOOKAHEAD]):
            s.masked_fixed[side] += 1
    comps.sort()
    for k, c in enumerate(comps):
        side = w.side(c)
        if not side:
            continue
        nxt = comps[k + 1] if k + 1 < len(comps) else float("inf")
        seen = set().union(*[ls for ts, ls in owner if ts < c] or [set()])
        s.repeated[side] += sum(len(ls & seen) for ts, ls in owner if c <= ts < nxt)


# ---- W2: DNS and header-stall failures ------------------------------------------------------------------------------
def score_w2(p: Paths, w: Window, sess: SessionScan | None) -> list[Row]:
    src_t = str(p.telemetry)
    files = telemetry_files(p.telemetry)
    rows: list[Row] = []
    if not files:
        rows += [no_data("W2", m, src_t) for m in ("proxy DNS 502 per day", "proxy header stall per day",
                                                    "proxy DNS hold recovered per day")]
        errs = None
    else:
        dns, stall, held = _pair(), _pair(), _pair()
        errs = []
        for f in files:
            try:
                if f.stat().st_mtime < w.start:
                    continue
            except OSError:
                continue
            for d in read_jsonl(f):
                side = w.side(d.get("ts"))
                if not side:
                    continue
                if d.get("network_hold_end") == "recovered":
                    held[side] += 1
                if not d.get("is_error"):
                    continue
                msg = str((d.get("transport_detail") or {}).get("message") or "")
                cls = ("dns" if _DNS.search(msg) else "header_stall" if d.get("error_cause") == "HeaderTimeout"
                       else "other")
                dns[side] += cls == "dns"
                stall[side] += cls == "header_stall"
                end = d["ts"] + (d.get("total_ms") or 0) / 1000
                errs.append((end, d.get("model_requested"), cls))
        for name, c, better in (("proxy DNS 502 per day", dns, "lower"), ("proxy header stall per day", stall, "lower"),
                                ("proxy DNS hold recovered per day", held, None)):
            rows.append(Row("W2", name, _per_day(c, w, "before"), _per_day(c, w, "after"), c["before"], c["after"],
                            better, _rule(better, "n = events of all proxy clients"), kind="rate", source=src_t).finish())
    src_s = str(p.sessions)
    if sess is None:
        return rows + [no_data("W2", m, src_s) for m in ("pi 502 per 1k turns", "pi 502 DNS per 1k turns",
                                                         "pi 502 header stall per 1k turns")]
    by = {"all": _pair(), "dns": _pair(), "header_stall": _pair()}
    for end, model in sess.pi_502:
        side = w.side(end)
        if not side:
            continue
        by["all"][side] += 1
        if errs:
            near = [(abs(e - end), cls) for e, mdl, cls in errs if mdl == model and abs(e - end) <= JOIN_TOLERANCE_S]
            if near:
                cls = min(near)[1]
                if cls in by:
                    by[cls][side] += 1
    turns = _pair()
    for t in sess.assistant_ts:
        side = w.side(t)
        if side:
            turns[side] += 1
    for key, name in (("all", "pi 502 per 1k turns"), ("dns", "pi 502 DNS per 1k turns"),
                      ("header_stall", "pi 502 header stall per 1k turns")):
        if key != "all" and errs is None:
            rows.append(no_data("W2", name, src_t, "telemetry missing: no join"))
            continue
        c = by[key]
        val = {sd: (round(1000 * c[sd] / turns[sd], 3) if turns[sd] else None) for sd in ("before", "after")}
        rows.append(Row("W2", name, val["before"], val["after"], turns["before"], turns["after"], "lower",
                        _rule("lower", f"n = assistant turns; join {JOIN_TOLERANCE_S:g} s, same model"),
                        source=f"{src_s} + {src_t}", note=f"errors {c['before']}/{c['after']}").finish())
    return rows


# ---- W3: masked-pipe warnings ---------------------------------------------------------------------------------------
def score_w3(p: Paths, w: Window, sess: SessionScan | None) -> list[Row]:
    src = str(p.sessions)
    names = ("masked results per 1k bash", "masked results with warning", "fix after masked result")
    if sess is None:
        return [no_data("W3", m, src) for m in names]
    b, m, wa, fx = sess.bash, sess.masked, sess.warned, sess.masked_fixed
    per_k = {sd: (round(1000 * m[sd] / b[sd], 3) if b[sd] else None) for sd in ("before", "after")}
    return [
        Row("W3", names[0], per_k["before"], per_k["after"], b["before"], b["after"], None,
            _rule(None, "n = bash results; detector port of maskedpipe.ts"), source=src).finish(),
        Row("W3", names[1], _ratio(wa, m, "before"), _ratio(wa, m, "after"), m["before"], m["after"], "higher",
            _rule("higher", "n = masked results"), source=src, note=f"warnings {wa['before']}/{wa['after']}").finish(),
        Row("W3", names[2], _ratio(sess.masked_fixed, m, "before"), _ratio(fx, m, "after"), m["before"], m["after"],
            "higher", _rule("higher", f"fix = pipefail, PIPESTATUS or first stage alone in next {FIX_LOOKAHEAD} bash"),
            source=src).finish(),
    ]


# ---- C1-C4: compaction --------------------------------------------------------------------------------------------
def score_compaction(p: Paths, w: Window, sess: SessionScan | None) -> list[Row]:
    src = str(p.compact)
    rows: list[Row] = []
    names = ("C1 items dropped per compaction", "C1 items dropped with no copy per compaction",
             "C1 rules+NO-GO dropped per compaction", "C1 compactions by the new code", "C2 cold-start share",
             "C4 rules missed by the summary per compaction")
    files = sorted(p.compact.glob("*.jsonl")) if p.compact.is_dir() else []
    if not files:
        rows += [no_data(m[:2], m[3:], src) for m in names]
    else:
        n, dropped, lost, new, cold, missed = _pair(), _pair(), _pair(), _pair(), _pair(), _pair()
        prot, prot_n = _pair(), _pair()
        for f in files:
            for d in read_jsonl(f):
                ts = d.get("ts")
                side = w.side(ts / 1000 if isinstance(ts, (int, float)) else None)
                if not side or d.get("path") == "off":
                    continue
                n[side] += 1
                dr = d.get("ledger_dropped") if isinstance(d.get("ledger_dropped"), int) else 0
                dropped[side] += dr
                lost[side] += 0 if "facts_added" in d else dr
                new[side] += "protected_ceiling" in d
                cold[side] += d.get("reason") == "cold"
                mr = (d.get("missed") or {}).get("rule") if isinstance(d.get("missed"), dict) else None
                missed[side] += mr if isinstance(mr, int) else 0
                by = d.get("ledger_dropped_by")
                if isinstance(by, dict):
                    prot_n[side] += 1
                    prot[side] += sum(v for k, v in by.items() if k in ("rule", "nogo", "error") and isinstance(v, int))
        # all dropped items: info only; the new code copies drops to the facts file (xval 296s P1). The verdict is
        # on items dropped with no copy (next row).
        specs = ((names[0], dropped, n, None, "info: n = compactions; a dropped item can go to the facts file"),
                 (names[1], lost, n, "lower", "no copy = row has no facts_added"),
                 (names[2], prot, prot_n, "lower", "n = rows with ledger_dropped_by (new code only)"),
                 (names[3], new, n, "higher", "new code = row has protected_ceiling"),
                 (names[4], cold, n, None, "C2 is opt-in: APEX_COMPACT_COLD=1"),
                 (names[5], missed, n, "lower", "the ledger appends each missed rule"))
        for name, num, den, better, extra in specs:
            rows.append(Row(name[:2], name[3:], _ratio(num, den, "before"), _ratio(num, den, "after"), den["before"],
                            den["after"], better, _rule(better, extra), source=src).finish())
    # facts files: written only by the new code, so "before" has no data
    fsrc = str(p.facts)
    if not p.facts.is_dir():
        rows.append(no_data("C1", "facts file items", fsrc))
    else:
        items, nf = 0, 0
        for f in p.facts.glob("*.md"):
            try:
                if w.side(f.stat().st_mtime) != "after":
                    continue
                items += sum(1 for line in f.read_text(errors="replace").splitlines() if line.startswith("- "))
                nf += 1
            except OSError:
                continue
        rows.append(Row("C1", "facts file items", None, items, None, nf, None, _rule(None, "n = facts files"),
                        source=fsrc, note="feature is new: before has no data").finish())
    ssrc = str(p.sessions)
    if sess is None:
        return rows + [no_data("C3", "handoff seeds", ssrc), no_data("C1", "facts file lookups (bash)", ssrc),
                       no_data("C1-C3", "repeated owner facts per compaction", ssrc)]
    rows.append(Row("C3", "handoff seeds", sess.handoffs["before"], sess.handoffs["after"], sess.handoffs["before"],
                    sess.handoffs["after"], None, _rule(None, "n = handoff entries"), kind="rate", source=ssrc).finish())
    rows.append(Row("C1", "facts file lookups (bash)", sess.fact_lookups["before"], sess.fact_lookups["after"],
                    sess.bash["before"], sess.bash["after"], None, _rule(None, "n = bash results"), source=ssrc).finish())
    rows.append(Row("C1-C3", "repeated owner facts per compaction", _ratio(sess.repeated, sess.compactions, "before"),
                    _ratio(sess.repeated, sess.compactions, "after"), sess.compactions["before"], sess.compactions["after"],
                    "lower", _rule("lower", f"owner line >= {REPEAT_MIN_CHARS} chars seen before the compaction; "
                                   "n = session compactions"), source=ssrc).finish())
    return rows


# ---- M1-M2: notes -------------------------------------------------------------------------------------------------
def _int(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def score_notes(p: Paths, w: Window) -> list[Row]:
    src = ", ".join(str(d) for d in p.jobs)
    dirs = [d for d in p.jobs if d.is_dir()]
    names = ("M1 notes sent per worker spawn", "M1 stale share of selected notes", "M2 spawns with a notes count")
    if not dirs:
        return [no_data(m[:2], m[3:], src) for m in names]
    spawns, counted, sent, stale_n, stale, stale_sent = _pair(), _pair(), _pair(), _pair(), _pair(), _pair()
    for d in dirs:
        for meta in d.glob("*/meta.json"):
            try:
                m = json.loads(meta.read_text(errors="replace"))
            except (OSError, ValueError):
                continue
            if not isinstance(m, dict) or m.get("kind") != "pi" or m.get("agent") != "worker":
                continue
            c = m.get("created")
            side = w.side(c / 1000 if isinstance(c, (int, float)) else None)
            if not side:
                continue
            spawns[side] += 1
            nn, ns = _int(m.get("notes_n")), _int(m.get("notes_stale"))
            if nn is not None:
                counted[side] += 1
                sent[side] += nn
            if ns is not None and nn is not None:
                stale_n[side] += 1
                stale[side] += ns
                stale_sent[side] += ns + nn
    rows = [
        Row("M1", names[0][3:], _ratio(sent, counted, "before"), _ratio(sent, counted, "after"), counted["before"],
            counted["after"], None, _rule(None, "n = worker spawns with notes_n"), source=src).finish(),
        Row("M1", names[1][3:], _ratio(stale, stale_sent, "before") if stale_n["before"] else None,
            _ratio(stale, stale_sent, "after") if stale_n["after"] else None, stale_n["before"], stale_n["after"],
            "lower", _rule("lower", "stale / (sent + stale); n = spawns with notes_stale"), source=src,
            note=f"stale {stale['before']}/{stale['after']}").finish(),
        Row("M2", names[2][3:], _ratio(counted, spawns, "before"), _ratio(counted, spawns, "after"), spawns["before"],
            spawns["after"], "higher", _rule("higher", "n = worker spawns"), source=src).finish(),
    ]
    return rows


# ---- W5: merge-ready labels -----------------------------------------------------------------------------------------
def score_w5(p: Paths, w: Window) -> list[Row]:
    path = p.labels / "pr_outcomes.jsonl"
    names = ("PRs merge_ready true", "PRs merge_ready false", "PRs merge_ready null (open)")
    if not path.is_file():
        return [no_data("W5", m, str(path)) for m in names]
    c = {k: _pair() for k in (True, False, None)}
    total = _pair()
    for r in read_jsonl(path):
        ts = [t for t in (job_id_ts(j) for j in (r.get("jobs") or [])) if t is not None]
        side = w.side(min(ts)) if ts else None
        mr = r.get("merge_ready")
        if not side or mr not in (True, False, None):
            continue
        total[side] += 1
        c[mr][side] += 1
    return [Row("W5", name, c[k]["before"], c[k]["after"], total["before"], total["after"],
                "higher" if k is not None else None,
                _rule("higher" if k is not None else None, "count by first job start; n = linked PRs"),
                source=str(path)).finish()
            for k, name in zip((True, False, None), names)]


# ---- W7: procedure uses -----------------------------------------------------------------------------------------------
def score_w7(p: Paths, w: Window) -> list[Row]:
    path = p.labels / "playbook_uses.jsonl"
    names = ("playbook runs per day", "playbook exit 0 share", "pr-bundle runs (W7)", "devbox-suite runs (W8)")
    if not path.is_file():
        return [no_data("W7", m, str(path)) for m in names]
    runs, ok, w7, w8 = _pair(), _pair(), _pair(), _pair()
    for r in read_jsonl(path):
        side = w.side(r.get("ts"))
        if not side:
            continue
        runs[side] += 1
        ok[side] += r.get("exit") == 0
        w7[side] += r.get("name") in W7_NAMES
        w8[side] += r.get("name") in W8_NAMES
    src = str(path)
    return [
        Row("W7", names[0], _per_day(runs, w, "before"), _per_day(runs, w, "after"), runs["before"], runs["after"],
            "higher", _rule("higher", "n = runs"), kind="rate", source=src).finish(),
        Row("W7", names[1], _ratio(ok, runs, "before"), _ratio(ok, runs, "after"), runs["before"], runs["after"],
            "higher", _rule("higher", "n = runs"), source=src).finish(),
        # per day, not totals: the windows have different lengths (xval 296s P1)
        Row("W7", names[2], _per_day(w7, w, "before"), _per_day(w7, w, "after"), w7["before"], w7["after"], "higher",
            _rule("higher", "per day; n = runs"), kind="rate", source=src).finish(),
        Row("W8", names[3], _per_day(w8, w, "before"), _per_day(w8, w, "after"), w8["before"], w8["after"], "higher",
            _rule("higher", "per day; n = runs"), kind="rate", source=src).finish(),
    ]


# ---- W6: outside judge rows -------------------------------------------------------------------------------------------
def score_w6(p: Paths, w: Window) -> list[Row]:
    from . import job_record as jr
    from .rsi_core import outside_judge_ok
    path = p.labels / "job_record.jsonl"
    fams = ("gpt", "claude")
    if not path.is_file():
        return [no_data("W6", f"{f} jobs with an outside judge label", str(path)) for f in fams]
    jobs = {f: _pair() for f in fams}
    judged = {f: _pair() for f in fams}
    for r in read_jsonl(path):
        ts = r.get("ts")
        side = w.side(ts / 1000 if isinstance(ts, (int, float)) else None)
        fam = jr.family(r.get("model"))
        if not side or fam not in jobs:
            continue
        jobs[fam][side] += 1
        judged[fam][side] += (r.get("outcome_out") in jr.OUTCOME_VALUES
                              and outside_judge_ok(r.get("model"), r.get("labeler_out")))
    return [Row("W6", f"{f} jobs with an outside judge label", _ratio(judged[f], jobs[f], "before"),
                _ratio(judged[f], jobs[f], "after"), jobs[f]["before"], jobs[f]["after"], "higher",
                _rule("higher", "share; judge of the other family (rsi_core.outside_judge_ok); n = jobs"),
                source=str(path), note=f"judged {judged[f]['before']}/{judged[f]['after']}").finish()
            for f in fams]


# ---- report -----------------------------------------------------------------------------------------------------------
def score(paths: Paths, now: float | None = None, days: float = WINDOW_DAYS,
          deploy: float | None = None, restart: float | None = None) -> dict:
    now = time.time() if now is None else now
    deploy = local_ts(DEPLOY_LOCAL) if deploy is None else deploy
    restart = local_ts(RESTART_LOCAL) if restart is None else restart
    wd, wr = Window(deploy, days, now), Window(restart, days, now)
    # one session pass for each pivot (W2 uses the restart, the others the deploy)
    sess = scan_sessions(paths.sessions, wd, since=min(wd.start, wr.start))
    rows = (score_w2(paths, wr, sess) + score_w3(paths, wd, sess) + score_compaction(paths, wd, sess)
            + score_notes(paths, wd) + score_w5(paths, wd) + score_w7(paths, wd) + score_w6(paths, wd))
    gaps = []
    for r in rows:
        sides = [sd for sd in ("before", "after") if getattr(r, sd) is None]
        if not sides:
            continue
        why = r.note if r.note and (len(sides) == 2 or "no data" in r.note or "missing" in r.note) else "no rows in the window"
        if not r.note:
            r.note = why
        gaps.append(f"{r.item} {r.measure} ({' and '.join(sides)}): {why}")
    iso = lambda t: datetime.fromtimestamp(t, TZ).isoformat(timespec="seconds")  # noqa: E731
    return {
        "deploy": iso(deploy), "restart": iso(restart), "now": iso(now), "days_before": days,
        "days_after_deploy": round(wd.span_days("after"), 3), "days_after_restart": round(wr.span_days("after"), 3),
        "session_files": sess.files if sess else None,
        "rows": [r.__dict__ for r in rows],
        "no_data": gaps,
    }


def _fmt(v) -> str:
    if v is None:
        return "no data"
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def format_table(res: dict) -> str:
    head = ("item", "measure", "before", "after", "n (b/a)", "verdict", "verdict rule")
    body = [(r["item"], r["measure"], _fmt(r["before"]), _fmt(r["after"]),
             f"{_fmt(r['n_before']) if r['n_before'] is not None else '-'}/"
             f"{_fmt(r['n_after']) if r['n_after'] is not None else '-'}", r["verdict"], r["rule"]) for r in res["rows"]]
    widths = [max(len(x[i]) for x in [head, *body]) for i in range(len(head) - 1)]
    lines = [f"wave2-score: deploy {res['deploy']}, restart {res['restart']}, now {res['now']}; "
             f"before {res['days_before']:g} d, after {res['days_after_deploy']:g} d (W2: {res['days_after_restart']:g} d "
             "after the restart)"]
    for x in [head, *body]:
        lines.append("  ".join(c.ljust(widths[i]) for i, c in enumerate(x[:-1])) + "  " + x[-1])
    for g in res["no_data"]:
        lines.append(f"no data: {g}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="apex-router wave2-score",
                                 description="Each deployed Wave 2 item before and after the deploy (read only).")
    ap.add_argument("--json", action="store_true", help="print JSON")
    ap.add_argument("--days", type=float, default=WINDOW_DAYS, help="days before the pivot (default 7)")
    ap.add_argument("--now", help="end of the after window, local ISO time (default: now)")
    ap.add_argument("--telemetry", type=Path, help="proxy telemetry file (default ~/.apex/telemetry.jsonl)")
    ap.add_argument("--sessions", type=Path, help="pi session folder (default ~/.pi/agent/sessions)")
    ap.add_argument("--router-home", type=Path, help="apex-router home (default ~/.apex-router)")
    a = ap.parse_args(argv)
    d = default_paths()
    paths = Paths(a.telemetry or d.telemetry, a.sessions or d.sessions, a.router_home or d.router_home)
    res = score(paths, now=local_ts(a.now) if a.now else None, days=a.days)
    print(json.dumps(res, indent=2) if a.json else format_table(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
