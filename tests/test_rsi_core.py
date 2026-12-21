"""rsi_core (S1): lever levels, next codes, evidence, ledger. Report only, codes and numbers only."""
from __future__ import annotations

import importlib
import json

import pytest

SECRET = "SECRET brief text /srv/private/repo/customer.txt"
JUDGE = "m-judge/guide-v1"


@pytest.fixture
def rc(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_HOME", str(tmp_path / "apex"))
    monkeypatch.setenv("APEX_MODEL_REGISTRY", str(tmp_path / "no-models.json"))
    import apex_router.job_record as jr
    importlib.reload(jr)
    import apex_router.route_bandit as rb
    importlib.reload(rb)
    import apex_router.rsi_core as mod
    return importlib.reload(mod)


def _rows(n: int, outcome: str | None = "success", git: str | None = None, model: str = "m-x", ts: float = 1e12,
          cost: float = 1.0, **fields) -> list[dict]:
    r = {"agent": "worker", "model": model, "labeler": JUDGE, "ts": ts, "cost_usd": cost, **fields}
    if outcome:
        r["outcome"] = outcome
    if git:
        r["git"] = git
    return [dict(r) for _ in range(n)]


def _turn(steer_lab: int, keep_lab: int, steer_out: int = 0, keep_out: int = 0) -> list[dict]:
    return (_rows(steer_lab, turn_arm="turn-steer") + _rows(keep_lab, turn_arm="turn-keep")
            + _rows(steer_out, outcome=None, git="kept", turn_arm="turn-steer")
            + _rows(keep_out, outcome=None, git="reverted", turn_arm="turn-keep"))


def _lever(rep, name):
    return next(e for e in rep["levers"] if e["lever"] == name)


def test_registry(rc):
    names = [lv["name"] for lv in rc.LEVERS]
    assert names == ["scout", "worker_test", "heavy", "think", "turn", "brief_xclass"]
    turn = next(lv for lv in rc.LEVERS if lv["name"] == "turn")
    assert (turn["kind"], turn["field"], turn["arms"]) == ("arm", "turn_arm", ("turn-steer", "turn-keep"))
    sh = next(lv for lv in rc.LEVERS if lv["name"] == "brief_xclass")
    assert (sh["kind"], sh["field"], sh["label"]) == ("shadow", "pred_xclass", "xclass")
    assert all(lv["scope"] for lv in rc.LEVERS)


def test_level_L1_need_labelled_gate_9(rc):
    e = _lever(rc.status(_turn(10, 9), now=2e9), "turn")
    assert (e["level"], e["next"]) == ("L1", "need_labelled:turn-keep:1")
    e = _lever(rc.status(_turn(3, 3), now=2e9), "turn")
    assert (e["level"], e["next"]) == ("L1", "need_labelled:turn-steer:7")     # tie: first arm
    e = _lever(rc.status([], now=2e9), "turn")
    assert (e["level"], e["next"]) == ("L1", "need_labelled:turn-steer:10")


def test_level_L2_need_outside_gate_10_and_29(rc):
    e = _lever(rc.status(_turn(10, 10), now=2e9), "turn")
    assert (e["level"], e["next"]) == ("L2", "need_outside:turn-steer:30")
    e = _lever(rc.status(_turn(10, 10, 30, 29), now=2e9), "turn")
    assert (e["level"], e["next"]) == ("L2", "need_outside:turn-keep:1")


def test_level_L3_ready_gate_30(rc):
    e = _lever(rc.status(_turn(10, 10, 30, 30), now=2e9), "turn")
    assert (e["level"], e["next"]) == ("L3-ready", "owner_decision")
    a = {x["arm"]: x for x in e["arms"]}
    assert a["turn-steer"]["outside"] == 30 and a["turn-steer"]["outside_kept"] == 30
    assert a["turn-keep"]["outside_kept"] == 0


def test_outside_label_only_git_values(rc):
    rows = _turn(10, 10) + _rows(40, outcome=None, git="no_commit", turn_arm="turn-steer") \
        + _rows(40, outcome=None, git="not_merged", turn_arm="turn-keep") + _rows(40, outcome=None, git=SECRET, turn_arm="turn-keep")
    e = _lever(rc.status(rows, now=2e9), "turn")
    assert all(a["outside"] == 0 for a in e["arms"]) and e["level"] == "L2"


def test_same_judge_is_a_flag_only(rc):
    rows = (_rows(10, model="m-judge", turn_arm="turn-steer", git="kept") + _rows(20, outcome=None, git="kept", turn_arm="turn-steer")
            + _rows(10, turn_arm="turn-keep") + _rows(30, outcome=None, git="fixed_later", turn_arm="turn-keep"))
    e = _lever(rc.status(rows, now=2e9), "turn")
    assert e["same_judge"] is True and e["level"] == "L3-ready"
    e = _lever(rc.status(_turn(10, 10), now=2e9), "turn")
    assert e["same_judge"] is False


def test_route_point_uses_bandit_arms_and_share(rc):
    rows = _rows(10, route_arm="worker-opus") + _rows(5, outcome="fail", route_arm="worker-inherit")
    e = _lever(rc.status(rows, now=2e9), "heavy")
    assert [a["arm"] for a in e["arms"]] == ["opus", "inherit"]
    assert (e["level"], e["next"]) == ("L1", "need_labelled:inherit:5")
    # an arm with fewer than 10 labelled jobs: the bandit state is "thin", and a thin share is not a proposal
    assert e["bandit_state"] == "thin" and all(a["proposed_share"] is None for a in e["arms"])
    ok = _rows(12, route_arm="worker-opus") + _rows(12, outcome="fail", route_arm="worker-inherit")
    e = _lever(rc.status(ok, now=2e9), "heavy")
    assert e["bandit_state"] == "ok" and all(isinstance(a["proposed_share"], float) for a in e["arms"])
    assert abs(sum(a["proposed_share"] for a in e["arms"]) - 1) < 1e-6
    t = _lever(rc.status(rows, now=2e9), "turn")
    assert t["bandit_state"] is None and t["arms"][0]["proposed_share"] is None


def test_evidence_numbers(rc):
    rows = (_rows(2, cost=1.0, turn_arm="turn-steer") + _rows(1, outcome="fail", cost=3.0, turn_arm="turn-steer")
            + _rows(1, outcome="partial", cost=0.5, turn_arm="turn-steer") + _rows(1, outcome=None, cost=9.0, turn_arm="turn-steer"))
    a = _lever(rc.status(rows, now=2e9), "turn")["arms"][0]
    assert (a["n"], a["labelled"], a["success"], a["success_share"]) == (5, 4, 2, 0.5)
    assert a["cost_median"] == 1.0 and a["cost_per_success"] == 2.75 and a["cost_not_success"] == 3.5
    assert a["ci"][0] < 0.5 < a["ci"][1]


def test_shadow_lever(rc):
    rows = ([{"pred_xclass": "X2", "xclass": "X2"}] * 3 + [{"pred_xclass": "X1", "xclass": "X2"}]
            + [{"pred_xclass": "X1"}] + [{"xclass": "X3"}] + [{"pred_xclass": SECRET, "xclass": SECRET}])
    e = _lever(rc.status(rows, now=2e9), "brief_xclass")
    assert (e["level"], e["next"], e["kind"]) == ("L0", "none", "shadow")
    assert (e["n_pred"], e["n"], e["agree"], e["agree_share"]) == (5, 4, 3, 0.75)


def test_bad_rows_and_since(rc):
    rows = [None, 1, "x", [], {"ts": "bad", "turn_arm": "turn-steer", "outcome": "success", "cost_usd": "1"},
            {"ts": float("nan"), "turn_arm": ["turn-steer"], "outcome": 5, "cost_usd": float("inf"), "git": ["kept"]}]
    rep = rc.status(rows, now=2e9)
    assert rep["jobs"] == 2
    rc.format_status(rep)
    rep = rc.status(_turn(10, 10) + _rows(3, turn_arm="turn-steer", ts=(2e9 - 100) * 1000), since_days=1, now=2e9)
    assert rep["jobs"] == 3
    with pytest.raises(ValueError):
        rc.status([], since_days=-1)


def test_no_text_in_output(rc):
    rows = [{"agent": SECRET, "model": SECRET, "labeler": SECRET, "route_arm": SECRET, "turn_arm": SECRET, "think_arm": SECRET,
             "outcome": "success", "git": "kept", "pred_xclass": SECRET, "xclass": SECRET, "task": SECRET}] * 5
    rows += _turn(10, 10, 30, 30)
    rep = rc.status(rows, now=2e9)
    for out in (json.dumps(rep), rc.format_status(rep), json.dumps(rc.ledger_rows(rep, {}, now=2e9))):
        assert "SECRET" not in out and "/srv" not in out


def test_ledger_new_row_only_on_change(rc):
    p = rc.ledger_path()
    assert rc.write_ledger(rc.status(_turn(3, 3), now=2e9), now=2e9) == len(rc.LEVERS)
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    assert rc.write_ledger(rc.status(_turn(3, 3), now=2e9), now=2e9) == 0
    same = _turn(3, 3) + _rows(5, outcome=None, turn_arm="turn-steer")
    assert rc.write_ledger(rc.status(same, now=2e9), now=2e9) == 0                  # same level and next
    # one more labelled job changes only the count k (and possibly the arm) of the need code: no new row
    assert rc.write_ledger(rc.status(_turn(4, 3), now=2e9), now=2e9) == 0
    assert rc.write_ledger(rc.status(_turn(3, 9), now=2e9), now=2e9) == 0
    with p.open("a") as f:
        f.write("not json\n[1]\n")
    assert rc.write_ledger(rc.status(_turn(10, 10), now=2e9), now=2e9) == 1
    rows = [json.loads(x) for x in p.read_text().splitlines() if x.startswith("{")]
    last = rows[-1]
    assert (last["lever"], last["level"], last["next"]) == ("turn", "L2", "need_outside:turn-steer:30")
    assert last["arms"]["turn-keep"] == {"n": 10, "labelled": 10, "outside": 0}
    assert set(last) == {"ts", "lever", "level", "next", "arms"}
    sh = next(r for r in rows if r["lever"] == "brief_xclass")
    assert (sh["level"], sh["next"]) == ("L0", "none")


def test_ledger_write_error_never_raises(rc, tmp_path):
    bad = tmp_path / "file"
    bad.write_text("x")
    assert rc.write_ledger(rc.status([], now=2e9), path=bad / "sub" / "l.jsonl") == -1


def _write_record(rc, rows):
    rc.jr.LABELS.mkdir(parents=True, exist_ok=True)
    rc.jr.OUT.write_text("".join(json.dumps(r) + "\n" for r in rows) + "bad line\n")


def test_main_ledger_flags(rc, capsys):
    p = rc.ledger_path()
    assert rc.main(["status", "--no-ledger"]) == 0                 # missing record file
    assert not p.exists()
    _write_record(rc, _turn(10, 10))
    assert rc.main(["status", "--no-ledger", "--json"]) == 0
    assert not p.exists()
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["ledger_rows"] is None
    assert rc.main(["status", "--since", "1"]) == 0
    assert not p.exists()
    assert rc.main(["status"]) == 0
    assert p.exists() and oct(p.stat().st_mode & 0o777) == "0o600"
    assert rc.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["ledger_rows"] == 0
    assert rc.main(["status", "--since", "-1"]) == 2


def test_cli_wiring(rc, capsys):
    from apex_router import cli
    assert cli.main(["rsi", "status", "--no-ledger"]) == 0
    assert "rsi status" in capsys.readouterr().out
    assert not rc.ledger_path().exists()


def test_nightly_section_never_raises(rc, monkeypatch):
    from apex_router import nightly
    _write_record(rc, _turn(10, 10))
    text = nightly._rsi_section()
    assert "rsi status" in text and "turn: arm turn_arm level L2" in text
    monkeypatch.setattr(rc, "status", lambda *a, **k: 1 / 0)
    assert "unavailable" in nightly._rsi_section()
