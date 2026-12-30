"""Network hold (APEX_NETWORK_HOLD_S, telemetry v14 `network_hold_ms`): a pre-write failure while the
host looks offline is held and retried for up to N awake seconds, not answered 502. Live 2026-11-16/17:
every lid close killed the running background agents (ConnectError at each DarkWake)."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import socket
import types

import httpx
import pytest

from apex_router.host_sleep import is_host_sleep_failure
from apex_router.proxy_engine.config import Config
from apex_router.proxy_engine.proxy import upstream as up_mod
from apex_router.proxy_engine.proxy.handlers import passthrough
from apex_router.proxy_engine.proxy.handlers import shadow as shadow_h
from apex_router.proxy_engine.proxy.upstream import Upstream


def _err(request, kind):
    """httpx.ConnectError with the OS error as its cause, as httpx raises it."""
    os_err = {"dns": socket.gaierror(8, "nodename nor servname provided, or not known"),
              "refused": ConnectionRefusedError(61, "Connection refused"),
              "unreach": OSError(51, "Network is unreachable"),
              "plain": None, "wrapped_dns": None}[kind]
    if kind == "wrapped_dns":
        # httpcore can discard gaierror with `raise ConnectError(str(exc)) from None`.
        # Live 2026-12-15 rows carry only ConnectError -> ConnectError and this text.
        inner = httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known")
        inner.__suppress_context__ = True
        e = httpx.ConnectError(str(inner), request=request)
        e.__cause__ = inner
        return e
    e = httpx.ConnectError("connect failed", request=request)
    e.__cause__ = os_err
    return e


class _Clock:
    """Fake monotonic clock; the fake asyncio.sleep advances it (awake time)."""

    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(up_mod, "_RESOLVED_HOSTS", set())
    monkeypatch.setattr(up_mod, "_attempt_clock", c)
    monkeypatch.setattr(up_mod, "asyncio", types.SimpleNamespace(sleep=c.sleep))
    monkeypatch.setattr(up_mod, "HOST_WAKE_CLOCK", types.SimpleNamespace(age=lambda: None))
    return c


def _upstream(tmp_path, kinds, *, hold=180.0, known=True):
    """Each call pops the next failure kind; an exhausted list = 200."""
    calls = {"n": 0}
    todo = []

    def handler(request):
        calls["n"] += 1
        if todo:
            raise _err(request, todo.pop(0))
        return httpx.Response(200, content=b"ok")

    cfg = Config(home=tmp_path, upstream_connect_retries=2, upstream_connect_backoff_s=0.0,
                 upstream_network_hold_s=hold)
    up = Upstream(cfg)
    up._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    if known:
        async def prime():
            response = await up.send_stream("POST", "http://x/v1/messages",
                                            headers=[], content=b"{}")
            await response.aclose()
        asyncio.run(prime())
        calls["n"] = 0
    todo.extend(kinds)
    return up, calls


def _send(up, path="/v1/messages", client_gone=None):
    async def run():
        stats: dict = {}
        try:
            r = await up.send_stream("POST", "http://x" + path, headers=[(b"host", b"x")],
                                     content=b"{}", stats=stats, client_gone=client_gone)
            await r.aread()
            await r.aclose()
            return r.status_code, stats, None
        except Exception as e:  # noqa: BLE001
            return None, stats, e
        finally:
            await up.aclose()
    return asyncio.run(run())


@pytest.mark.parametrize("kind", ["dns", "wrapped_dns"])
def test_unknown_dns_host_gets_normal_retries_but_no_hold(tmp_path, clock, kind):
    """P3-1: no 180 s hold for a host that never answered; xval l8ug P2: the normal short retries stay."""
    up, calls = _upstream(tmp_path, [kind] * 100, known=False)
    _, stats, err = _send(up)
    assert isinstance(err, httpx.ConnectError)
    assert calls["n"] == up._cfg.upstream_connect_retries + 1
    assert sum(clock.sleeps) < 30
    assert "network_hold_s" not in stats


@pytest.mark.parametrize("kind", ["dns", "wrapped_dns"])
def test_first_request_after_start_survives_one_dns_error(tmp_path, clock, kind):
    """xval l8ug P2: an empty known-host set after a restart must not turn one brief DNS error into a 502."""
    up, calls = _upstream(tmp_path, [kind], known=False)
    status, stats, err = _send(up)
    assert err is None and status == 200
    assert calls["n"] == 2
    assert "network_hold_s" not in stats


def test_hold_and_headers_share_270_seconds(tmp_path, clock, monkeypatch):
    up, calls = _upstream(tmp_path, ["unreach"] * 21)
    limits = []

    async def wait_for(send, timeout):
        limits.append(timeout)
        return await send

    monkeypatch.setattr(up_mod, "_wait_for", wait_for)
    status, stats, err = _send(up)
    assert err is None and status == 200
    assert stats["network_hold_s"] == 165
    assert limits[-1] <= 105  # 270 minus the hold, not a fresh 180-second wait


@pytest.mark.parametrize("handler", ["passthrough", "shadow"])
def test_awake_dns_hold_does_not_count_as_sleep(handler):
    class AwakeHeld(_HeldThenFailed):
        async def send_stream(self, *args, stats=None, **kwargs):
            stats.update(network_hold_s=12.5, network_hold_end="offline",
                         network_hold_reason="dns")
            raise _err(httpx.Request("POST", "http://up/v1/messages"), "dns")

    tel = _Tel()
    if handler == "passthrough":
        asyncio.run(passthrough.handle(_Req(), AwakeHeld(), tel))
    else:
        asyncio.run(shadow_h.handle(_Req(), AwakeHeld(), tel, None))
    (ev,) = tel.ev
    row = json.loads(ev.to_json())
    assert row["network_hold_reason"] == ev.network_hold_reason
    assert row["network_hold_reason"] == "dns"
    assert not is_host_sleep_failure(row)


def test_sleep_hold_reason_uses_the_wake_clock(tmp_path, clock, monkeypatch):
    monkeypatch.setattr(up_mod, "HOST_WAKE_CLOCK", types.SimpleNamespace(age=lambda: 5.0))
    up, _ = _upstream(tmp_path, ["plain"] * 3)
    status, stats, err = _send(up)
    assert err is None and status == 200
    assert stats["network_hold_reason"] == "sleep"


@pytest.mark.parametrize("header_s", [0.0, 180.0, 600.0])
def test_stalled_headers_end_at_shared_deadline(tmp_path, clock, monkeypatch, header_s):
    up, _ = _upstream(tmp_path, ["unreach"] * 21)
    up._cfg = replace(up._cfg, upstream_header_timeout_s=header_s)
    original_send = up._client.send

    async def stalled_send(req, *, stream):
        if clock.t >= 165:
            await asyncio.sleep(0)  # the fake wait_for below cancels this coroutine
        return await original_send(req, stream=stream)

    up._client.send = stalled_send

    async def wait_for(send, timeout):
        if clock.t >= 165 and send.cr_code.co_name == "stalled_send":
            send.close()
            clock.t += timeout
            raise TimeoutError
        return await send

    monkeypatch.setattr(up_mod, "_wait_for", wait_for)
    _, stats, err = _send(up)
    assert isinstance(err, up_mod.HeaderTimeout)
    assert clock.t == 270
    assert stats["network_hold_reason"] == "dns"


def test_dns_failure_is_held_until_the_network_is_back(tmp_path, clock):
    up, calls = _upstream(tmp_path, ["dns"] * 7)          # 3 normal attempts fail, 4 held fail, 5th held = 200
    status, stats, err = _send(up)
    assert err is None and status == 200 and calls["n"] == 8
    assert clock.sleeps[-5:] == [1.0, 2.0, 4.0, 8.0, 10.0]   # hold delays, capped at 10 s
    assert stats["network_hold_s"] == pytest.approx(25.0)
    assert stats["connect_retries"] == 7                   # 2 normal + 5 held
    assert stats["network_hold_end"] == "recovered"


def test_wrapped_dns_failure_is_held_after_the_wake_window(tmp_path, clock, monkeypatch):
    monkeypatch.setattr(up_mod, "HOST_WAKE_CLOCK", types.SimpleNamespace(age=lambda: 216.933))
    up, calls = _upstream(tmp_path, ["wrapped_dns"] * 7)
    status, stats, err = _send(up)
    assert err is None and status == 200 and calls["n"] == 8
    assert stats["network_hold_end"] == "recovered"
    assert stats["network_hold_s"] == pytest.approx(25.0)


@pytest.mark.parametrize("text, want", [
    ("[Errno 8] nodename nor servname provided, or not known", True),
    ("[Errno -2] Name or service not known", True),
    ("[Errno -3] Temporary failure in name resolution", True),
    ("[Errno 61] Connection refused", False),
    ("[Errno 8] unrelated error", False),
    ("DNS lookup failed", False),
    ("provider said: [Errno -2] Name or service not known", False),
])
def test_wrapped_dns_classification_is_narrow(clock, text, want):
    up_mod._RESOLVED_HOSTS.add("x")
    assert up_mod._looks_offline(httpx.ConnectError(text), "x") is want


@pytest.mark.parametrize("path, hold, gone", [
    ("/v1/files", 180.0, False),
    ("/v1/messages", 0.0, False),
    ("/v1/messages", 180.0, True),
])
def test_wrapped_dns_keeps_hold_safety_guards(tmp_path, clock, path, hold, gone):
    up, calls = _upstream(tmp_path, ["wrapped_dns"] * 10, hold=hold)

    async def client_gone():
        return gone

    _, stats, err = _send(up, path=path, client_gone=client_gone)
    assert isinstance(err, httpx.ConnectError) and calls["n"] == 3
    if gone:
        assert stats["network_hold_end"] == "client_gone"
    else:
        assert "network_hold_s" not in stats


def test_unreachable_errno_is_held(tmp_path, clock):
    up, _ = _upstream(tmp_path, ["unreach"] * 3)
    status, stats, _ = _send(up)
    assert status == 200 and stats["network_hold_s"] > 0


def test_refused_is_never_held(tmp_path, clock):
    up, calls = _upstream(tmp_path, ["refused"] * 10)
    status, stats, err = _send(up)
    assert isinstance(err, httpx.ConnectError) and calls["n"] == 3
    assert "network_hold_s" not in stats


def test_refused_during_the_hold_stops_it(tmp_path, clock):
    up, calls = _upstream(tmp_path, ["dns", "dns", "dns", "dns", "refused", "dns"])
    _, stats, err = _send(up)
    assert isinstance(err, httpx.ConnectError) and calls["n"] == 5
    assert stats["network_hold_s"] == pytest.approx(3.0) and stats["network_hold_end"] == "upstream"


def test_an_error_that_no_longer_looks_offline_ends_the_hold(tmp_path, clock):
    up, calls = _upstream(tmp_path, ["dns"] * 4 + ["plain"] * 5)   # DNS back, connect still fails
    _, stats, err = _send(up)
    assert isinstance(err, httpx.ConnectError) and calls["n"] == 5
    assert stats["network_hold_end"] == "upstream"


def test_a_client_that_left_is_never_sent_later(tmp_path, clock):
    up, calls = _upstream(tmp_path, ["dns"] * 3)

    async def gone():
        return True
    _, stats, err = _send(up, client_gone=gone)
    assert isinstance(err, httpx.ConnectError) and calls["n"] == 3   # no held attempt went out
    assert stats["network_hold_end"] == "client_gone" and stats["connect_retries"] == 2   # sends only


def test_a_failing_liveness_probe_stops_the_hold(tmp_path, clock):
    up, calls = _upstream(tmp_path, ["dns"] * 3)

    async def broken():
        raise RuntimeError("receive channel closed")
    _, stats, err = _send(up, client_gone=broken)
    assert isinstance(err, httpx.ConnectError) and calls["n"] == 3


def test_only_completion_requests_are_held(tmp_path, clock):
    up, calls = _upstream(tmp_path, ["dns"] * 10)
    _, stats, err = _send(up, path="/v1/files")
    assert isinstance(err, httpx.ConnectError) and calls["n"] == 3 and "network_hold_s" not in stats


def test_budget_is_awake_time_then_the_error_stands(tmp_path, clock):
    up, calls = _upstream(tmp_path, ["dns"] * 1000, hold=30.0)
    _, stats, err = _send(up)
    assert isinstance(err, httpx.ConnectError)
    assert stats["network_hold_s"] == pytest.approx(30.0)   # 1+2+4+8+10+5 (last sleep clipped)


def test_hold_off_and_garbage_config(tmp_path, clock):
    for hold in (0.0, -5.0, float("nan")):
        up, calls = _upstream(tmp_path, ["dns"] * 10, hold=hold)
        _, stats, err = _send(up)
        assert isinstance(err, httpx.ConnectError) and calls["n"] == 3 and "network_hold_s" not in stats


def test_hold_is_clamped_below_the_client_timeout(tmp_path, clock):
    up, _ = _upstream(tmp_path, ["dns"] * 10_000, hold=10_000.0)
    _, stats, err = _send(up)
    assert isinstance(err, httpx.ConnectError) and stats["network_hold_s"] == pytest.approx(240.0)
    assert stats["network_hold_end"] == "offline"


@pytest.mark.parametrize("header_s, read_s, want", [
    (180.0, 600.0, 240.0),      # default: the 240 s clamp
    (300.0, 600.0, 240.0),      # shared deadline clips the header wait
    (600.0, 600.0, 240.0),
    (0.0, 600.0, 240.0),        # shared deadline also applies with header limit off
])
def test_hold_budget_leaves_room_for_one_attempt(tmp_path, header_s, read_s, want):
    cfg = Config(home=tmp_path, upstream_network_hold_s=240.0, upstream_header_timeout_s=header_s,
                 upstream_read_timeout_s=read_s, upstream_connect_timeout_s=10.0)
    assert Upstream(cfg)._network_hold_s() == pytest.approx(want)


def test_a_recent_wake_holds_a_plain_connect_error(tmp_path, clock, monkeypatch):
    up, _ = _upstream(tmp_path, ["plain"] * 4)
    _, stats, err = _send(up)
    assert isinstance(err, httpx.ConnectError)              # awake, no errno: no hold (fail fast)
    monkeypatch.setattr(up_mod, "HOST_WAKE_CLOCK", types.SimpleNamespace(age=lambda: 5.0))
    up, _ = _upstream(tmp_path, ["plain"] * 4)
    status, stats, err = _send(up)
    assert err is None and status == 200 and stats["network_hold_s"] > 0


# ---- the row ------------------------------------------------------------------------------------

class _Tel:
    def __init__(self):
        self.ev = []

    def emit(self, e):
        self.ev.append(e)


class _Req:
    method = "POST"

    class url:  # noqa: N801
        path = "/v1/messages"

    headers = {"x-request-id": "r", "x-claude-code-session-id": "s"}
    scope = {"raw_path": b"/v1/messages", "query_string": b"",
             "headers": [(b"content-type", b"application/json")]}

    async def body(self):
        return b'{"model":"m","messages":[{"role":"user","content":"hi"}]}'


class _HeldThenFailed:
    def build_url(self, k, p, q):
        return "http://up" + p

    def endpoint_id(self, client_kind):
        return "anthropic"

    async def inject_auth(self, headers, client_kind, *, raw_headers=None):
        return headers

    async def send_stream(self, m, u, *, headers, content, stats=None):
        stats.update(network_hold_s=12.5, network_hold_end="offline", connect_retries=9)
        raise _err(httpx.Request(m, u), "dns")


@pytest.mark.parametrize("handler", ["passthrough", "shadow"])
def test_row_carries_network_hold_ms_and_counts_as_host_side(handler):
    tel = _Tel()
    if handler == "passthrough":
        asyncio.run(passthrough.handle(_Req(), _HeldThenFailed(), tel))
    else:
        asyncio.run(shadow_h.handle(_Req(), _HeldThenFailed(), tel, None))
    (ev,) = tel.ev
    assert ev.network_hold_ms == pytest.approx(12500.0) and ev.network_hold_end == "offline"
    assert ev.upstream_error_wait_ms >= 0
    row = {"is_error": ev.is_error, "error_cause": ev.error_cause, "host_wake_age_s": None,
           "network_hold_end": ev.network_hold_end}
    assert is_host_sleep_failure(row)
    assert not is_host_sleep_failure({**row, "network_hold_end": "upstream"})   # judged as upstream
    assert not is_host_sleep_failure({**row, "network_hold_end": "upstream", "host_wake_age_s": 5.0})
    assert not is_host_sleep_failure({**row, "network_hold_end": "recovered", "is_error": False})
