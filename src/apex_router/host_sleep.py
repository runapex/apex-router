"""Host sleep: one rule for "this failure is the laptop, not the upstream".

Live finding (2026-11-17): 37/37 ConnectError rows in 7 days (8/8 bursts) started within 0-2 s of a
macOS DarkWake (lid closed, no network) or the first second of a lid-open Wake, before Wi-Fi came
back. The bursts read as an upstream fault: zeno p = 99.10% instead of 99.93% awake-only, a fitted
"degraded regime", and transport pressure. The proxy now writes `host_wake_age_s` (telemetry v14):
seconds since it saw the host wake (the wall clock jumped against the monotonic clock, which stops
while the host sleeps). None = no wake seen since the proxy started, or a pre-v14 row.

A failure is host-side when the proxy RAISED before any upstream response (the cause is an
exception class: not `http_*`, not `midstream_*`) within HOST_WAKE_WINDOW_S of a wake. An `http_*`
row (the upstream answered), a `midstream_*` row (the response had started) and a refused
connection (`transport_detail.errno` ECONNREFUSED: a host answered) always count as upstream. Not covered: a network drop just BEFORE sleep (the wake is not known yet when that row
is written), and a stream that broke because the host slept during it (kept as upstream: safe side).
A raised error after the proxy HELD the request for the network is host-side when the hold ended
still offline or because the client left (`network_hold_end` offline | client_gone, v14).
New rows also require `network_hold_reason` sleep; awake DNS holds do not count as sleep.
Legacy rows without a reason keep the previous rule.
A hold that ended on an upstream-side error (`upstream`) is never host-side, even near a wake.
"""
from __future__ import annotations

import errno
import math

# The ~15 s heartbeat samples the clocks, so a wake is seen at most ~15 s late (age reads low by
# that much). 60 s covers the measured DarkWake windows (2-45 s) and the Wi-Fi rejoin after a Wake.
HOST_WAKE_WINDOW_S = 60.0
HOST_SIDE_HOLD_ENDS = frozenset({"offline", "client_gone"})
_REFUSED = frozenset({errno.ECONNREFUSED})


def is_host_sleep_failure(row: dict) -> bool:
    """True for an error row the proxy raised within HOST_WAKE_WINDOW_S of a host wake."""
    if not isinstance(row, dict) or not row.get("is_error"):
        return False
    cause = row.get("error_cause")
    if not isinstance(cause, str) or not cause or cause.startswith(("http_", "midstream_")):
        return False
    end = row.get("network_hold_end")
    reason = row.get("network_hold_reason")
    if reason == "dns":
        return False
    if end in HOST_SIDE_HOLD_ENDS:
        return reason in (None, "sleep")  # keep legacy rows readable
    if end == "upstream":
        return False                    # the hold saw the network back and the upstream fail
    detail = row.get("transport_detail")
    if isinstance(detail, dict) and detail.get("errno") in _REFUSED:
        return False                    # a refused connection reached a host: upstream side
    age = row.get("host_wake_age_s")
    if not isinstance(age, (int, float)) or isinstance(age, bool) or not math.isfinite(age):
        return False
    return 0.0 <= age <= HOST_WAKE_WINDOW_S
