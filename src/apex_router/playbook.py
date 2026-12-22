"""Playbook store: a local store of scripts and notes that agents use again (owner order: keep earlier work).

Why: in 14 days, 4,726 bash calls held an inline script (58 % of all bash characters). One helper was written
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
        apex-router playbook run NAME [--case C] [-- ARGS]
        apex-router playbook index [--max-lines N]
        apex-router playbook report [--days N]
Each command takes ``--json``.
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

def _valid_entry(e, name: str) -> bool:
    if not isinstance(e, dict) or e.get("name") != name or not isinstance(e.get("desc"), str):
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
    p = d / "entry.json"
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


def notes(name: str) -> list[str]:
    p = entry_dir(name) / "notes.md"
    try:
        return [ln for ln in p.read_text().splitlines() if ln.strip()]
    except OSError:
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
             "updated": e.get("updated")} for e in entries]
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
        for ln in notes(e["name"]):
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
           "created": e.get("created"), "updated": e.get("updated"), "notes": notes(name)}
    if script:
        c = case or DEFAULT_CASE
        if c not in e["cases"]:
            raise PlaybookError(f"no case {c} in {name}")
        res["case"] = c
        res["script"] = _case_file(d, e["cases"][c]["file"]).read_text()
    return res


def cmd_add(name: str, file: str, desc: str | None = None, case: str | None = None,
            words: str | None = None) -> dict:
    _check_name(name)
    c = _check_name(case or DEFAULT_CASE, "case name")
    src = Path(file)
    if src.suffix not in EXTS:
        raise PlaybookError("script file must end in .sh or .py")
    if not src.is_file():
        raise PlaybookError("script file not found")
    if desc is not None and (len(desc) > DESC_MAX or "\n" in desc):
        raise PlaybookError(f"desc must be one line of {DESC_MAX} characters or fewer")
    data = src.read_bytes()
    d = entry_dir(name)
    now = _now_iso()
    try:
        e = load(name)
        created = False
    except PlaybookError:
        if (d / "entry.json").exists():
            raise
        if not desc:
            raise PlaybookError("a new entry needs --desc")
        e = {"name": name, "desc": desc, "words": [], "cases": {}, "created": now}
        created = True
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


def cmd_note(name: str, text: str) -> dict:
    e = load(name)
    line = " ".join(str(text).split())
    if not line:
        raise PlaybookError("empty note")
    d = entry_dir(name)
    p = d / "notes.md"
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
    entries.sort(key=lambda e: (-counts.get(e["name"], 0), e["name"]))
    lines = [f"{e['name']}: {e['desc']} [{', '.join(sorted(e['cases']))}]" for e in entries]
    n = max(0, int(max_lines))
    return {"lines": lines[:n], "total": len(lines), "skipped": skipped}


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

def _fmt(cmd: str, res: dict) -> str:
    if cmd == "list":
        out = [f"{r['name']}: {r['desc']} [{', '.join(r['cases'])}] runs={r['runs']}" for r in res["entries"]]
        out.append(f"{len(res['entries'])} entries, {res['skipped']} skipped")
        return "\n".join(out)
    if cmd == "find":
        out = [f"{h['name']}: {h['desc']} [{', '.join(h['cases'])}] score={h['score']}" for h in res["hits"]]
        return "\n".join(out) if out else "no match"
    if cmd == "show":
        if "script" in res:
            return res["script"].rstrip("\n")
        out = [f"{res['name']}: {res['desc']}", f"words: {', '.join(res['words'])}"]
        for c, v in res["cases"].items():
            out.append(f"case {c}: {v['file']} version={v['version']} {v['desc']}".rstrip())
        out += ["notes:"] + [f"  {n}" for n in res["notes"]] if res["notes"] else []
        return "\n".join(out)
    if cmd == "add":
        s = f"{'added' if res['created'] else 'updated'} {res['name']} case {res['case']} version {res['version']}"
        return s + (f" (old {res['old_version']} kept in old/)" if res["kept_old"] else "")
    if cmd == "note":
        return f"{res['name']}: {res['note']}"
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
    p = sub.add_parser("note", help="add one dated note line")
    p.add_argument("name")
    p.add_argument("text", nargs="+")
    p = sub.add_parser("run", help="run a case; args after --")
    p.add_argument("name")
    p.add_argument("--case")
    p = sub.add_parser("index", help="one line for each entry, most used first")
    p.add_argument("--max-lines", type=int, default=40)
    p = sub.add_parser("report", help="runs, exit 0 share, characters saved, outside result")
    p.add_argument("--days", type=float)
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
            res = cmd_add(a.name, a.file, a.desc, a.case, a.words)
        elif a.cmd == "note":
            res = cmd_note(a.name, " ".join(a.text))
        elif a.cmd == "index":
            res = cmd_index(a.max_lines)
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
