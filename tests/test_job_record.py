"""job_record: one row for each job, no text in a row, and a git outcome that no model decides."""
from __future__ import annotations

import importlib
import json
import os
import subprocess

import pytest

SECRET = "SECRET-BRIEF-TEXT /srv/private/repo"
DAY = 86400


@pytest.fixture
def jr(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_HOME", str(tmp_path / "apex"))
    import apex_router.job_record as mod
    return importlib.reload(mod)


def _git(repo, *args, date=None):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    if date is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{int(date)} +0000"
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


def _commit(repo, name, text, msg, date=None):
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", msg, date=date)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _commit(r, "a.txt", "1\n", "first", date=1_700_000_000)
    return r


def _job(jr, jid, **meta):
    d = jr.JOB_DIRS[0] / jid
    d.mkdir(parents=True)
    m = {"id": jid, "state": "done", "agent": "worker", "kind": "pi", "task": SECRET, "cwd": "/srv/private/repo",
         "argv": ["pi", "--provider", "foundry", "--model", "m-opus", "--thinking", "high", f"Task: {SECRET}"],
         "created": "1000000000", "started": "1000000000", "ended": "1000060000", "usage": {"turns": 12, "cost": 2.5},
         "final_preview": SECRET, "last_tool": f"bash: {SECRET}", "resume": f"cd {SECRET}"}
    m.update(meta)
    (d / "meta.json").write_text(json.dumps(m))
    return m


def _rows(jr):
    return {r["id"]: r for r in map(json.loads, jr.OUT.read_text().splitlines())}


def test_build_joins_the_sources_and_copies_no_text(jr):
    _job(jr, "j1", route_arm="worker-sonnet-test", think_arm="think-medium", parent_model="m-fable", brief_steps=7, brief_chars=2100, xclass="X2")
    _job(jr, "j2", state="failed", reason=f"API key auth failed for provider foundry {SECRET}")
    _job(jr, "x1", kind="xval")
    jr.LABELS.mkdir(parents=True, exist_ok=True)
    jr.RUNS.write_text(json.dumps({"id": "j1", "model": "m-sonnet", "thinking": "medium", "turns": 14, "tool_calls": 30, "cost_usd": 1.25, "verdict": None}) + "\n")
    jr.OUTCOMES.write_text(json.dumps({"job": "j1", "outcome": "success", "evidence": "test_pass", "task_type": "debug", "difficulty": "2",
                                       "xclass": "X2", "has_test_oracle": "yes", "conf": 0.9, "labeler": "judge/v1"}) + "\nnot json\n")
    res = jr.build()
    assert res["jobs"] == 2 and res["with_label"] == 1
    raw = jr.OUT.read_text()
    assert "SECRET" not in raw and "/srv/" not in raw
    assert oct(jr.OUT.stat().st_mode & 0o777) == "0o600"
    rows = _rows(jr)
    assert "x1" not in rows
    a = rows["j1"]
    assert (a["model"], a["thinking"], a["turns"], a["cost_usd"]) == ("m-sonnet", "medium", 14, 1.25)      # the run row wins
    assert (a["route_arm"], a["think_arm"], a["brief_steps"], a["xclass_spawn"], a["outcome"], a["end"]) == ("worker-sonnet-test", "think-medium", 7, "X2", "success", "ok")
    b = rows["j2"]
    assert (b["model"], b["end"], b["cost_usd"], b.get("outcome")) == ("m-opus", "auth", 2.5, None)        # no run row: meta is used
    assert a["cwd_key"] == b["cwd_key"] and len(a["cwd_key"]) == 10


@pytest.mark.parametrize("meta,want", [
    ({"state": "done"}, "ok"), ({"state": "done", "capped": True}, "capped"), ({"state": "done", "soft_cap_at": 3}, "capped"),
    ({"state": "killed(cost)"}, "cost_kill"), ({"state": "timed_out(idle)"}, "idle"), ({"state": "timed_out(wall)"}, "wall"),
    ({"state": "killed", "reason": "cancelled"}, "cancelled"), ({"state": "failed", "reason": "API key auth failed"}, "auth"),
    ({"state": "failed", "reason": '502 {"error":"apex upstream unreachable"}'}, "upstream"), ({"state": "failed", "reason": "429 rate limit"}, "rate_limit"),
    ({"state": "failed", "reason": "exit 1"}, "failed"), ({"state": "running"}, "open"), ({}, "open"),
])
def test_end_class(jr, meta, want):
    assert jr.end_class(meta) == want


def test_git_outcome_classes(jr, repo):
    t0 = 1_700_000_000 + 10
    base = _git(repo, "rev-parse", "HEAD")
    meta = lambda s, e, ended=t0 + 100: {"git_head_start": s, "git_head_end": e, "cwd": str(repo), "ended": str(ended * 1000)}  # noqa: E731
    now = t0 + 2 * DAY
    assert jr.git_outcome(meta(base, base), now)["class"] == "no_commit"
    # a job on a branch: not merged
    _git(repo, "checkout", "-q", "-b", "apexjob/x")
    c1 = _commit(repo, "b.txt", "1\n", "add b", date=t0 + 50)
    g = jr.git_outcome(meta(base, c1), now)
    assert (g["class"], g["commits"], g["merged"], g["final"]) == ("not_merged", 1, False, False)
    # merged, nothing after it: kept
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--ff-only", "apexjob/x")
    assert jr.git_outcome(meta(base, c1), now)["class"] == "kept"
    # a later commit on another file, and a non-fix commit on the same file: still kept
    _commit(repo, "c.txt", "1\n", "fix: other file", date=t0 + DAY)
    _commit(repo, "b.txt", "2\n", "extend b", date=t0 + DAY)
    assert jr.git_outcome(meta(base, c1), now)["class"] == "kept"
    # a fix on the same file after the follow time: not counted
    late = _commit(repo, "b.txt", "3\n", "fix: late", date=t0 + 100 + 15 * DAY)
    g = jr.git_outcome(meta(base, c1), t0 + 30 * DAY)
    assert (g["class"], g["final"]) == ("kept", True)
    # a fix on the same file inside the follow time: fixed_later
    _git(repo, "reset", "-q", "--hard", f"{late}^")
    _commit(repo, "b.txt", "3\n", "Fix the b parser", date=t0 + 3 * DAY)
    g = jr.git_outcome(meta(base, c1), now)
    assert (g["class"], g["fixes_after"]) == ("fixed_later", 1)
    # a revert of the job commit: reverted wins
    _commit(repo, "b.txt", "0\n", f'Revert "add b"\n\nThis reverts commit {c1}.', date=t0 + 4 * DAY)
    assert jr.git_outcome(meta(base, c1), now)["class"] == "reverted"


def test_git_outcome_fails_closed(jr, repo, tmp_path):
    head = _git(repo, "rev-parse", "HEAD")
    assert jr.git_outcome({"cwd": str(repo)}) is None                                              # no git fields
    assert jr.git_outcome({"git_head_start": "x; rm -rf /", "git_head_end": head, "cwd": str(repo)}) is None
    assert jr.git_outcome({"git_head_start": head, "git_head_end": "--upload-pack=x", "cwd": str(repo)}) is None
    assert jr.git_outcome({"git_head_start": head, "git_head_end": head, "cwd": str(tmp_path / "gone")}) is None
    assert jr.git_outcome({"git_head_start": head, "git_head_end": "0" * 40, "cwd": str(repo)}) is None   # unknown commit
    # the worktree folder is gone: the common git dir still gives the class
    assert jr.git_outcome({"git_head_start": head, "git_head_end": head, "cwd": str(tmp_path / "gone"), "git_dir": str(repo / ".git")})["class"] == "no_commit"
    assert jr.git_outcome({"git_head_start": head, "git_head_end": head, "cwd": str(tmp_path / "gone"), "git_dir": "relative/.git"}) is None
    plain = tmp_path / "plain"
    plain.mkdir()
    assert jr.git_outcome({"git_head_start": head, "git_head_end": head, "cwd": str(plain)}) is None      # not a repo


def test_build_writes_the_git_class_and_keeps_a_final_one(jr, repo):
    base = _git(repo, "rev-parse", "HEAD")
    c1 = _commit(repo, "b.txt", "1\n", "add b", date=1_700_000_050)
    _job(jr, "g1", cwd=str(repo), git_head_start=base, git_head_end=c1, git_branch="main", ended=str(1_700_000_100 * 1000))
    _job(jr, "g2", cwd=str(repo))
    assert jr.build(now=1_700_000_100 + 20 * DAY)["with_git"] == 1
    rows = _rows(jr)
    assert (rows["g1"]["git"], rows["g1"]["git_commits"], rows["g1"]["git_final"]) == ("kept", 1, True)
    assert "git" not in rows["g2"] and str(repo) not in jr.OUT.read_text()
    # the repo goes away: the final class stays
    meta = json.loads((jr.JOB_DIRS[0] / "g1" / "meta.json").read_text())
    meta["cwd"] = "/gone"
    (jr.JOB_DIRS[0] / "g1" / "meta.json").write_text(json.dumps(meta))
    res = jr.build(now=1_700_000_100 + 21 * DAY)
    assert res["git_examined"] == 0 and _rows(jr)["g1"]["git"] == "kept"


def test_report_groups_by_a_spawn_field(jr):
    rows = [{"id": f"a{i}", "agent": "worker", "route_arm": "worker-sonnet-test", "outcome": "success" if i < 3 else "fail", "cost_usd": 1.0, "turns": 10, "ts": 5e12,
             "git": "kept" if i < 2 else "fixed_later" if i == 2 else "no_commit"} for i in range(4)]
    rows += [{"id": "b0", "agent": "worker", "route_arm": "inherit", "cost_usd": 4.0, "turns": 50, "ts": 5e12}, {"id": "c0", "agent": "scout", "ts": 1}]
    rep = jr.report("route_arm", rows=rows)
    g = {(x["agent"], x["route_arm"]): x for x in rep["groups"]}
    a = g[("worker", "worker-sonnet-test")]
    assert (a["n"], a["labelled"], a["success"], a["fail"], a["cost_per_success"], a["git_n"], a["git_kept"], a["git_bad"]) == (4, 4, 0.75, 0.25, 1.33, 3, 0.667, 1)
    assert g[("worker", "inherit")]["success"] is None and g[("scout", "-")]["n"] == 1
    assert len(jr.report("route_arm", since_days=1, now=5e9 + 10, rows=rows)["groups"]) == 2      # the old scout row is out
    assert "by route_arm" in jr.format_report(rep)
    with pytest.raises(ValueError):
        jr.report("task", rows=rows)


def test_cli(jr, capsys):
    _job(jr, "j1")
    assert jr.main(["build", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["jobs"] == 1
    assert jr.main(["report", "--by", "end"]) == 0
    assert "ok" in capsys.readouterr().out


def test_nightly_section_builds_and_never_raises(jr, monkeypatch):
    from apex_router import nightly
    _job(jr, "j1", route_arm="scout-sonnet", agent="scout", ended=str(int(__import__("time").time() * 1000)))
    out = nightly._job_record_section()
    assert "1 jobs" in out and "by route_arm" in out and "by think_arm" in out and "scout-sonnet" in out and "SECRET" not in out
    monkeypatch.setattr(jr, "build", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert "unavailable" in nightly._job_record_section()


# --- xval waf6 (2026-12-17): the no-text rule is enforced ---

def test_text_in_a_meta_field_or_a_label_field_never_reaches_a_row(jr):
    bad = "PRIVATE BRIEF /srv/private/secret.txt"
    _job(jr, "j1", no_resume=bad, resume_cause=bad, route_arm=bad, think_arm="think-medium", parent_model=bad, xclass=bad, agent=bad, state="done",
         pred_task_type=bad, pred_xclass="X2", pred_source="tfidf", brief_steps=bad,
         argv=["pi", "--model", bad, "--thinking", bad, "Task: x"])
    _job(jr, "j2", parent_model="foundry/it-entra-claude-fable-5-2", resume_cause="auth", no_resume="reported", state="timed_out(idle)")
    jr.LABELS.mkdir(parents=True, exist_ok=True)
    jr.RUNS.write_text(json.dumps({"id": "j2", "model": bad, "thinking": bad, "turns": bad, "tool_calls": bad, "cost_usd": bad, "verdict": bad}) + "\n")
    jr.OUTCOMES.write_text("".join(json.dumps(r) + "\n" for r in [
        {"job": "j1", "outcome": bad, "evidence": bad, "task_type": bad, "difficulty": bad, "xclass": bad, "has_test_oracle": bad, "conf": bad, "labeler": bad},
        {"job": "j2", "outcome": "partial", "evidence": "self_claim", "task_type": "ops", "difficulty": "3", "xclass": "X2", "has_test_oracle": "no", "conf": 0.7,
         "labeler": "it-entra-claude-haiku-5-5/guide-v1"}]))
    jr.build()
    raw = jr.OUT.read_text()
    assert "PRIVATE" not in raw and "/srv/" not in raw and "secret" not in raw
    rows = _rows(jr)
    a = rows["j1"]
    assert (a["think_arm"], a["pred_xclass"], a["pred_source"], a["state"]) == ("think-medium", "X2", "tfidf", "done")
    for k in ("agent", "model", "thinking", "xclass_spawn", "outcome", "evidence", "task_type", "labeler", "conf"):
        assert a[k] is None, k
    for k in ("no_resume", "resume_cause", "route_arm", "parent_model", "pred_task_type", "brief_steps"):
        assert k not in a, k
    b = rows["j2"]
    assert (b["parent_model"], b["resume_cause"], b["no_resume"], b["state"], b["end"]) == ("foundry/it-entra-claude-fable-5-2", "auth", "reported", "timed_out(idle)", "idle")
    assert (b["outcome"], b["evidence"], b["labeler"], b["conf"]) == ("partial", "self_claim", "it-entra-claude-haiku-5-5/guide-v1", 0.7)
    for k in ("model", "thinking", "turns", "tool_calls", "cost_usd", "verdict"):
        assert b[k] is None, k


@pytest.mark.parametrize("v,keep", [
    ("timed_out(idle)", True), ("it-entra-gpt-6.1-sol", True), ("qwen3.8:27b-mlx", True), ("worker-sonnet-test", True), ("X2", True), ("killed(cost)", True),
    ("done\n", False), ("customer.txt", False), ("notes.md", False), ("a b", False), ("/srv/x", False), ("private/secret", False), ("", False), ("x" * 65, False),
])
def test_token_form(jr, v, keep):
    assert jr._token(v) == (v if keep else None)


@pytest.mark.parametrize("v,keep", [
    ("it-entra-claude-haiku-5-5/guide-v1", True), ("foundry/it-entra-claude-fable-5-2", True), ("it-entra-gpt-6.1-sol", True),
    ("private/secret.txt", False), ("customer.txt", False), ("report.md/x", False), ("a/b/c", False), ("/abs/path", False), ("model\n", False), ("a b/c", False),
])
def test_id_form(jr, v, keep):
    assert jr._token(v, jr.ID_RE) == (v if keep else None)


# --- unit record (report only) ---

def _cell(agent, model, task, ok, bad, end="ok", thinking="high", **extra):
    rows = [{"id": f"{model}{task}s{i}", "agent": agent, "model": model, "thinking": thinking, "task_type": task, "outcome": "success",
             "end": "ok", "cost_usd": 1.0, "turns": 10, "ts": 5e12, **extra} for i in range(ok)]
    rows += [{"id": f"{model}{task}f{i}", "agent": agent, "model": model, "thinking": thinking, "task_type": task, "outcome": "fail",
              "end": end, "cost_usd": 1.0, "turns": 20, "ts": 5e12, **extra} for i in range(bad)]
    return rows


def test_wilson_interval(jr):
    assert jr.wilson(0, 0) is None
    lo, hi = jr.wilson(15, 30)
    assert round(lo, 3) == 0.332 and round(hi, 3) == 0.668
    lo, hi = jr.wilson(0, 10)
    assert lo == 0.0 and round(hi, 3) == 0.278
    lo, hi = jr.wilson(10, 10)
    assert round(lo, 3) == 0.722 and hi == 1.0


@pytest.mark.parametrize("end,want", [
    ("capped", "plan"), ("cost_kill", "plan"), ("idle", "plan"), ("wall", "plan"), ("ok", "unit"),
    ("auth", "infra"), ("upstream", "infra"), ("rate_limit", "infra"), ("cancelled", "infra"), ("failed", "other"), (None, "other"),
])
def test_cause_class(jr, end, want):
    assert jr.cause_class({"outcome": "fail", "end": end}) == want
    assert jr.cause_class({"outcome": "partial", "end": end}) == want
    assert jr.cause_class({"outcome": "success", "end": end}) is None
    assert jr.cause_class({"end": end}) is None


def test_units_shares_thin_and_rank(jr):
    rows = _cell("worker", "m-a", "debug", 36, 4, git="kept")                      # 0.90, high
    rows += _cell("worker", "m-b", "debug", 8, 32, end="capped")                   # 0.20, low
    rows += _cell("worker", "m-c", "debug", 20, 20, end="auth")                    # 0.50, between
    rows += _cell("worker", "m-d", "debug", 5, 5)                                  # thin
    rows += _cell("worker", "m-a", "ops", 20, 20) + _cell("worker", "m-b", "ops", 22, 18)   # overlap: same, same
    rows += _cell("scout", "m-a", "debug", 30, 10)                                 # alone
    rows += [{"id": "u1", "agent": "worker", "model": "m-a", "thinking": "high", "ts": 5e12}]   # no label: task_type "-"
    rep = jr.units(rows=rows)
    c = {(x["agent"], x["model"], x["task_type"]): x for x in rep["cells"]}
    a = c[("worker", "m-a", "debug")]
    assert (a["n"], a["labelled"], a["success"], a["fail"], a["cause_unit"], a["cause_plan"], a["git_n"], a["git_kept"]) == (40, 40, 0.9, 0.1, 0.1, 0.0, 40, 1.0)
    assert a["ci"] == [round(x, 3) for x in jr.wilson(36, 40)] and a["cost_per_success"] == 1.11 and a["turns_median"] == 10
    assert c[("worker", "m-b", "debug")]["cause_plan"] == 0.8 and c[("worker", "m-c", "debug")]["cause_infra"] == 0.5
    assert (a["rank"], c[("worker", "m-b", "debug")]["rank"], c[("worker", "m-c", "debug")]["rank"]) == ("best", "worst", "same")
    assert c[("worker", "m-d", "debug")]["thin"] and c[("worker", "m-d", "debug")]["rank"] == "-"
    assert c[("worker", "m-a", "ops")]["rank"] == c[("worker", "m-b", "ops")]["rank"] == "same"
    assert c[("scout", "m-a", "debug")]["rank"] == "-"
    u = c[("worker", "m-a", "-")]
    assert (u["n"], u["labelled"], u["success"], u["ci"], u["thin"]) == (1, 0, None, None, True)
    assert [x["thin"] for x in rep["cells"]] == sorted(x["thin"] for x in rep["cells"])     # thin cells last
    # min_n changes thin and rank: with 50, all worker debug cells are thin
    rep50 = jr.units(min_n=50, rows=rows)
    assert all(x["rank"] == "-" for x in rep50["cells"])
    assert len(jr.units(since_days=1, now=5e9 + 10, rows=rows + [{"id": "old", "agent": "worker", "ts": 1}])["cells"]) == len(rep["cells"])
    txt = jr.format_units(rep)
    assert "m-d" not in txt and "thin cells hidden" in txt and "best" in txt and "worst" in txt
    assert "m-d" in jr.format_units(rep, show_all=True)


def test_units_cli_holds_no_text(jr, capsys):
    _job(jr, "j1")
    jr.LABELS.mkdir(parents=True, exist_ok=True)
    jr.OUTCOMES.write_text(json.dumps({"job": "j1", "outcome": "fail", "task_type": "debug"}) + "\n")
    jr.build()
    assert jr.main(["units"]) == 0
    out = capsys.readouterr().out
    assert "unit record: 1 jobs" in out and "1 thin cells hidden" in out and "SECRET" not in out
    assert jr.main(["units", "--all", "--min-n", "1"]) == 0
    out = capsys.readouterr().out
    assert "m-opus" in out and "debug" in out and "hidden" not in out
    assert jr.main(["units", "--json", "--since", "100000"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["min_n"] == 30 and rep["cells"][0]["cause_unit"] == 1.0 and "SECRET" not in json.dumps(rep)


def test_units_bad_rows_give_no_text_and_no_throw(jr, capsys):
    """xval a9nc: a hand-made row must not put text in the report or stop it."""
    rows = [_cell("worker", "m-1", "generate", 1, 0)[0] | {"model": ["PRIVATE BRIEF"], "ts": "broken"},
            _cell("worker", "m-1", "generate", 0, 1)[0] | {"end": ["ok"], "task_type": "fix the parser now", "cost_usd": "12"},
            _cell("worker", "m-1", "generate", 1, 0)[0] | {"agent": {"x": 1}, "thinking": 5, "ts": None},
            "not a row"]
    rep = jr.units(since_days=30, now=2_000_000_000.0, rows=rows)
    assert [c["n"] for c in rep["cells"]] == [1]               # a bad ts is older than the limit; the row with a good ts stays
    rep = jr.units(rows=rows)
    text = json.dumps(rep) + jr.format_units(rep, show_all=True)
    assert "PRIVATE" not in text and "parser" not in text and "not a row" not in text
    keys = {(c["agent"], c["model"], c["thinking"], c["task_type"]) for c in rep["cells"]}
    assert keys == {("worker", "-", "high", "generate"), ("worker", "m-1", "high", "-"), ("-", "m-1", "-", "generate")}
    bad_end = next(c for c in rep["cells"] if c["task_type"] == "-")
    assert bad_end["cause_other"] == 1.0 and bad_end["cost_median"] is None
    odd = [{"agent": "worker", "model": "m", "thinking": "high", "task_type": "ops", "outcome": "fail", "git": {"a": 1}, "end": None,
            "cost_usd": c, "turns": t, "ts": [1]} for c, t in ((True, "9"), (float("nan"), None), (float("inf"), True))]
    cell = jr.units(rows=odd)["cells"][0]
    assert (cell["n"], cell["cost_median"], cell["turns_median"], cell["git_n"]) == (3, None, None, 0)


def test_units_rank_uses_the_unrounded_interval(jr):
    """xval a9nc: 2/34 and 11/34 have separate intervals (0.1909 < 0.1913) that are equal after rounding."""
    rows = _cell("worker", "m-low", "generate", 2, 32) + _cell("worker", "m-high", "generate", 11, 23)
    cells = {c["model"]: c for c in jr.units(rows=rows)["cells"]}
    assert cells["m-low"]["ci"][1] == cells["m-high"]["ci"][0] == 0.191
    assert (cells["m-low"]["rank"], cells["m-high"]["rank"]) == ("worst", "best")
    assert "_ci" not in cells["m-low"]



# --- turn arm (A/B test: one turn-check steer at turn 60) ---

def test_turn_arm_and_turn_steer_at_reach_the_row_and_the_report(jr):
    _job(jr, "j1", turn_arm="turn-steer", turn_steer_at=1_700_000_123_456)
    _job(jr, "j2", turn_arm="turn-keep")
    _job(jr, "j3", turn_arm="PRIVATE BRIEF /srv/x.txt", turn_steer_at="at turn 60")
    jr.build()
    rows = _rows(jr)
    assert (rows["j1"]["turn_arm"], rows["j1"]["turn_steer_at"]) == ("turn-steer", 1_700_000_123_456)
    assert rows["j2"]["turn_arm"] == "turn-keep" and "turn_steer_at" not in rows["j2"]
    assert "turn_arm" not in rows["j3"] and "turn_steer_at" not in rows["j3"]
    assert "turn_arm" in jr.BY and {"turn_arm", "turn_steer_at"} <= set(jr.META_FIELDS)
    rep = jr.report(by="turn_arm")
    assert {g["turn_arm"] for g in rep["groups"]} == {"turn-steer", "turn-keep", "-"}


# --- tool arm (A/B test: bash result limit APEX_TOOL_LIMIT=8000) ---

def test_tool_arm_reaches_the_row_and_the_report(jr):
    _job(jr, "j1", tool_arm="tool-limit")
    _job(jr, "j2", tool_arm="tool-keep")
    _job(jr, "j3", tool_arm="PRIVATE BRIEF /srv/x.txt")
    _job(jr, "j4")
    jr.build()
    rows = _rows(jr)
    assert (rows["j1"]["tool_arm"], rows["j2"]["tool_arm"]) == ("tool-limit", "tool-keep")
    assert "tool_arm" not in rows["j3"] and "tool_arm" not in rows["j4"]
    assert "tool_arm" in jr.BY and "tool_arm" in jr.META_FIELDS
    rep = jr.report(by="tool_arm")
    assert {g["tool_arm"] for g in rep["groups"]} == {"tool-limit", "tool-keep", "-"}


# --- notes arm and search phase ---

def test_notes_arm_reaches_the_row_and_the_report(jr):
    _job(jr, "j1", notes_arm="notes-on", notes_n=4)
    _job(jr, "j2", notes_arm="notes-off", notes_n=0)
    _job(jr, "j3", notes_arm="PRIVATE BRIEF /srv/x.txt", notes_n="a b c")
    jr.build()
    rows = _rows(jr)
    assert (rows["j1"]["notes_arm"], rows["j1"]["notes_n"], rows["j2"]["notes_n"]) == ("notes-on", 4, 0)
    assert "notes_arm" not in rows["j3"] and "notes_n" not in rows["j3"]
    assert "notes_arm" in jr.BY and {"notes_arm", "notes_n"} <= set(jr.META_FIELDS)
    rep = jr.report(by="notes_arm")
    assert {g["notes_arm"] for g in rep["groups"]} == {"notes-on", "notes-off", "-"}
    assert "search" in jr.format_report(rep)


def _events(d, *evs, raw=""):
    (d / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in evs) + raw)


def _asst():
    return {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": SECRET}]}}


def _tool(name, **args):
    return {"type": "tool_execution_start", "toolName": name, "args": args}


def test_search_turns_count_the_turns_before_the_first_file_change(jr):
    d = jr.JOB_DIRS[0]
    _job(jr, "j1")
    _events(d / "j1", {"type": "session"}, _asst(), _tool("bash", command="rg -n x 2>/dev/null | head"), _asst(),
            _tool("bash", command="python3 - <<'E'\nif a > 3: print(a)\nE"), _asst(), _tool("read", path="/x"),
            _asst(), _tool("edit", path="/x"), _asst(), _tool("write", path="/y"), raw="not json\n{\"type\":\"message_end\",\n")
    _job(jr, "j2")
    _events(d / "j2", _asst(), _asst(), _tool("bash", command="echo hi > out.txt"))
    _job(jr, "j3")
    _events(d / "j3", _asst(), _tool("read", path="/x"), _asst())
    _job(jr, "j4")                                         # no events file
    _job(jr, "j5")
    _events(d / "j5", raw="garbage\n\x00\x01")
    res = jr.build()
    rows = _rows(jr)
    assert (rows["j1"]["search_turns"], rows["j1"]["first_change"], rows["j1"]["search_src"]) == (3, True, "events")
    assert (rows["j2"]["search_turns"], rows["j2"]["first_change"]) == (1, True)
    assert (rows["j3"]["search_turns"], rows["j3"]["first_change"]) == (2, False)
    for j in ("j4", "j5"):
        assert rows[j]["search_src"] == "none" and "search_turns" not in rows[j]
    assert res["events_read"] == 5 and res["with_search"] == 3
    assert "SECRET" not in jr.OUT.read_text()


def test_search_turns_are_read_one_time_for_a_final_job(jr, monkeypatch):
    d = jr.JOB_DIRS[0]
    _job(jr, "j1")
    _events(d / "j1", _asst(), _tool("write", path="/y"))
    _job(jr, "j2", state="running", ended=None)
    _events(d / "j2", _asst(), _asst())
    assert jr.build()["events_read"] == 2
    _events(d / "j1", _asst(), _asst(), _asst(), _tool("write", path="/y"))   # a final job is not read again
    res = jr.build()
    assert res["events_read"] == 1 and _rows(jr)["j1"]["search_turns"] == 0
    assert _rows(jr)["j2"]["search_turns"] == 2


def test_search_phase_refuses_a_huge_or_symlinked_file(jr, monkeypatch, tmp_path):
    d = jr.JOB_DIRS[0]
    _job(jr, "j1")
    _events(d / "j1", _asst(), _tool("write", path="/y"))
    monkeypatch.setattr(jr, "EVENTS_MAX_BYTES", 10)
    assert jr.search_phase(d / "j1" / "events.jsonl") == {"search_src": "none"}
    monkeypatch.setattr(jr, "EVENTS_MAX_BYTES", 10 ** 9)
    real = tmp_path / "ev.jsonl"
    real.write_text((d / "j1" / "events.jsonl").read_text())
    (d / "j1" / "events.jsonl").unlink()
    (d / "j1" / "events.jsonl").symlink_to(real)
    assert jr.search_phase(d / "j1" / "events.jsonl") == {"search_src": "none"}
    assert jr.search_phase(tmp_path) == {"search_src": "none"}                 # a folder, not a file


@pytest.mark.parametrize("cmd,writes", [
    ("echo a > /tmp/x", True), ("cat >> f.txt", True), ("cmd | tee log", True), ("sed -i '' s/a/b/ f", True),
    ("cp a b", True), ("mv a b", True), ("git apply p.diff", True), ("cat > f <<EOF\nx > y\nEOF", True),
    ("python3 - <<'E'\nopen(p, 'w').write(s)\nE", True), ("python3 - <<'E'\nPath(p).write_text(s)\nE", True),
    ("ls 2>/dev/null", False), ("cmd 2>&1 | head", False), ("grep 'a>b' f", False), ("git diff", False),
    ("awk '{if($1>2)print}' f", False), ("python3 - <<'E'\nif a > 3: print(1)\nE", False), ("rg -n x src", False),
    (None, False),
    # known limit (xval kd0k P2, 2dpb): a script in a quoted argument is not read
    ("python -c \"open('f', 'w').write('x')\"", False), ("bash -c 'echo a > f'", False),
    ("echo \"example: python -c 'Path(1).write_text(2)'\"", False), ("python3 -c 'print(1 > 0)'", False),
])
def test_bash_writes(jr, cmd, writes):
    assert jr.bash_writes(cmd) is writes


# ---- outside sources: judge:gpt and outcome:xval (design section 10) -------------------------------------

WT = "/x/.apex-router/pi-jobs-wt/"


def _xval(jr, jid, branch, created, result=None, **meta):
    m = _job(jr, jid, kind="xval", agent="xval", branch=branch, created=created, started=created, **meta)
    if result is not None:
        (jr.JOB_DIRS[0] / jid / "result.md").write_text(result)
    return m


def test_outside_label_join_and_a_bad_outside_row(jr):
    _job(jr, "j1")
    _job(jr, "j2")
    _job(jr, "j3")
    jr.LABELS.mkdir(parents=True, exist_ok=True)
    jr.OUTSIDE.write_text("\n".join([
        json.dumps({"job": "j1", "outcome": "partial", "evidence": "x", "conf": 0.8, "labeler": "gpt-6/guide-v1", "ts": 1}),
        json.dumps({"job": "j2", "outcome": SECRET, "labeler": SECRET}),           # bad row: no text, no throw
        "not json", "[1, 2]", json.dumps({"job": ["j3"], "outcome": "success"}), ""]))
    res = jr.build()
    rows = _rows(jr)
    assert (rows["j1"]["outcome_out"], rows["j1"]["labeler_out"]) == ("partial", "gpt-6/guide-v1")
    assert (rows["j2"]["outcome_out"], rows["j2"]["labeler_out"]) == (None, None)
    assert "outcome_out" not in rows["j3"] and res["with_outside_label"] == 1
    assert "SECRET" not in jr.OUT.read_text()


def test_build_with_no_outside_file_and_no_xval(jr):
    _job(jr, "j1", cwd=WT + "w1")
    res = jr.build()
    r = _rows(jr)["j1"]
    assert "outcome_out" not in r and "xval_first" not in r and res["with_xval"] == 0


def test_job_branch(jr):
    assert jr.job_branch({"cwd": WT + "mxab12", "git_branch": "feat/x"}) == "feat/x"
    assert jr.job_branch({"cwd": WT + "mxab12/", "git_branch": ""}) == "apexjob/mxab12"
    assert jr.job_branch({"cwd": "/srv/repo", "git_branch": "main"}) is None        # no worktree: no branch
    assert jr.job_branch({"cwd": None}) is None


def test_xval_join_rules(jr):
    t0 = 1_000_000_000
    _job(jr, "w1", cwd=WT + "w1", started=str(t0))                           # 2 rounds, the first has no verdict
    _xval(jr, "x0", "apexjob/w1", t0 - 5, "# job x0 — done\nVERDICT: NO-GO\n")  # before the start: no join
    _xval(jr, "x1", "apexjob/w1", t0 + 10, "# job x1 — done\nI could not read the code.\nBLOCKED\n")
    _xval(jr, "x2", "apexjob/w1", t0 + 20, "# job x2 — done\nGO\nchecked: a, b\n")
    _xval(jr, "x3", "apexjob/w1", t0 + 30, "VERDICT: NO-GO\n")
    _job(jr, "w2", cwd=WT + "w2", git_branch="feat/two", started=str(t0))     # git_branch wins over the folder
    _xval(jr, "x4", "feat/two", t0 + 1, "NO-GO\n")
    _xval(jr, "x5", "apexjob/w2", t0 + 1, "GO\n")
    _job(jr, "w3", cwd="/srv/repo", git_branch="main", started=str(t0))        # no worktree: no join
    _xval(jr, "x6", "main", t0 + 1, "GO\n")
    _job(jr, "w4", cwd=WT + "w4", started=str(t0))                            # only xval jobs with no verdict
    _xval(jr, "x7", "apexjob/w4", t0 + 1)                                    # no result.md
    _xval(jr, "x8", "apexjob/w4", t0 + 2, f"{SECRET}\nthe verdict is GO in prose\n")
    _job(jr, "w5", cwd=WT + "w5", started=str(t0))                            # an xval before the start only
    _xval(jr, "x9", "apexjob/w5", t0 - 1, "GO\n")
    res = jr.build()
    rows = _rows(jr)
    assert (rows["w1"]["xval_first"], rows["w1"]["xval_rounds"]) == ("GO", 3)
    assert (rows["w2"]["xval_first"], rows["w2"]["xval_rounds"]) == ("NO-GO", 1)
    assert "xval_first" not in rows["w3"] and "xval_first" not in rows["w5"]
    assert (rows["w4"]["xval_first"], rows["w4"]["xval_rounds"]) == (None, 2)
    assert not any(k.startswith("x") for k in rows)                          # xval jobs get no row
    assert res["with_xval"] == 3
    assert res["xval_reads"] == 6          # x1, x2, x3 (w1 reads all rounds for the last verdict), x4, x7, x8; x0, x5, x6, x9 never
    assert (rows["w1"]["xval_last"], rows["w1"]["xval_go_round"]) == ("NO-GO", 2)    # round 1 has no verdict
    assert (rows["w2"]["xval_last"], rows["w2"]["xval_go_round"]) == ("NO-GO", None)  # no GO
    assert (rows["w4"]["xval_last"], rows["w4"]["xval_go_round"]) == (None, None)
    assert "SECRET" not in jr.OUT.read_text()


def test_xval_result_is_read_one_time(jr, monkeypatch):
    t0 = 1_000_000_000
    _job(jr, "w1", cwd=WT + "w1", started=str(t0))
    _job(jr, "w2", cwd=WT + "w1", started=str(t0 + 1))                       # a second job in the same worktree
    _xval(jr, "x1", "apexjob/w1", t0 + 10, "GO\n")
    import apex_router.agent_runs as ar
    calls = []
    real = ar._verdict
    monkeypatch.setattr(ar, "_verdict", lambda text: calls.append(1) or real(text))
    jr.build()
    rows = _rows(jr)
    assert rows["w1"]["xval_first"] == rows["w2"]["xval_first"] == "GO" and len(calls) == 1


def test_record_enum_checks_the_outside_fields(jr):
    m = {"id": "j", "kind": "pi"}
    r = jr.record(m, None, None, None, {"outcome": "success", "labeler": f"a/{SECRET}"}, {"first": SECRET, "rounds": True})
    # a label with no valid labeler is not kept (xval n8sb)
    assert (r["outcome_out"], r["labeler_out"], r["xval_first"], r["xval_rounds"]) == (None, None, None, None)
    r = jr.record(m, None, None, None, {"outcome": "fail", "labeler": ["x"]}, {"first": "NO-GO", "rounds": 2})
    assert (r["outcome_out"], r["labeler_out"], r["xval_first"], r["xval_rounds"]) == (None, None, "NO-GO", 2)
    r = jr.record(m, None, None, None, {"outcome": "fail", "labeler": "it-entra-gpt-6.1-sol/guide-v1"}, None)
    assert (r["outcome_out"], r["labeler_out"]) == ("fail", "it-entra-gpt-6.1-sol/guide-v1")


# ---- xval n8sb ------------------------------------------------------------------------------------------

def test_outside_label_with_a_labeler_that_is_not_a_judge_is_not_kept(jr):
    bad = ["feature/customer", "it-entra-gpt-6.1-sol", "gpt-6/guide", "gpt-6/guide-v1/../../x", "/guide-v1", "a b/guide-v1", "",
           "it-entra-gpt-6.1-sol/guide-v1\n", "\nit-entra-gpt-6.1-sol/guide-v1", "it-entra-gpt-6.1-sol/guide-v1 "]
    for k, _ in enumerate(bad):
        _job(jr, f"b{k}")
    _job(jr, "ok1")
    _job(jr, "ok2")
    jr.LABELS.mkdir(parents=True, exist_ok=True)
    jr.OUTSIDE.write_text("\n".join(
        [json.dumps({"job": f"b{k}", "outcome": "success", "labeler": lab}) for k, lab in enumerate(bad)]
        + [json.dumps({"job": "ok1", "outcome": "success", "labeler": "it-entra-gpt-6.1-sol/guide-v1"}),
           json.dumps({"job": "ok2", "outcome": "fail", "labeler": "it-entra-gpt-6.1-sol/guide-v1/think"})]))
    res = jr.build()
    rows = _rows(jr)
    for k, _ in enumerate(bad):
        assert (rows[f"b{k}"]["outcome_out"], rows[f"b{k}"]["labeler_out"]) == (None, None), bad[k]
    assert (rows["ok1"]["outcome_out"], rows["ok1"]["labeler_out"]) == ("success", "it-entra-gpt-6.1-sol/guide-v1")
    assert rows["ok2"]["outcome_out"] == "fail" and res["with_outside_label"] == 2
    assert "customer" not in jr.OUT.read_text()


@pytest.mark.parametrize("created", ["Infinity", "-Infinity", "NaN", 10 ** 400, "1e999", None, True, "x"])
def test_xval_job_with_a_time_that_is_not_finite_does_not_join(jr, created):
    _job(jr, "w1", cwd=WT + "w1", started="100")
    _xval(jr, "x1", "apexjob/w1", created, "VERDICT: GO\n")
    jr.build()
    assert _rows(jr)["w1"].get("xval_first") is None and not _rows(jr)["w1"].get("xval_rounds")


@pytest.mark.parametrize("started", ["Infinity", "NaN", 10 ** 400, None])
def test_worker_job_with_a_start_time_that_is_not_finite_does_not_join(jr, started):
    _job(jr, "w1", cwd=WT + "w1", started=started)
    _xval(jr, "x1", "apexjob/w1", 200, "VERDICT: GO\n")
    jr.build()
    assert _rows(jr)["w1"].get("xval_first") is None


def test_build_writes_only_the_record(jr):
    _job(jr, "w1", cwd=WT + "w1", started="100")
    _xval(jr, "x1", "apexjob/w1", 200, "VERDICT: GO\n")
    jr.LABELS.mkdir(parents=True, exist_ok=True)
    jr.OUTSIDE.write_text(json.dumps({"job": "w1", "outcome": "success", "labeler": "it-entra-gpt-6.1-sol/guide-v1"}) + "\n")
    home = jr.LABELS.parent
    seen = lambda: {str(q.relative_to(home)): q.stat().st_mtime_ns for q in home.rglob("*") if q.is_file()}   # noqa: E731
    before = seen()
    jr.build()
    after = seen()
    assert [f for f in after if f not in before] == [str(jr.OUT.relative_to(home))]
    assert all(after[f] == before[f] for f in before)


# --- brief size: Python port of integrations/pi/lib/briefsize.ts (the same counts as briefsize.test.ts) ---

def _steps(n):
    return "\n".join(f"{k + 1}. Do step {k + 1}." for k in range(n))


def test_brief_size_counts_the_same_as_briefsize_ts(jr):
    assert jr.brief_size("") == {"steps": 0, "chars": 0}
    assert jr.brief_size("1. a\n2) b\n  3. c\n\t10) d\n11.\n")["steps"] == 5
    assert jr.brief_size("TASK: x\r\n1. a\r\n2. b")["steps"] == 2
    assert jr.brief_size("a 1. b\n3.14 is pi\n2026-12-17 date\n12 items\nstep 1) here\n1.5 GB\n-1. x")["steps"] == 0
    assert jr.brief_size(_steps(12))["steps"] == 12
    assert jr.brief_size("x" * 5001)["chars"] == 5001
    # JS length: UTF-16 code units; \d in JS is ASCII only
    assert jr.brief_size("\U0001F600")["chars"] == 2
    assert jr.brief_size("\u0663. arabic digit")["steps"] == 0


@pytest.mark.parametrize("v", [None, 42, {}, ["1. a"], True, b"1. a"])
def test_brief_size_bad_input_gives_zero_counts(jr, v):
    assert jr.brief_size(v) == {"steps": 0, "chars": 0}


def test_build_fills_brief_size_from_task_only_when_meta_has_no_value(jr):
    task = "TASK: fix it\n1. read\n2. edit\n3. test " + SECRET
    _job(jr, "old", task=task)                                     # before 2026-12-17: no brief size in meta.json
    _job(jr, "new", task=task, brief_steps=7, brief_chars=2100)    # the meta value wins
    _job(jr, "half", task=task, brief_steps=9)                     # only the missing field is filled
    _job(jr, "notask", task=None)                                  # no task: no field (unknown is not zero)
    _job(jr, "bad", task=task, brief_steps="PRIVATE TEXT")         # a bad meta value is not replaced
    jr.build()
    raw = jr.OUT.read_text()
    assert "SECRET" not in raw and "fix it" not in raw
    rows = _rows(jr)
    n = len(task)
    assert (rows["old"]["brief_steps"], rows["old"]["brief_chars"]) == (3, n)
    assert (rows["new"]["brief_steps"], rows["new"]["brief_chars"]) == (7, 2100)
    assert (rows["half"]["brief_steps"], rows["half"]["brief_chars"]) == (9, n)
    assert "brief_steps" not in rows["notask"] and "brief_chars" not in rows["notask"]
    assert "brief_steps" not in rows["bad"] and rows["bad"]["brief_chars"] == n


# ---- S4a: last verdict, GO round, git_repo --------------------------------------------------------------

def test_xval_last_verdict_and_go_round(jr):
    t0 = 1_000_000_000
    _job(jr, "w1", cwd=WT + "w1", started=str(t0))
    _xval(jr, "x1", "apexjob/w1", t0 + 10, "VERDICT: NO-GO\n")
    _xval(jr, "x2", "apexjob/w1", t0 + 20)                                   # a round with no verdict
    _xval(jr, "x3", "apexjob/w1", t0 + 30, "VERDICT: GO\n")
    _job(jr, "w2", cwd=WT + "w2", started=str(t0))
    _xval(jr, "x4", "apexjob/w2", t0 + 10, "GO\n")
    jr.build()
    rows = _rows(jr)
    r = rows["w1"]
    assert (r["xval_first"], r["xval_last"], r["xval_rounds"], r["xval_go_round"]) == ("NO-GO", "GO", 3, 3)
    r = rows["w2"]
    assert (r["xval_first"], r["xval_last"], r["xval_rounds"], r["xval_go_round"]) == ("GO", "GO", 1, 1)


def test_record_checks_xval_last_go_round_and_git_repo(jr):
    m = {"id": "j", "kind": "pi"}
    for last, go in ((SECRET, True), (["GO"], 0), ({"a": 1}, -1), (None, 1.0), ("BLOCKED", 10 ** 400), ("GO", float("inf"))):
        r = jr.record(m, None, None, None, None, {"first": "GO", "rounds": 2, "last": last, "go_round": go})
        assert (r["xval_last"], r["xval_go_round"]) == ((None if last != "GO" else "GO"), None)
    r = jr.record(m, None, None, None, None, {"first": "GO", "rounds": 2, "last": "NO-GO", "go_round": 1})
    assert (r["xval_last"], r["xval_go_round"]) == ("NO-GO", 1)
    r = jr.record(m, None, None, None, None, None)
    assert "xval_last" not in r and "xval_go_round" not in r and r["git_repo"] is False
    for hs, want in (("a" * 40, True), ("abc1234", True), ("abc1234\n", False), ("ABC1234", False), ("abc12", False),
                     (["a" * 40], False), (10 ** 400, False), (float("nan"), False), (None, False), ("", False)):
        assert jr.record({**m, "git_head_start": hs}, None, None, None)["git_repo"] is want


def test_build_writes_git_repo(jr):
    _job(jr, "j1", git_head_start="b" * 40)
    _job(jr, "j2")
    jr.build()
    rows = _rows(jr)
    assert rows["j1"]["git_repo"] is True and rows["j2"]["git_repo"] is False


def test_two_branches_in_one_worktree_folder_are_two_chains(jr):
    """xval z4r1: two jobs in one worktree folder, each on its own branch. Branch A: NO-GO, then GO. Branch B: NO-GO.
    With the folder as the chain key, the result was one chain with last verdict GO after 2 rounds."""
    from apex_router import rsi_core
    t0 = 1_000_000_000
    _job(jr, "wa", cwd=WT + "one", git_branch="feat/a", started=str(t0), usage={"cost": 2.0})
    _xval(jr, "x1", "feat/a", t0 + 200, "VERDICT: NO-GO\n")
    _xval(jr, "x2", "feat/a", t0 + 300, "VERDICT: GO\n")
    _job(jr, "wb", cwd=WT + "one", git_branch="feat/b", started=str(t0 + 1000), usage={"cost": 3.0})
    _xval(jr, "x3", "feat/b", t0 + 1200, "VERDICT: NO-GO\n")
    _job(jr, "main", cwd="/repo", git_branch="feat/a", started=str(t0))          # not in a job worktree: no chain key
    jr.build()
    rows = _rows(jr)
    a, b = rows["wa"], rows["wb"]
    assert a["cwd_key"] == b["cwd_key"] and a["branch_key"] != b["branch_key"]
    assert len(a["branch_key"]) == 10 and "feat" not in json.dumps(rows) and rows["main"]["branch_key"] is None
    assert (a["xval_last"], a["xval_rounds"], b["xval_last"], b["xval_rounds"]) == ("GO", 2, "NO-GO", 1)
    c = rsi_core.reward_check(list(rows.values()))["chains"]
    assert (c["n"], c["last_go"], c["last_no_go"]) == (2, 1, 1)
    assert c["usd"] == 5.0 and c["usd_per_go"] == 5.0


def test_replay_jobs_go_to_a_second_file_and_not_to_the_record(jr):
    """Owner order 2026-12-22 (larger replay): a replay job is a copy of a task. The 5 replay jobs of the pilot were
    in the turn arms of the live record. Each reader of the record must be free of them with no filter of its own."""
    from apex_router import rsi_core
    _job(jr, "live1", turn_arm="turn-keep")
    _job(jr, "wt1", cwd=WT + "mxabc123", turn_arm="turn-keep")                      # a job worktree: live
    _job(jr, "rp1", cwd="/Users/x/.apex-router/pi-jobs-wt/replay-07-a", turn_arm="turn-keep")
    _job(jr, "rp2", cwd="/Users/x/.apex-router/pi-jobs-wt/pair-3-b/", turn_arm="turn-steer")
    _job(jr, "rp3", cwd="/Users/x/.apex-router/pi-jobs-wt/replay-07-a/sub", turn_arm="turn-keep")
    res = jr.build()
    assert (res["jobs"], res["replay_jobs"]) == (2, 3)
    live = _rows(jr)
    replay = {r["id"]: r for r in jr._read_jsonl(jr.REPLAY_OUT)}
    assert set(live) == {"live1", "wt1"} and set(replay) == {"rp1", "rp2", "rp3"}
    assert replay["rp1"]["turn_arm"] == "turn-keep" and (jr.REPLAY_OUT.stat().st_mode & 0o777) == 0o600
    assert SECRET not in jr.REPLAY_OUT.read_text()
    claude = [dict(r, model="it-entra-claude-opus-5-5") for r in live.values()]   # the turn lever takes Claude workers only
    turn = next(lv for lv in rsi_core.status(claude)["levers"] if lv["lever"] == "turn")
    assert sum(a["n"] for a in turn["arms"]) == 2                                    # no replay job in a lever arm
    assert jr.main(["build"]) == 0
    # a replay job that is gone: the file is written again with the rows that are left
    import shutil
    for j in ("rp1", "rp2", "rp3"):
        shutil.rmtree(jr.JOB_DIRS[0] / j)
    assert jr.build()["replay_jobs"] == 0 and jr._read_jsonl(jr.REPLAY_OUT) == []


@pytest.mark.parametrize("cwd,want", [
    ("/h/.apex-router/pi-jobs-wt/replay-1-a", True), ("/h/.apex-router/pi-jobs-wt/replay-x_1.b/", True),
    ("/h/.apex-router/pi-jobs-wt/pair-12-b", True), ("/h/.apex-router/pi-jobs-wt/pair-1-a/src", True),
    ("/h/.apex-router/pi-jobs-wt/pair-1-c", False), ("/h/.apex-router/pi-jobs-wt/pairing", False),
    ("/h/.apex-router/pi-jobs-wt/mxabc123", False), ("/h/.apex-router/pi-jobs-wt/replay", False),
    ("/h/dev/replay-1-a", False), ("/h/.apex-router/pi-jobs-wt/x/replay-1-a", False),
    (None, False), (["/h/.apex-router/pi-jobs-wt/replay-1-a"], False), (7, False), ("", False),
])
def test_is_replay(jr, cwd, want):
    assert jr.is_replay({"cwd": cwd}) is want
    assert jr.is_replay(None) is False and jr.is_replay("x") is False


def test_no_replay_file_on_a_home_with_no_replay_job(jr):
    _job(jr, "j1")
    assert jr.build()["replay_jobs"] == 0
    assert not jr.REPLAY_OUT.exists()


# ---- xval cost: telemetry join -------------------------------------------------------------------------

SOL = "it-entra-gpt-6.1-sol"


def _prices(jr, tmp_path, models=((SOL, {"input": 15, "output": 60, "cacheRead": 1.5}),)):
    p = tmp_path / "models.json"
    p.write_text(json.dumps({"providers": {"foundry-gpt": {"models": [{"id": i, "cost": c} for i, c in models]}}}))
    jr.PRICE_TABLE = p
    return p


def _tel(jr, rows, name="telemetry.jsonl", extra=""):
    p = jr.HOME / name            # APEX_HOME of the test: the telemetry path resolves here
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in rows) + extra)
    return p


def _trow(sid, ts, tin, cached, tout, model="it-entra-gpt-6-astra", client="codex", **k):
    return {"ts": ts, "client": client, "session_id": sid, "model_requested": model, "tokens_in": tin,
            "cache_read_tokens": cached, "tokens_out": tout, **k}


def _stderr(jr, jid, sid):
    (jr.JOB_DIRS[0] / jid / "stderr.log").write_text(f"[xval] x\nOpenAI Codex\n--------\nmodel: m\nsession id: {sid}\n--------\nuser\n{SECRET}\n")


def test_xval_cost_session_join_price_fallback_and_no_text(jr, tmp_path, monkeypatch):
    monkeypatch.delenv("APEX_TELEMETRY", raising=False)
    _prices(jr, tmp_path)
    t0 = 1_000_000_000_000
    _job(jr, "w1", cwd=WT + "w1", started=str(t0))
    _xval(jr, "x1", "apexjob/w1", t0 + 10, "GO\n", ended=t0 + 60_000)
    _xval(jr, "x2", "apexjob/w1", t0 + 100_000, "GO\n", ended=t0 + 160_000)
    _stderr(jr, "x1", "aaaa1111-0000-0000-0000-000000000001")
    _stderr(jr, "x2", "aaaa1111-0000-0000-0000-000000000002")
    _job(jr, "w2", cwd=WT + "w2", started=str(t0))                # an xval with no telemetry row: no cost fields
    _xval(jr, "x3", "apexjob/w2", t0 + 10, "GO\n")
    _stderr(jr, "x3", "aaaa1111-0000-0000-0000-000000000003")
    s = t0 / 1000
    _tel(jr, [_trow("aaaa1111-0000-0000-0000-000000000001", s + 1, 1_000_000, 800_000, 10_000),
              _trow("aaaa1111-0000-0000-0000-000000000001", s + 2, 1_000_000, 900_000, 0, model=SOL, text=SECRET),
              _trow("aaaa1111-0000-0000-0000-000000000002", s + 101, 500_000, 0, 1_000, model=SOL),
              _trow("aaaa1111-0000-0000-0000-000000000002", s + 102, 1, 0, 1, ev="hb"),               # heartbeat
              _trow("aaaa1111-0000-0000-0000-000000000001", s + 3, 9, 0, 9, client="claude-code"),    # other client
              _trow("zzzz", s + 1, 7, 0, 7)], extra="{bad line\n")
    res = jr.build()
    r = _rows(jr)
    w1 = r["w1"]
    assert (w1["xval_requests"], w1["xval_tokens_in"], w1["xval_tokens_cached"], w1["xval_tokens_out"]) == (3, 800_000, 1_700_000, 11_000)
    # x1 (model astra, no entry -> sol): 300k*15 + 1.7M*1.5 + 10k*60 = 4.5 + 2.55 + 0.6 = 7.65; x2 (sol): 7.5 + 0.06
    assert w1["xval_usd_est"] == pytest.approx(7.65 + 7.56)
    assert w1["xval_price_src"] == "mixed" and w1["xval_join"] == "session"
    assert not any(k.startswith("xval_req") for k in r["w2"])
    assert (res["xval_jobs_joined"], res["xval_jobs_with_cost"], res["with_xval_cost"]) == (3, 2, 1)
    assert "SECRET" not in jr.OUT.read_text()


def test_xval_cost_price_source_and_time_join(jr, tmp_path, monkeypatch):
    monkeypatch.delenv("APEX_TELEMETRY", raising=False)
    _prices(jr, tmp_path)
    t0 = 1_000_000_000_000
    _job(jr, "w1", cwd=WT + "w1", started=str(t0))
    _xval(jr, "x1", "apexjob/w1", t0 + 10, "GO\n", ended=t0 + 60_000)        # no stderr.log: time join
    _job(jr, "w2", cwd=WT + "w2", started=str(t0))
    _xval(jr, "x2", "apexjob/w2", t0 + 10, "GO\n", ended=t0 + 60_000)
    _stderr(jr, "x2", "bbbb2222-0000-0000-0000-000000000002")
    s = t0 / 1000
    _tel(jr, [_trow("bbbb2222-0000-0000-0000-000000000002", s + 1, 1_000_000, 0, 0),     # claimed by x2: not in the time join
              _trow("cccc", s + 5, 2_000_000, 1_000_000, 0, model=SOL),
              _trow("dddd", s + 500, 1_000_000, 0, 0)])                                    # outside the window
    jr.build()
    r = _rows(jr)
    assert (r["w1"]["xval_join"], r["w1"]["xval_tokens_in"], r["w1"]["xval_price_src"]) == ("time", 1_000_000, "table")
    assert r["w1"]["xval_usd_est"] == pytest.approx(15 + 1.5)
    assert (r["w2"]["xval_join"], r["w2"]["xval_price_src"], r["w2"]["xval_usd_est"]) == ("session", f"as:{SOL}", 15.0)


def test_xval_cost_missing_or_bad_telemetry_and_prices_do_not_stop_build(jr, tmp_path, monkeypatch):
    monkeypatch.delenv("APEX_TELEMETRY", raising=False)
    t0 = 1_000_000_000_000
    _job(jr, "w1", cwd=WT + "w1", started=str(t0))
    _xval(jr, "x1", "apexjob/w1", t0 + 10, "GO\n")
    _stderr(jr, "x1", "eeee5555-0000-0000-0000-000000000001")
    res = jr.build()                                                   # no telemetry file
    assert "xval_requests" not in _rows(jr)["w1"] and res["xval_jobs_with_cost"] is None
    jr.PRICE_TABLE = tmp_path / "missing.json"                         # telemetry, no price table: tokens, no USD
    _tel(jr, [_trow("eeee5555-0000-0000-0000-000000000001", t0 / 1000 + 1, 10, 4, 1)])
    jr.build()
    w1 = _rows(jr)["w1"]
    assert (w1["xval_tokens_in"], w1["xval_tokens_cached"], w1["xval_usd_est"], w1["xval_price_src"]) == (6, 4, None, None)
    monkeypatch.setattr(jr, "codex_usage", lambda since: (_ for _ in ()).throw(RuntimeError("x")))
    jr.build()                                                         # an error in the join: no fields, no stop
    assert "xval_requests" not in _rows(jr)["w1"] and (jr.HOME / "labels" / "job_record.jsonl").exists()


def test_codex_usage_skips_a_big_file_and_an_old_rotated_file(jr, monkeypatch):
    monkeypatch.delenv("APEX_TELEMETRY", raising=False)
    live = _tel(jr, [_trow("s1", 1_500_000_000, 10, 0, 0)])
    old = _tel(jr, [_trow("s1", 1_500_000_000, 100, 0, 0)], name="telemetry.jsonl.1")
    os.utime(old, (1_000, 1_000))                                       # rotated before since: not read
    assert jr.codex_usage(1_400_000_000)["s1"]["in"] == 10
    monkeypatch.setattr(jr, "TELEMETRY_MAX_BYTES", 10)
    assert jr.codex_usage(0) is None                                    # each file too big: no file read
    assert live.exists()


def test_xval_cost_time_join_leaves_a_session_of_two_windows_with_no_job(jr, tmp_path, monkeypatch):
    """xval jrgl P2: 2 jobs with no session id and windows that overlap; the first job took the two sessions."""
    monkeypatch.delenv("APEX_TELEMETRY", raising=False)
    _prices(jr, tmp_path)
    t0 = 1_000_000_000_000
    _job(jr, "w1", cwd=WT + "w1", started=str(t0))
    _job(jr, "w2", cwd=WT + "w2", started=str(t0))
    _xval(jr, "x1", "apexjob/w1", t0 + 10, "GO\n", ended=t0 + 60_000)       # window 0 s to 60 s
    _xval(jr, "x2", "apexjob/w2", t0 + 30_000, "GO\n", ended=t0 + 90_000)   # window 30 s to 90 s
    s = t0 / 1000
    _tel(jr, [_trow("only1", s + 10, 100, 0, 0, model=SOL), _trow("both-a", s + 40, 1_000, 0, 0, model=SOL),
              _trow("both-b", s + 50, 1_000, 0, 0, model=SOL), _trow("only2", s + 80, 200, 0, 0, model=SOL)])
    jr.build()
    r = _rows(jr)
    assert (r["w1"]["xval_requests"], r["w1"]["xval_tokens_in"]) == (1, 100)
    assert (r["w2"]["xval_requests"], r["w2"]["xval_tokens_in"]) == (1, 200)


def test_xval_cost_refuses_a_count_or_a_price_that_is_not_possible(jr, tmp_path, monkeypatch):
    """xval jrgl P2: tokens_in 1e100 got into a row, and a price of -15 gave a cost of USD -15."""
    monkeypatch.delenv("APEX_TELEMETRY", raising=False)
    t0 = 1_000_000_000_000
    _job(jr, "w1", cwd=WT + "w1", started=str(t0))
    _xval(jr, "x1", "apexjob/w1", t0 + 10, "GO\n")
    _stderr(jr, "x1", "ffff6666-0000-0000-0000-000000000001")
    s = t0 / 1000
    _tel(jr, [_trow("ffff6666-0000-0000-0000-000000000001", s + 1, 1e100, 0, 0, model=SOL),
              _trow("ffff6666-0000-0000-0000-000000000001", s + 2, -5, -5, -5, model=SOL),
              _trow("ffff6666-0000-0000-0000-000000000001", s + 3, 1_000_000, 400_000, 1_000, model=SOL)])
    for cost, want in (({"input": -15, "output": 60, "cacheRead": 1.5}, None), ({"input": 15, "output": 1e9}, None),
                       ({"input": 15, "output": 60, "cacheRead": "x"}, None), ({"input": 15, "output": 60, "cacheRead": -1}, None),
                       ({"input": 15, "output": 60}, 0.6 * 15 + 0.4 * 15 + 0.06),          # no cacheRead: the input price
                       ({"input": 15, "output": 60, "cacheRead": 1.5}, 0.6 * 15 + 0.4 * 1.5 + 0.06)):
        _prices(jr, tmp_path, models=((SOL, cost),))
        jr.build()
        w1 = _rows(jr)["w1"]
        assert (w1["xval_requests"], w1["xval_tokens_in"], w1["xval_tokens_cached"], w1["xval_tokens_out"]) == (3, 600_000, 400_000, 1_000)
        assert w1["xval_usd_est"] == (pytest.approx(want) if want is not None else None), cost
    for bad in ("{not json", "[]", json.dumps({"providers": []}), json.dumps({"providers": {"p": {"models": [7, {"id": 3}]}}})):
        (tmp_path / "models.json").write_text(bad)                  # a bad price table through the real reader (P3)
        jr.build()
        assert _rows(jr)["w1"]["xval_usd_est"] is None and _rows(jr)["w1"]["xval_tokens_in"] == 600_000


def test_bash_writes_is_fast_on_a_long_command(jr):
    """xval 2dpb P1: many `open(` with no `)` made the script pattern quadratic (2 s for 200,000 characters)."""
    import time as _t
    for cmd in ("python3 - <<'E'\n# " + "open(" * 40000 + "\nE", "python3 - <<'E'\n" + "open(x, " * 30000 + "\nE",
                "echo " + "'a' " * 60000, "x" * 1_000_000, "cat <<E\n" + "> f\n" * 50000 + "E"):
        t = _t.perf_counter()
        jr.bash_writes(cmd)
        assert _t.perf_counter() - t < 0.5, len(cmd)
    assert jr.bash_writes("python3 - <<'E'\nopen(p, 'w').write(s)\nE") is True
    assert jr.bash_writes("python3 - <<'E'\nf = open(os.path.join(a, b), 'w')\nE") is False   # known limit: a `)` before the mode


# ---- xval ctx: the context arm of the xval_router run row, joined by the codex session id ----------------

def test_xval_ctx_arm_join_by_session(jr, monkeypatch):
    monkeypatch.delenv("APEX_TELEMETRY", raising=False)
    t0 = 1_000_000_000_000
    sid = lambda n: f"cccc0000-0000-0000-0000-00000000000{n}"   # noqa: E731
    _job(jr, "w1", cwd=WT + "w1", started=str(t0))                 # 1 review, ctx-lean
    _xval(jr, "x1", "apexjob/w1", t0 + 10, "GO\n")
    _stderr(jr, "x1", sid(1))
    _job(jr, "w2", cwd=WT + "w2", started=str(t0))                 # 2 reviews, 2 arms: mixed
    _xval(jr, "x2", "apexjob/w2", t0 + 10, "NO-GO\n")
    _xval(jr, "x3", "apexjob/w2", t0 + 20, "GO\n")
    _stderr(jr, "x2", sid(2))
    _stderr(jr, "x3", sid(3))
    _job(jr, "w3", cwd=WT + "w3", started=str(t0))                 # a run row of before the arm: no field
    _xval(jr, "x4", "apexjob/w3", t0 + 10, "GO\n")
    _stderr(jr, "x4", sid(4))
    _job(jr, "w4", cwd=WT + "w4", started=str(t0))                 # 2 reviews, 1 with no arm: mixed, not ctx-full
    _xval(jr, "x5", "apexjob/w4", t0 + 10, "GO\n")
    _xval(jr, "x6", "apexjob/w4", t0 + 20, "GO\n")                 # no stderr.log: no session id
    _stderr(jr, "x5", sid(5))
    _job(jr, "w5", cwd=WT + "w5", started=str(t0))                 # a bad arm value is no arm
    _xval(jr, "x7", "apexjob/w5", t0 + 10, "GO\n")
    _stderr(jr, "x7", sid(7))
    jr.HOME.mkdir(parents=True, exist_ok=True)
    jr.XVAL_RUNS.write_text("\n".join([
        json.dumps({"session_id": sid(1), "arm": "10000/open", "ctx_arm": "ctx-lean"}),
        json.dumps({"session_id": sid(2), "arm": "10000/open", "ctx_arm": "ctx-lean"}),
        json.dumps({"session_id": sid(3), "arm": "10000/open", "ctx_arm": "ctx-full"}),
        json.dumps({"session_id": sid(4), "arm": "10000/open"}),
        json.dumps({"session_id": sid(5), "arm": "10000/open", "ctx_arm": "ctx-full"}),
        json.dumps({"session_id": sid(7), "arm": "10000/open", "ctx_arm": SECRET}),
        json.dumps({"session_id": [], "arm": "10000/open", "ctx_arm": "ctx-lean"}),     # xval 66ai P2: one bad row lost all joins
        json.dumps({"session_id": sid(1), "arm": "10000/open", "ctx_arm": ["ctx-full"]}),
        json.dumps({"session_id": {"a": 1}, "ctx_arm": {"b": 2}}),
        "{bad line \"ctx_arm\"", ""]))
    res = jr.build()
    r = _rows(jr)
    assert r["w1"]["xval_ctx_arm"] == "ctx-lean" and r["w2"]["xval_ctx_arm"] == "mixed"
    assert "xval_ctx_arm" not in r["w3"] and r["w4"]["xval_ctx_arm"] == "mixed" and "xval_ctx_arm" not in r["w5"]
    assert res["with_xval_ctx"] == 3 and "SECRET" not in jr.OUT.read_text()
    assert jr.record({"id": "z"}, None, None, None, xcost={"xval_ctx_arm": SECRET})["xval_ctx_arm"] is None


def test_xval_ctx_arm_missing_or_bad_run_log_does_not_stop_build(jr, monkeypatch):
    monkeypatch.delenv("APEX_TELEMETRY", raising=False)
    t0 = 1_000_000_000_000
    _job(jr, "w1", cwd=WT + "w1", started=str(t0))
    _xval(jr, "x1", "apexjob/w1", t0 + 10, "GO\n")
    _stderr(jr, "x1", "dddd0000-0000-0000-0000-000000000001")
    jr.build()                                                     # no run log
    assert "xval_ctx_arm" not in _rows(jr)["w1"]
    jr.XVAL_RUNS.mkdir(parents=True)                               # a folder in place of the file
    jr.build()
    assert "xval_ctx_arm" not in _rows(jr)["w1"]
    assert jr.xval_ctx_field(["a", "b"], {"a": "ctx-full", "b": "ctx-full"}) == {"xval_ctx_arm": "ctx-full"}
    assert jr.xval_ctx_field(["a"], None) == {} and jr.xval_ctx_field(None, {"a": "ctx-lean"}) == {}


def test_report_of_an_experiment_arm_splits_by_worker_family(jr):
    """Roadmap 9.3 item 5: a report by think_arm, turn_arm, tool_arm or notes_arm has one group for each worker family
    (the job model, not the parent). A report by another field has no family key (the old groups stay the same)."""
    rows = [{"agent": "worker", "model": "it-entra-claude-opus-5-5", "parent_model": "it-entra-gpt-6.1-sol", "think_arm": "think-medium", "outcome": "success", "ts": 1e12},
            {"agent": "worker", "model": "it-entra-gpt-6.1-sol", "parent_model": "it-entra-claude-fable-5-2", "think_arm": "think-medium", "outcome": "fail", "ts": 1e12},
            {"agent": "worker", "model": "sonnet", "think_arm": "think-medium", "outcome": "fail", "ts": 1e12},
            {"agent": "worker", "model": "it-entra-claude-opus-5-5", "think_arm": "think-keep", "outcome": "success", "ts": 1e12}]
    assert [jr.worker_family(r) for r in rows] == ["claude", "gpt", None, "claude"]
    for by in jr.FAMILY_BY:
        rep = jr.report(by, rows=[{**r, by: r["think_arm"]} for r in rows])
        g = [(x["family"], x[by], x["n"], x["success"]) for x in rep["groups"]]
        assert sorted(g) == [("-", "think-medium", 1, 0.0), ("claude", "think-keep", 1, 1.0), ("claude", "think-medium", 1, 1.0),
                             ("gpt", "think-medium", 1, 0.0)], by
        text = jr.format_report(rep)
        assert "family" in text.splitlines()[1] and "Compare arms only inside one family" in text
    rep = jr.report("route_arm", rows=rows)
    assert all("family" not in x for x in rep["groups"]) and "family" not in jr.format_report(rep)
