"""D19 read-time cost correction (gpt_cost.py)."""
import json

from apex_router import gpt_cost as g
from apex_router import cost_advice

BEFORE = g.D19_CUTOFF_MS - 3_600_000
AFTER = g.D19_CUTOFF_MS + 3_600_000


def meta(model, inp, out, cache, ended=BEFORE, extra_cost=0.0):
    cost = inp * 15e-6 + out * 60e-6 + cache * 1.5e-6 + extra_cost
    return {"id": "j1", "state": "done", "agent": "worker", "ended": ended,
            "argv": ["pi", "--model", model], "usage": {"input": inp, "output": out, "cost": cost}}


def test_gpt_sol_before_cutoff_is_corrected():
    c, flag = g.corrected_cost(meta("it-entra-gpt-6.1-sol", 100, 10_000, 1_000_000))
    assert flag == "d19"
    assert abs(c - (100 * 1.25e-6 + 1_000_000 * 0.125e-6 + 10_000 * 10e-6)) < 1e-9


def test_each_tier_price():
    for tier, (pi, pc, po) in g.NEW.items():
        c, flag = g.corrected_cost(meta(f"it-entra-gpt-6-{tier}", 10, 1000, 200_000))
        assert flag == "d19" and abs(c - (10 * pi + 200_000 * pc + 1000 * po)) < 1e-9


def test_claude_and_new_jobs_unchanged():
    m = meta("it-entra-claude-opus-5-5", 10, 1000, 5000)
    assert g.corrected_cost(m) == (m["usage"]["cost"], "same")
    m = meta("it-entra-gpt-6.1-sol", 10, 1000, 5000, ended=AFTER)
    assert g.corrected_cost(m) == (m["usage"]["cost"], "same")
    m = meta("it-entra-gpt-6.1-sol", 10, 1000, 5000)
    m.pop("ended")
    assert g.corrected_cost(m)[1] == "same"


def test_negative_cache_keeps_stored_cost_and_marks():
    m = meta("it-entra-gpt-6.1-sol", 100, 10_000, 0)
    m["usage"]["cost"] = 0.01                      # below input+output at the placeholder: cache would be negative
    assert g.corrected_cost(m) == (0.01, "kept:negative_cache")


def test_unknown_tier_and_missing_tokens_keep_and_mark():
    m = meta("it-entra-gpt-7-nova", 10, 1000, 5000)
    assert g.corrected_cost(m) == (m["usage"]["cost"], "kept:unknown_tier")
    m = meta("it-entra-gpt-6-luna", 10, 1000, 5000)
    del m["usage"]["input"]
    assert g.corrected_cost(m) == (m["usage"]["cost"], "kept:no_tokens")


def test_zero_job_same():
    m = meta("it-entra-gpt-6-luna", 0, 0, 0)
    assert g.corrected_cost(m) == (0.0, "same")


def test_row_cost_reads_meta_never_writes(tmp_path):
    m = meta("it-entra-gpt-6-astra", 50, 2000, 400_000)
    d = tmp_path / "pi-jobs" / "j1"
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps(m))
    before = (d / "meta.json").read_bytes()
    row = {"id": "j1", "model": "it-entra-gpt-6-astra", "ts": BEFORE, "cost_usd": round(m["usage"]["cost"], 6)}
    c, flag = g.row_cost(row, tmp_path)
    assert flag == "d19" and c < row["cost_usd"]
    assert (d / "meta.json").read_bytes() == before
    assert g.row_cost({**row, "id": "nope"}, tmp_path) == (row["cost_usd"], "kept:no_meta")
    assert g.row_cost({**row, "cost_usd": 9.9}, tmp_path) == (9.9, "same")         # not the usage.cost: keep
    assert g.row_cost({**row, "model": "it-entra-claude-opus-5-5"}, tmp_path)[1] == "same"


def test_cost_advice_uses_correction(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_HOME", str(tmp_path))
    rows = []
    for i in range(8):
        m = meta("it-entra-gpt-6.1-sol", 10, 1000, 400_000 + i)
        m["id"] = f"j{i}"
        d = tmp_path / "pi-jobs" / m["id"]
        d.mkdir(parents=True)
        (d / "meta.json").write_text(json.dumps(m))
        rows.append({"id": m["id"], "state": "done", "agent": "worker", "model": "it-entra-gpt-6.1-sol", "thinking": "high",
                     "ts": BEFORE, "cost_usd": m["usage"]["cost"]})
    a = cost_advice.advice("worker", "it-entra-gpt-6.1-sol", "high", rows=rows)
    assert a["advice"] and a["p75"] < 1.0           # placeholder cost is about 0.6+; new price about 0.06
    assert a["p75"] < max(r["cost_usd"] for r in rows) / 5


def test_job_record_run_row_of_old_gpt_job_is_corrected():
    """xval dcz0 P2: the run-backed branch must not keep the placeholder cost."""
    from apex_router import job_record as jr
    m = meta("it-entra-gpt-6.1-sol", 100, 10_000, 1_000_000)
    want = 100 * 1.25e-6 + 1_000_000 * 0.125e-6 + 10_000 * 10e-6
    run = {"model": "it-entra-gpt-6.1-sol", "cost_usd": m["usage"]["cost"]}
    assert abs(jr._d19_row_cost(run, m) - want) < 1e-9
    assert abs(jr._d19_row_cost(None, m) - want) < 1e-9
    xval_run = {"model": "it-entra-gpt-6.1-sol", "cost_usd": 0.5}             # own cost source: kept
    assert jr._d19_row_cost(xval_run, m) == 0.5


def test_numeric_string_cost_is_kept():
    """xval dcz0 P2: usage.cost "2.5" stays 2.5 for Claude and new GPT jobs."""
    from apex_router import job_record as jr
    c = {"id": "j", "ended": BEFORE, "argv": ["pi", "--model", "it-entra-claude-opus-5-5"],
         "usage": {"input": 1, "output": 1, "cost": "2.5"}}
    assert jr._d19_row_cost(None, c) == 2.5
    n = {"id": "j", "ended": AFTER, "argv": ["pi", "--model", "it-entra-gpt-6.1-sol"],
         "usage": {"input": 1, "output": 1, "cost": "2.5"}}
    assert jr._d19_row_cost(None, n) == 2.5
    assert g.corrected_cost(n) == (2.5, "same")
