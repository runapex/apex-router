"""xval_router: classify, P2C selection, discounted learning, command building, rollout metrics."""
from __future__ import annotations

import json
import random

import pytest

from apex_router import xval_router as xr


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_ROUTER_HOME", str(tmp_path))
    return tmp_path


def test_classify():
    assert xr.classify(["review", "--uncommitted"]) == "diff"
    assert xr.classify(["-m", "x", "review", "--base", "main"]) == "diff"
    assert xr.classify(["-s", "read-only", "refute the reasoning and every number in report.md"]) == "report"
    assert xr.classify(["-s", "read-only", "review src/app/models/foo.rb for race hazards"]) == "files"
    assert xr.classify(["-s", "read-only", "how does the scheduler decide retries?"]) == "investigate"
    assert xr.classify(["review m.py and big.txt for problems; one-line verdict"]) == "files"
    assert xr.classify(["refute the disposition in EYE-1 analysis"]) == "report"
    assert xr.classify(["-s", "read-only", "-"], stdin_text="check this diff:\n+ a") == "diff"


def test_prompt_extraction_skips_option_values():
    assert xr._prompt_of(["-m", "gpt", "-s", "read-only", "-o", "/tmp/o.md", "do X"]) == "do X"
    assert xr._prompt_of(["-c", "a=b", "--skip-git-repo-check", "do Y"]) == "do Y"
    assert xr._prompt_index(["src", "-C", "src"]) == 0  # an option VALUE equal to the prompt
    assert xr._prompt_of(["--add-dir", "/x", "--output-schema", "s.json", "p"]) == "p"
    assert xr._prompt_of(["-i", "a.png", "--", "look"]) == "look"
    assert xr._prompt_index(["-i", "a.png", "b.png"]) is None   # multi-value -i: never a prompt
    cmd, stdin = xr.build_command(["-i", "a.png", "b.png", "-"], "4000/focused", "piped prompt")
    assert cmd[-3:] == ["a.png", "b.png", "-"] and stdin.endswith(xr.FOCUS_HINT)


def test_focused_hint_never_lands_on_an_option_value():
    cmd, _ = xr.build_command(["src", "-C", "src"], "4000/focused")
    assert cmd[4].startswith("src") and xr.FOCUS_HINT in cmd[4]  # the prompt (position 0 of argv)
    assert cmd[-1] == "src"                                        # -C value untouched


def test_build_command_caps_output_and_scopes_only_prompt_mode():
    cmd, stdin = xr.build_command(["-m", "g", "-s", "read-only", "do X"], "4000/focused")
    assert cmd[:4] == ["codex", "exec", "-c", "tool_output_token_limit=4000"]
    assert cmd[-1].startswith("do X") and xr.FOCUS_HINT in cmd[-1]
    cmd, _ = xr.build_command(["review", "--uncommitted"], "2000/focused")
    assert cmd[-2:] == ["review", "--uncommitted"]  # review mode: cap only, codex owns the prompt
    cmd, stdin = xr.build_command(["-s", "read-only", "-"], "6000/focused", "the report text")
    assert cmd[-1] == "-" and stdin.endswith(xr.FOCUS_HINT)
    cmd, _ = xr.build_command(["do X"], "10000/open")
    assert cmd[-1] == "do X"


def test_cold_start_prefers_the_baseline_but_explores():
    cat = xr._fresh_state()["categories"]["report"]
    pi = xr.probabilities(cat)
    assert max(pi, key=pi.get) == xr.BASELINE
    picks = [xr.select(cat, random.Random(i))[0] for i in range(1000)]
    share = picks.count(xr.BASELINE) / len(picks)
    assert 0.35 < share < 0.75 and len(set(picks)) >= 5  # baseline-heavy, but P2C still explores


def test_learning_moves_probability_to_a_cheaper_equally_reliable_arm():
    cat = xr._fresh_state()["categories"]["report"]
    for _ in range(30):
        xr.update(cat, xr.BASELINE, ok=True, cost=400_000)
        xr.update(cat, "4000/focused", ok=True, cost=180_000)
    pi = xr.probabilities(cat)
    assert max(pi, key=pi.get) == "4000/focused"
    wins = sum(xr.select(cat, random.Random(i))[0] == "4000/focused" for i in range(400))
    assert wins > 200


def test_one_cheap_run_does_not_flip_a_category():
    cat = xr._fresh_state()["categories"]["diff"]
    xr.update(cat, xr.BASELINE, ok=True, cost=137_000)
    xr.update(cat, "2000/focused", ok=True, cost=77_000)
    pi = xr.probabilities(cat)
    assert max(pi, key=pi.get) == xr.BASELINE


def test_cheap_but_failing_arm_loses():
    cat = xr._fresh_state()["categories"]["report"]
    for _ in range(30):
        xr.update(cat, xr.BASELINE, ok=True, cost=400_000)
        xr.update(cat, "2000/focused", ok=False, cost=60_000)
    pi = xr.probabilities(cat)
    assert pi["2000/focused"] < pi[xr.BASELINE]


def test_discounting_tracks_drift():
    cat = xr._fresh_state()["categories"]["diff"]
    for _ in range(40):
        xr.update(cat, "6000/open", ok=True, cost=100_000)
    for _ in range(60):  # the arm starts failing
        xr.update(cat, "6000/open", ok=False, cost=100_000)
    x = cat["arms"]["6000/open"]
    assert x["alpha"] / (x["alpha"] + x["beta"]) < 0.3  # old successes decayed away


def test_rollout_metrics(tmp_path):
    p = tmp_path / "rollout-x-abc.jsonl"
    rows = [
        {"type": "turn_context", "payload": {"model": "it-entra-gpt-6-astra"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 10}}}},
        {"type": "response_item", "payload": {"type": "function_call_output",
                                              "output": "Chunk ID: 1\nWarning: truncated output (original token count: 9)"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 3000, "cached_input_tokens": 1000, "output_tokens": 50}}}},
        {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "verdict"}},
    ]
    p.write_text("\n".join(json.dumps(r) for r in rows))
    m = xr.rollout_metrics(p)
    assert m["ok"] and m["calls"] == 2 and m["truncated_outputs"] == 1
    assert m["cost"] == pytest.approx(2000 + 100 + 200)


def _arm(home, cat="files", arm="4000/open"):
    return json.loads((home / "xval_bandit.json").read_text())["categories"][cat]["arms"][arm]


def test_feedback_moves_the_decayed_weight_and_can_be_revised(_home):
    with xr._locked_state(_home / "xval_bandit.json") as st:
        xr.update(st["categories"]["files"], "4000/open", ok=True, cost=50_000)
        obs = st["categories"]["files"]["obs"]
        for _ in range(10):  # later observations decay run r1's weight
            xr.update(st["categories"]["files"], xr.BASELINE, ok=True, cost=90_000)
    (_home / "xval_runs.jsonl").write_text(json.dumps(
        {"run_id": "r1", "category": "files", "arm": "4000/open", "ok": True, "cost": 50_000, "obs": obs}) + "\n")
    w = xr.GAMMA ** 10
    b0 = _arm(_home)
    assert xr.feedback("r1", "bad") == 0
    b1 = _arm(_home)
    assert b1["beta"] == pytest.approx(b0["beta"] + w) and b1["alpha"] == pytest.approx(b0["alpha"] - w)
    assert xr.feedback("r1", "bad") == 0 and _arm(_home) == b1          # idempotent
    assert xr.feedback("r1", "ok") == 0                                   # revisable
    b2 = _arm(_home)
    assert b2["alpha"] == pytest.approx(b0["alpha"]) and b2["beta"] == pytest.approx(b0["beta"])
    assert xr.feedback("nope", "ok") == 2


def test_concurrent_feedback_applies_once(_home):
    import threading
    with xr._locked_state(_home / "xval_bandit.json") as st:
        xr.update(st["categories"]["files"], "4000/open", ok=True, cost=50_000)
        obs = st["categories"]["files"]["obs"]
    (_home / "xval_runs.jsonl").write_text(json.dumps(
        {"run_id": "r2", "category": "files", "arm": "4000/open", "ok": True, "cost": 50_000, "obs": obs}) + "\n")
    b0 = _arm(_home)
    ts = [threading.Thread(target=xr.feedback, args=("r2", "bad")) for _ in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    b1 = _arm(_home)
    assert b1["beta"] == pytest.approx(b0["beta"] + 1) and b1["alpha"] == pytest.approx(b0["alpha"] - 1)


def test_run_log_ok_matches_what_was_learned(_home, monkeypatch, tmp_path):
    roll = tmp_path / "rollout-x-11111111-2222-3333-4444-555555555555.jsonl"
    roll.write_text("\n".join(json.dumps(r) for r in [
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 1}}}},
        {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "v"}}]))
    fake = tmp_path / "codex"
    fake.write_text("#!/bin/sh\necho 'session id: 11111111-2222-3333-4444-555555555555' >&2\ncat >/dev/null\nexit 3\n")
    fake.chmod(0o755)
    monkeypatch.setenv("CODEX_BIN", str(fake))
    monkeypatch.setattr(xr, "find_rollout", lambda sid: roll)
    monkeypatch.setattr(xr.sys, "stdin", open("/dev/null"))
    assert xr.run(["-s", "read-only", "do X"]) == 3                       # exit code passes through
    row = json.loads((_home / "xval_runs.jsonl").read_text().splitlines()[-1])
    assert row["rollout_ok"] is True and row["ok"] is False and "obs" in row


def test_dry_run_and_cli_dispatch(capsys):
    from apex_router.cli import main
    assert main(["xval", "--dry-run", "-m", "g", "-s", "read-only", "review src/a.py"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["category"] == "files" and out["arm"] in xr.ARMS
    assert out["cmd"][:3] == ["codex", "exec", "-c"]


# ---- context arm (ctx-full / ctx-lean) ------------------------------------------------------------------

LEAN = ["-c", "skills.include_instructions=false", "--disable", "plugins", "--disable", "multi_agent",
        "-c", 'web_search="disabled"']


def test_lean_share_and_draw(monkeypatch):
    monkeypatch.delenv(xr.LEAN_ENV, raising=False)
    assert xr.lean_share() == xr.LEAN_DEFAULT == 0.9      # D8: 0.1 stays ctx-full as a control
    rng = random.Random(1)
    picks = [xr.draw_ctx(rng) for _ in range(2000)]
    assert 0.87 < picks.count("ctx-lean") / len(picks) < 0.93
    monkeypatch.setenv(xr.LEAN_ENV, "0.5")
    picks = [xr.draw_ctx(random.Random(i)) for i in range(2000)]
    assert 0.45 < picks.count("ctx-lean") / len(picks) < 0.55
    for raw, want in (("0", "ctx-full"), ("1", "ctx-lean"), ("-3", "ctx-full"), ("7", "ctx-lean")):
        monkeypatch.setenv(xr.LEAN_ENV, raw)
        assert {xr.draw_ctx(random.Random(i)) for i in range(200)} == {want}
    for bad in ("x", "nan", "inf"):
        monkeypatch.setenv(xr.LEAN_ENV, bad)
        with pytest.raises(ValueError):
            xr.draw_ctx()


def test_ctx_options_url_and_caller_options():
    assert xr.ctx_options(["-s", "read-only", "do X"]) == LEAN
    # a URL in the prompt or on stdin keeps web search on
    assert xr.ctx_options(["check https://example.com/a"]) == LEAN[:6]
    assert xr.ctx_options(["-"], "see http://x.test") == LEAN[:6]
    # an option that the caller sets is not added (each form)
    assert xr.ctx_options(["-c", "web_search=\"live\"", "p"]) == LEAN[:6]
    assert xr.ctx_options(["--config=skills.include_instructions=true", "p"]) == LEAN[2:]
    assert xr.ctx_options(["--enable", "plugins", "-c", "features.multi_agent=true", "p"]) == LEAN[:2] + LEAN[6:]
    assert xr.ctx_options(["--disable=plugins", "--search", "p"]) == LEAN[:2] + LEAN[4:6]
    # a prompt text that looks like an option value is not a caller option
    assert xr.ctx_options(["write about -c web_search=x"]) == LEAN


def test_build_command_lean_and_full():
    cmd, _ = xr.build_command(["-s", "read-only", "do X"], "4000/open", ctx_arm="ctx-lean")
    assert cmd == ["codex", "exec", "-c", "tool_output_token_limit=4000", *LEAN, "-s", "read-only", "do X"]
    cmd, _ = xr.build_command(["review", "--uncommitted"], "2000/open", ctx_arm="ctx-lean")
    assert cmd[4:12] == LEAN and cmd[-2:] == ["review", "--uncommitted"]
    full, _ = xr.build_command(["do X"], "10000/open", ctx_arm="ctx-full")
    assert full == xr.build_command(["do X"], "10000/open")[0] == ["codex", "exec", "-c", "tool_output_token_limit=10000", "do X"]
    # the focus hint still goes on the prompt, not on a lean option
    cmd, _ = xr.build_command(["do X"], "4000/focused", ctx_arm="ctx-lean")
    assert cmd[-1].startswith("do X") and xr.FOCUS_HINT in cmd[-1] and cmd[4:12] == LEAN


def test_ctx_draw_does_not_change_the_bandit_pick(monkeypatch):
    picks = {}
    for share in ("1", "0", "1"):    # the first pass makes the state file (a fresh state has another arm order)
        monkeypatch.setenv(xr.LEAN_ENV, share)
        picks[share] = []
        for i in range(30):
            import io
            import contextlib
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                monkeypatch.setattr(xr.sys, "stdin", open("/dev/null"))
                xr.run(["do X"], dry_run=True, rng=random.Random(i))
            picks[share].append(json.loads(out.getvalue())["arm"])
    assert picks["0"] == picks["1"]


def test_rollout_metrics_ctx_fields(tmp_path):
    p = tmp_path / "rollout-x-abc.jsonl"
    rows = [
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 16400, "cached_input_tokens": 0, "output_tokens": 10}}}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command",
                                              "arguments": json.dumps({"cmd": "cat ~/.agents/skills/x/SKILL.md"})}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command",
                                              "arguments": json.dumps({"cmd": "rg -n foo src"})}},
        {"type": "response_item", "payload": {"type": "custom_tool_call", "input": "sed -n 1,9p a/SKILL.md"}},
        {"type": "response_item", "payload": {"type": "local_shell_call", "action": {"command": ["cat", "SKILL.md"]}}},
        {"type": "response_item", "payload": {"type": "function_call_output", "output": "SKILL.md text"}},   # output: not a call
        {"type": "response_item", "payload": {"type": "web_search_call", "status": "completed"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 40000, "cached_input_tokens": 16000, "output_tokens": 50}}}},
    ]
    p.write_text("\n".join(json.dumps(r) for r in rows))
    m = xr.rollout_metrics(p)
    assert (m["first_input"], m["skill_reads"], m["web_calls"]) == (16400, 3, 1)
    p.write_text("")
    assert (xr.rollout_metrics(p)["first_input"], xr.rollout_metrics(p)["skill_reads"]) == (None, 0)


def _fake_codex(tmp_path, monkeypatch, sid="11111111-2222-3333-4444-555555555555"):
    roll = tmp_path / f"rollout-x-{sid}.jsonl"
    roll.write_text("\n".join(json.dumps(r) for r in [
        {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
            "input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 1}}}},
        {"type": "response_item", "payload": {"type": "function_call", "arguments": "{\"cmd\":\"cat SKILL.md\"}"}},
        {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "GO"}}]))
    argv_log = tmp_path / "argv.txt"
    fake = tmp_path / "codex"
    fake.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{argv_log}'\necho 'session id: {sid}' >&2\ncat >/dev/null\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setenv("CODEX_BIN", str(fake))
    monkeypatch.setattr(xr, "find_rollout", lambda s: roll)
    monkeypatch.setattr(xr.sys, "stdin", open("/dev/null"))
    return argv_log


def test_run_lean_row_fields_and_no_prompt_text(_home, monkeypatch, tmp_path, capfd):
    argv_log = _fake_codex(tmp_path, monkeypatch)
    monkeypatch.setenv(xr.LEAN_ENV, "1")
    assert xr.run(["-s", "read-only", "SECRET-PROMPT check this"]) == 0
    sent = argv_log.read_text().splitlines()
    assert sent[3:11] == LEAN
    raw = (_home / "xval_runs.jsonl").read_text()
    row = json.loads(raw.splitlines()[-1])
    assert (row["ctx_arm"], row["first_input"], row["skill_reads"], row["web_calls"]) == ("ctx-lean", 100, 1, 0)
    assert "SECRET" not in raw and "ctx=ctx-lean" in capfd.readouterr().err
    monkeypatch.setenv(xr.LEAN_ENV, "0")
    assert xr.run(["-s", "read-only", "do X"]) == 0
    assert "skills.include_instructions=false" not in argv_log.read_text()
    assert json.loads((_home / "xval_runs.jsonl").read_text().splitlines()[-1])["ctx_arm"] == "ctx-full"


@pytest.mark.parametrize("fault", ["env", "draw", "options"])
def test_a_fault_in_the_ctx_arm_gives_ctx_full_and_the_review_runs(_home, monkeypatch, tmp_path, fault):
    argv_log = _fake_codex(tmp_path, monkeypatch)
    if fault == "env":
        monkeypatch.setenv(xr.LEAN_ENV, "not-a-number")
    elif fault == "draw":
        monkeypatch.setattr(xr, "draw_ctx", lambda rng=None: (_ for _ in ()).throw(RuntimeError("x")))
    else:
        monkeypatch.setenv(xr.LEAN_ENV, "1")
        monkeypatch.setattr(xr, "ctx_options", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    assert xr.run(["-s", "read-only", "do X"]) == 0
    sent = argv_log.read_text().splitlines()
    assert sent[3:5] == ["-s", "read-only"] and sent[5].startswith("do X")   # a focused bandit arm adds the hint
    assert not any(o in sent for o in LEAN if o not in ("-c", "--disable"))
    assert json.loads((_home / "xval_runs.jsonl").read_text().splitlines()[-1])["ctx_arm"] == "ctx-full"


def test_dry_run_shows_the_ctx_arm(monkeypatch, capsys):
    monkeypatch.setenv(xr.LEAN_ENV, "1")
    monkeypatch.setattr(xr.sys, "stdin", open("/dev/null"))
    assert xr.main(["--dry-run", "-s", "read-only", "do X"]) == 0
    cap = capsys.readouterr()
    out = json.loads(cap.out.strip().splitlines()[-1])
    assert out["ctx_arm"] == "ctx-lean" and out["cmd"][4:12] == LEAN and "ctx=ctx-lean" in cap.err


def test_ctx_table_groups_old_rows_as_dash_and_takes_feedback():
    now = 2e9
    rows = [
        {"ts": now - 10, "run_id": "a", "arm": "10000/open", "ctx_arm": "ctx-lean", "ok": True, "calls": 4,
         "first_input": 6000, "input": 30000, "cached": 20000, "output": 500, "cost": 14000, "skill_reads": 0},
        {"ts": now - 20, "run_id": "b", "arm": "10000/open", "ctx_arm": "ctx-lean", "ok": True, "calls": 6,
         "first_input": 6200, "input": 50000, "cached": 30000, "output": 700, "cost": 25800, "skill_reads": 1},
        {"ts": now - 30, "run_id": "c", "arm": "10000/open", "ctx_arm": "ctx-full", "ok": False, "calls": 9,
         "first_input": 16400, "input": 90000, "cached": 70000, "output": 900, "cost": 30600, "skill_reads": 2},
        {"ts": now - 40, "run_id": "d", "arm": "4000/open", "ok": True, "calls": 3},           # old row: no ctx_arm
        {"ts": now - 50, "run_id": "e", "arm": "4000/open", "ctx_arm": "SECRET", "ok": True},  # bad value
        {"ts": now - 20 * 86400, "run_id": "f", "arm": "4000/open", "ctx_arm": "ctx-full", "ok": True},  # too old
        {"ts": now, "run_id": "b", "feedback": "bad"},                                          # feedback row
        "not a dict",
    ]
    tab = {e["ctx_arm"]: e for e in xr.ctx_table(rows, days=14, now=now)}
    assert list(tab) == ["ctx-full", "ctx-lean", "-"]
    lean = tab["ctx-lean"]
    assert (lean["runs"], lean["ok_share"], lean["calls_med"], lean["first_input_med"]) == (2, 0.5, 5, 6100)
    assert (lean["fresh_input_med"], lean["cached_med"], lean["output_med"], lean["cost_med"], lean["skill_reads_mean"]) == \
        (15000, 25000, 600, 19900, 0.5)
    assert tab["ctx-full"]["runs"] == 1 and tab["-"]["runs"] == 2 and tab["-"]["first_input_med"] is None
    text = "\n".join(xr.format_ctx_table(list(tab.values()), 14))
    assert "SECRET" not in text and "ctx-lean" in text
    assert xr.format_ctx_table([], 14)[-1].strip() == "no runs"


def test_stats_days_option(_home, capsys):
    import time as _t
    (_home / "xval_runs.jsonl").write_text(
        json.dumps({"ts": _t.time() - 3 * 86400, "run_id": "a", "arm": "10000/open", "ctx_arm": "ctx-lean", "ok": True}) + "\n")
    assert xr.main(["stats"]) == 0
    assert "ctx-lean" in capsys.readouterr().out
    assert xr.main(["stats", "--days", "1"]) == 0
    out = capsys.readouterr().out
    assert "last 1 days" in out and "no runs" in out
    assert xr.main(["stats", "--days=2"]) == 0
    for bad in (["--days", "x"], ["--days", "0"], ["--days"], ["--bad"]):
        assert xr.main(["stats", *bad]) == 2


def test_rollout_metrics_skips_a_usage_value_that_is_no_object(tmp_path):
    """xval 66ai P2: `total_token_usage: true` before a valid usage made rollout_metrics raise."""
    p = tmp_path / "rollout-x-bad.jsonl"
    rows = [{"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": bad}}}
            for bad in (True, 7, "x", [1], None)]
    rows += [{"type": "event_msg", "payload": {"type": "token_count", "info": bad}} for bad in (True, 7, "x", [1])]
    rows.append({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {
        "input_tokens": 900, "cached_input_tokens": 100, "output_tokens": 10}}}})
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    m = xr.rollout_metrics(p)
    assert (m["calls"], m["first_input"], m["input"], m["cached"]) == (1, 900, 900, 100)


def test_ctx_table_takes_a_huge_number(capsys):
    """xval 66ai P2: an int too large for a float made `xval stats` raise in math.isfinite."""
    now = 2e9
    rows = [{"ts": now - 5, "run_id": "a", "arm": "10000/open", "ctx_arm": "ctx-lean", "ok": True, "calls": 10 ** 400,
             "first_input": 10 ** 400, "input": 10 ** 400, "cached": 5, "output": float("inf"), "cost": float("nan"), "skill_reads": 10 ** 400},
            {"ts": now - 6, "run_id": "b", "arm": "10000/open", "ctx_arm": "ctx-lean", "ok": True, "calls": 4,
             "first_input": 6000, "input": 30000, "cached": 20000, "output": 500, "cost": 14000, "skill_reads": 0}]
    t = xr.ctx_table(rows, now=now)
    assert t[0]["runs"] == 2 and t[0]["first_input_med"] == 6000 and t[0]["calls_med"] == 4 and t[0]["output_med"] == 500
    assert xr._med([10 ** 400, True, None, "x", 3]) == 3
