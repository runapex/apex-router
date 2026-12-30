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


def _rows(n: int, outcome: str | None = "success", git: str | None = None, model: str = "it-entra-claude-m-x", ts: float = 1e12,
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
    assert names == ["scout", "worker_test", "heavy", "think", "scout_gpt", "worker_test_gpt", "heavy_gpt", "think_gpt",
                     "turn", "tool", "notes", "turn_gpt", "tool_gpt", "notes_gpt", "brief_xclass"]
    notes = next(lv for lv in rc.LEVERS if lv["name"] == "notes")
    assert (notes["kind"], notes["field"], notes["arms"], notes["scope"]) == ("arm", "notes_arm", ("notes-on", "notes-off"), ("worker",))
    assert [t({"notes_arm": "notes-on", "model": CLAUDE}) for t in notes["_tests"]] == [True, False]
    assert [t({"notes_arm": "notes-off", "model": CLAUDE}) for t in notes["_tests"]] == [False, True]
    assert [t({"notes_arm": "notes-on"}) for t in notes["_tests"]] == [False, False]       # no model: no known family
    turn = next(lv for lv in rc.LEVERS if lv["name"] == "turn")
    assert (turn["kind"], turn["field"], turn["arms"]) == ("arm", "turn_arm", ("turn-steer", "turn-keep"))
    tool = next(lv for lv in rc.LEVERS if lv["name"] == "tool")
    assert (tool["kind"], tool["field"], tool["arms"], tool["scope"]) == ("arm", "tool_arm", ("tool-limit", "tool-keep"), ("worker",))
    assert [t({"tool_arm": "tool-limit", "model": CLAUDE}) for t in tool["_tests"]] == [True, False]
    assert [t({"tool_arm": "tool-keep", "model": CLAUDE}) for t in tool["_tests"]] == [False, True]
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
    rows = (_rows(10, model="it-entra-claude-judge", labeler="it-entra-claude-judge/guide-v1", turn_arm="turn-steer", git="kept") + _rows(20, outcome=None, git="kept", turn_arm="turn-steer")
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
    same = _rc(10, turn_arm="turn-steer", model="it-entra-claude-m-x", outcome_out="success", labeler_out="it-entra-claude-m-x/guide-v1")
    same += _rc(10, turn_arm="turn-steer", model="it-entra-claude-m-x", outcome_out="success", labeler_out="it-entra-claude-m-x")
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
            + _rc(1, turn_arm="turn-steer", outcome_out="success", labeler_out="it-entra-claude-m-x"))                               # none
    a = _lever(rc.status(rows, now=2e9), "turn")["arms"][0]
    assert (a["outside"], a["outside_success"], a["outside_success_share"]) == (6, 3, 0.5)
    assert rc._outside_success({"git": "kept"}) is True and rc._outside_success({}) is None


def test_agree_inside_and_judge_gpt(rc):
    rows = (_rc(3, turn_arm="turn-steer", outcome="success", outcome_out="success", labeler_out=GPT)
            + _rc(1, turn_arm="turn-keep", outcome="fail", outcome_out="fail", labeler_out=GPT)
            + _rc(2, turn_arm="turn-keep", outcome="success", outcome_out="partial", labeler_out=GPT)
            + _rc(4, turn_arm="turn-steer", outcome=None, outcome_out="success", labeler_out=GPT)          # no inside label
            + _rc(4, turn_arm="turn-steer", outcome="success", outcome_out="success", labeler_out="it-entra-claude-m-x")   # same family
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
            for m in (SECRET, None, 5, "it-entra-claude-m-x") for o in (SECRET, None, ["success"], "success")
            for l in (SECRET, None, 7, GPT) for x in (SECRET, None, {"a": 1}, "GO")]
    rep = rc.status(rows, now=2e9)
    for out in (json.dumps(rep), rc.format_status(rep)):
        assert "SECRET" not in out and "/srv" not in out


# ---- xval n8sb ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("model,labeler,ok", [
    ("it-entra-claude-opus-5-5", "it-entra-gpt-6.1-sol/guide-v1", True),
    ("it-entra-gpt-6.1-sol", "it-entra-claude-sonnet-5-5/guide-v1", True),
    ("it-entra-claude-opus-5-5", "it-entra-claude-sonnet-5-5/guide-v1", False),
    ("claude-and-gpt", "it-entra-claude-sonnet-5-5/guide-v1", False),
    ("it-entra-gpt-6.1-sol", "it-entra-claude-sonnet-5-5/guide-v1/think", False),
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
    rep = rc.status(rows, now=2e9)
    fam = rc.family(model or "m-x")
    if fam is None:      # a job model of no known family is in no turn lever
        assert all(a["n"] == 0 for name in ("turn", "turn_gpt") for a in _lever(rep, name)["arms"])
        return
    e = _lever(rep, "turn" if fam == "claude" else "turn_gpt")
    assert e["level"] == ("L3-ready" if ok else "L2")
    assert all(a["out_gpt"] == (30 if ok else 0) for a in e["arms"])


# ---- S4a: reward check ----------------------------------------------------------------------------------

def _wt(key, ts, outcome="success", rounds=None, last=None, cost=1.0, **k):
    r = {"worktree": True, "branch_key": key, "ts": ts, "cost_usd": cost, "model": CLAUDE, **k}
    if outcome:
        r["outcome"] = outcome
    if rounds is not None:
        r["xval_rounds"] = rounds
        r["xval_last"] = last
    return r


def test_reward_check_review_inside_and_gpt(rc):
    rows = (_rc(6, outcome="success", xval_first="NO-GO") + _rc(5, outcome="success", xval_first="GO")
            + _rc(2, outcome="fail", xval_first="NO-GO") + _rc(1, outcome="partial", xval_first="GO")
            + _rc(3, outcome="success")                                                  # no xval: not counted
            + _rc(2, outcome=None, xval_first="GO")                                      # no inside label
            + _rc(4, outcome=None, xval_first="NO-GO", outcome_out="success", labeler_out=GPT)
            + _rc(1, outcome=None, xval_first="GO", outcome_out="fail", labeler_out=GPT)
            + _rc(3, outcome=None, xval_first="GO", outcome_out="success", labeler_out="it-entra-claude-m-x"))   # judge does not count
    w = rc.reward_check(rows)
    b = w["review"]
    assert b["n"] == 14
    assert b["counts"] == {"success": {"GO": 5, "NO-GO": 6}, "partial": {"GO": 1, "NO-GO": 0}, "fail": {"GO": 0, "NO-GO": 2}}
    lo, hi = rc.jr.wilson(5, 11)
    assert b["success"] == {"go": 5, "n": 11, "share": 0.455, "ci": [round(lo, 3), round(hi, 3)]}
    o = w["review_out"]
    assert o["n"] == 5 and o["counts"]["success"] == {"GO": 0, "NO-GO": 4} and o["counts"]["fail"] == {"GO": 1, "NO-GO": 0}
    assert o["success"]["share"] == 0.0


def test_reward_check_git(rc):
    rows = (_rows(3, git="kept") + _rows(2, git="reverted") + _rows(1, git="no_commit") + _rows(4)
            + _rows(5, outcome="fail", git="kept") + _rows(1, git=SECRET))
    assert rc.reward_check(rows)["git"] == {"no_commit": 1, "not_merged": 0, "reverted": 2, "fixed_later": 0, "kept": 3, "-": 5}


def test_reward_check_chains(rc):
    rows = [
        # chain a: 2 jobs, first success, the widest row says GO after 3 rounds
        _wt("aaaa", 1, "success", 3, "GO", 2.0), _wt("aaaa", 2, "fail", 1, "GO", 3.0),
        # chain b: first fail, last NO-GO
        _wt("bbbb", 5, "fail", 2, "NO-GO", 4.0), _wt("bbbb", 6, "success", cost=1.0),
        # chain c: first success, rounds with no verdict
        _wt("cccc", 1, "success", 1, None, 10.0),
        # not a chain: no round, not a worktree, no key
        _wt("dddd", 1, "success", 0, None, 100.0), _wt("eeee", 1, "success", cost=100.0),
        {**_wt("ffff", 1, "success", 1, "GO", 100.0), "worktree": False}, _wt(None, 1, "success", 1, "GO", 100.0),
    ]
    c = rc.reward_check(rows)["chains"]
    assert c == {"n": 3, "last_go": 1, "last_no_go": 1, "first_label_success": 2, "rounds_median": 2,
                 "usd": 20.0, "usd_per_go": 20.0, "usd_per_label_success": 10.0,
                 "xval_cost_n": 0, "xval_usd_est": 0, "usd_per_go_with_xval": 20.0}


def test_reward_check_division_by_zero_and_empty(rc):
    c = rc.reward_check([_wt("aaaa", 1, "fail", 2, "NO-GO", 5.0)])["chains"]
    assert (c["n"], c["usd"], c["usd_per_go"], c["usd_per_label_success"]) == (1, 5.0, None, None)
    w = rc.reward_check([])
    assert w["chains"] == {"n": 0, "last_go": 0, "last_no_go": 0, "first_label_success": 0, "rounds_median": None,
                           "usd": 0, "usd_per_go": None, "usd_per_label_success": None,
                           "xval_cost_n": 0, "xval_usd_est": 0, "usd_per_go_with_xval": None}
    assert w["review"]["success"] == {"go": 0, "n": 0, "share": None, "ci": None}
    assert all(e["n"] == 0 for e in w["coverage"]) and rc.reward_check(None) == w


def test_reward_check_coverage(rc):
    rows = (_rows(4, turn_arm="turn-steer", git_repo=True, xval_first="GO") + _rows(3, turn_arm="turn-keep", git_repo=False)
            + _rows(2, turn_arm="turn-keep", git_repo="yes", xval_first="BLOCKED") + _rows(5, git_repo=True))
    cov = {e["lever"]: e for e in rc.reward_check(rows)["coverage"]}
    assert set(cov) == {lv["name"] for lv in rc.LEVERS if lv["kind"] == "arm"}
    assert cov["turn"] == {"lever": "turn", "n": 9, "git_repo": 4, "xval_first": 4}


BAD = [10 ** 400, -(10 ** 400), float("inf"), float("nan"), True, [1], {"a": 1}, SECRET, None, -1]


def test_reward_check_bad_rows_never_raise_and_give_no_text(rc):
    rows = [None, 1, "x", []]
    for v in BAD:
        rows.append({k: v for k in ("outcome", "outcome_out", "labeler_out", "xval_first", "xval_last", "xval_rounds", "git",
                                     "git_repo", "worktree", "cwd_key", "branch_key", "cost_usd", "ts", "id", "model", "turn_arm", "route_arm")})
        rows += [_wt("aaaa", 1, rounds=v, last="GO"), _wt("bbbb", v, rounds=1, last=v, cost=v, id=v),
                 _wt(v, 1, rounds=1, last="GO"), {**_wt("cccc", 1, rounds=2, last="GO"), "worktree": v}]
    w = rc.reward_check(rows)
    assert w["chains"]["n"] == 2                     # bbbb, and cccc (worktree True); aaaa has no valid round count
    rep = rc.status(rows, now=2e9)
    for out in (json.dumps(rep, allow_nan=False), rc.format_status(rep)):
        assert "SECRET" not in out and "/srv" not in out
    assert rc.reward_check(rows) == w                # the same rows give the same result


def test_reward_check_in_status_text_and_json(rc, monkeypatch, capsys):
    rows = _rc(3, outcome="success", xval_first="NO-GO", turn_arm="turn-steer") + [_wt("aaaa", 1, "success", 2, "GO", 4.0)]
    rep = rc.status(rows, now=2e9)
    assert rep["reward_check"] == rc.reward_check(rows)
    out = rc.format_status(rep)
    assert "reward check" in out and "success -> GO 0 of 3" in out
    assert "the work of the main session is not counted" in out
    assert out.index("reward check") > out.index("brief_xclass:")
    monkeypatch.setattr(rc.jr, "_read_jsonl", lambda path: rows)
    assert rc.main(["status", "--json", "--no-ledger"]) == 0
    j = json.loads(capsys.readouterr().out)
    assert j["reward_check"]["chains"]["usd_per_go"] == 4.0 and j["reward_check"]["review"]["success"]["n"] == 3


def test_new_fields_do_not_change_levels_next_or_ledger(rc):
    base = _turn(10, 10, 30, 29) + _rows(12, route_arm="worker-test") + [{"pred_xclass": "X2", "xclass": "X2"}] * 3
    extra = [{**r, "xval_last": "GO", "xval_go_round": 2, "git_repo": True, "xval_rounds": 3, "worktree": True,
              "cwd_key": "abcd012345", "branch_key": "abcd012345"} for r in base]
    a, b = rc.status(base, now=2e9), rc.status(extra, now=2e9)
    assert [(e["lever"], e["level"], e["next"]) for e in a["levers"]] == [(e["lever"], e["level"], e["next"]) for e in b["levers"]]
    assert rc.ledger_rows(a, {}, now=2e9) == rc.ledger_rows(b, {}, now=2e9)
    assert a["levers"] == b["levers"]


def test_reward_check_chains_xval_cost_from_the_widest_row(rc):
    rows = [
        # chain a: the widest row (3 rounds) holds the xval cost of all rounds; the row with 1 round is not added
        {**_wt("aaaa", 1, "success", 3, "GO", 2.0), "xval_usd_est": 6.0}, {**_wt("aaaa", 2, "fail", 1, "GO", 3.0), "xval_usd_est": 2.0},
        # chain b: no telemetry, no xval cost
        _wt("bbbb", 5, "fail", 2, "NO-GO", 4.0),
        # chain c: a bad xval cost is not counted
        {**_wt("cccc", 1, "success", 1, "GO", 1.0), "xval_usd_est": -5.0},
    ]
    c = rc.reward_check(rows)["chains"]
    assert (c["usd"], c["usd_per_go"]) == (10.0, 5.0)
    assert (c["xval_cost_n"], c["xval_usd_est"], c["usd_per_go_with_xval"]) == (1, 6.0, 8.0)
    out = "\n".join(rc.format_reward_check(rc.reward_check(rows)))
    assert "chains xval cost (estimate, proxy telemetry): chains with cost 1 of 3  xval usd 6.00  usd/GO with xval 8.00" in out
    for v in BAD:
        assert rc.reward_check([{**_wt("aaaa", 1, "success", 1, "GO", 1.0), "xval_usd_est": v}])["chains"]["xval_usd_est"] == 0


# ---- graded reward and search turns (lever notes) ---------------------------------------------------------

def test_reward_grades_xval_rounds_and_follows_the_source_order(rc):
    x = lambda **k: {"xval_first": k.pop("first", "GO"), **k}   # noqa: E731
    assert rc.reward(x(xval_go_round=1, xval_last="GO")) == 1.0
    assert rc.reward(x(first="NO-GO", xval_go_round=2, xval_last="GO")) == 0.5
    assert rc.reward(x(first="NO-GO", xval_go_round=3, xval_last="GO")) == 0.0
    assert rc.reward(x(xval_go_round=1, xval_last="NO-GO")) == 0.0           # a later round took the GO back
    assert rc.reward(x(first="NO-GO", xval_go_round=None, xval_last="NO-GO")) == 0.0
    assert rc.reward(x(xval_go_round=True, xval_last="GO")) == 0.0           # a bool is no round
    assert rc.reward({"git": "kept", "xval_first": "NO-GO"}) == 1.0           # git comes first
    assert rc.reward({"git": "reverted", "xval_first": "GO", "xval_go_round": 1, "xval_last": "GO"}) == 0.0
    gpt = {"model": "m-claude", "outcome_out": "success", "labeler_out": "it-entra-gpt-6.1-sol/guide-v1"}
    assert rc.reward(gpt) == 1.0 and rc.reward({**gpt, "outcome_out": "partial"}) == 0.0
    assert rc.reward({}) is None and rc.reward({"git": "no_commit"}) is None


def test_status_shows_reward_and_search_turns_for_each_arm(rc):
    rows = [{"id": f"a{i}", "ts": 1e12, "agent": "worker", "notes_arm": "notes-on", "xval_first": "GO", "xval_go_round": 1,
             "xval_last": "GO", "search_turns": i, "model": CLAUDE} for i in range(3)]
    rows += [{"id": "b0", "ts": 1e12, "agent": "worker", "notes_arm": "notes-off", "xval_first": "NO-GO", "xval_go_round": 2,
              "xval_last": "GO", "search_turns": 9, "model": CLAUDE},
             {"id": "b1", "ts": 1e12, "agent": "worker", "notes_arm": "notes-off", "model": CLAUDE}]
    rep = rc.status(rows, now=2e9)
    e = _lever(rep, "notes")
    on, off = e["arms"]
    assert (on["reward_n"], on["reward_mean"], on["search_turns_median"]) == (3, 1.0, 1)
    assert (off["reward_n"], off["reward_mean"], off["search_turns_median"], off["search_n"]) == (1, 0.5, 9, 1)
    assert e["level"] == "L1"                                                  # the level gates did not change
    text = rc.format_status(rep)
    assert "rew" in text and "search" in text
    line = {}
    for ln in text.splitlines():          # the first block is the Claude lever "notes"; notes_gpt comes after it
        if ln.strip().startswith("notes-o"):
            line.setdefault(ln.split()[0], ln.split())
    assert line["notes-on"][-2:] == ["1.000", "1.0"] and line["notes-off"][-2:] == ["0.500", "9.0"]   # the values, not only the heads
    # a median of 2 counts keeps its fraction (xval kd0k P3: 0.5 showed as 0)
    assert "%.1f" % rc.jr._median([0, 1]) == "0.5"


def test_reward_check_ctx_block(rc):
    rows = (_rows(3, xval_rounds=1, xval_first="GO", xval_ctx_arm="ctx-lean", xval_usd_est=0.5)
            + _rows(1, xval_rounds=2, xval_first="NO-GO", xval_ctx_arm="ctx-lean", xval_usd_est=1.5)
            + _rows(2, xval_rounds=1, xval_first=None, xval_ctx_arm="ctx-full")
            + _rows(1, xval_rounds=1, xval_first="GO", xval_ctx_arm="ctx-full", xval_usd_est=2.0)
            + _rows(2, xval_rounds=1, xval_first="GO")                                   # old: no arm -> "-"
            + _rows(1, xval_rounds=1, xval_first="GO", xval_ctx_arm=SECRET)               # bad arm -> "-"
            + _rows(1, xval_rounds=2, xval_first="GO", xval_ctx_arm="mixed")
            + _rows(4, xval_ctx_arm="ctx-lean")                                           # no xval round: not counted
            + _rows(1, xval_rounds=True, xval_ctx_arm="ctx-lean"))                        # bad round count
    b = {e["ctx_arm"]: e for e in rc.reward_check(rows)["ctx"]}
    assert list(b) == ["ctx-full", "ctx-lean", "mixed", "-"]
    assert b["ctx-lean"] == {"ctx_arm": "ctx-lean", "jobs": 4, "reviews": 5, "usd_n": 4, "usd_median": 0.5,
                             "go_share": 0.75, "no_go_share": 0.25, "no_verdict_share": 0.0}
    assert (b["ctx-full"]["jobs"], b["ctx-full"]["usd_median"], b["ctx-full"]["no_verdict_share"]) == (3, 2.0, 0.667)
    assert (b["-"]["jobs"], b["-"]["usd_median"], b["-"]["go_share"]) == (3, None, 1.0)
    out = "\n".join(rc.format_reward_check(rc.reward_check(rows)))
    assert "xval by ctx_arm" in out and "ctx-lean  jobs 4  reviews 5" in out and "SECRET" not in out
    assert rc.reward_check([])["ctx"] == [] and "    none" in rc.format_reward_check(rc.reward_check([]))


def test_shared_key_points_have_no_rsi_proposed_share(rc):
    rows = (_rows(10, model=GPTW, think_arm="think-medium")
            + _rows(10, outcome="fail", model=GPTW, think_arm="think-keep"))
    points = [p for p in rc.rb.POINTS if p[0] in rc.rb.SHARED_KEY and p[0] != "think_gpt"]
    for name, field, arms in points:
        values = {
            "scout_gpt": ["gptmain-scout-haiku", "gptmain-scout-sonnet", "gptmain-scout-inherit"],
            "worker_test_gpt": ["gptmain-worker-sonnet-test", "gptmain-worker-opus"],
        }[name]
        for value in values:
            rows += _rows(10, model=GPTW, route_eligible=True, **{field: value})
    rep = rc.status(rows, now=2e9)
    for name in rc.rb.SHARED_KEY:
        lever = _lever(rep, name)
        assert lever["bandit_state"] == "ok", name
        assert all(a["proposed_share"] is None for a in lever["arms"]), name
    claude = (_rows(10, think_arm="think-medium") + _rows(10, outcome="fail", think_arm="think-keep"))
    assert all(a["proposed_share"] is not None for a in _lever(rc.status(claude, now=2e9), "think")["arms"])


def test_gpt_levers_scope_arms_and_old_rows(rc):
    """Rule d2 levers: scope, arm values; a Claude row is never counted in a *_gpt lever."""
    lv = {x["name"]: x for x in rc.LEVERS}
    assert lv["scout_gpt"]["scope"] == ("scout",) and lv["worker_test_gpt"]["scope"] == ("worker",)
    assert lv["heavy_gpt"]["scope"] == ("worker", "reviewer")
    assert lv["heavy_gpt"]["arms"] == ("gptmain-heavy-opus", "gptmain-heavy-inherit") and lv["heavy_gpt"]["point"] == "heavy_gpt"
    old = (_rows(12, route_arm="worker-opus") + _rows(12, route_arm="worker-inherit") + _rows(12, route_arm="scout-haiku", agent="scout")
           + _rows(12, route_arm="inherit", route_eligible=True) + _rows(12, route_arm="worker-sonnet-test", route_eligible=True))
    rep = rc.status(old, now=2e9)
    for name in ("scout_gpt", "worker_test_gpt", "heavy_gpt"):
        e = _lever(rep, name)
        assert all(a["n"] == 0 for a in e["arms"]), name
        assert e["level"] == "L1"
    rows = _rows(12, route_arm="gptmain-worker-opus") + _rows(12, outcome="fail", route_arm="gptmain-reviewer-inherit")
    e = _lever(rc.status(old + rows, now=2e9), "heavy_gpt")
    assert [a["n"] for a in e["arms"]] == [12, 12] and e["bandit_state"] == "ok"
    assert _lever(rc.status(old + rows, now=2e9), "heavy") == _lever(rep, "heavy")


GPTW = "it-entra-gpt-6.1-sol"
EXP = (("think", "think_arm", "think-medium", "think-keep"), ("turn", "turn_arm", "turn-steer", "turn-keep"),
       ("tool", "tool_arm", "tool-limit", "tool-keep"), ("notes", "notes_arm", "notes-on", "notes-off"))


@pytest.mark.parametrize("lever,field,a,b", EXP)
def test_experiment_levers_follow_the_worker_family(rc, lever, field, a, b):
    """Roadmap 9.3 item 5: the think, turn, tool and notes arms do not look at the model, so one arm holds GPT and
    Claude workers. The lever with no suffix takes Claude workers, `<lever>_gpt` takes GPT workers, a model of no
    known family (also no model) is in no lever. The family is of the job model, not of the parent."""
    claude = (_rows(10, model=CLAUDE, parent_model=GPTW, **{field: a})            # GPT parent, Claude worker
              + _rows(10, outcome="fail", model=CLAUDE, **{field: b}))
    gpt = (_rows(12, outcome="fail", model=GPTW, parent_model=CLAUDE, **{field: a})   # Claude parent, GPT worker
           + _rows(3, model=GPTW, parent_model=GPTW, **{field: b}))
    unknown = _rows(4, model="sonnet", **{field: a}) + _rows(4, model="m-x", **{field: b}) + [{"agent": "worker", "ts": 1e12, field: a, "outcome": "success"}]
    rep = rc.status(claude + gpt + unknown, now=2e9)
    c, g = _lever(rep, lever), _lever(rep, lever + "_gpt")
    assert [(x["arm"], x["n"], x["success"]) for x in c["arms"]] == [(a, 10, 10), (b, 10, 0)]
    assert [(x["arm"], x["n"], x["success"]) for x in g["arms"]] == [(a, 12, 0), (b, 3, 3)]
    assert (c["level"], g["level"]) == ("L2", "L1") and g["next"] == f"need_labelled:{b}:7"
    assert c["field"] == g["field"] == field
    # old Claude rows: the Claude lever is the same with and without the GPT and unknown rows
    assert _lever(rc.status(claude, now=2e9), lever) == c
    if lever == "think":
        assert c["bandit_state"] == "ok" and g["bandit_state"] == "thin"
        assert all(x["proposed_share"] is None for x in g["arms"])
    cov = {e["lever"]: e["n"] for e in rc.reward_check(claude + gpt + unknown)["coverage"]}
    assert (cov[lever], cov[lever + "_gpt"]) == (20, 15)


def test_experiment_levers_ledger_keeps_the_old_names(rc, tmp_path):
    """The Claude levers keep their names: the ledger state of an old lever does not move. Each GPT lever gets its own rows."""
    path = tmp_path / "ledger.jsonl"
    old = _turn(10, 10)
    assert rc.write_ledger(rc.status(old, now=2e9), path, now=2e9) == len(rc.LEVERS)
    mixed = old + _rows(10, model=GPTW, turn_arm="turn-steer") + _rows(10, model=GPTW, turn_arm="turn-keep")
    assert rc.write_ledger(rc.status(mixed, now=2e9), path, now=2e9) == 1             # turn_gpt goes L1 -> L2 only
    last = [json.loads(ln) for ln in path.read_text().splitlines()][-1]
    assert (last["lever"], last["level"], last["arms"]["turn-steer"]["n"]) == ("turn_gpt", "L2", 10)
    rows = [json.loads(ln) for ln in path.read_text().splitlines()]
    assert next(r for r in rows if r["lever"] == "turn")["arms"]["turn-keep"] == {"n": 10, "labelled": 10, "outside": 0}
