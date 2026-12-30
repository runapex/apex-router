"""Arena data sources: session lookup, file tailers, line adapters and the live feed. Read-only.

The arena never writes a job, label or session file and never sends a signal. It keeps its own byte offsets;
``meta.events_offset`` belongs to the job manager and is not used here.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

MAX_LINE = 8 << 20        # a longer line is dropped (counted in Tailer.dropped)
CHUNK = 4 << 20           # bytes read from one file in one poll
META_MAX = 1 << 20        # a larger meta.json is not read
DISCOVER_S = 2.0          # parent-link scan of the job folder
SKIP_PREFIX = (b'{"type":"message_update"', b'{"type":"tool_execution_update"')
_VERDICT = re.compile(rb"VERDICT\W{0,6}(NO-GO|GO)\b")
_DONE = re.compile(r"Sub-agent job (\d{14}-[0-9a-z]{4})\b")
_JOB_ID = re.compile(r"^\d{14}-[0-9a-z]{4}$")


# ---- paths and lookup ------------------------------------------------------------------------------------------

def sessions_root() -> Path:
    v = os.environ.get("APEX_PI_SESSIONS")
    return Path(v) if v else Path.home() / ".pi" / "agent" / "sessions"


def jobs_dirs(base: Path | None = None) -> list[Path]:
    if base is None:
        v = os.environ.get("APEX_ROUTER_HOME")
        base = Path(v) if v else Path.home() / ".apex-router"
    return [base / "pi-jobs", base / "pi-jobs-archive"]


def session_id_of(path: Path) -> str:
    name = path.name[:-6] if path.name.endswith(".jsonl") else path.name
    return name.split("_", 1)[1] if "_" in name else name


def cwd_slug(cwd: str) -> str:
    return "--" + cwd.strip("/").replace("/", "-") + "--"


def _session_files(root: Path, cwd: str | None = None) -> list[Path]:
    out = []
    try:
        dirs = [root / cwd_slug(cwd)] if cwd else [d for d in root.iterdir() if d.is_dir()]
    except OSError:
        return out
    for d in dirs:
        try:
            out.extend(p for p in d.iterdir() if p.name.endswith(".jsonl"))
        except OSError:
            continue
    return out


class LookupFailed(Exception):
    def __init__(self, code: int, msg: str, matches: list | None = None):
        super().__init__(msg)
        self.code, self.matches = code, matches or []


def find_session(arg: str | None, root: Path, cwd: str | None = None) -> Path:
    """Session file for a full id, a prefix of 4+ chars or ``latest``. Raises LookupFailed (code 1 or 2)."""
    arg = (arg or "latest").strip()
    files = _session_files(root, cwd)
    if arg == "latest":
        mains = [p for p in files if not session_id_of(p).startswith("apexjob-")]
        if not mains:
            raise LookupFailed(1, f"no session file in {root}")
        return max(mains, key=_mtime)
    if len(arg) < 4:
        raise LookupFailed(2, "a session prefix needs 4 or more characters")
    exact = [p for p in files if session_id_of(p) == arg]
    if len(exact) == 1:
        return exact[0]
    hits = exact or [p for p in files if session_id_of(p).startswith(arg)]
    if not hits:
        raise LookupFailed(1, f"no session matches {arg!r} in {root}")
    if len(hits) > 1:
        hits.sort(key=_mtime, reverse=True)
        raise LookupFailed(2, f"{len(hits)} sessions match {arg!r}", hits)
    return hits[0]


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


# ---- tailer ----------------------------------------------------------------------------------------------------

class Tailer:
    """Incremental reader of one append-only file: own byte offset, a bounded partial-line buffer, rotation.

    Rotation: a new inode at the path ends the old generation (the rest of the old file is read first through the
    open handle), then the new file starts at byte 0. A truncation (size below the offset) starts again at 0.
    ``relocate`` follows a file that moved (job folder archived): the same inode keeps the offset.
    """

    def __init__(self, path: Path, max_line: int = MAX_LINE, chunk: int = CHUNK):
        self.path, self.max_line, self.chunk = Path(path), max_line, chunk
        self.fh = None
        self.ino = None
        self.off = 0
        self.gen = 0
        self.buf = b""
        self.buf_off = 0
        self.skip = False
        self.dropped = 0
        self.eof = False

    def close(self) -> None:
        if self.fh is not None:
            try:
                self.fh.close()
            except OSError:
                pass
            self.fh = None

    def relocate(self, path: Path) -> None:
        self.path = Path(path)

    def _open(self) -> bool:
        try:
            fh = open(self.path, "rb")
        except OSError:
            return False
        self.fh, self.ino = fh, os.fstat(fh.fileno()).st_ino
        return True

    def _drain(self, out: list) -> None:
        while True:
            data = self.fh.read(self.chunk)
            if not data:
                return
            self._feed(data, out)

    def poll(self) -> list[tuple[tuple, bytes]]:
        """New complete lines as ((generation, start offset), bytes). Never raises on I/O errors."""
        out: list = []
        try:
            st = os.stat(self.path)
        except OSError:
            st = None
        try:
            if self.fh is None:
                prev = self.ino
                if st is None or not self._open():
                    self.eof = True
                    return out
                if prev is not None and self.ino != prev:    # a new file at the path: a new generation
                    self.gen += 1
                    self.off, self.buf, self.buf_off, self.skip = 0, b"", 0, False
            elif st is None:
                self._drain(out)          # the file was deleted: read the rest, then free the descriptor
                self.close()
                self.eof = True
                return out
            elif st is not None and st.st_ino != self.ino:
                self._drain(out)          # rest of the old generation
                self._flush(out)
                self.close()
                self.gen += 1
                self.off, self.buf, self.buf_off, self.skip = 0, b"", 0, False
                if not self._open():
                    return out
            elif st is not None and st.st_size < self.off:
                self.gen += 1
                self.off, self.buf, self.buf_off, self.skip = 0, b"", 0, False
            self.fh.seek(self.off)
            data = self.fh.read(self.chunk)
            self._feed(data, out)
            self.eof = len(data) < self.chunk
        except OSError:
            self.close()
        return out

    def _flush(self, out: list) -> None:
        if self.buf and not self.skip:
            out.append(((self.gen, self.buf_off), self.buf))
        self.buf, self.skip = b"", False

    def _feed(self, data: bytes, out: list) -> None:
        if not data:
            return
        start = 0
        base = self.off
        self.off += len(data)
        while True:
            nl = data.find(b"\n", start)
            if nl < 0:
                rest = data[start:]
                if self.skip:
                    return
                if not self.buf:
                    self.buf_off = base + start
                if len(self.buf) + len(rest) > self.max_line:
                    self.buf, self.skip = b"", True
                    self.dropped += 1
                else:
                    self.buf += rest
                return
            piece = data[start:nl]
            if self.skip:
                self.skip = False
            elif self.buf:
                line = self.buf + piece
                if len(line) <= self.max_line:
                    out.append(((self.gen, self.buf_off), line))
                else:
                    self.dropped += 1
                self.buf = b""
            elif len(piece) > self.max_line:
                self.dropped += 1
            elif piece:
                out.append(((self.gen, base + start), piece))
            start = nl + 1


# ---- adapters: one source line -> normalized events -------------------------------------------------------------

def iso_ts(v) -> float | None:
    if not isinstance(v, str) or not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def ms_ts(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        f = float(v) / 1000.0
    except (OverflowError, ValueError):
        return None
    return f if 0 < f < 1e11 else None


def _loads(line: bytes):
    try:
        d = json.loads(line)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    return d if isinstance(d, dict) else None


def _detail(tool, args) -> str | None:
    """A short, text-free detail of a tool call: job ids of a wait, the agent of a spawn."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            return None
    if not isinstance(args, dict):
        return None
    if tool == "agent_wait":
        ids = args.get("job_ids")
        if isinstance(ids, list):
            return ",".join(str(i)[-4:] for i in ids[:4] if isinstance(i, str)) + ("+" if len(ids) > 4 else "")
    if tool == "agent_spawn" and isinstance(args.get("agent"), str):
        return args["agent"][:12]
    return None


def _usage(msg: dict) -> dict:
    u = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
    cost = u.get("cost")
    return {
        "cost": cost.get("total") if isinstance(cost, dict) else None,
        "tok_in": u.get("input"), "tok_out": u.get("output"), "tok_cache": u.get("cacheRead"),
    }


def session_events(d: dict, main: str, key: tuple, recv: float | None = None) -> list[dict]:
    """Events from one line of a main session file (pi session format, version 3)."""
    t = d.get("type")
    ts = iso_ts(d.get("timestamp"))
    ev: list[dict] = []
    if t == "session":
        ev.append({"k": "session", "u": main, "cwd": d.get("cwd") if isinstance(d.get("cwd"), str) else None, "ts": ts})
    elif t == "model_change":
        ev.append({"k": "model", "u": main, "model": d.get("modelId"), "provider": d.get("provider"), "ts": ts})
    elif t == "compaction":
        ev.append({"k": "compaction", "u": main, "ts": ts})
    elif t == "custom" and d.get("customType") == "apex-owner-stop" and isinstance(d.get("data"), dict):
        data = d["data"]
        if data.get("sessionId") in (None, main):
            ev.append({"k": "stop", "u": main, "stopped": data.get("stopped") is True,
                       "ts": ms_ts(data.get("updatedAt")) or ts})
    elif t == "custom_message" and d.get("customType") == "apex-agent-done":
        m = _DONE.search(str(d.get("content") or "")[:200])
        if m:
            ev.append({"k": "result", "u": main, "child": m.group(1), "ts": ts})
    elif t == "message" and isinstance(d.get("message"), dict):
        msg = d["message"]
        role = msg.get("role")
        mts = ms_ts(msg.get("timestamp")) or ts
        if role == "user":
            ev.append({"k": "user", "u": main, "ts": mts})
        elif role == "assistant":
            e = {"k": "msg", "u": main, "role": "assistant", "ts": mts, "model": msg.get("model"),
                 "provider": msg.get("provider"), "stop_reason": msg.get("stopReason"),
                 "error": str(msg.get("errorMessage") or "")[:200]}
            e.update(_usage(msg))
            ev.append(e)
            for b in msg.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "toolCall":
                    ev.append({"k": "tool_start", "u": main, "call": b.get("id"), "tool": b.get("name"), "ts": mts,
                               "detail": _detail(b.get("name"), b.get("arguments"))})
        elif role == "toolResult":
            ev.append({"k": "tool_end", "u": main, "call": msg.get("toolCallId"), "tool": msg.get("toolName"),
                       "error": msg.get("isError") is True, "ts": mts})
            det = msg.get("details")
            if msg.get("toolName") == "agent_spawn" and isinstance(det, dict) and isinstance(det.get("id"), str):
                ev.append({"k": "spawn", "u": main, "child": det["id"], "ts": mts})
    for i, e in enumerate(ev):
        e["key"] = key + (i,)
    return ev


class JobStream:
    """Adapter state of one job events.jsonl: the last source time (tool events carry no time)."""

    def __init__(self, job: str):
        self.job = job
        self.last_ts: float | None = None

    def events(self, d: dict, key: tuple, recv: float | None = None) -> list[dict]:
        t = d.get("type")
        u = self.job
        ev: list[dict] = []
        if t == "session":
            self.last_ts = iso_ts(d.get("timestamp")) or self.last_ts
        elif t in ("message_start", "message_end"):
            msg = d.get("message") if isinstance(d.get("message"), dict) else {}
            self.last_ts = ms_ts(msg.get("timestamp")) or self.last_ts
            if t == "message_end" and msg.get("role") == "assistant":
                e = {"k": "msg", "u": u, "role": "assistant", "ts": self.last_ts, "model": msg.get("model"),
                     "provider": msg.get("provider"), "stop_reason": msg.get("stopReason"),
                     "error": str(msg.get("errorMessage") or "")[:200]}
                e.update(_usage(msg))
                ev.append(e)
        else:
            ts = recv if recv is not None else self.last_ts
            if t == "tool_execution_start":
                ev.append({"k": "tool_start", "u": u, "call": d.get("toolCallId"), "tool": d.get("toolName"), "ts": ts,
                           "detail": _detail(d.get("toolName"), d.get("args"))})
            elif t == "tool_execution_end":
                ev.append({"k": "tool_end", "u": u, "call": d.get("toolCallId"), "tool": d.get("toolName"),
                           "error": d.get("isError") is True, "ts": ts})
                res = d.get("result") if isinstance(d.get("result"), dict) else {}
                det = res.get("details")
                if d.get("toolName") == "agent_spawn" and isinstance(det, dict) and isinstance(det.get("id"), str):
                    ev.append({"k": "spawn", "u": u, "child": det["id"], "ts": ts})
            elif t == "agent_end":
                ev.append({"k": "end", "u": u, "ts": ts})
            elif t == "compaction_start":
                ev.append({"k": "compaction", "u": u, "ts": ts})
            elif t == "auto_retry_start":
                ev.append({"k": "retry", "u": u, "error": str(d.get("errorMessage") or "")[:200], "ts": ts})
        for i, e in enumerate(ev):
            e["key"] = key + (i,)
        return ev


def _argv_opt(argv, *names) -> str | None:
    if not isinstance(argv, list):
        return None
    for i, a in enumerate(argv[:-1]):
        if a in names and isinstance(argv[i + 1], str):
            return argv[i + 1]
    return None


def parent_of(meta: dict) -> str | None:
    """Parent unit id from the parent link of a job (meta.parent_session_id, else meta.parentSession)."""
    sid = meta.get("parent_session_id")
    if not (isinstance(sid, str) and sid):
        ps = meta.get("parentSession")
        sid = session_id_of(Path(ps)) if isinstance(ps, str) and ps else None
    if not sid:
        return None
    return sid[8:] if sid.startswith("apexjob-") else sid


def meta_fields(m: dict) -> dict:
    usage = m.get("usage") if isinstance(m.get("usage"), dict) else {}
    lt = m.get("last_tool")
    f = {
        "role": m.get("agent"), "kind": m.get("kind"), "state": m.get("state"), "reason": m.get("reason"),
        "cwd": m.get("cwd"), "repo": m.get("repo"), "branch": m.get("branch"), "head": m.get("head"),
        "arm": m.get("route_arm"), "xclass": m.get("xclass"),
        "last_tool": lt.split(":", 1)[0][:40] if isinstance(lt, str) else None,
        "cost": usage.get("cost"), "turns": usage.get("turns"), "tok_in": usage.get("input"),
        "tok_out": usage.get("output"), "max_cost": m.get("max_cost"),
        "created": ms_ts(m.get("created")), "started": ms_ts(m.get("started")), "ended": ms_ts(m.get("ended")),
        "last_event": ms_ts(m.get("last_event")),
        "model": m.get("model") if isinstance(m.get("model"), str) else _argv_opt(m.get("argv"), "--model", "-m"),
        "provider": _argv_opt(m.get("argv"), "--provider"),
        "parent": parent_of(m),
        # proven delivery only (xval 9rgd): meta.notified is also set when the notice was only held
        "delivered": ms_ts(m.get("delivered_at")),
    }
    return {k: v for k, v in f.items() if v is not None}


def meta_timeline(job: str, m: dict) -> list[dict]:
    """Meta of a finished job as dated events: queued at created, running at started, the final record at ended."""
    f = meta_fields(m)
    static = {k: v for k, v in f.items() if k not in ("state", "cost", "turns", "tok_in", "tok_out", "ended",
                                                         "last_event", "reason", "last_tool", "delivered")}
    out = [{"k": "meta", "u": job, "ts": f.get("created"), "f": {**static, "state": "queued"}}]
    if f.get("started"):
        out.append({"k": "meta", "u": job, "ts": f["started"], "f": {"state": "running"}})
    end = f.get("ended") or f.get("last_event") or f.get("started") or f.get("created")
    out.append({"k": "meta", "u": job, "ts": end, "f": f})
    return out


def read_meta(d: Path) -> dict | None:
    p = d / "meta.json"
    try:
        if p.stat().st_size > META_MAX:
            return None
        return _loads(p.read_bytes())
    except OSError:
        return None


# ---- feed: everything linked to one main session ----------------------------------------------------------------

class _Job:
    def __init__(self, jid: str, parent: str | None):
        self.id, self.parent = jid, parent
        self.dir: Path | None = None
        self.meta_sig = None
        self.meta: dict | None = None
        self.kind: str | None = None
        self.tail: Tailer | None = None
        self.stream = JobStream(jid)
        self.caught_up = False
        self.closed = False


class Feed:
    """Reads the main session file and every linked job. ``poll`` returns new normalized events.

    Live mode: a meta.json snapshot is one event at receive time. Replay mode (``replay=True``): a meta.json is
    a dated timeline (created, started, ended), so a later sort by time plays the session again.
    """

    def __init__(self, session: Path, jobs: list[Path], replay: bool = False, clock=time.time):
        self.session = Path(session)
        self.main = session_id_of(self.session)
        self.jobs_dirs = [Path(p) for p in jobs]
        self.replay, self.clock = replay, clock
        self.tail = Tailer(self.session)
        self.jobs: dict[str, _Job] = {}
        self.caught_up = False
        self.last_read: float | None = None
        self.last_discover = -1e18
        self.links: dict[str, str] = {}       # job id -> parent unit id, from parent links in metas
        self.scanned: set[str] = set()
        self.dropped: set[str] = set()        # listed here, but the meta parent link names another session

    # -- discovery
    def _add(self, jid: str, parent: str | None) -> None:
        if isinstance(jid, str) and _JOB_ID.match(jid) and jid not in self.jobs and jid not in self.dropped:
            self.jobs[jid] = _Job(jid, parent)

    def _discover(self, now: float) -> None:
        if now - self.last_discover < DISCOVER_S:
            return
        self.last_discover = now
        root = self.jobs_dirs[0] if self.jobs_dirs else None
        try:
            names = os.listdir(root) if root else []
        except OSError:
            names = None
        if names is None:
            names = []
        else:                             # evict the cache entries of job folders that are gone
            present = set(names)
            self.scanned &= present
            for jid in [k for k in self.links if k not in present]:
                del self.links[jid]
        for name in names:
            if name in self.scanned or not _JOB_ID.match(name):
                continue
            self.scanned.add(name)
            m = read_meta(root / name)
            if m is None:
                self.scanned.discard(name)    # meta.json not written yet: try again
                continue
            p = parent_of(m)
            if p:
                self.links[name] = p
        changed = True
        while changed:
            changed = False
            for jid, p in self.links.items():
                if jid not in self.jobs and jid not in self.dropped and p in self.dropped:
                    self.dropped.add(jid)         # a descendant of a dropped job never joins the map
                    changed = True
                elif jid not in self.jobs and jid not in self.dropped and (p == self.main or p in self.jobs):
                    self._add(jid, p)
                    changed = True

    def _locate(self, j: _Job) -> Path | None:
        for d in self.jobs_dirs:
            if (d / j.id / "meta.json").exists():
                return d / j.id
        return None

    # -- one poll
    def poll(self) -> list[dict]:
        now = self.clock()
        recv = now if (self.caught_up and not self.replay) else None
        out: list[dict] = []
        lines = self.tail.poll()
        if lines:
            self.last_read = now
        for (gen, off), line in lines:
            d = _loads(line)
            if d is None:
                continue
            for e in session_events(d, self.main, ("s", gen, off), recv):
                out.append(e)
                if e["k"] == "spawn":
                    self._add(e["child"], self.main)
        self._discover(now)
        for j in list(self.jobs.values()):
            if j.closed or j.id not in self.jobs:
                continue
            out.extend(self._poll_job(j, now))
        if self.tail.eof:
            self.caught_up = True
        if self.dropped:
            out = [e for e in out if e["k"] == "drop" or not (
                e.get("u") in self.dropped or e.get("child") in self.dropped
                or (e["k"] == "meta" and (e.get("f") or {}).get("parent") in self.dropped))]
        return out

    def _drop(self, j: _Job) -> list[dict]:
        """Remove a job whose meta parent link names another session, and every descendant of it (by spawn
        parent or meta parent link). A job with no parent link stays. Returns one drop event for each id."""
        out: list[dict] = []
        todo = [j.id]
        while todo:
            jid = todo.pop()
            if jid in self.dropped:
                continue
            x = self.jobs.pop(jid, None)
            if x is not None and x.tail is not None:
                x.tail.close()
            self.dropped.add(jid)
            out.append({"k": "drop", "u": jid, "ts": None})
            todo.extend(k for k, y in self.jobs.items() if y.parent == jid or self.links.get(k) == jid)
            todo.extend(k for k, p in self.links.items() if p == jid)
        return out

    def _poll_job(self, j: _Job, now: float) -> list[dict]:
        out: list[dict] = []
        if j.dir is None or not (j.dir / "meta.json").exists():
            j.dir = self._locate(j)
            if j.dir is None:
                if j.tail is not None:    # the job folder is gone: free the descriptor
                    j.tail.close()
                return out
            if j.tail is not None:
                j.tail.relocate(j.dir / "events.jsonl")
        mp = j.dir / "meta.json"
        try:
            st = mp.stat()
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            sig = None
        if sig is not None and sig != j.meta_sig:
            m = read_meta(j.dir)
            mp = parent_of(m) if m is not None else None
            if mp and (mp in self.dropped or (mp != self.main and mp != j.parent and mp not in self.jobs)):
                out.extend(self._drop(j))
                return out
            if m is not None:
                j.meta_sig, j.meta, j.kind = sig, m, m.get("kind")
                if self.replay:
                    out.extend(meta_timeline(j.id, m))
                else:
                    f = meta_fields(m)
                    ts = now if j.caught_up else (f.get("ended") or f.get("last_event") or f.get("created") or now)
                    out.append({"k": "meta", "u": j.id, "ts": ts, "f": f})
                if j.stream.last_ts is None:
                    j.stream.last_ts = ms_ts(m.get("started")) or ms_ts(m.get("created"))
                if j.parent and not parent_of(m):
                    out.append({"k": "meta", "u": j.id, "ts": None, "f": {"parent": j.parent}})
        if j.meta is None:
            return out
        if j.tail is None:
            j.tail = Tailer(j.dir / "events.jsonl")
        recv = now if (j.caught_up and not self.replay) else None
        lines = j.tail.poll()
        if lines:
            self.last_read = now
        xval = j.kind == "xval"
        for (gen, off), line in lines:
            if xval:
                hit = _VERDICT.findall(line)
                if hit:
                    vts = recv or ms_ts(j.meta.get("ended")) or ms_ts(j.meta.get("last_event"))
                    out.append({"k": "verdict", "u": j.id, "verdict": hit[-1].decode(), "ts": vts,
                                "key": (j.id, gen, off, 0)})
                continue
            if line.startswith(SKIP_PREFIX):
                continue
            d = _loads(line)
            if d is None:
                continue
            for e in j.stream.events(d, (j.id, gen, off), recv):
                out.append(e)
                if e["k"] == "spawn":
                    self._add(e["child"], j.id)
        if j.tail.eof:
            j.caught_up = True
            if j.meta.get("state") in ("done", "failed", "killed", "timed_out(idle)", "timed_out(wall)", "killed(cost)") \
                    and not lines:
                j.closed = True
                j.tail.close()
        return out

    def drain(self, max_polls: int = 10_000) -> list[dict]:
        """Poll until all files are read to the end and no new job appears (for --once and --replay)."""
        out: list[dict] = []
        for _ in range(max_polls):
            self.last_discover = -1e18
            before = len(self.jobs)
            got = self.poll()
            out.extend(got)
            busy = (not self.tail.eof) or any(j.tail is not None and not j.tail.eof for j in self.jobs.values())
            if not got and not busy and len(self.jobs) == before:
                break
        return out

    def close(self) -> None:
        self.tail.close()
        for j in self.jobs.values():
            if j.tail is not None:
                j.tail.close()


def timeline(session: Path, jobs: list[Path]) -> list[dict]:
    """All events of a session and its jobs, sorted by source time (stable). Events with no time keep their place
    after the last dated event of the same read order."""
    feed = Feed(session, jobs, replay=True)
    try:
        evs = feed.drain()
    finally:
        feed.close()
    evs = [e for e in evs if e["k"] != "drop" and e.get("u") not in feed.dropped
           and e.get("child") not in feed.dropped]
    last = None
    for e in evs:
        if e.get("ts") is None:
            e["ts"] = last
        else:
            last = e["ts"]
    first = next((e["ts"] for e in evs if e.get("ts") is not None), 0.0)
    for e in evs:
        if e["ts"] is None:
            e["ts"] = first
    order = sorted(range(len(evs)), key=lambda i: (evs[i]["ts"], 0 if evs[i]["k"] == "session" else 1, i))
    return [evs[i] for i in order]
