"""Repo hygiene: no tracked file holds a pattern of the owner denylist.

The denylist is an untracked file of the REAL home: ~/.apex-router/hygiene-denylist.txt (one case-insensitive
regular expression on each line; # starts a comment). The test only reads it. It skips when the file is missing.
A failure names the file, the line and the pattern number only: it never prints a pattern or the matched text.
"""
import os
import pwd
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _real_home() -> Path:
    # scripts/test.sh and conftest point HOME at a temp folder; the passwd entry gives the real home.
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def load_patterns(path: Path) -> list[re.Pattern]:
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        line = line.strip()
        if line and not line.startswith("#"):
            try:
                out.append(re.compile(line, re.I))
            except re.error:
                # never show the entry: the error text holds it (xval wy1c P2)
                raise ValueError(f"hygiene denylist line {n}: not a valid pattern") from None
    return out


def scan(root: Path, patterns: list[re.Pattern]) -> list[str]:
    files = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True).stdout
    hits = []
    for rel in filter(None, files.decode().split("\0")):
        p = root / rel
        if not p.is_file() or p.is_symlink():
            continue
        text = p.read_bytes().decode("utf-8", errors="replace")
        for n, line in enumerate(text.splitlines(), 1):
            hits += [f"{rel}:{n}: pattern {i + 1}" for i, pat in enumerate(patterns) if pat.search(line)]
    return hits


def test_scan_reports_place_and_pattern_number_only(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.txt").write_text("ok\nhost corp.example.invalid here\n")
    (tmp_path / "b.txt").write_text("CORP.EXAMPLE.INVALID\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.txt"], check=True)
    deny = tmp_path / "deny.txt"
    deny.write_text("# comment\n\ncorp\\.example\\.invalid\n")
    hits = scan(tmp_path, load_patterns(deny))
    assert hits == ["a.txt:2: pattern 1"]                     # b.txt is not tracked


def test_tracked_files_hold_no_denylist_pattern():
    deny = _real_home() / ".apex-router" / "hygiene-denylist.txt"
    if not deny.is_file():
        pytest.skip("no owner denylist")
    patterns = load_patterns(deny)
    if not patterns:
        pytest.skip("empty owner denylist")
    hits = scan(ROOT, patterns)
    assert not hits, "denylist hits (pattern numbers only): " + ", ".join(hits[:20])


def test_bad_denylist_entry_does_not_leak_its_text(tmp_path):
    f = tmp_path / "deny.txt"
    f.write_text("ok\n(?P<internal.example.invalid>x)\n")
    try:
        load_patterns(f)
    except ValueError as e:
        assert "internal.example.invalid" not in str(e) and e.__cause__ is None and e.__context__ is not None
        assert "line 2" in str(e)
    else:
        raise AssertionError("no error")
