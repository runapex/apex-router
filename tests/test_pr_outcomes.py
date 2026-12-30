"""pr_outcomes (outcome:pr): job -> Stash PR link, merge-ready rule, join into the job record, rsi source. Fake Stash only."""
from __future__ import annotations

import importlib
import json
import os
import subprocess

import pytest

SECRET = "SECRET subject text /srv/private/repo/customer.txt"
T0 = 1_700_000_000


@pytest.fixture
def mods(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_HOME", str(tmp_path / "apex"))
    monkeypatch.setenv("APEX_MODEL_REGISTRY", str(tmp_path / "no-models.json"))
    monkeypatch.setenv("APEX_STASH_URL", "https://stash.example.invalid")
    monkeypatch.setenv("APEX_HOSTS_FILE", str(tmp_path / "no-hosts.json"))
    import apex_router.job_record as jr
    importlib.reload(jr)
    import apex_router.pr_outcomes as po
    importlib.reload(po)
    import apex_router.route_bandit as rb
    importlib.reload(rb)
    import apex_router.rsi_core as rc
    importlib.reload(rc)
    return jr, po, rc


def _git(repo, *args, date=None):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    if date is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{int(date)} +0000"
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


def _commit(repo, name, msg, date):
    (repo / name).write_text(msg + "\n")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", msg, date=date)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "remote", "add", "origin", "ssh://git@stash.example.invalid:7999/eye/avenger.git")
    base = _commit(r, "a.txt", "first", T0)
    return r, base


def _job(jr, jid, **meta):
    d = jr.JOB_DIRS[0] / jid
    d.mkdir(parents=True)
    m = {"id": jid, "state": "done", "agent": "worker", "kind": "pi", "task": SECRET, "cwd": "/srv/x/none",
         "created": "1000000000", "started": "1000000000", "ended": "1000060000", "usage": {"turns": 3, "cost": 1.0}}
    m.update(meta)
    (d / "meta.json").write_text(json.dumps(m))
    return m


def _pr(pid, state, head, author="dev1", approvals=1):
    return {"id": pid, "state": state, "title": SECRET, "description": SECRET, "author": {"user": {"slug": author}},
            "reviewers": [{"user": {"slug": "rev1"}, "status": "APPROVED"}] * approvals
                         + [{"user": {"slug": "rev2"}, "status": "UNAPPROVED"}],
            "fromRef": {"displayId": SECRET, "latestCommit": head}}


class FakeStash:
    """A map of path prefix -> answer. Records each path; a path with no answer gives None (an HTTP error)."""

    def __init__(self, answers: dict):
        self.answers, self.paths = answers, []

    def __call__(self, path):
        self.paths.append(path)
        base = path.split("limit=")[0].rstrip("?&")
        return self.answers.get(base)


def _page(values):
    return {"values": values, "isLastPage": True}


B = "/rest/api/1.0/projects/EYE/repos/avenger"


# ---- pure rules -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("state,build,rework,want", [
    ("MERGED", "green", 0, True), ("MERGED", "red", 0, False), ("MERGED", "none", 0, False),
    ("MERGED", "running", 0, None), ("MERGED", "unknown", 0, None), ("DECLINED", "running", 0, False),
    ("MERGED", "green", 1, False), ("DECLINED", "green", 0, False),
    ("OPEN", "green", 0, None), (None, "green", 0, None)])
def test_merge_ready_rule(mods, state, build, rework, want):
    _jr, po, _rc = mods
    assert po.merge_ready(state, build, rework) is want


def test_build_state_takes_the_last_state_of_each_key(mods):
    _jr, po, _rc = mods
    s = lambda k, st, t: {"key": k, "state": st, "dateAdded": t}   # noqa: E731
    assert po.build_state([]) == "none"
    assert po.build_state([s("a", "FAILED", 1), s("a", "SUCCESSFUL", 2)]) == "green"
    assert po.build_state([s("a", "SUCCESSFUL", 2), s("a", "FAILED", 1), s("b", "INPROGRESS", 1)]) == "running"
    assert po.build_state([s("a", "SUCCESSFUL", 1), s("b", "FAILED", 1)]) == "red"
    assert po.build_state([{"key": "a", "state": SECRET, "dateAdded": 10 ** 400}]) == "none"


def test_pr_values_rework_counts_commits_after_the_first_review_of_another_person(mods):
    _jr, po, _rc = mods
    acts = [{"action": "OPENED", "user": {"slug": "dev1"}, "createdDate": 1000},
            {"action": "COMMENTED", "user": {"slug": "dev1"}, "createdDate": 1500},       # the author: no review
            {"action": "COMMENTED", "user": {"slug": "svc_build"}, "createdDate": 1600},  # service account: no review
            {"action": "REVIEWED", "user": {"slug": "rev1"}, "createdDate": 2000},
            {"action": "APPROVED", "user": {"slug": "rev1"}, "createdDate": 4000}]
    commits = [{"id": "a" * 40, "authorTimestamp": 1000}, {"id": "b" * 40, "authorTimestamp": 3000},
               {"id": "c" * 40, "authorTimestamp": 10 ** 400}]
    st = [{"key": "k", "state": "SUCCESSFUL", "dateAdded": 5}]
    v = po.pr_values(_pr(1, "MERGED", "a" * 40, approvals=2), acts, commits, st)
    assert v == {"state": "MERGED", "merged": True, "approvals": 2, "reviews": 2, "rework": 1, "build": "green", "merge_ready": False}
    v = po.pr_values(_pr(1, "MERGED", "a" * 40), acts[:3], commits, st)          # no review: rework 0
    assert (v["reviews"], v["rework"], v["merge_ready"]) == (0, 0, True)
    assert po.pr_values({"state": SECRET}, [], [], [])["state"] is None


@pytest.mark.parametrize("url,want", [
    ("ssh://git@stash.example.invalid:7999/eye/avenger.git", ("EYE", "avenger")),
    ("https://stash.example.invalid/scm/eye/thor.git", ("EYE", "thor")),
    ("git@github.com:runapex/apex-router.git", None),
    ("https://stash.example.invalid.evil.example/scm/eye/x.git", None)])
def test_stash_repo_reads_origin(mods, tmp_path, url, want):
    _jr, po, _rc = mods
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "remote", "add", "origin", url)
    assert po.stash_repo(str(r)) == want


def test_fetcher_sends_get_only_and_no_token_gives_no_request(mods, monkeypatch):
    _jr, po, _rc = mods
    seen = []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            return b'{"values": []}'

    import apex_router.safe_http as sh
    monkeypatch.setattr(sh, "urlopen", lambda req, timeout: seen.append((req.get_method(), req.full_url)) or Resp())
    assert po.stash_fetcher(None)("/rest/api/1.0/x") is None
    f = po.stash_fetcher("tok")
    assert f("/rest/api/1.0/x") == {"values": []}
    assert f("https://evil.example/") is None
    assert seen == [("GET", "https://stash.example.invalid/rest/api/1.0/x")]
    monkeypatch.delenv("APEX_STASH_URL")                     # host not configured: no request
    assert f("/rest/api/1.0/x") is None and len(seen) == 1


def test_host_not_configured_does_nothing(mods, monkeypatch, tmp_path, capsys):
    _jr, po, _rc = mods
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "remote", "add", "origin", "ssh://git@stash.example.invalid:7999/eye/avenger.git")
    monkeypatch.delenv("APEX_STASH_URL")
    assert po.stash_repo(str(r)) is None
    monkeypatch.setenv("STASH_ACCESS_TOKEN", "tok-123")
    monkeypatch.setattr(po, "collect", lambda *a, **k: pytest.fail("collect must not run"))
    assert po.main(["collect"]) == 2
    err = capsys.readouterr().err
    assert "host not configured" in err and "tok-123" not in err
    hosts = tmp_path / "no-hosts.json"
    hosts.write_text(json.dumps({"stash": "stash.example.invalid"}))
    assert po.stash_repo(str(r)) == ("EYE", "avenger")


# ---- collect, join, rsi ---------------------------------------------------------------------------------

def _win(dt):
    """started and ended (ms) of a job whose one commit has the time T0 + dt."""
    return {"started": str((T0 + dt - 10) * 1000), "ended": str((T0 + dt + 10) * 1000)}


def _scenario(mods, repo):
    """5 jobs: sha link merged ready; amend link merged with rework; open PR; branch with no common commit; no stash."""
    jr, po, _rc = mods
    r, base = repo
    c1 = _commit(r, "b.txt", "job one", T0 + 100)
    _job(jr, "j-sha", cwd=str(r), git_head_start=base, git_head_end=c1, created="5", **_win(100))
    c2 = _commit(r, "c.txt", SECRET, T0 + 200)
    _job(jr, "j-amend", cwd=str(r), git_head_start=c1, git_head_end=c2, git_branch="juri/x-2", created="4", **_win(200))
    c3 = _commit(r, "d.txt", "job three", T0 + 300)
    _job(jr, "j-open", cwd=str(r), git_head_start=c2, git_head_end=c3, branch="juri/x-3", created="3", **_win(300))
    c4 = _commit(r, "e.txt", "job four", T0 + 400)
    _job(jr, "j-name", cwd=str(r), git_head_start=c3, git_head_end=c4, git_branch="juri/x-4", created="2", **_win(400))
    _job(jr, "j-none", cwd=str(r), git_head_start=c4, git_head_end=c4, created="1")          # no commit
    amended = "f" * 40
    green = _page([{"key": "k", "state": "SUCCESSFUL", "dateAdded": 1}])
    review = lambda t: _page([{"action": "APPROVED", "user": {"slug": "rev1"}, "createdDate": t}])   # noqa: E731
    ans = {
        f"{B}/commits/{c1}/pull-requests": _page([{"id": 11}]),
        f"{B}/pull-requests/11/commits": _page([{"id": c1, "authorTimestamp": (T0 + 100) * 1000, "message": "job one"}]),
        f"{B}/pull-requests/11": _pr(11, "MERGED", c1),
        f"{B}/pull-requests/11/activities": review((T0 + 150) * 1000),
        f"/rest/build-status/1.0/commits/{c1}": green,
        f"{B}/pull-requests?state=ALL&direction=OUTGOING&at=refs%2Fheads%2Fjuri%2Fx-2": _page([{"id": 12}]),
        f"{B}/pull-requests/12/commits": _page([
            {"id": amended, "authorTimestamp": (T0 + 200) * 1000, "message": SECRET + "\n\nbody"},
            {"id": "e" * 40, "authorTimestamp": (T0 + 900) * 1000, "committerTimestamp": (T0 + 900) * 1000, "message": "rework"}]),
        f"{B}/pull-requests/12": _pr(12, "MERGED", amended),
        f"{B}/pull-requests/12/activities": _page([{"action": "COMMENTED", "user": {"slug": "rev1"}, "createdDate": (T0 + 500) * 1000}]),
        f"/rest/build-status/1.0/commits/{amended}": green,
        f"{B}/pull-requests?state=ALL&direction=OUTGOING&at=refs%2Fheads%2Fjuri%2Fx-3": _page([{"id": 13}]),
        f"{B}/pull-requests/13/commits": _page([{"id": c3, "authorTimestamp": 1, "message": "x"}]),
        f"{B}/pull-requests/13": _pr(13, "OPEN", c3),
        f"{B}/pull-requests/13/activities": _page([]),
        f"{B}/pull-requests?state=ALL&direction=OUTGOING&at=refs%2Fheads%2Fjuri%2Fx-4": _page([{"id": 14}]),
        f"{B}/pull-requests/14/commits": _page([{"id": "d" * 40, "authorTimestamp": 1, "message": "other"}]),
    }
    return FakeStash(ans)


def test_collect_links_by_sha_and_amend_and_writes_no_text(mods, repo):
    jr, po, _rc = mods
    fake = _scenario(mods, repo)
    res = po.collect(fake, now=2e9)
    assert (res["jobs_examined"], res["jobs_stash"], res["jobs_linked"]) == (4, 4, 3)
    assert (res["link_sha"], res["link_amend"], res["prs"]) == (2, 1, 3)
    assert (res["merge_ready_true"], res["merge_ready_false"], res["merge_ready_none"]) == (1, 1, 1)
    text = po.out_path().read_text()
    assert SECRET not in text and "juri" not in text and "SECRET" not in text and "rev1" not in text
    rows = {r["pr"]: r for r in map(json.loads, text.splitlines())}
    assert rows[11]["merge_ready"] is True and rows[11]["link"] == "sha" and rows[11]["jobs"] == ["j-sha"]
    assert rows[12]["merge_ready"] is False and rows[12]["rework"] == 1 and rows[12]["link"] == "amend"
    assert rows[13]["merge_ready"] is None and rows[13]["state"] == "OPEN"
    assert 14 not in rows
    assert all(r["repo"] == "EYE/avenger" for r in rows.values())
    assert oct(po.out_path().stat().st_mode & 0o777) == "0o600"


def test_saved_rows_load_again_with_the_same_values(mods, repo):
    jr, po, _rc = mods
    po.collect(_scenario(mods, repo), now=2e9)
    before = po.out_path().read_text()
    vals = po.load_job_values()
    assert vals == {"j-sha": {"merge_ready": True, "pr_n": 1}, "j-amend": {"merge_ready": False, "pr_n": 1},
                    "j-open": {"merge_ready": None, "pr_n": 1}}
    # a second run: final PRs come from the old file (no PR, activity or build fetch); the file is the same but ts
    fake = _scenario_again(mods)
    po.collect(fake, now=2e9)
    assert po.out_path().read_text() == before
    assert not any(p.startswith(f"{B}/pull-requests/11/activities") or p.startswith(f"{B}/pull-requests/12/activities") for p in fake.paths)


def _scenario_again(mods):
    jr, _po, _rc = mods
    scan = jr._scan()
    c1 = scan["j-sha"][0]["git_head_end"]
    c3 = scan["j-open"][0]["git_head_end"]
    ans = {f"{B}/commits/{c1}/pull-requests": _page([{"id": 11}]),
           f"{B}/pull-requests/11/commits": _page([{"id": c1}]),
           f"{B}/pull-requests?state=ALL&direction=OUTGOING&at=refs%2Fheads%2Fjuri%2Fx-2": _page([{"id": 12}]),
           f"{B}/pull-requests/12/commits": _page([{"id": "f" * 40, "authorTimestamp": (T0 + 200) * 1000, "message": SECRET}]),
           f"{B}/pull-requests?state=ALL&direction=OUTGOING&at=refs%2Fheads%2Fjuri%2Fx-3": _page([{"id": 13}]),
           f"{B}/pull-requests/13/commits": _page([{"id": c3, "authorTimestamp": 1, "message": "x"}]),
           f"{B}/pull-requests/13": _pr(13, "OPEN", c3),
           f"{B}/pull-requests/13/activities": _page([])}
    return FakeStash(ans)


def test_job_record_join_adds_fields_only_to_linked_jobs(mods, repo):
    jr, po, _rc = mods
    fake = _scenario(mods, repo)
    jr.build(now=2e9)
    before = {r["id"]: r for r in map(json.loads, jr.OUT.read_text().splitlines())}
    assert len(before) == 5 and all("merge_ready" not in r and "pr_n" not in r for r in before.values())
    po.collect(fake, now=2e9)
    jr.OUT.unlink()
    res = jr.build(now=2e9)
    after = {r["id"]: r for r in map(json.loads, jr.OUT.read_text().splitlines())}
    assert res["with_merge_ready"] == 2
    assert (after["j-sha"]["merge_ready"], after["j-sha"]["pr_n"]) == (True, 1)
    assert after["j-amend"]["merge_ready"] is False
    assert after["j-open"]["merge_ready"] is None and after["j-open"]["pr_n"] == 1
    assert "merge_ready" not in after["j-name"] and "merge_ready" not in after["j-none"]
    for jid, r in after.items():           # the other fields are the same as before
        assert {k: v for k, v in r.items() if k not in ("merge_ready", "pr_n")} == before[jid]


def test_bad_pr_file_rows_give_no_field(mods):
    jr, po, _rc = mods
    jr.LABELS.mkdir(parents=True)
    po.out_path().write_text("\n".join([
        "not json", json.dumps({"merge_ready": "yes", "jobs": ["j1"], "state": "MERGED"}),
        json.dumps({"merge_ready": True, "jobs": ["j2"], "state": "OPEN"}),        # an open PR cannot be ready
        json.dumps({"merge_ready": True, "jobs": [SECRET, 5], "state": "MERGED"}),
        json.dumps({"merge_ready": True, "jobs": "j3", "state": "MERGED"})]) + "\n")
    assert po.load_job_values() == {}
    po.out_path().write_text(json.dumps({"merge_ready": True, "jobs": ["j1"], "state": "MERGED"}) + "\n"
                             + json.dumps({"merge_ready": None, "jobs": ["j1"], "state": "OPEN"}) + "\n"
                             + json.dumps({"merge_ready": False, "jobs": ["j2"], "state": "DECLINED"}) + "\n"
                             + json.dumps({"merge_ready": True, "jobs": ["j2"], "state": "MERGED"}) + "\n")
    assert po.load_job_values() == {"j1": {"merge_ready": None, "pr_n": 2}, "j2": {"merge_ready": False, "pr_n": 2}}


def test_rsi_outcome_pr_is_the_last_source_and_old_sources_keep_their_meaning(mods):
    _jr, _po, rc = mods
    assert rc.OUTSIDE_SOURCES == ("outcome:git", "outcome:xval", "judge:gpt", "outcome:pr")
    assert rc._sources({"git": "kept"}) == (True, False, False, False)
    assert rc._outside_success({"git": "reverted", "merge_ready": True}) is False      # git first
    assert rc._outside_success({"xval_first": "GO", "merge_ready": False}) is True     # xval before pr
    assert rc._outside_success({"merge_ready": True}) is True
    assert rc._outside_success({"merge_ready": False}) is False
    assert rc._outside_success({"merge_ready": None}) is None
    assert rc._outside_success({"merge_ready": 1}) is None                            # not a bool: no source
    assert rc.reward({"merge_ready": True}) == 1.0 and rc.reward({"merge_ready": False}) == 0.0
    rows = ([{"agent": "worker", "model": "it-entra-claude-x", "turn_arm": "turn-steer", "merge_ready": True}] * 3
            + [{"agent": "worker", "model": "it-entra-claude-x", "turn_arm": "turn-steer", "merge_ready": None}] * 2
            + [{"agent": "worker", "model": "it-entra-claude-x", "turn_arm": "turn-steer", "git": "kept", "merge_ready": False}])
    a = next(e for e in rc.status(rows, now=2e9)["levers"] if e["lever"] == "turn")["arms"][0]
    assert (a["outside"], a["out_pr"], a["out_git"], a["outside_success"]) == (4, 4, 1, 4)


def test_cli_without_token_returns_2_and_prints_no_token(mods, monkeypatch, tmp_path, capsys):
    _jr, po, _rc = mods
    monkeypatch.delenv("STASH_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert po.main(["collect"]) == 2
    (tmp_path / ".bash_profile").write_text('export STASH_ACCESS_TOKEN="tok-123"\n')
    assert po.stash_token() == "tok-123"
    monkeypatch.setattr(po, "collect", lambda fetch, max_jobs: {"prs": 0, "merge_ready_true": 0, "merge_ready_false": 0,
                                                                 "merge_ready_none": 0, "jobs_linked": 0, "jobs_stash": 0,
                                                                 "requests": 0, "request_errors": 0, "path": "p"})
    assert po.main(["collect"]) == 0
    assert "tok-123" not in capsys.readouterr().out


# ---- review findings (xval wtol) ------------------------------------------------------------------------

def test_job_commits_take_only_commits_with_a_committer_time_in_the_job_window(mods, repo):
    """P1: a fast-forward brings in the commits of other persons; they are not job work."""
    _jr, po, _rc = mods
    r, base = repo
    other = _commit(r, "o.txt", "other person", T0 + 50)                 # before the job start
    at_start = _commit(r, "s.txt", "job at start", T0 + 100)            # exact start: job work
    at_end = _commit(r, "t.txt", "job at end", T0 + 200)                # exact end: job work
    late = _commit(r, "u.txt", "other later", T0 + 201)                 # after the job end
    got = po.job_commits(str(r), base, late, (T0 + 100) * 1000, (T0 + 200) * 1000)
    assert [s for s, _t, _m in got] == [at_end, at_start]
    assert other not in [s for s, _t, _m in got]
    assert po.job_commits(str(r), base, late, None, (T0 + 200) * 1000) == []        # no window: no job work
    assert po.job_commits(str(r), base, late, (T0 + 300) * 1000, (T0 + 200) * 1000) == []


def test_collect_does_not_link_a_pr_of_a_commit_outside_the_job_window(mods, repo):
    jr, po, _rc = mods
    r, base = repo
    other = _commit(r, "o.txt", "other person", T0 + 50)
    _job(jr, "j-ff", cwd=str(r), git_head_start=base, git_head_end=other, **_win(500))
    fake = FakeStash({f"{B}/commits/{other}/pull-requests": _page([{"id": 31}]),
                      f"{B}/pull-requests/31/commits": _page([{"id": other}])})
    res = po.collect(fake, now=2e9)
    assert (res["jobs_stash"], res["jobs_linked"], res["prs"]) == (0, 0, 0)


def test_rework_uses_the_committer_time_and_starts_at_the_first_non_approval_review(mods):
    """P1: an amend after a review keeps the author time; the committer time is new."""
    _jr, po, _rc = mods
    st = [{"key": "k", "state": "SUCCESSFUL", "dateAdded": 5}]
    amended = [{"id": "a" * 40, "authorTimestamp": 1000, "committerTimestamp": 3000}]
    acts = [{"action": "COMMENTED", "user": {"slug": "rev1"}, "createdDate": 2000}]
    v = po.pr_values(_pr(1, "MERGED", "a" * 40), acts, amended, st)
    assert (v["rework"], v["merge_ready"]) == (1, False)
    needs_work = [{"action": "REVIEWED", "user": {"slug": "rev1"}, "createdDate": 2000}]
    assert po.pr_values(_pr(1, "MERGED", "a" * 40), needs_work, amended, st)["rework"] == 1
    approval = [{"action": "APPROVED", "user": {"slug": "rev1"}, "createdDate": 2000}]
    v = po.pr_values(_pr(1, "MERGED", "a" * 40), approval, amended, st)
    assert (v["reviews"], v["rework"]) == (1, 0)                                     # an approval is no rework start
    at = [{"id": "a" * 40, "authorTimestamp": 1000, "committerTimestamp": 2000}]
    assert po.pr_values(_pr(1, "MERGED", "a" * 40), acts, at, st)["rework"] == 0      # same time: no rework


def test_merged_pr_with_a_running_build_is_fetched_again(mods, repo):
    """P2: a running build is not final; the next run reads the PR again."""
    jr, po, _rc = mods
    r, base = repo
    c1 = _commit(r, "b.txt", "job one", T0 + 100)
    _job(jr, "j-run", cwd=str(r), git_head_start=base, git_head_end=c1, **_win(100))
    ans = {f"{B}/commits/{c1}/pull-requests": _page([{"id": 41}]),
           f"{B}/pull-requests/41/commits": _page([{"id": c1}]),
           f"{B}/pull-requests/41": _pr(41, "MERGED", c1),
           f"{B}/pull-requests/41/activities": _page([]),
           f"/rest/build-status/1.0/commits/{c1}": _page([{"key": "k", "state": "INPROGRESS", "dateAdded": 1}])}
    po.collect(FakeStash(ans), now=2e9)
    row = json.loads(po.out_path().read_text())
    assert (row["build"], row["merge_ready"]) == ("running", None)     # xval bt7o P1: no final negative while running
    assert po.load_job_values()["j-run"]["merge_ready"] is None
    ans[f"/rest/build-status/1.0/commits/{c1}"] = _page([{"key": "k", "state": "SUCCESSFUL", "dateAdded": 2}])
    fake = FakeStash(ans)
    res = po.collect(fake, now=2e9)
    row = json.loads(po.out_path().read_text())
    assert (row["build"], row["merge_ready"], res["prs_fetched"]) == ("green", True, 1)
    assert any(p.startswith(f"/rest/build-status/1.0/commits/{c1}") for p in fake.paths)
    fake = FakeStash(ans)                                                          # green and merged: final now
    assert po.collect(fake, now=2e9)["prs_fetched"] == 0
    assert not any(p.startswith("/rest/build-status/") for p in fake.paths)


def test_a_refresh_keeps_the_stored_job_links(mods, repo):
    """P2: a job that leaves the MAX_JOBS window keeps its link; an open PR of such a job stays and is read again."""
    jr, po, _rc = mods
    po.collect(_scenario(mods, repo), now=2e9)
    m = jr._scan()["j-sha"][0]
    _job(jr, "j-sha2", cwd=m["cwd"], git_head_start=m["git_head_start"], git_head_end=m["git_head_end"],
         created="9", **_win(100))
    fake = _scenario_again(mods)
    po.collect(fake, now=2e9, max_jobs=1)                                           # only j-sha2 is examined
    rows = {r["pr"]: r for r in map(json.loads, po.out_path().read_text().splitlines())}
    assert rows[11]["jobs"] == ["j-sha", "j-sha2"] and rows[11]["link"] == "sha"
    assert rows[12]["jobs"] == ["j-amend"] and rows[12]["link"] == "amend"
    assert rows[13]["jobs"] == ["j-open"] and rows[13]["state"] == "OPEN"
    assert any(p.startswith(f"{B}/pull-requests/13/activities") for p in fake.paths)   # the open PR is read again
    fake = FakeStash({})                                                            # Stash down: nothing is lost
    po.collect(fake, now=2e9, max_jobs=0)
    again = {r["pr"]: r for r in map(json.loads, po.out_path().read_text().splitlines())}
    assert again == rows
    assert po.load_job_values()["j-sha"] == {"merge_ready": True, "pr_n": 1}


def test_failed_dependent_request_keeps_stored_row_and_stays_open(mods, repo):
    """xval bt7o P2: a failed build, activities or commits request must not freeze a row as final."""
    jr, po, _rc = mods
    r, base = repo
    c1 = _commit(r, "b.txt", "job one", T0 + 100)
    _job(jr, "j-f", cwd=str(r), git_head_start=base, git_head_end=c1, **_win(100))
    bs = f"/rest/build-status/1.0/commits/{c1}"
    ans = {f"{B}/commits/{c1}/pull-requests": _page([{"id": 42}]),
           f"{B}/pull-requests/42/commits": _page([{"id": c1}]),
           f"{B}/pull-requests/42": _pr(42, "MERGED", c1),
           f"{B}/pull-requests/42/activities": _page([]),
           bs: _page([{"key": "k", "state": "INPROGRESS", "dateAdded": 1}])}
    po.collect(FakeStash(ans), now=2e9)
    assert json.loads(po.out_path().read_text())["build"] == "running"
    del ans[bs]                                                     # build request fails, stored row exists
    po.collect(FakeStash(ans), now=2e9)
    row = json.loads(po.out_path().read_text())
    assert (row["build"], row["merge_ready"]) == ("running", None)  # stored values kept, not build=none/False
    ans[bs] = _page([{"key": "k", "state": "SUCCESSFUL", "dateAdded": 2}])
    fake = FakeStash(ans)
    assert po.collect(fake, now=2e9)["prs_fetched"] == 1             # still open: fetched again after recovery
    row = json.loads(po.out_path().read_text())
    assert (row["build"], row["merge_ready"]) == ("green", True)


def test_failed_request_with_no_stored_row_gives_no_final_value(mods, repo):
    jr, po, _rc = mods
    r, base = repo
    c1 = _commit(r, "b.txt", "job one", T0 + 100)
    _job(jr, "j-g", cwd=str(r), git_head_start=base, git_head_end=c1, **_win(100))
    ans = {f"{B}/commits/{c1}/pull-requests": _page([{"id": 43}]),
           f"{B}/pull-requests/43/commits": _page([{"id": c1}]),
           f"{B}/pull-requests/43": _pr(43, "MERGED", c1),
           f"/rest/build-status/1.0/commits/{c1}": _page([{"key": "k", "state": "SUCCESSFUL", "dateAdded": 1}])}
    po.collect(FakeStash(ans), now=2e9)                             # activities request fails
    row = json.loads(po.out_path().read_text())
    assert row["merge_ready"] is None
    ans[f"{B}/pull-requests/43/activities"] = _page([])
    fake = FakeStash(ans)
    assert po.collect(fake, now=2e9)["prs_fetched"] == 1             # merge_ready None is not final
    assert json.loads(po.out_path().read_text())["merge_ready"] is True
    del ans[f"/rest/build-status/1.0/commits/{c1}"]
    assert po.collect(FakeStash(ans), now=2e9)["prs_fetched"] == 0   # final now: no request, no change
