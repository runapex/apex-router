"""label_catchup: the catch-up run of the job outcome labels from the `collect` job. No network, no pmset, no model."""
from __future__ import annotations

import importlib
import json
import os
import subprocess

import pytest

from apex_router import label_catchup as lc

NOW = 2_000_000_000.0
SECRET = "SECRET-BRIEF-TEXT http://127.0.0.1:9/key=sk-123"
DRY_OK = "job outcome labels: 3 ended pi jobs with no label (judge j, group 10)"
RUN_OK = "job outcome labels: 3 ended pi jobs with no label (judge j, group 10)\n  labelled 3, not labelled 0 (the next run takes them again); tokens {}"


class Fake:
    """Records the order of the outside calls."""

    def __init__(self, dry=DRY_OK, run=RUN_OK, power="awake", up=True):
        self.calls, self.dry, self.run, self.pw, self.up = [], dry, run, power, up

    def runner(self, args, timeout):
        self.calls.append(("dry" if args == ("--dry-run",) else "run", args, timeout))
        out = self.dry if args == ("--dry-run",) else self.run
        if isinstance(out, BaseException):
            raise out
        return 0, out

    def power(self):
        self.calls.append(("power",))
        return self.pw

    def reachable(self):
        self.calls.append(("probe",))
        return self.up

    def go(self, home, now=NOW):
        return lc.maybe_run(home, clock=lambda: now, power=self.power, reachable=self.reachable, runner=self.runner)


@pytest.fixture
def home(tmp_path):
    (tmp_path / "labels").mkdir()
    (tmp_path / "labels" / "job_outcomes.on").write_text("")
    return tmp_path


def _labels_mtime(home, age):
    p = home / "labels" / "job_outcomes.jsonl"
    p.write_text("{}\n")
    os.utime(p, (NOW - age, NOW - age))


def _state(home):
    return json.loads((home / "labels" / "job_outcomes.catchup.json").read_text())


def test_off_without_the_marker(tmp_path):
    f = Fake()
    assert f.go(tmp_path) == ("off", 0)
    assert f.calls == [] and not (tmp_path / "labels").exists()


def test_fresh_when_the_labels_file_is_newer_than_20_hours(home):
    _labels_mtime(home, 20 * 3600 - 60)
    f = Fake()
    assert f.go(home) == ("fresh", 0) and f.calls == []


def test_an_old_labels_file_does_not_stop_the_run(home):
    _labels_mtime(home, 20 * 3600 + 60)
    f = Fake()
    assert f.go(home) == ("ran", 3)


def test_throttled_for_2_hours_after_a_try(home):
    (home / "labels" / "job_outcomes.catchup.json").write_text(json.dumps({"last_try": NOW - 2 * 3600 + 60}))
    f = Fake()
    assert f.go(home) == ("throttled", 0) and f.calls == []
    assert Fake().go(home, now=NOW + 120) == ("ran", 3)


def test_none_pending_stops_before_the_power_check(home):
    f = Fake(dry="job outcome labels: 0 ended pi jobs with no label (judge j, group 10)")
    assert f.go(home) == ("none-pending", 0)
    assert [c[0] for c in f.calls] == ["dry"]
    assert f.calls[0][2] == lc.DRY_RUN_TIMEOUT
    assert not (home / "labels" / "job_outcomes.catchup.json").exists()


@pytest.mark.parametrize("state", ["dark-wake", "unknown", ""])
def test_not_awake_stops_before_the_probe(home, state):
    f = Fake(power=state)
    assert f.go(home) == ("not-awake", 0)
    assert [c[0] for c in f.calls] == ["dry", "power"]


def test_no_upstream_stops_before_the_run(home):
    f = Fake(up=False)
    assert f.go(home) == ("no-upstream", 0)
    assert [c[0] for c in f.calls] == ["dry", "power", "probe"]
    assert not (home / "labels" / "job_outcomes.catchup.json").exists()


def test_ran_runs_the_script_with_the_limits_and_writes_the_state(home):
    f = Fake()
    assert f.go(home) == ("ran", 3)
    assert [c[0] for c in f.calls] == ["dry", "power", "probe", "run"]
    assert f.calls[-1][1:] == (("--limit", "400", "--max-seconds", "600"), 900)
    st = _state(home)
    assert st == {"last_try": NOW, "rc": 0, "labelled": 3}
    assert oct((home / "labels" / "job_outcomes.catchup.json").stat().st_mode & 0o777) == "0o600"


def test_the_state_file_is_written_before_the_try(home):
    seen = {}

    class F(Fake):
        def runner(self, args, timeout):
            if args != ("--dry-run",):
                seen["state"] = _state(home)
            return super().runner(args, timeout)
    assert F().go(home) == ("ran", 3)
    assert seen["state"] == {"last_try": NOW}


def test_a_hung_run_still_throttles_the_next_try(home, monkeypatch):
    # the default runner (nightly._run_script) stops the script at 900 s and gives a failure text
    from apex_router import nightly
    seen = []

    def fake_run(cmd, **k):
        seen.append(k["timeout"])
        if "--dry-run" in cmd:
            return subprocess.CompletedProcess(cmd, 0, DRY_OK, "")
        raise subprocess.TimeoutExpired(cmd, k["timeout"])
    monkeypatch.setattr(nightly.subprocess, "run", fake_run)
    f = Fake()
    assert lc.maybe_run(home, clock=lambda: NOW, power=f.power, reachable=f.reachable) == ("ran", 0)
    assert seen == [lc.DRY_RUN_TIMEOUT, 900]
    assert _state(home) == {"last_try": NOW, "rc": 2, "labelled": 0}
    assert Fake().go(home, now=NOW + 1800) == ("throttled", 0)


def test_a_runner_that_raises_gives_error_and_keeps_the_throttle(home):
    f = Fake(run=subprocess.TimeoutExpired(["x"], 900))
    assert f.go(home) == ("error", 0)
    assert _state(home) == {"last_try": NOW}
    assert Fake().go(home, now=NOW + 1800) == ("throttled", 0)


def test_a_hung_dry_run_gives_error_and_no_state(home, monkeypatch):
    # the default runner gets the time-out of the subprocess as a failure text (nightly._run_script)
    from apex_router import nightly

    def fake_run(*a, **k):
        assert k["timeout"] == lc.DRY_RUN_TIMEOUT
        raise subprocess.TimeoutExpired(a[0], k["timeout"])
    monkeypatch.setattr(nightly.subprocess, "run", fake_run)
    f = Fake()
    code = lc.maybe_run(home, clock=lambda: NOW, power=f.power, reachable=f.reachable)
    assert code == ("error", 0) and f.calls == []
    assert not (home / "labels" / "job_outcomes.catchup.json").exists()


@pytest.mark.parametrize("dry", ["", "(job_outcome_labels.py failed to run: TimeoutExpired)", "job outcome labels: stopped (OSError)"])
def test_a_dry_run_with_no_count_gives_error(home, dry):
    f = Fake(dry=dry)
    assert f.go(home) == ("error", 0) and [c[0] for c in f.calls] == ["dry"]


def test_ran_with_no_labelled_line_counts_0(home):
    assert Fake(run="another label run is active; skipped").go(home) == ("ran", 0)


def test_never_raises_on_a_bad_clock(home):
    def bad():
        raise RuntimeError(SECRET)
    assert lc.maybe_run(home, clock=bad) == ("error", 0)


def test_a_bad_state_file_counts_as_no_try(home):
    (home / "labels" / "job_outcomes.catchup.json").write_text("not json " + SECRET)
    assert Fake().go(home) == ("ran", 3)
    assert SECRET not in (home / "labels" / "job_outcomes.catchup.json").read_text()


def test_no_text_in_the_state_file_or_the_result(home):
    f = Fake(dry=DRY_OK + "\n" + SECRET, run=RUN_OK + "\n" + SECRET)
    res = f.go(home)
    assert res == ("ran", 3)
    blob = (home / "labels" / "job_outcomes.catchup.json").read_text() + repr(res)
    assert "SECRET" not in blob and "http" not in blob and "sk-" not in blob


def test_a_state_file_that_cannot_be_written_stops_before_the_run(home, monkeypatch):
    # with no state file there is no 2 hour wait: a run on each collect is worse than no run
    def boom(state, data):
        raise OSError(30, "read-only")
    monkeypatch.setattr(lc, "_write_state", boom)
    f = Fake()
    assert f.go(home) == ("error", 0)
    assert [c[0] for c in f.calls] == ["dry", "power", "probe"]


# ---- power state (port of az-token-keepwarm power_state) ----

PMSET = """2026-12-19 08:59:00 +0100 Sleep               	Entering Sleep state due to 'Idle Sleep'
2026-12-19 09:00:00 +0100 DarkWake            	DarkWake from Deep Idle [CDNP] : due to RTC/Maintenance
2026-12-19 09:00:01 +0100 Assertions          	PID 1 Created
"""


WAKE = "2026-12-19 09:10:00 +0100 Wake                \tWake from Deep Idle [CDNP] : due to UserActivity\n"
WAKE_AT = 1797667800.0          # 2026-12-19 09:10:00 +0100


@pytest.mark.parametrize("log,want", [
    (PMSET, "dark-wake"),
    (PMSET + WAKE, "awake"),
    (PMSET + "2026-12-19 09:20:00 +0100 Sleep               \tEntering Sleep\n", "unknown"),
    # "Wake Requests" is another domain (pmset writes it at each sleep): it is not a Wake line
    (PMSET + "2026-12-19 09:00:02 +0100 Wake Requests       \t[process=mDNSResponder request=Maintenance]\n", "dark-wake"),
    (PMSET + WAKE + "2026-12-19 09:20:00 +0100 Sleep               \tEntering Sleep\n"
     + "2026-12-19 09:20:02 +0100 Wake Requests       \t[process=mDNSResponder request=Maintenance]\n", "unknown"),
    ("", "unknown"),
    ("garbage\nWake from nothing\n", "unknown"),
])
def test_power_state_uses_the_newest_line(log, want):
    assert lc.power_state(lambda: log, now=lambda: WAKE_AT + 3600) == want


@pytest.mark.parametrize("age,want", [(2, "just-woke"), (119, "just-woke"), (120, "awake"), (-30, "just-woke")])
def test_a_wake_line_newer_than_120_s_is_not_awake(age, want):
    # 2026-12-21: the Mac woke 2 s before the nightly run and each judge call timed out
    assert lc.power_state(lambda: PMSET + WAKE, now=lambda: WAKE_AT + age) == want


def test_wake_time_uses_the_zone_of_the_line():
    from datetime import datetime, timezone
    assert datetime(2026, 12, 19, 8, 10, tzinfo=timezone.utc).timestamp() == WAKE_AT


def test_just_woke_stops_the_run(home):
    f = Fake(power="just-woke")
    assert f.go(home) == ("not-awake", 0)
    assert [c[0] for c in f.calls] == ["dry", "power"]             # no probe, no label run


def test_power_state_with_a_bad_time_is_unknown():
    bad = "2026-13-45 09:10:00 +0100 Wake                \tWake from Deep Idle\n"
    assert lc.power_state(lambda: bad, now=lambda: WAKE_AT) == "unknown"


def test_power_state_never_raises():
    def bad():
        raise OSError("x")
    assert lc.power_state(bad) == "unknown"


def test_pmset_log_has_a_5_s_limit(monkeypatch):
    seen = {}

    def fake_run(cmd, **k):
        seen.update(cmd=cmd, timeout=k["timeout"])
        raise subprocess.TimeoutExpired(cmd, k["timeout"])
    monkeypatch.setattr(lc.subprocess, "run", fake_run)
    assert lc._pmset_log() == "" and lc.power_state() == "unknown"
    assert seen == {"cmd": ["pmset", "-g", "log"], "timeout": 5}


def test_pmset_log_of_a_failed_pmset_is_empty(monkeypatch):
    # a part of the log can end at an old Wake line: the state must be "unknown", not "awake"
    def fake_run(cmd, **k):
        return subprocess.CompletedProcess(cmd, 1, stdout=PMSET + WAKE, stderr="")
    monkeypatch.setattr(lc.subprocess, "run", fake_run)
    assert lc._pmset_log() == "" and lc.power_state() == "unknown"
    monkeypatch.setattr(lc.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, stdout=PMSET + WAKE, stderr=""))
    assert lc._pmset_log() == PMSET + WAKE


# ---- probe ----

@pytest.fixture
def wire(monkeypatch):
    """No socket: the last step of urllib (`HTTPHandler.http_open`) gives a prepared answer or raises. The real
    opener of `probe` (no proxy settings, no redirect) and the real urllib error steps run on that answer."""
    import io
    from email.message import Message
    from urllib.response import addinfourl
    box = {"status": 200, "location": None, "raise": None, "urls": []}

    def http_open(self, req):
        box["urls"].append(req.full_url)
        if box["raise"] is not None:
            raise box["raise"]
        h = Message()
        if box["location"]:
            h["Location"] = box["location"]
        r = addinfourl(io.BytesIO(b""), h, req.full_url, box["status"])
        r.msg = "x"
        return r
    monkeypatch.setattr(lc.urllib.request.HTTPHandler, "http_open", http_open)
    return box


@pytest.mark.parametrize("status,ok", [(200, True), (401, True), (404, True), (302, True), (500, False), (503, False)])
def test_probe_counts_each_status_below_500(wire, status, ok):
    wire["status"] = status
    assert lc.probe("http://127.0.0.1:8788") is ok
    assert wire["urls"] == ["http://127.0.0.1:8788/health"]


@pytest.mark.parametrize("status", [301, 302, 307])
def test_probe_does_not_follow_a_redirect(wire, status):
    wire.update(status=status, location="http://127.0.0.1:8788/other")
    assert lc.probe("http://127.0.0.1:8788") is True            # an answer below 500
    assert wire["urls"] == ["http://127.0.0.1:8788/health"]     # one request: the Location is not opened


def test_probe_refused_connection_and_remote_url(wire):
    wire["raise"] = lc.urllib.error.URLError(ConnectionRefusedError(61, "refused"))
    assert lc.probe("http://127.0.0.1:8788") is False
    wire["raise"] = TimeoutError()
    assert lc.probe("http://127.0.0.1:8788") is False
    wire.update({"raise": None, "urls": []})
    assert lc.probe("https://example.com") is False
    assert lc.probe("http://127.0.0.1.evil.example:1") is False
    assert wire["urls"] == []                                   # a URL that is not the local proxy gets no request


def test_probe_time_limit(monkeypatch):
    seen = {}

    class Opener:
        def open(self, url, timeout):
            seen.update(url=url, timeout=timeout)
            raise TimeoutError()
    monkeypatch.setattr(lc.urllib.request, "build_opener", lambda *h: Opener())
    assert lc.probe("http://127.0.0.1:1") is False
    assert seen == {"url": "http://127.0.0.1:1/health", "timeout": 5}


def test_proxy_base_reads_the_foundry_url_and_no_key(tmp_path):
    p = tmp_path / "models.json"
    p.write_text(json.dumps({"providers": {"foundry": {"baseUrl": "http://127.0.0.1:8788/", "apiKey": "!false"}}}))
    assert lc.proxy_base(p) == "http://127.0.0.1:8788"
    p.write_text(json.dumps({"providers": {"foundry": {"baseUrl": "https://example.com"}}}))
    assert lc.proxy_base(p) is None
    assert lc.proxy_base(tmp_path / "missing.json") is None


# ---- the collect line ----

@pytest.fixture
def ar(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_HOME", str(tmp_path))
    import apex_router.agent_runs as mod
    return importlib.reload(mod)


@pytest.mark.parametrize("res,tail", [(("ran", 4), ", labels +4"), (("ran", 0), ", labels +0"),
                                      (("fresh", 0), ""), (("no-upstream", 0), "")])
def test_collect_line_shows_labels_only_after_a_run(ar, monkeypatch, capsys, res, tail):
    monkeypatch.setattr(lc, "maybe_run", lambda *a, **k: res)
    assert ar.main(["collect"]) == 0
    assert capsys.readouterr().out.strip() == f"agent runs +0, band alerts +0, archived 0{tail}"
    assert ar.main(["collect", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["label_catchup"] == res[0]


def test_collect_survives_a_crash_of_the_catchup(ar, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(lc, "maybe_run", boom)
    assert ar.main(["collect", "--json"]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["label_catchup"] == "error"
    assert "SECRET" not in out.out + out.err


def test_collect_default_is_off_in_the_sandbox(ar, capsys):
    assert ar.main(["collect", "--json"]) == 0             # no marker in the sandbox home: no script, no probe
    assert json.loads(capsys.readouterr().out)["label_catchup"] == "off"
