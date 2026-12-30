"""Seed procedures (pr-bundle, devbox-suite), the seed command and typed skill-script metadata. Fake commands only."""
from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import subprocess

import pytest

SEED = Path(__file__).resolve().parents[1] / "src" / "apex_router" / "playbook_seed"
TOKEN = "sentinel-token-0123456789"
JTOKEN = "jenkins-sentinel-9876543210"


@pytest.fixture
def pb(tmp_path, monkeypatch):
    monkeypatch.setenv("APEX_HOME", str(tmp_path / "apex"))
    monkeypatch.setenv("APEX_PLAYBOOK_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("APEX_PLAYBOOK_SKILLS_DIR", str(tmp_path / "skills"))
    monkeypatch.delenv("APEX_PLAYBOOK_SKILL_META", raising=False)
    monkeypatch.delenv("APEX_AGENT_JOB", raising=False)
    import apex_router.job_record as jr
    importlib.reload(jr)
    import apex_router.rsi_core as rc
    importlib.reload(rc)
    import apex_router.playbook as mod
    return importlib.reload(mod)


# ---- seed command, typed skill metadata, chain ----------------------------------------------------------------------

def test_seed_registers_both_with_typed_fields_and_chain(pb, tmp_path, capsys):
    store = tmp_path / "given"
    assert pb.main(["seed", "--store", str(store)]) == 0
    assert not (tmp_path / "store").exists()                      # the default store stays untouched
    for name in ("pr-bundle", "devbox-suite"):
        e = json.loads((store / name / "entry.json").read_text())
        assert set(pb.TYPED_FIELDS) <= set(e)
        assert (store / name / "default.sh").read_bytes() == (SEED / f"{name}.sh").read_bytes()
    assert json.loads((store / "pr-bundle" / "entry.json").read_text())["inputs"] == ["pr-id"]
    assert pb.main(["seed", "--store", str(store)]) == 0           # repeat: no change, no old/ copy
    assert not (store / "pr-bundle" / "old").exists()
    os.environ["APEX_PLAYBOOK_DIR"] = str(store)
    capsys.readouterr()
    assert pb.main(["chain", "--from", "pr-id", "--to", "review-bundle", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["found"] and res["scripts"] == ["script:pr-bundle:default"]


def test_seed_checks_all_before_a_write(pb, tmp_path):
    sd = tmp_path / "seed"
    sd.mkdir()
    (sd / "a.sh").write_text("true\n")
    spec = {"entries": [{"name": "a", "file": "a.sh", "desc": "a", "inputs": ["pr-id"]}]}
    (sd / "seed.json").write_text(json.dumps(spec))
    assert pb.main(["seed", "--store", str(tmp_path / "s"), "--seed", str(sd)]) == 2
    full = {k: v for k, v in json.loads((SEED / "seed.json").read_text())["entries"][0].items() if k in pb.TYPED_FIELDS}
    spec["entries"] = [{"name": "a", "file": "a.sh", "desc": "a", **full},
                       {"name": "b", "file": "../x.sh", "desc": "b", **full}]
    (sd / "seed.json").write_text(json.dumps(spec))
    assert pb.main(["seed", "--store", str(tmp_path / "s"), "--seed", str(sd)]) == 2
    assert not (tmp_path / "s").exists()
    with pytest.raises(SystemExit):
        pb.main(["seed"])                                          # --store is required


def test_seed_runs_every_add_rule_before_a_write(pb, tmp_path):
    """xval 1qij P2: an empty desc, a bad words value or a bad entry in the store stops the seed before any write."""
    sd = tmp_path / "seed"
    sd.mkdir()
    for n in ("a", "b"):
        (sd / f"{n}.sh").write_text("true\n")
    full = {k: v for k, v in json.loads((SEED / "seed.json").read_text())["entries"][0].items() if k in pb.TYPED_FIELDS}
    store = tmp_path / "s"
    for second in ({"desc": ""}, {"desc": "b", "words": ["x"]}):
        spec = {"entries": [{"name": "a", "file": "a.sh", "desc": "a", **full},
                            {"name": "b", "file": "b.sh", "desc": "b", **full, **second}]}
        (sd / "seed.json").write_text(json.dumps(spec))
        assert pb.main(["seed", "--store", str(store), "--seed", str(sd)]) == 2, second
        assert not store.exists(), second
    # A bad entry.json of b in the store: a is not written either.
    (store / "b").mkdir(parents=True)
    (store / "b" / "entry.json").write_text("{bad")
    spec = {"entries": [{"name": "a", "file": "a.sh", "desc": "a", **full}, {"name": "b", "file": "b.sh", "desc": "b", **full}]}
    (sd / "seed.json").write_text(json.dumps(spec))
    assert pb.main(["seed", "--store", str(store), "--seed", str(sd)]) == 2
    assert sorted(p.name for p in store.iterdir()) == ["b"]
    (store / "b" / "entry.json").unlink()
    assert pb.main(["seed", "--store", str(store), "--seed", str(sd)]) == 0
    assert json.loads((store / "b" / "entry.json").read_text())["desc"] == "b"   # saved value loads back


def test_seed_checks_the_archive_path_before_a_write(pb, tmp_path):
    """xval ryl6 P2: a changed script of an existing entry whose old/ folder leaves the store stops the seed first."""
    sd = tmp_path / "seed"
    sd.mkdir()
    for n in ("a", "b"):
        (sd / f"{n}.sh").write_text("true\n")
    full = {k: v for k, v in json.loads((SEED / "seed.json").read_text())["entries"][0].items() if k in pb.TYPED_FIELDS}
    store = tmp_path / "s"
    spec = {"entries": [{"name": "b", "file": "b.sh", "desc": "b", **full}]}
    (sd / "seed.json").write_text(json.dumps(spec))
    assert pb.main(["seed", "--store", str(store), "--seed", str(sd)]) == 0
    outside = tmp_path / "outside"
    outside.mkdir()
    (store / "b" / "old").symlink_to(outside)
    (sd / "b.sh").write_text("echo changed\n")
    spec["entries"].insert(0, {"name": "a", "file": "a.sh", "desc": "a", **full})
    (sd / "seed.json").write_text(json.dumps(spec))
    assert pb.main(["seed", "--store", str(store), "--seed", str(sd)]) == 2
    assert not (store / "a").exists() and list(outside.iterdir()) == []


def test_graph_reads_typed_skill_metadata(pb, tmp_path, monkeypatch):
    from apex_router import playbook_graph as pg
    importlib.reload(pg)
    skills = tmp_path / "skills"
    for rel in ("pr-merge-gate/scripts/pr_mergeable.sh", "ultron-regression-repro/scripts/classify_results.py",
                "pr-merge-gate/scripts/corp_api.sh", "pr-merge-gate/scripts/sub/deep_api.sh"):
        (skills / rel).parent.mkdir(parents=True, exist_ok=True)
        (skills / rel).write_text("true\n")
    for skill in ("pr-merge-gate", "ultron-regression-repro"):
        (skills / skill / "SKILL.md").write_text("skill\n")
    before = {p: p.read_bytes() for p in skills.rglob("*")if p.is_file()}
    graph = pg.build_graph()
    assert {p: p.read_bytes() for p in skills.rglob("*") if p.is_file()} == before
    nodes = {n["id"]: n for n in graph["nodes"]}
    node = nodes["script:skill:pr-merge-gate:scripts/pr_mergeable.sh"]
    assert node["inputs"] == ["pr-id"] and node["effects"] == ["read"] and node["xclass"] == "X0"
    # A key with * matches a file of the same depth (the token loader has a local name).
    assert nodes["script:skill:pr-merge-gate:scripts/corp_api.sh"]["systems"] == ["stash", "jenkins"]
    assert "systems" not in nodes["script:skill:pr-merge-gate:scripts/sub/deep_api.sh"]
    edges = {(e["source"], e["kind"], e["target"]) for e in graph["edges"]}
    assert ("script:skill:pr-merge-gate:scripts/pr_mergeable.sh", "produces", "artifact:pr-status") in edges
    assert ("script:skill:ultron-regression-repro:scripts/classify_results.py", "consumes",
            "artifact:test-result") in edges
    assert pg.find_chain(graph, "pr-id", "pr-status")["scripts"] == ["script:skill:pr-merge-gate:scripts/pr_mergeable.sh"]
    assert graph["skipped"] == 0
    # Bad records are skipped and counted; good records stay.
    meta = tmp_path / "meta.json"
    meta.write_text(json.dumps({"scripts": {
        "pr-merge-gate/scripts/pr_mergeable.sh": {"inputs": ["pr-id"], "outputs": ["pr-status"]},
        "x/../y.sh": {"inputs": ["pr-id"]}, "x/y.sh": {"inputs": ["nope"]}, "x/z.sh": {"secret": "a"}}}))
    monkeypatch.setenv("APEX_PLAYBOOK_SKILL_META", str(meta))
    graph = pg.build_graph()
    assert graph["skipped"] == 3
    assert {n["id"]: n for n in graph["nodes"]}["script:skill:pr-merge-gate:scripts/pr_mergeable.sh"]["inputs"] == ["pr-id"]
    meta.write_text("{bad")
    assert pg.build_graph()["skipped"] == 1


def test_skill_meta_names_existing_fields_only():
    import apex_router.playbook as pb
    data = json.loads((SEED / "skill_meta.json").read_text())
    for key, meta in data["scripts"].items():
        assert set(meta) <= set(pb.TYPED_FIELDS), key
        pb._validate_metadata(meta)


# ---- pr-bundle.sh with fake Stash, Jenkins and Jira -----------------------------------------------------------------

# Same shape as the real token loader (scripts/*_api.sh): its helpers put the token in the curl argv. pr-bundle.sh must not use them.
FAKE_API = r'''
export STASH_ACCESS_TOKEN="%(token)s" JENKINS_API_TOKEN="%(jtoken)s" JENKINS_USER="u@example.com"
stash_curl() { local url=$1; shift; curl -fsS -H "Authorization: Bearer $STASH_ACCESS_TOKEN" "$@" "$url" </dev/null; }
jenkins_curl() { local url=$1; shift; curl -fsS -u "$JENKINS_USER:$JENKINS_API_TOKEN" "$@" "$url" </dev/null; }
'''

# A fake curl: records its argv (one JSON line) and the config it reads with -K - (a second log); serves $FIX files.
FAKE_CURL = r'''#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
cfg = sys.stdin.read() if "-K" in argv else None
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(argv) + "\n")
with open(os.environ["FAKE_CFG"], "a") as f:
    f.write(json.dumps(cfg) + "\n")
url, fix = argv[-1], os.environ["FIX"]
name = None
for part, fname in (("/build-status/1.0/commits/", "bs.json"), ("/pull-requests/7/activities", "act.json"),
                    ("/pull-requests/7.diff", "diff"), ("/testReport/", "tests.json"), ("/api/json", "build.json")):
    if part in url:
        name = fname
        break
if url.endswith("/pull-requests/7"):
    name = "pr.json"
code = 200 if name and os.path.exists(os.path.join(fix, name)) else 404
if "jenkins" in url and os.environ.get("FAKE_JENKINS_HTTP"):
    code = int(os.environ["FAKE_JENKINS_HTTP"])
    if code == 401 and not (cfg or "").strip():
        code = 200                                        # anonymous access works
data = open(os.path.join(fix, name), "rb").read() if code == 200 else b""
if code >= 400 and any(a.startswith("-") and not a.startswith("--") and "f" in a for a in argv):
    print("curl: (22) The requested URL returned error: %d" % code, file=sys.stderr)
    sys.exit(22)
if "-o" in argv:
    open(argv[argv.index("-o") + 1], "wb").write(data)
else:
    sys.stdout.buffer.write(data)
if "-w" in argv:
    sys.stdout.write(str(code))
'''

FAKE_JIRA = '''
def fetch(key):
    if key == "EYE-2":
        raise SystemExit("Jira API 404: not found")
    return {"key": key, "url": "https://jira.example.invalid/browse/" + key, "fetched": "2026-12-29T00:00:00+00:00",
            "fields": {"summary": "S " + key, "status": "Done"}, "comments": [{"id": 1}], "changelog": []}
'''


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def bundle_env(tmp_path):
    fix = tmp_path / "fix"
    fix.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("one\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "a.txt").write_text("one\ntwo\n")
    _git(repo, "commit", "-qam", "head")
    head = _git(repo, "rev-parse", "HEAD")
    pr = {"id": 7, "title": "EYE-1 fix the thing", "description": "See EYE-2 and CVE-2026-1234.", "state": "MERGED",
          "author": {"user": {"name": "alice"}}, "createdDate": 1, "updatedDate": 2, "closedDate": 3,
          "fromRef": {"displayId": "alice/EYE-1-fix", "latestCommit": head},
          "toRef": {"displayId": "develop", "latestCommit": base},
          "reviewers": [{"user": {"name": "bob"}, "status": "APPROVED", "approved": True},
                        {"user": {"name": "carol"}, "status": "UNAPPROVED", "approved": False}]}
    (fix / "pr.json").write_text(json.dumps(pr))
    (fix / "act.json").write_text(json.dumps({"isLastPage": True, "values": [
        {"action": "COMMENTED", "comment": {"id": 11, "author": {"name": "bob"}, "text": "nit", "severity": "NORMAL",
                                            "comments": [{"id": 12, "author": {"name": "alice"}, "text": "done"}]},
         "commentAnchor": {"path": "a.txt", "line": 2}},
        {"action": "APPROVED"}]}))
    (fix / "bs.json").write_text(json.dumps({"values": [
        {"state": "FAILED", "key": "k1", "name": "PR-7", "dateAdded": 5,
         "url": "https://jenkins.ci.example.invalid/job/avenger/job/PR-7/3/display/redirect"},
        {"state": "SUCCESSFUL", "key": "k2", "name": "evil", "dateAdded": 4, "url": "https://evil.example.com/job/x/1/"}]}))
    (fix / "build.json").write_text(json.dumps({"number": 3, "result": "FAILURE", "building": False, "duration": 61000,
                                                "fullDisplayName": "avenger » PR-7 #3",
                                                "url": "https://jenkins.ci.example.invalid/job/avenger/job/PR-7/3/"}))
    (fix / "tests.json").write_text(json.dumps({"passCount": 9, "failCount": 1, "skipCount": 0, "suites": [
        {"cases": [{"className": "FooTest", "name": "test_a", "status": "PASSED"},
                   {"className": "FooTest", "name": "test_b", "status": "REGRESSION"}]}]}))
    skills = tmp_path / "skills"
    (skills / "pr-merge-gate" / "scripts").mkdir(parents=True)
    (skills / "jira-tracker" / "scripts").mkdir(parents=True)
    (skills / "pr-merge-gate" / "scripts" / "corp_api.sh").write_text(FAKE_API % {"token": TOKEN, "jtoken": JTOKEN})
    (skills / "jira-tracker" / "scripts" / "jira_track.py").write_text(FAKE_JIRA)
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    (fakebin / "curl").write_text(FAKE_CURL)
    (fakebin / "curl").chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if k not in ("STASH_API_LIB", "JIRA_TRACK", "APEX_STASH_URL", "APEX_JENKINS_SUFFIX", "APEX_HOSTS_FILE", "STASH_ACCESS_TOKEN", "JENKINS_API_TOKEN", "JENKINS_USER",
                        "FAKE_JENKINS_HTTP")}
    env.update(APEX_SKILLS_DIR=str(skills), APEX_STASH_URL="https://stash.example.invalid",
               APEX_JENKINS_SUFFIX=".ci.example.invalid", APEX_HOSTS_FILE=str(tmp_path / "no-hosts.json"), FIX=str(fix), FAKE_LOG=str(tmp_path / "calls.log"),
               FAKE_CFG=str(tmp_path / "cfg.log"), PATH=f"{fakebin}{os.pathsep}{os.environ['PATH']}")
    return {"tmp": tmp_path, "fix": fix, "repo": repo, "env": env, "head": head, "base": base}


def _bundle(be, *extra):
    out = be["tmp"] / "bundle"
    res = subprocess.run(["bash", str(SEED / "pr-bundle.sh"), "avenger", "7", "--out", str(out),
                          "--git-dir", str(be["repo"]), *extra], env=be["env"], capture_output=True, text=True,
                         timeout=120)
    return res, out


def test_pr_bundle_writes_all_parts(bundle_env):
    be = bundle_env
    (be["fix"] / "diff").write_text("diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1,2 @@\n one\n+two\n")
    res, out = _bundle(be)
    assert res.returncode == 3, res.stderr                       # EYE-2 fails in the fake Jira: partial
    for f in ("pr.json", "diff", "diffstat.txt", "comments.json", "approvals.json", "builds.json",
              "failed_tests.json", "summary.md", "errors.txt", "jira/EYE-1.json"):
        assert (out / f).is_file(), f
    assert not (out / "raw").exists() and not (out / "jira" / "CVE-2026.json").exists()
    assert _git(out / "worktree", "rev-parse", "HEAD") == be["head"]
    assert [c["id"] for c in json.loads((out / "comments.json").read_text())] == [11, 12]
    appr = json.loads((out / "approvals.json").read_text())
    assert appr["approved"] == ["bob"] and appr["pending"] == ["carol"]
    builds = json.loads((out / "builds.json").read_text())["builds"]
    assert len(builds) == 1 and builds[0]["result"] == "FAILURE"
    assert json.loads((out / "failed_tests.json").read_text()) == [
        {"build": "avenger » PR-7 #3", "class": "FooTest", "name": "test_b", "status": "REGRESSION"}]
    assert json.loads((out / "jira" / "EYE-1.json").read_text())["fields"]["status"] == "Done"
    assert "jira: EYE-2 fetch failed" in (out / "errors.txt").read_text()
    summary = (out / "summary.md").read_text()
    assert "# avenger#7: EYE-1 fix the thing" in summary and "1 files, +1 -0" in summary and "FooTest.test_b" in summary
    calls = (be["tmp"] / "calls.log").read_text()
    assert "evil.example.com" not in calls                      # credentials go below the Jenkins suffix only
    assert "https://jenkins.ci.example.invalid/job/avenger/job/PR-7/3/api/json" in calls
    assert "https://stash.example.invalid/rest/api/1.0/projects/EYE/repos/avenger/pull-requests/7" in calls
    assert TOKEN not in res.stdout + res.stderr
    assert all(TOKEN.encode() not in p.read_bytes() for p in out.rglob("*") if p.is_file())
    assert res.stdout.startswith("PARTIAL ")


def test_pr_bundle_keeps_tokens_out_of_curl_argv(bundle_env):
    """xval 1qij P1: no token in any curl argv; curl gets the credentials in a config on stdin."""
    be = bundle_env
    (be["fix"] / "diff").write_text("diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1,2 @@\n one\n+two\n")
    res, out = _bundle(be, "--no-worktree")
    assert res.returncode == 3, res.stderr
    argvs = [json.loads(ln) for ln in (be["tmp"] / "calls.log").read_text().splitlines()]
    assert len(argvs) >= 6
    for argv in argvs:
        joined = " ".join(argv)
        assert TOKEN not in joined and JTOKEN not in joined, argv
        assert "-H" not in argv and "-u" not in argv and "-K" in argv
    cfgs = [json.loads(ln) for ln in (be["tmp"] / "cfg.log").read_text().splitlines()]
    assert f'header = "Authorization: Bearer {TOKEN}"\n' in cfgs
    assert f'user = "u@example.com:{JTOKEN}"\n' in cfgs
    assert len(json.loads((out / "builds.json").read_text())["builds"]) == 1


def test_pr_bundle_quotes_token_in_curl_config(bundle_env):
    be = bundle_env
    api = be["tmp"] / "skills" / "pr-merge-gate" / "scripts" / "corp_api.sh"
    api.write_text(api.read_text().replace(TOKEN, TOKEN + '\\\\x\\"y'))
    res, _ = _bundle(be, "--no-worktree")
    assert res.returncode == 3, res.stderr
    cfgs = [json.loads(ln) for ln in (be["tmp"] / "cfg.log").read_text().splitlines()]
    assert f'header = "Authorization: Bearer {TOKEN}\\\\x\\"y"\n' in cfgs


@pytest.mark.parametrize("state,http,text", [
    ("MERGED", "404", "builds: Jenkins job of build 1 is gone (HTTP 404, PR is merged); no CI result in the bundle"),
    ("OPEN", "404", "builds: no Jenkins data for build 1 (HTTP 404); no CI result in the bundle"),
    ("OPEN", "500", "builds: no Jenkins data for build 1 (HTTP 500); no CI result in the bundle"),
])
def test_pr_bundle_jenkins_fetch_error_is_not_a_ci_result(bundle_env, state, http, text):
    """Reviewer of xval 1qij: exit 3 for a merged PR is right; the bundle must not say that CI failed."""
    be = bundle_env
    pr = json.loads((be["fix"] / "pr.json").read_text())
    pr["state"] = state
    (be["fix"] / "pr.json").write_text(json.dumps(pr))
    be["env"]["FAKE_JENKINS_HTTP"] = http
    res, out = _bundle(be, "--no-worktree")
    assert res.returncode == 3, res.stderr
    errors = (out / "errors.txt").read_text()
    assert text in errors.splitlines()
    for f in (out / "errors.txt", out / "summary.md"):
        assert "build 1 failed" not in f.read_text() and "Jenkins build" not in f.read_text()
    assert json.loads((out / "builds.json").read_text())["builds"] == []


def test_pr_bundle_jenkins_token_refused_goes_anonymous(bundle_env):
    be = bundle_env
    be["env"]["FAKE_JENKINS_HTTP"] = "401"
    res, out = _bundle(be, "--no-worktree")
    assert res.returncode == 3, res.stderr
    assert "Jenkins token refused (HTTP 401); trying anonymous" in res.stderr
    assert json.loads((out / "builds.json").read_text())["builds"][0]["result"] == "FAILURE"
    assert JTOKEN not in (be["tmp"] / "calls.log").read_text()


def test_pr_bundle_local_diff_fallback_and_no_worktree(bundle_env):
    be = bundle_env
    res, out = _bundle(be, "--no-worktree")
    assert res.returncode == 3, res.stderr
    assert "+two" in (out / "diff").read_text() and not (out / "worktree").exists()


def test_pr_bundle_refuses_token_in_bundle_and_bad_args(bundle_env):
    be = bundle_env
    pr = json.loads((be["fix"] / "pr.json").read_text())
    pr["description"] = "leak " + TOKEN
    (be["fix"] / "pr.json").write_text(json.dumps(pr))
    res, out = _bundle(be, "--no-worktree")
    assert res.returncode == 1 and TOKEN not in res.stdout + res.stderr
    assert not (out / "pr.json").exists() and not (out / "summary.md").exists()
    for args in (["avenger"], ["ave nger", "7"], ["avenger", "7x"], ["avenger#7", "8"]):
        r = subprocess.run(["bash", str(SEED / "pr-bundle.sh"), *args], env=be["env"], capture_output=True,
                           text=True, timeout=30)
        assert r.returncode == 2, args


def test_pr_bundle_host_not_configured_does_nothing(bundle_env):
    be = bundle_env
    del be["env"]["APEX_STASH_URL"]
    res, out = _bundle(be, "--no-worktree")
    assert res.returncode == 2 and "host not configured" in res.stderr
    assert not (be["tmp"] / "calls.log").exists() and not out.exists()


def test_pr_bundle_reads_hosts_file_and_no_jenkins_suffix_sends_no_jenkins_call(bundle_env):
    be = bundle_env
    hosts = be["tmp"] / "hosts.json"
    hosts.write_text(json.dumps({"stash": "stash.example.invalid"}))
    del be["env"]["APEX_STASH_URL"], be["env"]["APEX_JENKINS_SUFFIX"]
    be["env"]["APEX_HOSTS_FILE"] = str(hosts)
    res, out = _bundle(be, "--no-worktree")
    assert res.returncode == 3, res.stderr
    calls = (be["tmp"] / "calls.log").read_text()
    assert "https://stash.example.invalid/rest/api/1.0/projects/EYE/repos/avenger/pull-requests/7" in calls
    assert "jenkins" not in calls and "evil.example.com" not in calls
    assert json.loads((out / "builds.json").read_text())["builds"] == []


def test_pr_bundle_pr_fetch_failure(bundle_env):
    be = bundle_env
    (be["fix"] / "pr.json").unlink()
    res, _ = _bundle(be)
    assert res.returncode == 1


def test_pr_bundle_sends_only_read_calls():
    text = (SEED / "pr-bundle.sh").read_text()
    for bad in ("-X", "--data", " -d ", "POST", "PUT", "DELETE", "set -x", "git push"):
        assert bad not in text, bad


# ---- devbox-suite.sh with a fake runner, a fake pce_ssh and a fake classifier ---------------------------------------

FAKE_RUNNER = '''#!/usr/bin/env bash
echo "# box: fake"
echo "cd ~/ultron/automation-framework && ruby FrameWorkStart.rb -w $8 -j"
'''

# Like pce_ssh.sh under expect: a spawn line before the output and CR characters at the line ends.
FAKE_SSH = r'''#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$2" in
	-c) echo "spawn sh -c ssh $1 bash /tmp/pce_ssh_1.sh"; case "$3" in
		*BOX_NOW*) printf '===BOX_NOW=%s===\r\n' "${FAKE_NOW:-1700000000}"; echo "===DONE rc=0===" ;;
		*JUNIT_MTIME*) [ "${FAKE_MTIME:-1700000100}" = none ] && { echo "===DONE rc=1==="; exit 0; }
			printf '===JUNIT_MTIME=%s===\r\n' "${FAKE_MTIME:-1700000100}"
			sed 's/$/\r/' "$FIX/junit.xml"; echo "===DONE rc=0===" ;;
		true) echo "===DONE rc=0===" ;;
		cat*) cat "$FIX/junit.xml"; echo "===DONE rc=0===" ;;
	esac ;;
	--async) echo "started; follow with --tail /tmp/pce_ssh_42.log" ;;
	--tail)
		[ "${FAKE_MODE:-}" = down ] && exit 255
		[ "${FAKE_MODE:-}" = hang ] && sleep 30
		n=$(( $(cat "$FIX/n" 2>/dev/null || echo 0) + 1 )); echo $n > "$FIX/n"
		[ "${FAKE_MODE:-}" = slow ] && { echo running; exit 0; }
		[ "$n" -ge 2 ] && echo "===DONE rc=${FAKE_RC:-0}===" || echo running ;;
esac
'''

FAKE_CLASSIFY = '''import argparse, xml.etree.ElementTree as ET
ap = argparse.ArgumentParser(); ap.add_argument("--junit"); ap.add_argument("--expected"); a = ap.parse_args()
seen = {}
for s in ET.parse(a.junit).getroot().iter("testsuite"):
    seen[s.get("name")] = "regression" if int(s.get("failures", 0)) else "ok"
for e in a.expected.split(","):
    print(e + "\\t" + seen.get(e, "gap"))
'''


@pytest.fixture
def suite_env(tmp_path):
    fix = tmp_path / "fix"
    fix.mkdir()
    (fix / "junit.xml").write_text('<testsuites><testsuite name="s1" tests="3" failures="0" errors="0"/>'
                                   '<testsuite name="s2" tests="2" failures="1" errors="0"/></testsuites>\n')
    for name, text in (("runner.sh", FAKE_RUNNER), ("ssh.sh", FAKE_SSH), ("classify.py", FAKE_CLASSIFY)):
        (tmp_path / name).write_text(text)
        (tmp_path / name).chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("FAKE_MODE", "FAKE_RC", "FAKE_NOW", "FAKE_MTIME")}
    env.update(ULTRON_RUNNER=str(tmp_path / "runner.sh"), PCE_SSH=str(tmp_path / "ssh.sh"),
               ULTRON_CLASSIFY=str(tmp_path / "classify.py"), FIX=str(fix), FAKE_LOG=str(tmp_path / "ssh.log"))
    return tmp_path, env


def _suite(tmp, env, *extra, suites="s1,s2,s3"):
    return subprocess.run(["bash", str(SEED / "devbox-suite.sh"), "--box", "devtest22", "--testbed", "tb", "--cfg",
                           "c.yml", "--suites", suites, "--out", str(tmp / "out"), "--interval", "1", *extra],
                          env=env, capture_output=True, text=True, timeout=120)


def test_devbox_suite_dry_run_calls_no_box(suite_env):
    tmp, env = suite_env
    res = _suite(tmp, env, "--dry-run")
    assert res.returncode == 0, res.stderr
    assert "ruby FrameWorkStart.rb" in res.stdout and "cat ~/ultron/automation-framework/Jenkins-CI.xml" in res.stdout
    assert not (tmp / "ssh.log").exists() and not (tmp / "out").exists()


def test_devbox_suite_writes_pass_fail_table(suite_env):
    tmp, env = suite_env
    res = _suite(tmp, env)
    assert res.returncode == 1, res.stderr
    r = json.loads((tmp / "out" / "results.json").read_text())
    assert r["state"] == "done" and r["remote_rc"] == "0" and r["checks"] == 2 and r["pass"] is False
    assert [(x["suite"], x["result"]) for x in r["rows"]] == [("s1", "PASS"), ("s2", "FAIL"), ("s3", "GAP")]
    table = (tmp / "out" / "results.md").read_text()
    assert "| s1 | PASS | 3 | 0 | 0 | 0 |" in table and "| s2 | FAIL | 2 | 1 |" in table
    assert "===DONE" not in (tmp / "out" / "junit.xml").read_text()
    assert (tmp / "out" / "junit.xml").read_text().startswith("<testsuites>")    # no spawn line, no tag line
    assert r["junit_fresh"] is True and "JUnit newer than start: yes" in table
    (tmp / "fix" / "n").unlink()
    res = _suite(tmp, env, suites="s1")
    assert res.returncode == 0 and json.loads((tmp / "out" / "results.json").read_text())["pass"] is True


def test_devbox_suite_needs_remote_rc_0(suite_env):
    """xval 1qij P2: a failed run with a good JUnit file is not PASS."""
    tmp, env = suite_env
    env["FAKE_RC"] = "1"
    res = _suite(tmp, env, suites="s1")
    assert res.returncode == 1, res.stderr
    r = json.loads((tmp / "out" / "results.json").read_text())
    assert r["remote_rc"] == "1" and r["pass"] is False and r["rows"][0]["result"] == "PASS"
    assert "FAIL" in res.stderr


@pytest.mark.parametrize("mtime,code", [
    ("1699999999", 1),     # older than the run start
    ("1700000000", 1),     # the exact run start: not newer
    ("1700000001", 0),
    ("none", 1),           # no JUnit file on the box
])
def test_devbox_suite_needs_junit_newer_than_start(suite_env, mtime, code):
    """xval 1qij P2: an old Jenkins-CI.xml of an earlier run must not give PASS."""
    tmp, env = suite_env
    env.update(FAKE_NOW="1700000000", FAKE_MTIME=mtime)
    res = _suite(tmp, env, suites="s1")
    assert res.returncode == code, res.stderr
    r = json.loads((tmp / "out" / "results.json").read_text())
    assert r["junit_fresh"] is (code == 0) and r["pass"] is (code == 0)
    assert r["rows"][0]["result"] == ("PASS" if code == 0 else "INCONCLUSIVE")


@pytest.mark.parametrize("mode,args,code,state", [
    ("slow", ["--timeout", "3"], 6, "timeout"),
    ("down", ["--timeout", "60"], 7, "check-failed"),
    ("hang", ["--timeout", "4", "--check-timeout", "1"], 6, "timeout"),
])
def test_devbox_suite_bounded_loop(suite_env, mode, args, code, state):
    tmp, env = suite_env
    env["FAKE_MODE"] = mode
    res = _suite(tmp, env, *args)
    assert res.returncode == code, res.stderr
    r = json.loads((tmp / "out" / "results.json").read_text())
    assert r["state"] == state and r["remote_log"] == "/tmp/pce_ssh_42.log" and r["wall_s"] < 30
    assert {x["result"] for x in r["rows"]} == {state.upper()}


def test_devbox_suite_preflight_and_args(suite_env):
    tmp, env = suite_env
    (tmp / "ssh.sh").write_text("#!/usr/bin/env bash\necho no\n")
    assert _suite(tmp, env).returncode == 4
    for bad in (["--box", "a;b"], ["--timeout", "x"], ["--nope"]):
        r = subprocess.run(["bash", str(SEED / "devbox-suite.sh"), "--testbed", "t", "--cfg", "c", "--suites", "s",
                            "--box", "b", *bad], env=env, capture_output=True, text=True, timeout=30)
        assert r.returncode == 2, bad
