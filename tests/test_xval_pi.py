"""xval_pi: the Claude reviewer backend of `apex-router xval` (pi in a macOS read-only sandbox, fail closed).

No model call: pi is a fake runner. The real sandbox-exec is used only for the profile tests (macOS only)."""
from __future__ import annotations

import io
import json
import os
import socket
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from apex_router import xval_pi as xp
from apex_router import xval_router as xr

CLAUDE = "it-entra-claude-opus-5-5"
GPT = "it-entra-gpt-6-astra"
DARWIN = sys.platform == "darwin" and os.path.isfile(xp.SANDBOX_EXEC)


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_ROUTER_HOME", str(tmp_path / "apexhome"))
    monkeypatch.setattr(xr.sys, "stdin", open("/dev/null"))
    return tmp_path / "apexhome"


@pytest.fixture
def models_json(tmp_path):
    p = tmp_path / "models.json"
    p.write_text(json.dumps({"providers": {
        "foundry": {"baseUrl": "http://127.0.0.1:8788", "apiKey": "!token-command", "api": "anthropic-messages",
                    "models": [{"id": CLAUDE}]},
        "other": {"baseUrl": "https://other.example", "apiKey": "SECRET-OTHER"}}}))
    return p


def _rows(home: Path) -> list[dict]:
    p = home / "xval_runs.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


# ---- profile (pure) ------------------------------------------------------------------------------------

def test_profile_text():
    assert xp.build_profile("/private/var/x/apex-xval-pi-ab", 8788) == (
        '(version 1)\n'
        '(allow default)\n'
        '(deny file-write*)\n'
        '(allow file-write* (literal "/dev/null") (subpath "/private/var/x/apex-xval-pi-ab"))\n'
        '(deny network*)\n'
        '(allow network-outbound (remote ip "localhost:8788"))\n'
        '(deny mach-lookup (global-name "com.apple.cfprefsd.agent") (global-name "com.apple.cfprefsd.daemon") '
        '(global-name "com.apple.coreservices.launchservicesd") (global-name "com.apple.coreservices.appleevents") '
        '(global-name-prefix "com.apple.lsd."))\n')


def test_profile_escapes_each_path_and_refuses_bad_input():
    p = xp.build_profile('/tmp/a "b"\\c/', 1)
    assert '(subpath "/tmp/a \\"b\\"\\\\c")' in p   # quote and backslash escaped; trailing slash dropped
    assert xp.sbpl_string('x"))(allow file-write*') == '"x\\"))(allow file-write*"'
    for bad in ("relative/dir", "/", "", "/a\nb", "/a\x00b", "/a\x7fb"):
        with pytest.raises(xp.SandboxError):
            xp.build_profile(bad, 8788)
    for port in (0, 65536, -1, True, "8788", 1.5):
        with pytest.raises(xp.SandboxError):
            xp.build_profile("/tmp/x", port)


def test_proxy_endpoint_only_loopback():
    assert xp.proxy_endpoint("http://127.0.0.1:8788") == ("127.0.0.1", 8788)
    assert xp.proxy_endpoint("http://localhost:9/v1") == ("localhost", 9)
    assert xp.proxy_endpoint("https://localhost") == ("localhost", 443)
    assert xp.proxy_endpoint("http://[::1]:7") == ("::1", 7)
    for bad in ("http://10.0.0.1:8788", "https://example.com", "ftp://127.0.0.1:1", "http://127.0.0.1:99999", "junk"):
        with pytest.raises(xp.SandboxError):
            xp.proxy_endpoint(bad)


def test_parse_argv():
    assert xp.parse_argv(["-m", CLAUDE, "-s", "read-only", "--skip-git-repo-check", "do X"]) == \
        {"model": CLAUDE, "prompt": "do X", "cwd": None}
    assert xp.parse_argv(["--model=" + CLAUDE, "-C", "/r", "-c", "a=b", "-"], "piped")["prompt"] == "piped"
    assert xp.parse_argv(["-m", CLAUDE, "-C", "/r", "--", "-starts with a dash"]) == \
        {"model": CLAUDE, "prompt": "-starts with a dash", "cwd": "/r"}
    for bad in (["-m", CLAUDE, "review", "--uncommitted"], ["-m", CLAUDE, "-s", "workspace-write", "x"],
                ["-m", CLAUDE, "--sandbox=danger-full-access", "x"], ["-m", CLAUDE, "-i", "a.png", "x"],
                ["-m", CLAUDE, "-o", "/tmp/o", "x"], ["-m", CLAUDE, "a", "b"], ["-m", CLAUDE, "-"], ["-m", GPT, "x"]):
        with pytest.raises(xp.SandboxError):
            xp.parse_argv(bad)


def test_pi_command_and_env(tmp_path):
    cmd = xp.pi_command("/usr/bin/sandbox-exec", "/d/sandbox.sb", "/bin/pi", CLAUDE, "-p looks like a flag")
    assert cmd[:4] == ["/usr/bin/sandbox-exec", "-f", "/d/sandbox.sb", "/bin/pi"]
    for flag in ("--no-session", "-ne", "-ns", "-np", "-nc", "-na", "--no-mcp", "--no-themes"):
        assert flag in cmd
    assert cmd[cmd.index("--tools") + 1] == "read,grep,find,ls,bash"
    assert cmd[cmd.index("--thinking") + 1] == "high" and cmd[cmd.index("--provider") + 1] == "foundry"
    assert cmd[-2:] == ["--", "-p looks like a flag"]
    env = xp.pi_env({"HOME": "/h", "PATH": "/bin", "APEX_AGENT_JOB": "j", "APEX_AGENT_JOB_DIR": "/jd",
                     "NODE_OPTIONS": "--import=data:text/javascript,1", "PI_CODING_AGENT_DIR": "/real",
                     "APEX_TOOL_LIMIT": "8000", "SECRET_TOKEN": "x"}, "/d")
    # xval 31ii P1: only the allowlist and the fixed values reach pi
    assert set(env) == {"HOME", "PATH", "PI_CODING_AGENT_DIR", "PI_OFFLINE", "PI_SKIP_VERSION_CHECK", "APEX_ROUTE_AB", "TMPDIR"}
    assert (env["PI_CODING_AGENT_DIR"], env["PI_OFFLINE"], env["PI_SKIP_VERSION_CHECK"], env["APEX_ROUTE_AB"],
            env["TMPDIR"]) == ("/d", "1", "1", "0", "/d/tmp")
    assert "APEX_AGENT_JOB" not in env and "APEX_AGENT_JOB_DIR" not in env


def test_private_dir_mode_and_only_foundry(models_json, tmp_path):
    d = xp.make_private_dir(xp.foundry_provider(models_json), str(tmp_path))
    try:
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700 and d == os.path.realpath(d)
        m = json.loads(Path(d, "models.json").read_text())
        assert list(m["providers"]) == ["foundry"] and "SECRET-OTHER" not in Path(d, "models.json").read_text()
        assert stat.S_IMODE(os.stat(Path(d, "models.json")).st_mode) == 0o600 and Path(d, "tmp").is_dir()
    finally:
        import shutil
        shutil.rmtree(d)


# ---- run with a fake pi ----------------------------------------------------------------------------------

class FakeProc:
    def __init__(self, events, rc=0, raise_on_wait=False):
        self.stdout = io.StringIO("".join(json.dumps(e) + "\n" for e in events) + "not json\n")
        self.stderr = io.StringIO("pi stderr line\n")
        self.rc, self.raise_on_wait = rc, raise_on_wait

    def wait(self):
        if self.raise_on_wait:
            raise RuntimeError("runner died")
        return self.rc


def _events(text="REVIEW-TEXT verdict GO", stop="stop"):
    return [
        {"type": "tool_execution_start", "toolName": "bash", "args": {"command": "SECRET-ARG"}},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "toolUse", "content": [],
                                            "usage": {"input": 10, "output": 5, "cacheRead": 100, "cacheWrite": 7,
                                                      "cost": {"total": 0.01}}}},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": stop,
                                            "content": [{"type": "text", "text": text}],
                                            "usage": {"input": 20, "output": 30, "cacheRead": 200, "cacheWrite": 0,
                                                      "cost": {"total": 0.02}}}},
    ]


class Runner:
    def __init__(self, proc):
        self.proc, self.calls = proc, []

    def __call__(self, cmd, **kw):
        priv = kw["env"]["PI_CODING_AGENT_DIR"]
        self.calls.append({"cmd": cmd, "env": kw["env"], "cwd": kw.get("cwd"),
                           "priv_exists": os.path.isdir(priv), "files": sorted(os.listdir(priv)),
                           "profile": Path(cmd[2]).read_text()})
        return self.proc


def _run(models_json, tmp_path, runner=None, argv=None, **kw):
    fake_sb = tmp_path / "sandbox-exec"
    if not fake_sb.exists():
        fake_sb.write_text("#!/bin/sh\nexit 0\n")
        fake_sb.chmod(0o755)
    opts = dict(platform="darwin", sandbox_exec=str(fake_sb), pi_bin="/bin/pi", models_json=models_json,
                tmp_parent=str(tmp_path), popen=runner or Runner(FakeProc(_events())), preflight=lambda s, p: 0)
    opts.update(kw)
    return xp.run(argv or ["-m", CLAUDE, "-s", "read-only", "--skip-git-repo-check", "SECRET-PROMPT check it"],
                  "", "rid", "investigate", log_row=xr._append_row, **opts)


def _priv_dirs(tmp_path):
    return list(tmp_path.glob("apex-xval-pi-*"))


def test_run_success_row_tokens_only_and_dir_deleted(models_json, tmp_path, _home, capfd):
    r = Runner(FakeProc(_events()))
    assert _run(models_json, tmp_path, r, argv=["-m", CLAUDE, "-C", str(tmp_path), "SECRET-PROMPT check it"]) == 0
    c = r.calls[0]
    assert c["priv_exists"] and c["files"] == ["models.json", "sandbox.sb", "tmp"]
    assert c["cmd"][0] == str(tmp_path / "sandbox-exec") and c["cmd"][-1] == "SECRET-PROMPT check it"
    assert c["cwd"] == str(tmp_path)
    assert f'(subpath "{c["env"]["PI_CODING_AGENT_DIR"]}")' in c["profile"] and "localhost:8788" in c["profile"]
    assert _priv_dirs(tmp_path) == []                                   # deleted after the run
    out = capfd.readouterr()
    assert out.out == "REVIEW-TEXT verdict GO\n"                        # the review on stdout only
    # pi's stderr is counted, never shown (xval 31ii P1)
    assert "tool bash" in out.err and "SECRET" not in out.err and "pi stderr line" not in out.err
    assert "pi_stderr_lines=1" in out.err and "stop=stop" in out.err
    raw = (_home / "xval_runs.jsonl").read_text()
    row = json.loads(raw)
    assert "SECRET" not in raw and "REVIEW-TEXT" not in raw
    assert (row["backend"], row["model"], row["ok"], row["turns"], row["tools"], row["input"], row["output"],
            row["cache_read"], row["cost_usd"]) == ("pi-claude", CLAUDE, True, 2, 1, 30, 35, 300, 0.03)
    assert "arm" not in row and "ctx_arm" not in row and "cost" not in row


def test_run_no_text_or_model_error_is_not_ok(models_json, tmp_path, _home):
    assert _run(models_json, tmp_path, Runner(FakeProc(_events(text="")))) == 1
    assert _run(models_json, tmp_path, Runner(FakeProc(_events(stop="error")))) == 1
    assert _run(models_json, tmp_path, Runner(FakeProc(_events(), rc=7))) == 7
    assert [r["ok"] for r in _rows(_home)] == [False, False, False]
    assert _priv_dirs(tmp_path) == []


def test_text_before_a_tool_call_is_not_the_review(models_json, tmp_path, _home, capfd):
    # xval 31ii P1: text in a toolUse message, then an empty last message -> no review, not ok
    ev = [{"type": "message_end", "message": {"role": "assistant", "stopReason": "toolUse",
                                              "content": [{"type": "text", "text": "PRELIMINARY looks fine"}], "usage": {}}},
          {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "content": [], "usage": {}}}]
    assert _run(models_json, tmp_path, Runner(FakeProc(ev))) == 1
    assert capfd.readouterr().out == ""
    assert [r["ok"] for r in _rows(_home)] == [False]
    # the last message wins also when both have text
    ev[1]["message"]["content"] = [{"type": "text", "text": "FINAL verdict"}]
    assert _run(models_json, tmp_path, Runner(FakeProc(ev))) == 0
    assert capfd.readouterr().out == "FINAL verdict\n"


def test_log_words_come_from_closed_sets(models_json, tmp_path, _home, capfd):
    # xval a77k P1: a stop reason or a tool name of the model side must not put free text into the log
    ev = [{"type": "tool_execution_start", "toolName": "PROMPTSECRET"},
          {"type": "tool_execution_start", "toolName": "bash"},
          {"type": "tool_execution_start", "toolName": ["bash"]},
          {"type": "message_end", "message": {"role": "assistant", "stopReason": "PROMPTSECRET",
                                              "content": [{"type": "text", "text": "REVIEW"}], "usage": {}}}]
    assert _run(models_json, tmp_path, Runner(FakeProc(ev))) == 0
    err = capfd.readouterr().err
    assert "PROMPTSECRET" not in err and "stop=?" in err and "tool ? " in err and "tool bash " in err
    assert "PROMPTSECRET" not in (_home / "xval_runs.jsonl").read_text()
    for word in xp.STOP_WORDS:
        assert xp._word(word, xp.STOP_WORDS) == word
    assert xp.TOOL_WORDS == {"read", "grep", "find", "ls", "bash"}


def test_refusal_shows_no_prompt_text(models_json, tmp_path, _home, capfd):
    # a prompt that starts with "-" is read as an option: the refusal must not show it
    assert _run(models_json, tmp_path, argv=["-m", CLAUDE, "-SECRET-PROMPT check it"]) == xp.FAIL_RC
    err = capfd.readouterr().err
    assert "SECRET" not in err and "option ?" in err and "REFUSED" in err
    assert "SECRET" not in (_home / "xval_runs.jsonl").read_text()
    assert _run(models_json, tmp_path, argv=["-m", CLAUDE, "-o", "out.txt", "prompt"]) == xp.FAIL_RC
    assert "option -o " in capfd.readouterr().err
    assert _run(models_json, tmp_path, argv=["-m", CLAUDE, "--", "-SECRET-PROMPT check it"]) == 0


class LockingRunner(Runner):
    """A command in the sandbox takes the owner bits from a folder below the private dir."""
    def __call__(self, cmd, **kw):
        priv = kw["env"]["PI_CODING_AGENT_DIR"]
        sub = os.path.join(priv, "tmp", "locked")
        os.makedirs(os.path.join(sub, "deep"))
        Path(sub, "deep", "data.txt").write_text("private")
        os.chmod(os.path.join(sub, "deep"), 0)
        os.chmod(sub, 0)
        return super().__call__(cmd, **kw)


def test_cleanup_restores_owner_bits_and_deletes(models_json, tmp_path, _home, capfd):
    # xval 31ii P1: rmtree(ignore_errors=True) left the data behind and said nothing
    assert _run(models_json, tmp_path, LockingRunner(FakeProc(_events()))) == 0
    assert _priv_dirs(tmp_path) == []
    assert "cleanup_failed" not in capfd.readouterr().err and "cleanup_failed" not in _rows(_home)[0]


def test_cleanup_failure_is_reported(models_json, tmp_path, _home, capfd, monkeypatch):
    monkeypatch.setattr(xp.shutil, "rmtree", lambda *a, **k: None)      # a delete that does nothing
    assert _run(models_json, tmp_path, Runner(FakeProc(_events()))) == 0
    assert len(_priv_dirs(tmp_path)) == 1
    assert "cleanup_failed" in capfd.readouterr().err
    rows = _rows(_home)
    assert len(rows) == 1 and rows[0]["cleanup_failed"] is True and rows[0]["ok"] is True
    monkeypatch.undo()
    assert xp.remove_private_dir(str(_priv_dirs(tmp_path)[0])) is True


def test_private_dir_deleted_on_a_runner_error(models_json, tmp_path):
    with pytest.raises(RuntimeError):
        _run(models_json, tmp_path, Runner(FakeProc(_events(), raise_on_wait=True)))
    assert _priv_dirs(tmp_path) == []

    def boom(cmd, **kw):
        raise OSError("no exec")
    with pytest.raises(OSError):
        _run(models_json, tmp_path, boom)
    assert _priv_dirs(tmp_path) == []


@pytest.mark.parametrize("case", ["linux", "no-sandbox-exec", "no-pi", "no-models", "no-foundry", "remote-proxy",
                                  "profile-refused", "no-private-dir", "bad-argv"])
def test_fail_closed(models_json, tmp_path, _home, monkeypatch, case, capfd):
    r = Runner(FakeProc(_events()))
    kw: dict = {}
    if case == "linux":
        kw["platform"] = "linux"
    elif case == "no-sandbox-exec":
        kw["sandbox_exec"] = str(tmp_path / "missing")
    elif case == "no-pi":
        kw["pi_bin"] = ""
        monkeypatch.delenv("PI_BIN", raising=False)
        monkeypatch.setattr(xp.shutil, "which", lambda n: None)
    elif case == "no-models":
        models_json = tmp_path / "missing.json"
    elif case == "no-foundry":
        models_json.write_text(json.dumps({"providers": {"other": {"baseUrl": "http://127.0.0.1:1"}}}))
    elif case == "remote-proxy":
        models_json.write_text(json.dumps({"providers": {"foundry": {"baseUrl": "https://proxy.example:443"}}}))
    elif case == "profile-refused":
        kw["preflight"] = lambda s, p: 65
    elif case == "no-private-dir":
        kw["tmp_parent"] = str(tmp_path / "missing-parent")
    else:
        kw["argv"] = ["-m", CLAUDE, "review", "--uncommitted"]
    assert _run(models_json, tmp_path, r, **kw) == xp.FAIL_RC
    assert r.calls == []                                                 # pi never ran
    assert _priv_dirs(tmp_path) == []
    assert "REFUSED (fail closed, no review)" in capfd.readouterr().err
    row = _rows(_home)[-1]
    assert (row["backend"], row["refused"], row["ok"], row["rc"]) == ("pi-claude", True, False, xp.FAIL_RC)


def test_dry_run_runs_nothing(models_json, tmp_path, capfd):
    r = Runner(FakeProc(_events()))
    assert _run(models_json, tmp_path, r, dry_run=True) == 0
    out = json.loads(capfd.readouterr().out)
    assert out["backend"] == "pi-claude" and out["cmd"][1:3] == ["-f", "<private-dir>/sandbox.sb"]
    assert r.calls == [] and _priv_dirs(tmp_path) == []


# ---- xval_router: dispatch, Codex unchanged, stats ------------------------------------------------------------

def test_router_sends_a_claude_id_to_pi_and_never_touches_the_bandit(_home, monkeypatch):
    seen = {}

    def fake(argv, stdin_text, run_id, category, *, log_row, dry_run=False):
        seen.update(argv=argv, category=category, dry=dry_run)
        return 0
    monkeypatch.setattr(xp, "run", fake)
    assert xr.run(["-m", "IT-ENTRA-CLAUDE-X", "-s", "read-only", "review src/a.py"]) == 0
    assert seen == {"argv": ["-m", "IT-ENTRA-CLAUDE-X", "-s", "read-only", "review src/a.py"], "category": "files", "dry": False}
    assert not (_home / "xval_bandit.json").exists()
    seen.clear()
    assert xr.main(["--dry-run", "-m", CLAUDE, "x"]) == 0 and seen["dry"] is True
    assert not (_home / "xval_bandit.json").exists()


def test_codex_command_is_byte_equal_to_before(_home, monkeypatch, tmp_path):
    argv_log = tmp_path / "argv.txt"
    fake = tmp_path / "codex"
    fake.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{argv_log}'\necho 'session id: 11111111-2222-3333-4444-555555555555' >&2\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setenv("CODEX_BIN", str(fake))
    monkeypatch.setenv(xr.LEAN_ENV, "0")
    monkeypatch.setattr(xr, "find_rollout", lambda s: None)
    monkeypatch.setattr(xr, "select", lambda cat, rng=None: ("10000/open", {}))
    monkeypatch.setattr(xp, "run", lambda *a, **k: pytest.fail("a GPT id must not go to pi"))
    argv = ["-m", GPT, "-s", "read-only", "--skip-git-repo-check", "do X"]
    assert xr.run(argv) == 0
    assert argv_log.read_text().splitlines() == ["exec", "-c", "tool_output_token_limit=10000", *argv]
    row = _rows(_home)[-1]
    assert (row["backend"], row["model"], row["arm"], row["ctx_arm"]) == ("codex", GPT, "10000/open", "ctx-full")


def test_stats_and_feedback_ignore_claude_rows(_home, capsys):
    now = 1_000_000.0
    codex = {"ts": now, "run_id": "c1", "arm": "10000/open", "ctx_arm": "ctx-lean", "ok": True, "backend": "codex",
             "input": 10, "cached": 0}
    old = {"ts": now, "run_id": "c0", "arm": "10000/open", "ctx_arm": "ctx-full", "ok": True}   # row of before the field
    claude = {"ts": now, "run_id": "p1", "arm": "10000/open", "ctx_arm": "ctx-lean", "backend": "pi-claude", "ok": False}
    claude2 = {"ts": now, "run_id": "p2", "backend": "pi-claude", "model": CLAUDE, "ok": True}
    tab = xr.ctx_table([codex, old, claude, claude2], 14, now=now)
    assert {(e["ctx_arm"], e["runs"]) for e in tab} == {("ctx-lean", 1), ("ctx-full", 1)}
    assert xr.backend_line([codex, claude, claude2, {"ts": now, "run_id": "p3", "backend": "pi-claude", "refused": True}],
                           14, now=now) == "pi-claude reviews (last 14 days; not in the tables above): runs 3, ok 1, refused 1"
    # feedback on a pi-claude run: recorded, no bandit change
    _home.mkdir(parents=True, exist_ok=True)
    (_home / "xval_runs.jsonl").write_text(json.dumps(claude2) + "\n")
    before = xr._fresh_state()
    assert xr.feedback("p2", "bad") == 0
    st = json.loads((_home / "xval_bandit.json").read_text())
    assert st["categories"] == json.loads(json.dumps(before["categories"]))
    assert _rows(_home)[-1]["feedback"] == "bad"
    assert xr.stats(14) == 0 and "pi-claude reviews" in capsys.readouterr().out


# ---- the real sandbox (macOS only, no model) ----------------------------------------------------------------

def _server():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(8)

    def accept():
        while True:
            try:
                c, _ = s.accept()
                c.close()
            except OSError:
                return
    threading.Thread(target=accept, daemon=True).start()
    return s, s.getsockname()[1]


@pytest.mark.skipif(not DARWIN, reason="macOS sandbox-exec only")
def test_real_sandbox_denies_writes_and_other_addresses(tmp_path):
    priv = os.path.realpath(tmp_path / "priv")
    os.mkdir(priv, 0o700)
    tree = tmp_path / "tree"
    tree.mkdir()
    allowed, p_ok = _server()
    other, p_other = _server()
    try:
        prof = Path(priv, "sandbox.sb")
        prof.write_text(xp.build_profile(priv, p_ok))
        assert xp._preflight(xp.SANDBOX_EXEC, str(prof)) == 0

        def sb(*cmd):
            return subprocess.run([xp.SANDBOX_EXEC, "-f", str(prof), *cmd], capture_output=True, text=True, timeout=60)
        assert sb("/bin/sh", "-c", f"echo x > '{tree}/w.txt'").returncode != 0 and not (tree / "w.txt").exists()
        assert sb("/bin/sh", "-c", f"echo x > '{priv}/w.txt'").returncode == 0 and Path(priv, "w.txt").exists()
        assert sb("/bin/cat", str(prof)).returncode == 0                       # read stays allowed
        conn = ("import socket,sys; s=socket.socket(); s.settimeout(5); "
                "sys.exit(0 if s.connect_ex(('127.0.0.1', int(sys.argv[1]))) == 0 else 1)")
        py = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
        assert sb(py, "-c", conn, str(p_ok)).returncode == 0                  # the proxy port
        assert sb(py, "-c", conn, str(p_other)).returncode == 1               # another local port
        assert subprocess.run([py, "-c", conn, str(p_other)]).returncode == 0  # open outside the sandbox
        bad = Path(priv, "bad.sb")
        bad.write_text("(version 1)(allow default)(deny file-write* (subpath ")
        assert xp._preflight(xp.SANDBOX_EXEC, str(bad)) != 0                  # a profile error is seen
    finally:
        allowed.close()
        other.close()
