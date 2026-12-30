"""route_bandit: Thompson sampling proposal from the job record. Report only, numbers and tokens only."""
from __future__ import annotations

import importlib
import json

import pytest

TABLE = {"scout_haiku": 0.34, "scout_sonnet": 0.5, "worker_sonnet_test": 0.5, "heavy_opus": 0.5, "worker_think_medium": 0.5}
JUDGE = "m-judge/guide-v1"


@pytest.fixture
def rb(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_HOME", str(tmp_path / "apex"))
    monkeypatch.setenv("APEX_MODEL_REGISTRY", str(tmp_path / "no-models.json"))
    import apex_router.job_record as jr
    importlib.reload(jr)
    import apex_router.route_bandit as mod
    return importlib.reload(mod)


def _rows(ok: int, bad: int, model: str = "it-entra-claude-m-x", labeler: str = JUDGE, ts: float = 1e12, **fields) -> list[dict]:
    out = [{"agent": "worker", "model": model, "labeler": labeler, "ts": ts, "outcome": "success", **fields} for _ in range(ok)]
    out += [{"agent": "worker", "model": model, "labeler": labeler, "ts": ts, "outcome": "fail", **fields} for _ in range(bad)]
    return out


def _point(rep, name):
    return next(p for p in rep["points"] if p["point"] == name)


def _val(p, field):
    return next(v for v in p["values"] if v["field"] == field)


def test_scout_three_arms_fields(rb):
    rows = (_rows(19, 1, route_arm="scout-haiku", agent="scout") + _rows(10, 10, route_arm="scout-sonnet", agent="scout")
            + _rows(10, 10, route_arm="scout-inherit", agent="scout"))
    p = _point(rb.propose(rows, TABLE, draws=4000), "scout")
    assert p["state"] == "ok" and [a["labelled"] for a in p["arms"]] == [20, 20, 20]
    sh = [a["share"] for a in p["arms"]]
    assert abs(sum(sh) - 1) < 1e-3 and sh[0] > 0.7 and min(sh) >= 0.1 - 1e-9
    assert _val(p, "scout_haiku")["proposed"] == round(sh[0], 3)
    assert abs(_val(p, "scout_sonnet")["proposed"] - sh[1] / (1 - sh[0])) < 2e-3
    assert _val(p, "scout_haiku")["current"] == 0.34


def test_worker_test_point(rb):
    rows = (_rows(18, 2, route_arm="worker-sonnet-test", route_eligible=True)
            + _rows(5, 15, route_arm="worker-opus", route_eligible=True) + _rows(5, 5, route_arm="inherit", route_eligible=True)
            + _rows(50, 0, route_arm="inherit", route_eligible=False)          # not eligible: not in the point
            + _rows(50, 0, route_arm="inherit", route_eligible=True, agent="reviewer"))
    p = _point(rb.propose(rows, TABLE, draws=4000), "worker_test")
    assert [a["n"] for a in p["arms"]] == [20, 30] and p["state"] == "ok"
    assert _val(p, "worker_sonnet_test")["proposed"] > 0.85


def test_heavy_and_think_points(rb):
    rows = (_rows(5, 15, route_arm="worker-opus") + _rows(5, 5, route_arm="reviewer-opus")
            + _rows(18, 2, route_arm="worker-inherit") + _rows(9, 1, route_arm="reviewer-inherit")
            + _rows(10, 10, think_arm="think-medium") + _rows(10, 10, think_arm="think-keep"))
    rep = rb.propose(rows, TABLE, draws=4000)
    heavy = _point(rep, "heavy")
    assert [a["n"] for a in heavy["arms"]] == [30, 30] and _val(heavy, "heavy_opus")["proposed"] < 0.2
    think = _point(rep, "think")
    assert [a["n"] for a in think["arms"]] == [20, 20]
    # equal posteriors and a margin: the cheaper arm wins most draws
    assert _val(think, "worker_think_medium")["proposed"] > 0.55


def test_margin_moves_traffic_to_the_cheap_arm(rb):
    rows = _rows(14, 6, think_arm="think-medium") + _rows(16, 4, think_arm="think-keep")
    lo = _val(_point(rb.propose(rows, TABLE, margin=0.0, draws=4000), "think"), "worker_think_medium")["proposed"]
    hi = _val(_point(rb.propose(rows, TABLE, margin=0.3, draws=4000), "think"), "worker_think_medium")["proposed"]
    assert hi > lo


def test_floor_keeps_traffic(rb):
    rows = _rows(0, 30, think_arm="think-medium") + _rows(30, 0, think_arm="think-keep")
    p = _point(rb.propose(rows, TABLE, floor=0.1, draws=2000), "think")
    assert p["arms"][0]["raw"] == 0 and p["arms"][0]["share"] == 0.1 and p["arms"][1]["share"] == 0.9
    p0 = _point(rb.propose(rows, TABLE, floor=0.0, draws=2000), "think")
    assert _val(p0, "worker_think_medium")["proposed"] == 0
    with pytest.raises(ValueError):
        rb.propose(rows, TABLE, floor=0.4)
    with pytest.raises(ValueError):
        rb.propose(rows, TABLE, margin=-0.1)


def test_thin_keeps_current(rb):
    rows = _rows(9, 0, think_arm="think-medium") + _rows(0, 30, think_arm="think-keep") + [
        {"think_arm": "think-medium", "agent": "worker", "ts": 1e12, "model": "it-entra-claude-m-x"}]   # no label: in n, not in the posterior
    p = _point(rb.propose(rows, TABLE, draws=2000), "think")
    assert p["state"] == "thin" and p["arms"][0]["n"] == 10 and p["arms"][0]["labelled"] == 9
    v = _val(p, "worker_think_medium")
    assert v["proposed"] == v["current"] == 0.5 and v["sampled"] > 0.5
    assert _point(rb.propose(rows, TABLE, min_n=9, draws=500), "think")["state"] == "ok"
    # thin wins over same_judge
    rows2 = rows + _rows(1, 0, model="it-entra-claude-judge", labeler="it-entra-claude-judge/guide-v1", think_arm="think-keep")
    assert _point(rb.propose(rows2, TABLE, draws=500), "think")["state"] == "thin"


def test_same_judge_keeps_current(rb):
    rows = (_rows(20, 0, model="m-judge", route_arm="scout-haiku", agent="scout")
            + _rows(10, 10, route_arm="scout-sonnet", agent="scout") + _rows(10, 10, route_arm="scout-inherit", agent="scout"))
    p = _point(rb.propose(rows, TABLE, draws=2000), "scout")
    assert p["state"] == "same_judge"
    assert _val(p, "scout_haiku")["proposed"] == 0.34 and _val(p, "scout_sonnet")["proposed"] == 0.5
    # an unlabelled row of the judge model does not count
    rows = [r for r in rows if r["model"] != "m-judge"] + _rows(20, 0, route_arm="scout-haiku", agent="scout") + [
        {"agent": "scout", "route_arm": "scout-haiku", "model": "m-judge", "labeler": JUDGE, "ts": 1e12}]
    assert _point(rb.propose(rows, TABLE, draws=500), "scout")["state"] == "ok"


@pytest.mark.parametrize("field,value", [("labeler", "m-judge/guide-v1/think"), ("labeler", None), ("labeler", ["m-other"]),
                                         ("labeler", "a sentence with text/x"), ("labeler", "m-other/this is a sentence"),
                                         ("labeler", "m-other/guide-v1/"), ("labeler", "m-other/a/b/c/d"), ("labeler", ""),
                                         ("model", None), ("model", ["it-entra-claude-m-x"])])
def test_same_judge_is_fail_closed(rb, field, value):
    """A labeler with two "/" (the think variant), or a row that does not prove another judge, gives same_judge."""
    model = "m-judge" if field == "labeler" and isinstance(value, str) and value.startswith("m-judge") else "it-entra-claude-m-x"
    hot = [dict(r, model=model) | {field: value} for r in _rows(20, 0, route_arm="scout-haiku", agent="scout")]
    rows = hot + _rows(10, 10, route_arm="scout-sonnet", agent="scout") + _rows(10, 10, route_arm="scout-inherit", agent="scout")
    rep = rb.propose(rows, TABLE, draws=500)
    p = _point(rep, "scout")
    assert p["state"] == "same_judge" and _val(p, "scout_haiku")["proposed"] == 0.34
    assert "sentence" not in json.dumps(rep) + rb.format_proposal(rep)


def test_a_model_id_with_a_slash_is_still_the_same_judge(rb):
    rows = (_rows(20, 0, model="prov/m-judge", labeler="prov/m-judge/guide-v1", route_arm="scout-haiku", agent="scout")
            + _rows(10, 10, labeler="prov/m-judge/guide-v1", route_arm="scout-sonnet", agent="scout")
            + _rows(10, 10, labeler="prov/m-judge/guide-v1", route_arm="scout-inherit", agent="scout"))
    assert _point(rb.propose(rows, TABLE, draws=500), "scout")["state"] == "same_judge"
    other = [dict(r, model="prov/m-other") for r in rows]          # each row proves another judge, also the think variant
    assert _point(rb.propose(other, TABLE, draws=500), "scout")["state"] == "ok"
    think = [dict(r, labeler="m-judge/guide-v1/think") for r in _rows(10, 10, route_arm="scout-haiku", agent="scout")]
    assert not any(rb._same_judge(r) for r in think)


@pytest.mark.parametrize("since", [float("nan"), float("inf"), -1.0])
def test_a_bad_since_value_is_refused(rb, since, capsys, monkeypatch):
    with pytest.raises(ValueError):
        rb.propose([], TABLE, since_days=since)
    assert rb.main(["--since", str(since), "--json"]) == 2
    assert capsys.readouterr().out == ""


def test_seed_gives_the_same_result(rb):
    rows = _rows(12, 8, think_arm="think-medium") + _rows(13, 7, think_arm="think-keep")
    a = rb.propose(rows, TABLE, draws=3000, now=2e9)
    b = rb.propose(rows, TABLE, draws=3000, now=2e9)
    c = rb.propose(rows, TABLE, draws=3000, now=2e9, seed=7)
    assert a == b and a != c


def test_since_and_missing_table(rb):
    rows = _rows(5, 5, think_arm="think-medium", ts=1_000_000_000_000) + _rows(5, 5, think_arm="think-medium", ts=1_999_000_000_000)
    rep = rb.propose(rows, None, since_days=30, now=2e9, draws=100)
    assert rep["jobs"] == 10 and _val(_point(rep, "think"), "worker_think_medium")["current"] is None
    rep = rb.propose(rows, {"heavy_opus": "0.5", "worker_think_medium": 2}, draws=100)
    assert _val(_point(rep, "heavy"), "heavy_opus")["current"] is None
    assert _val(_point(rep, "think"), "worker_think_medium")["current"] is None


def test_bad_rows_give_no_text_and_no_throw(rb):
    bad = [{"route_arm": "PRIVATE-X fix the parser", "outcome": "success", "ts": "x"},
           {"route_arm": ["scout-haiku"], "outcome": ["success"], "model": {"a": 1}, "labeler": 5},
           {"think_arm": "think-medium", "outcome": "PRIVATE-Y", "model": "/srv/x.txt", "labeler": "PRIVATE-Z words here"},
           {"route_arm": "scout-haiku", "outcome": "success", "model": "m/x/y", "labeler": None, "ts": float("nan")},
           {"agent": "worker", "route_eligible": "true", "route_arm": "inherit", "outcome": "fail"},
           "not a row", None, 5]
    rep = rb.propose(bad, TABLE, draws=200)
    text = json.dumps(rep) + rb.format_proposal(rep)
    assert "PRIVATE" not in text and "parser" not in text and "srv" not in text and "not a row" not in text
    assert rep["jobs"] == 5
    assert _point(rep, "scout")["arms"][0]["n"] == 1 and _point(rep, "scout")["state"] == "thin"
    think = _point(rep, "think")["arms"][0]
    assert (think["n"], think["labelled"]) == (0, 0)                 # a model of no known family is in no think point
    assert _point(rep, "worker_test")["arms"][1]["n"] == 0        # "true" as a string is not eligible


def test_cli_reads_the_record_and_writes_no_file(rb, capsys, tmp_path):
    rb.jr.LABELS.mkdir(parents=True, exist_ok=True)
    rows = _rows(3, 1, think_arm="think-medium") + _rows(2, 2, think_arm="think-keep")
    rb.jr.OUT.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    before = sorted(p.name for p in (tmp_path / "apex").rglob("*"))
    assert rb.main([]) == 0
    out = capsys.readouterr().out
    assert "route bandit: 8 jobs" in out and "think: state thin" in out and "report only" in out
    assert rb.main(["--json", "--min-n", "2", "--margin", "0.1", "--floor", "0.05", "--since", "100000"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["min_n"] == 2 and rep["floor"] == 0.05 and _point(rep, "think")["state"] == "ok"
    assert rb.main(["--floor", "0.5"]) == 2
    assert sorted(p.name for p in (tmp_path / "apex").rglob("*")) == before


def test_top_level_cli_dispatch(rb, capsys):
    from apex_router import cli
    assert cli.main(["route-bandit", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert [p["point"] for p in rep["points"]] == ["scout", "worker_test", "heavy", "think", "scout_gpt", "worker_test_gpt", "heavy_gpt",
                                                   "think_gpt"]


GPT_TABLE = {**TABLE, "gpt_heavy_opus": 0.5}


def test_gpt_points_count_only_gptmain_rows(rb):
    """Rule d2 (GPT main session): the *_gpt points take only gptmain-* arms; old Claude rows are not counted."""
    old = (_rows(10, 10, route_arm="scout-haiku", agent="scout") + _rows(10, 10, route_arm="scout-inherit", agent="scout")
           + _rows(10, 10, route_arm="worker-sonnet-test", route_eligible=True)
           + _rows(10, 10, route_arm="inherit", route_eligible=True) + _rows(10, 10, route_arm="worker-opus", route_eligible=True)
           + _rows(10, 10, route_arm="reviewer-opus") + _rows(10, 10, route_arm="reviewer-inherit")
           + _rows(10, 10, route_arm="inherit-other") + _rows(10, 10, route_arm="inherit"))
    rep = rb.propose(old, GPT_TABLE, draws=200)
    for name in ("scout_gpt", "worker_test_gpt", "heavy_gpt"):
        assert all(a["n"] == 0 for a in _point(rep, name)["arms"]), name
    new = (_rows(3, 1, route_arm="gptmain-scout-haiku", agent="scout") + _rows(2, 0, route_arm="gptmain-scout-sonnet", agent="scout")
           + _rows(1, 1, route_arm="gptmain-scout-inherit", agent="scout")
           + _rows(4, 0, route_arm="gptmain-worker-sonnet-test", route_eligible=True)
           + _rows(1, 1, route_arm="gptmain-worker-opus", route_eligible=True) + _rows(1, 0, route_arm="gptmain-worker-inherit", route_eligible=True)
           + _rows(2, 0, route_arm="gptmain-worker-opus", route_eligible=False) + _rows(1, 0, route_arm="gptmain-reviewer-opus")
           + _rows(0, 2, route_arm="gptmain-reviewer-inherit") + _rows(5, 0, route_arm="gptmain-inherit"))
    rep2 = rb.propose(old + new, GPT_TABLE, draws=200)
    assert [a["n"] for a in _point(rep2, "scout_gpt")["arms"]] == [4, 2, 2]
    assert [a["n"] for a in _point(rep2, "worker_test_gpt")["arms"]] == [4, 3]
    assert [a["n"] for a in _point(rep2, "heavy_gpt")["arms"]] == [5, 3]
    assert [a["arm"] for a in _point(rep2, "heavy_gpt")["arms"]] == ["gptmain-heavy-opus", "gptmain-heavy-inherit"]
    # the old points do not count the gptmain rows, and their numbers stay the same (new points come after them)
    for name in ("scout", "worker_test", "heavy", "think"):
        assert _point(rep2, name) == _point(rep, name), name


def test_gpt_points_propose_only_gpt_heavy_opus(rb):
    rows = (_rows(19, 1, route_arm="gptmain-scout-haiku", agent="scout") + _rows(10, 10, route_arm="gptmain-scout-sonnet", agent="scout")
            + _rows(10, 10, route_arm="gptmain-scout-inherit", agent="scout")
            + _rows(18, 2, route_arm="gptmain-worker-sonnet-test", route_eligible=True)
            + _rows(5, 15, route_arm="gptmain-worker-opus", route_eligible=True)
            + _rows(5, 15, route_arm="gptmain-worker-opus") + _rows(5, 5, route_arm="gptmain-reviewer-opus")
            + _rows(18, 2, route_arm="gptmain-worker-inherit") + _rows(9, 1, route_arm="gptmain-reviewer-inherit"))
    rep = rb.propose(rows, GPT_TABLE, draws=4000)
    for name in ("scout_gpt", "worker_test_gpt"):
        p = _point(rep, name)
        assert p["state"] == "ok" and p["values"] == [], name      # shared table key: no proposal
    h = _point(rep, "heavy_gpt")
    assert h["state"] == "ok" and [v["field"] for v in h["values"]] == ["gpt_heavy_opus"]
    assert _val(h, "gpt_heavy_opus")["current"] == 0.5 and _val(h, "gpt_heavy_opus")["proposed"] < 0.2
    # the Claude point heavy keeps its own key and has no data here
    assert _val(_point(rep, "heavy"), "heavy_opus")["proposed"] == 0.5
    # a table without the key: current None, and a thin point keeps current
    assert _val(_point(rb.propose(rows, TABLE, draws=200), "heavy_gpt"), "gpt_heavy_opus")["current"] is None
    thin = rb.propose(_rows(1, 0, route_arm="gptmain-reviewer-opus"), GPT_TABLE, draws=200)
    assert _val(_point(thin, "heavy_gpt"), "gpt_heavy_opus")["proposed"] == 0.5
    text = rb.format_proposal(rep)
    assert "scout_gpt: state ok" in text and "no proposal: the table key is shared" in text and "gpt_heavy_opus" in text


GPTW, CLAUDEW = "it-entra-gpt-6.1-sol", "it-entra-claude-opus-5-5"


def test_think_point_follows_the_worker_family_not_the_parent(rb):
    """Roadmap 9.3 item 5: the think arm holds GPT and Claude workers. The point "think" takes Claude workers only,
    "think_gpt" takes GPT workers only, a model of no known family is in no point. The parent model does not count."""
    claude = (_rows(10, 0, model=CLAUDEW, think_arm="think-medium", parent_model=GPTW)       # GPT parent, Claude worker
              + _rows(0, 10, model=CLAUDEW, think_arm="think-keep"))
    gpt = (_rows(0, 10, model=GPTW, think_arm="think-medium", parent_model="it-entra-claude-fable-5-2")   # Claude parent, GPT worker
           + _rows(10, 0, model=GPTW, think_arm="think-keep", parent_model=GPTW))
    unknown = _rows(5, 5, model="sonnet", think_arm="think-medium") + _rows(5, 5, model="m-x", think_arm="think-keep")
    rep = rb.propose(claude + gpt + unknown, TABLE, draws=4000)
    th, tg = _point(rep, "think"), _point(rep, "think_gpt")
    assert [a["n"] for a in th["arms"]] == [10, 10] and [a["success"] for a in th["arms"]] == [10, 0]
    assert [a["n"] for a in tg["arms"]] == [10, 10] and [a["success"] for a in tg["arms"]] == [0, 10]
    assert [a["arm"] for a in tg["arms"]] == ["think-medium", "think-keep"]
    assert th["state"] == "ok" and _val(th, "worker_think_medium")["proposed"] > 0.8   # the Claude data only
    assert tg["state"] == "ok" and tg["values"] == []          # one table key for both families: no GPT proposal
    # old Claude rows: the Claude point is the same with and without the GPT and unknown rows (think_gpt comes last)
    assert _point(rb.propose(claude, TABLE, draws=4000), "think") == th
    for name in ("scout", "worker_test", "heavy", "scout_gpt", "worker_test_gpt", "heavy_gpt"):
        assert _point(rb.propose(claude, TABLE, draws=4000), name) == _point(rep, name), name
    assert "think_gpt: state ok" in rb.format_proposal(rep)
