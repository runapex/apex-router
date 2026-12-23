"""brief_value: value model for briefs (RSI core S3a, shadow). Signal, noise, no run feature, bad rows, same output."""
from __future__ import annotations

import importlib
import json
import random
import stat

import pytest

DAY_MS = 86400 * 1000


@pytest.fixture
def bv(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_HOME", str(tmp_path / "apex"))
    import apex_router.job_record as jr
    importlib.reload(jr)
    import apex_router.brief_value as mod
    return importlib.reload(mod)


def _rows(n, p_success, seed=1):
    """Rows with spawn facts spread over all buckets; p_success(row) -> probability of success."""
    rng = random.Random(seed)
    rows = []
    for i in range(n):
        r = {"id": f"j{i:04d}", "ts": 1.7e12 + i * DAY_MS / 10, "agent": rng.choice(["worker", "scout", "reviewer"]),
             "model": rng.choice(["it-entra-claude-opus-5-5", "it-entra-claude-sonnet-5-5", "it-entra-gpt-6.1-sol"]),
             "thinking": rng.choice(["high", "medium"]), "brief_steps": rng.choice([0, 2, 5, 8, 14]),
             "brief_chars": rng.choice([800, 2000, 4000, 9000]), "worktree": rng.random() < 0.3,
             "route_eligible": rng.choice([True, False, None]), "max_cost": rng.choice([None, 1.5, 6, 12, 20, 30]),
             "turns": 10, "cost_usd": 1.0, "state": "done", "end": "ok"}
        r["outcome"] = "success" if rng.random() < p_success(r) else rng.choice(["partial", "fail"])
        rows.append(r)
    return rows


def _signal(r):
    return 0.85 if r["brief_steps"] <= 5 else 0.15


def test_the_model_finds_a_signal_that_baseline_b_cannot_see(bv):
    res = bv.fit(_rows(600, _signal))
    assert res["status"] == "ok" and (res["n_train"], res["n_test"]) == (420, 180)
    t = res["test"]
    assert t["model"]["brier"] < t["baseline_b"]["brier"] - 0.05
    assert t["model"]["log_loss"] < t["baseline_b"]["log_loss"]
    assert res["verdict"] == "better" and res["boot_better"] >= 0.95
    assert res["weights"]["steps=gt10"] < 0 < res["weights"]["steps=le3"]
    assert "verdict: better than baseline B" in bv.verdict_line(res)
    bins = res["bins"]
    assert len(bins) == 4 and sum(b["n"] for b in bins) == 180
    assert bins[0]["real"] < bins[-1]["real"]


def test_brief_adds_yes_for_a_brief_signal_and_no_for_a_unit_signal(bv):
    """Why (first live fit, 2026-12-22): the model was better than baseline B, but the gain came from the unit. The
    second verdict says if the brief size adds information to a model that knows the unit."""
    res = bv.fit(_rows(600, _signal))                                       # the signal is in the brief steps
    a = res["ablation"]
    assert a["status"] == "ok" and a["brief_adds"] == "yes" and a["boot_better"] >= 0.95
    assert a["unit_brief"]["brier"] < a["unit"]["brier"] - 0.05 and a["delta_brier"] < 0
    assert (a["n_train"], a["n_test"]) == (420, 180)
    w = res["ablation_worker"]                                              # the worker rows only, their own split
    assert w["status"] == "ok" and w["n"] == sum(r["agent"] == "worker" for r in _rows(600, _signal))
    assert w["brief_adds"] == "yes"
    # the signal is in the unit (the model tier) only: the full model is better than B; more value from the brief
    # size is not established
    unit = bv.fit(_rows(600, lambda r: 0.85 if "opus" in r["model"] else 0.2, seed=3))
    assert unit["verdict"] == "better"
    assert unit["ablation"]["brief_adds"] == unit["ablation_worker"]["brief_adds"] == "not_established"
    text = bv.format_report(unit)
    assert "brief adds (all agents): not established." in text and "brief adds (workers only): not established." in text
    assert "It does not show that the brief size has no effect." in text
    assert "brief adds (all agents): yes." in bv.format_report(res)


def test_brief_adds_with_too_few_rows_and_groups_filter(bv):
    few = bv.brief_adds(bv.usable(_rows(12, _signal)))
    assert few["status"] == "too_few" and few["brief_adds"] == "not_established"
    assert "brief adds (workers only): not established (status too_few" in bv.brief_line("workers only", few)
    assert "brief adds (x): not established (status None" in bv.brief_line("x", None)   # an old model file has no ablation
    r = _rows(1, _signal)[0]
    assert [f.split("=")[0] for f in bv.features(r, bv.UNIT_GROUPS)] == ["agent", "tier", "thinking"]
    assert [f.split("=")[0] for f in bv.features(r, bv.UNIT_GROUPS + bv.BRIEF_GROUPS)] == ["agent", "tier", "thinking", "steps", "chars"]
    assert bv.features(r, None) == bv.features(r) and len(bv.features(r)) == len(bv.FEATURE_GROUPS)
    assert set(bv.UNIT_GROUPS + bv.BRIEF_GROUPS) <= set(bv.FEATURE_GROUPS)


def test_noise_gives_not_better(bv):
    res = bv.fit(_rows(600, lambda r: 0.55, seed=7))
    assert res["status"] == "ok"
    assert res["verdict"] == "not better"
    assert "verdict: not better than baseline B" in bv.verdict_line(res)
    assert res["ablation"]["brief_adds"] == "not_established"


def test_baselines(bv):
    rows = _rows(100, lambda r: 0.5, seed=3)
    res = bv.fit(rows)
    train = bv.usable(rows)[:70]
    a = sum(r["outcome"] == "success" for r in train) / 70
    assert res["train_success_share"] == round(a, 6)
    for agent, share in res["baseline_b_shares"].items():
        rs = [r for r in train if r["agent"] == agent]
        assert share == round(sum(r["outcome"] == "success" for r in rs) / len(rs), 6)
    assert res["train_ts_max"] == train[-1]["ts"] < res["test_ts_min"]


def test_no_run_feature_and_no_label_in_the_features(bv):
    assert not set(bv.SPAWN_FIELDS) & {"turns", "cost_usd", "state", "end", "outcome", "task_type", "xclass", "evidence",
                                       "difficulty", "has_test_oracle", "conf", "labeler", "outcome_out", "git", "xval_first",
                                       "verdict", "wall_s", "tool_calls"}
    row = _rows(1, lambda r: 1)[0]
    base = bv.features(row)
    run_and_label = {"turns": 99, "cost_usd": 50.0, "state": "failed", "end": "cost_kill", "outcome": "fail", "task_type": "debug",
                     "xclass": "X3", "evidence": "test_pass", "git": "reverted", "xval_first": "NO-GO", "outcome_out": "fail",
                     "verdict": "NO-GO", "wall_s": 999, "tool_calls": 77, "labeler": "x/guide-v1", "conf": 0.1}
    assert bv.features({**row, **run_and_label}) == base
    assert {f.split("=")[0] for f in base} == set(bv.FEATURE_GROUPS)
    # only the spawn fields change a feature
    only = {k: row[k] for k in bv.SPAWN_FIELDS}
    assert bv.features(only) == base
    # the fitted names: groups of spawn facts only
    res = bv.fit(_rows(200, _signal))
    assert {f.split("=")[0] for f in res["features"]} <= set(bv.FEATURE_GROUPS)


def test_bad_rows_and_missing_file_never_raise(bv, capsys):
    good = _rows(100, _signal)
    bad = [None, 1, "x", [], {"outcome": "success"}, {"outcome": "success", "ts": float("nan")}, {"outcome": "maybe", "ts": 1},
           {"outcome": "fail", "ts": True}, {"outcome": "success", "ts": 1.7e12, "agent": ["x"], "model": {"a": 1}, "thinking": 3,
                                             "brief_steps": "PRIVATE TEXT", "brief_chars": float("inf"), "worktree": "yes",
                                             "route_eligible": 2, "max_cost": -5}]
    res = bv.fit(good + bad)
    assert res["status"] == "ok" and res["n"] == 101
    assert "PRIVATE" not in json.dumps(res)
    assert bv.fit("not a list")["status"] == "too_few"
    assert bv.fit([])["verdict"] == "not better"
    assert "not better" in bv.verdict_line(bv.fit([]))
    # no record file: fit writes a too_few model; report with no model file gives code 1
    assert bv.main(["report"]) == 1
    assert bv.main(["fit"]) == 0
    assert "status too_few" in capsys.readouterr().out
    bv.model_path().write_text("{bad json")
    assert bv.main(["report"]) == 1
    bv.model_path().write_text(json.dumps({"status": "ok", "test": {"model": 1}}))
    assert bv.main(["report"]) == 1
    assert bv.predict({}, {}) is None


def test_same_input_same_file_and_mode_0600(bv):
    rows = _rows(300, _signal)
    bv.jr.LABELS.mkdir(parents=True, exist_ok=True)
    bv.jr.OUT.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    assert bv.main(["fit", "--json"]) == 0
    p = bv.model_path()
    assert p == bv.jr.LABELS / "brief_value.json"
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    first = json.loads(p.read_text())
    assert bv.main(["fit"]) == 0
    second = json.loads(p.read_text())
    first.pop("fit_time"), second.pop("fit_time")
    assert first == second
    a = bv.write_model(bv.fit(rows), bv.jr.LABELS / "a.json", now=1).read_text()
    b = bv.write_model(bv.fit(list(reversed(rows))), bv.jr.LABELS / "b.json", now=1).read_text()
    assert a == b
    assert bv.main(["report"]) == 0
    m = bv.read_model()
    assert abs(bv.predict(m, rows[0]) - bv.predict(m, rows[0])) == 0


def test_cli_wiring(bv, monkeypatch, capsys):
    from apex_router import cli
    seen = []
    monkeypatch.setattr(bv, "main", lambda argv: seen.append(argv) or 0)
    assert cli.main(["brief-value", "report", "--json"]) == 0
    assert seen == [["report", "--json"]]


def test_a_row_with_a_number_too_large_for_a_float_is_skipped(bv):
    """xval 6v36 P1: ``ts`` 10**400 passed the number check, float() raised OverflowError and the fit stopped."""
    assert bv.fit([{"outcome": "success", "ts": 10 ** 400}])["status"] == "too_few"
    good = _rows(600, _signal)
    bad = [{"id": "big-ts", "outcome": "success", "ts": 10 ** 400},
           {"id": "big-size", "outcome": "fail", "ts": 1.7e12, "brief_steps": 10 ** 400, "brief_chars": 10 ** 400, "max_cost": 10 ** 400},
           {"id": "odd", "outcome": "success", "ts": 1.7e12 + 5, "agent": {"a": 1}, "model": ["m"], "thinking": 3.5}]
    res = bv.fit(bad[:1] + good + bad[1:])
    assert res["status"] == "ok" and res["n"] == 602          # the ts row is not used; the two other rows are
    assert bv._num(10 ** 400) is None and bv._num(True) is None and bv._num("3") is None and bv._num(float("nan")) is None
    assert bv._num(7) == 7.0 and bv._bucket(10 ** 400, bv.STEP_EDGES) == "none"
    assert bv.fit(good)["test"] == bv.fit(good + bad[:1])["test"]


def test_report_of_a_test_part_where_the_baseline_has_brier_zero(bv):
    """xval 6v36 P2: baseline B with Brier 0 gives no percentage, and the report text raised TypeError.
    Scouts (mixed) are the oldest rows; the workers are all success in the train part and in the test part."""
    rows = [{"id": f"s{i:02d}", "ts": 1.7e12 + i, "agent": "scout", "model": "it-entra-claude-haiku-5-5", "thinking": "low",
             "brief_steps": 3, "brief_chars": 900, "outcome": "success" if i % 2 else "fail"} for i in range(20)]
    rows += [{"id": f"w{i:02d}", "ts": 1.7e12 + 100 + i, "agent": "worker", "model": "it-entra-claude-opus-5-5", "thinking": "high",
              "brief_steps": 3, "brief_chars": 900, "outcome": "success"} for i in range(40)]
    res = bv.fit(rows)
    assert res["status"] == "ok" and res["test"]["baseline_b"]["brier"] == 0 and res["delta_brier_pct"] is None
    assert res["verdict"] == "not better"
    text = bv.format_report(res)
    assert "verdict: not better than baseline B" in text and ", - %)" in text


def test_a_train_part_with_one_class_gives_no_model(bv):
    """40 rows, all success: a larger model gets a lower Brier score only because it moves faster to the one class.
    That must not give a verdict."""
    rows = [{"id": f"w{i:02d}", "ts": 1.7e12 + i, "agent": "worker", "model": "it-entra-claude-opus-5-5", "thinking": "high",
             "brief_steps": i % 9, "brief_chars": 900 * (1 + i % 5), "outcome": "success"} for i in range(40)]
    res = bv.fit(rows)
    assert res["status"] == "one_class" and res["verdict"] == "not better" and res["weights"] == {}
    assert res["ablation"]["status"] == res["ablation_worker"]["status"] == "one_class"
    assert res["ablation"]["brief_adds"] == "not_established"
    text = bv.format_report(res)
    assert "verdict: not better (status one_class" in text and "not established (status one_class" in text
    assert bv.fit([dict(r, outcome="fail") for r in rows])["status"] == "one_class"


def test_status_line_and_nightly_section(bv, monkeypatch):
    """Owner order 2026-12-22: the nightly step runs the fit and puts one line in the report."""
    from apex_router import nightly
    import apex_router.job_record as jr
    home = bv.model_path().parent.parent
    # no record file: one line, status too_few, and the model file exists
    line = nightly._brief_value_section()
    assert "\n" not in line and "status too_few, n 0 (train 0, test 0); verdict not better" in line
    assert bv.read_model()["status"] == "too_few"
    jr.OUT.parent.mkdir(parents=True, exist_ok=True)
    rows = _rows(600, _signal)
    jr.OUT.write_text("".join(json.dumps(r) + "\n" for r in rows))
    before = sorted(str(q.relative_to(home)) for q in home.rglob("*") if q.is_file())
    line = nightly._brief_value_section()
    res = bv.fit(rows)
    assert line == "  " + bv.status_line(res) and "\n" not in line
    assert "status ok, n 600 (train 420, test 180); Brier " in line and ": better; brief adds: all agents yes, workers only yes" in line
    assert f"Brier {res['test']['model']['brier']:.4f} against baseline B {res['test']['baseline_b']['brier']:.4f}" in line
    assert sorted(str(q.relative_to(home)) for q in home.rglob("*") if q.is_file()) == before   # only the model file, rewritten
    m = bv.read_model()
    assert m["status"] == "ok" and m["test"] == res["test"] and (bv.model_path().stat().st_mode & 0o777) == 0o600
    # the other words of the line
    noise = bv.status_line(bv.fit(_rows(600, lambda r: 0.55, seed=7)))
    assert ": not better; brief adds: all agents not established, workers only not established" in noise
    assert bv.status_line({}).endswith("status -, n - (train -, test -); verdict not better")
    odd = bv.status_line({"status": "PRIVATE TEXT x", "n": "PRIVATE", "n_train": [1], "n_test": None})   # a hand-made dict
    assert "PRIVATE" not in odd and odd.endswith("status -, n - (train -, test -); verdict not better")
    # a write error keeps the line; a fit error gives "unavailable"; no exception
    monkeypatch.setattr(bv, "write_model", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    line = nightly._brief_value_section()
    assert "status ok" in line and line.endswith("(model file: write error)")
    monkeypatch.setattr(bv, "fit", lambda *a, **k: 1 / 0)
    assert nightly._brief_value_section() == "  (unavailable: ZeroDivisionError)"


def test_fit_uses_the_newest_max_rows(bv, monkeypatch):
    """xval n899 P2: a bound for the time of the nightly step."""
    rows = _rows(600, _signal)
    monkeypatch.setattr(bv, "MAX_ROWS", 200)
    res = bv.fit(rows)
    assert (res["n_rows"], res["n"], res["n_train"], res["n_test"], res["max_rows"]) == (600, 200, 140, 60, 200)
    assert res["test_ts_min"] == rows[540]["ts"] and res["test"] == bv.fit(rows[400:])["test"]


def test_nightly_run_has_the_section_after_rsi_core_and_goes_on(bv, monkeypatch):
    """xval n899 P2: the section is in nightly.run(), after `rsi core`, and a fault in it does not stop the next
    sections."""
    from apex_router import nightly, skillopt_bench
    for name in ("_retry_ab_section", "_refusals_section", "_route_join_section", "_advise_section", "_job_outcomes_section",
                 "_job_record_section", "_rsi_section"):
        monkeypatch.setattr(nightly, name, lambda name=name: f"  <{name}>")
    monkeypatch.setattr(nightly, "_run_script", lambda *a, **k: (0, ""))
    monkeypatch.setattr(nightly, "_memory_dirs", lambda env=None: [])
    monkeypatch.setattr(nightly, "_codex_context_watch", lambda now, **k: "  <cw>")
    monkeypatch.setattr(skillopt_bench, "run_nightly", lambda: "\n### skill-quality bench\n  <sb>\n")
    monkeypatch.delenv("CODEQA_JUDGE_BASE", raising=False)
    monkeypatch.delenv("CHAIN_JUDGE_URL", raising=False)
    out = nightly.run(now=0.0)
    head = "### brief value model (shadow, report only)\n  brief value (shadow, no decision uses it): status too_few"
    assert out.count(head) == 1
    order = [out.index(x) for x in ("<_job_record_section>", "<_rsi_section>", head, "### judge drift probe", "<sb>")]
    assert order == sorted(order)
    monkeypatch.setattr(bv, "fit", lambda *a, **k: 1 / 0)
    out = nightly.run(now=0.0)
    assert "### brief value model (shadow, report only)\n  (unavailable: ZeroDivisionError)" in out
    assert out.index("(unavailable: ZeroDivisionError)") < out.index("### judge drift probe") < out.index("<sb>")


def test_help_does_not_crash(capsys):
    """Metrics check 2026-12-23: `brief-value --help` gave a ValueError (a plain percent sign in a help text)."""
    from apex_router import brief_value
    with pytest.raises(SystemExit) as e:
        brief_value.main(["--help"])
    assert e.value.code == 0 and "70 %" in capsys.readouterr().out
