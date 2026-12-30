"""Arena view: pure key handling and pure rendering. No I/O; the caller prints the result.

``handle_key(view, key, state, now)`` returns a new View. ``render(state, view, width, height, now, ...)`` returns
a rich Group of exactly ``height`` lines, each at most ``width`` cells.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, replace

from rich.console import Group
from rich.text import Text

from . import model as M

ROLE_CYCLE = ("all", "main", "scout", "worker", "reviewer", "xval")
STATE_CYCLE = ("all", "running", "waiting", "failed")
STATE_GROUP = {"running": {"RUN", "TOOL", "QUEUE"}, "waiting": {"WAIT"}, "failed": {"FAIL", "ERR", "CAP", "STOP"}}
MIN_W, MIN_H = 80, 24
WIDE_W, WIDE_H = 140, 40
KEYS_LINE = ("space pause  j/k move  tab alert  enter detail  e events  r role  f state  +/- zoom  a alerts  "
             "A all  ? help  q quit")
HELP = [
    "KEYS (the view is read-only: no key starts, stops or changes an agent)",
    "space    pause or resume the display; reading and alerts continue",
    "j k ↓ ↑  move the focus to the next or previous unit",
    "tab      move the focus to the next unit with an alert",
    "enter e  open or close the detail of the focused unit (last 5 events)",
    "r        role filter: all, main, scout, worker, reviewer, xval",
    "f        state filter: all, running, waiting, failed",
    "+ -      zoom: 0 count only, 1 one line per unit, 2 two lines per unit",
    "a        alerts view: all alerts, also the hidden ones",
    "A        show all units, also the older ended ones (default: running, needs, ended in the last 30 min)",
    "0        reset filter, zoom and focus",
    "? h      this help; any key closes it",
    "q ctrl-c quit the view; the sessions keep running",
    "",
    "ROLES C Commander  B Builder (worker)  S Scout  R Guardian (reviewer)  X Challenger (xval)  ? Unknown",
    "FAMILY /A Claude  /O GPT  /L local  /? unknown",
    "STATES ▶ o RUN  » t TOOL  … : WAIT  · . QUEUE  ✓ + OK  ✗ x FAIL  ■ $ CAP  # STOP  ! ERR  ? UNKNOWN",
    "MARKS  s> spawn  t> tool  <r result  + GO  ! NO-GO (shown for 1 s on the road)",
]


@dataclass(frozen=True)
class View:
    paused: bool = False
    focus: str | None = None
    detail: bool = False
    role: str = "all"
    state: str = "all"
    zoom: int = 1
    help: bool = False
    alerts_only: bool = False
    show_all: bool = False
    quit: bool = False


def visible(s: M.State, v: View, now: float | None = None) -> list[tuple[str, int, bool]]:
    """Map rows after the filters. Without ``show_all`` the older ended units (``M.older``) fold away."""
    out = []
    old = set() if v.show_all else M.older(s, now)
    for uid, depth, last in M.tree(s):
        if uid in old:
            continue
        u = s.units[uid]
        if v.role != "all" and u.role != v.role and not (v.role == "main" and u.role == "coordinator"):
            continue
        if v.state != "all" and M.unit_state(u) not in STATE_GROUP[v.state]:
            continue
        out.append((uid, depth, last))
    return out


def _focus(s: M.State, v: View, rows: list) -> str | None:
    ids = [r[0] for r in rows]
    if v.focus in ids:
        return v.focus
    return ids[0] if ids else None


def handle_key(v: View, key: str, s: M.State, now: float | None = None) -> View:
    """Pure key handler: the new View for one key. Unknown keys change nothing."""
    if v.help:
        return replace(v, help=False, quit=key in ("q", "ctrl-c"))
    if key in ("q", "ctrl-c"):
        return replace(v, quit=True)
    if key in (" ", "space"):
        return replace(v, paused=not v.paused)
    if key in ("?", "h"):
        return replace(v, help=True)
    if key == "a":
        return replace(v, alerts_only=not v.alerts_only, detail=False)
    if key == "A":
        return replace(v, show_all=not v.show_all)
    if key in ("enter", "e"):
        return replace(v, detail=not v.detail, alerts_only=False)
    if key == "r":
        return replace(v, role=ROLE_CYCLE[(ROLE_CYCLE.index(v.role) + 1) % len(ROLE_CYCLE)])
    if key == "f":
        return replace(v, state=STATE_CYCLE[(STATE_CYCLE.index(v.state) + 1) % len(STATE_CYCLE)])
    if key == "+":
        return replace(v, zoom=min(2, v.zoom + 1))
    if key == "-":
        return replace(v, zoom=max(0, v.zoom - 1))
    if key == "0":
        return View(paused=v.paused, show_all=v.show_all)
    rows = visible(s, v, now)
    ids = [r[0] for r in rows]
    if not ids:
        return v
    cur = _focus(s, v, rows)
    i = ids.index(cur) if cur in ids else 0
    if key in ("j", "down"):
        return replace(v, focus=ids[min(len(ids) - 1, i + 1)])
    if key in ("k", "up"):
        return replace(v, focus=ids[max(0, i - 1)])
    if key == "tab":
        al = {a.unit for a in M.alerts(s, now if now is not None else s.last_ts)}
        cand = [x for x in ids[i + 1:] + ids[:i + 1] if x in al]
        return replace(v, focus=cand[0]) if cand else v
    return v


# ---- formatting helpers -----------------------------------------------------------------------------------------

def age(sec: float | None) -> str:
    if sec is None or sec != sec:
        return "?"
    sec = max(0.0, sec)
    if sec < 10:
        return f"{sec:.1f}s"
    if sec < 120:
        return f"{sec:.0f}s"
    if sec < 7200:
        return f"{sec / 60:.0f}m"
    if sec < 172800:
        return f"{sec / 3600:.0f}h"
    return f"{sec / 86400:.0f}d"


def span(sec: float | None) -> str:
    if sec is None or sec < 0:
        return "?"
    h, rem = divmod(int(sec), 3600)
    return f"{h}h{rem // 60:02d}m"


def clock(ts: float | None) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts)) if ts else "--:--:--"


def tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    if n >= 1000:
        return f"{n / 1e3:.1f}k"
    return str(n)


def short_model(m: str | None) -> str:
    if not m:
        return "?"
    for p in ("it-entra-", "anthropic/", "openai/"):
        if m.startswith(p):
            m = m[len(p):]
    return m


def _fit(t: Text, width: int) -> Text:
    t.truncate(width, overflow="crop")
    if t.cell_len < width:
        t.pad_right(width - t.cell_len)
    return t


def _map_title(b: M.State, v: View, rows: list) -> str:
    c = M.totals(b)["counts"]
    return (f"MAP {len(rows)}/{len(b.units)} run {c['RUN'] + c['TOOL']} wait {c['WAIT']} "
            f"fail {c['FAIL'] + c['ERR'] + c['CAP']} | role={v.role} state={v.state} zoom {v.zoom}")


def _rule(title: str, width: int, ascii_: bool) -> Text:
    ch = "-" if ascii_ else "─"
    head = f"{ch * 2} {title} "
    return Text(head + ch * max(0, width - len(head)), style="dim")


def _sglyph(st: str, ascii_: bool) -> tuple[str, str, str]:
    g, a, word, color = M.STATES[st]
    return (a if ascii_ else g), word, color


# ---- parts ------------------------------------------------------------------------------------------------------

def _header(s: M.State, v: View, width: int, now: float | None, mode: str, feed_age: float | None,
            al: list) -> list[Text]:
    t = M.totals(s)
    h1 = Text()
    h1.append("ARENA ", style="bold")
    h1.append(s.main or "?")
    h1.append(f"  {mode}", style="bold")
    if v.paused:
        h1.append("  DISPLAY PAUSED", style="bold reverse")
    h1.append(f"  feed {age(feed_age)}" if feed_age is not None else "  feed ?")
    h1.append("  VIEW ONLY")
    main = s.units.get(s.main) if s.main else None
    elapsed = (now - main.created) if (main and main.created and now) else None
    c = t["counts"]
    tokens = f"TOK in {tok(t['tok_in'])} out {tok(t['tok_out'])}" if t["tok_seen"] else "TOK ?"
    h2 = Text()
    h2.append(f"ALERTS {len(al)}", style="bold" if al else "")
    h2.append(f" | USD main {M.money(t['main_usd'])} jobs ${t['jobs_usd']:.2f} cap ? | {tokens} | TIME {span(elapsed)}")
    return [_fit(h1, width), _fit(h2, width)]


def _alert_line(a: M.Alert, now: float | None, width: int) -> Text:
    t = Text()
    if a.sev == "critical":
        t.append("! CRITICAL ", style="bold red")
    else:
        t.append("! CAUTION  ", style="bold yellow")
    t.append(a.text)
    seen = f"  seen {age(now - a.ts)} ago" if (now is not None and a.ts) else "  seen ?"
    room = width - t.cell_len - len(seen)
    if room > 0:
        t.append(" " * room)
    t.append(seen, style="dim")
    return _fit(t, width)


def _alerts(al: list, n: int, width: int, now: float | None) -> list[Text]:
    lines = [_alert_line(a, now, width) for a in al[:n]]
    if not al:
        lines.append(_fit(Text("no alerts", style="dim"), width))
    while len(lines) < n:
        lines.append(_fit(Text(""), width))
    cnt = M.alert_counts(al)
    hidden = max(0, len(al) - n)
    c = Text("COUNTS " + " ".join(f"{k} {cnt[k]}" for k in M.ALERT_KINDS) + f" | hidden {hidden} (a)")
    return lines + [_fit(c, width)]


def prefixes(rows: list, ascii_: bool) -> dict:
    """Tree connectors for each row: "│ " for an open ancestor, "├─" or "└─" for the row (depth capped at 4)."""
    out, open_ = {}, []
    v, sp, mid, end = ("|", "  ", "|-", "`-") if ascii_ else ("│", "  ", "├─", "└─")
    for uid, depth, last in rows:
        del open_[max(0, depth - 1):]
        if depth == 0:
            out[uid] = ""
            continue
        d = min(depth, 4)
        out[uid] = "".join((v + " ") if o else sp for o in open_[:d - 1]) + (end if last else mid)
        open_.append(not last)
    return out


def _unit_line(s: M.State, uid: str, prefix: str, focus: bool, width: int, packets: dict, pw: int = 0,
               ascii_: bool = False) -> Text:
    u = s.units[uid]
    st = M.unit_state(u)
    g, word, color = _sglyph(st, ascii_)
    rg, _rword, rcolor = u.role_glyph
    fam = u.family
    t = Text()
    t.append(">" if focus else " ", style="bold")
    label = packets.get(uid)
    if label and prefix:
        prefix = prefix[:-2] + label          # a message marker on the road into this unit
    elif label:
        prefix = label + " "
    fill = "-" if ascii_ else "─"
    prefix = prefix + (fill if prefix.endswith(("─", "-")) else " ") * (pw - len(prefix))
    t.append(prefix, style="dim")
    t.append(rg, style=f"bold {rcolor}")
    t.append("/")
    t.append(fam, style=M.FAMILY_COLOR.get(fam, "default"))
    t.append(f" {M.short(uid):<8} ")
    t.append(f"{g} {word:<7}", style=color if color != "default" else "")
    t.append(f" {short_model(u.model)[:18]:<18}")
    cost = M.money(u.cost) + (f"/{u.max_cost:.2f}" if u.max_cost else "")
    t.append(f" {cost:>12}")
    extra = M.current_tool(u) if st in ("TOOL", "WAIT") else None
    if st == "WAIT":
        extra = M.wait_reason(u)
    if u.verdict:
        t.append(f" {u.verdict}", style="bold green" if u.verdict == "GO" else "bold red")
    if u.compact_ts and s.last_ts and s.last_ts - u.compact_ts < 2:
        t.append(" []")
    t.append(f" {extra or M.tile(u)}")
    if focus:
        t.stylize("reverse")
    return _fit(t, width)


def _unit_more(u: M.Unit, depth: int, width: int) -> Text:
    pad = " " * (3 + 2 * min(depth, 4))
    tk = f"in {tok(u.tok_in)} out {tok(u.tok_out)}" if u.tok_seen else "?"
    return _fit(Text(f"{pad}tile {M.tile(u)} | turns {u.turns} | tok {tk} | parent {M.short(u.parent)}"
                     f" | {u.raw_state or '?'}", style="dim"), width)


def _map(s: M.State, v: View, rows: list, n: int, width: int, ascii_: bool, now: float | None) -> list[Text]:
    if v.zoom == 0:
        c = M.totals(s)["counts"]
        line = Text(f"units {len(s.units)}: " + " ".join(f"{k} {c[k]}" for k in M.STATES if c[k]))
        return [_fit(line, width)] + [_fit(Text(""), width) for _ in range(n - 1)]
    n_old = 0 if v.show_all else len(M.older(s, now))
    fold = [_fit(Text(f"{n_old} older (A: show all)", style="dim"), width)] if n_old and n > 1 else []
    n -= len(fold)
    focus = _focus(s, v, rows)
    per = 2 if v.zoom == 2 else 1
    cap = max(1, n // per)
    ids = [r[0] for r in rows]
    fi = ids.index(focus) if focus in ids else 0
    start = min(max(0, fi - cap // 2), max(0, len(rows) - cap))
    packets = M.recent_packets(s, now)
    shown = rows[start:start + cap]
    pre = prefixes(rows, ascii_)
    pw = max([len(pre[u]) + (3 if packets.get(u) and not pre[u] else 0) for u, _d, _l in shown] or [0])
    out: list[Text] = []
    for uid, depth, last in shown:
        out.append(_unit_line(s, uid, pre[uid], uid == focus, width, packets, pw, ascii_))
        if per == 2:
            out.append(_unit_more(s.units[uid], depth, width))
    if not rows:
        out.append(_fit(Text("no unit matches the filter (0 resets)", style="dim"), width))
    out = out[:n] + fold
    while len(out) < n + len(fold):
        out.append(_fit(Text(""), width))
    return out


def card(s: M.State, uid: str | None) -> list[str]:
    """The unit card as plain lines (full id, role, model, state, tool, place, resources)."""
    if not uid or uid not in s.units:
        return ["no unit selected"]
    u = s.units[uid]
    st = M.unit_state(u)
    _g, rword, _c = u.role_glyph
    tk = f"in {tok(u.tok_in)} out {tok(u.tok_out)} cache {tok(u.tok_cache)}" if u.tok_seen else "?"
    cap = f"{u.max_cost:.2f}" if u.max_cost else "?"
    errs = f"{u.error_count} last {u.last_error}" if u.error_count else "0"
    return [
        f"{u.id} {rword}/{u.role} family {u.family} | model {u.model or '?'} | state {st} ({u.raw_state or '?'})"
        + (f" {u.reason}" if u.reason else ""),
        f"tool {M.current_tool(u) or u.last_tool or '-'} | wait {M.wait_reason(u) or '-'} | turns {u.turns}"
        f" | arm {u.arm or '?'}" + (f" | {u.xclass}" if u.xclass else ""),
        f"USD {M.money(u.cost)}/{cap} | TOK {tk} | errors {errs} | compactions {u.compactions}",
        f"cwd {u.cwd or '?'} | repo {M._base(u.repo)}" + (f" {u.branch}" if u.branch else ""),
        f"parent {u.parent or '-'} | verdict {u.verdict or '-'} | kids {len(M.children(s, u.id))}"
        f" | last activity {clock(u.last_activity)}",
    ]


def _events_of(s: M.State, uid: str | None, n: int) -> list[str]:
    if not uid or uid not in s.units:
        return []
    return [f"{clock(ts)} {txt}" for ts, txt in list(s.units[uid].log)[-n:]]


def _log_lines(s: M.State, n: int, width: int, now: float | None = None) -> list[Text]:
    """The newest ``n`` log entries. A cleared NO-GO alert moves here (``M.cleared_log``)."""
    items = sorted(list(s.log)[-n:] + M.cleared_log(s, now), key=lambda e: e[0])[-n:]
    out = [_fit(Text(f"{clock(ts)} {M.short(uid)} {txt}"), width) for ts, uid, txt in items]
    while len(out) < n:
        out.insert(0, _fit(Text(""), width))
    return out


def _overlay(s: M.State, v: View, rows: list, al: list, n: int, width: int, now: float | None) -> list[Text] | None:
    if v.help:
        lines = HELP
    elif v.alerts_only:
        lines = [_alert_line(a, now, width) for a in al] or [_fit(Text("no alerts"), width)]
        return (lines + [_fit(Text(""), width)] * n)[:n]
    elif v.detail:
        f = _focus(s, v, rows)
        lines = card(s, f) + ["", "LAST 5 EVENTS"] + (_events_of(s, f, 5) or ["none"])
    else:
        return None
    out = [_fit(Text(x), width) for x in lines[:n]]
    while len(out) < n:
        out.append(_fit(Text(""), width))
    return out


# ---- frame ------------------------------------------------------------------------------------------------------

def render_lines(s: M.State, v: View, width: int, height: int, now: float | None, *, ascii_: bool = False,
                 mode: str = "LIVE", feed_age: float | None = None, body: M.State | None = None) -> list[Text]:
    """All lines of one frame. ``body`` is the frozen state while the display pauses (map, card, log);
    the header and the alerts always use the live state ``s``."""
    if width < MIN_W or height < MIN_H:
        return [Text(f"Terminal too small: need {MIN_W}x{MIN_H}, have {width}x{height}")[:width]]
    b = body or s
    al = M.alerts(s, now)
    rows = visible(b, v, now)
    if width >= WIDE_W and height >= WIDE_H:
        return _wide(s, b, v, rows, al, width, height, now, ascii_, mode, feed_age)
    out = _header(s, v, width, now, mode, feed_age, al)
    out += _alerts(al, 2, width, now)
    out.append(_rule(_map_title(b, v, rows), width, ascii_))
    n_map = height - len(out) - 6
    out += _overlay(b, v, rows, al, n_map, width, now) or _map(b, v, rows, n_map, width, ascii_, now)
    out.append(_rule("SELECTED", width, ascii_))
    c = card(b, _focus(b, v, rows))
    out += [_fit(Text(x), width) for x in (c[:3] + ["", "", ""])[:3]]
    out += _log_lines(b, 1, width, now)
    out.append(_fit(Text(KEYS_LINE, style="dim"), width))
    return out


def _wide(s, b, v, rows, al, width, height, now, ascii_, mode, feed_age) -> list[Text]:
    out = _header(s, v, width, now, mode, feed_age, al)
    out += _alerts(al, 4, width, now)
    lw = int(width * 0.6)
    rw = width - lw - 1
    out.append(_rule(_map_title(b, v, rows), width, ascii_))
    n_body = height - len(out) - 8
    left = _overlay(b, v, rows, al, n_body, lw, now) or _map(b, v, rows, n_body, lw, ascii_, now)
    f = _focus(b, v, rows)
    right_txt = ["SELECTED UNIT"] + card(b, f) + ["", "LAST 5 EVENTS"] + (_events_of(b, f, 5) or ["none"])
    right_txt += ["", "ALERT LOG (newest first)"]
    right = [_fit(Text(x, style="bold" if x.isupper() and x else ""), rw) for x in right_txt]
    for a in sorted(al, key=lambda a: -(a.ts or 0.0)):
        right.append(_fit(Text(f"{clock(a.ts)} {a.text}"), rw))
    right = (right + [_fit(Text(""), rw)] * n_body)[:n_body]
    bar = "|" if ascii_ else "│"
    for i in range(n_body):
        line = Text()
        line.append_text(left[i])
        line.append(bar, style="dim")
        line.append_text(right[i])
        out.append(_fit(line, width))
    out.append(_rule("EVENT LOG", width, ascii_))
    out += _log_lines(b, 5, width, now)
    out.append(_fit(Text("C Commander B Builder S Scout R Guardian X Challenger ? Unknown | ▶ RUN » TOOL … WAIT ✓ OK "
                         "✗ FAIL ■ CAP # STOP ! ERR" if not ascii_ else
                         "C Commander B Builder S Scout R Guardian X Challenger ? Unknown | o RUN t TOOL : WAIT + OK "
                         "x FAIL $ CAP # STOP ! ERR", style="dim"), width))
    out.append(_fit(Text(KEYS_LINE, style="dim"), width))
    return out[:height]


def render(s: M.State, v: View, width: int, height: int, now: float | None, **kw) -> Group:
    return Group(*render_lines(s, v, width, height, now, **kw))
