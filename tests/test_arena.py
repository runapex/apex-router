"""apex-router arena: state model, tailer, lookup, feed, render, keys, replay, CLI. No real home path is read."""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest
from rich.console import Console

from apex_router.arena import cli as A
from apex_router.arena import model as M
from apex_router.arena import sources as S
from apex_router.arena import view as V
from apex_router.arena.view import View, handle_key, render, render_lines

MAIN = "0abc1234-0000-7000-8000-000000000001"
J1, J2, J3, J4 = "20260101000010-aaaa", "20260101000020-bbbb", "20260101000100-cccc", "20260101000200-dddd"
T0 = 1767225600.0          # 2026-01-01T00:00:00Z
SNAP = Path(__file__).parent / "fixtures" / "arena" / "frame_80x24.txt"


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}Z"


def jl(path: Path, rows: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def make_fixture(root: Path) -> tuple[Path, Path, Path]:
    """A finished session: main spawns a worker (J1) and an xval (J2); J1 spawns J3 (nested);
    J4 links to the main session only by meta.parentSession. Returns (sessions dir, router home, session file)."""
    sessions, home = root / "sessions", root / "router"
    sfile = sessions / "--srv-x-repo--" / f"2026-01-01T00-00-00-000Z_{MAIN}.jsonl"
    asst = lambda t, calls, cost=0.5, stop="toolUse": {  # noqa: E731
        "type": "message", "timestamp": iso(t), "message": {
            "role": "assistant", "model": "it-entra-claude-opus-5-5", "provider": "foundry", "stopReason": stop,
            "timestamp": int(t * 1000), "usage": {"input": 10, "output": 100, "cacheRead": 1000,
                                                  "cost": {"total": cost}},
            "content": [{"type": "toolCall", "id": c, "name": n, "arguments": a} for c, n, a in calls]}}
    res = lambda t, call, name, det=None: {  # noqa: E731
        "type": "message", "timestamp": iso(t), "message": {
            "role": "toolResult", "toolCallId": call, "toolName": name, "isError": False, "timestamp": int(t * 1000),
            "content": [{"type": "text", "text": "x"}], **({"details": det} if det else {})}}
    jl(sfile, [
        {"type": "session", "version": 3, "id": MAIN, "timestamp": iso(T0), "cwd": "/srv/x/repo"},
        {"type": "model_change", "timestamp": iso(T0 + 1), "provider": "foundry", "modelId": "it-entra-claude-opus-5-5"},
        {"type": "message", "timestamp": iso(T0 + 2), "message": {"role": "user", "content": "go",
                                                                  "timestamp": int((T0 + 2) * 1000)}},
        asst(T0 + 5, [("c1", "agent_spawn", {"agent": "worker", "task": "t"}),
                      ("c2", "agent_spawn", {"agent": "xval", "task": "t"})]),
        res(T0 + 10, "c1", "agent_spawn", {"id": J1}),
        res(T0 + 20, "c2", "agent_spawn", {"id": J2}),
        asst(T0 + 21, [("c3", "agent_wait", {"job_ids": [J1, J2], "timeout_s": 60})]),
        res(T0 + 300, "c3", "agent_wait"),
        {"type": "custom_message", "customType": "apex-agent-done", "timestamp": iso(T0 + 301),
         "content": f"Sub-agent job {J1} worker done · 290s"},
        asst(T0 + 302, [], cost=0.25, stop="stop"),
    ])
    jobs = home / "pi-jobs"

    def job(jid, meta, events=None, text=None):
        d = jobs / jid
        d.mkdir(parents=True, exist_ok=True)
        (d / "meta.json").write_text(json.dumps(meta))
        if events is not None:
            jl(d / "events.jsonl", events)
        if text is not None:
            (d / "events.jsonl").write_text(text)

    base = lambda jid, agent, kind, c, s, e, cost, extra=None: {  # noqa: E731
        "id": jid, "state": "done", "agent": agent, "kind": kind, "task": "secret brief", "cwd": "/srv/x/wt-" + agent,
        "argv": ["pi", "--provider", "foundry", "--model", "it-entra-claude-sonnet-5-5"] if kind == "pi"
        else ["apex-router", "xval", "-m", "it-entra-gpt-6-astra"],
        "created": int(c * 1000), "started": int(s * 1000), "ended": int(e * 1000), "max_cost": 4,
        "usage": {"turns": 2, "input": 20, "output": 300, "cost": cost}, **(extra or {})}
    job(J1, base(J1, "worker", "pi", T0 + 9, T0 + 10, T0 + 290, 1.5), [
        {"type": "session", "id": f"apexjob-{J1}", "timestamp": iso(T0 + 10), "cwd": "/srv/x/wt-worker"},
        {"type": "agent_start"},
        {"type": "message_end", "message": {"role": "assistant", "model": "it-entra-claude-sonnet-5-5",
                                            "provider": "foundry", "timestamp": int((T0 + 30) * 1000),
                                            "stopReason": "toolUse", "usage": {"input": 10, "output": 150,
                                                                               "cost": {"total": 0.75}}}},
        {"type": "tool_execution_start", "toolCallId": "t1", "toolName": "bash", "args": {"command": "ls"}},
        {"type": "message_update", "message": {"role": "assistant"}},
        {"type": "tool_execution_end", "toolCallId": "t1", "toolName": "bash", "isError": False},
        {"type": "tool_execution_start", "toolCallId": "t2", "toolName": "agent_spawn", "args": {"agent": "scout"}},
        {"type": "tool_execution_end", "toolCallId": "t2", "toolName": "agent_spawn", "isError": False,
         "result": {"details": {"id": J3}}},
        {"type": "message_end", "message": {"role": "assistant", "model": "it-entra-claude-sonnet-5-5",
                                            "timestamp": int((T0 + 280) * 1000), "stopReason": "stop",
                                            "usage": {"input": 10, "output": 150, "cost": {"total": 0.75}}}},
        {"type": "agent_end"},
    ])
    job(J2, base(J2, "xval", "xval", T0 + 19, T0 + 20, T0 + 200, 0,
                 {"repo": "/srv/x/repo/.git", "branch": "feat", "head": "abc"}),
        text="reading files\nVERDICT: NO-GO\nP1 missing test\n")
    job(J3, base(J3, "scout", "pi", T0 + 60, T0 + 61, T0 + 120, 0.2, {"parent_session_id": f"apexjob-{J1}"}), [])
    job(J4, base(J4, "reviewer", "pi", T0 + 120, T0 + 121, T0 + 250, 3.5,
                 {"parentSession": str(sfile), "state": "failed", "reason": "exit 1"}), [])
    # an unrelated job in the same folder must not join the map
    job("20260101000300-zzzz", base("20260101000300-zzzz", "worker", "pi", T0, T0, T0 + 5, 9.0,
                                    {"parent_session_id": "other-session"}), [])
    return sessions, home, sfile


def tree_files(root: Path) -> dict:
    return {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*")}


@pytest.fixture
def fx(tmp_path):
    return make_fixture(tmp_path)


@pytest.fixture
def utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def drained(fx) -> M.State:
    sessions, home, sfile = fx
    feed = S.Feed(sfile, S.jobs_dirs(home))
    st = M.new_state()
    for e in feed.drain():
        M.apply(st, e)
    feed.close()
    return st


# ---- state model ------------------------------------------------------------------------------------------------

def test_num_rejects_bad_numbers():
    assert M.num(10 ** 400) is None and M.num(float("nan")) is None and M.num(float("inf")) is None
    assert M.num(True) is None and M.num("1") is None and M.num(None) is None
    assert M.num(2) == 2.0 and M.num(1e16) is None


def test_reducer_spawn_tools_dedupe_and_precedence():
    st = M.new_state()
    M.apply(st, {"k": "session", "u": "m", "ts": 1.0})
    M.apply(st, {"k": "spawn", "u": "m", "child": J1, "ts": 2.0, "key": ("s", 0, 10, 0)})
    assert st.units[J1].parent == "m" and ("m", J1, "spawn") in st.roads and M.unit_state(st.units[J1]) == "QUEUE"
    M.apply(st, {"k": "meta", "u": J1, "ts": 3.0, "f": {"state": "running", "max_cost": 2, "role": "worker"}})
    assert M.unit_state(st.units[J1]) == "RUN"
    ev = {"k": "msg", "u": J1, "role": "assistant", "ts": 4.0, "cost": 0.5, "tok_in": 5, "tok_out": 7,
          "key": (J1, 0, 100, 0)}
    M.apply(st, ev)
    M.apply(st, dict(ev))                      # the same line again: no double count
    assert st.units[J1].cost == 0.5 and st.units[J1].turns == 1 and st.duplicates == 1
    M.apply(st, {"k": "tool_start", "u": J1, "call": "t", "tool": "bash", "ts": 5.0})
    assert M.unit_state(st.units[J1]) == "TOOL"
    M.apply(st, {"k": "tool_end", "u": J1, "call": "t", "ts": 6.0})
    M.apply(st, {"k": "tool_start", "u": J1, "call": "w", "tool": "agent_wait", "ts": 6.5, "detail": "bbbb"})
    assert M.unit_state(st.units[J1]) == "WAIT" and M.wait_reason(st.units[J1]) == "agent_wait bbbb"
    M.apply(st, {"k": "msg", "u": J1, "role": "assistant", "ts": 7.0, "stop_reason": "error", "error": "HTTP 429"})
    assert M.unit_state(st.units[J1]) == "ERR" and st.units[J1].last_error == "429"
    M.apply(st, {"k": "tool_start", "u": J1, "call": "x", "tool": "read", "ts": 8.0})   # explicit activity clears it
    assert M.unit_state(st.units[J1]) == "TOOL"
    M.apply(st, {"k": "meta", "u": J1, "ts": 9.0, "f": {"state": "killed(cost)", "cost": 2.5}})
    assert M.unit_state(st.units[J1]) == "CAP" and st.units[J1].cost == 2.5 and not st.units[J1].open_tools
    M.apply(st, {"k": "stop", "u": "m", "stopped": True, "ts": 10.0})
    assert M.unit_state(st.units["m"]) == "STOP"
    al = M.alerts(st, 10.0)
    assert [a.kind for a in al] == ["STOP", "CAP"]
    assert "excess $0.50" in al[1].text


def test_reducer_ignores_bad_fields():
    st = M.new_state()
    for ev in ({"k": "meta", "u": J1, "f": {"cost": 10 ** 400, "turns": float("nan"), "max_cost": -1}},
               {"k": "msg", "u": J1, "role": "assistant", "cost": float("inf"), "tok_in": "x"},
               {"k": "spawn", "u": J1, "child": None}, {"k": "x", "u": None}, {"k": "meta", "u": J1, "f": "bad"}):
        M.apply(st, ev)
    u = st.units[J1]
    assert u.cost is None and u.max_cost is None and u.turns == 1 and u.tok_in == 0


def test_alert_thresholds_exact_values_stay_closed():
    st = M.new_state()
    M.apply(st, {"k": "meta", "u": J1, "ts": 0.0, "f": {"state": "running", "max_cost": 10, "cost": 7.99,
                                                        "role": "worker", "last_event": 1000}})
    assert M.alerts(st, 1000.0 + M.QUIET_S) == []          # age exactly 120 s: no QUIET
    assert [a.kind for a in M.alerts(st, 1000.0 + M.QUIET_S + 0.001)] == ["QUIET"]
    assert M.alerts(st, 900.0) == []                       # a time in the future: no QUIET
    M.apply(st, {"k": "meta", "u": J1, "ts": 1000.0, "f": {"cost": 8.0}})
    assert [a.kind for a in M.alerts(st, 1000.0)] == ["BUDGET"]   # exactly 80 %
    M.apply(st, {"k": "meta", "u": J1, "ts": 1001.0, "f": {"cost": 10.0}})
    assert [a.kind for a in M.alerts(st, 1001.0)] == ["CAP"]      # exactly at the cap


def test_nogo_cleared_only_by_a_later_go_on_the_same_branch():
    st = M.new_state()
    for jid, v, t, br in ((J1, "NO-GO", 10.0, "feat"), (J2, "GO", 5.0, "feat"), (J3, "GO", 20.0, "other")):
        M.apply(st, {"k": "meta", "u": jid, "ts": t, "f": {"kind": "xval", "role": "xval", "state": "done",
                                                           "repo": "/srv/x/r/.git", "branch": br}})
        M.apply(st, {"k": "verdict", "u": jid, "verdict": v, "ts": t})
    assert [a.kind for a in M.alerts(st, 30.0)] == ["NO-GO"]
    M.apply(st, {"k": "meta", "u": J4, "ts": 30.0, "f": {"kind": "xval", "role": "xval", "state": "done",
                                                         "repo": "/srv/x/r/.git", "branch": "feat"}})
    M.apply(st, {"k": "verdict", "u": J4, "verdict": "GO", "ts": 30.0})
    assert M.alerts(st, 31.0) == []


# ---- tailer -----------------------------------------------------------------------------------------------------

def test_tailer_partial_lines_rotation_truncation_relocate(tmp_path):
    p = tmp_path / "a.jsonl"
    p.write_bytes(b'{"a":1}\n{"b":')
    t = S.Tailer(p)
    assert [ln for _k, ln in t.poll()] == [b'{"a":1}']
    with open(p, "ab") as f:
        f.write(b'2}\n')
    got = t.poll()
    assert [ln for _k, ln in got] == [b'{"b":2}'] and got[0][0] == (0, 8)
    # rotation: the old file gets a last line, moves away, and a new file starts
    with open(p, "ab") as f:
        f.write(b'{"c":3}\n')
    os.rename(p, tmp_path / "a.jsonl.1")
    p.write_bytes(b'{"d":4}\n')
    got = t.poll()                       # the rest of the old file first, then the new file from byte 0
    assert got == [((0, 16), b'{"c":3}'), ((1, 0), b'{"d":4}')] and t.gen == 1
    # truncation in place: start again at byte 0
    p.write_bytes(b'[5]\n')                # shorter than the offset (a same-size rewrite is not seen)
    assert [ln for _k, ln in t.poll()] == [b'[5]'] and t.gen == 2
    # relocate: the job folder moved (same inode), the offset stays
    q = tmp_path / "moved.jsonl"
    os.rename(p, q)
    t.relocate(q)
    with open(q, "ab") as f:
        f.write(b'{"f":6}\n')
    assert t.poll() == [((2, 4), b'{"f":6}')]
    t.close()


def test_tailer_drops_a_line_above_the_limit(tmp_path):
    p = tmp_path / "b.jsonl"
    p.write_bytes(b"x" * 50 + b"\nok\n" + b"y" * 30)
    t = S.Tailer(p, max_line=20, chunk=16)
    out = []
    for _ in range(10):
        out += [ln for _k, ln in t.poll()]
    with open(p, "ab") as f:
        f.write(b"\nlast\n")
    out += [ln for _k, ln in t.poll()]
    assert out == [b"ok", b"last"] and t.dropped == 2


# ---- lookup -----------------------------------------------------------------------------------------------------

def test_lookup_full_prefix_latest_many_and_none(tmp_path):
    d = tmp_path / "--srv-x-a--"
    d.mkdir()
    a = d / "2026-01-01T00-00-00-000Z_abcd1111-0000.jsonl"
    b = d / "2026-01-02T00-00-00-000Z_abcd2222-0000.jsonl"
    c = d / "2026-01-03T00-00-00-000Z_apexjob-20260103000000-zzzz.jsonl"
    for i, p in enumerate((a, b, c)):
        p.write_text("{}\n")
        os.utime(p, (T0 + i, T0 + i))
    assert S.find_session("abcd1111-0000", tmp_path) == a
    assert S.find_session("abcd2", tmp_path) == b
    assert S.find_session("latest", tmp_path) == b          # job sessions are not main sessions
    assert S.find_session(None, tmp_path, cwd="/srv/x/a") == b
    with pytest.raises(S.LookupFailed) as e:
        S.find_session("abcd", tmp_path)
    assert e.value.code == 2 and e.value.matches == [b, a]
    with pytest.raises(S.LookupFailed) as e:
        S.find_session("abc", tmp_path)
    assert e.value.code == 2
    with pytest.raises(S.LookupFailed) as e:
        S.find_session("ffff", tmp_path)
    assert e.value.code == 1
    with pytest.raises(S.LookupFailed) as e:
        S.find_session("latest", tmp_path / "none")
    assert e.value.code == 1


# ---- feed -------------------------------------------------------------------------------------------------------

def test_feed_links_spawn_nested_parent_session_and_xval(fx):
    st = drained(fx)
    assert st.main == MAIN
    assert st.units[J1].parent == MAIN and st.units[J2].parent == MAIN
    assert st.units[J3].parent == J1                    # nested: spawn result in J1 events + parent_session_id
    assert st.units[J4].parent == MAIN                  # parentSession only
    assert "20260101000300-zzzz" not in st.units       # unrelated job stays out
    assert st.units[J2].verdict == "NO-GO" and M.unit_state(st.units[J2]) == "OK"
    assert M.unit_state(st.units[J4]) == "FAIL" and M.unit_state(st.units[J1]) == "OK"
    assert st.units[J1].cost == 1.5 and st.units[MAIN].cost == 1.25
    assert M.unit_state(st.units[MAIN]) == "WAIT" and M.wait_reason(st.units[MAIN]) == "owner"
    kinds = [a.kind for a in M.alerts(st, T0 + 400)]
    assert kinds == ["NO-GO", "ERROR"]


def test_feed_live_tail_and_archive_move_without_duplicates(fx):
    sessions, home, sfile = fx
    t = [T0 + 1000]
    feed = S.Feed(sfile, S.jobs_dirs(home), clock=lambda: t[0])
    st = M.new_state()
    for e in feed.drain():
        M.apply(st, e)
    n = st.events
    # the J1 folder moves to the archive; the feed follows it and reads no line twice
    (home / "pi-jobs-archive").mkdir()
    shutil.move(str(home / "pi-jobs" / J1), str(home / "pi-jobs-archive" / J1))
    for e in feed.poll():
        M.apply(st, e)
    assert st.duplicates == 0
    # a new session line arrives: a new spawn of a job that appears later
    with open(sfile, "a") as f:
        f.write(json.dumps({"type": "message", "timestamp": iso(T0 + 999), "message": {
            "role": "toolResult", "toolCallId": "c9", "toolName": "agent_spawn", "isError": False,
            "timestamp": int((T0 + 999) * 1000), "details": {"id": "20260101001000-eeee"}}}) + "\n")
    t[0] += 3
    for e in feed.poll():
        M.apply(st, e)
    assert st.units["20260101001000-eeee"].parent == MAIN and st.events > n
    feed.close()


def test_feed_is_read_only(fx, tmp_path):
    before = tree_files(tmp_path)
    drained(fx)
    S.timeline(fx[2], S.jobs_dirs(fx[1]))
    assert tree_files(tmp_path) == before


# ---- keys -------------------------------------------------------------------------------------------------------

def test_handle_key_is_pure_and_covers_the_keys(fx):
    st = drained(fx)
    v = View()
    v1 = handle_key(v, "j", st)
    assert v == View() and v1.focus == J1
    assert handle_key(v1, "k", st).focus == MAIN and handle_key(v1, "up", st).focus == MAIN
    assert handle_key(v1, "down", st).focus != J1
    assert handle_key(v, "tab", st, T0 + 400).focus == J2       # next unit with an alert
    assert handle_key(v, " ", st).paused and not handle_key(handle_key(v, " ", st), "space", st).paused
    assert handle_key(v, "enter", st).detail and handle_key(v, "e", st).detail
    assert handle_key(v, "r", st).role == "main" and handle_key(v, "f", st).state == "running"
    assert handle_key(v, "+", st).zoom == 2 and handle_key(v, "-", st).zoom == 0
    assert handle_key(View(zoom=2, role="xval", focus=J2, paused=True), "0", st) == View(paused=True)
    h = handle_key(v, "?", st)
    assert h.help and not handle_key(h, "x", st).help and handle_key(h, "q", st).quit
    assert handle_key(v, "q", st).quit and handle_key(v, "ctrl-c", st).quit
    assert handle_key(v, "a", st).alerts_only and handle_key(v, "Z", st) == v
    assert A.decode_keys(b"j\x1b[A\x1b[B\t\r \x03q\x1b[1;5C") == ["j", "up", "down", "tab", "enter", " ", "ctrl-c", "q"]


# ---- render -----------------------------------------------------------------------------------------------------

def plain(st, w, h, **kw) -> list[str]:
    return [t.plain for t in render_lines(st, View(**kw.pop("view", {})), w, h, T0 + 400, **kw)]


def test_render_80x24_snapshot(fx, utc):
    st = drained(fx)
    con = Console(width=80, height=24, record=True, color_system=None, file=io.StringIO())
    con.print(render(st, View(), 80, 24, T0 + 400, feed_age=0.5))
    text = con.export_text()
    lines = text.rstrip("\n").split("\n")
    assert len(lines) == 24 and all(len(x) <= 80 for x in lines)
    if os.environ.get("ARENA_SNAPSHOT_UPDATE"):
        SNAP.parent.mkdir(parents=True, exist_ok=True)
        SNAP.write_text(text)
    assert text == SNAP.read_text()


def test_render_sizes_and_overlays(fx, utc):
    st = drained(fx)
    wide = plain(st, 160, 48)
    assert len(wide) == 48 and all(len(x) <= 160 for x in wide) and any("SELECTED UNIT" in x for x in wide)
    assert plain(st, 79, 24) == ["Terminal too small: need 80x24, have 79x24"]
    for view, word in (({"help": True}, "KEYS"), ({"alerts_only": True}, "NO-GO"), ({"detail": True}, "LAST 5"),
                       ({"zoom": 0}, "units 5:")):
        lines = plain(st, 80, 24, view=view)
        assert len(lines) == 24 and any(word in x for x in lines), view
    paused = plain(st, 80, 24, view={"paused": True}, body=M.new_state())
    assert "DISPLAY PAUSED" in paused[0] and "NO-GO" in paused[2]   # alerts stay live while the map is frozen


def test_render_no_color_and_ascii(fx, utc):
    st = drained(fx)
    buf = io.StringIO()
    con = A._console(True, 80, 24, file=buf)
    con.force_terminal = True
    con.print(render(st, View(), 80, 24, T0 + 400))
    out = buf.getvalue()
    import re
    assert not re.search(r"\x1b\[[0-9;]*(3[0-7]|9[0-7]|38;)", out)   # no foreground color code
    for line in plain(st, 80, 24):                                    # glyph plus word for each state
        for word in ("OK", "FAIL", "WAIT"):
            if f" {word} " in line:
                g = next(v[0] for v in M.STATES.values() if v[2] == word)
                assert f"{g} {word}" in line
    asc = "\n".join(plain(st, 80, 24, ascii_=True)[:-1])
    assert asc.isascii() and "+ OK" in asc and "x FAIL" in asc


# ---- replay and CLI ---------------------------------------------------------------------------------------------

def test_replay_timeline_matches_live_final_state(fx):
    sessions, home, sfile = fx
    evs = S.timeline(sfile, S.jobs_dirs(home))
    ts = [e["ts"] for e in evs]
    assert ts == sorted(ts) and evs[0]["k"] == "session"
    st = M.new_state()
    mid = None
    for e in evs:
        M.apply(st, e)
        if mid is None and e["ts"] >= T0 + 100:
            mid = {u: M.unit_state(x) for u, x in st.units.items()}
    assert mid[J1] in ("RUN", "TOOL") and mid[J2] == "RUN"             # a replay shows the work in progress
    live = drained(fx)
    final = lambda s: {u: (M.unit_state(x), x.parent, x.cost, x.verdict) for u, x in s.units.items()}  # noqa: E731
    assert final(st) == final(live)


def test_cli_once_and_replay_once(fx, capsys, monkeypatch, utc):
    sessions, home, sfile = fx
    monkeypatch.setenv("NO_COLOR", "1")
    args = ["--sessions-dir", str(sessions), "--jobs-home", str(home), "--size", "80x24"]
    assert A.main(["0abc", "--once", *args]) == 0
    out = capsys.readouterr().out
    assert MAIN in out and "LIVE" in out and len(out.rstrip("\n").split("\n")) == 24
    assert A.main([MAIN, "--once", "--replay", "1000", *args]) == 0
    assert "REPLAY x1000 END" in capsys.readouterr().out
    assert A.main(["zz99", "--once", *args]) == 1
    assert A.main(["0ab", "--once", *args]) == 2
    assert A.main([MAIN, "--once", "--replay", "0", *args]) == 2


def test_cli_replay_non_tty_prints_frames_and_ends(fx, capsys, monkeypatch):
    sessions, home, sfile = fx
    monkeypatch.setattr(A, "POLL_S", 0.0)
    rc = A.main([MAIN, "--replay", "500000", "--fps", "4", "--sessions-dir", str(sessions), "--jobs-home", str(home)])
    out = capsys.readouterr().out
    assert rc == 0 and "END" in out and "ARENA" in out


def test_key_reader_restores_the_terminal():
    import pty
    import termios
    master, slave = pty.openpty()
    try:
        old = termios.tcgetattr(slave)
        r = A.KeyReader(slave)
        assert termios.tcgetattr(slave)[3] & termios.ICANON            # no change before start
        r.start()
        assert termios.tcgetattr(slave)[3] & termios.ICANON == 0
        os.write(master, b"j\x1b[B")
        deadline = time.time() + 3
        got = []
        while time.time() < deadline and len(got) < 2:
            got += r.keys()
            time.sleep(0.02)
        r.close()
        new = termios.tcgetattr(slave)
        flags = termios.ICANON | termios.ECHO | termios.ISIG
        assert got == ["j", "down"] and new[3] & flags == old[3] & flags and new[:3] == old[:3] and new[6] == old[6]
    finally:
        os.close(master)
        os.close(slave)


def test_pty_smoke_pause_and_quit(fx):
    import pty
    import select
    sessions, home, sfile = fx
    env = {**os.environ, "PYTHONPATH": str(Path(A.__file__).parents[2])}
    pid, fd = pty.fork()
    if pid == 0:                                                     # child: the real CLI in a terminal
        os.execve(sys.executable, [sys.executable, "-m", "apex_router.cli", "arena", MAIN, "--sessions-dir",
                                   str(sessions), "--jobs-home", str(home)], env)
    buf = b""

    def pump(sec):
        nonlocal buf
        end = time.time() + sec
        while time.time() < end:
            r, _, _ = select.select([fd], [], [], 0.05)
            if r:
                try:
                    buf += os.read(fd, 65536)
                except OSError:
                    return
    try:
        pump(1.5)
        os.write(fd, b" ")
        pump(1.2)
        os.write(fd, b"q")
        pump(1.0)
        _, status = os.waitpid(pid, 0)
    finally:
        os.close(fd)
    assert os.waitstatus_to_exitcode(status) == 0
    assert b"DISPLAY PAUSED" in buf and b"\x1b[?1049l" in buf and buf.count(b"\x1b[2J") == 0


# ---- review findings (xval kxb5) --------------------------------------------------------------------------------

def test_cli_without_rich_prints_the_install_line_and_exits_2(fx):
    import subprocess
    sessions, home, sfile = fx
    src = str(Path(A.__file__).parents[2])
    code = ("import sys, runpy\n"
            "for m in ('rich', 'rich.console', 'rich.text', 'rich.live'):\n"
            "    sys.modules[m] = None\n"
            f"sys.argv = ['apex-router', 'arena', {MAIN!r}, '--once', '--sessions-dir', {str(sessions)!r},"
            f" '--jobs-home', {str(home)!r}]\n"
            "runpy.run_module('apex_router.cli', run_name='__main__')\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "PYTHONPATH": src})
    lines = r.stderr.strip().splitlines()
    assert r.returncode == 2 and len(lines) == 1, r.stderr
    assert "[arena]" in lines[0] and "install" in lines[0] and "Traceback" not in r.stderr


def test_sigterm_and_sighup_restore_the_terminal(fx):
    import pty
    import select
    import signal
    import termios
    sessions, home, sfile = fx
    env = {**os.environ, "PYTHONPATH": str(Path(A.__file__).parents[2])}
    for sig in (signal.SIGTERM, signal.SIGHUP):
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(sys.executable, [sys.executable, "-m", "apex_router.cli", "arena", MAIN, "--sessions-dir",
                                       str(sessions), "--jobs-home", str(home)], env)
        buf = b""

        def pump(sec):
            nonlocal buf
            end = time.time() + sec
            while time.time() < end:
                r, _, _ = select.select([fd], [], [], 0.05)
                if r:
                    try:
                        buf += os.read(fd, 65536)
                    except OSError:
                        return
        try:
            pump(1.5)
            assert termios.tcgetattr(fd)[3] & termios.ICANON == 0          # cbreak is on
            os.kill(pid, sig)
            pump(1.0)
            lflag = termios.tcgetattr(fd)[3]
            _, status = os.waitpid(pid, 0)
        finally:
            os.close(fd)
        assert os.waitstatus_to_exitcode(status) == 128 + sig
        assert lflag & termios.ICANON and lflag & termios.ECHO                 # cbreak is off again
        assert b"\x1b[?1049l" in buf and b"\x1b[?25h" in buf                  # alternate screen left, cursor shown


def test_feed_drops_a_job_whose_parent_link_names_another_session(fx):
    sessions, home, sfile = fx
    other = "20260101000400-ffff"
    d = home / "pi-jobs" / other
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"id": other, "state": "done", "agent": "worker", "kind": "pi",
                                             "parent_session_id": "another-session-a"}))
    jl(d / "events.jsonl", [{"type": "agent_start"}])
    with open(sfile, "a") as f:          # session B (MAIN) lists the job, but its meta names session A
        f.write(json.dumps({"type": "message", "timestamp": iso(T0 + 303), "message": {
            "role": "toolResult", "toolCallId": "c8", "toolName": "agent_spawn", "isError": False,
            "timestamp": int((T0 + 303) * 1000), "details": {"id": other}}}) + "\n")
    st = drained(fx)
    assert other not in st.units and all(other not in r for r in st.roads)
    assert all(other not in (p[1], p[2]) for p in st.packets)
    assert st.units[J1].parent == MAIN and st.units[J2].parent == MAIN      # no parent link: kept
    assert st.units[J3].parent == J1                                       # parent link to a job of this map: kept


def test_tailer_closes_the_descriptor_of_a_deleted_file(tmp_path):
    p = tmp_path / "c.jsonl"
    p.write_bytes(b'{"a":1}\n')
    t = S.Tailer(p)
    assert len(t.poll()) == 1 and t.fh is not None
    p.unlink()
    t.poll()
    assert t.fh is None


def test_feed_closes_and_evicts_a_deleted_job(fx):
    sessions, home, sfile = fx
    live = "20260101000500-gggg"
    d = home / "pi-jobs" / live
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"id": live, "state": "running", "agent": "worker", "kind": "pi",
                                             "parentSession": str(sfile)}))
    jl(d / "events.jsonl", [{"type": "agent_start"}])
    t = [T0 + 1000]
    feed = S.Feed(sfile, S.jobs_dirs(home), clock=lambda: t[0])
    feed.drain()
    j = feed.jobs[live]
    assert j.tail is not None and j.tail.fh is not None
    assert live in feed.scanned and live in feed.links and "20260101000300-zzzz" in feed.scanned
    shutil.rmtree(d)
    shutil.rmtree(home / "pi-jobs" / "20260101000300-zzzz")
    t[0] += S.DISCOVER_S + 1
    feed.poll()
    assert j.tail is None or j.tail.fh is None                              # no open descriptor of a deleted file
    assert live not in feed.scanned and live not in feed.links
    assert "20260101000300-zzzz" not in feed.scanned
    feed.close()


# ---- review findings (xval q57l) --------------------------------------------------------------------------------

_SIGNAL_CHILD = r"""
import os, signal, sys, termios, tty
from rich.console import Console
mode = sys.argv[1]
if mode == "keys":                 # SIGTERM right after cbreak mode is on, inside the key reader start
    orig_cb = tty.setcbreak
    def hook(*a, **k):
        r = orig_cb(*a, **k)
        os.kill(os.getpid(), signal.SIGTERM)
        return r
    tty.setcbreak = hook
else:                              # SIGTERM inside the Live entry: alternate screen on, cursor hidden
    orig_sc = Console.show_cursor
    def hook(self, show=True):
        r = orig_sc(self, show)
        if not show:
            os.kill(os.getpid(), signal.SIGTERM)
        return r
    Console.show_cursor = hook
from apex_router.arena import cli
rc = cli.main(sys.argv[2:])
lf = termios.tcgetattr(0)[3]
print(f"RESULT rc={rc} icanon={int(bool(lf & termios.ICANON))} echo={int(bool(lf & termios.ECHO))}", flush=True)
"""


@pytest.mark.parametrize("mode", ["keys", "live"])
def test_signal_during_terminal_setup_restores_the_terminal(fx, mode):
    import pty
    import select
    sessions, home, sfile = fx
    env = {**os.environ, "PYTHONPATH": str(Path(A.__file__).parents[2])}
    pid, fd = pty.fork()
    if pid == 0:
        os.execve(sys.executable, [sys.executable, "-c", _SIGNAL_CHILD, mode, MAIN, "--sessions-dir",
                                   str(sessions), "--jobs-home", str(home)], env)
    buf = b""
    try:
        end = time.time() + 20
        while time.time() < end and b"RESULT" not in buf:
            r, _, _ = select.select([fd], [], [], 0.05)
            if r:
                try:
                    buf += os.read(fd, 65536)
                except OSError:
                    break
        os.kill(pid, 9) if b"RESULT" not in buf else None
        _, status = os.waitpid(pid, 0)
    finally:
        os.close(fd)
    assert b"RESULT rc=143 icanon=1 echo=1" in buf, buf[-400:]
    if b"\x1b[?25l" in buf:
        assert buf.rfind(b"\x1b[?25h") > buf.rfind(b"\x1b[?25l")                 # cursor shown at the end
    assert mode == "keys" or b"\x1b[?1049h" in buf                              # live: the signal came in the entry
    if b"\x1b[?1049h" in buf:
        assert buf.rfind(b"\x1b[?1049l") > buf.rfind(b"\x1b[?1049h")             # alternate screen left


def test_feed_drops_the_descendants_of_a_dropped_job(fx):
    sessions, home, sfile = fx
    mp = home / "pi-jobs" / J1 / "meta.json"
    m = json.loads(mp.read_text())
    m["parent_session_id"] = "another-session-a"      # main lists J1, but its meta names session A
    mp.write_text(json.dumps(m))
    st = drained(fx)
    for gone in (J1, J3):                             # J3 is a child of J1: it goes too, J1 is no placeholder
        assert gone not in st.units and all(gone not in r[:2] for r in st.roads)
        assert all(gone not in (p[1], p[2]) for p in st.packets) and all(x[1] != gone for x in st.log)
    assert st.units[J2].parent == MAIN and st.units[J4].parent == MAIN
    evs = S.timeline(sfile, S.jobs_dirs(home))
    assert not any(e.get("u") in (J1, J3) or e.get("child") in (J1, J3) for e in evs)
    assert not any((e.get("f") or {}).get("parent") in (J1, J3) for e in evs)


def test_model_never_makes_a_placeholder_for_a_dropped_id():
    st = M.new_state()
    M.apply(st, {"k": "session", "u": MAIN, "ts": T0})
    M.apply(st, {"k": "spawn", "u": MAIN, "child": J1, "ts": T0 + 1})
    M.apply(st, {"k": "meta", "u": J3, "ts": T0 + 2, "f": {"parent": J1}})
    M.apply(st, {"k": "drop", "u": J1, "ts": None})
    assert J1 not in st.units and J3 not in st.units                     # the drop removes the descendants
    M.apply(st, {"k": "meta", "u": J4, "ts": T0 + 3, "f": {"parent": J1}})
    M.apply(st, {"k": "spawn", "u": MAIN, "child": J1, "ts": T0 + 4})
    M.apply(st, {"k": "result", "u": MAIN, "child": J1, "ts": T0 + 5})
    M.apply(st, {"k": "meta", "u": J1, "ts": T0 + 6, "f": {"state": "running"}})
    assert J1 not in st.units and all(J1 not in r[:2] for r in st.roads)
    assert all(J1 not in (p[1], p[2]) for p in st.packets)


# ---- default fold and NO-GO clear (owner report 2026-12-30: latest showed all old jobs and old NO-GO alerts) ----

def _xval(st, jid, verdict, t, cwd="/srv/x/wt-a", branch="feat"):
    M.apply(st, {"k": "meta", "u": jid, "ts": t, "f": {"kind": "xval", "role": "xval", "state": "done", "cwd": cwd,
                                                       "branch": branch, "ended": t}})
    M.apply(st, {"k": "verdict", "u": jid, "verdict": verdict, "ts": t})


def test_nogo_cleared_by_a_later_go_in_the_same_cwd_and_branch_moves_to_the_log():
    st = M.new_state()
    _xval(st, J1, "NO-GO", 10.0)
    _xval(st, J2, "GO", 20.0, cwd="/srv/x/wt-b")              # another cwd: no clear
    _xval(st, J3, "GO", 20.0, branch="other")                # another branch: no clear
    _xval(st, J4, "GO", 10.0)                                # the same time: not later
    assert [a.unit for a in M.alerts(st, 30.0)] == [J1] and M.cleared_log(st, 30.0) == []
    _xval(st, "20260101000300-eeee", "GO", 25.0)
    assert M.alerts(st, 30.0) == []
    assert M.cleared_log(st, 30.0) == [(25.0, J1, "NO-GO cleared (later GO eeee)")]
    lines = [t.plain.strip() for t in V._log_lines(st, 3, 80, 30.0)]
    assert any("NO-GO cleared" in x for x in lines)


def test_nogo_cleared_2h_after_delivery_exact_value_stays():
    st = M.new_state()
    M.apply(st, {"k": "session", "u": "m", "ts": 1.0})
    _xval(st, J1, "NO-GO", 10.0, cwd="/srv/x/wt-c")
    _xval(st, J2, "NO-GO", 10.0, cwd="/srv/x/wt-d")
    M.apply(st, {"k": "result", "u": "m", "child": J1, "ts": 100.0})    # the done notice in the parent session
    assert st.units[J1].delivered_ts == 100.0 and st.units[J2].delivered_ts is None
    assert sorted(a.unit for a in M.alerts(st, 100.0 + M.NOGO_CLEAR_S)) == [J1, J2]   # exactly 2 h: stays
    assert [a.unit for a in M.alerts(st, 100.0 + M.NOGO_CLEAR_S + 0.001)] == [J2]
    assert sorted(a.unit for a in M.alerts(st, 50.0)) == [J1, J2]                      # before the delivery
    assert M.cleared_log(st, 100.0 + M.NOGO_CLEAR_S + 1) == [(100.0 + M.NOGO_CLEAR_S, J1,
                                                              "NO-GO cleared (delivered 2h ago)")]
    assert M.NOGO_CLEAR_S == 7200.0 and M.RECENT_S == 1800.0


def test_meta_delivered_at_marks_delivery_but_notified_does_not():
    """xval 9rgd P1-1: notified is also set when the notice was only held; only delivered_at is a proof."""
    assert "delivered" not in S.meta_fields({"notified": True})
    assert S.meta_fields({"notified": True, "delivered_at": 6000})["delivered"] == 6.0
    assert "delivered" not in S.meta_fields({})
    tl = S.meta_timeline(J1, {"delivered_at": 6000, "created": 1000, "ended": 5000, "state": "done"})
    assert "delivered" not in tl[0]["f"] and tl[-1]["f"]["delivered"] == 6.0       # not at the created time
    st = M.new_state()
    for e in tl:
        M.apply(st, e)
    assert st.units[J1].delivered_ts == 6.0
    st = M.new_state()
    for e in S.meta_timeline(J1, {"notified": True, "created": 1000, "ended": 5000, "state": "done"}):
        M.apply(st, e)
    assert st.units[J1].delivered_ts is None


def test_default_map_folds_older_ended_units():
    st = M.new_state()
    now = 10_000.0
    M.apply(st, {"k": "session", "u": "m", "ts": 1.0})
    for jid, state, ended, done in ((J1, "done", now - 7200, True), (J2, "running", None, False),
                                    (J3, "failed", now - 7200, False), (J4, "done", now - 600, True),
                                    ("20260101000300-eeee", "done", now - M.RECENT_S, True),
                                    ("20260101000400-ffff", "failed", now - 7200, True)):
        M.apply(st, {"k": "spawn", "u": "m", "child": jid, "ts": 2.0})
        f = {"state": state, "role": "worker", "started": 3.0, **({"ended": ended} if ended else {})}
        M.apply(st, {"k": "meta", "u": jid, "ts": ended or 3.0, "f": f})
        if done:
            M.apply(st, {"k": "result", "u": "m", "child": jid, "ts": ended})
    nested = "20260101000500-gggg"                 # a running child keeps its old ended parent shown
    M.apply(st, {"k": "spawn", "u": "20260101000400-ffff", "child": nested, "ts": 4.0})
    M.apply(st, {"k": "meta", "u": nested, "ts": now - 5, "f": {"state": "running"}})
    # J1: ended 2 h ago and delivered. J3: the inbox counts it as needs. eeee: exactly 30 min: stays.
    st.needs = frozenset({J3})
    assert M.older(st, now) == {J1}
    rows = [r[0] for r in V.visible(st, View(), now)]
    assert J1 not in rows and {J2, J3, J4, nested, "20260101000400-ffff"} <= set(rows)
    lines = [t.plain for t in render_lines(st, View(), 80, 30, now)]
    assert any("1 older (A: show all)" in x for x in lines)
    lines = [t.plain for t in render_lines(st, View(show_all=True), 80, 30, now)]
    assert not any("older (A" in x for x in lines) and any(M.short(J1) in x for x in lines)
    v = handle_key(View(), "A", st, now)
    assert v.show_all and not handle_key(v, "A", st, now).show_all
    assert handle_key(v, "0", st, now) == View(show_all=True)
    assert M.older(M.new_state(), None) == set()                   # no time known: nothing folds


def test_cli_all_shows_the_older_units(fx, capsys, monkeypatch):
    sessions, home, sfile = fx
    monkeypatch.setenv("NO_COLOR", "1")
    args = ["--sessions-dir", str(sessions), "--jobs-home", str(home), "--size", "80x30"]
    assert A.main([MAIN, "--once", *args]) == 0                    # live time: the fixture jobs are old
    out = capsys.readouterr().out
    # J4 (FAIL) ended above 48 h ago: the inbox shows it as stale done, so it folds too (one needs rule)
    assert "3 older (A: show all)" in out and M.short(J1) not in out.split("MAP")[1].split("SELECTED")[0]
    assert M.short(J2) in out and M.short(J4) not in out.split("MAP")[1].split("SELECTED")[0]   # J2: NO-GO alert
    assert A.main([MAIN, "--once", "--all", *args]) == 0
    out = capsys.readouterr().out
    assert "older (A" not in out and M.short(J1) in out and M.short(J3) in out


# ---- xval 9rgd: the map folds only what the inbox does not count as needs ---------------------------------------

def test_p1_3_p1_4_blocked_and_soft_capped_jobs_stay_on_the_map(fx, capsys, monkeypatch):
    """P1-3: a BLOCKED verdict (the inbox counts it as needs) folded. P1-4: a soft-capped job that no parent got
    folded. The arena now uses the needs result of agent_inbox.collect."""
    sessions, home, sfile = fx
    J5, J6, J7 = "20260101000500-blkd", "20260101000600-soft", "20260101000700-okay"
    t = time.time() - 3600                                    # ended 1 h ago: older than 30 min, inside 48 h
    for jid, extra, text in ((J5, {"delivered_at": int(t * 1000)}, "x\nVERDICT: BLOCKED\n"),
                             (J6, {"capped": True, "soft_cap_at": int(t * 1000), "notified": True}, "x\n"),
                             (J7, {"delivered_at": int(t * 1000)}, "VERDICT: DONE\n")):
        d = home / "pi-jobs" / jid
        d.mkdir(parents=True)
        (d / "meta.json").write_text(json.dumps({
            "id": jid, "state": "done", "agent": "worker", "kind": "pi", "task": "t", "cwd": "/srv/x/wt",
            "created": int((t - 60) * 1000), "started": int((t - 60) * 1000), "ended": int(t * 1000),
            "usage": {"turns": 1, "cost": 0.1}, "parentSession": str(sfile), **extra}))
        (d / "events.jsonl").write_text("")
        (d / "result.md").write_text(f"# job {jid} — done\n\n{text}")
    monkeypatch.setenv("NO_COLOR", "1")
    before = tree_files(home)
    assert A.main([MAIN, "--once", "--sessions-dir", str(sessions), "--jobs-home", str(home), "--size", "80x40"]) == 0
    out = capsys.readouterr().out
    shown = out.split("MAP")[1].split("SELECTED")[0]
    assert M.short(J5) in shown and M.short(J6) in shown and M.short(J7) not in shown
    assert tree_files(home) == before                         # the arena stays read-only (no inbox cache file)


def test_older_folds_nothing_when_the_needs_result_is_not_known():
    st = M.new_state()
    now = 10_000.0
    M.apply(st, {"k": "session", "u": "m", "ts": 1.0})
    M.apply(st, {"k": "spawn", "u": "m", "child": J1, "ts": 2.0})
    M.apply(st, {"k": "meta", "u": J1, "ts": 3.0, "f": {"state": "done", "ended": 3.0}})
    st.needs = None
    assert M.older(st, now) == set()
    st.needs = frozenset()
    assert M.older(st, now) == {J1}
    st.needs = frozenset({J1})
    assert M.older(st, now) == set()
