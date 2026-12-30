"""Playbook store: a local store of scripts and notes that agents use again (owner order: keep earlier work).

Why: in the pi session files that changed in 14 days, 4,726 bash calls held an inline script (58 % of all bash characters). One helper was written
again 314 times. A stored script runs again with one short command.

Store root: ``~/.apex-router/playbooks``. The environment variable ``APEX_PLAYBOOK_DIR`` replaces it.
Entry = folder ``<name>/`` with
  ``entry.json``  name, desc (max 120 characters), words (list), cases (case name -> {file, desc}), created, updated
  script files    one for each case (``<case>.sh`` or ``<case>.py``); case ``default`` is the usual case
  ``notes.md``    one dated line for each note
  ``old/``        earlier scripts as ``<file>.<old version>``
A name and a case name match ``[a-z0-9][a-z0-9-]{0,39}``. Version of a case = first 12 hex characters of the
SHA-256 of its script file.

Use log: ``labels/playbook_uses.jsonl`` below the home of ``job_record`` (mode 0600). One row for each run:
ts, name, case, version, exit, dur_s, chars, job (``APEX_AGENT_JOB`` or null). No argument text, no script text,
no path. A failure to write the row does not change the exit code of ``run``.

Reward: ``rsi_core._outside_success(row)`` on the ``labels/job_record.jsonl`` row of the job. No new success rule.

Usage:  apex-router playbook list|find WORDS|show NAME [--case C] [--script]
        apex-router playbook add NAME --file F [--desc D] [--case C] [--words a,b]
        apex-router playbook note NAME TEXT
        apex-router playbook seed --store DIR [--seed DIR]
        apex-router playbook run NAME [--case C] [-- ARGS]
        apex-router playbook index [--max-lines N]
        apex-router playbook graph [--json]
        apex-router playbook chain --from TYPE --to TYPE [--json]
        apex-router playbook report [--days N]
        apex-router playbook mine [--days N] [--min N] [--top N] [--show K]
Each command takes ``--json``.

``mine`` reads the pi session files (``~/.pi/agent/sessions``; ``APEX_PI_SESSIONS`` replaces the folder) and lists the
inline scripts and helper functions that were written again and again: the candidates for a new entry. It masks
strings and numbers before it compares, prints counts only, and writes no file. ``--show K`` prints one sample.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import job_record as jr

NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
JOB_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
WORD_RE = re.compile(r"[a-z0-9]+")
DESC_MAX = 120
EXTS = (".sh", ".py")
DEFAULT_CASE = "default"
USES_NAME = "playbook_uses.jsonl"

# Entry-level declarations apply to every case. Missing fields keep legacy entries valid.
ARTIFACT_TYPES = frozenset({
    "text", "json", "file", "script", "pr", "pr-status", "ci-status", "jira-ticket", "worktree", "diff",
    "test-result", "gate-result", "review-result", "commit", "report", "model-list", "session-stats",
    "deployment", "traffic", "policy", "pr-id", "review-bundle",
})
SYSTEMS = frozenset({
    "local", "git", "stash", "jenkins", "jira", "avenger", "thor", "pce", "ven", "dev-box", "pi",
    "apex-router", "confluence", "ollama", "azure", "github", "vcenter",
})
AUTH = frozenset({"none", "ssh", "stash-token", "jenkins-token", "jira-token", "api-key", "bearer-token",
                  "basic", "sso", "entra"})
EFFECTS = frozenset({"read", "write-local", "write-remote"})
XCLASSES = frozenset({"X0", "X1", "X2", "X3"})
TYPED_LISTS = {"inputs": ARTIFACT_TYPES, "outputs": ARTIFACT_TYPES, "systems": SYSTEMS,
               "auth": AUTH, "effects": EFFECTS}
TYPED_FIELDS = (*TYPED_LISTS, "xclass")


class PlaybookError(Exception):
    """A user error: bad name, bad path, missing entry. The message has no script text."""


# ---- paths ---------------------------------------------------------------------------------------------------------

def root() -> Path:
    env = os.environ.get("APEX_PLAYBOOK_DIR")
    return Path(env) if env else jr.HOME / "playbooks"


def uses_path() -> Path:
    return jr.LABELS / USES_NAME


def _check_name(v: str, what: str = "name") -> str:
    if not isinstance(v, str) or not NAME_RE.fullmatch(v):
        raise PlaybookError(f"bad {what}: must match [a-z0-9][a-z0-9-]{{0,39}}")
    return v


def _inside(base: Path, p: Path) -> Path:
    """Refuse a path that leaves ``base`` (also through a symlink)."""
    b, r = base.resolve(), p.resolve()
    if r != b and b not in r.parents:
        raise PlaybookError("path leaves the store folder")
    return p


def entry_dir(name: str) -> Path:
    _check_name(name)
    return _inside(root(), root() / name)


def _case_file(d: Path, file: str) -> Path:
    if not isinstance(file, str) or not file or "/" in file or "\\" in file or file.startswith("."):
        raise PlaybookError("bad script file name in entry.json")
    return _inside(d, d / file)


def _meta_file(d: Path, fname: str) -> Path:
    """`entry.json` or `notes.md` of the entry folder `d`. A symlink, or a path that leaves the folder, is refused
    (xval 6vve P1: a symlinked notes.md gave the text of a file out of the store to `show`, and `note` copied it)."""
    p = d / fname
    if p.is_symlink():
        raise PlaybookError(f"{fname} is a symlink")
    return _inside(d, p)


def version_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


# ---- atomic writes -------------------------------------------------------------------------------------------------

def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


# ---- read the store ------------------------------------------------------------------------------------------------

def _validate_metadata(e: dict) -> None:
    for field, allowed in TYPED_LISTS.items():
        if field not in e:
            continue
        values = e[field]
        if (not isinstance(values, list) or any(not isinstance(v, str) or v not in allowed for v in values)
                or len(set(values)) != len(values)):
            raise PlaybookError(f"{field} must be a list of unique values from: {', '.join(sorted(allowed))}")
    if "xclass" in e and (not isinstance(e["xclass"], str) or e["xclass"] not in XCLASSES):
        raise PlaybookError("xclass must be X0, X1, X2 or X3")


def _metadata(e: dict) -> dict:
    return {k: e[k] for k in TYPED_FIELDS if k in e}


def _scope(e: dict) -> str:
    return "".join(f" {k}={','.join(sorted(e[k])) or '-'}" for k in ("systems", "effects") if k in e)


def _valid_entry(e, name: str) -> bool:
    if not isinstance(e, dict) or e.get("name") != name or not isinstance(e.get("desc"), str):
        return False
    try:
        _validate_metadata(e)
    except PlaybookError:
        return False
    cases = e.get("cases")
    if not isinstance(cases, dict) or not cases:
        return False
    for c, v in cases.items():
        if not NAME_RE.fullmatch(str(c)) or not isinstance(v, dict) or not isinstance(v.get("file"), str):
            return False
    return isinstance(e.get("words", []), list)


def load(name: str) -> dict:
    d = entry_dir(name)
    p = _meta_file(d, "entry.json")
    if not p.is_file():
        raise PlaybookError(f"no entry {name}")
    try:
        e = json.loads(p.read_text())
    except (OSError, ValueError) as ex:
        raise PlaybookError(f"bad entry.json for {name} ({type(ex).__name__})")
    if not _valid_entry(e, name):
        raise PlaybookError(f"bad entry.json for {name}")
    return e


def scan() -> tuple[list[dict], int]:
    """All good entries (sorted by name) and the count of skipped folders (bad or missing entry.json)."""
    r = root()
    if not r.is_dir():
        return [], 0
    out, skipped = [], 0
    for d in sorted(r.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        try:
            out.append(load(d.name))
        except (PlaybookError, OSError):
            skipped += 1
    return out, skipped


def notes(name: str, strict: bool = True) -> list[str]:
    """The note lines of an entry. A symlinked notes.md is refused; with strict=False it gives no line (`find` must
    not stop on one bad entry)."""
    try:
        return [ln for ln in _meta_file(entry_dir(name), "notes.md").read_text().splitlines() if ln.strip()]
    except OSError:
        return []
    except PlaybookError:
        if strict:
            raise
        return []


def _read_uses() -> list[dict]:
    out = []
    try:
        lines = uses_path().read_text().splitlines()
    except OSError:
        return out
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict) and isinstance(r.get("name"), str) and isinstance(r.get("ts"), (int, float)):
            out.append(r)
    return out


# ---- commands ------------------------------------------------------------------------------------------------------

def cmd_list() -> dict:
    entries, skipped = scan()
    counts: dict[str, int] = {}
    for u in _read_uses():
        counts[u["name"]] = counts.get(u["name"], 0) + 1
    rows = [{"name": e["name"], "desc": e["desc"], "cases": sorted(e["cases"]), "runs": counts.get(e["name"], 0),
             "updated": e.get("updated"), **_metadata(e)} for e in entries]
    return {"entries": rows, "skipped": skipped}


def _words(text: str) -> set[str]:
    return set(WORD_RE.findall(str(text).lower()))


def cmd_find(query: list[str]) -> dict:
    q = sorted(_words(" ".join(query)))
    entries, skipped = scan()
    hits = []
    for e in entries:
        hay = _words(e["name"].replace("-", " ")) | _words(e["desc"])
        for w in e.get("words") or []:
            hay |= _words(w)
        for c, v in e["cases"].items():
            hay |= _words(c.replace("-", " ")) | _words(v.get("desc") or "")
        for ln in notes(e["name"], strict=False):
            hay |= _words(ln)
        matched = [w for w in q if w in hay]
        if matched:
            hits.append({"name": e["name"], "desc": e["desc"], "cases": sorted(e["cases"]),
                         "score": len(matched), "matched": matched})
    hits.sort(key=lambda h: (-h["score"], h["name"]))
    return {"query": q, "hits": hits, "skipped": skipped}


def cmd_show(name: str, case: str | None = None, script: bool = False) -> dict:
    e = load(name)
    d = entry_dir(name)
    cases = {}
    for c, v in sorted(e["cases"].items()):
        p = _case_file(d, v["file"])
        cases[c] = {"file": v["file"], "desc": v.get("desc") or "",
                    "version": version_of(p) if p.is_file() else None}
    res = {"name": name, "desc": e["desc"], "words": e.get("words") or [], "cases": cases,
           "created": e.get("created"), "updated": e.get("updated"), "notes": notes(name), **_metadata(e)}
    if script:
        c = case or DEFAULT_CASE
        if c not in e["cases"]:
            raise PlaybookError(f"no case {c} in {name}")
        res["case"] = c
        res["script"] = _case_file(d, e["cases"][c]["file"]).read_text()
    return res


def _add_check(name: str, file: str, desc: str | None, case: str | None, words: str | None,
               metadata: dict) -> tuple[str, Path, dict | None]:
    """All checks of `cmd_add` that come before its first write. `seed` runs them for each entry first (xval 1qij P2)."""
    if set(metadata) - set(TYPED_FIELDS):
        raise PlaybookError("unknown metadata field")
    _validate_metadata(metadata)
    _check_name(name)
    c = _check_name(case or DEFAULT_CASE, "case name")
    src = Path(file)
    if src.suffix not in EXTS:
        raise PlaybookError("script file must end in .sh or .py")
    if not src.is_file():
        raise PlaybookError("script file not found")
    if desc is not None and (not isinstance(desc, str) or len(desc) > DESC_MAX or "\n" in desc):
        raise PlaybookError(f"desc must be one line of {DESC_MAX} characters or fewer")
    if words is not None and not isinstance(words, str):
        raise PlaybookError("words must be one comma-separated string")
    d = entry_dir(name)
    try:
        e = load(name)
    except PlaybookError:
        if _meta_file(d, "entry.json").exists():
            raise
        if not desc:
            raise PlaybookError("a new entry needs --desc")
        e = None
    _case_file(d, f"{c}{src.suffix}")
    old = (e or {}).get("cases", {}).get(c)
    if old:
        op = _case_file(d, old["file"])
        if op.is_file() and op.read_bytes() != src.read_bytes():   # cmd_add archives the old file (xval ryl6 P2)
            _inside(d, d / "old" / f"{old['file']}.{version_of(op)}")
    return c, src, e


def cmd_add(name: str, file: str, desc: str | None = None, case: str | None = None,
            words: str | None = None, *, metadata: dict | None = None) -> dict:
    metadata = {} if metadata is None else metadata
    c, src, loaded = _add_check(name, file, desc, case, words, metadata)
    data = src.read_bytes()
    d = entry_dir(name)
    now = _now_iso()
    if loaded is not None:
        e = loaded
        created = False
    else:
        e = {"name": name, "desc": desc, "words": [], "cases": {}, "created": now}
        created = True
    e.update(metadata)
    variant = c != DEFAULT_CASE
    if desc and (created or not variant):
        e["desc"] = desc
    for w in (words or "").split(","):
        w = w.strip().lower()
        if w and w not in e["words"]:
            e["words"].append(w)
    new_file = f"{c}{src.suffix}"
    _case_file(d, new_file)
    old_version = None
    kept = None
    old = e["cases"].get(c)
    if old:
        op = _case_file(d, old["file"])
        if op.is_file():
            old_version = version_of(op)
            if op.read_bytes() != data:
                kept = _inside(d, d / "old" / f"{old['file']}.{old_version}")
                _atomic_write(kept, op.read_bytes(), 0o700 if old["file"].endswith(".sh") else 0o600)
            if old["file"] != new_file:
                op.unlink()
    _atomic_write(d / new_file, data, 0o700 if new_file.endswith(".sh") else 0o600)
    # For a variant, --desc describes the case. For case default, it describes the entry.
    case_desc = desc if (variant and desc) else (old or {}).get("desc", "")
    e["cases"][c] = {"file": new_file, "desc": case_desc}
    e["updated"] = now
    _atomic_write(d / "entry.json", (json.dumps(e, indent=2, sort_keys=True) + "\n").encode())
    return {"name": name, "case": c, "file": new_file, "version": version_of(d / new_file),
            "old_version": old_version, "kept_old": kept is not None, "created": created}


SEED_DIR = Path(__file__).resolve().parent / "playbook_seed"


def cmd_seed(store: str, seed_dir: str | None = None) -> dict:
    """Register the repo seed procedures with all typed fields in the store `store`. Check all before a write."""
    if not store:
        raise PlaybookError("seed needs --store")
    sd = Path(seed_dir) if seed_dir else SEED_DIR
    try:
        spec = json.loads((sd / "seed.json").read_text())
    except (OSError, ValueError) as ex:
        raise PlaybookError(f"bad seed.json ({type(ex).__name__})")
    items = spec.get("entries") if isinstance(spec, dict) else None
    if not isinstance(items, list) or not items:
        raise PlaybookError("seed.json has no entries")
    plan = []
    for it in items:
        if not isinstance(it, dict) or not isinstance(it.get("file"), str) or not isinstance(it.get("desc"), str):
            raise PlaybookError("bad seed entry")
        _check_name(it.get("name"))
        meta = {k: it[k] for k in TYPED_FIELDS if k in it}
        if set(meta) != set(TYPED_FIELDS):
            raise PlaybookError(f"seed entry {it['name']} must declare all typed fields")
        _validate_metadata(meta)
        if not it["desc"] or len(it["desc"]) > DESC_MAX or "\n" in it["desc"]:
            raise PlaybookError(f"seed entry {it['name']}: desc must be one line of 1 to {DESC_MAX} characters")
        src = _inside(sd, sd / it["file"])
        if src.is_symlink() or not src.is_file() or src.suffix not in EXTS:
            raise PlaybookError(f"seed entry {it['name']}: bad script file")
        plan.append((it, src, meta))
    old = os.environ.get("APEX_PLAYBOOK_DIR")
    os.environ["APEX_PLAYBOOK_DIR"] = str(Path(store).expanduser())
    try:
        # Every cmd_add rule for every entry before the first write (xval 1qij P2).
        for it, src, meta in plan:
            try:
                _add_check(it["name"], str(src), it["desc"], None, it.get("words"), meta)
            except PlaybookError as ex:
                raise PlaybookError(f"seed entry {it['name']}: {ex}") from None
        rows = [cmd_add(it["name"], str(src), it["desc"], None, it.get("words"), metadata=meta)
                for it, src, meta in plan]
    finally:
        if old is None:
            os.environ.pop("APEX_PLAYBOOK_DIR", None)
        else:
            os.environ["APEX_PLAYBOOK_DIR"] = old
    return {"store": str(Path(store).expanduser()), "entries": rows}


def cmd_note(name: str, text: str) -> dict:
    e = load(name)
    line = " ".join(str(text).split())
    if not line:
        raise PlaybookError("empty note")
    d = entry_dir(name)
    p = _meta_file(d, "notes.md")
    try:
        old = p.read_text()
    except OSError:
        old = ""
    if old and not old.endswith("\n"):
        old += "\n"
    row = f"- {time.strftime('%Y-%m-%d')} {line}\n"
    _atomic_write(p, (old + row).encode())
    e["updated"] = _now_iso()
    _atomic_write(d / "entry.json", (json.dumps(e, indent=2, sort_keys=True) + "\n").encode())
    return {"name": name, "note": row.strip(), "notes": len(old.splitlines()) + 1}


def _job() -> str | None:
    v = os.environ.get("APEX_AGENT_JOB")
    return v if v and JOB_RE.fullmatch(v) else None


def append_use(row: dict) -> bool:
    """Append one use row (mode 0600). Return False on any failure; never raise."""
    try:
        p = uses_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(p), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(row, sort_keys=True) + "\n").encode())
        finally:
            os.close(fd)
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
        return True
    except Exception:  # noqa: BLE001 — the log must not change the exit code of run
        return False


def cmd_run(name: str, case: str | None, args: list[str]) -> tuple[int, dict]:
    e = load(name)
    c = _check_name(case or DEFAULT_CASE, "case name")
    if c not in e["cases"]:
        raise PlaybookError(f"no case {c} in {name}")
    p = _case_file(entry_dir(name), e["cases"][c]["file"])
    if not p.is_file():
        raise PlaybookError(f"script file of case {c} is missing")
    data = p.read_bytes()
    ver = hashlib.sha256(data).hexdigest()[:12]
    chars = len(data.decode("utf-8", errors="replace"))
    if p.suffix == ".py":
        cmd = [sys.executable, str(p), *args]
    else:
        cmd = [shutil.which("bash") or "/bin/bash", str(p), *args]
    t0 = time.monotonic()
    try:
        rc = subprocess.run(cmd).returncode
    except KeyboardInterrupt:
        rc = 130
    except OSError:
        rc = 127
    if rc < 0:
        rc = 128 - rc
    row = {"ts": round(time.time(), 3), "name": name, "case": c, "version": ver, "exit": rc,
           "dur_s": round(time.monotonic() - t0, 3), "chars": chars, "job": _job()}
    row["logged"] = append_use(dict(row))
    return rc, row


def cmd_index(max_lines: int = 40) -> dict:
    entries, skipped = scan()
    counts: dict[str, int] = {}
    for u in _read_uses():
        counts[u["name"]] = counts.get(u["name"], 0) + 1
    n = max(0, int(max_lines))
    # the most used entries get the lines; the order of the lines is by name, so a new run does not change the text
    entries.sort(key=lambda e: (-counts.get(e["name"], 0), e["name"]))
    keep = sorted(entries[:n], key=lambda e: e["name"])
    lines = [f"{e['name']}: {e['desc']} [{', '.join(sorted(e['cases']))}]" + _scope(e) for e in keep]
    return {"lines": lines, "total": len(entries), "skipped": skipped}


def _job_rows() -> dict[str, dict]:
    out = {}
    for r in jr._read_jsonl(jr.OUT):
        if isinstance(r, dict) and r.get("id"):
            out[str(r["id"])] = r
    return out


def cmd_report(days: float | None = None, now: float | None = None) -> dict:
    from .rsi_core import _outside_success
    now = time.time() if now is None else now
    uses = _read_uses()
    if days is not None:
        uses = [u for u in uses if u["ts"] >= now - float(days) * 86400]
    uses.sort(key=lambda u: u["ts"])
    _entries, skipped = scan()
    jobs = _job_rows()
    groups: dict[tuple, list[dict]] = {}
    for u in uses:
        groups.setdefault((u["name"], str(u.get("case")), str(u.get("version"))), []).append(u)
    rows = []
    for (name, case, ver), us in sorted(groups.items()):
        ok = sum(1 for u in us if u.get("exit") == 0)
        saved = sum(u["chars"] for u in us[1:] if isinstance(u.get("chars"), int))
        jids = sorted({u["job"] for u in us if isinstance(u.get("job"), str)})
        res = [_outside_success(jobs[j]) for j in jids if j in jobs]
        res = [x for x in res if x is not None]
        rows.append({"name": name, "case": case, "version": ver, "runs": len(us),
                     "exit0_share": round(ok / len(us), 3), "chars_saved": saved, "jobs": len(jids),
                     "jobs_outside": len(res),
                     "outside_success_share": round(sum(res) / len(res), 3) if res else None})
    return {"days": days, "uses": len(uses), "rows": rows, "skipped": skipped,
            "chars_saved": sum(r["chars_saved"] for r in rows)}


# ---- text output ---------------------------------------------------------------------------------------------------

MINE_MAX_BYTES = 400 * 1024 * 1024       # one session file above this is not read
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n(.*?)\n\2[ \t]*(?:\n|$)", re.S)
_MASK_RES = ((re.compile(r"\'\'\'.*?\'\'\'|\"\"\".*?\"\"\"", re.S), "S"), (re.compile(r"'[^'\n]*'|\"[^\"\n]*\""), "S"),
             (re.compile(r"#[^\n]*"), ""), (re.compile(r"\b\d+(?:\.\d+)?\b"), "N"), (re.compile(r"[ \t]+"), " "))
_DEF_RE = re.compile(r"(?m)^(def ([A-Za-z_][A-Za-z0-9_]*)\(.*?)(?=^\S|\Z)", re.S)


def sessions_dir() -> Path:
    v = os.environ.get("APEX_PI_SESSIONS")
    return Path(v) if v else Path.home() / ".pi" / "agent" / "sessions"


def _mask(text: str) -> str:
    """The text with strings, comments and numbers masked: two scripts with other paths and values compare equal."""
    for rx, to in _MASK_RES:
        text = rx.sub(to, text)
    return "\n".join(ln.strip() for ln in text.splitlines() if ln.strip())


def _inline_scripts(cmd: str) -> list[str]:
    return [m.group(3) for m in _HEREDOC_RE.finditer(cmd) if m.group(3).count("\n") >= 2]


def _bash_commands(path: Path):
    """The bash commands of one pi session file. A bad line or a bad file gives no row."""
    try:
        if path.stat().st_size > MINE_MAX_BYTES:
            return
        with path.open(errors="replace") as f:
            for line in f:
                if '"toolCall"' not in line:
                    continue
                try:
                    msg = json.loads(line).get("message")
                    content = msg.get("content") if isinstance(msg, dict) else None
                except (ValueError, AttributeError):
                    continue
                for x in content if isinstance(content, list) else []:
                    if isinstance(x, dict) and x.get("type") == "toolCall" and x.get("name") == "bash":
                        a = x.get("arguments")
                        c = a.get("command") if isinstance(a, dict) else None
                        if isinstance(c, str):
                            yield c
    except OSError:
        return


def cmd_mine(days: float = 14.0, min_calls: int = 3, top: int = 20, show: int | None = None,
             now: float | None = None) -> dict:
    """Candidates for a new entry. kind `script` = one inline script (masked), kind `helper` = one function of an
    inline script (masked), kind `name` = all functions with one name (the bodies can be different: a helper that
    is written again with small changes). A candidate needs `min_calls` calls in 2 or more sessions. Order:
    characters first."""
    now = time.time() if now is None else now
    base = sessions_dir()
    files = []
    try:
        for d in sorted(base.iterdir()):
            for f in sorted(d.iterdir()) if d.is_dir() else []:
                try:
                    if f.is_file() and now - f.stat().st_mtime <= days * 86400:
                        files.append(f)
                except OSError:
                    continue
    except OSError:
        pass
    groups: dict[tuple, dict] = {}
    calls = inline = inline_chars = 0
    for f in files:
        for cmd in _bash_commands(f):
            calls += 1
            scripts = _inline_scripts(cmd)
            if scripts:
                inline += 1
                inline_chars += len(cmd)
            for body in scripts:
                defs = [(m.group(2), m.group(1)) for m in _DEF_RE.finditer(body)]
                parts = [("script", "", body)] + [("helper", n, t) for n, t in defs] + [("name", n, t) for n, t in defs]
                for kind, name, text in parts:
                    masked = _mask(text)
                    if not masked:
                        continue                         # text only (a file body of strings): not a script
                    key = (kind, name, "-" if kind == "name" else hashlib.sha256(masked.encode()).hexdigest()[:12])
                    g = groups.setdefault(key, {"calls": 0, "chars": 0, "sessions": set(), "sample": text})
                    g["calls"] += 1
                    g["chars"] += len(text)
                    g["sessions"].add(str(f))
    rows = [{"kind": k[0], "name": k[1], "id": k[2], "calls": g["calls"], "sessions": len(g["sessions"]),
             "chars": g["chars"], "mean_chars": round(g["chars"] / g["calls"])}
            for k, g in groups.items() if g["calls"] >= max(2, min_calls) and len(g["sessions"]) >= 2]
    rows.sort(key=lambda r: (-r["chars"], r["kind"], r["id"]))
    rows = rows[:max(0, int(top))]
    res = {"days": days, "session_files": len(files), "bash_calls": calls, "inline_calls": inline,
           "inline_chars": inline_chars, "candidates": rows}
    if show is not None:
        if not 1 <= show <= len(rows):
            raise PlaybookError(f"--show {show}: there are {len(rows)} candidates")
        r = rows[show - 1]
        res["sample"] = groups[(r["kind"], r["name"], r["id"])]["sample"]
    return res


def _fmt(cmd: str, res: dict) -> str:
    if cmd == "mine":
        if "sample" in res:
            return res["sample"].rstrip("\n")
        out = [f"{'#':>3} {'kind':<7} {'name':<20} {'id':<12} {'calls':>5} {'sess':>4} {'mean':>6} {'chars':>8}"]
        for i, r in enumerate(res["candidates"], 1):
            out.append(f"{i:>3} {r['kind']:<7} {r['name'][:20]:<20} {r['id']:<12} {r['calls']:>5} {r['sessions']:>4} "
                       f"{r['mean_chars']:>6} {r['chars']:>8}")
        out.append(f"session files={res['session_files']} bash calls={res['bash_calls']} with an inline script="
                   f"{res['inline_calls']} ({res['inline_chars']} characters)")
        return "\n".join(out)
    if cmd == "list":
        out = [f"{r['name']}: {r['desc']} [{', '.join(r['cases'])}] runs={r['runs']}" for r in res["entries"]]
        out.append(f"{len(res['entries'])} entries, {res['skipped']} skipped")
        return "\n".join(out)
    if cmd == "find":
        out = [f"{h['name']}: {h['desc']} [{', '.join(h['cases'])}] score={h['score']}" for h in res["hits"]]
        return "\n".join(out) if out else "no match"
    if cmd == "graph":
        out = [f"{n['id']} ({n['kind']})" for n in res["nodes"]]
        out += [f"{e['source']} --{e['kind']}--> {e['target']}" for e in res["edges"]]
        out.append(f"nodes={len(res['nodes'])} edges={len(res['edges'])} skipped={res['skipped']}")
        return "\n".join(out)
    if cmd == "chain":
        return " -> ".join(res["scripts"]) if res["found"] else "no chain"
    if cmd == "show":
        if "script" in res:
            return res["script"].rstrip("\n")
        out = [f"{res['name']}: {res['desc']}", f"words: {', '.join(res['words'])}"]
        for field, value in _metadata(res).items():
            out.append(f"{field}: {', '.join(value) if isinstance(value, list) else value}")
        for c, v in res["cases"].items():
            out.append(f"case {c}: {v['file']} version={v['version']} {v['desc']}".rstrip())
        out += ["notes:"] + [f"  {n}" for n in res["notes"]] if res["notes"] else []
        return "\n".join(out)
    if cmd == "add":
        s = f"{'added' if res['created'] else 'updated'} {res['name']} case {res['case']} version {res['version']}"
        return s + (f" (old {res['old_version']} kept in old/)" if res["kept_old"] else "")
    if cmd == "note":
        return f"{res['name']}: {res['note']}"
    if cmd == "seed":
        return "\n".join([_fmt("add", r) for r in res["entries"]] + [f"store: {res['store']}"])
    if cmd == "index":
        return "\n".join(res["lines"])
    if cmd == "report":
        out = [f"{'name':<24} {'case':<12} {'version':<12} {'runs':>5} {'exit0':>6} {'saved':>8} {'jobs':>4} "
               f"{'out':>4} {'out_ok':>6}"]
        for r in res["rows"]:
            s = "-" if r["outside_success_share"] is None else f"{r['outside_success_share']:.2f}"
            out.append(f"{r['name']:<24} {r['case']:<12} {r['version']:<12} {r['runs']:>5} {r['exit0_share']:>6.2f} "
                       f"{r['chars_saved']:>8} {r['jobs']:>4} {r['jobs_outside']:>4} {s:>6}")
        out.append(f"uses={res['uses']} chars_saved={res['chars_saved']} skipped={res['skipped']}")
        return "\n".join(out)
    return json.dumps(res, sort_keys=True)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    run_args: list[str] = []
    if argv[:1] == ["run"] and "--" in argv:
        i = argv.index("--")
        argv, run_args = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="apex-router playbook", description="Local store of scripts and notes.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list", help="all entries")
    p = sub.add_parser("find", help="word match on name, desc, words, case desc, notes")
    p.add_argument("words", nargs="+")
    p = sub.add_parser("show", help="one entry")
    p.add_argument("name")
    p.add_argument("--case")
    p.add_argument("--script", action="store_true")
    p = sub.add_parser("add", help="add or update an entry (old script goes to old/)")
    p.add_argument("name")
    p.add_argument("--file", required=True)
    p.add_argument("--desc")
    p.add_argument("--case")
    p.add_argument("--words")
    for field in TYPED_LISTS:
        p.add_argument(f"--{field}", help=f"comma-separated {field}; empty text clears the list")
    p.add_argument("--xclass", choices=sorted(XCLASSES))
    p = sub.add_parser("seed", help="register the repo seed procedures with typed fields in a given store")
    p.add_argument("--store", required=True, help="store folder (the seed never uses the default store)")
    p.add_argument("--seed", help="seed folder (default: playbook_seed in the package)")
    p = sub.add_parser("note", help="add one dated note line")
    p.add_argument("name")
    p.add_argument("text", nargs="+")
    p = sub.add_parser("run", help="run a case; args after --")
    p.add_argument("name")
    p.add_argument("--case")
    p = sub.add_parser("index", help="one line for each entry (the most used entries, in name order)")
    p.add_argument("--max-lines", type=int, default=40)
    sub.add_parser("graph", help="derive script, skill, artifact and system nodes from local files")
    p = sub.add_parser("chain", help="find a shortest executable artifact path; do not run it")
    p.add_argument("--from", dest="from_type", required=True, choices=sorted(ARTIFACT_TYPES))
    p.add_argument("--to", dest="to_type", required=True, choices=sorted(ARTIFACT_TYPES))
    p = sub.add_parser("report", help="runs, exit 0 share, characters saved, outside result")
    p.add_argument("--days", type=float)
    p = sub.add_parser("mine", help="inline scripts and helpers that the sessions wrote again: candidates for `add`")
    p.add_argument("--days", type=float, default=14.0)
    p.add_argument("--min", type=int, default=3, dest="min_calls")
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--show", type=int)
    for sp in sub.choices.values():
        sp.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "run":
            rc, row = cmd_run(a.name, a.case, run_args)
            if a.json:
                print(json.dumps(row, sort_keys=True), file=sys.stderr)
            return rc
        if a.cmd == "list":
            res = cmd_list()
        elif a.cmd == "find":
            res = cmd_find(a.words)
        elif a.cmd == "show":
            res = cmd_show(a.name, a.case, a.script)
        elif a.cmd == "add":
            metadata = {k: [v.strip() for v in getattr(a, k).split(",") if v.strip()]
                        for k in TYPED_LISTS if getattr(a, k) is not None}
            if a.xclass is not None:
                metadata["xclass"] = a.xclass
            res = cmd_add(a.name, a.file, a.desc, a.case, a.words, metadata=metadata)
        elif a.cmd == "seed":
            res = cmd_seed(a.store, a.seed)
        elif a.cmd == "note":
            res = cmd_note(a.name, " ".join(a.text))
        elif a.cmd == "index":
            res = cmd_index(a.max_lines)
        elif a.cmd in ("graph", "chain"):
            from .playbook_graph import build_graph, find_chain
            graph = build_graph()
            res = graph if a.cmd == "graph" else find_chain(graph, a.from_type, a.to_type)
        elif a.cmd == "mine":
            res = cmd_mine(a.days, a.min_calls, a.top, a.show)
        else:
            res = cmd_report(a.days)
    except PlaybookError as e:
        print(f"playbook: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 — a write error gives an error code, not a traceback
        print(f"playbook: {a.cmd} failed ({type(e).__name__})", file=sys.stderr)
        return 1
    print(json.dumps(res, sort_keys=True) if a.json else _fmt(a.cmd, res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
