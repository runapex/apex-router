"""playbook: local store of scripts and notes. Store, find, run with use log, index, report, bad entries, paths."""
from __future__ import annotations

import importlib
import json
import os
import stat

import pytest


@pytest.fixture
def pb(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_HOME", str(tmp_path / "apex"))
    monkeypatch.setenv("APEX_PLAYBOOK_DIR", str(tmp_path / "store"))
    monkeypatch.delenv("APEX_AGENT_JOB", raising=False)
    import apex_router.job_record as jr
    importlib.reload(jr)
    import apex_router.rsi_core as rc
    importlib.reload(rc)
    import apex_router.playbook as mod
    return importlib.reload(mod)


def _script(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def _uses(pb):
    return [json.loads(x) for x in pb.uses_path().read_text().splitlines()]


def test_add_show_list_find_note(pb, tmp_path, capsys):
    f = _script(tmp_path, "a.sh", "echo hello\n")
    assert pb.main(["add", "git-clean", "--file", f, "--desc", "Remove merged branches", "--words", "Git,Branch"]) == 0
    e = json.loads((tmp_path / "store" / "git-clean" / "entry.json").read_text())
    assert e["words"] == ["git", "branch"] and e["cases"]["default"]["file"] == "default.sh"
    assert e["created"] and e["updated"]
    assert pb.main(["note", "git-clean", "works", "on", "mac"]) == 0
    capsys.readouterr()
    assert pb.main(["show", "git-clean", "--json"]) == 0
    s = json.loads(capsys.readouterr().out)
    assert len(s["cases"]["default"]["version"]) == 12 and s["notes"][0].endswith("works on mac")
    assert pb.main(["show", "git-clean", "--script"]) == 0
    assert capsys.readouterr().out == "echo hello\n"
    assert pb.main(["find", "MAC", "--json"]) == 0           # matches a note
    assert [h["name"] for h in json.loads(capsys.readouterr().out)["hits"]] == ["git-clean"]
    assert pb.main(["find", "branch", "nothing", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["hits"][0]["matched"] == ["branch"]
    assert pb.main(["find", "zzz", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["hits"] == []
    assert pb.main(["list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["entries"][0]["cases"] == ["default"]


def test_update_keeps_old_version_and_variant(pb, tmp_path, capsys):
    f1 = _script(tmp_path, "a.sh", "echo 1\n")
    f2 = _script(tmp_path, "b.sh", "echo 2\n")
    pb.main(["add", "x", "--file", f1, "--desc", "d"])
    v1 = pb.version_of(tmp_path / "store" / "x" / "default.sh")
    capsys.readouterr()
    assert pb.main(["add", "x", "--file", f2, "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["old_version"] == v1 and r["kept_old"] and not r["created"]
    assert (tmp_path / "store" / "x" / "old" / f"default.sh.{v1}").read_text() == "echo 1\n"
    assert (tmp_path / "store" / "x" / "default.sh").read_text() == "echo 2\n"
    # a variant with its own desc; the entry desc stays
    fp = _script(tmp_path, "v.py", "print('v')\n")
    assert pb.main(["add", "x", "--file", fp, "--case", "linux", "--desc", "for linux"]) == 0
    e = pb.load("x")
    assert e["desc"] == "d" and e["cases"]["linux"] == {"file": "linux.py", "desc": "for linux"}


def test_refuse_bad_names_paths_and_desc(pb, tmp_path, capsys):
    f = _script(tmp_path, "a.sh", "true\n")
    for bad in (["add", "../evil", "--file", f, "--desc", "d"], ["add", "Up", "--file", f, "--desc", "d"],
                ["add", "ok", "--file", f, "--desc", "d", "--case", "../c"],
                ["add", "ok", "--file", f, "--desc", "x" * 121],
                ["add", "ok", "--file", _script(tmp_path, "a.txt", "x"), "--desc", "d"],
                ["add", "ok", "--file", f]):                                   # new entry needs a desc
        assert pb.main(bad) == 2
    assert not (tmp_path / "evil").exists()
    # an entry.json with a file that leaves the folder is refused by run and show --script
    pb.main(["add", "ok", "--file", f, "--desc", "d"])
    p = tmp_path / "store" / "ok" / "entry.json"
    e = json.loads(p.read_text())
    e["cases"]["default"]["file"] = "../../a.sh"
    p.write_text(json.dumps(e))
    assert pb.main(["run", "ok"]) == 2
    assert pb.main(["show", "ok", "--script"]) == 2
    # a symlink entry folder that points out of the store is refused
    (tmp_path / "outside").mkdir()
    (tmp_path / "store" / "link").symlink_to(tmp_path / "outside")
    assert pb.main(["add", "link", "--file", f, "--desc", "d"]) == 2
    assert not any((tmp_path / "outside").iterdir())


def test_run_passes_exit_code_args_and_logs_one_row(pb, tmp_path, monkeypatch, capfd):
    f = _script(tmp_path, "a.sh", 'echo "got $1"; read x; echo "in $x"; exit 3\n')
    pb.main(["add", "sh-tool", "--file", f, "--desc", "d"])
    monkeypatch.setenv("APEX_AGENT_JOB", "20261222-abcd")
    capfd.readouterr()
    rc = pb.main(["run", "sh-tool", "--", "SECRETARG", "--case"])
    out = capfd.readouterr().out
    assert rc == 3 and "got SECRETARG" in out
    rows = _uses(pb)
    assert len(rows) == 1
    r = rows[0]
    assert set(r) == {"ts", "name", "case", "version", "exit", "dur_s", "chars", "job"}
    assert (r["name"], r["case"], r["exit"], r["job"], r["chars"]) == ("sh-tool", "default", 3, "20261222-abcd",
                                                                         len(open(f).read()))
    raw = pb.uses_path().read_text()
    assert "SECRETARG" not in raw and str(tmp_path) not in raw and "echo" not in raw
    assert stat.S_IMODE(pb.uses_path().stat().st_mode) == 0o600
    # python case
    fp = _script(tmp_path, "p.py", "import sys; print(sys.argv[1:]); sys.exit(0)\n")
    pb.main(["add", "sh-tool", "--file", fp, "--case", "py"])
    monkeypatch.setenv("APEX_AGENT_JOB", "/srv/someone/x")       # a path is not a job id
    assert pb.main(["run", "sh-tool", "--case", "py", "--", "a", "b"]) == 0
    assert "['a', 'b']" in capfd.readouterr().out
    assert _uses(pb)[-1]["job"] is None


def test_run_log_failure_keeps_exit_code(pb, tmp_path, monkeypatch):
    pb.main(["add", "t", "--file", _script(tmp_path, "a.sh", "exit 5\n"), "--desc", "d"])
    labels = tmp_path / "apex" / "labels"
    labels.parent.mkdir(parents=True, exist_ok=True)
    labels.write_text("not a folder")                               # mkdir and open fail
    assert pb.main(["run", "t"]) == 5


def test_bad_entry_is_skipped_and_counted(pb, tmp_path, capsys):
    pb.main(["add", "good", "--file", _script(tmp_path, "a.sh", "true\n"), "--desc", "good one"])
    (tmp_path / "store" / "broken").mkdir()
    (tmp_path / "store" / "broken" / "entry.json").write_text("{not json")
    (tmp_path / "store" / "empty").mkdir()
    capsys.readouterr()
    for cmd in (["list"], ["find", "good"], ["index"], ["report"]):
        assert pb.main(cmd + ["--json"]) == 0
        assert json.loads(capsys.readouterr().out)["skipped"] == 2


def test_index_keeps_the_most_used_entries_in_name_order(pb, tmp_path, capsys):
    f = _script(tmp_path, "a.sh", "true\n")
    pb.main(["add", "aaa", "--file", f, "--desc", "first"])
    pb.main(["add", "zzz", "--file", f, "--desc", "used"])
    pb.main(["add", "zzz", "--file", _script(tmp_path, "b.py", "pass\n"), "--case", "mac"])
    pb.main(["run", "zzz"])
    capsys.readouterr()
    assert pb.main(["index"]) == 0
    # name order: one more run must not change the text (the text goes into a system prompt)
    assert capsys.readouterr().out.splitlines() == ["aaa: first [default]", "zzz: used [default, mac]"]
    assert pb.main(["index", "--max-lines", "1", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["lines"] == ["zzz: used [default, mac]"] and r["total"] == 2


def test_report_counts_saved_chars_and_outside_result(pb, tmp_path, monkeypatch, capsys):
    f = _script(tmp_path, "a.sh", 'exit "${1:-0}"\n')
    pb.main(["add", "r", "--file", f, "--desc", "d"])
    for job, arg in (("j1", "0"), ("j1", "1"), ("j2", "0"), ("j3", "0")):
        monkeypatch.setenv("APEX_AGENT_JOB", job)
        pb.main(["run", "r", "--", arg])
    import apex_router.job_record as jr
    jr.LABELS.mkdir(parents=True, exist_ok=True)
    jr.OUT.write_text("\n".join(json.dumps(x) for x in (
        {"id": "j1", "git": "kept"}, {"id": "j2", "xval_first": "NO-GO"}, {"id": "j3"})) + "\n")
    capsys.readouterr()
    assert pb.main(["report", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    (row,) = rep["rows"]
    n = len(open(f).read())
    assert (row["runs"], row["exit0_share"], row["chars_saved"]) == (4, 0.75, 3 * n)
    assert (row["jobs"], row["jobs_outside"], row["outside_success_share"]) == (3, 2, 0.5)
    # an old row is out of the window
    with open(pb.uses_path(), "a") as fh:
        fh.write(json.dumps({"ts": 1.0, "name": "r", "case": "default", "version": "x", "exit": 0,
                             "dur_s": 0, "chars": 9, "job": None}) + "\nnot json\n")
    assert pb.main(["report", "--days", "1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["uses"] == 4
    assert pb.main(["report"]) == 0
    assert "chars_saved=" in capsys.readouterr().out


def test_cli_wiring(pb, capsys):
    from apex_router import cli
    assert cli.main(["playbook", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"entries": [], "skipped": 0}


def _session(root, folder, name, commands, mtime=None):
    d = root / folder
    d.mkdir(parents=True, exist_ok=True)
    rows = [{"type": "message", "message": {"role": "assistant", "content": [
        {"type": "toolCall", "name": "bash", "arguments": {"command": c}}]}} for c in commands]
    (d / name).write_text("not json\n" + "".join(json.dumps(r) + "\n" for r in rows) + '{"type": "message", "message": 7, "x": "toolCall"}\n')
    if mtime:
        os.utime(d / name, (mtime, mtime))


HELPER = "def rep(a, b):\n    global s\n    assert s.count(a) == 1\n    s = s.replace(a, b)\n"


def _inline(path, value):
    return f"cd /x && python3 - <<'E'\n{HELPER}s = open('{path}').read()\nrep('a', '{value}')  # note {value}\nprint({len(value)})\nE\necho done"


def test_mine_finds_a_script_and_a_helper_written_again(pb, tmp_path, monkeypatch, capsys):
    """Owner order 2026-12-22: the helper `rep` was written again 314 times in 49 sessions. `mine` must find such a
    candidate with other paths and values in each copy, and must not print or store its text."""
    root = tmp_path / "sessions"
    monkeypatch.setenv("APEX_PI_SESSIONS", str(root))
    _session(root, "p1", "s1.jsonl", [_inline("/a/b.py", "one"), "ls -la", _inline("/c/d.py", "three")])
    _session(root, "p2", "s2.jsonl", [_inline("/e/f.py", "four4"), "python3 - <<'E'\n" + HELPER + "x = 1\ny = 2\nE"])
    _session(root, "p2", "old.jsonl", [_inline("/g.py", "old")] * 9, mtime=1000)       # older than --days
    assert pb.main(["mine", "--json", "--min", "2"]) == 0
    out = capsys.readouterr().out
    r = json.loads(out)
    assert (r["session_files"], r["bash_calls"], r["inline_calls"]) == (2, 5, 4)
    by = {(c["kind"], c["name"]): c for c in r["candidates"]}
    assert by[("script", "")]["calls"] == 3 and by[("script", "")]["sessions"] == 2      # the 3 copies: one masked form
    assert by[("helper", "rep")]["calls"] == 4 and by[("helper", "rep")]["sessions"] == 2
    assert by[("name", "rep")]["calls"] == 4 and by[("name", "rep")]["id"] == "-"
    assert "/a/b.py" not in out and "global s" not in out                              # counts only
    assert pb.main(["mine", "--min", "2"]) == 0
    assert "global s" not in capsys.readouterr().out
    k = 1 + [(c["kind"], c["name"]) for c in r["candidates"]].index(("helper", "rep"))
    assert pb.main(["mine", "--min", "2", "--show", str(k)]) == 0
    assert capsys.readouterr().out.startswith("def rep(a, b):")
    assert pb.main(["mine", "--min", "2", "--show", "99"]) == 2
    assert not (tmp_path / "store").exists() or not list((tmp_path / "store").iterdir())   # mine writes no entry


def test_mine_one_session_is_no_candidate_and_a_missing_folder_is_empty(pb, tmp_path, monkeypatch, capsys):
    root = tmp_path / "sessions"
    monkeypatch.setenv("APEX_PI_SESSIONS", str(root))
    assert pb.main(["mine", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"] == []
    _session(root, "p1", "s1.jsonl", [_inline("/a.py", "v")] * 6 + ["cat > f.txt <<'E'\n# a\n# b\n# c\nE"] * 3)
    _session(root, "p2", "s2.jsonl", ["cat > f.txt <<'E'\n# a\n# b\n# c\nE"] * 3)          # comment lines only: no candidate
    assert pb.main(["mine", "--json", "--min", "2"]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"] == []                     # 6 calls, but 1 session


def test_symlinked_notes_or_entry_json_is_refused(pb, tmp_path, capsys):
    """xval 6vve P1: `notes.md -> a file out of the store` gave its text to `show`, and `note` copied it into the
    store. A symlinked entry.json was read too."""
    f = _script(tmp_path, "a.sh", "true\n")
    pb.main(["add", "tool", "--file", f, "--desc", "d"])
    pb.main(["add", "other", "--file", f, "--desc", "d"])
    private = tmp_path / "private.txt"
    private.write_text("PRIVATE-LINE\n")
    d = tmp_path / "store" / "tool"
    (d / "notes.md").unlink(missing_ok=True)
    (d / "notes.md").symlink_to(private)
    capsys.readouterr()
    assert pb.main(["show", "tool"]) == 2
    assert pb.main(["find", "private"]) == 0
    assert pb.main(["note", "tool", "new"]) == 2
    out = capsys.readouterr()
    assert "PRIVATE-LINE" not in out.out + out.err and private.read_text() == "PRIVATE-LINE\n"
    assert (d / "notes.md").is_symlink()                                   # not replaced, not copied
    # entry.json as a symlink to a valid entry out of the store: the entry is skipped
    ext = tmp_path / "ext.json"
    ext.write_text((tmp_path / "store" / "other" / "entry.json").read_text().replace('"other"', '"other2"'))
    (tmp_path / "store" / "other2").mkdir()
    (tmp_path / "store" / "other2" / "entry.json").symlink_to(ext)
    assert pb.main(["list", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert "other2" not in [e["name"] for e in r["entries"]] and r["skipped"] >= 1
    assert pb.main(["add", "other2", "--file", f, "--desc", "d"]) == 2
