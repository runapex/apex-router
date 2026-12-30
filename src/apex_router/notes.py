"""Notes store: short facts about a repo that a worker job learned, for the next jobs in the same repo.

Why: 38 % of the turns of a worker job come before its first file change (the search phase). A note gives a fact
that the next job does not have to search again.

Flow (owner decisions):
  1. A worker job ends its report (``result.md``) with lines ``NOTE: <one fact>``.
  2. ``collect`` (nightly step) adds each new text as a candidate of the repo of the job (3 for each job at most).
  3. The coordinator accepts a candidate (``accept``), retires a note (``retire``) or adds one (``add``).
  4. A job of the arm ``notes-on`` gets the active notes of its repo (pi side: ``active.md``).

Repo key = first 12 hex characters of the SHA-256 of the absolute path of the git common dir (``repo`` in
``meta.json``, for example ``/home/u/dev/x/.git``).
Store: ``<root>/<key>/notes.jsonl`` (rows: id, text, state, created, src_job) and ``<root>/<key>/active.md`` (one
legacy line ``- <text>`` or JSON with optional paths, branch, commit and check for each active note). Root: ``~/.apex-router/notes``; ``APEX_NOTES_DIR`` replaces it.
Folder mode 0700, file mode 0600. Each write is an atomic replace under a lock (``<key>/.lock``).
Limits: a text has 160 characters or fewer, one line, no control character, no ``<`` or ``>``. A backtick is
removed before the checks (``collect`` and ``add``). ``collect`` counts a refused line as ``too_long`` or ``bad_chars``.
12 active notes for each repo at most.

A bad ``notes.jsonl`` line is skipped and counted (a write keeps it as it is). A missing file is an empty store.
A symlinked store file or folder is skipped and counted; a write to it is refused.
A note text never goes into the job record, a label row or a log: ids and counts only.

Usage:  apex-router notes collect [--days N]
        apex-router notes list [--repo PATH | --key K] [--state S]
        apex-router notes accept KEY ID...
        apex-router notes retire KEY ID...
        apex-router notes add --repo PATH TEXT
        apex-router notes show --repo PATH
Each command takes ``--json``.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import job_record as jr

KEY_RE = re.compile(r"[0-9a-f]{12}")
ID_RE = re.compile(r"[0-9a-f]{10}")
STATES = ("candidate", "active", "retired")
TEXT_MAX = 160
MAX_ACTIVE = 12
NOTES_PER_JOB = 3
RESULT_MAX_BYTES = 1024 * 1024        # a result.md above this is not read
NOTE_PREFIX = "NOTE:"
_BAD_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f<>\u2028\u2029]")   # check_text removes a backtick first
STORE_FILE, ACTIVE_FILE, LOCK_FILE = "notes.jsonl", "active.md", ".lock"


class NotesError(Exception):
    """A user error: bad key, bad id, bad text, a full repo, a symlinked store. The message has no note text."""


# ---- paths and keys ------------------------------------------------------------------------------------------------

def root() -> Path:
    env = os.environ.get("APEX_NOTES_DIR")
    return Path(env) if env else jr.HOME / "notes"


def repo_key(repo: str) -> str:
    """The key of a git common dir path (the string as given)."""
    return hashlib.sha256(repo.encode()).hexdigest()[:12]


def check_key(key) -> str:
    if not isinstance(key, str) or not KEY_RE.fullmatch(key):
        raise NotesError("bad key: must match [0-9a-f]{12}")
    return key


def common_dir(path: str) -> str:
    """The absolute git common dir of a repo path (a work tree, a linked worktree or the git dir itself)."""
    p = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(p):
        raise NotesError("repo path is not a folder")
    try:
        r = subprocess.run(["git", "-C", p, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                           capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL,
                           env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"})
        out = r.stdout.strip()
        if r.returncode == 0 and out and os.path.isabs(out):
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    if os.path.isdir(os.path.join(p, ".git")):
        return os.path.realpath(os.path.join(p, ".git"))
    raise NotesError("repo path is not a git repo")


def key_dir(key: str) -> Path:
    return root() / check_key(key)


def _symlinked(d: Path) -> bool:
    """True when the key folder or one of its store files is a symlink."""
    return d.is_symlink() or any((d / f).is_symlink() for f in (STORE_FILE, ACTIVE_FILE, LOCK_FILE))


# ---- text ----------------------------------------------------------------------------------------------------------

def check_text(text) -> tuple[str | None, str | None]:
    """(text, None) with backticks removed and spaces joined, or (None, reason).

    A backtick is formatting, not content: it is removed before the checks. Reasons: ``bad_chars`` (not a string,
    empty, a control character, ``<``, ``>``, U+2028, U+2029) and ``too_long`` (above TEXT_MAX after the removal).
    """
    if not isinstance(text, str):
        return None, "bad_chars"
    t = re.sub(r" {2,}", " ", text.replace("`", "").strip(" "))
    if not t or _BAD_CHARS_RE.search(t):
        return None, "bad_chars"
    if len(t) > TEXT_MAX:
        return None, "too_long"
    return t, None


def clean_text(text) -> str | None:
    """The text of check_text, or None when it breaks a limit."""
    return check_text(text)[0]


def norm(text: str) -> str:
    """The compare form: lower case, white space joined."""
    return " ".join(text.lower().split())


def note_id(text: str) -> str:
    return hashlib.sha256(norm(text).encode()).hexdigest()[:10]


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


# ---- read and write one repo store ---------------------------------------------------------------------------------

SCOPE_FIELDS = ("paths", "branch", "commit", "check")


def valid_scope(r: dict) -> bool:
    paths = r.get("paths", [])
    return (isinstance(paths, list) and len(paths) <= 12
            and all(isinstance(p, str) and 0 < len(p) <= 256 and not _BAD_CHARS_RE.search(p) for p in paths)
            and all(f not in r or (isinstance(r[f], str) and 0 < len(r[f]) <= 256
                                  and not _BAD_CHARS_RE.search(r[f])) for f in ("branch", "check"))
            and ("commit" not in r or (isinstance(r["commit"], str)
                                      and re.fullmatch(r"[0-9a-fA-F]{7,64}", r["commit"]) is not None)))


def _valid_row(r) -> bool:
    # the text must be a string: None == clean_text(None) took a row with no text, and `collect` stopped (xval kd0k P1)
    return (isinstance(r, dict) and isinstance(r.get("id"), str) and ID_RE.fullmatch(r["id"]) is not None
            and isinstance(r.get("text"), str) and clean_text(r["text"]) == r["text"]
            and isinstance(r.get("state"), str) and r["state"] in STATES and valid_scope(r))


def read_store(key: str) -> dict:
    """{"rows": [...], "bad_lines": n, "raw_bad": [...], "symlink": bool}. Never raises on a bad file."""
    d = key_dir(key)
    res = {"rows": [], "bad_lines": 0, "raw_bad": [], "symlink": False}
    if _symlinked(d):
        res["symlink"] = True
        return res
    try:
        lines = (d / STORE_FILE).read_text(errors="replace").splitlines()
    except OSError:
        return res
    seen = set()
    for ln in lines:
        if not ln.strip():
            continue
        try:
            r = json.loads(ln)
        except ValueError:
            r = None
        if not _valid_row(r) or r["id"] in seen:
            res["bad_lines"] += 1
            res["raw_bad"].append(ln)
            continue
        seen.add(r["id"])
        res["rows"].append(r)
    return res


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _mkdir(d: Path) -> None:
    d.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not d.parent.is_symlink():
        os.chmod(d.parent, 0o700)
    d.mkdir(mode=0o700, exist_ok=True)
    if d.is_symlink():
        raise NotesError("store folder is a symlink")
    os.chmod(d, 0o700)


@contextlib.contextmanager
def _locked(key: str):
    d = key_dir(key)
    _mkdir(d)
    if _symlinked(d):
        raise NotesError(f"store of {key} has a symlinked file")
    fd = os.open(str(d / LOCK_FILE), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield d
    finally:
        os.close(fd)


def active_rows(rows: list[dict]) -> list[dict]:
    act = [r for r in rows if r["state"] == "active"]
    act.sort(key=lambda r: (str(r.get("created") or ""), r["id"]))
    return act[:MAX_ACTIVE]


def _write(d: Path, rows: list[dict], raw_bad: list[str]) -> None:
    body = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows) + "".join(ln + "\n" for ln in raw_bad)
    _atomic_write(d / STORE_FILE, body.encode())
    _atomic_write(d / ACTIVE_FILE, "".join(
        (json.dumps({"text": r["text"], **{f: r[f] for f in SCOPE_FIELDS if f in r}}, sort_keys=True)
         if any(f in r for f in SCOPE_FIELDS) else f"- {r['text']}") + "\n"
        for r in active_rows(rows)).encode())


def keys() -> list[str]:
    try:
        return sorted(p.name for p in root().iterdir() if KEY_RE.fullmatch(p.name))
    except OSError:
        return []


# ---- commands ------------------------------------------------------------------------------------------------------

def _ended_ms(meta: dict):
    return jr._num(meta.get("ended")) or jr._num(meta.get("last_event"))


def note_lines(text: str) -> list[str]:
    """The texts of the first NOTES_PER_JOB lines that start with NOTE: (raw, not checked).

    A line ends only at a line feed. str.splitlines also cuts at U+2028, U+2029, form feed and vertical tab: that
    hid such a character from the text check and made 2 notes from 1 line (xval d0hp P1). Only space, tab and
    carriage return are removed at the ends, so a forbidden character stays in the text and the check refuses it."""
    out = []
    for ln in text.split("\n"):
        s = ln.strip(" \t\r")
        if s.startswith(NOTE_PREFIX):
            out.append(s[len(NOTE_PREFIX):].strip(" \t\r"))
            if len(out) == NOTES_PER_JOB:
                break
    return out


def cmd_collect(days: float | None = None, now: float | None = None) -> dict:
    """Add the NOTE lines of the ended worker jobs as candidates. Two runs give the same store."""
    now = time.time() if now is None else now
    stats = {"jobs": 0, "jobs_with_notes": 0, "lines": 0, "added": 0, "dup": 0, "too_long": 0, "bad_chars": 0,
             "no_repo": 0, "bad_result": 0, "skipped_repos": 0, "bad_lines": 0}
    found: dict[str, list[tuple[str, str, dict]]] = {}    # key -> [(text, job id, source)]
    for jid, (meta, d) in sorted(jr._scan().items()):
        if meta.get("kind") != "pi" or meta.get("agent") != "worker" or jr.end_class(meta) == "open":
            continue
        ended = _ended_ms(meta)
        if days is not None and (ended is None or ended / 1000 < now - float(days) * 86400):
            continue
        stats["jobs"] += 1
        p = d / "result.md"
        try:
            if p.is_symlink() or not p.is_file() or p.stat().st_size > RESULT_MAX_BYTES:
                raise OSError
            text = p.read_text(errors="replace")
        except OSError:
            stats["bad_result"] += 1
            continue
        lines = note_lines(text)
        if not lines:
            continue
        stats["jobs_with_notes"] += 1
        stats["lines"] += len(lines)
        repo = next((r for r in (meta.get("repo"), meta.get("git_dir")) if isinstance(r, str) and os.path.isabs(r)), None)
        if repo is None:
            stats["no_repo"] += len(lines)
            continue
        src = jr._token(jid) or None
        for raw in lines:
            t, why = check_text(raw)
            if t is None:
                stats[why] += 1
            else:
                source = {}
                commit = meta.get("git_head_end") or meta.get("git_head_start")
                if isinstance(commit, str) and re.fullmatch(r"[0-9a-fA-F]{7,64}", commit):
                    source["commit"] = commit
                found.setdefault(repo_key(repo), []).append((t, src, source))
    for key, items in sorted(found.items()):
        try:
            with _locked(key) as d:
                st = read_store(key)
                stats["bad_lines"] += st["bad_lines"]
                rows = st["rows"]
                have = {norm(r["text"]) for r in rows}
                ids = {r["id"] for r in rows}
                changed = False
                for t, src, source in items:
                    if norm(t) in have or note_id(t) in ids:
                        stats["dup"] += 1
                        continue
                    r = {"id": note_id(t), "text": t, "state": "candidate", "created": _now_iso(), "src_job": src, **source}
                    rows.append(r)
                    have.add(norm(t))
                    ids.add(r["id"])
                    stats["added"] += 1
                    changed = True
                if changed or not (d / ACTIVE_FILE).exists():
                    _write(d, rows, st["raw_bad"])
        except (NotesError, OSError):
            stats["skipped_repos"] += 1
    return stats


def cmd_list(key: str | None = None, state: str | None = None) -> dict:
    if state is not None and state not in STATES:
        raise NotesError(f"bad state: must be one of {', '.join(STATES)}")
    out, bad, skipped = [], 0, 0
    for k in ([check_key(key)] if key else keys()):
        st = read_store(k)
        bad += st["bad_lines"]
        skipped += st["symlink"]
        for r in st["rows"]:
            if state is None or r["state"] == state:
                out.append({"key": k, **{f: r.get(f) for f in ("id", "state", "created", "src_job", "text", *SCOPE_FIELDS)}})
    return {"notes": out, "bad_lines": bad, "skipped_repos": skipped}


def _set_state(key: str, ids: list[str], to: str) -> dict:
    check_key(key)
    for i in ids:
        if not ID_RE.fullmatch(i):
            raise NotesError("bad id: must match [0-9a-f]{10}")
    with _locked(key) as d:
        st = read_store(key)
        rows = st["rows"]
        by = {r["id"]: r for r in rows}
        missing = [i for i in ids if i not in by]
        if missing:
            raise NotesError(f"no note {', '.join(missing)} in {key}")
        if to == "active":
            n = sum(1 for r in rows if r["state"] == "active")
            new = len({i for i in ids if by[i]["state"] != "active"})
            if n + new > MAX_ACTIVE:
                raise NotesError(f"repo {key} has {n} active notes; {new} more gives {n + new}, the limit is "
                                 f"{MAX_ACTIVE}. Retire a note first")
        changed = [i for i in dict.fromkeys(ids) if by[i]["state"] != to]
        for i in changed:
            by[i]["state"] = to
        _write(d, rows, st["raw_bad"])
        return {"key": key, "state": to, "changed": changed, "active": len(active_rows(rows)),
                "bad_lines": st["bad_lines"]}


def cmd_accept(key: str, ids: list[str]) -> dict:
    return _set_state(key, ids, "active")


def cmd_retire(key: str, ids: list[str]) -> dict:
    return _set_state(key, ids, "retired")


def cmd_add(repo: str, text: str, *, paths: list[str] | None = None, branch: str | None = None,
            commit: str | None = None, check: str | None = None) -> dict:
    scope = {k: v for k, v in dict(paths=paths, branch=branch, commit=commit, check=check).items() if v is not None}
    if not valid_scope(scope):
        raise NotesError("bad note scope")
    t, why = check_text(text)
    if t is None:
        raise NotesError(f"bad text ({why}): one line, {TEXT_MAX} characters or fewer after backticks are removed, "
                         "no control character, no < or >")
    key = repo_key(common_dir(repo))
    with _locked(key) as d:
        st = read_store(key)
        rows = st["rows"]
        old = next((r for r in rows if norm(r["text"]) == norm(t) or r["id"] == note_id(t)), None)
        if old is not None:
            raise NotesError(f"the text is in the store as {old['id']} ({old['state']}); use accept or retire")
        n = sum(1 for r in rows if r["state"] == "active")
        if n >= MAX_ACTIVE:
            raise NotesError(f"repo {key} has {n} active notes, the limit is {MAX_ACTIVE}. Retire a note first")
        r = {"id": note_id(t), "text": t, "state": "active", "created": _now_iso(), "src_job": None, **scope}
        rows.append(r)
        _write(d, rows, st["raw_bad"])
        return {"key": key, "id": r["id"], "active": len(active_rows(rows))}


def cmd_show(repo: str) -> dict:
    cd = common_dir(repo)
    key = repo_key(cd)
    st = read_store(key)
    counts = {s: sum(1 for r in st["rows"] if r["state"] == s) for s in STATES}
    return {"key": key, "repo": cd, "active": [{"id": r["id"], "text": r["text"]} for r in active_rows(st["rows"])],
            "counts": counts, "bad_lines": st["bad_lines"], "symlink": st["symlink"]}


# ---- text output ---------------------------------------------------------------------------------------------------

def _fmt(cmd: str, res: dict) -> str:
    if cmd == "collect":
        return " ".join(f"{k}={v}" for k, v in res.items())
    if cmd == "list":
        out = [f"{r['key']} {r['id']} {r['state']:<9} {r['text']}" for r in res["notes"]]
        out.append(f"{len(res['notes'])} notes, {res['bad_lines']} bad lines, {res['skipped_repos']} skipped repos")
        return "\n".join(out)
    if cmd in ("accept", "retire"):
        return f"{res['key']}: {len(res['changed'])} set to {res['state']}, {res['active']} active"
    if cmd == "add":
        return f"{res['key']}: added {res['id']}, {res['active']} active"
    if cmd == "show":
        out = [f"key {res['key']} ({res['repo']})"] + [f"- {r['text']}  [{r['id']}]" for r in res["active"]]
        c = res["counts"]
        out.append(f"active {c['active']}, candidate {c['candidate']}, retired {c['retired']}, bad lines {res['bad_lines']}"
                   + (", store is a symlink (skipped)" if res["symlink"] else ""))
        return "\n".join(out)
    return json.dumps(res, sort_keys=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="apex-router notes", description="Notes store: facts about a repo for the next jobs.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("collect", help="add the NOTE lines of ended worker jobs as candidates")
    p.add_argument("--days", type=float)
    p = sub.add_parser("list", help="notes of one repo or of all repos")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--repo")
    g.add_argument("--key")
    p.add_argument("--state", choices=STATES)
    for name in ("accept", "retire"):
        p = sub.add_parser(name, help=f"{name} notes (by id)")
        p.add_argument("key")
        p.add_argument("ids", nargs="+")
    p = sub.add_parser("add", help="add one active note")
    p.add_argument("--repo", required=True)
    p.add_argument("--path", action="append", dest="paths", help="task path glob; repeat for more paths")
    p.add_argument("--branch")
    p.add_argument("--commit", help="source commit hash")
    p.add_argument("--check", help="file:line citation or command name; never executed")
    p.add_argument("text", nargs="+")
    p = sub.add_parser("show", help="the active notes of a repo")
    p.add_argument("--repo", required=True)
    for sp in sub.choices.values():
        sp.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "collect":
            res = cmd_collect(a.days)
        elif a.cmd == "list":
            res = cmd_list(repo_key(common_dir(a.repo)) if a.repo else a.key, a.state)
        elif a.cmd == "accept":
            res = cmd_accept(a.key, a.ids)
        elif a.cmd == "retire":
            res = cmd_retire(a.key, a.ids)
        elif a.cmd == "add":
            res = cmd_add(a.repo, " ".join(a.text), paths=a.paths, branch=a.branch, commit=a.commit, check=a.check)
        else:
            res = cmd_show(a.repo)
    except NotesError as e:
        print(f"notes: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 — a write error gives an error code, not a traceback
        print(f"notes: {a.cmd} failed ({type(e).__name__})", file=sys.stderr)
        return 1
    print(json.dumps(res, sort_keys=True) if a.json else _fmt(a.cmd, res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
