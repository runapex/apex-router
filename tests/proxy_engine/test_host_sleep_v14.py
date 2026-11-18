"""Telemetry v14: host sleep is not an upstream fault (2026-11-17 finding: 37/37 ConnectError rows were
macOS DarkWake / lid-open), plus the oversize stratum, transport_detail, a quiet ClientDisconnect,
the route-check window and the doctor's cause-first error panel."""
from __future__ import annotations

import asyncio
import json
import socket
import time

import httpx
import pytest
from starlette.requests import ClientDisconnect

from apex_router import host_sleep, pressure, route_conformance, telemetry_reservoir, zeno
from apex_router.proxy_engine.pipeline.shadow import OVERSIZE_FRONTIER_BYTES
from apex_router.proxy_engine.proxy.handlers import passthrough
from apex_router.proxy_engine.proxy.handlers import shadow as shadow_h
from apex_router.proxy_engine.readout import doctor
from apex_router.proxy_engine.telemetry.events import (
    TELEMETRY_SCHEMA_VERSION, HostWakeClock, TelemetryEvent, TelemetryWriter, transport_detail)

HANDLERS = ["passthrough", "shadow"]
SMALL = b'{"model":"m","messages":[{"role":"user","content":"hi"}]}'


class _Clocks:
    """wall and monotonic; `sleep(s)` moves only the wall clock (what a host sleep does)."""

    def __init__(self):
        self.w, self.m = 1_000_000.0, 50.0

    def wall(self):
        return self.w

    def mono(self):
        return self.m

    def awake(self, s):
        self.w += s
        self.m += s

    def sleep(self, s):
        self.w += s


# ---- the clock --------------------------------------------------------------------------------

def test_wake_clock_sees_a_sleep_and_ages_from_it():
    c = _Clocks()
    clk = HostWakeClock(c.wall, c.mono)
    c.awake(100)
    assert clk.age() is None                       # awake only: no wake seen
    c.sleep(300)
    assert clk.age() == 0.0                        # the jump is seen at this sample
    c.awake(42)
    assert clk.age() == 42.0


def test_wake_clock_ignores_small_drift_and_follows_a_backward_step():
    c = _Clocks()
    clk = HostWakeClock(c.wall, c.mono)
    c.sleep(HostWakeClock.JUMP_S - 1)              # NTP slew-size drift: not a wake
    assert clk.age() is None
    c.w -= 3600                                    # backward wall step
    clk.sample()
    c.sleep(60)                                    # the next real sleep is still seen
    assert clk.age() == 0.0


def test_wall_clock_steps_after_a_wake_do_not_move_the_age():
    c = _Clocks()
    clk = HostWakeClock(c.wall, c.mono)
    c.sleep(300)
    clk.sample()
    c.awake(120)
    c.w -= 3600                                    # backward step after the wake
    assert clk.age() == 120.0
    c.awake(1800)
    assert clk.age() == 1920.0
    c.w += 2                                       # small forward step: no new wake
    assert clk.age() == 1920.0


def test_writer_sets_wake_age_on_every_row_and_heartbeat_dates_the_wake(tmp_path):
    c = _Clocks()
    w = TelemetryWriter(tmp_path / "t.jsonl")
    w.wake_clock = HostWakeClock(c.wall, c.mono)
    w.emit(TelemetryEvent.start(apex_version="t", client="claude-code"))
    c.sleep(900)
    w.heartbeat()                                  # idle proxy: the tick sees the wake
    c.awake(120)
    w.emit(TelemetryEvent.start(apex_version="t", client="claude-code"))
    rows = [json.loads(x) for x in (tmp_path / "t.jsonl").read_text().splitlines()]
    req = [r for r in rows if not r.get("ev")]
    assert req[0]["host_wake_age_s"] is None and req[0]["schema_version"] == 14
    assert req[1]["host_wake_age_s"] == 120.0      # dated at the heartbeat, not at this emit


def test_schema_is_v14_and_new_fields_default_none():
    assert TELEMETRY_SCHEMA_VERSION == 14
    d = json.loads(TelemetryEvent.start(apex_version="t", client="x").to_json())
    assert d["host_wake_age_s"] is None and d["transport_detail"] is None


# ---- transport_detail ---------------------------------------------------------------------------

def _connect_error(errno_, msg):
    try:
        try:
            raise socket.gaierror(errno_, msg)
        except OSError as os_err:
            raise httpx.ConnectError(str(os_err)) from os_err
    except httpx.ConnectError as e:
        return e


def test_transport_detail_finds_the_errno_on_a_cause():
    d = transport_detail(_connect_error(8, "nodename nor servname provided, or not known"))
    assert d["errno"] == 8
    assert d["chain"] == ["ConnectError", "gaierror"]
    assert "nodename" in d["message"]


def test_transport_detail_is_bounded_and_cycle_safe():
    a, b = RuntimeError("x" * 1000), ValueError("y")
    a.__cause__, b.__cause__ = b, a
    d = transport_detail(a)
    assert len(d["message"]) == 200 and d["errno"] is None and d["chain"] == ["RuntimeError", "ValueError"]


# ---- handlers -----------------------------------------------------------------------------------

class _Tel:
    def __init__(self):
        self.ev = []

    def emit(self, e):
        self.ev.append(e)


def _req(body=SMALL, disconnect=False):
    class _URL:
        path = "/v1/messages"

    class _Req:
        method = "POST"
        url = _URL()
        headers = {"x-request-id": "r", "x-claude-code-session-id": "s"}
        scope = {"raw_path": b"/v1/messages", "query_string": b"",
                 "headers": [(b"content-type", b"application/json")]}

        async def body(self):
            if disconnect:
                raise ClientDisconnect()
            return body

    return _Req()


def _up(exc=None):
    class _Up:
        def build_url(self, k, p, q):
            return "http://up" + p

        def endpoint_id(self, client_kind):
            return "anthropic"

        async def inject_auth(self, headers, client_kind, *, raw_headers=None):
            return headers

        async def send_stream(self, m, u, *, headers, content, stats=None):
            raise exc

    return _Up()


def _run(handler, req, up, tel):
    if handler == "passthrough":
        return asyncio.run(passthrough.handle(req, up, tel))
    return asyncio.run(shadow_h.handle(req, up, tel, None))


@pytest.mark.parametrize("handler", HANDLERS)
def test_raise_path_records_transport_detail(handler):
    tel = _Tel()
    resp = _run(handler, _req(), _up(_connect_error(51, "Network is unreachable")), tel)
    assert resp.status_code == 502
    (ev,) = tel.ev
    assert ev.error_cause == "ConnectError"
    assert ev.transport_detail["errno"] == 51 and ev.transport_detail["chain"][0] == "ConnectError"


@pytest.mark.parametrize("handler", HANDLERS)
def test_client_disconnect_before_the_body_is_a_quiet_499(handler):
    tel = _Tel()
    resp = _run(handler, _req(disconnect=True), _up(AssertionError("never sent")), tel)
    assert resp.status_code == 499 and tel.ev == []


@pytest.mark.parametrize("handler", HANDLERS)
def test_oversize_body_gets_the_oversize_stratum(handler):
    big = b'{"model":"m","messages":[{"role":"user","content":"' + b"a" * OVERSIZE_FRONTIER_BYTES + b'"}]}'
    tel = _Tel()
    _run(handler, _req(big), _up(_connect_error(51, "x")), tel)
    assert tel.ev[0].stratum == "oversize"
    tel = _Tel()
    _run(handler, _req(SMALL), _up(_connect_error(51, "x")), tel)
    assert tel.ev[0].stratum != "oversize"


# ---- the shared rule and its readers -----------------------------------------------------------

@pytest.mark.parametrize("row, want", [
    ({"is_error": True, "error_cause": "ConnectError", "host_wake_age_s": 0.0}, True),
    ({"is_error": True, "error_cause": "ReadError", "host_wake_age_s": 59.9}, True),
    ({"is_error": True, "error_cause": "ConnectError", "host_wake_age_s": 61.0}, False),
    ({"is_error": True, "error_cause": "ConnectError", "host_wake_age_s": None}, False),
    ({"is_error": True, "error_cause": "ConnectError"}, False),                 # pre-v14 row
    ({"is_error": True, "error_cause": "http_503", "host_wake_age_s": 1.0}, False),  # upstream answered
    ({"is_error": True, "error_cause": "midstream_RemoteProtocolError", "host_wake_age_s": 3.0}, False),
    ({"is_error": False, "error_cause": None, "host_wake_age_s": 1.0}, False),
    ({"is_error": True, "error_cause": "ConnectError", "host_wake_age_s": True}, False),
    ({"is_error": True, "error_cause": "ConnectError", "host_wake_age_s": 2.0,
      "transport_detail": {"errno": 61}}, False),                                # refused: a host answered
    ({"is_error": True, "error_cause": "ConnectError", "host_wake_age_s": 999.0,
      "network_hold_end": "offline"}, True),                                     # held, still offline
    ({"is_error": True, "error_cause": "ConnectError", "host_wake_age_s": float("nan")}, False),
])
def test_is_host_sleep_failure(row, want):
    assert host_sleep.is_host_sleep_failure(row) is want


def _row(ts, err=False, age=None, cause="ConnectError", sid="s1"):
    return {"ts": ts, "is_error": err, "error_cause": cause if err else None, "session_id": sid,
            "host_wake_age_s": age, "stratum": "l", "client": "claude-code",
            "model_resolved": "it-entra-claude-opus-5-5", "tokens_in": 1, "endpoint_id": "anthropic"}


def test_zeno_excludes_host_sleep_failures(tmp_path):
    now = time.time()
    rows = [_row(now - 100 + i) for i in range(20)]
    rows += [_row(now - 50, err=True, age=3.0), _row(now - 49, err=True, age=4.0)]  # DarkWake
    rows += [_row(now - 10, err=True, age=None, cause="HeaderTimeout")]             # real
    p = tmp_path / "telemetry.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    rep = zeno.report(telemetry=p, xval_runs=tmp_path / "none.jsonl")
    assert rep["source"]["host_sleep_excluded"] == 2
    assert rep["source"]["requests"] == 21 and rep["reliability"]["errors"] == 1
    assert "excluded: 2 failures while the host slept" in zeno.render(rep)


def test_pressure_counts_host_sleep_as_local_not_transport(tmp_path):
    now = time.time()
    rows = [_row(now - 30 + i * 0.1) for i in range(20)]
    rows += [_row(now - 5, err=True, age=2.0)]
    p = tmp_path / "telemetry.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    ov = pressure.compute(telemetry=p, now=now)["overall"]
    assert ov["transport_errors"] == 0 and ov["local"] == 1


def test_doctor_error_panel_counts_host_sleep():
    rows = [_row(1.0, err=True, age=1.0), _row(2.0, err=True, age=None, cause="HeaderTimeout")]
    panel = doctor.error_panel(rows, total_requests=100)
    assert panel["host_sleep"] == 1


def test_reservoir_keeps_wake_age_and_oversize():
    _, flat = telemetry_reservoir.row_sample({**_row(1.0, err=True, age=2.5), "stratum": "oversize"})
    assert flat["host_wake_age_s"] == 2.5 and flat["stratum"] == "oversize"


# ---- route-check window -------------------------------------------------------------------------

def test_route_check_window_drops_old_rows(tmp_path):
    now = time.time()
    log = tmp_path / "conformance.jsonl"
    old = {"ts": now - 90 * 86400, "surface": "resolve", "task_type": "refactor",
           "requested_tier": "sonnet", "resolved_model": "S", "matched": False}
    new = {**old, "ts": now - 86400, "resolved_model": "claude-sonnet-5-5", "matched": True}
    log.write_text(json.dumps(old) + "\n" + json.dumps(new) + "\n")
    all_ = route_conformance.read_conformance(log_path=log)["resolve\trefactor"]
    assert all_["observed"] == 2 and all_["drift_rate"] == 0.5
    for bad in (float("nan"), float("inf")):       # a non-finite ts never passes the window
        with log.open("a") as f:
            f.write(json.dumps({**old, "ts": bad}) + "\n")
    win = route_conformance.read_conformance(log_path=log, since_ts=now - 30 * 86400)["resolve\trefactor"]
    assert win["observed"] == 1 and win["drift_rate"] == 0.0
