"""Scope fields and count-only delivery reports."""
import json

from test_notes import nt, _git_repo, _store, _job, KEY


def test_scope_fields_and_legacy(nt, tmp_path, capsys):
    repo = _git_repo(tmp_path)
    assert nt.main(["add", "--repo", str(repo), "--path", "src/**", "--branch", "main",
                    "--commit", "a" * 40, "--check", "src/x.py:7", "Scoped fact", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert "Scoped fact" not in json.dumps(result)
    row = _store(nt, result["key"])[0]
    scope = {"paths": ["src/**"], "branch": "main", "commit": "a" * 40, "check": "src/x.py:7"}
    assert {field: row[field] for field in scope} == scope
    active = nt.root() / result["key"] / "active.md"
    assert json.loads(active.read_text()) == {"text": row["text"], **scope}
    nt.cmd_add(str(repo), "Legacy fact")
    assert "- Legacy fact\n" in active.read_text()
    assert nt.read_store(result["key"])["bad_lines"] == 0
    assert nt.main(["add", "--repo", str(repo), "--commit=bad", "Bad fact"]) != 0


def test_collect_source(nt):
    _job(nt, "j1", "NOTE: src/x.py:7 has a test\n", git_head_end="b" * 40, git_branch="main")
    _job(nt, "j2", "NOTE: another fact\n", git_head_start="c" * 40, branch="job-branch")
    assert nt.cmd_collect()["added"] == 2
    rows = _store(nt)
    assert [row["commit"] for row in rows] == ["b" * 40, "c" * 40]
    assert all("branch" not in row for row in rows)
    nt.cmd_accept(KEY, [row["id"] for row in rows])
    active = [json.loads(line) for line in (nt.root() / KEY / "active.md").read_text().splitlines()]
    expected = [{"text": row["text"], "commit": row["commit"]} for row in rows]
    assert sorted(active, key=lambda row: row["text"]) == sorted(expected, key=lambda row: row["text"])
    before = (nt.root() / KEY / "notes.jsonl").read_bytes()
    assert nt.cmd_collect()["added"] == 0
    assert (nt.root() / KEY / "notes.jsonl").read_bytes() == before


def test_delivery_report(nt):
    rows = [dict(agent="worker", model="claude-sonnet-4-6", notes_arm="notes-on", notes_n=2,
                 notes_stale=1, xval_rounds=1, xval_go_round=1),
            dict(agent="worker", model="claude-sonnet-4-6", notes_arm="notes-on", notes_n=4,
                 xval_rounds=2, xval_go_round=2),
            dict(agent="worker", model="claude-sonnet-4-6", notes_arm="notes-on"),
            dict(agent="worker", model="claude-sonnet-4-6", notes_arm="notes-off", notes_n=0,
                 notes_stale=2, xval_rounds=1, xval_go_round=1)]
    report = nt.jr.report(by="notes_arm", rows=rows)
    groups = {g["notes_arm"]: g for g in report["groups"]}
    on = groups["notes-on"]
    assert (on["notes_jobs"], on["notes_sent"], on["notes_per_job"], on["notes_stale"]) == (2, 6, 3, 1)
    assert (on["first_review_n"], on["first_review_go_share"]) == (2, 0.5)
    assert groups["notes-off"]["notes_per_job"] == 0
    assert "first-review GO" in nt.jr.format_report(report)
    assert "notes_stale" in nt.jr.META_FIELDS


def test_record_count_fields_refuse_text(nt):
    _job(nt, "j1", "", notes_arm="notes-on", notes_n=2, notes_stale=3)
    _job(nt, "j2", "", notes_arm="notes-off", notes_n="SECRETFACT", notes_stale="SECRETFACT")
    nt.jr.build()
    raw = nt.jr.OUT.read_text()
    assert "SECRETFACT" not in raw
    rows = {r["id"]: r for r in map(json.loads, raw.splitlines())}
    assert rows["j1"]["notes_stale"] == 3
    assert "notes_stale" not in rows["j2"] and "notes_n" not in rows["j2"]
