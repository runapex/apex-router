"""wave2_score: each Wave 2 measure from fixture files; a missing source gives no data; the command writes nothing."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from apex_router import wave2_score as ws

T0 = 1_800_000_000.0                 # deploy
RESTART = T0 + 3600                  # proxy restart
NOW = T0 + 86400                     # end of the after window (1 day)
B = T0 - 2 * 86400                   # a time in the before window
A = T0 + 2 * 3600                    # a time in the after window (after the restart too)
OLD = T0 - 30 * 86400                # outside the window


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def job_id(t: float, suffix: str = "abcd") -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + suffix


def write_jsonl(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows))
    os.utime(path, (NOW, NOW))          # the reader skips a file not written since the window start


def paths(tmp: Path) -> ws.Paths:
    return ws.Paths(tmp / "apex" / "telemetry.jsonl", tmp / "sessions", tmp / "router")


def run(tmp: Path) -> dict:
    return ws.score(paths(tmp), now=NOW, days=7, deploy=T0, restart=RESTART)


def row(res: dict, item: str, measure: str) -> dict:
    hit = [r for r in res["rows"] if r["item"] == item and r["measure"] == measure]
    assert len(hit) == 1, (item, measure, [(r["item"], r["measure"]) for r in res["rows"]])
    return hit[0]


# ---- session fixture helpers ----------------------------------------------------------------------------------------
class Session:
    def __init__(self):
        self.rows = [{"type": "session", "id": "s", "timestamp": iso(B - 3600)}]
        self.k = 0

    def _id(self) -> str:
        self.k += 1
        return f"e{self.k}"

    def assistant(self, t, stop="toolUse", error=None, model="m1", calls=()):
        content = [{"type": "toolCall", "id": cid, "name": "bash", "arguments": {"command": cmd}} for cid, cmd in calls]
        msg = {"role": "assistant", "content": content, "model": model, "stopReason": stop}
        if error:
            msg["errorMessage"] = error
        self.rows.append({"type": "message", "id": self._id(), "timestamp": iso(t), "message": msg})

    def bash(self, t, command, text, is_error=False):
        cid = f"c{self.k}"
        self.assistant(t, calls=[(cid, command)])
        self.rows.append({"type": "message", "id": self._id(), "timestamp": iso(t + 1), "message": {
            "role": "toolResult", "toolCallId": cid, "toolName": "bash", "isError": is_error,
            "content": [{"type": "text", "text": text}]}})

    def user(self, t, text):
        self.rows.append({"type": "message", "id": self._id(), "timestamp": iso(t),
                          "message": {"role": "user", "content": [{"type": "text", "text": text}]}})

    def compaction(self, t):
        self.rows.append({"type": "compaction", "id": self._id(), "timestamp": iso(t), "summary": "x"})

    def handoff(self, t):
        self.rows.append({"type": "custom", "customType": "apex-handoff", "id": self._id(), "timestamp": iso(t), "data": {}})

    def save(self, path: Path):
        write_jsonl(path, self.rows)
        os.utime(path, (NOW, NOW))


# ---- W2 ---------------------------------------------------------------------------------------------------------------
DNS_MSG = "[Errno 8] nodename nor servname provided, or not known"
E502 = '502 {"error":"apex upstream unreachable"}'


def tele(ts, cause=None, msg="", hold=None, total_ms=1000.0, model="m1", err=True):
    return {"ts": ts, "model_requested": model, "is_error": err, "error_cause": cause, "total_ms": total_ms,
            "transport_detail": {"errno": None, "message": msg, "chain": ["ConnectError"]} if msg else None,
            "network_hold_end": hold}


def test_w2_proxy_rates_and_pi_join(tmp_path):
    tdir = tmp_path / "apex"
    write_jsonl(tdir / "telemetry.jsonl.7", [
        tele(B, "ConnectError", DNS_MSG), tele(B + 10, "ConnectError", DNS_MSG),
        tele(B + 100, "HeaderTimeout", "no response header in 180s", total_ms=180000.0),
        tele(OLD, "ConnectError", DNS_MSG),                     # outside the window
        tele(T0 + 60, "ConnectError", DNS_MSG),                  # after the deploy, before the restart: before
        "not json",
    ])
    write_jsonl(tdir / "telemetry.jsonl", [
        {"ev": "hb", "ts": A}, tele(A, err=False, hold="recovered"), tele(A + 5, "ConnectError", DNS_MSG)])
    write_jsonl(tdir / "telemetry.jsonl.pre-v2-bak", [tele(A, "ConnectError", DNS_MSG)])   # not a generation
    s = Session()
    s.assistant(B + 1, stop="error", error=E502)                 # joins the DNS row at B (end B + 1)
    s.assistant(B + 100 + 180, stop="error", error=E502)         # joins the header stall
    s.assistant(B + 500, stop="error", error=E502)               # no telemetry row: counted, not classed
    s.assistant(B + 600, stop="error", error="terminated")       # not a 502
    for k in range(6):
        s.assistant(A + k)
    s.save(tmp_path / "sessions" / "cwd" / "s1.jsonl")
    res = run(tmp_path)
    dns = row(res, "W2", "proxy DNS 502 per day")
    assert (dns["n_before"], dns["n_after"]) == (3, 1)
    assert dns["before"] == round(3 / 7, 3) and dns["after"] == round(1 / ((NOW - RESTART) / 86400), 3)
    stall = row(res, "W2", "proxy header stall per day")
    assert (stall["n_before"], stall["n_after"]) == (1, 0) and stall["verdict"] == "too few"
    held = row(res, "W2", "proxy DNS hold recovered per day")
    assert (held["n_before"], held["n_after"]) == (0, 1) and held["better"] is None
    pi = row(res, "W2", "pi 502 per 1k turns")
    assert (pi["n_before"], pi["n_after"]) == (4, 6)
    assert pi["before"] == 750.0 and pi["after"] == 0.0 and pi["verdict"] == "too few"
    assert row(res, "W2", "pi 502 DNS per 1k turns")["before"] == 250.0
    assert row(res, "W2", "pi 502 header stall per 1k turns")["before"] == 250.0


def test_w2_join_needs_same_model(tmp_path):
    write_jsonl(tmp_path / "apex" / "telemetry.jsonl", [tele(B, "ConnectError", DNS_MSG, model="other")])
    s = Session()
    s.assistant(B + 1, stop="error", error=E502, model="m1")
    s.save(tmp_path / "sessions" / "c" / "s.jsonl")
    res = run(tmp_path)
    assert row(res, "W2", "pi 502 per 1k turns")["before"] == 1000.0
    assert row(res, "W2", "pi 502 DNS per 1k turns")["before"] == 0.0


# ---- W3 ---------------------------------------------------------------------------------------------------------------
def test_masked_detector_matches_ts_cases():
    for marker in ("Traceback (most recent call last):", "fatal: bad ref", "error: bad input",
                   "cat: /nonexistent_zz: No such file or directory", "bash: foo: command not found"):
        assert ws.masked_failure("build | tail -1", True, f"ok\n{marker}\n"), marker
    assert not ws.masked_failure("build", True, "error: bad")
    assert not ws.masked_failure("build | tail -1", False, "error: bad")
    assert not ws.masked_failure("build | tail -1", True, "prefix error: bad")
    assert not ws.masked_failure("build | tail -1", True, "ERROR: test text")
    assert not ws.masked_failure(None, True, "error: bad")
    assert not ws.masked_failure("printf 'error: literal | character\\n'", True, "error: literal | character")
    assert not ws.masked_failure("printf 'error: handled failure\\n'; false || true", True, "error: handled failure")
    for cmd in ("rg error: . | head", "grep fatal: log | tail", "git grep Traceback | head", "X=1 rg error . | head",
                "cat build.log | grep '^error:'", "tail -n 40 app.log | head"):
        assert ws.has_search_first_stage(cmd), cmd
    assert not ws.has_search_first_stage("echo error: | head")
    assert ws.has_search_first_stage("cd repo && grep '^error:' log | head")
    assert ws.masked_failure("make 2>&1 | tail -20", True, "src/a.c:1: warning\nerror: build failed")
    assert ws.pipelines('echo "a \\"b|c\\""') == []
    assert ws.pipelines("echo x >| out; printf 'error: y\\n'") == []
    assert ws.pipelines("case $x in a|b) echo error: z;; esac") == []
    assert ws.pipelines("a | b || c; d |& e") == [["a", "b"], ["d", "e"]]


def test_w3_warnings_and_fixes(tmp_path):
    s = Session()
    s.bash(B, "make | tail -3", "fatal: x")                      # before: 5 masked, no warning, 1 fix
    s.bash(B + 10, "set -o pipefail; make | tail -3", "fatal: x", is_error=True)
    for k in range(3):
        s.bash(B + 20 + k, "ls | head", "a\nb")                  # clean
    for k in range(1, 5):
        s.bash(B + 100 * k, "make | tail -3", "fatal: x")
    w = ws.MASKED_PIPE_WARNING
    for k in range(5):                                           # after: 5 masked with the warning, 2 fixes
        s.bash(A + 100 * k, "pytest -q | tail -2", f"error: boom\n{w}")
        if k < 2:
            s.bash(A + 100 * k + 50, "pytest -q", "1 failed", is_error=True)
    s.bash(A + 900, "cat x.py | head", f"x = '{w}'")             # quoted warning, reader stage: not counted
    s.save(tmp_path / "sessions" / "c" / "s.jsonl")
    res = run(tmp_path)
    per_k = row(res, "W3", "masked results per 1k bash")
    assert (per_k["n_before"], per_k["n_after"]) == (9, 8)
    assert per_k["before"] == round(1000 * 5 / 9, 3) and per_k["after"] == 625.0
    warned = row(res, "W3", "masked results with warning")
    assert (warned["before"], warned["after"], warned["verdict"]) == (0.0, 1.0, "better")
    fix = row(res, "W3", "fix after masked result")
    assert fix["before"] == 0.2 and fix["after"] == 0.4 and fix["verdict"] == "better"


# ---- C1-C4 ------------------------------------------------------------------------------------------------------------
def crow(ts, **kw):
    return {"ts": int(ts * 1000), "v": 1, "reason": kw.pop("reason", "threshold"), "path": "p3-replay", **kw}


def test_compaction_rows_facts_and_repeats(tmp_path):
    comp = tmp_path / "router" / "pi-compact"
    old = [crow(B + k, ledger_dropped=10, missed={"rule": 2}) for k in range(5)]
    new = [crow(A + k, ledger_dropped=4, ledger_dropped_by={"id": 4}, facts_added=4, protected_ceiling=2000,
                missed={"rule": 1}) for k in range(4)]
    new.append(crow(A + 9, reason="cold", ledger_dropped=3, ledger_dropped_by={"id": 2, "rule": 1}, facts_error=True,
                    protected_ceiling=2000, missed={"rule": 0}))
    write_jsonl(comp / "2026-12-28-1.jsonl", old + [crow(OLD, ledger_dropped=99), {"ts": int(B * 1000), "path": "off"}])
    write_jsonl(comp / "2026-12-29-1.jsonl", new)
    facts = tmp_path / "router" / "pi-compact-facts"
    facts.mkdir(parents=True)
    (facts / "s1.md").write_text("# apex-compact session facts\n\nhead\n\n- I1 id [entry a]: x\n- I2 id [entry b]: y\n")
    os.utime(facts / "s1.md", (A, A))
    (facts / "s0.md").write_text("- I0 id [entry z]: old\n")
    os.utime(facts / "s0.md", (B, B))
    s = Session()
    fact = "the target branch of the PR is dev and the reviewer is joel"
    s.user(B, f"{fact}\nshort")
    s.compaction(B + 10)
    s.user(B + 20, "a new long line that the owner did not write before at all")
    s.compaction(A)
    s.user(A + 10, f"again: \n{fact.upper()}\n")
    s.handoff(A + 20)
    s.bash(A + 30, "grep -n -i -F 'x' ~/.apex-router/pi-compact-facts/s1.md", "- I1 id")
    s.save(tmp_path / "sessions" / "c" / "s.jsonl")
    res = run(tmp_path)
    d = row(res, "C1", "items dropped per compaction")
    assert (d["before"], d["after"], d["n_before"], d["n_after"]) == (10.0, 3.8, 5, 5) and d["verdict"] == "info"
    assert row(res, "C1", "items dropped with no copy per compaction")["after"] == 0.6
    p = row(res, "C1", "rules+NO-GO dropped per compaction")
    assert p["before"] is None and p["after"] == 0.2 and p["verdict"] == "no data"
    assert row(res, "C1", "compactions by the new code")["after"] == 1.0
    assert row(res, "C2", "cold-start share")["after"] == 0.2
    assert row(res, "C4", "rules missed by the summary per compaction")["before"] == 2.0
    f = row(res, "C1", "facts file items")
    assert (f["before"], f["after"], f["n_after"]) == (None, 2, 1)
    assert (row(res, "C3", "handoff seeds")["before"], row(res, "C3", "handoff seeds")["after"]) == (0, 1)
    assert row(res, "C1", "facts file lookups (bash)")["after"] == 1.0
    rep = row(res, "C1-C3", "repeated owner facts per compaction")
    assert (rep["before"], rep["after"], rep["n_before"], rep["n_after"]) == (0.0, 1.0, 1, 1)


# ---- M1-M2 ------------------------------------------------------------------------------------------------------------
def meta(root: Path, jid: str, created: float, **kw):
    d = root / jid
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"id": jid, "kind": "pi", "agent": "worker", "created": int(created * 1000), **kw}))


def test_notes_sent_and_stale(tmp_path):
    jobs, arch = tmp_path / "router" / "pi-jobs", tmp_path / "router" / "pi-jobs-archive"
    for k in range(5):
        meta(arch, f"b{k}", B + k, notes_arm="notes-on", notes_n=10)
    meta(arch, "b9", B + 9)                                       # no notes count
    for k in range(5):
        meta(jobs, f"a{k}", A + k, notes_arm="notes-on", notes_n=3, notes_stale=1)
    meta(jobs, "scout", A, agent="scout", notes_n=50)            # not a worker
    meta(jobs, "old", OLD, notes_n=50)
    (jobs / "bad").mkdir()
    (jobs / "bad" / "meta.json").write_text("{")
    res = run(tmp_path)
    sent = row(res, "M1", "notes sent per worker spawn")
    assert (sent["before"], sent["after"], sent["n_before"], sent["n_after"]) == (10.0, 3.0, 5, 5)
    stale = row(res, "M1", "stale share of selected notes")
    assert stale["before"] is None and stale["after"] == 0.25 and stale["verdict"] == "no data"
    cnt = row(res, "M2", "spawns with a notes count")
    assert cnt["before"] == round(5 / 6, 4) and cnt["after"] == 1.0


# ---- W5 / W7 / W6 -----------------------------------------------------------------------------------------------------
def test_w5_merge_ready_by_first_job(tmp_path):
    write_jsonl(tmp_path / "router" / "labels" / "pr_outcomes.jsonl", [
        {"pr": 1, "merge_ready": True, "state": "MERGED", "jobs": [job_id(B)]},
        {"pr": 2, "merge_ready": False, "state": "MERGED", "jobs": [job_id(A), job_id(B, "zz")]},   # first job: before
        {"pr": 3, "merge_ready": None, "state": "OPEN", "jobs": [job_id(A)]},
        {"pr": 4, "merge_ready": True, "state": "MERGED", "jobs": [job_id(A)]},
        {"pr": 5, "merge_ready": True, "jobs": ["not-an-id"]},
    ])
    res = run(tmp_path)
    t, f, n = (row(res, "W5", m) for m in ("PRs merge_ready true", "PRs merge_ready false", "PRs merge_ready null (open)"))
    assert (t["before"], t["after"], f["before"], f["after"], n["before"], n["after"]) == (1, 1, 1, 0, 0, 1)
    assert (t["n_before"], t["n_after"]) == (2, 2)


def test_w7_uses_and_exit(tmp_path):
    rows = [{"ts": B + k, "name": "gpt-probe", "exit": 0} for k in range(6)]
    rows += [{"ts": B + 50, "name": "pr-bundle", "exit": 1}]
    rows += [{"ts": A + k, "name": "pr-bundle", "exit": 0} for k in range(3)]
    rows += [{"ts": A + 9, "name": "devbox-suite", "exit": 2}, {"ts": OLD, "name": "x", "exit": 0}]
    write_jsonl(tmp_path / "router" / "labels" / "playbook_uses.jsonl", rows)
    res = run(tmp_path)
    runs = row(res, "W7", "playbook runs per day")
    assert (runs["n_before"], runs["n_after"]) == (7, 4) and runs["before"] == 1.0 and runs["after"] == 4.0
    ok = row(res, "W7", "playbook exit 0 share")
    assert ok["before"] == round(6 / 7, 4) and ok["after"] == 0.75 and ok["verdict"] == "too few"
    pb = row(res, "W7", "pr-bundle runs (W7)")                      # per day (xval 296s P1): 1 in 7 days, 3 in 1 day
    assert (pb["before"], pb["after"], pb["n_before"], pb["n_after"]) == (round(1 / 7, 3), 3.0, 1, 3)
    assert row(res, "W8", "devbox-suite runs (W8)")["after"] == 1.0


def test_compaction_drops_copied_to_facts_are_no_loss(tmp_path):
    """xval 296s P1: more drops that all go to the facts file must not read as worse."""
    comp = tmp_path / "router" / "pi-compact"
    write_jsonl(comp / "2026-12-28-1.jsonl", [crow(B + k, ledger_dropped=1) for k in range(5)])
    write_jsonl(comp / "2026-12-29-1.jsonl", [crow(A + k, ledger_dropped=10, facts_added=10) for k in range(5)])
    res = run(tmp_path)
    assert row(res, "C1", "items dropped per compaction")["verdict"] == "info"
    lost = row(res, "C1", "items dropped with no copy per compaction")
    assert (lost["before"], lost["after"]) == (1.0, 0.0)
    assert lost["verdict"] != "worse"


def test_disabling_pipefail_is_no_fix():
    """xval 296s P2."""
    assert not ws.is_fix("build | tail -1", "set +o pipefail")
    assert not ws.is_fix("build | tail -1", "echo pipefail")
    assert not ws.is_fix("build | tail -1", "echo -o pipefail")          # xval 1gaa P2
    for later in ("set -o pipefail; build | tail -1", "set -euo pipefail", "set -e -o pipefail", "builtin set -o pipefail", "bash -o pipefail -c 'build | tail'",
                  "build | tail -1; echo ${PIPESTATUS[0]}"):
        assert ws.is_fix("build | tail -1", later), later


def test_w6_judge_rows_per_family(tmp_path):
    gpt, claude = "it-entra-gpt-6.1-sol", "it-entra-claude-opus-5-5"
    judge_c, judge_g = "it-entra-claude-sonnet-5-5/guide-v1", "it-entra-gpt-6.1-sol/guide-v1"
    rows = [{"ts": int(B * 1000), "model": gpt, "outcome_out": None} for _ in range(5)]
    rows += [{"ts": int(A * 1000), "model": gpt, "outcome_out": "success", "labeler_out": judge_c} for _ in range(4)]
    rows += [{"ts": int(A * 1000), "model": gpt, "outcome_out": "success", "labeler_out": judge_g}]   # same family
    rows += [{"ts": int(B * 1000), "model": claude, "outcome_out": "fail", "labeler_out": judge_g} for _ in range(5)]
    rows += [{"ts": int(A * 1000), "model": claude, "outcome_out": "maybe", "labeler_out": judge_g}]   # bad outcome
    write_jsonl(tmp_path / "router" / "labels" / "job_record.jsonl", rows)
    res = run(tmp_path)
    g = row(res, "W6", "gpt jobs with an outside judge label")
    assert (g["before"], g["after"], g["n_before"], g["n_after"], g["verdict"]) == (0.0, 0.8, 5, 5, "better")
    c = row(res, "W6", "claude jobs with an outside judge label")
    assert (c["before"], c["after"], c["n_after"]) == (1.0, 0.0, 1)


# ---- missing sources, read only, CLI ----------------------------------------------------------------------------------
def test_missing_sources_give_no_data_not_zero(tmp_path):
    res = run(tmp_path)
    assert res["rows"] and all(r["before"] is None and r["after"] is None for r in res["rows"])
    assert all(r["verdict"] == "no data" for r in res["rows"])
    assert any("source missing" in g for g in res["no_data"])
    assert "no data" in ws.format_table(res)


def _tree(root: Path) -> dict:
    return {str(p): (p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*")}


def test_score_writes_nothing(tmp_path):
    test_w7_uses_and_exit(tmp_path)
    test_notes_sent_and_stale(tmp_path / "n")
    before = _tree(tmp_path)
    run(tmp_path)
    run(tmp_path / "n")
    assert _tree(tmp_path) == before


def test_cli_json_and_table(tmp_path, capsys):
    from apex_router.cli import main
    write_jsonl(tmp_path / "router" / "labels" / "playbook_uses.jsonl", [{"ts": B, "name": "x", "exit": 0}])
    args = ["wave2-score", "--telemetry", str(tmp_path / "apex" / "telemetry.jsonl"), "--sessions",
            str(tmp_path / "sessions"), "--router-home", str(tmp_path / "router"), "--now", "2026-12-30T10:00:00"]
    assert main(args + ["--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["deploy"] == "2026-12-29T11:55:00-08:00" and out["restart"] == "2026-12-29T14:26:35-08:00"
    assert {"item", "measure", "before", "after", "n_before", "n_after", "verdict", "rule"} <= set(out["rows"][0])
    assert main(args) == 0
    text = capsys.readouterr().out
    assert "item" in text and "verdict rule" in text and "W2" in text and "W6" in text


@pytest.mark.parametrize("value,expected", [("20261229192448-82iw", 1798572288.0), ("x", None), (None, None)])
def test_job_id_ts(value, expected):
    assert ws.job_id_ts(value) == expected
