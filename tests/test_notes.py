"""notes: store of repo facts from the NOTE lines of worker reports. collect, list, accept, retire, add, show."""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import stat
import subprocess

import pytest

REPO = "/home/u/dev/x/.git"
KEY = hashlib.sha256(REPO.encode()).hexdigest()[:12]


@pytest.fixture
def nt(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_HOME", str(tmp_path / "apex"))
    monkeypatch.setenv("APEX_NOTES_DIR", str(tmp_path / "notes"))
    import apex_router.job_record as jr
    importlib.reload(jr)
    import apex_router.notes as mod
    return importlib.reload(mod)


def _job(nt, jid, result, **meta):
    d = nt.jr.JOB_DIRS[0] / jid
    d.mkdir(parents=True)
    m = {"id": jid, "state": "done", "agent": "worker", "kind": "pi", "repo": REPO, "created": 1, "ended": 2_000_000_000_000}
    m.update(meta)
    (d / "meta.json").write_text(json.dumps(m))
    if result is not None:
        (d / "result.md").write_text(result)
    return d


def _store(nt, key=KEY):
    p = nt.root() / key / "notes.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()]


def _git_repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", str(r)], check=True, capture_output=True)
    return r


def test_repo_key_is_the_contract(nt):
    assert nt.repo_key(REPO) == KEY and len(KEY) == 12


def test_collect_adds_candidates_and_is_idempotent(nt, capsys):
    _job(nt, "j1", "CHANGED: x\nNOTE: Tests run with  PYTHONPATH=src.\nNOTE: a\nNOTE: b\nNOTE: fourth is dropped\n")
    _job(nt, "j2", "NOTE: tests run with pythonpath=src.\n  NOTE: Bad <tag>\nNOTE: " + "y" * 161 + "\n")
    _job(nt, "j3", "NOTE: open job\n", state="running", ended=None)
    _job(nt, "j4", "NOTE: a scout\n", agent="scout")
    _job(nt, "j5", "NOTE: no repo\n", repo=None)
    _job(nt, "j6", None)
    res = nt.cmd_collect()
    assert (res["added"], res["dup"], res["too_long"], res["bad_chars"], res["no_repo"], res["bad_result"],
            res["jobs"]) == (3, 1, 1, 1, 1, 1, 4)
    assert "bad_text" not in res
    rows = _store(nt)
    assert [r["text"] for r in rows] == ["Tests run with PYTHONPATH=src.", "a", "b"]
    assert {r["state"] for r in rows} == {"candidate"} and rows[0]["src_job"] == "j1"
    before = (nt.root() / KEY / "notes.jsonl").read_bytes()
    res2 = nt.cmd_collect()
    assert res2["added"] == 0 and (nt.root() / KEY / "notes.jsonl").read_bytes() == before
    d = nt.root() / KEY
    assert stat.S_IMODE(d.stat().st_mode) == 0o700 and stat.S_IMODE(nt.root().stat().st_mode) == 0o700
    for f in ("notes.jsonl", "active.md"):
        assert stat.S_IMODE((d / f).stat().st_mode) == 0o600
    assert (d / "active.md").read_text() == ""
    assert nt.main(["collect", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["added"] == 0 and "Tests run" not in json.dumps(out)


def test_collect_backticks_removed_and_reasons(nt):
    _job(nt, "j1", "NOTE: Run `pytest -q` with `PYTHONPATH=src`.\nNOTE: `" + "z" * 160 + "`x\nNOTE: use <tag>\n")
    _job(nt, "j2", "NOTE: Run pytest -q with PYTHONPATH=src.\nNOTE: ``" + "w" * 160 + "``\n")
    res = nt.cmd_collect()
    assert (res["added"], res["dup"], res["too_long"], res["bad_chars"]) == (2, 1, 1, 1)
    assert [r["text"] for r in _store(nt)] == ["Run pytest -q with PYTHONPATH=src.", "w" * 160]
    assert nt.check_text("a`b`c") == ("abc", None)
    assert nt.check_text("`" + "x" * 161 + "`") == (None, "too_long")
    assert nt.check_text("a < b") == (None, "bad_chars")
    assert nt.check_text("a\u2028b") == (None, "bad_chars")
    assert nt.check_text("``") == (None, "bad_chars")
    assert nt.clean_text("x\x07") is None


@pytest.mark.parametrize("ch", ["\u2028", "\u2029", "\x0b", "\x0c", "\x1c", "\x85", "<", ">"])
def test_collect_and_add_refuse_each_forbidden_character(nt, tmp_path, capsys, ch):
    # xval d0hp P1: str.splitlines cut a line at U+2028 and made 2 accepted notes from 1 refused line
    _job(nt, "j1", f"NOTE: `alpha{ch}NOTE: beta`\nNOTE: good one\n")
    res = nt.cmd_collect()
    assert (res["lines"], res["added"], res["bad_chars"], res["too_long"]) == (2, 1, 1, 0)
    assert [r["text"] for r in _store(nt)] == ["good one"]
    assert nt.check_text(f"a{ch}b") == (None, "bad_chars")
    assert nt.main(["add", "--repo", str(tmp_path), f"a{ch}b"]) != 0
    assert "bad_chars" in capsys.readouterr().err


def test_note_lines_end_only_at_a_line_feed(nt):
    assert nt.note_lines("x\r\n  NOTE: a \r\nNOTE: b\u2028NOTE: c\n") == ["a", "b\u2028NOTE: c"]


def test_add_removes_backticks(nt, tmp_path, capsys):
    r = _git_repo(tmp_path)
    assert nt.main(["add", "--repo", str(r), "Use", "`make", "test`."]) == 0
    key = nt.repo_key(nt.common_dir(str(r)))
    assert (nt.root() / key / "active.md").read_text() == "- Use make test.\n"
    capsys.readouterr()
    assert nt.main(["add", "--repo", str(r), "Use make test."]) == 2
    assert nt.main(["add", "--repo", str(r), "a <b>"]) == 2
    assert "bad_chars" in capsys.readouterr().err


def test_collect_days_window(nt):
    _job(nt, "old", "NOTE: old fact\n", ended=1_000)
    res = nt.cmd_collect(days=1, now=2_000_000_000)
    assert res["jobs"] == 0 and not (nt.root() / KEY).exists()


def test_accept_retire_and_active_md(nt, capsys):
    _job(nt, "j1", "NOTE: fact one\nNOTE: fact two\n")
    nt.cmd_collect()
    ids = [r["id"] for r in _store(nt)]
    assert nt.main(["accept", KEY, *ids]) == 0
    assert (nt.root() / KEY / "active.md").read_text() == "- fact one\n- fact two\n"
    assert nt.main(["retire", KEY, ids[0]]) == 0
    assert (nt.root() / KEY / "active.md").read_text() == "- fact two\n"
    capsys.readouterr()
    assert nt.main(["list", "--key", KEY, "--state", "retired", "--json"]) == 0
    assert [r["id"] for r in json.loads(capsys.readouterr().out)["notes"]] == [ids[0]]
    assert nt.main(["accept", KEY, "ffffffffff"]) == 2
    assert nt.main(["accept", KEY, "bad"]) == 2
    assert nt.main(["accept", "../etc", ids[0]]) == 2
    assert nt.main(["list", "--key", "ABC"]) == 2


def test_limit_of_12_active(nt, tmp_path, capsys):
    _job(nt, "j1", "".join(f"NOTE: fact {i}\n" for i in range(3)))
    for i in range(5):
        _job(nt, f"k{i}", "".join(f"NOTE: more {i} {j}\n" for j in range(3)))
    nt.cmd_collect()
    ids = [r["id"] for r in _store(nt)]
    assert len(ids) == 18
    assert nt.main(["accept", KEY, *ids[:12]]) == 0
    capsys.readouterr()
    assert nt.main(["accept", KEY, ids[12]]) == 2
    err = capsys.readouterr().err
    assert "12 active notes" in err and "limit is 12" in err
    assert sum(1 for r in _store(nt) if r["state"] == "active") == 12
    assert len((nt.root() / KEY / "active.md").read_text().splitlines()) == 12


def test_add_show_and_refusals(nt, tmp_path, capsys):
    r = _git_repo(tmp_path)
    assert nt.main(["add", "--repo", str(r), "Use", "the", "venv", "python"]) == 0
    key = nt.repo_key(nt.common_dir(str(r)))
    assert nt.common_dir(str(r)).endswith("/.git")
    assert (nt.root() / key / "active.md").read_text() == "- Use the venv python\n"
    capsys.readouterr()
    assert nt.main(["add", "--repo", str(r), "use THE  venv python"]) == 2          # in the store
    assert "in the store" in capsys.readouterr().err
    for bad in ("has <b>", "` `", "x" * 161, "two\nlines", "ctl\x07"):
        assert nt.main(["add", "--repo", str(r), bad]) == 2
    for i in range(11):
        assert nt.main(["add", "--repo", str(r), f"fact {i}"]) == 0
    capsys.readouterr()
    assert nt.main(["add", "--repo", str(r), "the 13th"]) == 2
    assert "limit is 12" in capsys.readouterr().err
    assert nt.main(["show", "--repo", str(r), "--json"]) == 0
    s = json.loads(capsys.readouterr().out)
    assert s["key"] == key and s["counts"]["active"] == 12 and len(s["active"]) == 12
    assert nt.main(["list", "--repo", str(r), "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["notes"]) == 12
    assert nt.main(["show", "--repo", str(tmp_path / "nope")]) == 2


def test_bad_lines_are_skipped_counted_and_kept(nt, capsys):
    _job(nt, "j1", "NOTE: good fact\n")
    nt.cmd_collect()
    p = nt.root() / KEY / "notes.jsonl"
    p.write_text(p.read_text() + "not json\n" + json.dumps({"id": "zz", "text": "x", "state": "active"}) + "\n")
    assert nt.main(["list", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["bad_lines"] == 2 and len(out["notes"]) == 1
    nid = out["notes"][0]["id"]
    assert nt.main(["accept", KEY, nid]) == 0
    assert "not json" in p.read_text()                                               # a write keeps the bad line
    _job(nt, "j2", "NOTE: second fact\n")
    assert nt.cmd_collect()["bad_lines"] == 2


def test_symlinked_store_is_skipped(nt, tmp_path, capsys):
    _job(nt, "j1", "NOTE: good fact\n")
    nt.cmd_collect()
    other = tmp_path / "other.jsonl"
    other.write_text(json.dumps({"id": "a" * 10, "text": "outside", "state": "active"}) + "\n")
    p = nt.root() / KEY / "notes.jsonl"
    p.unlink()
    p.symlink_to(other)
    assert nt.main(["list", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["skipped_repos"] == 1 and out["notes"] == []
    _job(nt, "j2", "NOTE: new fact\n")
    assert nt.cmd_collect()["skipped_repos"] == 1
    assert nt.main(["accept", KEY, "a" * 10]) == 2
    assert other.read_text().count("\n") == 1


def test_missing_store_is_empty(nt, capsys):
    assert nt.main(["list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["notes"] == []
    assert nt.main(["list", "--key", KEY, "--json"]) == 0


def test_note_lines_helper(nt):
    assert nt.note_lines("x\nNOTE: a\n NOTE:b\nnote: c\nNOTE: d\nNOTE: e\n") == ["a", "b", "d"]
    assert nt.clean_text("  a  b ") == "a b" and nt.clean_text("a\tb") is None and nt.clean_text("") is None


def test_cli_wires_notes(monkeypatch, capsys, nt):
    from apex_router import cli
    assert cli.main(["notes", "list", "--json"]) == 0
    assert "notes" in json.loads(capsys.readouterr().out)


def test_no_note_text_in_the_job_record(nt):
    _job(nt, "j1", "NOTE: SECRETFACT here\n", notes_arm="notes-on", notes_n=3)
    nt.cmd_collect()
    nt.jr.build()
    raw = nt.jr.OUT.read_text()
    assert "SECRETFACT" not in raw
    row = json.loads(raw.splitlines()[0])
    assert (row["notes_arm"], row["notes_n"]) == ("notes-on", 3)
    assert os.path.exists(nt.root() / KEY / "notes.jsonl")


def test_nightly_step_gives_counts_only(nt):
    from apex_router import nightly
    _job(nt, "j1", "NOTE: SECRETFACT\n", ended=None, last_event=None)        # an ended job with no time: out of the window
    _job(nt, "j2", "NOTE: OTHERFACT\n", ended=4_000_000_000_000)
    out = nightly._notes_section()
    assert "added=1" in out and "FACT" not in out


@pytest.mark.parametrize("row", [
    {"id": "aaaaaaaaaa", "state": "candidate", "text": None}, {"id": "aaaaaaaaaa", "state": "candidate"},
    {"id": "aaaaaaaaaa", "state": "candidate", "text": 7}, {"id": "aaaaaaaaaa", "state": ["active"], "text": "x"},
    {"id": "aaaaaaaaaa", "state": "active", "text": ["x"]}, {"id": None, "state": "active", "text": "x"},
])
def test_a_row_with_no_text_does_not_stop_a_command(nt, capsys, row):
    """xval kd0k P1: a row with `text: null` passed the check (None == None); `collect` then stopped with an
    AttributeError for each repo."""
    _job(nt, "j1", "NOTE: good fact\n")
    nt.cmd_collect()
    p = nt.root() / KEY / "notes.jsonl"
    p.write_text(p.read_text() + json.dumps(row) + "\n")
    _job(nt, "j2", "NOTE: second fact\n")
    assert nt.main(["collect", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["bad_lines"] == 1
    for cmd in (["list", "--json"], ["show", "--key", KEY, "--json"] if False else ["list", "--key", KEY, "--json"]):
        assert nt.main(cmd) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["bad_lines"] == 1 and len(out["notes"]) == 2
    nid = out["notes"][0]["id"]
    assert nt.main(["accept", KEY, nid]) == 0 and nt.main(["retire", KEY, nid]) == 0
