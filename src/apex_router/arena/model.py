"""Arena state model: normalized events in; units, roads, resources and alerts out. No I/O in this module.

An event is a dict with the key ``k`` (kind), ``u`` (unit id), ``ts`` (source time in epoch seconds, or None)
and an optional ``key`` (a stable source identity: file, generation and byte offset). ``apply`` ignores an event
with a key that it saw before, so a replay of the same line never counts twice.
docs/DESIGN-arena.md has the rules.
"""
from __future__ import annotations

import bisect
import math
from collections import deque
from dataclasses import dataclass, field

# ---- state vocabulary: glyph (UTF-8), glyph (ASCII), word, color --------------------------------------------
STATES = {
    "QUEUE": ("·", ".", "QUEUE", "white"),
    "RUN": ("▶", "o", "RUN", "green"),
    "TOOL": ("»", "t", "TOOL", "green"),
    "WAIT": ("…", ":", "WAIT", "yellow"),
    "OK": ("✓", "+", "OK", "cyan"),
    "FAIL": ("✗", "x", "FAIL", "red"),
    "CAP": ("■", "$", "CAP", "magenta"),
    "STOP": ("#", "#", "STOP", "red"),
    "ERR": ("!", "!", "ERR", "red"),
    "UNKNOWN": ("?", "?", "UNKNOWN", "default"),
}
# agent role -> (glyph, class word, color)
ROLES = {
    "main": ("C", "Commander", "bright_white"),
    "coordinator": ("C", "Commander", "bright_white"),
    "worker": ("B", "Builder", "yellow"),
    "scout": ("S", "Scout", "cyan"),
    "reviewer": ("R", "Guardian", "magenta"),
    "xval": ("X", "Challenger", "blue"),
}
UNKNOWN_ROLE = ("?", "Unknown", "default")
FAMILY_COLOR = {"A": "cyan", "O": "green", "L": "magenta", "?": "default"}
WAIT_TOOLS = frozenset({"agent_wait", "wait_until"})
FINAL = frozenset({"done", "failed", "killed", "timed_out(idle)", "timed_out(wall)", "killed(cost)"})
QUIET_S = 120.0          # design constant: no meaningful activity for this long -> QUIET (caution)
TOOL_S = 120.0           # design constant: one open tool for this long -> TOOL WAIT (caution)
BUDGET_WARN = 0.80       # design constant: cost / max_cost at or above this -> BUDGET (caution)
PACKET_S = 1.0           # a message marker stays on its road this long
NOGO_CLEAR_S = 7200.0    # a NO-GO alert clears when the result was delivered more than this long ago
RECENT_S = 1800.0        # default map: an ended unit stays shown this long after its end
LOG_MAX = 400
UNIT_LOG_MAX = 20
SEEN_MAX = 2_000_000     # dedupe keys kept; above this the set restarts (a very long live view)


def num(x) -> float | None:
    """A finite float in a sane range, or None. Never raises (bool, 10**400, NaN, inf, text)."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        f = float(x)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(f) or abs(f) > 1e15:
        return None
    return f


def family(model: str | None, provider: str | None) -> str:
    """Family tag from the model and provider names: A (Claude), O (GPT/Codex), L (local), ? (no match)."""
    m = f"{model or ''} {provider or ''}".lower()
    if any(w in m for w in ("ollama", "lmstudio", "mlx", "llama.cpp", "local")):
        return "L"
    if "claude" in m or "anthropic" in m:
        return "A"
    if "gpt" in m or "codex" in m or "openai" in m:
        return "O"
    return "?"


@dataclass
class Unit:
    id: str
    role: str = "?"
    kind: str = "pi"
    parent: str | None = None
    model: str | None = None
    provider: str | None = None
    raw_state: str | None = None
    reason: str | None = None
    cwd: str | None = None
    repo: str | None = None
    branch: str | None = None
    head: str | None = None
    arm: str | None = None
    xclass: str | None = None
    cost_meta: float | None = None
    cost_ev: float = 0.0
    max_cost: float | None = None
    turns_meta: int | None = None
    turns_ev: int = 0
    tok_in: int = 0
    tok_out: int = 0
    tok_cache: int = 0
    tok_seen: bool = False
    open_tools: dict = field(default_factory=dict)  # call id -> (tool name, start ts, detail)
    last_tool: str | None = None
    owner_wait: bool = False       # main session: last answer ended its turn (waits for the owner)
    stopped: bool = False          # explicit owner STOP (main session)
    stop_ts: float | None = None
    error_open: bool = False
    error_count: int = 0
    last_error: str | None = None
    error_ts: float | None = None
    verdict: str | None = None     # GO | NO-GO (xval text)
    verdict_ts: float | None = None
    compact_ts: float | None = None
    compactions: int = 0
    result_ts: float | None = None
    delivered_ts: float | None = None   # the parent got the result (done notice in its session, or meta.delivered_at)
    created: float | None = None
    started: float | None = None
    ended: float | None = None
    last_activity: float | None = None
    order: int = 0
    log: deque = field(default_factory=lambda: deque(maxlen=UNIT_LOG_MAX))

    @property
    def cost(self) -> float | None:
        if self.kind == "xval" and not self.cost_meta and not self.cost_ev:
            return None       # the codex backend records no cost: unknown, not zero
        return self.cost_meta if self.cost_meta is not None else (self.cost_ev if self.cost_ev else None)

    @property
    def turns(self) -> int:
        return self.turns_meta if self.turns_meta is not None else self.turns_ev

    @property
    def family(self) -> str:
        if self.kind == "xval" and not self.model:
            return "?"
        return family(self.model, self.provider)

    @property
    def role_glyph(self) -> tuple[str, str, str]:
        return ROLES.get(self.role, UNKNOWN_ROLE)


@dataclass
class State:
    main: str | None = None
    units: dict = field(default_factory=dict)       # id -> Unit, insert order = spawn order
    roads: list = field(default_factory=list)       # (parent, child, kind)
    packets: deque = field(default_factory=lambda: deque(maxlen=64))  # (ts, src, dst, label)
    log: list = field(default_factory=list)  # (ts, unit, text), sorted by time, at most LOG_MAX
    seen: set = field(default_factory=set)
    dropped: set = field(default_factory=set)       # ids of another session: never a unit, never a placeholder
    last_ts: float | None = None
    events: int = 0
    duplicates: int = 0
    version: int = 0
    # ids that agent_inbox.collect counts as "needs" (the one needs rule, xval 9rgd). None: not known, nothing folds.
    needs: frozenset | None = None


@dataclass(frozen=True)
class Alert:
    sev: str      # "critical" | "caution"
    kind: str     # STOP | NO-GO | CAP | BUDGET | QUIET | TOOL | ERROR
    unit: str
    text: str
    ts: float | None


ALERT_KINDS = ("STOP", "NO-GO", "CAP", "BUDGET", "QUIET", "TOOL", "ERROR")
_ALERT_RANK = {k: i for i, k in enumerate(ALERT_KINDS)}


def short(uid: str | None) -> str:
    """Display alias of an id: the 4-char suffix of a job id, the first 8 chars of a session id."""
    if not uid:
        return "?"
    if len(uid) == 19 and uid[14:15] == "-":
        return uid[15:]
    if uid.startswith("apexjob-"):
        return short(uid[8:])
    return uid[:8]


def _unit(s: State, uid: str) -> Unit:
    u = s.units.get(uid)
    if u is None:
        u = s.units[uid] = Unit(id=uid, order=len(s.units))
    return u


def _log(s: State, u: Unit, ts, text: str) -> None:
    """Global log in time order (a file read late still lands at its time); an entry with no time goes last."""
    t = ts if ts is not None else (s.last_ts or 0.0)
    if not s.log or t >= s.log[-1][0]:
        s.log.append((t, u.id, text))
    else:
        s.log.insert(bisect.bisect_right([e[0] for e in s.log], t), (t, u.id, text))
    if len(s.log) > LOG_MAX:
        del s.log[0]
    u.log.append((ts, text))


def _touch(u: Unit, ts) -> None:
    if ts is not None and (u.last_activity is None or ts > u.last_activity):
        u.last_activity = ts


def _road(s: State, parent: str, child: str, kind: str = "spawn") -> None:
    r = (parent, child, kind)
    if r not in s.roads:
        s.roads.append(r)


def _int(x) -> int | None:
    f = num(x)
    return int(f) if f is not None and f >= 0 else None


def new_state() -> State:
    return State()


def apply(s: State, ev: dict) -> State:
    """Apply one event to the state. Deterministic, no I/O. Bad fields are ignored, never raised."""
    key = ev.get("key")
    if key is not None:
        if key in s.seen:
            s.duplicates += 1
            return s
        if len(s.seen) >= SEEN_MAX:
            s.seen.clear()
        s.seen.add(key)
    k, uid, ts = ev.get("k"), ev.get("u"), num(ev.get("ts"))
    if not isinstance(uid, str) or not uid or (uid in s.dropped and k != "drop"):
        return s
    s.events += 1
    s.version += 1
    if ts is not None and (s.last_ts is None or ts > s.last_ts):
        s.last_ts = ts
    if k == "session":
        s.main = uid
        u = _unit(s, uid)
        u.role, u.kind, u.raw_state = "main", "main", u.raw_state or "running"
        u.cwd = ev.get("cwd") or u.cwd
        u.created = u.created or ts
        _touch(u, ts)
        _log(s, u, ts, "session start")
        return s
    if k == "drop":
        # the feed found that this job belongs to another session: remove every trace of it and its descendants
        if uid != s.main:
            gone, todo = set(), [uid]
            while todo:
                x = todo.pop()
                if x in gone or x == s.main:
                    continue
                gone.add(x)
                todo.extend(c.id for c in s.units.values() if c.parent == x)
                todo.extend(r[1] for r in s.roads if r[0] == x)
            s.dropped |= gone
            for x in gone:
                s.units.pop(x, None)
            s.roads[:] = [r for r in s.roads if r[0] not in gone and r[1] not in gone]
            kept = [p for p in s.packets if p[1] not in gone and p[2] not in gone]
            s.packets.clear()
            s.packets.extend(kept)
            s.log[:] = [x for x in s.log if x[1] not in gone]
        return s
    u = _unit(s, uid)
    if k == "model":
        u.model, u.provider = ev.get("model") or u.model, ev.get("provider") or u.provider
    elif k == "spawn":
        child = ev.get("child")
        if isinstance(child, str) and child and child != uid and child not in s.dropped:
            c = _unit(s, child)
            if c.parent is None:
                c.parent = uid
            c.created = c.created or ts
            c.raw_state = c.raw_state or "queued"
            _road(s, uid, child)
            s.packets.append((ts, uid, child, "s>"))
            _touch(u, ts)
            _log(s, u, ts, f"spawn -> {short(child)}")
    elif k == "meta":
        _meta(s, u, ev.get("f") or {}, ts)
    elif k == "tool_start":
        call = ev.get("call") or f"anon{s.events}"
        tool = str(ev.get("tool") or "?")
        u.open_tools[call] = (tool, ts, ev.get("detail"))
        u.last_tool = tool
        u.error_open = False
        u.owner_wait = False
        _touch(u, ts)
        if tool not in WAIT_TOOLS:
            s.packets.append((ts, uid, None, "t>"))
        _log(s, u, ts, f"tool {tool}" + (f" {ev['detail']}" if ev.get("detail") else ""))
    elif k == "tool_end":
        call = ev.get("call")
        got = u.open_tools.pop(call, None)
        tool = got[0] if got else str(ev.get("tool") or "?")
        _touch(u, ts)
        if ev.get("error"):
            _log(s, u, ts, f"tool {tool} error")
    elif k == "msg":
        _msg(s, u, ev, ts)
    elif k == "user":
        u.owner_wait = False
        u.error_open = False
        _touch(u, ts)
        _log(s, u, ts, "owner message")
    elif k == "turn_end":
        u.owner_wait = bool(ev.get("idle"))
        _touch(u, ts)
    elif k == "compaction":
        u.compact_ts, u.compactions = ts, u.compactions + 1
        _touch(u, ts)
        _log(s, u, ts, "compaction")
    elif k == "stop":
        u.stopped, u.stop_ts = bool(ev.get("stopped")), ts
        _log(s, u, ts, "owner STOP" if u.stopped else "STOP cleared")
    elif k == "retry":
        u.error_open, u.error_count = True, u.error_count + 1
        u.last_error, u.error_ts = _code(ev.get("error")), ts
        _touch(u, ts)
        _log(s, u, ts, f"retry {u.last_error}")
    elif k == "verdict":
        v = ev.get("verdict")
        if v in ("GO", "NO-GO"):
            u.verdict, u.verdict_ts = v, ts
            if u.parent:
                s.packets.append((ts, uid, u.parent, "+" if v == "GO" else "!"))
            _touch(u, ts)
            _log(s, u, ts, f"verdict {v}")
    elif k == "end":
        u.result_ts = u.result_ts or ts
        u.open_tools.clear()
        _touch(u, ts)
        _log(s, u, ts, "agent end")
    elif k == "result":
        # a done notice of a child, seen in the parent's session
        child = ev.get("child")
        if isinstance(child, str) and child and child not in s.dropped:
            c = _unit(s, child)
            if c.parent is None:
                c.parent = uid
                _road(s, uid, child)
            c.result_ts = c.result_ts or ts
            c.delivered_ts = c.delivered_ts or ts
            s.packets.append((ts, child, uid, "<r"))
            _touch(u, ts)
            _log(s, u, ts, f"result <- {short(child)}")
    return s


def _code(text) -> str:
    t = str(text or "")
    tl = t.lower()
    for code in ("429", "502", "503", "500", "529"):
        if code in t:
            return code
    if "timeout" in tl or "timed out" in tl:
        return "timeout"
    if "rate" in tl and "limit" in tl:
        return "429"
    return "error"


def _msg(s: State, u: Unit, ev: dict, ts) -> None:
    role = ev.get("role")
    _touch(u, ts)
    if role != "assistant":
        return
    u.turns_ev += 1
    if ev.get("model"):
        u.model = ev["model"]
    if ev.get("provider"):
        u.provider = ev["provider"]
    c = num(ev.get("cost"))
    if c is not None and c >= 0:
        u.cost_ev += c
    for name in ("tok_in", "tok_out", "tok_cache"):
        v = _int(ev.get(name))
        if v is not None:
            setattr(u, name, getattr(u, name) + v)
            u.tok_seen = True
    if ev.get("stop_reason") == "error":
        u.error_open, u.error_count = True, u.error_count + 1
        u.last_error, u.error_ts = _code(ev.get("error")), ts
        _log(s, u, ts, f"error {u.last_error}")
    else:
        u.error_open = False
        u.owner_wait = ev.get("stop_reason") in ("stop", "end_turn", "length") and u.role == "main"


_META_STR = ("role", "kind", "model", "provider", "reason", "cwd", "repo", "branch", "head", "arm", "xclass", "last_tool")


def _meta(s: State, u: Unit, f: dict, ts) -> None:
    if not isinstance(f, dict):
        return
    for name in _META_STR:
        v = f.get(name)
        if isinstance(v, str) and v:
            setattr(u, name, v[:300])
    parent = f.get("parent")
    if isinstance(parent, str) and parent and u.parent is None and parent != u.id and parent not in s.dropped:
        u.parent = parent
        _unit(s, parent)
        _road(s, parent, u.id)
    st = f.get("state")
    if isinstance(st, str) and st and st != u.raw_state:
        before = u.raw_state
        u.raw_state = st
        if before is not None or st not in ("queued",):
            _log(s, u, ts, f"state {st}" + (f" ({u.reason})" if u.reason and st in FINAL else ""))
        if st in FINAL:
            u.open_tools.clear()
            if u.parent:
                s.packets.append((ts, u.id, u.parent, "<r"))
        _touch(u, ts)
    cost = num(f.get("cost"))
    if cost is not None and cost >= 0:
        if u.cost_meta is not None and cost > u.cost_meta:
            _touch(u, ts)
        u.cost_meta = cost
    mc = num(f.get("max_cost"))
    u.max_cost = mc if mc is not None and mc > 0 else u.max_cost
    turns = _int(f.get("turns"))
    if turns is not None:
        if u.turns_meta is not None and turns > u.turns_meta:
            _touch(u, ts)
        u.turns_meta = turns
    for name in ("tok_in", "tok_out"):
        v = _int(f.get(name))
        if v is not None and v >= getattr(u, name):
            setattr(u, name, v)
            u.tok_seen = True
    for name in ("created", "started", "ended"):
        v = num(f.get(name))
        if v is not None and v > 0:
            setattr(u, name, v)
    le = num(f.get("last_event"))
    if le is not None and le > 0:
        _touch(u, le)
    d = num(f.get("delivered"))
    if d is not None and d > 0 and u.delivered_ts is None:
        u.delivered_ts = d


# ---- derived views (pure) ------------------------------------------------------------------------------------

def unit_state(u: Unit) -> str:
    """One state word. Precedence: STOP, terminal result, error, active tool, wait, running, queued, unknown."""
    raw = u.raw_state or ""
    if u.stopped:
        return "STOP"
    if raw == "killed(cost)":
        return "CAP"
    if raw == "killed":
        return "STOP"
    if raw == "failed" or raw.startswith("timed_out"):
        return "FAIL"
    if raw == "done":
        return "OK"
    if u.error_open:
        return "ERR"
    if raw.startswith("queued"):
        return "QUEUE"
    if u.open_tools:
        names = [t[0] for t in u.open_tools.values()]
        return "WAIT" if all(n in WAIT_TOOLS for n in names) else "TOOL"
    if u.owner_wait:
        return "WAIT"
    if raw == "running":
        return "RUN"
    return "UNKNOWN"


def current_tool(u: Unit) -> str | None:
    if u.open_tools:
        tool, _ts, detail = list(u.open_tools.values())[-1]
        return f"{tool} {detail}" if detail else tool
    return None


def wait_reason(u: Unit) -> str | None:
    for tool, _ts, detail in u.open_tools.values():
        if tool in WAIT_TOOLS:
            return f"{tool} {detail}" if detail else tool
    if u.owner_wait:
        return "owner"
    return None


def children(s: State, uid: str) -> list[str]:
    out = [u.id for u in s.units.values() if u.parent == uid]
    return sorted(out, key=lambda i: (s.units[i].created or 0, s.units[i].order))


def tree(s: State) -> list[tuple[str, int, bool]]:
    """Units in map order: (id, depth, last child). Main first; units with no linked parent come last (depth 0)."""
    out, done = [], set()

    def walk(uid: str, depth: int, last: bool) -> None:
        if uid in done:
            return
        done.add(uid)
        out.append((uid, depth, last))
        kids = [k for k in children(s, uid) if k not in done]
        for i, kid in enumerate(kids):
            walk(kid, depth + 1, i == len(kids) - 1)

    if s.main:
        walk(s.main, 0, True)
    for uid in list(s.units):
        if uid not in done and (s.units[uid].parent is None or s.units[uid].parent not in s.units):
            walk(uid, 0, True)
    for uid in list(s.units):
        if uid not in done:
            walk(uid, 0, True)
    return out


def totals(s: State) -> dict:
    """Session resources. Job USD and main USD stay separate (accounting scope of main vs jobs is unknown)."""
    main = s.units.get(s.main) if s.main else None
    jobs = [u for u in s.units.values() if u.role != "main"]
    counts = {k: 0 for k in STATES}
    for u in s.units.values():
        counts[unit_state(u)] += 1
    return {
        "main_usd": main.cost if main else None,
        "jobs_usd": sum(u.cost or 0.0 for u in jobs),
        "jobs": len(jobs),
        "tok_in": sum(u.tok_in for u in s.units.values()),
        "tok_out": sum(u.tok_out for u in s.units.values()),
        "tok_seen": any(u.tok_seen for u in s.units.values()),
        "counts": counts,
    }


def alerts(s: State, now: float | None) -> list[Alert]:
    """Alerts sorted by priority (STOP, NO-GO, CAP, BUDGET, QUIET, TOOL, ERROR), then newest first."""
    out: list[Alert] = []
    gos = _go_index(s)
    for u in s.units.values():
        sid = short(u.id)
        st = unit_state(u)
        if u.stopped:
            out.append(Alert("critical", "STOP", u.id, f"STOP {sid} owner STOP", u.stop_ts))
        if u.verdict == "NO-GO":
            if _nogo_cleared(u, gos, now) is None:
                tgt = f"{_base(u.repo or u.cwd)}:{u.branch}" if u.branch else "target ?"
                out.append(Alert("critical", "NO-GO", u.id, f"NO-GO {sid} -> {tgt}", u.verdict_ts))
        cost, cap = u.cost, u.max_cost
        if st == "CAP" or (cost is not None and cap and cost >= cap):
            exc = f" excess ${cost - cap:.2f}" if cost is not None and cap and cost >= cap else ""
            out.append(Alert("critical", "CAP", u.id, f"CAP {sid} {money(cost)}/{money(cap)}{exc}",
                             u.ended or u.last_activity))
        elif cost is not None and cap and cost / cap >= BUDGET_WARN and st not in ("OK", "FAIL", "STOP"):
            out.append(Alert("caution", "BUDGET", u.id,
                             f"BUDGET {sid} {cost / cap:.0%} left {money(cap - cost)}", u.last_activity))
        if now is not None and st in ("RUN", "TOOL") and u.role != "main":
            age = now - u.last_activity if u.last_activity is not None else None
            if age is not None and age > QUIET_S:
                tool = current_tool(u) or "none"
                out.append(Alert("caution", "QUIET", u.id, f"QUIET {sid} last activity {age:.0f}s tool {tool[:20]}",
                                 u.last_activity))
        if now is not None and st == "TOOL":
            for tool, t0, _d in u.open_tools.values():
                if tool not in WAIT_TOOLS and t0 is not None and now - t0 > TOOL_S:
                    out.append(Alert("caution", "TOOL", u.id, f"TOOL WAIT {sid} {tool} {now - t0:.0f}s", t0))
                    break
        if st in ("ERR", "FAIL"):
            why = u.last_error if st == "ERR" else (u.raw_state or "failed")
            n = f" x{u.error_count}" if u.error_count > 1 else ""
            out.append(Alert("caution", "ERROR", u.id, f"ERROR {sid} {why}{n}", u.error_ts or u.ended))
    out.sort(key=lambda a: (_ALERT_RANK[a.kind], -(a.ts or 0.0)))
    return out


def _place(u: Unit) -> tuple | None:
    """(cwd, branch) of a unit for the NO-GO/GO match; the repo when the cwd is not known."""
    w = u.cwd or u.repo
    return (w, u.branch) if w else None


def _go_index(s: State) -> dict:
    """(cwd, branch) -> (time, unit id) of the newest GO verdict there."""
    out: dict = {}
    for u in s.units.values():
        k = _place(u)
        if u.verdict == "GO" and k and u.verdict_ts is not None:
            if k not in out or u.verdict_ts > out[k][0]:
                out[k] = (u.verdict_ts, u.id)
    return out


def _nogo_cleared(u: Unit, gos: dict, now: float | None) -> tuple | None:
    """(time, reason) when the NO-GO of ``u`` is cleared, else None. Cleared: a later GO in the same cwd and branch,
    or the parent got the result more than NOGO_CLEAR_S ago (at the exact value it stays)."""
    k = _place(u)
    later = gos.get(k) if k else None
    if later and u.verdict_ts is not None and later[0] > u.verdict_ts:
        return later[0], f"later GO {short(later[1])}"
    d = u.delivered_ts
    if d is not None and now is not None and now - d > NOGO_CLEAR_S:
        return d + NOGO_CLEAR_S, "delivered 2h ago"
    return None


def cleared_log(s: State, now: float | None) -> list[tuple]:
    """Log lines (ts, unit, text) of the NO-GO alerts that are cleared. The view merges them into the log."""
    gos = _go_index(s)
    out = []
    for u in s.units.values():
        if u.verdict == "NO-GO":
            c = _nogo_cleared(u, gos, now)
            if c is not None:
                out.append((c[0], u.id, f"NO-GO cleared ({c[1]})"))
    return out


LIVE = frozenset({"RUN", "TOOL", "WAIT", "ERR", "QUEUE"})


def needs_unit(s: State, u: Unit, alert_units: set) -> bool:
    """A unit that needs the owner: an active STOP or NO-GO alert on the map, or an item that
    ``agent_inbox.collect`` counts as needs (``s.needs``; the arena does not copy that rule)."""
    return u.id in alert_units or (s.needs is not None and u.id in s.needs)


def older(s: State, now: float | None) -> set:
    """Ids that the default map folds: not main, not running, not needs, ended more than RECENT_S ago.
    The ancestors of a shown unit stay shown. With no time known, or no needs result (``s.needs`` None),
    nothing folds."""
    now = now if now is not None else s.last_ts
    if now is None or s.needs is None:
        return set()
    al = {a.unit for a in alerts(s, now) if a.kind in ("STOP", "NO-GO")}
    keep = set()
    for u in s.units.values():
        st = unit_state(u)
        t = u.ended or u.result_ts or u.last_activity or u.created
        if (u.id == s.main or u.role == "main" or needs_unit(s, u, al)
                or (st in LIVE and u.result_ts is None)
                or t is None or now - t <= RECENT_S):
            keep.add(u.id)
    for uid in list(keep):
        seen = set()
        p = s.units[uid].parent
        while p and p in s.units and p not in seen:
            seen.add(p)
            keep.add(p)
            p = s.units[p].parent
    return {uid for uid in s.units if uid not in keep}


def alert_counts(al: list[Alert]) -> dict:
    c = {k: 0 for k in ALERT_KINDS}
    for a in al:
        c[a.kind] += 1
    return c


def _base(path: str | None) -> str:
    if not path:
        return "?"
    p = path.rstrip("/")
    if p.endswith("/.git"):
        p = p[:-5]
    return p.rsplit("/", 1)[-1] or p


def tile(u: Unit) -> str:
    """Home tile: the base name of the cwd (worktree); '?' when unknown."""
    return _base(u.cwd)


def money(x: float | None) -> str:
    return "?" if x is None else f"${x:.2f}"


def recent_packets(s: State, now: float | None) -> dict:
    """Unit id -> newest packet label that touches it within PACKET_S of now."""
    out: dict = {}
    if now is None:
        return out
    for ts, src, dst, label in s.packets:
        if ts is None or not (0 <= now - ts <= PACKET_S):
            continue
        for uid in (src, dst):
            if uid:
                out[uid] = label
    return out
