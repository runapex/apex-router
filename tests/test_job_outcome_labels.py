"""scripts/job_outcome_labels.py: reply parsing, the pending filter, the nightly opt-in. No network."""
import importlib.util
import io
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "job_outcome_labels.py"


@pytest.fixture()
def mod(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("job_outcome_labels", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    monkeypatch.setattr(m, "APEX", str(tmp_path))
    monkeypatch.setattr(m, "JOB_GLOBS", [f"{tmp_path}/pi-jobs/*/meta.json"])
    monkeypatch.setattr(m, "OUT", f"{tmp_path}/labels/job_outcomes.jsonl")
    m.slept = []
    monkeypatch.setattr(m, "SLEEP", m.slept.append)  # the retry wait is injected: no test sleeps
    return m


def _row(item, **over):
    r = {"item": item, "task_type": "debug", "difficulty": 2, "xclass": "X0", "has_test_oracle": "yes",
         "outcome": "success", "evidence": "test_pass", "conf": 0.9}
    r.update(over)
    return json.dumps(r)


def _fake_urlopen(text):
    class R(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    return lambda req, timeout=0: R(text if isinstance(text, bytes) else json.dumps({"content": [{"type": "text", "text": text}], "usage": {"input_tokens": 5}}).encode())


def test_ask_keeps_only_valid_rows_of_the_asked_items(mod, monkeypatch):
    text = "\n".join([
        "Here are the labels:",            # prose line: ignored
        _row("a"),                          # valid
        _row("b", outcome="great"),         # bad enum: dropped
        _row("zzz"),                        # not asked: dropped
        _row("a", outcome="fail"),          # second row for one item: the first stays
        "{not json",                        # broken line: ignored
        "```" + _row("c", conf="x") + "```",  # code fence and a bad conf: kept, conf 0.5
    ])
    monkeypatch.setattr(mod, "_open", _fake_urlopen(text))
    rows, usage = mod.ask("http://127.0.0.1:1", "k", [{"item": "a"}, {"item": "b"}, {"item": "c"}])
    got = {r["item"]: r for r in rows}
    assert set(got) == {"a", "c"}
    assert got["a"]["outcome"] == "success" and got["a"]["difficulty"] == "2"
    assert got["c"]["conf"] == 0.5
    assert usage == {"input_tokens": 5}


def _job(tmp_path, jid, **over):
    d = tmp_path / "pi-jobs" / jid
    d.mkdir(parents=True)
    meta = {"id": jid, "kind": "pi", "state": "done", "agent": "worker", "cwd": "/x/repo", "created": 2_000_000_000_000,
            "task": "TASK: fix the parser and run the tests. " * 3, "usage": {"turns": 7},
            "argv": ["pi", "--model", "m-sonnet", "--thinking", "high"], "route_arm": "worker-sonnet-test", "route_eligible": True}
    meta.update(over)
    (d / "meta.json").write_text(json.dumps(meta))
    (d / "result.md").write_text("CHANGED x TESTED 3 passed")
    return meta


def test_pending_filters_and_carries_no_text_into_the_facts(mod, tmp_path, monkeypatch):
    monkeypatch.setattr(mod.time, "time", lambda: 2_000_000_100.0)
    _job(tmp_path, "j1")
    _job(tmp_path, "j2", state="running")           # not ended
    _job(tmp_path, "j3", kind="xval")                # not a pi job
    _job(tmp_path, "j4", task="short")               # no real brief
    _job(tmp_path, "j5", created=1_000_000_000_000)  # too old
    _job(tmp_path, "j6")
    (tmp_path / "labels").mkdir()
    (tmp_path / "labels" / "job_outcomes.jsonl").write_text(json.dumps({"job": "j6"}) + "\n")  # labelled already
    todo = mod.pending(30, 0)
    assert [f["job"] for _, f in todo] == ["j1"]
    item, facts = todo[0]
    assert item["brief"].startswith("TASK:") and item["final_report"].startswith("CHANGED")
    assert facts["model"] == "m-sonnet" and facts["route_arm"] == "worker-sonnet-test" and facts["turns"] == 7
    assert "task" not in facts and "brief" not in facts and "final_report" not in facts


def test_run_writes_labels_without_text_and_is_fail_open(mod, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mod.time, "time", lambda: 2_000_000_100.0)
    _job(tmp_path, "j1")
    _job(tmp_path, "j2")
    monkeypatch.setattr(mod, "proxy", lambda: ("http://127.0.0.1:1", "k"))
    monkeypatch.setattr(mod, "_open", _fake_urlopen(_row("j1", outcome="partial")))  # j2 gets no row
    a = type("A", (), {"max_age_days": 30, "limit": 0, "group": 10, "dry_run": False, "strict": False})()
    assert mod.run(a) == 0
    rows = [json.loads(x) for x in Path(mod.OUT).read_text().splitlines()]
    assert [r["job"] for r in rows] == ["j1"] and rows[0]["outcome"] == "partial" and rows[0]["labeler"].startswith(mod.JUDGE)
    assert "fix the parser" not in Path(mod.OUT).read_text() and "CHANGED" not in Path(mod.OUT).read_text()
    assert [f["job"] for _, f in mod.pending(30, 0)] == ["j2"]  # the next run takes it again
    a.strict = True
    assert mod.run(a) == 1


def test_proxy_refuses_a_base_url_that_is_not_local(mod, tmp_path, monkeypatch):
    p = tmp_path / "models.json"
    p.write_text(json.dumps({"providers": {"foundry": {"baseUrl": "https://example.com", "apiKey": "k"}}}))
    monkeypatch.setattr(mod, "MODELS_JSON", str(p))
    with pytest.raises(RuntimeError):
        mod.proxy()


def test_nightly_step_is_opt_in(tmp_path, monkeypatch):
    from apex_router import nightly
    calls = []
    monkeypatch.setattr(nightly, "_run_script", lambda *a, **k: (calls.append(a), (0, "ok"))[1])
    assert "skipped" in nightly._job_outcomes_section(tmp_path)
    assert calls == []
    (tmp_path / "labels").mkdir()
    (tmp_path / "labels" / "job_outcomes.on").write_text("")
    assert "ok" in nightly._job_outcomes_section(tmp_path)
    assert calls and calls[0][0] == "job_outcome_labels.py"


# --- xval h1dg (2026-12-17) ---

@pytest.mark.parametrize("url,ok", [
    ("http://127.0.0.1:8788", True), ("http://localhost:8788/x", True), ("http://[::1]:8788", True),
    ("http://127.0.0.1.evil.example", False), ("http://127.0.0.1@evil.example", False), ("http://localhost.evil.example:80", False),
    ("https://127.0.0.1:8788", False), ("http://user:pw@127.0.0.1:8788", False), ("ftp://127.0.0.1", False), ("", False), ("127.0.0.1:8788", False),
])
def test_is_local_url_needs_an_exact_loopback_host(mod, url, ok):
    assert mod.is_local_url(url) is ok


def test_proxy_checks_the_url_before_it_runs_the_key_command(mod, tmp_path, monkeypatch):
    p = tmp_path / "models.json"
    p.write_text(json.dumps({"providers": {"foundry": {"baseUrl": "http://127.0.0.1.evil.example", "apiKey": "!echo k"}}}))
    monkeypatch.setattr(mod, "MODELS_JSON", str(p))
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: pytest.fail("the key command ran for a remote URL"))
    with pytest.raises(RuntimeError):
        mod.proxy()
    with pytest.raises(ValueError):
        mod.ask("http://127.0.0.1.evil.example", "k", [{"item": "a"}])


def test_a_failed_key_command_never_prints_the_command_or_the_key(mod, tmp_path, monkeypatch, capsys):
    import subprocess
    p = tmp_path / "models.json"
    p.write_text(json.dumps({"providers": {"foundry": {"baseUrl": "http://127.0.0.1:1", "apiKey": "!printf sk-review-canary; sleep 61"}}}))
    monkeypatch.setattr(mod, "MODELS_JSON", str(p))

    def boom(cmd, **k):
        raise subprocess.TimeoutExpired(cmd, 60)
    monkeypatch.setattr(mod.subprocess, "run", boom)
    with pytest.raises(RuntimeError) as ei:
        mod.proxy()
    assert "canary" not in str(ei.value) and ei.value.__cause__ is None
    monkeypatch.setattr(mod.time, "time", lambda: 2_000_000_100.0)
    _job(tmp_path, "j1")
    monkeypatch.setattr(mod.sys, "argv", ["x", "--strict"])
    assert mod.main() == 1
    out = capsys.readouterr()
    assert "canary" not in out.out + out.err and "printf" not in out.out + out.err


def test_bad_judge_replies_do_not_stop_the_run_or_write_a_row(mod, tmp_path, monkeypatch):
    monkeypatch.setattr(mod.time, "time", lambda: 2_000_000_100.0)
    _job(tmp_path, "j1")
    monkeypatch.setattr(mod, "proxy", lambda: ("http://127.0.0.1:1", "k"))
    a = type("A", (), {"max_age_days": 30, "limit": 0, "group": 10, "dry_run": False, "strict": False})()
    hostile = "\n".join(['{"item": []}', '{"item": {"a": 1}}', "[1, 2]", '"text"', "null",
                         _row("j1", outcome=["success"]), _row("j1", xclass=None), _row("j1", difficulty=True)])
    monkeypatch.setattr(mod, "_open", _fake_urlopen(hostile))
    assert mod.run(a) == 0
    assert not Path(mod.OUT).exists() or Path(mod.OUT).read_text() == ""
    for raw in (b"[]", b"not json", b'{"content": "x", "usage": []}', b"x" * (mod.MAX_REPLY_BYTES + 5)):
        monkeypatch.setattr(mod, "_open", _fake_urlopen(raw))
        assert mod.run(a) == 0
    assert not Path(mod.OUT).exists() or Path(mod.OUT).read_text() == ""
    assert [f["job"] for _, f in mod.pending(30, 0)] == ["j1"]


def test_one_job_id_in_two_folders_gives_one_row(mod, tmp_path, monkeypatch):
    monkeypatch.setattr(mod.time, "time", lambda: 2_000_000_100.0)
    _job(tmp_path, "j1")
    arch = tmp_path / "pi-jobs-archive" / "j1"
    arch.mkdir(parents=True)
    (arch / "meta.json").write_text((tmp_path / "pi-jobs" / "j1" / "meta.json").read_text())
    monkeypatch.setattr(mod, "JOB_GLOBS", [f"{tmp_path}/pi-jobs/*/meta.json", f"{tmp_path}/pi-jobs-archive/*/meta.json"])
    assert [f["job"] for _, f in mod.pending(30, 0)] == ["j1"]
    monkeypatch.setattr(mod, "proxy", lambda: ("http://127.0.0.1:1", "k"))
    monkeypatch.setattr(mod, "_open", _fake_urlopen(_row("j1")))
    a = type("A", (), {"max_age_days": 30, "limit": 0, "group": 10, "dry_run": False, "strict": False})()
    assert mod.run(a) == 0 and mod.run(a) == 0
    assert len(Path(mod.OUT).read_text().splitlines()) == 1


def test_nightly_step_never_raises(tmp_path, monkeypatch):
    from apex_router import nightly
    (tmp_path / "labels").mkdir()
    (tmp_path / "labels" / "job_outcomes.on").write_text("")

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(nightly, "_run_script", boom)
    assert "unavailable" in nightly._job_outcomes_section(tmp_path)


# --- retry of a failed judge call (2026-12-18: wake-up before the network was ready, 0 of 42 labelled) ---

def _http_error(code):
    import urllib.error
    return urllib.error.HTTPError("http://127.0.0.1:1/v1/messages?key=sk-url-canary", code, "Bad Gateway", {}, None)


def _retry_setup(mod, tmp_path, monkeypatch, opens, wait=None):
    monkeypatch.setattr(mod.time, "time", lambda: 2_000_000_100.0)
    _job(tmp_path, "j1")
    keys = []

    def proxy():
        keys.append(f"sk-key-canary-{len(keys) + 1}")
        return "http://127.0.0.1:1", keys[-1]
    monkeypatch.setattr(mod, "proxy", proxy)
    sent = []

    def fake_open(req, timeout=0):
        sent.append(req.get_header("X-api-key"))
        step = opens[len(sent) - 1]
        if isinstance(step, BaseException):
            raise step
        return _fake_urlopen(step)(req, timeout)
    monkeypatch.setattr(mod, "_open", fake_open)
    attrs = {"max_age_days": 30, "limit": 0, "group": 10, "dry_run": False, "strict": False}
    if wait is not None:
        attrs["retry_wait"] = wait
    return type("A", (), attrs)(), keys, sent


def test_a_failed_judge_call_gets_one_retry_with_a_new_key(mod, tmp_path, monkeypatch, capsys):
    a, keys, sent = _retry_setup(mod, tmp_path, monkeypatch, [_http_error(502), _row("j1")])
    assert mod.run(a) == 0
    assert mod.slept == [45.0]                      # default wait, injected
    assert sent == ["sk-key-canary-1", "sk-key-canary-2"]  # the key was read again for the second try
    assert [json.loads(x)["job"] for x in Path(mod.OUT).read_text().splitlines()] == ["j1"]
    err = capsys.readouterr().err
    assert "group 1: call failed (HTTPError 502); retry in 45 s" in err
    for secret in ("canary", "fix the parser", "127.0.0.1", "Bad Gateway"):
        assert secret not in err


def test_a_second_failure_skips_the_group_and_prints_the_status_only(mod, tmp_path, monkeypatch, capsys):
    a, keys, sent = _retry_setup(mod, tmp_path, monkeypatch, [_http_error(503), ConnectionResetError("x")], wait=7)
    assert mod.run(a) == 0
    assert mod.slept == [7] and len(sent) == 2
    assert not Path(mod.OUT).exists() or Path(mod.OUT).read_text() == ""
    err = capsys.readouterr().err
    assert "(HTTPError 503); retry in 7 s" in err and "group 1: call failed (ConnectionResetError); skipped" in err
    assert "canary" not in err


def test_retry_wait_zero_means_no_retry(mod, tmp_path, monkeypatch, capsys):
    a, keys, sent = _retry_setup(mod, tmp_path, monkeypatch, [_http_error(502)], wait=0)
    assert mod.run(a) == 0
    assert mod.slept == [] and len(sent) == 1 and len(keys) == 1
    assert "group 1: call failed (HTTPError 502); skipped" in capsys.readouterr().err


def test_a_failed_key_read_at_the_retry_skips_the_group(mod, tmp_path, monkeypatch, capsys):
    a, keys, sent = _retry_setup(mod, tmp_path, monkeypatch, [_http_error(502)])
    calls = []

    def proxy():
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("the key command of the foundry provider failed")
        return "http://127.0.0.1:1", "sk-key-canary"
    monkeypatch.setattr(mod, "proxy", proxy)
    assert mod.run(a) == 0
    assert len(calls) == 2 and len(sent) == 1
    err = capsys.readouterr().err
    assert "group 1: call failed (RuntimeError); skipped" in err and "canary" not in err


def test_retry_wait_option(mod, monkeypatch):
    seen = []
    monkeypatch.setattr(mod, "run", lambda a: seen.append(a.retry_wait) or 0)
    for argv in (["x"], ["x", "--retry-wait", "0"], ["x", "--retry-wait", "10"]):
        monkeypatch.setattr(mod.sys, "argv", argv)
        assert mod.main() == 0
    assert seen == [45.0, 0.0, 10.0]



def test_a_bad_judge_reply_gets_no_retry(mod, tmp_path, monkeypatch, capsys):
    a, keys, sent = _retry_setup(mod, tmp_path, monkeypatch, [ValueError("bad reply")])
    assert mod.run(a) == 0
    assert mod.slept == [] and len(sent) == 1
    assert "group 1: call failed (ValueError); skipped" in capsys.readouterr().err


def test_after_a_failed_retry_the_later_groups_get_no_retry(mod, tmp_path, monkeypatch, capsys):
    a, keys, sent = _retry_setup(mod, tmp_path, monkeypatch, [_http_error(502), _http_error(502), _http_error(502), _http_error(502)])
    _job(tmp_path, "j2")
    _job(tmp_path, "j3")
    a.group = 1
    assert mod.run(a) == 0
    assert mod.slept == [45.0]          # one wait for the first group only
    assert len(sent) == 4               # 2 tries for group 1, then 1 try for each later group
    err = capsys.readouterr().err
    assert err.count("retry in") == 1 and err.count("skipped") == 3


# --- xval qgm3: run-wide time budget, retry state independent of the error class, the new key stays ---

def _three_jobs(mod, tmp_path, monkeypatch, opens, **kw):
    a, keys, sent = _retry_setup(mod, tmp_path, monkeypatch, opens, **kw)
    _job(tmp_path, "j2")
    _job(tmp_path, "j3")
    a.group = 1
    return a, keys, sent


def test_a_retry_that_fails_with_another_error_class_stops_the_later_retries(mod, tmp_path, monkeypatch, capsys):
    a, keys, sent = _three_jobs(mod, tmp_path, monkeypatch, [TimeoutError("t"), ValueError("bad reply"), _http_error(502), _http_error(502)])
    assert mod.run(a) == 0
    assert mod.slept == [45.0] and len(sent) == 4
    assert capsys.readouterr().err.count("retry in") == 1


def test_a_failed_key_read_at_the_retry_stops_the_later_retries(mod, tmp_path, monkeypatch, capsys):
    a, keys, sent = _three_jobs(mod, tmp_path, monkeypatch, [_http_error(502), _http_error(502), _http_error(502)])
    calls = []

    def proxy():
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("the key command failed")
        return "http://127.0.0.1:1", "sk-key-canary"
    monkeypatch.setattr(mod, "proxy", proxy)
    assert mod.run(a) == 0
    assert mod.slept == [45.0] and len(calls) == 2 and len(sent) == 3   # 1 try for each group, 1 wait, 1 failed key read


def test_the_new_key_stays_when_the_second_try_fails(mod, tmp_path, monkeypatch):
    a, keys, sent = _three_jobs(mod, tmp_path, monkeypatch, [_http_error(401), TimeoutError("t"), _row("j2"), _row("j3")])
    assert mod.run(a) == 0
    assert sent == ["sk-key-canary-1", "sk-key-canary-2", "sk-key-canary-2", "sk-key-canary-2"]


def test_the_run_keeps_its_time_budget_on_a_simulated_clock(mod, tmp_path, monkeypatch, capsys):
    """Worst case of xval qgm3: each first call fails after 179 s and each retry answers after 179 s.
    With no budget, 5 groups take 5 x (179 + 45 + 179) = 2015 s; the nightly step stops the script at 1500 s."""
    now = [1000.0]
    monkeypatch.setattr(mod, "CLOCK", lambda: now[0])
    monkeypatch.setattr(mod, "SLEEP", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(mod.time, "time", lambda: 2_000_000_100.0)
    for j in ("j1", "j2", "j3", "j4", "j5"):
        _job(tmp_path, j)

    def proxy():
        now[0] += 5                                   # a key read takes time too
        return "http://127.0.0.1:1", "sk-key-canary"
    monkeypatch.setattr(mod, "proxy", proxy)
    calls, timeouts = [], []

    def fake_open(req, timeout=0):
        calls.append(now[0])
        timeouts.append(timeout)
        took = min(179, timeout)
        now[0] += took
        if took < 179:
            raise TimeoutError("timed out")
        if len(calls) % 2 == 1:
            raise _http_error(502)
        item = json.loads(json.loads(req.data)["messages"][0]["content"])["item"]   # group 1: one item for each call
        return _fake_urlopen(_row(item))(req, timeout)
    monkeypatch.setattr(mod, "_open", fake_open)
    a = type("A", (), {"max_age_days": 30, "limit": 0, "group": 1, "dry_run": False, "strict": False})()
    assert mod.run(a) == 0
    used = now[0] - 1000.0
    assert used <= mod.MAX_SECONDS < 1500           # the full run, with waits and key reads, is in the budget
    assert all(1 <= t <= 180 for t in timeouts) and min(timeouts) < 180   # a late call gets only the time that is left
    done = [json.loads(x)["job"] for x in Path(mod.OUT).read_text().splitlines()]
    assert len(done) == 2                            # 2 groups got a label in 1200 s; the others stay for the next run
    err = capsys.readouterr().err
    assert "the time budget of the run (1200 s) is used" in err and "canary" not in err


def test_no_time_left_starts_no_call(mod, tmp_path, monkeypatch, capsys):
    a, keys, sent = _three_jobs(mod, tmp_path, monkeypatch, [_row("j1")])
    a.max_seconds = 10                               # below the least time for one call
    assert mod.run(a) == 0
    assert sent == []
    assert "group 1: the time budget of the run (10 s) is used; 3 jobs stay for the next run" in capsys.readouterr().err


def test_max_seconds_option(mod, monkeypatch):
    seen = []
    monkeypatch.setattr(mod, "run", lambda a: seen.append(a.max_seconds) or 0)
    for argv in (["x"], ["x", "--max-seconds", "0"], ["x", "--max-seconds", "600"]):
        monkeypatch.setattr(mod.sys, "argv", argv)
        assert mod.main() == 0
    assert seen == [1200.0, 0.0, 600.0]



# --- lock (2026-12-19): the catch-up run of `collect` and the nightly run must not label the same jobs ---

def _hold_lock(mod):
    import fcntl
    import os
    os.makedirs(os.path.dirname(mod.OUT), exist_ok=True)
    fd = os.open(mod.OUT + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_a_held_lock_skips_the_run_before_any_judge_call(mod, tmp_path, monkeypatch, capsys):
    import os
    monkeypatch.setattr(mod.time, "time", lambda: 2_000_000_100.0)
    _job(tmp_path, "j1")
    calls = []
    monkeypatch.setattr(mod, "proxy", lambda: calls.append("proxy") or ("http://127.0.0.1:1", "k"))
    monkeypatch.setattr(mod, "_open", lambda *a, **k: calls.append("open"))
    fd = _hold_lock(mod)
    try:
        a = type("A", (), {"max_age_days": 30, "limit": 0, "group": 10, "dry_run": False, "strict": True})()
        assert mod.run(a) == 0
    finally:
        os.close(fd)
    assert calls == [] and not Path(mod.OUT).exists()
    assert capsys.readouterr().out.strip() == "another label run is active; skipped"


def test_the_lock_is_free_after_a_run_and_dry_run_needs_no_lock(mod, tmp_path, monkeypatch, capsys):
    import os
    monkeypatch.setattr(mod.time, "time", lambda: 2_000_000_100.0)
    _job(tmp_path, "j1")
    monkeypatch.setattr(mod, "proxy", lambda: ("http://127.0.0.1:1", "k"))
    monkeypatch.setattr(mod, "_open", _fake_urlopen(_row("j1")))
    a = type("A", (), {"max_age_days": 30, "limit": 0, "group": 10, "dry_run": False, "strict": False})()
    assert mod.run(a) == 0
    assert [json.loads(x)["job"] for x in Path(mod.OUT).read_text().splitlines()] == ["j1"]
    os.close(_hold_lock(mod))                        # the run released the lock
    _job(tmp_path, "j2")
    fd = _hold_lock(mod)
    try:
        a.dry_run = True
        capsys.readouterr()
        assert mod.run(a) == 0
    finally:
        os.close(fd)
    assert capsys.readouterr().out.startswith("job outcome labels: 1 ended pi jobs with no label")


def test_the_lock_is_released_when_the_run_raises(mod, tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(mod.time, "time", lambda: 2_000_000_100.0)
    _job(tmp_path, "j1")

    def bad():
        raise RuntimeError("no key")
    monkeypatch.setattr(mod, "proxy", bad)
    a = type("A", (), {"max_age_days": 30, "limit": 0, "group": 10, "dry_run": False, "strict": False})()
    with pytest.raises(RuntimeError):
        mod.run(a)
    os.close(_hold_lock(mod))
