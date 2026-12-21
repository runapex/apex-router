"""Catch-up run of the job outcome labels (scripts/job_outcome_labels.py) from the 30-minute `collect` job.

Why (2026-12-21): the nightly step runs the label script at 09:00. On 3 days it labelled 0 jobs: the Mac was in
dark wake, or woke 2 s before, and the upstream was not ready. Manual runs later labelled all jobs.

``maybe_run`` starts the label script only when all checks pass, in this order:

1. The marker file ``<apex home>/labels/job_outcomes.on`` exists.                       else "off"
2. ``labels/job_outcomes.jsonl`` is older than 20 hours (mtime), or does not exist.     else "fresh"
3. The last catch-up try (``labels/job_outcomes.catchup.json``) is older than 2 hours.  else "throttled"
4. ``--dry-run`` of the script reports 1 or more jobs with no label.                    else "none-pending"
5. The power state is "awake": the newest Sleep/Wake/DarkWake line of ``pmset -g log``
   is a Wake line that is 120 s old or older.                                           else "not-awake"
6. GET <base>/health of the local proxy gives an HTTP status below 500 in 5 s.          else "no-upstream"

Then it writes the state file and runs the script (``--limit 400 --max-seconds 600``, 900 s limit): "ran".
A failure of the module itself gives "error". It never raises.

Each outside effect is an injected function (clock, power state, probe, script runner). Each step has a time limit.
The state file holds times and counts only. The return value holds a reason code and a count only: no job text,
no URL and no key.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

SCRIPT = "job_outcome_labels.py"
FRESH_S = 20 * 3600          # a labels file newer than this: the nightly run worked
THROTTLE_S = 2 * 3600        # least time between two catch-up tries
DRY_RUN_TIMEOUT = 60         # seconds: the dry run reads meta.json files only
PMSET_TIMEOUT = 5
WAKE_SETTLE_S = 120          # a newer Wake line: the network is not ready (12-21: the Mac woke 2 s before the run)
PROBE_TIMEOUT = 5
RUN_TIMEOUT = 900            # subprocess limit; the script stops itself at --max-seconds 600
RUN_ARGS = ("--limit", "400", "--max-seconds", "600")
MODELS_JSON = Path.home() / ".pi" / "agent" / "models.json"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

_PENDING = re.compile(r"^job outcome labels: (\d+) ended pi jobs with no label")
_LABELLED = re.compile(r"^\s*labelled (\d+), not labelled \d+", re.M)
# The domain column is padded with spaces, so "\s\s" refuses the domain "Wake Requests" (a line of each sleep).
_POWER = re.compile(r"^(\d{4}-\d{2}-\d{2} [0-9:]{8} [+-]\d{4}) (Sleep|Wake|DarkWake)\s\s")


def apex_home() -> Path:
    """The same home as the label script and the nightly step (APEX_ROUTER_HOME, else ~/.apex-router)."""
    return Path(os.environ.get("APEX_ROUTER_HOME") or Path.home() / ".apex-router")


def _run_script(args: tuple[str, ...], timeout: int) -> tuple[int, str]:
    from .nightly import _run_script as run  # one runner for the nightly step and the catch-up
    return run(SCRIPT, *args, timeout=timeout)


def _pmset_log() -> str:
    """Output of `pmset -g log`, 5 s limit. Any error gives an empty text (power state "unknown")."""
    try:
        p = subprocess.run(["pmset", "-g", "log"], capture_output=True, text=True, timeout=PMSET_TIMEOUT)
        return p.stdout if p.returncode == 0 else ""       # a failed pmset: its output can be a part of the log
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def power_state(log: Callable[[], str] = _pmset_log, now: Callable[[], float] = time.time) -> str:
    """dark-wake | awake | just-woke | unknown from the newest Sleep/Wake/DarkWake line (az-token-keepwarm has the
    same method). "awake" needs a Wake line that is WAKE_SETTLE_S old or older. Any error gives "unknown"."""
    try:
        last = None
        for line in (log() or "").splitlines():
            m = _POWER.match(line)
            if m:
                last = m
        if last is None or last.group(2) == "Sleep":
            return "unknown"
        if last.group(2) == "DarkWake":
            return "dark-wake"
        at = datetime.strptime(last.group(1), "%Y-%m-%d %H:%M:%S %z").timestamp()
        return "awake" if now() - at >= WAKE_SETTLE_S else "just-woke"
    except Exception:  # noqa: BLE001
        return "unknown"


def is_local_url(url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(url)
        return u.scheme == "http" and u.hostname in LOCAL_HOSTS and u.username is None and u.password is None
    except ValueError:
        return False


def proxy_base(models_json: Path | None = None) -> str | None:
    """baseUrl of pi's `foundry` provider (the same field as `proxy()` of the label script). No key read:
    the probe needs no key. None when the file is bad or the URL is not the local proxy."""
    try:
        with open(models_json or MODELS_JSON) as fh:
            base = str(json.load(fh)["providers"]["foundry"].get("baseUrl", ""))
    except Exception:  # noqa: BLE001
        return None
    return base.rstrip("/") if is_local_url(base) else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def probe(base: str | None = None, timeout: float = PROBE_TIMEOUT) -> bool:
    """True when GET <base>/health gives an HTTP answer below 500 in `timeout` s. A connection error, a time-out
    and a status of 500 or more give False. A redirect is not followed (its 3xx status counts as an answer)."""
    base = proxy_base() if base is None else base
    if not base or not is_local_url(base):
        return False
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect).open(base + "/health", timeout=timeout) as r:
            return int(r.status) < 500
    except urllib.error.HTTPError as e:
        return int(e.code) < 500
    except Exception:  # noqa: BLE001
        return False


def _mtime(p: Path) -> float | None:
    try:
        return p.stat().st_mtime
    except OSError:
        return None


def _last_try(state: Path) -> float:
    try:
        with open(state) as fh:
            v = json.load(fh).get("last_try")
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def _write_state(state: Path, data: dict) -> None:
    tmp = state.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, state)


def maybe_run(home: Path | None = None, *, clock: Callable[[], float] = time.time,
              power: Callable[[], str] = power_state, reachable: Callable[[], bool] = probe,
              runner: Callable[[tuple[str, ...], int], tuple[int, str]] = _run_script) -> tuple[str, int]:
    """(reason code, labelled count). Codes: off, fresh, throttled, none-pending, not-awake, no-upstream, ran,
    error. Never raises."""
    try:
        labels = (Path(home) if home is not None else apex_home()) / "labels"
        if not (labels / "job_outcomes.on").is_file():
            return "off", 0
        now = clock()
        m = _mtime(labels / "job_outcomes.jsonl")
        if m is not None and now - m < FRESH_S:
            return "fresh", 0
        state = labels / "job_outcomes.catchup.json"
        if now - _last_try(state) < THROTTLE_S:
            return "throttled", 0
        _, out = runner(("--dry-run",), DRY_RUN_TIMEOUT)
        hit = _PENDING.match((out or "").splitlines()[0] if out else "")
        if not hit:
            return "error", 0             # the dry run failed or timed out: no count
        if int(hit.group(1)) < 1:
            return "none-pending", 0
        if power() != "awake":
            return "not-awake", 0
        if not reachable():
            return "no-upstream", 0
        _write_state(state, {"last_try": round(now, 1)})        # before the try: a hung run also throttles
        rc, out = runner(RUN_ARGS, RUN_TIMEOUT)
        got = _LABELLED.search(out or "")
        n = int(got.group(1)) if got else 0
        _write_state(state, {"last_try": round(now, 1), "rc": int(rc), "labelled": n})
        return "ran", n
    except Exception:  # noqa: BLE001 - the collect job must not stop on this step
        return "error", 0
