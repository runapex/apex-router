"""Post the exact bytes authorized by a same-session, single-use xval GO."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import urllib.request

from . import hosts as _hosts


def _stash_base() -> str:
    """https://<stash host> from ~/.apex-router/hosts.json or APEX_STASH_URL; "" when not configured."""
    return _hosts.base_url("stash")
from .pr_outcomes import stash_token

TARGET = re.compile(r"/rest/api/1\.0/projects/[A-Za-z0-9_-]+/repos/[A-Za-z0-9_.-]+/pull-requests/[1-9][0-9]*/comments")


def secure_open(path: Path, flags: int = os.O_RDONLY) -> int:
    """Open each path component without following symlinks, including ancestors."""
    parts = Path(os.path.abspath(path)).parts
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ValueError("A regular file is required")
        return fd
    finally:
        os.close(directory)


def secure_directory(path: Path) -> int:
    """Pin a directory without following symlinks."""
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in Path(os.path.abspath(path)).parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        return directory
    except BaseException:
        os.close(directory)
        raise


def ledger_file(directory: int, name: str, flags: int) -> int:
    fd = os.open(name, flags | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("A regular ledger file is required")
    return fd


def read_file(path: Path) -> tuple[bytes, os.stat_result]:
    with os.fdopen(secure_open(path), "rb") as stream:
        info = os.fstat(stream.fileno())
        return stream.read(), info


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Stash redirects are not allowed")


def post_comment(draft: Path, target: str, job: str) -> None:
    if os.environ.get("APEX_STASH_URL"):
        raise ValueError("post-comment uses ~/.apex-router/hosts.json only; unset APEX_STASH_URL")
    session = os.environ.get("PI_SESSION_ID")
    if not session:
        raise ValueError("PI_SESSION_ID must identify the current pi session")
    if not TARGET.fullmatch(target):
        raise ValueError("TARGET must be a Stash PR comments path")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", job):
        raise ValueError("Invalid xval job id")
    # Resolve the folder once (macOS /tmp is a link to /private/tmp); the file itself must still not be a link.
    draft = Path(os.path.realpath(draft.parent)) / draft.name
    payload, info = read_file(draft)
    body = json.loads(payload)
    if not isinstance(body, dict) or not isinstance(body.get("text"), str) or not body["text"].strip():
        raise ValueError("The JSON draft must have a nonempty text field")
    digest = hashlib.sha256(payload).hexdigest()
    home = Path(os.environ.get("APEX_HOME", Path.home() / ".apex-router"))
    job_dir = home / "pi-jobs" / job
    meta = json.loads(read_file(job_dir / "meta.json")[0])
    if (not isinstance(meta, dict) or meta.get("id") != job or meta.get("kind") != "xval" or meta.get("state") != "done"
            or meta.get("parent_session_id") != session):
        raise ValueError("The job must be a done xval in this session")
    started, ended = meta.get("started"), meta.get("ended")
    now = time.time() * 1000
    if (type(started) not in (int, float) or type(ended) not in (int, float)
            or not max(info.st_mtime_ns, info.st_ctime_ns) / 1_000_000 < started <= ended <= now):
        raise ValueError("The xval must start after the draft and finish before this post")
    task = meta.get("task")
    if not isinstance(task, str):
        raise ValueError("Missing xval task")
    lines = [line.strip() for line in task.splitlines()]
    for label, value in (("DRAFT-SHA256", digest), ("TARGET", target)):
        if [line for line in lines if line.startswith(label + ":")] != [f"{label}: {value}"]:
            raise ValueError(f"The xval {label} does not match the draft")
    result = read_file(job_dir / "result.md")[0].decode("utf-8").strip().splitlines()
    if not result or result[-1].strip() != "VERDICT: GO":
        raise ValueError("The xval must end with VERDICT: GO")
    token = stash_token()
    if not token:
        raise ValueError("STASH_ACCESS_TOKEN is not set")
    base = _stash_base()
    if not base:
        raise ValueError(_hosts.not_configured("stash"))
    request = urllib.request.Request(base + target, data=payload, method="POST",
                                     headers={"Authorization": f"Bearer {token}",
                                              "Content-Type": "application/json", "Accept": "application/json"})
    home_fd = secure_directory(home)
    try:
        try:
            os.mkdir("posts", mode=0o700, dir_fd=home_fd)
            os.fsync(home_fd)
        except FileExistsError:
            pass
        posts_fd = os.open("posts", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=home_fd)
    finally:
        os.close(home_fd)
    try:
        with os.fdopen(ledger_file(posts_fd, "lock", os.O_RDWR), "r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with os.fdopen(ledger_file(posts_fd, "used.jsonl", os.O_RDWR | os.O_APPEND), "a+b") as ledger:
                ledger.seek(0)
                for line in ledger:
                    used = json.loads(line)
                    if not isinstance(used, dict) or not isinstance(used.get("job"), str):
                        raise ValueError("Invalid used GO ledger")
                    if used["job"] == job:
                        raise ValueError("This xval GO is already used")
                # Reserve before sending. A failed or uncertain POST must not reuse this GO.
                row = {"hash": digest, "target": target, "job": job, "time": time.time()}
                ledger.write((json.dumps(row) + "\n").encode())
                ledger.flush()
                os.fsync(ledger.fileno())
                os.fsync(posts_fd)
            with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
                if not 200 <= response.status < 300:
                    raise ValueError("Stash did not accept the comment")
                response.read()
    finally:
        os.close(posts_fd)
    print(f"Posted Stash comment with xval {job}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="apex-router post-comment")
    parser.add_argument("--draft", required=True, type=Path)
    parser.add_argument("--target", required=True)
    parser.add_argument("--xval", required=True)
    args = parser.parse_args(argv)
    try:
        post_comment(args.draft, args.target, args.xval)
    except (OSError, ValueError, TypeError) as exc:
        # Do not expose HTTP request headers or the token in an exception message.
        print(f"post-comment: refused ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0
