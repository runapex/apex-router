"""Only a loopback fake server receives these tests' POST requests."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from apex_router import post_comment as pc
from apex_router.cli import main

TARGET = "/rest/api/1.0/projects/P/repos/R/pull-requests/1/comments"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    home = tmp_path / "apex"
    monkeypatch.setenv("APEX_HOME", str(home))
    monkeypatch.setenv("PI_SESSION_ID", "session-1")
    monkeypatch.setenv("STASH_ACCESS_TOKEN", "fake-token")
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append((self.path, self.rfile.read(int(self.headers["Content-Length"])),
                             self.headers["Authorization"]))
            self.send_response(201)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    origin = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(pc, "_stash_base", lambda: origin.rstrip("/"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    draft = tmp_path / "draft.json"
    payload = b'{"text":"Reviewed \\u00e9\\ncomment"}\n'
    draft.write_bytes(payload)
    info = draft.stat()
    started = math.nextafter(max(info.st_mtime_ns, info.st_ctime_ns) / 1_000_000, math.inf)
    job_dir = home / "pi-jobs" / "job-1"
    job_dir.mkdir(parents=True)
    meta = {"id": "job-1", "kind": "xval", "state": "done", "parent_session_id": "session-1",
            "started": started, "ended": time.time() * 1000,
            "task": f"DRAFT-SHA256: {hashlib.sha256(payload).hexdigest()}\nTARGET: {TARGET}"}
    (job_dir / "meta.json").write_text(json.dumps(meta))
    (job_dir / "result.md").write_text("Review complete.\nVERDICT: GO\n")
    yield home, draft, payload, job_dir, meta, received, origin
    server.shutdown()
    server.server_close()
    thread.join()


def run(draft, target=TARGET, job="job-1"):
    return main(["post-comment", "--draft", str(draft), "--target", target, "--xval", job])


def test_cli_sends_exact_bytes_and_records_go(setup, capsys):
    home, draft, payload, _, _, received, _ = setup
    assert run(draft) == 0
    assert received == [(TARGET, payload, "Bearer fake-token")]
    row = json.loads((home / "posts" / "used.jsonl").read_text())
    assert row["hash"] == hashlib.sha256(payload).hexdigest()
    assert row["target"] == TARGET and row["job"] == "job-1" and row["time"] > 0
    assert "fake-token" not in capsys.readouterr().out
    assert run(draft) == 1
    assert len(received) == 1


@pytest.mark.parametrize("change", [
    {"state": "running"}, {"kind": "pi"}, {"parent_session_id": "other"}, {"id": "other"},
    {"started": 0}, {"ended": 0}, {"ended": 10**16}, {"started": float("nan")},
    {"task": f"DRAFT-SHA256: {'0' * 64}\nTARGET: {TARGET}"},
    {"task": f"DRAFT-SHA256: {'0' * 64}\nTARGET: /other"}, {"task": None},
])
def test_refuses_bad_job(setup, change):
    home, draft, _, job_dir, meta, received, _ = setup
    meta.update(change)
    (job_dir / "meta.json").write_text(json.dumps(meta))
    assert run(draft) == 1
    assert received == []
    assert not (home / "posts" / "used.jsonl").exists()


@pytest.mark.parametrize("verdict", ["VERDICT: NO-GO", "VERDICT: GO-WITH-CHANGES", "VERDICT: GO\nMore text", ""])
def test_refuses_other_verdict(setup, verdict):
    _, draft, _, job_dir, _, received, _ = setup
    (job_dir / "result.md").write_text(verdict)
    assert run(draft) == 1
    assert received == []


@pytest.mark.parametrize("label", ["DRAFT-SHA256", "TARGET"])
def test_refuses_duplicate_binding(setup, label):
    _, draft, _, job_dir, meta, received, _ = setup
    meta["task"] += "\n" + next(line for line in meta["task"].splitlines() if line.startswith(label))
    (job_dir / "meta.json").write_text(json.dumps(meta))
    assert run(draft) == 1
    assert received == []


def test_refuses_changed_draft_and_target(setup):
    _, draft, _, _, _, received, _ = setup
    assert run(draft, TARGET.replace("/1/comments", "/2/comments")) == 1
    draft.write_bytes(b'{"text":"Changed"}')
    assert run(draft) == 1
    assert received == []


# A linked parent folder of the draft is resolved (macOS /tmp); the posted bytes are still hash-checked.
@pytest.mark.parametrize("file", ["draft", "meta.json", "result.md", "used.jsonl", "lock", "posts"])
def test_refuses_symlinks(setup, tmp_path, file):
    home, draft, _, job_dir, _, received, _ = setup
    if file == "draft":
        link = tmp_path / "link.json"
        link.symlink_to(draft)
        draft = link
    elif file in ("meta.json", "result.md"):
        original = job_dir / file
        moved = original.with_suffix(".saved")
        original.rename(moved)
        original.symlink_to(moved)
    else:
        posts = home / "posts"
        posts.mkdir()
        if file == "posts":
            other = tmp_path / "other-posts"
            posts.rename(other)
            posts.symlink_to(other, target_is_directory=True)
        else:
            other = tmp_path / "other"
            other.write_text("")
            (posts / file).symlink_to(other)
    assert run(draft) == 1
    assert received == []


def test_refuses_missing_session_and_bad_paths(setup, monkeypatch):
    _, draft, _, _, _, received, _ = setup
    for target in ["https://evil.test" + TARGET, TARGET + "?x=1", TARGET.replace("/repos/R/", "/repos/../")]:
        assert run(draft, target) == 1
    assert run(draft, job="../job-1") == 1
    monkeypatch.delenv("PI_SESSION_ID")
    assert run(draft) == 1
    assert received == []


def subprocess_post(setup):
    _, draft, _, _, _, _, origin = setup
    code = "from apex_router import post_comment as p; import sys; p._stash_base=lambda: sys.argv[1].rstrip('/'); sys.exit(p.main(sys.argv[2:]))"
    return [sys.executable, "-c", code, origin, "--draft", str(draft), "--target", TARGET, "--xval", "job-1"]


def test_missing_token_does_not_consume_go(setup, monkeypatch):
    home, draft, _, _, _, received, _ = setup
    monkeypatch.setattr(pc, "stash_token", lambda: None)
    assert run(draft) == 1
    assert received == []
    assert not (home / "posts").exists()


@pytest.mark.parametrize("content", ['"bad row"\n', 'not-json\n'])
def test_corrupt_ledger_fails_closed(setup, content):
    home, draft, _, _, _, received, _ = setup
    posts = home / "posts"
    posts.mkdir()
    (posts / "used.jsonl").write_text(content)
    assert run(draft) == 1
    assert received == []
    assert (posts / "used.jsonl").read_text() == content


def test_restart_cannot_reuse_go(setup):
    command = subprocess_post(setup)
    first = subprocess.run(command, capture_output=True)
    second = subprocess.run(command, capture_output=True)
    assert first.returncode == 0, first.stderr
    assert second.returncode == 1
    assert len(setup[5]) == 1


def test_lock_allows_only_one_concurrent_post(setup):
    command = subprocess_post(setup)
    children = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(4)]
    for child in children:
        child.communicate(timeout=15)
    assert sorted(child.returncode for child in children) == [0, 1, 1, 1]
    assert len(setup[5]) == 1


def test_file_rewrite_after_read_does_not_change_sent_bytes(setup, monkeypatch):
    _, draft, payload, _, _, received, _ = setup
    original = pc.read_file

    def read_then_change(path):
        result = original(path)
        if path == draft:
            draft.write_bytes(b'{"text":"Changed after read"}')
        return result

    monkeypatch.setattr(pc, "read_file", read_then_change)
    assert run(draft) == 0
    assert received[0][1] == payload


def test_failed_post_consumes_go(setup, monkeypatch):
    home, draft, _, _, _, received, _ = setup
    class FailedOpener:
        def open(self, *args, **kwargs):
            raise OSError("unavailable")
    monkeypatch.setattr(pc.urllib.request, "build_opener", lambda *args: FailedOpener())
    assert run(draft) == 1
    assert json.loads((home / "posts" / "used.jsonl").read_text())["job"] == "job-1"
    assert run(draft) == 1
    assert received == []


def test_redirects_cannot_send_to_another_target(setup, monkeypatch):
    _, draft, _, _, _, received, _ = setup
    original = BaseHTTPRequestHandler.send_response
    def redirect(self, code, message=None):
        original(self, 307)
        self.send_header("Location", "/other")
    monkeypatch.setattr(BaseHTTPRequestHandler, "send_response", redirect)
    assert run(draft) == 1
    assert len(received) == 1


def test_stash_url_override_is_refused(setup, monkeypatch):
    home, draft, payload, job_dir, meta, received, origin = setup
    monkeypatch.setenv("APEX_STASH_URL", "https://evil.example.invalid")
    with pytest.raises(ValueError, match="APEX_STASH_URL"):
        pc.post_comment(draft, TARGET, "job-1")
    assert received == []


def test_linked_parent_folder_is_resolved_but_linked_file_is_refused(setup, tmp_path):
    home, draft, payload, job_dir, meta, received, origin = setup
    link_dir = tmp_path / "linkdir"
    link_dir.symlink_to(draft.parent)  # like macOS /tmp -> /private/tmp
    pc.post_comment(link_dir / draft.name, TARGET, "job-1")
    assert [r[1] for r in received] == [payload]
    linked = tmp_path / "linked.json"
    linked.symlink_to(draft)
    with pytest.raises(OSError):
        pc.read_file(Path(__import__("os").path.realpath(linked.parent)) / linked.name)
