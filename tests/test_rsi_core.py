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


# ---- xval 45ys ------------------------------------------------------------------------------------------

def test_a_last_ledger_line_with_no_line_end_does_not_join_the_new_row(rc):
    p = rc.ledger_path()
    assert rc.write_ledger(rc.status(_turn(3, 3), now=2e9), now=2e9) == len(rc.LEVERS)
    with p.open("a") as f:
        f.write("bad line")                                   # no line end
    assert rc.write_ledger(rc.status(_turn(10, 10), now=2e9), now=2e9) == 1
    assert rc.write_ledger(rc.status(_turn(10, 10), now=2e9), now=2e9) == 0      # the L2 row was read back
    lines = p.read_text().splitlines()
    assert lines[-2] == "bad line" and json.loads(lines[-1])["level"] == "L2"
    assert p.read_text().endswith("\n")


@pytest.mark.parametrize("field", ["cost_usd", "ts"])
@pytest.mark.parametrize("value", [10 ** 400, -(10 ** 400), float("inf"), float("nan"), True, "9", None, [1]])
def test_a_bad_number_in_a_row_never_raises(rc, field, value, capsys, monkeypatch):
    rows = _rows(3, turn_arm="turn-steer") + [{**_rows(1, turn_arm="turn-steer")[0], field: value}]
    for since in (None, 30):
        a = _lever(rc.status(rows, since_days=since, now=1e9 + 86400), "turn")["arms"][0]
        assert a["labelled"] in (3, 4) and a["cost_median"] == 1.0
    monkeypatch.setattr(rc.jr, "_read_jsonl", lambda path: rows)
    assert rc.main(["status", "--no-ledger"]) == 0 and rc.main(["status", "--since", "30", "--json", "--no-ledger"]) == 0
    assert "Traceback" not in capsys.readouterr().err


def test_main_gives_an_error_code_not_a_traceback(rc, monkeypatch, capsys):
    def boom(*a, **k):
        raise OverflowError("x")
    monkeypatch.setattr(rc, "status", boom)
    assert rc.main(["status", "--no-ledger"]) == 1
    assert capsys.readouterr().err.strip() == "rsi: status failed (OverflowError)"


def test_a_ledger_row_with_no_valid_state_does_not_replace_the_last_state(rc):
    p = rc.ledger_path()
    rep = rc.status(_turn(3, 3), now=2e9)
    assert rc.write_ledger(rep, now=2e9) == len(rc.LEVERS)
    with p.open("a") as f:
        f.write('{"lever": "turn"}\n{"lever": "turn", "level": 1, "next": null}\n{"lever": ["turn"], "level": "L3-ready", "next": "x"}\n')
    assert rc.write_ledger(rep, now=2e9) == 0


def test_a_run_with_no_new_row_sets_the_mode_again(rc):
    p = rc.ledger_path()
    rep = rc.status(_turn(3, 3), now=2e9)
    rc.write_ledger(rep, now=2e9)
    p.chmod(0o644)
    assert rc.write_ledger(rep, now=2e9) == 0
    assert oct(p.stat().st_mode & 0o777) == "0o600"


def test_level_gates_with_one_empty_arm_and_one_kind_of_label_only(rc):
    lv = lambda rows: (lambda e: (e["level"], e["next"]))(_lever(rc.status(rows, now=2e9), "turn"))   # noqa: E731
    assert lv(_rows(50, turn_arm="turn-steer")) == ("L1", "need_labelled:turn-keep:10")              # one empty arm
    # many outside labels and no inside label: still L1 (the inside gate comes first)
    out_only = _rows(40, outcome=None, git="kept", turn_arm="turn-steer") + _rows(40, outcome=None, git="kept", turn_arm="turn-keep")
    assert lv(out_only)[0] == "L1"
    # many inside labels and no outside label: never L3-ready
    assert lv(_turn(500, 500)) == ("L2", "need_outside:turn-steer:30")
    # an outside value that is not a result (no_commit, not_merged) does not count
    weak = _rows(40, git="not_merged", turn_arm="turn-steer") + _rows(40, git="no_commit", turn_arm="turn-keep")
    assert lv(weak)[0] == "L2"


def test_ledger_records_level_up_and_level_down(rc):
    p = rc.ledger_path()
    up = _rows(30, git="kept", turn_arm="turn-steer") + _rows(30, git="reverted", turn_arm="turn-keep")
    rc.write_ledger(rc.status(_turn(10, 10), now=2e9), now=2e9)
    assert rc.write_ledger(rc.status(up, now=2e9), now=2e9) == 1
    assert rc.write_ledger(rc.status(_turn(10, 10), now=2e9), now=2e9) == 1                          # down again
    turn = [json.loads(x)["level"] for x in p.read_text().splitlines() if json.loads(x)["lever"] == "turn"]
    assert turn == ["L2", "L3-ready", "L2"]


def test_one_job_counts_one_time_in_a_lever_and_in_each_lever_it_belongs_to(rc):
    rows = _rows(4, turn_arm="turn-steer", think_arm="think-medium")
    rep = rc.status(rows, now=2e9)
    assert sum(a["n"] for a in _lever(rep, "turn")["arms"]) == 4
    assert sum(a["n"] for a in _lever(rep, "think")["arms"]) == 4


def test_cli_and_nightly_write_only_the_ledger(rc, monkeypatch, tmp_path):
    from apex_router import nightly
    monkeypatch.setattr(rc.jr, "_read_jsonl", lambda path: [] if "rsi_ledger" in str(path) else _turn(3, 3))
    home = rc.ledger_path().parent.parent
    seen = lambda: sorted(str(q.relative_to(home)) for q in home.rglob("*") if q.is_file())   # noqa: E731
    before = seen()
    assert rc.main(["status", "--no-ledger"]) == 0 and rc.main(["status", "--since", "7"]) == 0
    assert seen() == before
    assert rc.main(["status"]) == 0
    assert isinstance(nightly._rsi_section(), str)
    assert [f for f in seen() if f not in before] == ["labels/rsi_ledger.jsonl"]


# ---- S2: outside sources (design section 10) -------------------------------------------------------------

GPT = "it-entra-gpt-6.1-sol/guide-v1"
CLAUDE = "it-entra-claude-opus-5-5"          # the job model: a judge:gpt label counts only for a known other family


def _rc(n, **k):
    return _rows(n, **{"model": CLAUDE, **k})


def test_each_outside_source_counts_and_a_job_counts_one_time(rc):
    rows = (_rc(10, turn_arm="turn-steer", git="kept", xval_first="GO", outcome_out="success", labeler_out=GPT)   # 3 sources
            + _rc(10, turn_arm="turn-steer", outcome=None, xval_first="NO-GO")
            + _rc(10, turn_arm="turn-steer", outcome=None, outcome_out="fail", labeler_out=GPT)
            + _rc(5, turn_arm="turn-steer", outcome=None, xval_first="BLOCKED", git="no_commit", outcome_out=SECRET, labeler_out=GPT))
    a = _lever(rc.status(rows, now=2e9), "turn")["arms"][0]
    assert (a["out_git"], a["out_xval"], a["out_gpt"], a["outside"], a["n"]) == (10, 20, 20, 30, 35)


def test_judge_gpt_of_the_same_family_does_not_count(rc):
    same = _rc(10, turn_arm="turn-steer", model="m-x", outcome_out="success", labeler_out="m-x/guide-v1")
    same += _rc(10, turn_arm="turn-steer", model="m-x", outcome_out="success", labeler_out="m-x")
    bad = _rc(5, turn_arm="turn-steer", outcome_out="success", labeler_out=None) + _rc(5, turn_arm="turn-steer", model=SECRET,
                                                                                           outcome_out="success", labeler_out=GPT)
    e = _lever(rc.status(same + bad, now=2e9), "turn")
    assert e["arms"][0]["out_gpt"] == 0 and e["arms"][0]["outside"] == 0 and e["agree_n"] == 0


def test_outside_success_uses_the_first_source_in_order_git_xval_gpt(rc):
    rows = (_rc(1, turn_arm="turn-steer", git="reverted", xval_first="GO", outcome_out="success", labeler_out=GPT)   # git: no
            + _rc(1, turn_arm="turn-steer", git="kept", xval_first="NO-GO", outcome_out="fail", labeler_out=GPT)     # git: yes
            + _rc(1, turn_arm="turn-steer", git="not_merged", xval_first="NO-GO", outcome_out="success", labeler_out=GPT)  # xval: no
            + _rc(1, turn_arm="turn-steer", xval_first="GO", outcome_out="fail", labeler_out=GPT)                    # xval: yes
            + _rc(1, turn_arm="turn-steer", outcome_out="success", labeler_out=GPT)                                  # gpt: yes
            + _rc(1, turn_arm="turn-steer", outcome_out="partial", labeler_out=GPT)                                  # gpt: no
            + _rc(1, turn_arm="turn-steer", outcome_out="success", labeler_out="m-x"))                               # none
    a = _lever(rc.status(rows, now=2e9), "turn")["arms"][0]
    assert (a["outside"], a["outside_success"], a["outside_success_share"]) == (6, 3, 0.5)
    assert rc._outside_success({"git": "kept"}) is True and rc._outside_success({}) is None


def test_agree_inside_and_judge_gpt(rc):
    rows = (_rc(3, turn_arm="turn-steer", outcome="success", outcome_out="success", labeler_out=GPT)
            + _rc(1, turn_arm="turn-keep", outcome="fail", outcome_out="fail", labeler_out=GPT)
            + _rc(2, turn_arm="turn-keep", outcome="success", outcome_out="partial", labeler_out=GPT)
            + _rc(4, turn_arm="turn-steer", outcome=None, outcome_out="success", labeler_out=GPT)          # no inside label
            + _rc(4, turn_arm="turn-steer", outcome="success", outcome_out="success", labeler_out="m-x")   # same family
            + _rc(4, turn_arm="turn-steer", outcome="success", outcome_out=SECRET, labeler_out=GPT)        # bad label
            + _rc(4, outcome="success", outcome_out="fail", labeler_out=GPT))                                # no arm
    e = _lever(rc.status(rows, now=2e9), "turn")
    assert (e["agree_n"], e["agree"], e["agree_share"]) == (6, 4, 0.667)
    assert _lever(rc.status([], now=2e9), "turn")["agree_share"] is None
    out = rc.format_status(rc.status(rows, now=2e9))
    assert "agree inside/judge:gpt 4 of 6" in out


def test_level_gates_do_not_change_with_the_new_sources(rc):
    lv = lambda rows: (lambda e: (e["level"], e["next"]))(_lever(rc.status(rows, now=2e9), "turn"))   # noqa: E731
    xv = lambda n, arm: _rc(n, outcome=None, xval_first="GO", turn_arm=arm)                          # noqa: E731
    gp = lambda n, arm: _rc(n, outcome=None, outcome_out="fail", labeler_out=GPT, turn_arm=arm)      # noqa: E731
    assert lv(xv(40, "turn-steer") + gp(40, "turn-keep"))[0] == "L1"               # outside only: inside gate first
    assert lv(_turn(10, 9) + xv(30, "turn-steer") + gp(30, "turn-keep")) == ("L1", "need_labelled:turn-keep:1")
    assert lv(_turn(10, 10) + xv(30, "turn-steer") + gp(29, "turn-keep")) == ("L2", "need_outside:turn-keep:1")
    assert lv(_turn(10, 10) + xv(30, "turn-steer") + gp(30, "turn-keep")) == ("L3-ready", "owner_decision")
    assert rc.MIN_LABELLED == 10 and rc.MIN_OUTSIDE == 30


def test_bad_outside_fields_never_raise_and_give_no_text(rc):
    rows = [{"turn_arm": "turn-steer", "outcome": "success", "model": m, "outcome_out": o, "labeler_out": l, "xval_first": x}
            for m in (SECRET, None, 5, "m-x") for o in (SECRET, None, ["success"], "success")
            for l in (SECRET, None, 7, GPT) for x in (SECRET, None, {"a": 1}, "GO")]
    rep = rc.status(rows, now=2e9)
    for out in (json.dumps(rep), rc.format_status(rep)):
        assert "SECRET" not in out and "/srv" not in out


# ---- xval n8sb ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("model,labeler,ok", [
    ("it-entra-claude-opus-5-5", "it-entra-gpt-6.1-sol/guide-v1", True),
    ("it-entra-gpt-6.1-sol", "it-entra-claude-haiku-5-5/guide-v1", False),   # haiku is the inside judge: not in OUTSIDE_JUDGES
    ("it-entra-gpt-6.1-sol", "it-entra-gpt-6/guide-v1", False),              # two ids of one family
    ("it-entra-claude-opus-5-5", "it-entra-claude-haiku-5-5/guide-v1", False),
    ("it-entra-claude-opus-5-5", "it-entra-claude-opus-5-5/guide-v1", False),
    ("ornith-1.5:9b", "it-entra-gpt-6.1-sol/guide-v1", False),               # the family of the job model is not known
    ("it-entra-claude-opus-5-5", "ornith-1.5:9b/guide-v1", False),           # the family of the judge is not known
    ("it-entra-claude-opus-5-5", "feature/customer", False),                 # a branch name is not a labeler
    ("it-entra-claude-opus-5-5", "it-entra-gpt-6.1-sol", False),             # no guide part
    ("it-entra-claude-opus-5-5", "claude-and-gpt/guide-v1", False),          # two families in one name
    ("it-entra-claude-opus-5-5", "chatgptx/guide-v1", False),                # gpt is not its own token
    # xval s8tx: a judge counts only by its exact id in OUTSIDE_JUDGES
    ("it-entra-claude-opus-5-5", "gpt6customer/guide-v1", False),
    ("it-entra-claude-opus-5-5", "gpt-6/guide-v1", False),
    ("it-entra-claude-opus-5-5", "it-entra-gpt-6.1-sol/guide-v1\n", False),
    ("it-entra-claude-opus-5-5", "it-entra-gpt-6.1-sol/guide-v1/think", False),
    ("it-entra-claude-opus-5-5", " it-entra-gpt-6.1-sol/guide-v1", False),
    ("it-entra-claude-opus-5-5", "it-entra-gpt-6.1-sol/guide-v1x", False),
    ("it-entra-claude-opus-5-5", "IT-ENTRA-GPT-6.1-SOL/guide-v1", False),
    ("claude6customer", "it-entra-gpt-6.1-sol/guide-v1", False),             # claude is not its own token
    ("it-entra-claude-opus-5-5\n", "it-entra-gpt-6.1-sol/guide-v1", True),   # the job model family is a token search
    ("it-entra-claude-opus-5-5", None, False), (None, "it-entra-gpt-6.1-sol/guide-v1", False),
    ("it-entra-claude-opus-5-5", ["it-entra-gpt-6.1-sol/guide-v1"], False),
])
def test_outside_judge_must_be_a_known_other_family(rc, model, labeler, ok):
    assert rc.outside_judge_ok(model, labeler) is ok
    rows = []
    for arm in ("turn-steer", "turn-keep"):
        rows += _rows(30, model=model or "m-x", turn_arm=arm, outcome_out="success", labeler_out=labeler)
    e = _lever(rc.status(rows, now=2e9), "turn")
    assert e["level"] == ("L3-ready" if ok else "L2")
    assert all(a["out_gpt"] == (30 if ok else 0) for a in e["arms"])
