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


# --- outside pass (design 2026-12-21-rsi-core.md, section 10): a judge of a second model family ---

def _resp(text, usage=None):
    return json.dumps({"output": [{"type": "reasoning", "summary": []},
                                  {"type": "message", "content": [{"type": "output_text", "text": text}]}],
                       "usage": usage or {"input_tokens": 11, "output_tokens": 7}}).encode()


def _outside_setup(mod, tmp_path, monkeypatch, opens, marker=True, inside=None, models=None):
    """Jobs: j1 test arm (route arm worker-sonnet-test), j2 not a test arm (explicit), j3 think-keep, j4 turn-steer. ``opens`` answers the
    outside calls in order; an inside call gets ``inside`` (default: rows for all jobs)."""
    monkeypatch.setattr(mod.time, "time", lambda: 2_000_000_100.0)
    _job(tmp_path, "j1", created=2_000_000_000_001)
    _job(tmp_path, "j2", route_arm="explicit", route_eligible=True, think_arm="none", created=2_000_000_000_002)
    _job(tmp_path, "j3", route_arm="explicit", route_eligible=False, think_arm="think-keep", created=2_000_000_000_003)
    _job(tmp_path, "j4", route_arm="none", route_eligible=None, turn_arm="turn-steer", created=2_000_000_000_004)
    for jid in ("j1", "j2", "j3", "j4"):
        path = tmp_path / "pi-jobs" / jid / "meta.json"
        meta = json.loads(path.read_text())
        meta["argv"] = ["pi", "--model", (models or {}).get(jid, "it-entra-claude-sonnet-5-5")]
        path.write_text(json.dumps(meta))
    (tmp_path / "labels").mkdir(exist_ok=True)
    if marker:
        (tmp_path / "labels" / "job_outcomes_outside.on").write_text("")
    monkeypatch.setattr(mod, "proxy", lambda: ("http://127.0.0.1:1", "sk-in-canary"))
    monkeypatch.setattr(mod, "proxy_outside", lambda: ("http://127.0.0.1:2/gpt5/openai", "sk-out-canary"))
    monkeypatch.setattr(mod, "outside_api_version", lambda: "2025-04-01-preview")
    sent = []

    def fake_open(req, timeout=0):
        sent.append(req)
        if json.loads(req.data)["model"] == mod.JUDGE:
            return _fake_urlopen(inside if inside is not None else "\n".join(_row(j) for j in ("j1", "j2", "j3", "j4", "j5")))(req, timeout)
        step = opens[sum(json.loads(r.data)["model"] != mod.JUDGE for r in sent) - 1]
        if isinstance(step, BaseException):
            raise step
        return _fake_urlopen(step)(req, timeout)
    monkeypatch.setattr(mod, "_open", fake_open)
    a = type("A", (), {"max_age_days": 30, "limit": 0, "group": 10, "dry_run": False, "strict": False,
                       "retry_wait": 45.0, "outside_limit": 60})()
    return a, sent


def _rows(path):
    return [json.loads(x) for x in Path(path).read_text().splitlines()] if Path(path).exists() else []


def test_outside_pass_is_off_with_no_marker(mod, tmp_path, monkeypatch, capsys):
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [], marker=False)
    assert mod.run(a) == 0
    assert all("/v1/messages" in r.full_url for r in sent) and len(sent) == 1
    assert not Path(mod.out_outside()).exists()
    assert "outside" not in capsys.readouterr().out
    assert len(_rows(mod.OUT)) == 4                   # the inside pass is unchanged


def test_outside_pass_labels_test_arm_jobs_only_with_the_wire_format(mod, tmp_path, monkeypatch, capsys):
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [_resp("\n".join(_row(j, outcome="fail") for j in ("j1", "j3", "j4")))])
    assert mod.run(a) == 0
    out = [r for r in sent if "/responses" in r.full_url]
    assert len(out) == 1
    req = out[0]
    assert req.full_url == "http://127.0.0.1:2/gpt5/openai/responses?api-version=2025-04-01-preview"
    assert req.get_header("Authorization") == "Bearer sk-out-canary" and req.get_header("X-api-key") is None
    body = json.loads(req.data)
    assert set(body) == {"model", "instructions", "input", "max_output_tokens", "reasoning", "store"}
    assert body["model"] == mod.JUDGE_OUTSIDE and body["instructions"] == mod.GUIDE
    assert body["reasoning"] == {"effort": "low"} and body["store"] is False and body["max_output_tokens"] >= 4000
    items = [json.loads(x) for x in body["input"].splitlines()]
    assert [i["item"] for i in items] == ["j1", "j3", "j4"]       # j2 is not a test arm
    inside_items = [json.loads(x) for x in json.loads([r for r in sent if "/v1/messages" in r.full_url][0].data)["messages"][0]["content"].splitlines()]
    assert items == [i for i in inside_items if i["item"] != "j2"]   # the same item format as the inside pass
    rows = _rows(mod.out_outside())
    assert [r["job"] for r in rows] == ["j1", "j3", "j4"] and {r["outcome"] for r in rows} == {"fail"}
    assert {r["labeler"] for r in rows} == {f"{mod.JUDGE_OUTSIDE}/guide-v1"}
    assert set(rows[0]) == set(_rows(mod.OUT)[0])                   # the same row fields as job_outcomes.jsonl
    assert len(_rows(mod.OUT)) == 4 and {r["outcome"] for r in _rows(mod.OUT)} == {"success"}
    o = capsys.readouterr()
    assert "  outside labelled 3, not labelled 0; tokens in 11 out 7" in o.out
    text = Path(mod.out_outside()).read_text() + o.out + o.err
    for s in ("fix the parser", "CHANGED", "canary"):
        assert s not in text
    assert mod.run(a) == 0                                            # a job with a row gets no second outside label
    assert len([r for r in sent if "/responses" in r.full_url]) == 1 and len(_rows(mod.out_outside())) == 3


def test_outside_reply_parse_keeps_only_valid_message_text(mod, monkeypatch):
    reply = json.dumps({"output": [
        {"type": "reasoning", "content": [{"type": "output_text", "text": _row("a")}]},   # not a message: ignored
        {"type": "message", "content": [{"type": "output_text", "text": _row("b", outcome="great") + "\n"},
                                        {"type": "refusal", "text": _row("b")},
                                        {"type": "output_text", "text": _row("c") + "\n" + _row("zzz")}]},
        "x", {"type": "message", "content": "bad"}], "usage": {"input_tokens": 3, "output_tokens": 4}}).encode()
    monkeypatch.setattr(mod, "_open", _fake_urlopen(reply))
    rows, usage = mod.ask_outside("http://127.0.0.1:1", "k", [{"item": "a"}, {"item": "b"}, {"item": "c"}])
    assert [r["item"] for r in rows] == ["c"] and usage == {"input_tokens": 3, "output_tokens": 4}
    for raw in (b"[]", b"not json", b'{"output": "x"}', b"x" * (mod.MAX_REPLY_BYTES + 5)):
        monkeypatch.setattr(mod, "_open", _fake_urlopen(raw))
        try:
            rows, _ = mod.ask_outside("http://127.0.0.1:1", "k", [{"item": "a"}])
            assert rows == []
        except ValueError:
            pass
    with pytest.raises(ValueError):
        mod.ask_outside("http://127.0.0.1.evil.example", "k", [{"item": "a"}])


def test_outside_limit_takes_the_oldest_jobs(mod, tmp_path, monkeypatch, capsys):
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [_resp("\n".join(_row(j) for j in ("j1", "j3")))])
    a.outside_limit = 2
    assert mod.run(a) == 0
    assert [r["job"] for r in _rows(mod.out_outside())] == ["j1", "j3"]
    seen = []
    monkeypatch.setattr(mod, "run", lambda a: seen.append(a.outside_limit) or 0)
    for argv in (["x"], ["x", "--outside-limit", "5"]):
        monkeypatch.setattr(mod.sys, "argv", argv)
        assert mod.main() == 0
    assert seen == [60, 5]


def test_outside_judge_of_the_same_family_is_refused(mod, tmp_path, monkeypatch, capsys):
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [])
    monkeypatch.setattr(mod, "JUDGE_OUTSIDE", "it-entra-claude-sonnet-5-5")
    assert mod.run(a) == 0
    assert all("/v1/messages" in r.full_url for r in sent)
    out = capsys.readouterr().out
    assert "outside labelled 0, not labelled 0" in out
    assert not _rows(mod.out_outside())
    assert mod.same_family("x-gpt-5", "y-GPT-6") and not mod.same_family("gpt-6", "claude-haiku") and not mod.same_family("a", "b")


def test_a_failed_outside_call_never_changes_the_inside_result(mod, tmp_path, monkeypatch, capsys):
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [_http_error(502), _http_error(502)])
    a.strict = True
    assert mod.run(a) == 0                                # the inside pass labelled all: rc 0, also with --strict
    assert mod.slept == [45.0]                            # the same retry rule
    assert len(_rows(mod.OUT)) == 4 and not _rows(mod.out_outside())
    o = capsys.readouterr()
    assert "outside group 1: call failed (HTTPError 502); retry in 45 s" in o.err
    assert "outside group 1: call failed (HTTPError 502); skipped" in o.err
    assert "  outside labelled 0, not labelled 3; tokens in 0 out 0" in o.out
    assert "canary" not in o.out + o.err

    def boom():
        raise RuntimeError("the key command of the foundry-gpt provider failed sk-canary")
    monkeypatch.setattr(mod, "proxy_outside", boom)
    _job(tmp_path, "j5")
    assert mod.run(a) == 0
    err = capsys.readouterr().err
    assert "outside group 1: call failed (RuntimeError); skipped" in err and "canary" not in err
    assert len(_rows(mod.OUT)) == 5


def test_outside_pass_uses_the_time_that_is_left(mod, tmp_path, monkeypatch, capsys):
    now = [1000.0]
    monkeypatch.setattr(mod, "CLOCK", lambda: now[0])
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [_resp(_row("j1")), _resp(_row("j3"))])
    a.group, a.max_seconds = 1, 600
    real = mod._open
    timeouts = []

    def slow(req, timeout=0):
        if "/v1/messages" in req.full_url:
            now[0] += 90                                            # each of the 4 inside calls takes 90 s
        else:
            assert timeout <= 600 - 4 * 90                          # only the time that is left of the full run
            timeouts.append(timeout)
            now[0] += timeout                                       # the outside call uses all of it
        return real(req, timeout)
    monkeypatch.setattr(mod, "_open", slow)
    assert mod.run(a) == 0
    assert now[0] - 1000.0 <= 600
    assert timeouts == [180, 60]                                    # 600 - 360 = 240 s left: 180 s, then 60 s
    assert [r["job"] for r in _rows(mod.out_outside())] == ["j1", "j3"]
    o = capsys.readouterr()
    assert "outside group 3: the time budget of the run (600 s) is used; 1 jobs stay for the next run" in o.err
    assert "  outside labelled 2, not labelled 1" in o.out


def test_dry_run_prints_the_outside_count_and_calls_nothing(mod, tmp_path, monkeypatch, capsys):
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [], marker=False)
    monkeypatch.setattr(mod, "proxy_outside", lambda: pytest.fail("dry run read a key"))
    a.dry_run = True
    (tmp_path / "labels" / "job_outcomes_outside.jsonl").write_text(json.dumps(
        {"job": "j3", "model": "it-entra-claude-opus-5-5", "labeler": "it-entra-gpt-6.1-sol/guide-v1"}) + "\n")
    assert mod.run(a) == 0
    lines = capsys.readouterr().out.splitlines()
    assert sent == [] and len(lines) == 2
    assert lines[0].startswith("job outcome labels: 4 ended pi jobs with no label")
    assert lines[1] == (f"outside labels: 2 ended test arm jobs with no outside label "
                        f"(judges {mod.JUDGE_OUTSIDE}, {mod.JUDGE_OUTSIDE_CLAUDE}, limit 60, marker off)")


def test_proxy_outside_refuses_a_remote_url_before_the_key_command(mod, tmp_path, monkeypatch):
    p = tmp_path / "models.json"
    p.write_text(json.dumps({"providers": {"foundry-gpt": {"baseUrl": "http://127.0.0.1@evil.example", "apiKey": "!echo k"}}}))
    monkeypatch.setattr(mod, "MODELS_JSON", str(p))
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: pytest.fail("the key command ran for a remote URL"))
    with pytest.raises(RuntimeError):
        mod.proxy_outside()
    q = tmp_path / "auth.json"
    monkeypatch.setattr(mod, "AUTH_JSON", str(q))
    assert mod.outside_api_version() == "2025-04-01-preview"
    q.write_text(json.dumps({"foundry-gpt": {"key": "sk-x", "env": {"AZURE_OPENAI_API_VERSION": "2026-01-01"}}}))
    assert mod.outside_api_version() == "2026-01-01"
    q.write_text(json.dumps({"foundry-gpt": {"env": {"AZURE_OPENAI_API_VERSION": "x&evil=1"}}}))
    assert mod.outside_api_version() == "2025-04-01-preview"


# ---- W6: select an outside judge from the job family -----------------------------------------------------

@pytest.mark.parametrize("model,want", [
    ("it-entra-gpt-6.1-sol", "it-entra-claude-sonnet-5-5"),
    ("IT-ENTRA-GPT-6.1-SOL", "it-entra-claude-sonnet-5-5"),
    ("it-entra-claude-opus-5-5", "it-entra-gpt-6.1-sol"),
    ("claude-and-gpt", None), ("chatgptx", None), ("claude6customer", None),
    ("ornith-1.5:9b", None), (None, None), (5, None), (["gpt"], None),
])
def test_outside_judge_selection_fails_closed(mod, model, want):
    from apex_router import job_record as jr
    assert mod.family(model) == jr.family(model)
    assert mod.outside_judge(model) == want
    if want:
        assert not mod.same_family(model, want)


def test_outside_pass_uses_both_families_with_fake_http(mod, tmp_path, monkeypatch, capsys):
    from apex_router import rsi_core as rc
    monkeypatch.setattr(mod, "THINK", True)  # outside Claude calls must not inherit inside thinking
    models = {"j1": "it-entra-gpt-6.1-sol", "j4": "it-entra-gpt-6.1-sol"}
    a, sent = _outside_setup(mod, tmp_path, monkeypatch,
                             [_row("j1", outcome="partial") + "\n" + _row("j4", outcome="fail"),
                              _resp(_row("j3"))], models=models)
    before = {facts["job"]: facts for _, facts in mod.pending(30, 0, mod.out_outside(), mod.is_test_arm)}
    assert mod.run(a) == 0
    inside, claude, gpt = sent
    assert json.loads(inside.data)["thinking"] == {"type": "adaptive"}
    assert claude.full_url == "http://127.0.0.1:1/v1/messages"
    assert claude.get_header("Authorization") == "Bearer sk-in-canary"
    assert claude.get_header("X-api-key") == "sk-in-canary"
    assert claude.get_header("Anthropic-version") == "2023-06-01"
    body = json.loads(claude.data)
    assert set(body) == {"model", "max_tokens", "system", "messages"}
    assert body["model"] == mod.JUDGE_OUTSIDE_CLAUDE
    assert body["system"] == json.loads(inside.data)["system"]
    assert body["system"][0]["text"] == mod.GUIDE
    items = [json.loads(line) for line in body["messages"][0]["content"].splitlines()]
    assert [item["item"] for item in items] == ["j1", "j4"]
    assert all("model" not in item for item in items)
    assert [json.loads(line)["item"] for line in json.loads(gpt.data)["input"].splitlines()] == ["j3"]
    assert json.loads(gpt.data)["instructions"] == mod.GUIDE
    assert json.loads(gpt.data)["model"] == mod.JUDGE_OUTSIDE
    assert gpt.get_header("Authorization") == "Bearer sk-out-canary"
    expected = []
    for jid, outcome in (("j1", "partial"), ("j4", "fail"), ("j3", "success")):
        label = json.loads(_row(jid, outcome=outcome))
        label.pop("item")
        label["difficulty"] = "2"
        expected.append({**before[jid], **label, "labeler": f"{mod.outside_judge(before[jid]['model'])}/guide-v1",
                         "ts": 2_000_000_100.0})
    rows = _rows(mod.out_outside())  # load saved rows and compare all fields with their input values
    assert rows == expected
    assert all(rc.outside_judge_ok(row["model"], row["labeler"]) for row in rows)
    assert len(_rows(mod.OUT)) == 4 and {r["outcome"] for r in _rows(mod.OUT)} == {"success"}
    output = capsys.readouterr()
    text = Path(mod.out_outside()).read_text() + output.out + output.err
    for private in ("fix the parser", "CHANGED", "canary", "/x/repo"):
        assert private not in text
    assert mod.run(a) == 0
    assert len(sent) == 3 and _rows(mod.out_outside()) == expected


def test_outside_judge_environment_overrides(mod, monkeypatch):
    monkeypatch.setenv("APEX_OUTCOME_JUDGE_OUTSIDE", "it-entra-gpt-6")
    monkeypatch.setenv("APEX_OUTCOME_JUDGE_OUTSIDE_CLAUDE", "it-entra-claude-opus-5-5")
    spec = importlib.util.spec_from_file_location("outside_overrides", SCRIPT)
    overridden = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(overridden)
    assert overridden.outside_judge("claude") == "it-entra-gpt-6"
    assert overridden.outside_judge("gpt") == "it-entra-claude-opus-5-5"


@pytest.mark.parametrize("unknown", [None, 5, ["gpt"], "claude-and-gpt", "chatgptx", "ornith-1.5:9b"])
def test_outside_unknown_families_do_not_use_the_limit(mod, tmp_path, monkeypatch, unknown):
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [_row("j4")],
                             models={"j1": unknown, "j3": unknown, "j4": "it-entra-gpt-6.1-sol"})
    a.outside_limit = 1
    assert mod.run(a) == 0
    assert [r["job"] for r in _rows(mod.out_outside())] == ["j4"]
    assert len(sent) == 2
    assert json.loads(sent[-1].data)["model"] == mod.JUDGE_OUTSIDE_CLAUDE


@pytest.mark.parametrize("judge", ["it-entra-gpt-6.1-sol", "claude-and-gpt", "unknown", None])
def test_bad_claude_judge_skips_gpt_jobs_only(mod, tmp_path, monkeypatch, judge):
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [_resp(_row("j3"))],
                             models={"j1": "gpt", "j4": "gpt"})
    monkeypatch.setattr(mod, "JUDGE_OUTSIDE_CLAUDE", judge)
    assert mod.run(a) == 0
    assert len(sent) == 2 and "/responses" in sent[-1].full_url
    assert [r["job"] for r in _rows(mod.out_outside())] == ["j3"]


def test_claude_outside_retry_reads_the_foundry_key_again(mod, tmp_path, monkeypatch, capsys):
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [_http_error(502), _row("j1")],
                             models={"j1": "gpt", "j3": "unknown", "j4": "unknown"})
    keys = []

    def proxy():
        keys.append(f"sk-foundry-canary-{len(keys) + 1}")
        return "http://127.0.0.1:1", keys[-1]
    monkeypatch.setattr(mod, "proxy", proxy)
    monkeypatch.setattr(mod, "proxy_outside", lambda: pytest.fail("GPT provider key read for a GPT job"))
    assert mod.run(a) == 0
    assert mod.slept == [45.0]
    assert [r.get_header("X-api-key") for r in sent] == keys
    assert len(keys) == 3  # inside, outside, retry
    assert _rows(mod.out_outside())[0]["labeler"] == f"{mod.JUDGE_OUTSIDE_CLAUDE}/guide-v1"
    output = capsys.readouterr()
    assert "retry in 45 s" in output.err and "canary" not in output.out + output.err


@pytest.mark.parametrize("failed_family", ["claude", "gpt"])
def test_one_provider_key_failure_does_not_stop_the_other_family(mod, tmp_path, monkeypatch, failed_family):
    models = {"j1": failed_family, "j3": "gpt" if failed_family == "claude" else "claude", "j4": "unknown"}
    response = _row("j3") if failed_family == "claude" else _resp(_row("j3"))
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [response], models=models)
    if failed_family == "claude":
        monkeypatch.setattr(mod, "proxy_outside", lambda: (_ for _ in ()).throw(RuntimeError("sk-canary")))
    else:
        reads = []

        def proxy():
            reads.append(1)
            if len(reads) > 1:
                raise RuntimeError("sk-canary")
            return "http://127.0.0.1:1", "sk-in-canary"
        monkeypatch.setattr(mod, "proxy", proxy)
    assert mod.run(a) == 0
    assert len(sent) == 2 and [r["job"] for r in _rows(mod.out_outside())] == ["j3"]


def test_failed_provider_key_runs_once_for_multiple_groups(mod, tmp_path, monkeypatch, capsys):
    now = [1000.0]
    monkeypatch.setattr(mod, "CLOCK", lambda: now[0])
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [_row("j3")], models={"j3": "gpt"})
    a.group, a.max_seconds = 1, 180
    keys = []

    def bad_key():
        keys.append(1)
        now[0] += mod.KEY_TIMEOUT
        raise RuntimeError("sk-canary")
    monkeypatch.setattr(mod, "proxy_outside", bad_key)
    assert mod.run(a) == 0
    assert keys == [1] and now[0] == 1060.0
    assert [r["job"] for r in _rows(mod.out_outside())] == ["j3"]
    assert len(sent) == 5  # four inside calls and one Claude outside call
    output = capsys.readouterr()
    assert output.err.count("call failed (RuntimeError)") == 1
    assert "outside labelled 1, not labelled 2" in output.out
    assert "canary" not in output.out + output.err


def test_outside_family_groups_do_not_send_later_jobs_ahead_of_older_jobs(mod, tmp_path, monkeypatch):
    a, sent = _outside_setup(mod, tmp_path, monkeypatch,
                             [_resp(_row("j1")), _row("j3"), _resp(_row("j4"))], models={"j3": "gpt"})
    a.group = 1
    assert mod.run(a) == 0
    assert [r["job"] for r in _rows(mod.out_outside())] == ["j1", "j3", "j4"]
    assert [json.loads(r.data)["model"] for r in sent[4:]] == [
        mod.JUDGE_OUTSIDE, mod.JUDGE_OUTSIDE_CLAUDE, mod.JUDGE_OUTSIDE]


def test_second_outside_provider_uses_the_shared_time_budget(mod, tmp_path, monkeypatch, capsys):
    now = [1000.0]
    monkeypatch.setattr(mod, "CLOCK", lambda: now[0])
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [_resp(_row("j1"))],
                             models={"j3": "gpt", "j4": "unknown"})
    a.max_seconds = 600
    real = mod._open

    def slow(req, timeout=0):
        now[0] += 360 if json.loads(req.data)["model"] == mod.JUDGE else 170
        return real(req, timeout)
    monkeypatch.setattr(mod, "_open", slow)
    assert mod.run(a) == 0
    assert len(sent) == 2 and now[0] == 1530.0
    assert [r["job"] for r in _rows(mod.out_outside())] == ["j1"]
    output = capsys.readouterr()
    assert "outside group 2: the time budget of the run (600 s) is used; 1 jobs stay" in output.err
    assert "outside labelled 1, not labelled 1" in output.out


# ---- xval ndd7 ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("left,starts", [(79, False), (80, True)])
def test_outside_pass_needs_time_for_the_key_read_and_one_call(mod, tmp_path, monkeypatch, capsys, left, starts):
    now = [1000.0]
    monkeypatch.setattr(mod, "CLOCK", lambda: now[0])
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [_resp("\n".join(_row(j) for j in ("j1", "j3", "j4")))])
    a.max_seconds = 600
    keys = []

    def slow_key():
        keys.append(now[0])
        now[0] += mod.KEY_TIMEOUT                                   # the key command uses its full time limit
        return "http://127.0.0.1:2/gpt5/openai", "sk-out-canary"
    monkeypatch.setattr(mod, "proxy_outside", slow_key)
    real = mod._open

    def inside_slow(req, timeout=0):
        if "/v1/messages" in req.full_url:
            now[0] += 600 - left                                    # the inside pass leaves `left` seconds
        else:
            now[0] += min(timeout, 5)
        return real(req, timeout)
    monkeypatch.setattr(mod, "_open", inside_slow)
    assert mod.run(a) == 0
    assert now[0] - 1000.0 <= 600                                   # the full run obeys --max-seconds
    assert (len(keys) == 1) is starts
    o = capsys.readouterr()
    if starts:
        assert "  outside labelled 3, not labelled 0" in o.out
    else:
        assert "  outside labelled 0, not labelled 3" in o.out and "the time budget of the run (600 s) is used" in o.err
        assert not [r for r in sent if "/responses" in r.full_url]


def test_dry_run_with_the_marker_on_calls_nothing(mod, tmp_path, monkeypatch, capsys):
    a, sent = _outside_setup(mod, tmp_path, monkeypatch, [], marker=True)
    monkeypatch.setattr(mod, "proxy_outside", lambda: pytest.fail("dry run read a key"))
    monkeypatch.setattr(mod, "proxy", lambda: pytest.fail("dry run read a key"))
    a.dry_run = True
    assert mod.run(a) == 0
    lines = capsys.readouterr().out.splitlines()
    assert sent == [] and lines[1].endswith("limit 60, marker on)") and "3 ended test arm jobs" in lines[1]
    assert not Path(mod.out_outside()).exists() and not Path(mod.OUT).exists()


@pytest.mark.parametrize("meta,want", [
    ({"think_arm": "think-medium"}, True), ({"think_arm": "think-keep"}, True),
    ({"turn_arm": "turn-steer"}, True), ({"turn_arm": "turn-keep"}, True),
    ({"route_arm": "worker-opus"}, True), ({"route_arm": "reviewer-inherit", "route_eligible": False}, True),
    ({"route_arm": "scout-haiku"}, True), ({"route_arm": "worker-sonnet-test", "route_eligible": True}, True),
    ({"agent": "worker", "route_arm": "inherit", "route_eligible": True}, True),      # worker-eligible-rest
    ({"agent": "worker", "route_arm": "inherit", "route_eligible": False}, False),
    ({"agent": "scout", "route_arm": "inherit", "route_eligible": True}, False),
    # route_eligible is not an arm (2026-12-21: 18 labels went to jobs with route arm explicit)
    ({"route_eligible": True}, False), ({"agent": "worker", "route_arm": "explicit", "route_eligible": True}, False),
    ({"route_arm": "off", "route_eligible": True}, False), ({"route_arm": "inherit-other"}, False), ({"route_arm": "error"}, False),
    ({"route_eligible": False, "think_arm": "none", "turn_arm": "none"}, False), ({}, False),
    ({"think_arm": "error"}, False), ({"turn_arm": ["turn-steer"]}, False), ({"route_arm": ["worker-opus"]}, False),
])
def test_is_test_arm(mod, meta, want):
    assert mod.is_test_arm(meta) is want


def test_inside_summary_and_strict_exit_code_stay_with_the_outside_pass_on(mod, tmp_path, monkeypatch, capsys):
    # the inside judge labels 3 of 4 jobs: --strict gives exit code 1, with the outside pass on or off
    inside = "\n".join(_row(j) for j in ("j1", "j2", "j3"))
    outs = {}
    for marker in (False, True):
        home = tmp_path / ("on" if marker else "off")
        home.mkdir()
        monkeypatch.setattr(mod, "OUT", str(home / "labels" / "job_outcomes.jsonl"))
        monkeypatch.setattr(mod, "JOB_GLOBS", [str(home / "pi-jobs" / "*" / "meta.json")])
        a, sent = _outside_setup(mod, home, monkeypatch, [_resp("\n".join(_row(j) for j in ("j1", "j3", "j4")))], marker=marker, inside=inside)
        a.strict = True
        rc = mod.run(a)
        o = capsys.readouterr().out.splitlines()
        outs[marker] = (rc, [l for l in o if "outside" not in l], len(_rows(mod.OUT)))
    assert outs[True] == outs[False] and outs[True][0] == 1 and outs[True][2] == 3


def test_the_outside_call_uses_the_opener_that_refuses_a_redirect(mod):
    # _open is the one network call of ask and ask_outside; its opener has the handler that refuses each redirect
    import inspect
    src = inspect.getsource(mod.ask_outside)
    assert "_open(req" in src and "urlopen" not in src
    h = mod._NoRedirect()
    assert h.redirect_request(None, None, 302, "Found", {}, "http://example.com/") is None
    assert "_NoRedirect" in inspect.getsource(mod._open)


def test_is_test_arm_agrees_with_the_lever_arms_of_the_rsi_core(mod):
    """The script has no import of the package, so its arm table is a copy. This test keeps the copy equal: a job is
    a test arm job when, and only when, 1 or more arm tests of rsi_core.LEVERS take its record row."""
    import itertools
    from apex_router import rsi_core as rc
    from apex_router import route_bandit as rb

    def consts(fn):                                   # each string constant of an arm test (also in a tuple)
        out = set()
        for c in fn.__code__.co_consts:
            out |= {x for x in (c if isinstance(c, (tuple, frozenset)) else (c,)) if isinstance(x, str)}
        return out
    # The values come from the lever code, not only from the copy under test (xval 0mrh): a new arm in POINTS, or an
    # arm removed from TEST_ARMS, is in this set and the assert below fails.
    lever = set().union(*(consts(t) for lv in rc.LEVERS if lv["kind"] == "arm" for t in lv["_tests"])) | consts(rb._is_worker_rest)
    lever |= {a for lv in rc.LEVERS if lv["kind"] == "arm" for a in lv["arms"]}
    assert {"scout-haiku", "scout-sonnet", "worker-opus", "reviewer-inherit", "worker-sonnet-test", "inherit"} <= lever
    copy = set().union(*mod.TEST_ARMS.values())
    every = sorted(lever | copy) + ["explicit", "off", "none", "error", "inherit-other", None]
    routes = thinks = turns = every                   # each value in each field: a value in the wrong field is no arm
    n = 0
    # The think, turn, tool and notes levers take a job of a known worker family only (rsi_core, roadmap 9.3 item 5).
    # The script does not read the model: each row here has a model of a known family.
    fams = ("it-entra-claude-opus-5-5", "it-entra-gpt-6.1-sol")
    for agent, ra, el, th, tu, mo in itertools.product(("worker", "reviewer", "scout"), routes, (True, False, None), thinks, turns, fams):
        m = {k: v for k, v in {"agent": agent, "route_arm": ra, "route_eligible": el, "think_arm": th, "turn_arm": tu, "model": mo}.items() if v is not None}
        in_lever = any(t(m) for lv in rc.LEVERS if lv["kind"] == "arm" for t in lv["_tests"])
        assert mod.is_test_arm(m) is in_lever, m
        n += 1
    assert n > 50000
    for agent, to, mo in itertools.product(("worker", "reviewer", "scout"), every, fams):       # the tool arm field (lever `tool`)
        m = {k: v for k, v in {"agent": agent, "tool_arm": to, "model": mo}.items() if v is not None}
        in_lever = any(t(m) for lv in rc.LEVERS if lv["kind"] == "arm" for t in lv["_tests"])
        assert mod.is_test_arm(m) is in_lever, m
    assert {"notes-on", "notes-off"} <= lever
    for agent, no, mo in itertools.product(("worker", "reviewer", "scout"), every, fams):       # the notes arm field (lever `notes`)
        m = {k: v for k, v in {"agent": agent, "notes_arm": no, "model": mo}.items() if v is not None}
        in_lever = any(t(m) for lv in rc.LEVERS if lv["kind"] == "arm" for t in lv["_tests"])
        assert mod.is_test_arm(m) is in_lever, m


def test_same_family_outside_row_does_not_block_relabel(mod, tmp_path):
    """xval qoaq P2: a GPT job with an old row of the GPT judge must get a Claude label; a valid row still counts as done."""
    out = tmp_path / "outside.jsonl"
    rows = [{"job": "g1", "model": "it-entra-gpt-6.1-sol", "labeler": "it-entra-gpt-6.1-sol/guide-v1"},
            {"job": "c1", "model": "it-entra-claude-opus-5-5", "labeler": "it-entra-gpt-6.1-sol/guide-v1"},
            {"job": "g2", "model": "it-entra-gpt-6.1-sol", "labeler": "it-entra-claude-sonnet-5-5/guide-v1"},
            {"job": "x1", "model": "it-entra-gpt-6.1-sol"}, "not a dict"]
    out.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    assert mod.labelled_ids(str(out)) == {"g1", "c1", "g2", "x1"}
    assert mod.labelled_ids(str(out), mod.valid_outside_row) == {"c1", "g2"}
