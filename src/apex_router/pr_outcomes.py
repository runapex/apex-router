"""outcome:pr — the merge-ready outcome of the Stash pull requests that hold the commits of a pi job. Read-only.

Why: tests passed is not the outcome (MergeReady-Bench, arXiv 2612.02506: 172 of 400 solved attempts were
merge-ready). A reviewer and the build decide here, not a model.

Link (job -> PR), no model call:
  1. The job has commits: ``git_head_start..git_head_end`` (at most MAX_JOB_COMMITS) in a repo whose ``origin``
     is on the Stash host (key ``stash`` of ~/.apex-router/hosts.json, see apex_router.hosts). Only a commit with a committer time in the job window (``started``..``ended`` of
     meta.json) is job work: a fast-forward or a rebase brings in older commits of other persons.
  2. Candidate PRs: the PRs that hold the end commit (``/commits/{sha}/pull-requests``), and the outgoing PRs
     of the job branch (``git_branch``, ``branch`` of meta.json; ``/pull-requests?at=refs/heads/<branch>``).
  3. A candidate is linked only when 1 or more PR commits are job commits: the same sha (``sha``), or the same
     author time and the same subject line (``amend``: an amend or a rebase keeps both). A branch name alone
     does not link (a name can be used again).

Values for each PR:
  state        OPEN, MERGED, DECLINED
  approvals    the count of reviewers with status APPROVED
  reviews      the count of review events (APPROVED, REVIEWED, or COMMENTED by a person who is not the author and
               not a service account svc_*)
  rework       the count of PR commits with a committer time (else author time) after the first change request:
               REVIEWED (needs work) or COMMENTED by a person who is not the author and not svc_*. An approval
               does not start it. 0 with no change request.
  build        green (each build key has SUCCESSFUL as its last state), red (1 or more FAILED), running, none
  merge_ready  OPEN: null (no value). MERGED with build green and rework 0: true. Else false.

Output: ``labels/pr_outcomes.jsonl`` under APEX_HOME, one row for each linked PR. A row holds ids, enums and
counts only: no title, no description, no branch name, no commit subject, no user name. Each run writes the
file again. A PR in a final state (MERGED, DECLINED) with a final build (not running) is not fetched again. The
job links of the old file stay: a run adds links and never drops one. A stored PR that is not final is read again.
On a Stash error the stored values stay.

Stash: GET requests only. Token: STASH_ACCESS_TOKEN from the environment, else ``export STASH_ACCESS_TOKEN="..."``
of ~/.bash_profile. The token is never printed and never written.

Usage:  apex-router pr-outcomes collect [--max-jobs N] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from . import hosts
from . import job_record as jr

SCHEMA = 1
HTTP_TIMEOUT_S = 30
MAX_JOB_COMMITS = 30
MAX_JOBS = 300                      # one run examines at most this many jobs (newest first)
MAX_PAGES = 5                       # pages of one paged Stash list (100 items each)
MAX_BRANCHES = 3
STATES = ("OPEN", "MERGED", "DECLINED")
FINAL_STATES = ("MERGED", "DECLINED")
BUILDS = ("green", "red", "running", "none", "unknown")   # unknown: the build request failed
REVIEW_ACTIONS = ("APPROVED", "REVIEWED")
REWORK_ACTIONS = ("REVIEWED", "COMMENTED")   # needs-work or a comment: a request for a change (an approval is not)
LINKS = ("sha", "amend", "mixed")
# ssh://git@<stash host>:7999/eye/avenger.git, https://<stash host>/scm/eye/avenger.git, git@<stash host>:eye/x.git


def remote_re(host: str) -> re.Pattern | None:
    """The origin remote pattern for one Stash host, or None when the host is not configured."""
    if not host:
        return None
    return re.compile(r"^(?:ssh://[^@/]+@|https://(?:[^@/]+@)?|[^@/]+@)" + re.escape(host)
                      + r"(?::[0-9]+)?[:/](?:scm/)?([A-Za-z0-9_.~-]{1,64})/([A-Za-z0-9_.-]{1,100}?)(?:\.git)?/?$")
TOKEN_LINE_RE = re.compile(r'^export STASH_ACCESS_TOKEN="([^"$`\\]+)"\s*$', re.M)


def out_path() -> Path:
    return jr.LABELS / "pr_outcomes.jsonl"


def stash_token() -> str | None:
    t = os.environ.get("STASH_ACCESS_TOKEN")
    if t:
        return t
    try:
        hits = TOKEN_LINE_RE.findall((Path.home() / ".bash_profile").read_text(errors="replace"))
    except OSError:
        return None
    return hits[-1] if hits else None


def stash_fetcher(token: str | None) -> Callable[[str], dict | None]:
    """A GET-only fetcher: path (below the Stash base URL) -> JSON dict, or None on an error. Never raises."""
    from .safe_http import urlopen

    def fetch(path: str) -> dict | None:
        base = hosts.base_url("stash")
        if not token or not base or not path.startswith("/rest/"):
            return None
        req = urllib.request.Request(base + path, method="GET",
                                     headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        try:
            with urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
                data = json.loads(resp.read(20 * 1024 * 1024))
            return data if isinstance(data, dict) else None
        except (urllib.error.URLError, OSError, ValueError):
            return None
        except Exception:  # noqa: BLE001 — one bad answer must not stop the run
            return None
    return fetch


def stash_repo(root: str) -> tuple[str, str] | None:
    """(PROJECT, repo) of the ``origin`` remote of a git folder on the Stash host, else None."""
    pat = remote_re(hosts.get("stash"))
    if pat is None:
        return None
    rc, out = jr._git(root, "remote", "get-url", "origin")
    m = pat.match(out.strip()) if rc == 0 else None
    return (m.group(1).upper(), m.group(2)) if m else None


def job_commits(root: str, start: str, end: str, started_ms, ended_ms) -> list[tuple[str, int, str]]:
    """[(sha, author time in s, subject)] of the commits of start..end whose committer time is in the job window
    (started_ms..ended_ms, both ends included, compared in whole seconds). A fast-forward or a rebase brings in the
    commits of other persons: their committer time is before the job. No valid window: []. The subject stays in
    memory only."""
    lo, hi = jr._num(started_ms), jr._num(ended_ms)
    if lo is None or hi is None or lo < 0 or hi < lo:
        return []
    lo_s, hi_s = int(lo // 1000), int(hi // 1000)
    rc, out = jr._git(root, "log", f"--max-count={MAX_JOB_COMMITS}", "--format=%H%x02%at%x02%ct%x02%s%x03", f"{start}..{end}")
    res = []
    for part in out.split("\x03") if rc == 0 else []:
        f = part.strip("\n").split("\x02")
        if len(f) == 4 and jr.SHA_RE.match(f[0]) and f[1].isdigit() and f[2].isdigit() and lo_s <= int(f[2]) <= hi_s:
            res.append((f[0], int(f[1]), f[3]))
    return res


def _paged(fetch, path: str) -> list[dict] | None:
    """The values of a paged Stash list (MAX_PAGES pages at most). None when the first page fails."""
    out: list[dict] = []
    start = 0
    for i in range(MAX_PAGES):
        sep = "&" if "?" in path else "?"
        d = fetch(f"{path}{sep}limit=100&start={start}")
        if d is None:
            return None if i == 0 else out
        vals = d.get("values")
        out += [v for v in vals if isinstance(v, dict)] if isinstance(vals, list) else []
        nxt = d.get("nextPageStart")
        if d.get("isLastPage", True) or not isinstance(nxt, int) or isinstance(nxt, bool) or nxt <= start:
            break
        start = nxt
    return out


def _ms(v) -> int | None:
    return int(v) if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10 ** 15 else None


def _slug(user) -> str:
    return str(user.get("slug") or user.get("name") or "") if isinstance(user, dict) else ""


def _service(slug: str) -> bool:
    return slug.lower().startswith(("svc_", "svc-"))


def _commit_ms(c: dict) -> int | None:
    """committerTimestamp of a Stash PR commit, else authorTimestamp (an older Stash gives no committer time)."""
    t = _ms(c.get("committerTimestamp"))
    return t if t is not None else _ms(c.get("authorTimestamp"))


def build_state(statuses: list[dict]) -> str:
    """green, red, running or none from the build statuses of one commit (last state of each key)."""
    last: dict[str, tuple[int, str]] = {}
    for s in statuses:
        key, state, t = s.get("key"), s.get("state"), _ms(s.get("dateAdded")) or 0
        if isinstance(key, str) and state in ("SUCCESSFUL", "FAILED", "INPROGRESS") and (key not in last or t >= last[key][0]):
            last[key] = (t, state)
    states = {st for _t, st in last.values()}
    if not states:
        return "none"
    if "FAILED" in states:
        return "red"
    return "running" if "INPROGRESS" in states else "green"


PENDING_BUILDS = ("running", "unknown")


def merge_ready(state, build, rework) -> bool | None:
    """OPEN or an unknown state: None. MERGED with a running or unknown build: None (no final value yet; xval bt7o P1).
    MERGED, build green and rework 0: True. Else False."""
    if state not in FINAL_STATES or (state == "MERGED" and build in PENDING_BUILDS):
        return None
    return state == "MERGED" and build == "green" and rework == 0


def pr_values(pr: dict, activities: list[dict], commits: list[dict], statuses: list[dict]) -> dict:
    """The counts and enums of one PR (no text). Pure."""
    state = pr.get("state") if pr.get("state") in STATES else None
    author = _slug((pr.get("author") or {}).get("user"))
    reviewers = pr.get("reviewers") if isinstance(pr.get("reviewers"), list) else []
    approvals = sum(1 for r in reviewers if isinstance(r, dict) and r.get("status") == "APPROVED")
    times, change_asks = [], []
    for a in activities:
        slug, t = _slug(a.get("user")), _ms(a.get("createdDate"))
        if t is None or not slug or slug == author or _service(slug):
            continue
        if a.get("action") in REVIEW_ACTIONS or a.get("action") == "COMMENTED":
            times.append(t)
        if a.get("action") in REWORK_ACTIONS:
            change_asks.append(t)
    first = min(change_asks) if change_asks else None
    # committer time: an amend or a rebase after the review keeps the author time but gets a new committer time
    rework = 0 if first is None else sum(1 for c in commits if (_commit_ms(c) or 0) > first)
    build = build_state(statuses)
    return {"state": state, "merged": state == "MERGED", "approvals": approvals, "reviews": len(times),
            "rework": rework, "build": build, "merge_ready": merge_ready(state, build, rework)}


def _link(pr_commits: list[dict], jobc: list[tuple[str, int, str]]) -> str | None:
    """sha when a PR commit is a job commit, amend when a PR commit has the author time and subject of one."""
    shas = {c.get("id") for c in pr_commits}
    if any(s in shas for s, _t, _m in jobc):
        return "sha"
    keys = {(t, m) for _s, t, m in jobc}
    for c in pr_commits:
        t, msg = _ms(c.get("authorTimestamp")), c.get("message")
        if t is not None and isinstance(msg, str) and (t // 1000, msg.split("\n", 1)[0]) in keys:
            return "amend"
    return None


def _branches(meta: dict) -> list[str]:
    out = []
    for k in ("git_branch", "branch"):
        b = meta.get(k)
        if isinstance(b, str) and b.strip() and b.strip() not in out and b.strip() not in ("main", "master", "develop", "HEAD"):
            out.append(b.strip())
    return out[:MAX_BRANCHES]


def _pr_key(project: str, repo: str, pid) -> str:
    return f"{project}/{repo}#{pid}"


def collect(fetch: Callable[[str], dict | None], scan: dict | None = None, now: float | None = None,
            max_jobs: int = MAX_JOBS) -> dict:
    """Link the jobs to PRs, read each PR, write ``labels/pr_outcomes.jsonl``. Returns the counts."""
    now = time.time() if now is None else now
    scan = jr._scan() if scan is None else scan
    old = {}                           # every valid stored row: its job links are never dropped
    for r in jr._read_jsonl(out_path()):
        pk, pid = r.get("repo"), r.get("pr")
        if (isinstance(pk, str) and jr._token(pk, jr.ID_RE) and pk.count("/") == 1 and isinstance(pid, int)
                and not isinstance(pid, bool) and pid >= 0 and isinstance(r.get("jobs"), list)):
            old[f"{pk}#{pid}"] = r
    counts = {"jobs_examined": 0, "jobs_stash": 0, "jobs_linked": 0, "requests": 0, "request_errors": 0,
              "candidates": 0, "link_sha": 0, "link_amend": 0}

    def get(path):
        counts["requests"] += 1
        d = fetch(path)
        if d is None:
            counts["request_errors"] += 1
        return d

    def paged(path):
        return _paged(get, path)

    prs: dict[str, dict] = {}          # key -> {"project", "repo", "id", "pr", "commits", "jobs": {id: link}}
    remotes: dict[str, tuple | None] = {}
    metas = sorted(((j, m) for j, (m, _d) in scan.items() if m.get("kind") == "pi"),
                   key=lambda jm: -(jr._num(jm[1].get("created")) or 0))
    for jid, meta in metas:
        start, end = str(meta.get("git_head_start") or ""), str(meta.get("git_head_end") or "")
        if not jr.SHA_RE.match(start) or not jr.SHA_RE.match(end) or start == end or jr.is_replay(meta):
            continue
        if counts["jobs_examined"] >= max_jobs:
            break
        counts["jobs_examined"] += 1
        root = next((r for r in (meta.get("cwd"), meta.get("git_dir")) if isinstance(r, str) and os.path.isabs(r) and os.path.isdir(r)), None)
        if root is None or jr._token(jid) is None:
            continue
        if root not in remotes:
            remotes[root] = stash_repo(root)
        if remotes[root] is None:
            continue
        project, repo = remotes[root]
        jobc = job_commits(root, start, end, meta.get("started"), meta.get("ended"))
        if not jobc:
            continue
        counts["jobs_stash"] += 1
        base = f"/rest/api/1.0/projects/{urllib.parse.quote(project)}/repos/{urllib.parse.quote(repo)}"
        cands: dict[int, dict] = {}
        for p in paged(f"{base}/commits/{jobc[0][0]}/pull-requests") or []:
            if isinstance(p.get("id"), int):
                cands[p["id"]] = p
        for b in _branches(meta):
            q = urllib.parse.urlencode({"state": "ALL", "direction": "OUTGOING", "at": f"refs/heads/{b}"})
            for p in paged(f"{base}/pull-requests?{q}") or []:
                if isinstance(p.get("id"), int):
                    cands.setdefault(p["id"], p)
        linked = False
        for pid, p in sorted(cands.items()):
            counts["candidates"] += 1
            key = _pr_key(project, repo, pid)
            e = prs.get(key)
            if e is None:
                e = prs[key] = {"project": project, "repo": repo, "id": pid, "pr": p, "commits": None, "jobs": {}}
            if e["commits"] is None:
                e["commits"] = paged(f"{base}/pull-requests/{pid}/commits")   # None: failed; the value step fetches again
            how = _link(e["commits"] or [], jobc)
            if how:
                e["jobs"][jid] = how
                counts[f"link_{how}"] += 1
                linked = True
        counts["jobs_linked"] += linked
    # a stored PR that this run did not link again stays (its jobs can leave the MAX_JOBS window)
    for key, r in old.items():
        if key not in prs:
            project, repo = r["repo"].split("/")
            prs[key] = {"project": project, "repo": repo, "id": r["pr"], "pr": {}, "commits": None, "jobs": {}}
    vkeys = ("state", "merged", "approvals", "reviews", "rework", "build", "merge_ready")
    rows = []
    fetched = 0
    for key, e in sorted(prs.items()):
        pk = f"{e['project']}/{e['repo']}"
        prev = old.get(key)
        jobs = set(e["jobs"]) | {j for j in (prev or {}).get("jobs", []) if isinstance(j, str) and jr._token(j)}
        if not jobs:
            continue
        # final: a final state, a final build and a known merge_ready (a failed request leaves None: fetch again)
        if (prev is not None and prev.get("state") in FINAL_STATES and prev.get("build") not in PENDING_BUILDS
                and prev.get("merge_ready") is not None):
            vals = {k: prev.get(k) for k in vkeys}
        else:
            fetched += 1
            base = f"/rest/api/1.0/projects/{urllib.parse.quote(e['project'])}/repos/{urllib.parse.quote(e['repo'])}/pull-requests/{e['id']}"
            pr = get(base)
            if pr is None and prev is not None:          # Stash error: keep the stored values
                vals = {k: prev.get(k) for k in vkeys}
            else:
                pr = pr or e["pr"]
                if e["commits"] is None:
                    e["commits"] = paged(f"{base}/commits")   # None: the request failed
                acts = paged(f"{base}/activities")
                head = ((pr.get("fromRef") or {}).get("latestCommit"))
                st = paged(f"/rest/build-status/1.0/commits/{head}") if isinstance(head, str) and jr.SHA_RE.match(head) else []
                failed = acts is None or st is None or e["commits"] is None
                if failed and prev is not None:   # a dependent request failed: keep the stored values (xval bt7o P2)
                    vals = {k: prev.get(k) for k in vkeys}
                else:
                    vals = pr_values(pr, acts or [], e["commits"] or [], st or [])
                    if st is None:
                        vals["build"] = "unknown"
                    if failed:              # no stored row: no final value; merge_ready None makes the next run fetch again
                        vals["merge_ready"] = None
        links = set(e["jobs"].values())
        if prev is not None and prev.get("link") in LINKS:
            links.add(prev["link"])
        rows.append({"schema": SCHEMA, "repo": jr._token(pk, jr.ID_RE), "pr": e["id"], **vals,
                     "jobs": sorted(jobs), "link": links.pop() if len(links) == 1 else "mixed",
                     "ts": int(now * 1000)})
    jr.LABELS.mkdir(parents=True, exist_ok=True)
    jr._write_rows(rows, out_path())
    counts.update({"prs": len(rows), "prs_fetched": fetched,
                   **{f"state_{s.lower()}": sum(1 for r in rows if r["state"] == s) for s in STATES},
                   "merge_ready_true": sum(1 for r in rows if r["merge_ready"] is True),
                   "merge_ready_false": sum(1 for r in rows if r["merge_ready"] is False),
                   "merge_ready_none": sum(1 for r in rows if r["merge_ready"] is None),
                   "path": str(out_path())})
    return counts


def load_job_values(path: Path | None = None) -> dict[str, dict]:
    """job id -> {"merge_ready": True/False/None, "pr_n": n} from pr_outcomes.jsonl. With 2 or more PRs: False when
    one is False, else None when one is None, else True. A bad row is skipped."""
    by_job: dict[str, list] = {}
    for r in jr._read_jsonl(path or out_path()):
        mr = r.get("merge_ready")
        if mr not in (True, False, None) or not isinstance(r.get("jobs"), list):
            continue
        if mr is not None and r.get("state") not in FINAL_STATES:
            continue
        for j in r["jobs"]:
            if isinstance(j, str) and jr._token(j):
                by_job.setdefault(j, []).append(mr)
    out = {}
    for j, vs in by_job.items():
        v = False if False in vs else (None if None in vs else True)
        out[j] = {"merge_ready": v, "pr_n": len(vs)}
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="apex-router pr-outcomes",
                                 description="outcome:pr: merge-ready value of the Stash PRs of pi jobs (read-only GET requests).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="link jobs to PRs and write labels/pr_outcomes.jsonl")
    c.add_argument("--max-jobs", type=int, default=MAX_JOBS, metavar="N")
    c.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not hosts.get("stash"):
        print("pr-outcomes: " + hosts.not_configured("stash"), file=sys.stderr)
        return 2
    token = stash_token()
    if not token:
        print("pr-outcomes: STASH_ACCESS_TOKEN not set (env or ~/.bash_profile)", file=sys.stderr)
        return 2
    res = collect(stash_fetcher(token), max_jobs=max(0, a.max_jobs))
    if a.json:
        print(json.dumps(res))
    else:
        print(f"pr outcomes: {res['prs']} PRs ({res['merge_ready_true']} merge-ready, {res['merge_ready_false']} not, "
              f"{res['merge_ready_none']} open), {res['jobs_linked']} of {res['jobs_stash']} Stash jobs linked, "
              f"{res['requests']} GET requests ({res['request_errors']} errors) -> {res['path']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
