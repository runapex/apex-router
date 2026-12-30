"""`apex-router arena <session id | 4+ char prefix | latest>`: a read-only live map of one pi main session.

Options: --once (print one frame), --replay SPEED (play a finished session from its files), --no-color, --ascii,
--fps 2..4, --size WxH (--once), --cwd DIR (limit the lookup),
--all (also the older ended units). Exit 0 ok, 1 no session or unreadable,
2 usage error or many matches in non-tty mode. docs/DESIGN-arena.md.
"""
from __future__ import annotations

import argparse
import copy
import locale
import os
import queue
import select
import signal
import sys
import threading
import time
from pathlib import Path

from . import model as M
from . import sources as S

POLL_S = 0.25
NEEDS_REFRESH_S = 15.0
INSTALL_HINT = ("arena: the view needs rich (the [arena] extra); install it: "
                "uv tool install --force \"<apex-router repo>[proxy,arena]\"")


def rich_missing() -> bool:
    """True when rich does not import. The core package has no dependencies; rich comes with the [arena] extra."""
    try:
        import rich.console  # noqa: F401
        import rich.live  # noqa: F401
        import rich.text  # noqa: F401
    except ImportError:
        return True
    return False


class _Signalled(Exception):
    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


def _raise_signal(signum, _frame):
    for sig in (signal.SIGTERM, signal.SIGHUP):     # a second signal must not break the terminal restore
        signal.signal(sig, signal.SIG_IGN)
    raise _Signalled(signum)


def _parse(argv):
    ap = argparse.ArgumentParser(prog="apex-router arena", description="Read-only live map of one pi main session "
                                 "and its agents. Quitting the view leaves every session running.")
    ap.add_argument("session", nargs="?", default="latest", help="session id, a prefix of 4+ chars, or latest")
    ap.add_argument("--once", action="store_true", help="print one frame and exit")
    ap.add_argument("--replay", type=float, metavar="SPEED", help="play the session from its files at SPEED x")
    ap.add_argument("--no-color", action="store_true")
    ap.add_argument("--ascii", action="store_true", help="ASCII glyphs only")
    ap.add_argument("--fps", type=int, default=2, choices=(2, 3, 4))
    ap.add_argument("--all", action="store_true", dest="show_all",
                    help="show all units; default: running, needs and ended in the last 30 min (key A toggles)")
    ap.add_argument("--size", metavar="WxH", help="frame size for --once (default: terminal, else 80x24)")
    ap.add_argument("--cwd", help="look up sessions of this working directory only")
    ap.add_argument("--sessions-dir", type=Path, help=argparse.SUPPRESS)
    ap.add_argument("--jobs-home", type=Path, help=argparse.SUPPRESS)
    return ap.parse_args(argv)


def _size(arg: str | None, tty: bool) -> tuple[int, int]:
    if arg:
        w, _, h = arg.lower().partition("x")
        return int(w), int(h)
    if tty:
        sz = os.get_terminal_size()
        return sz.columns, sz.lines
    return 80, 24


def no_color_wanted(flag: bool, tty: bool) -> bool:
    return flag or "NO_COLOR" in os.environ or os.environ.get("TERM") == "dumb" or not tty


def ascii_wanted(flag: bool) -> bool:
    enc = (getattr(sys.stdout, "encoding", None) or locale.getpreferredencoding(False) or "").lower()
    return flag or "utf" not in enc


def _console(no_color: bool, width=None, height=None, file=None):
    from rich.console import Console
    kw = {"no_color": no_color, "highlight": False, "soft_wrap": False}
    if no_color:
        kw["color_system"] = None
    if width:
        kw.update(width=width, height=height)
    return Console(file=file, **kw)


def main(argv=None) -> int:
    try:
        a = _parse(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as e:
        return int(e.code or 0)
    if rich_missing():
        print(INSTALL_HINT, file=sys.stderr)
        return 2
    if a.replay is not None and not (a.replay > 0 and a.replay < 1e6):
        print("arena: --replay needs a speed above 0", file=sys.stderr)
        return 2
    root = a.sessions_dir or S.sessions_root()
    a.sessions_root = root
    jobs = S.jobs_dirs(a.jobs_home)
    tty_out, tty_in = sys.stdout.isatty(), sys.stdin.isatty()
    try:
        path = S.find_session(a.session, root, a.cwd)
    except S.LookupFailed as e:
        print(f"arena: {e}", file=sys.stderr)
        if e.matches:
            for i, p in enumerate(e.matches[:20], 1):
                print(f"{i:>3} {time.strftime('%Y-%m-%d %H:%M', time.localtime(S._mtime(p)))} "
                      f"{S.session_id_of(p)} {p.parent.name}", file=sys.stderr)
            if tty_in and tty_out and not a.once:
                try:
                    k = int(input("number: "))
                    path = e.matches[k - 1]
                except (ValueError, IndexError, EOFError, KeyboardInterrupt):
                    return 2
            else:
                return e.code
        else:
            return e.code
    try:
        with open(path, "rb") as fh:
            fh.read(1)
    except OSError as e:
        print(f"arena: cannot read {path}: {e.strerror or e}", file=sys.stderr)
        return 1
    no_color = no_color_wanted(a.no_color, tty_out)
    ascii_ = ascii_wanted(a.ascii)
    if a.session == "latest" and not a.once:
        print(f"arena: latest session {S.session_id_of(path)} (modified {time.strftime('%H:%M:%S', time.localtime(S._mtime(path)))})",
              file=sys.stderr)
    if a.once:
        return _once(path, jobs, a, no_color, ascii_, tty_out)
    if a.replay is not None:
        return _run(path, jobs, a, no_color, ascii_, tty_in and tty_out, replay=S.timeline(path, jobs))
    return _run(path, jobs, a, no_color, ascii_, tty_in and tty_out)


def inbox_needs(jobs: list, sessions_root) -> frozenset | None:
    """Ids that ``agent_inbox.collect`` counts as needs: the one needs rule (xval 9rgd). Read only (no cache write).
    None when the collect fails or is not complete: then the map folds nothing."""
    try:
        from .. import agent_inbox
        rh = Path(jobs[0]).parent if jobs else None
        doc = agent_inbox.collect(router_home=rh, pi_sessions=sessions_root, save_cache=False)
        ids = frozenset(i["id"] for i in doc["items"] if i.get("group") == "needs")
    except Exception:  # noqa: BLE001 — no needs result: nothing folds, never a crash
        return None
    if doc.get("complete") is not True or len(ids) != doc.get("counts", {}).get("needs"):
        return None
    return ids


class _NeedsPoller:
    """The first needs result at once, then a new one every NEEDS_REFRESH_S in a daemon thread."""

    def __init__(self, jobs: list, sessions_root):
        self.jobs, self.root = jobs, sessions_root
        self.value = inbox_needs(jobs, sessions_root)
        self.stop = threading.Event()
        threading.Thread(target=self._loop, name="arena-needs", daemon=True).start()

    def _loop(self) -> None:
        while not self.stop.wait(NEEDS_REFRESH_S):
            self.value = inbox_needs(self.jobs, self.root)


def _once(path, jobs, a, no_color, ascii_, tty_out) -> int:
    from .view import View, render
    w, h = _size(a.size, tty_out)
    st = M.new_state()
    if a.replay is not None:
        evs = S.timeline(path, jobs)
        for e in evs:
            M.apply(st, e)
        now, mode, feed_age = st.last_ts, f"REPLAY x{a.replay:g} END", None
    else:
        feed = S.Feed(path, jobs)
        try:
            for e in feed.drain():
                M.apply(st, e)
        finally:
            feed.close()
        now = time.time()
        mode, feed_age = "LIVE", (now - S._mtime(path))
    st.needs = inbox_needs(jobs, getattr(a, "sessions_root", None))
    con = _console(no_color, w, h)
    con.print(render(st, View(show_all=a.show_all), w, h, now, ascii_=ascii_, mode=mode, feed_age=feed_age))
    return 0


# ---- live loop --------------------------------------------------------------------------------------------------

_SEQ = {b"\x1b[A": "up", b"\x1b[B": "down", b"\x1bOA": "up", b"\x1bOB": "down", b"\t": "tab", b"\r": "enter",
        b"\n": "enter", b" ": " ", b"\x03": "ctrl-c"}


def decode_keys(data: bytes) -> list[str]:
    """Raw terminal bytes -> key names (arrows, tab, enter, space, ctrl-c, printable letters)."""
    out, i = [], 0
    while i < len(data):
        for seq, name in _SEQ.items():
            if data.startswith(seq, i):
                out.append(name)
                i += len(seq)
                break
        else:
            if data[i:i + 1] == b"\x1b":
                j = i + 1
                while j < len(data) and j < i + 6 and not (64 <= data[j] <= 126 and j > i + 1):
                    j += 1
                i = j + 1
                continue
            ch = chr(data[i]) if data[i] < 128 else ""
            if ch.isprintable() and ch:
                out.append(ch)
            i += 1
    return out


class KeyReader:
    """Reads keys in a thread with the terminal in cbreak mode. The constructor only saves the terminal mode;
    ``start`` sets cbreak mode and starts the thread; ``close`` restores the saved mode (also after a part start)."""

    def __init__(self, fd: int):
        import termios
        self.fd, self.q, self.stop = fd, queue.Queue(), threading.Event()
        self.old = termios.tcgetattr(fd)
        self.t: threading.Thread | None = None

    def start(self) -> "KeyReader":
        import tty
        tty.setcbreak(self.fd)
        self.t = threading.Thread(target=self._loop, daemon=True)
        self.t.start()
        return self

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                r, _, _ = select.select([self.fd], [], [], 0.1)
                if r:
                    data = os.read(self.fd, 64)
                    if not data:
                        return
                    for k in decode_keys(data):
                        self.q.put(k)
            except (OSError, ValueError):
                return

    def keys(self) -> list[str]:
        out = []
        while True:
            try:
                out.append(self.q.get_nowait())
            except queue.Empty:
                return out

    def close(self) -> None:
        import termios
        self.stop.set()
        try:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)
        except (OSError, termios.error):
            pass


def _run(path, jobs, a, no_color, ascii_, interactive: bool, replay: list | None = None) -> int:
    from rich.live import Live

    from .view import View, handle_key, render, render_lines
    st = M.new_state()
    feed = None if replay is not None else S.Feed(path, jobs)
    needs = _NeedsPoller(jobs, getattr(a, "sessions_root", None))
    view = View(show_all=getattr(a, "show_all", False))
    frozen = None
    con = _console(no_color)
    frame_s = 1.0 / a.fps
    wall0 = time.monotonic()
    t0 = replay[0]["ts"] if replay else None
    ri = 0
    # Each terminal resource is registered for cleanup BEFORE it changes the terminal; one finally block restores
    # all registered resources. SIGTERM and SIGHUP raise _Signalled; the exit code is then 128 + signal number.
    keys = KeyReader(sys.stdin.fileno()) if interactive else None      # saves the mode, no terminal change yet
    ctx = Live(console=con, screen=True, auto_refresh=False, redirect_stdout=False, redirect_stderr=False) \
        if interactive else None
    cleanup: list = []
    old_sig: dict = {}
    last_frame, last_ver = 0.0, -1
    rc = 0
    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            try:
                old_sig[sig] = signal.signal(sig, _raise_signal)
            except (ValueError, OSError):
                pass
        if keys is not None:
            cleanup.append(keys.close)
            keys.start()
        if ctx is not None:
            cleanup.append(lambda: _leave_live(ctx, con))
            ctx.__enter__()
        while not view.quit:
            if replay is not None:
                now = t0 + (time.monotonic() - wall0) * a.replay
                while ri < len(replay) and replay[ri]["ts"] <= now:
                    M.apply(st, replay[ri])
                    ri += 1
                mode = f"REPLAY x{a.replay:g} {time.strftime('%m-%d %H:%M:%S', time.localtime(now))}" + \
                    (" END" if ri >= len(replay) else "")
                feed_age = None
                if ri >= len(replay):
                    now = st.last_ts or now
            else:
                for e in feed.poll():
                    M.apply(st, e)
                now = time.time()
                mode = "LIVE"
                feed_age = now - max(S._mtime(path), feed.last_read or 0.0)
            if needs.value != st.needs:
                st.needs = needs.value
                st.version += 1
            pressed = False
            for k in keys.keys() if keys else []:
                pressed = True
                was = view.paused
                view = handle_key(view, k, st, now)
                if view.paused and not was:
                    frozen = copy.deepcopy(st)
                elif not view.paused:
                    frozen = None
            tick = time.monotonic()
            if tick - last_frame >= frame_s and (st.version != last_ver or tick - last_frame >= 1.0 or pressed):
                if ctx is not None:
                    w, h = con.size
                    ctx.update(render(st, view, w, h, now, ascii_=ascii_, mode=mode, feed_age=feed_age,
                                      body=frozen), refresh=True)
                elif st.version != last_ver:
                    for line in render_lines(st, view, 80, 24, now, ascii_=ascii_, mode=mode, feed_age=feed_age):
                        print(line.plain.rstrip())
                    print(flush=True)
                last_frame, last_ver = tick, st.version
            if ctx is None and replay is not None and ri >= len(replay) and last_ver == st.version:
                break       # non-tty replay: the last frame is printed; stop at the end
            time.sleep(min(POLL_S, frame_s))
    except KeyboardInterrupt:
        pass
    except _Signalled as e:
        rc = 128 + e.signum
    finally:
        needs.stop.set()
        late = _restore(cleanup, feed, old_sig)
    if late and not rc:
        rc = 128 + late
    return rc


def _leave_live(ctx, con) -> None:
    """Stop the Live display, then leave the alternate screen and show the cursor also after a part entry."""
    try:
        ctx.__exit__(None, None, None)
    finally:
        con.set_alt_screen(False)
        con.show_cursor(True)


def _restore(cleanup: list, feed, old_sig: dict) -> int:
    """Run every registered cleanup (newest first), close the feed, put back the signal handlers.
    During the cleanup a SIGTERM or SIGHUP is only recorded, so it cannot stop the cleanup half way.
    Returns the number of a recorded signal, else 0."""
    late: list = []
    for sig in old_sig:
        try:
            signal.signal(sig, lambda signum, _f: late.append(signum))
        except (ValueError, OSError):
            pass
    try:
        for fn in reversed(cleanup):
            try:
                fn()
            except Exception:       # noqa: BLE001 - one failed restore must not skip the next
                pass
        if feed is not None:
            try:
                feed.close()
            except Exception:       # noqa: BLE001
                pass
    finally:
        for sig, h in old_sig.items():
            try:
                signal.signal(sig, h)
            except (ValueError, OSError):
                pass
    return late[0] if late else 0
