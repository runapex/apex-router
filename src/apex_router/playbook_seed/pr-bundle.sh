#!/usr/bin/env bash
# pr-bundle.sh: write one review bundle folder for one Stash PR (read-only on Stash, Jenkins and Jira).
# Use:  pr-bundle.sh <repo> <pr-id> [--out DIR] [--git-dir DIR] [--no-worktree]
#       pr-bundle.sh <repo>#<pr-id> [...]
# Bundle: pr.json diff diffstat.txt comments.json approvals.json builds.json failed_tests.json jira/<KEY>.json
#         worktree/ (detached at the PR head) summary.md errors.txt
# Exit: 0 all parts written; 3 partial bundle (see errors.txt); 1 PR fetch failed; 2 usage error.
# Reuses (not copies): the token loader pr-merge-gate/scripts/*_api.sh (token load only) and jira-tracker/scripts/jira_track.py
# (fetch). Local curl helpers give the credentials to curl as a config on stdin (-K -), never in argv.
# Each network call has a time limit. Tokens are never printed.
# Hosts: key stash and key jenkins_suffix of ~/.apex-router/hosts.json (APEX_HOSTS_FILE); APEX_STASH_URL and
#      APEX_JENKINS_SUFFIX win. No Stash host: exit 2. No Jenkins suffix: no Jenkins request (credentials stay local).
# Env: APEX_SKILLS_DIR (default ~/.claude/skills), STASH_API_LIB, JIRA_TRACK (paths of the reused scripts),
#      PR_BUNDLE_ROOT (default $TMPDIR/pr-bundles), PR_BUNDLE_PROJECT (default EYE),
#      PR_BUNDLE_CURL_MAX_S (default 30), PR_BUNDLE_GIT_S (default 120), PR_BUNDLE_JIRA_MAX (default 5).
set -u -o pipefail
umask 077

usage() { sed -n 2,4p "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
SKILLS="${APEX_SKILLS_DIR:-$HOME/.claude/skills}"
if [ -z "${STASH_API_LIB:-}" ]; then
	for f in "$SKILLS"/pr-merge-gate/scripts/*_api.sh; do [ -r "$f" ] && { STASH_API_LIB=$f; break; }; done
fi
STASH_API_LIB="${STASH_API_LIB:-$SKILLS/pr-merge-gate/scripts/*_api.sh}"
JIRA_TRACK="${JIRA_TRACK:-$SKILLS/jira-tracker/scripts/jira_track.py}"
PROJECT="${PR_BUNDLE_PROJECT:-EYE}"
# host_cfg KEY ENV: the value of one host key (env first, then the hosts file); "" when not configured or not valid.
host_cfg() {
	python3 - "$1" "$2" <<'PY'
import json, os, re, sys
key, env = sys.argv[1], sys.argv[2]
host = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)+$")
v = os.environ.get(env) or ""
if not v.strip():
    try:
        data = json.load(open(os.environ.get("APEX_HOSTS_FILE") or os.path.expanduser("~/.apex-router/hosts.json")))
        v = data.get(key) if isinstance(data, dict) else ""
    except (OSError, ValueError, RecursionError):
        v = ""
v = v.strip().lower() if isinstance(v, str) else ""
if key == "jenkins_suffix":
    print(v if v.startswith(".") and host.match(v[1:]) else "")
else:
    v = (v[len("https://"):] if v.startswith("https://") else v).rstrip("/")
    print(v if host.match(v) else "")
PY
}
STASH_HOST=$(host_cfg stash APEX_STASH_URL)
JENKINS_SUFFIX=$(host_cfg jenkins_suffix APEX_JENKINS_SUFFIX)
STASH="https://$STASH_HOST"
CURL_MAX_S="${PR_BUNDLE_CURL_MAX_S:-30}"
GIT_S="${PR_BUNDLE_GIT_S:-120}"
JIRA_MAX="${PR_BUNDLE_JIRA_MAX:-5}"

repo="" id="" out="" git_dir="" worktree=1
while [ $# -gt 0 ]; do
	case "$1" in
		--out) out="${2:-}"; shift 2 || usage ;;
		--git-dir) git_dir="${2:-}"; shift 2 || usage ;;
		--no-worktree) worktree=0; shift ;;
		-h|--help) usage ;;
		-*) echo "pr-bundle: unknown option $1" >&2; exit 2 ;;
		*) if [ -z "$repo" ]; then repo="$1"; elif [ -z "$id" ]; then id="$1"; else usage; fi; shift ;;
	esac
done
case "$repo" in *#*) [ -z "$id" ] || usage; id="${repo##*#}"; repo="${repo%%#*}" ;; esac
[[ "$repo" =~ ^[a-z0-9][a-z0-9._-]{0,63}$ ]] || { echo "pr-bundle: bad repo name" >&2; exit 2; }
[[ "$id" =~ ^[0-9]{1,7}$ ]] || { echo "pr-bundle: bad PR id" >&2; exit 2; }
[[ "$PROJECT" =~ ^[A-Za-z0-9_~-]{1,32}$ ]] || { echo "pr-bundle: bad PR_BUNDLE_PROJECT" >&2; exit 2; }
[[ "$JIRA_MAX" =~ ^[0-9]{1,2}$ ]] || { echo "pr-bundle: bad PR_BUNDLE_JIRA_MAX" >&2; exit 2; }
[ -n "$STASH_HOST" ] || { echo "pr-bundle: host not configured: set stash in ~/.apex-router/hosts.json or APEX_STASH_URL" >&2; exit 2; }
[ -r "$STASH_API_LIB" ] || { echo "pr-bundle: Stash token loader not found: $STASH_API_LIB" >&2; exit 2; }

# Bound a local or git process in time (coreutils timeout, else perl alarm).
bound() {
	local s=$1; shift
	if command -v timeout >/dev/null 2>&1; then timeout -k 5 "$s" "$@"
	elif command -v gtimeout >/dev/null 2>&1; then gtimeout -k 5 "$s" "$@"
	else perl -e 'alarm shift; exec @ARGV or exit 127' "$s" "$@"; fi
}

# shellcheck source=/dev/null
. "$STASH_API_LIB"   # loads STASH_ACCESS_TOKEN, JENKINS_API_TOKEN, JENKINS_USER

# Credentials never go into a process argv (xval 1qij P1): the loader's stash_curl/jenkins_curl use -H and -u.
# Each helper writes a curl config to stdin with the printf builtin; curl reads it with -K -.
cfg_quote() {  # cfg_quote VALUE: one quoted curl config string; refuse control characters
	local v=$1
	case "$v" in *[[:cntrl:]]*) return 1 ;; esac
	v=${v//\\/\\\\}; v=${v//\"/\\\"}
	printf '"%s"' "$v"
}
stash_get() {  # stash_get URL: body on stdout; Bearer token in the config on stdin
	local q
	[ -n "${STASH_ACCESS_TOKEN:-}" ] || { echo "pr-bundle: STASH_ACCESS_TOKEN not set" >&2; return 1; }
	q=$(cfg_quote "Authorization: Bearer $STASH_ACCESS_TOKEN") || { echo "pr-bundle: bad STASH_ACCESS_TOKEN" >&2; return 1; }
	printf 'header = %s\n' "$q" | curl -fsS --connect-timeout 10 -m "$CURL_MAX_S" -K - "$1"
}
JK_HTTP=""
jenkins_try() {  # jenkins_try URL CONFIG: sets JK_HTTP; body in $out/raw/jk.body
	printf '%s' "$2" | curl -sS --connect-timeout 10 -m "$CURL_MAX_S" -K - -o "$out/raw/jk.body" \
		-w '%{http_code}' "$1"
}
jenkins_get() {  # jenkins_get URL: body on stdout; basic auth in the config on stdin, anonymous after a 401/403
	local url=$1 q rc
	JK_HTTP=""
	if [ -n "${JENKINS_API_TOKEN:-}" ]; then
		q=$(cfg_quote "${JENKINS_USER:-}:$JENKINS_API_TOKEN") || { echo "pr-bundle: bad JENKINS_API_TOKEN" >&2; return 1; }
		JK_HTTP=$(jenkins_try "$url" "user = $q"$'\n') || { rc=$?; JK_HTTP=""; rm -f "$out/raw/jk.body"; return $rc; }
		case "$JK_HTTP" in
			401|403) echo "pr-bundle: Jenkins token refused (HTTP $JK_HTTP); trying anonymous" >&2 ;;
			*) [[ "$JK_HTTP" =~ ^2[0-9][0-9]$ ]] && { cat "$out/raw/jk.body"; rm -f "$out/raw/jk.body"; return 0; }
			   rm -f "$out/raw/jk.body"; return 22 ;;
		esac
	fi
	JK_HTTP=$(jenkins_try "$url" "") || { rc=$?; JK_HTTP=""; rm -f "$out/raw/jk.body"; return $rc; }
	[[ "$JK_HTTP" =~ ^2[0-9][0-9]$ ]] && { cat "$out/raw/jk.body"; rm -f "$out/raw/jk.body"; return 0; }
	rm -f "$out/raw/jk.body"; return 22
}

[ -n "$out" ] || out="${PR_BUNDLE_ROOT:-${TMPDIR:-/tmp}/pr-bundles}/$repo-$id-$(date +%Y%m%d-%H%M%S)"
if [ -e "$out" ] && [ -n "$(ls -A "$out" 2>/dev/null)" ]; then echo "pr-bundle: $out is not empty" >&2; exit 2; fi
mkdir -p "$out/raw" "$out/jira" || exit 2
out="$(cd "$out" && pwd)"
: > "$out/errors.txt"
err() { printf '%s\n' "$*" >> "$out/errors.txt"; echo "pr-bundle: $*" >&2; }

B="$STASH/rest/api/1.0/projects/$PROJECT/repos/$repo/pull-requests/$id"
echo "pr-bundle: $repo#$id -> $out" >&2

# 1. PR. Without it there is no bundle.
stash_get "$B" > "$out/pr.json" || { err "pr: fetch failed"; exit 1; }
head=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["fromRef"]["latestCommit"])' "$out/pr.json" 2>/dev/null)
base=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["toRef"]["latestCommit"])' "$out/pr.json" 2>/dev/null)
[[ "$head" =~ ^[0-9a-f]{40}$ ]] || { err "pr: no head commit in pr.json"; exit 1; }
[[ "$base" =~ ^[0-9a-f]{40}$ ]] || base=""
pr_state=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("state") or "")' "$out/pr.json" 2>/dev/null)

# 2. Comments: activities, at most 5 pages of 100.
start=0
for page in 1 2 3 4 5; do
	f="$out/raw/activities.$page.json"
	stash_get "$B/activities?limit=100&start=$start" > "$f" || { err "comments: activities page $page failed"; rm -f "$f"; break; }
	next=$(python3 -c 'import json,sys;d=json.load(open(sys.argv[1]));print("" if d.get("isLastPage",True) else d.get("nextPageStart",""))' "$f" 2>/dev/null) || next=""
	[[ "$next" =~ ^[0-9]+$ ]] || break
	start=$next
	[ "$page" = 5 ] && err "comments: more than 5 pages; first 500 activities only"
done

# 3. Build status of the head commit, then the Jenkins builds and their failed tests (at most 3 builds).
stash_get "$STASH/rest/build-status/1.0/commits/$head?limit=50" > "$out/raw/build-status.json" \
	|| { err "builds: Stash build-status failed"; echo '{}' > "$out/raw/build-status.json"; }
n=0
while IFS= read -r url; do
	[ -n "$url" ] || continue
	n=$((n + 1))
	jenkins_get "${url}api/json?tree=number,result,building,duration,timestamp,url,fullDisplayName" \
		> "$out/raw/build.$n.json" || { rc=$?; rm -f "$out/raw/build.$n.json"
		# A fetch error is not a CI result (xval 1qij). After a merge, Jenkins deletes the PR job: HTTP 404.
		if [ "$JK_HTTP" = 404 ] && [ "$pr_state" = MERGED ]; then
			err "builds: Jenkins job of build $n is gone (HTTP 404, PR is merged); no CI result in the bundle"
		elif [ -n "$JK_HTTP" ]; then
			err "builds: no Jenkins data for build $n (HTTP $JK_HTTP); no CI result in the bundle"
		else
			err "builds: no Jenkins data for build $n (curl rc $rc); no CI result in the bundle"
		fi
		continue; }
	jenkins_get "${url}testReport/api/json?tree=failCount,passCount,skipCount,suites%5Bcases%5BclassName,name,status%5D%5D" \
		> "$out/raw/tests.$n.json" 2>/dev/null || { rm -f "$out/raw/tests.$n.json"; echo "pr-bundle: no test report for build $n" >&2; }
	printf '%s\n' "$url" > "$out/raw/build.$n.url"
done < <(python3 - "$out/raw/build-status.json" "$JENKINS_SUFFIX" <<'PY'
# Only https Jenkins URLs below the configured suffix: jenkins_get sends credentials to the URL. No suffix: none.
import json, re, sys, urllib.parse
try:
    vals = json.load(open(sys.argv[1])).get("values") or []
except (OSError, ValueError):
    vals = []
seen = []
for v in sorted(vals, key=lambda v: -(v.get("dateAdded") or 0)):
    u = urllib.parse.urlparse(v.get("url") or "")
    suffix = sys.argv[2]
    if not suffix or u.scheme != "https" or not (u.hostname or "").endswith(suffix) or "/job/" not in u.path:
        continue
    m = re.match(r"(.*?/job/.*?/\d+/)", u.path + "/")
    if not m:
        continue
    url = f"https://{u.hostname}{m[1]}"
    if url not in seen:
        seen.append(url)
print("\n".join(seen[:3]))
PY
)

# 4. Diff: the Stash raw diff; fallback below to local git after the worktree step.
stash_get "$B.diff?contextLines=3" > "$out/diff" || { rm -f "$out/diff"; echo "pr-bundle: Stash diff failed; try local git" >&2; }

# 5. Worktree at the PR head (local git; a fetch reads Stash over ssh only when the commit is missing).
[ -n "$git_dir" ] || git_dir="${PR_BUNDLE_GIT_DIR:-$HOME/dev/$repo}"
export GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=10"
have_commit() { git -C "$git_dir" cat-file -e "$1^{commit}" 2>/dev/null; }
if [ "$worktree" = 1 ] || [ ! -s "$out/diff" ]; then
	if ! git -C "$git_dir" rev-parse --git-dir >/dev/null 2>&1; then
		err "worktree: no git repo at $git_dir"
	elif ! have_commit "$head"; then
		bound "$GIT_S" git -C "$git_dir" fetch -q --no-tags origin "refs/pull-requests/$id/from" </dev/null >/dev/null 2>&1 \
			|| bound "$GIT_S" git -C "$git_dir" fetch -q --no-tags origin "$head" </dev/null >/dev/null 2>&1 || true
		have_commit "$head" || err "worktree: head ${head:0:12} not in $git_dir after fetch"
	fi
fi
if [ "$worktree" = 1 ] && have_commit "$head"; then
	bound "$GIT_S" git -C "$git_dir" worktree add -q --detach "$out/worktree" "$head" </dev/null >/dev/null 2>&1 \
		|| err "worktree: git worktree add failed"
fi
if [ ! -s "$out/diff" ]; then
	if [ -n "$base" ] && have_commit "$head" && have_commit "$base"; then
		git -C "$git_dir" diff "$base...$head" > "$out/diff" 2>/dev/null || err "diff: local git diff failed"
	else
		err "diff: Stash diff failed and the commits are not local"
	fi
fi

# 6. Jira: fields for the ticket keys in the title, the description and the branch name.
keys=$(python3 - "$out/pr.json" "$JIRA_MAX" <<'PY'
import json, re, sys
pr = json.load(open(sys.argv[1]))
text = " ".join([pr.get("title") or "", pr.get("description") or "", pr["fromRef"].get("displayId") or ""])
keys = []
for k in re.findall(r"(?<![A-Za-z0-9])([A-Z][A-Z0-9]{1,9}-[0-9]{1,7})(?![0-9])", text):
    if k not in keys and not k.startswith("CVE-"):
        keys.append(k)
print(" ".join(keys[:int(sys.argv[2])]))
PY
)
if [ -n "$keys" ]; then
	if [ -r "$JIRA_TRACK" ]; then
		for key in $keys; do
			bound 60 python3 - "$JIRA_TRACK" "$key" "$out/jira/$key.json" <<'PY' || err "jira: $key fetch failed"
# Import jira_track and call fetch(): no snapshot, no print. Write the fields and comment count only.
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("jira_track", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
try:
    s = mod.fetch(sys.argv[2])
except SystemExit as e:
    print(str(e)[:200], file=sys.stderr)
    sys.exit(1)
rec = {"key": s["key"], "url": s["url"], "fetched": s["fetched"], "fields": s["fields"],
       "comments": len(s.get("comments") or [])}
with open(sys.argv[3], "w") as f:
    json.dump(rec, f, indent=1, sort_keys=True)
PY
		done
	else
		err "jira: jira_track.py not found: $JIRA_TRACK"
	fi
fi

# 7. Derived files and summary.md.
python3 - "$out" "$repo" "$id" "$git_dir" <<'PY' || err "summary: build failed"
import glob, json, os, re, sys
out, repo, pid, git_dir = sys.argv[1:5]
J = lambda p, d=None: json.load(open(p)) if os.path.exists(p) else d
pr = J(f"{out}/pr.json")

def walk(c, anchor, acc):
    acc.append({"id": c.get("id"), "author": (c.get("author") or {}).get("name"), "created": c.get("createdDate"),
                "state": c.get("state"), "severity": c.get("severity"), "path": anchor.get("path"),
                "line": anchor.get("line"), "text": c.get("text") or ""})
    for r in c.get("comments") or []:
        walk(r, anchor, acc)

comments = []
for p in sorted(glob.glob(f"{out}/raw/activities.*.json"), key=lambda p: int(p.split(".")[-2])):
    for a in (J(p, {}) or {}).get("values") or []:
        if a.get("action") == "COMMENTED" and a.get("comment"):
            walk(a["comment"], a.get("commentAnchor") or {}, comments)
seen, uniq = set(), []
for c in comments:
    if c["id"] not in seen:
        seen.add(c["id"]); uniq.append(c)
json.dump(uniq, open(f"{out}/comments.json", "w"), indent=1)

revs = [{"name": r["user"].get("name"), "display": r["user"].get("displayName"), "status": r.get("status"),
         "approved": bool(r.get("approved"))} for r in pr.get("reviewers") or []]
appr = {"approved": [r["name"] for r in revs if r["status"] == "APPROVED"],
        "needs_work": [r["name"] for r in revs if r["status"] == "NEEDS_WORK"],
        "pending": [r["name"] for r in revs if r["status"] not in ("APPROVED", "NEEDS_WORK")], "reviewers": revs}
json.dump(appr, open(f"{out}/approvals.json", "w"), indent=1)

status = (J(f"{out}/raw/build-status.json", {}) or {}).get("values") or []
builds, failed = [], []
for p in sorted(glob.glob(f"{out}/raw/build.*.json")):
    n = p.split(".")[-2]
    b = J(p, {}) or {}
    t = J(f"{out}/raw/tests.{n}.json")
    row = {"url": b.get("url"), "name": b.get("fullDisplayName"), "number": b.get("number"),
           "result": b.get("result"), "building": b.get("building"), "duration_s": round((b.get("duration") or 0) / 1000),
           "tests": None}
    if t:
        row["tests"] = {k: t.get(k) for k in ("passCount", "failCount", "skipCount")}
        for s in t.get("suites") or []:
            for c in s.get("cases") or []:
                if c.get("status") in ("FAILED", "REGRESSION"):
                    failed.append({"build": row["name"], "class": c.get("className"), "name": c.get("name"),
                                   "status": c.get("status")})
    builds.append(row)
json.dump({"stash_status": [{k: v.get(k) for k in ("state", "key", "name", "url", "dateAdded")} for v in status],
           "builds": builds}, open(f"{out}/builds.json", "w"), indent=1)
json.dump(failed[:500], open(f"{out}/failed_tests.json", "w"), indent=1)

files, add, rem, cur = [], 0, 0, None
if os.path.exists(f"{out}/diff"):
    for ln in open(f"{out}/diff", errors="replace"):
        if ln.startswith("diff --git "):
            m = re.match(r"diff --git (?:a/|src://)(\S+)", ln)
            cur = {"file": m[1] if m else ln.strip(), "add": 0, "del": 0}; files.append(cur)
        elif cur and ln.startswith("+") and not ln.startswith("+++"):
            cur["add"] += 1; add += 1
        elif cur and ln.startswith("-") and not ln.startswith("---"):
            cur["del"] += 1; rem += 1
with open(f"{out}/diffstat.txt", "w") as f:
    for x in files:
        f.write(f"{x['add']:>6} {x['del']:>6} {x['file']}\n")
    f.write(f"{len(files)} files, +{add} -{rem}\n")

jira = [J(p) for p in sorted(glob.glob(f"{out}/jira/*.json"))]
errors = [ln.strip() for ln in open(f"{out}/errors.txt") if ln.strip()]
ts = lambda v: __import__("time").strftime("%Y-%m-%d %H:%M", __import__("time").gmtime(v / 1000)) if v else "-"
L = [f"# {repo}#{pid}: {pr.get('title')}", "",
     f"| Field | Value |", "|---|---|",
     f"| State | {pr.get('state')} |",
     f"| Author | {(pr.get('author') or {}).get('user', {}).get('name')} |",
     f"| Branch | {pr['fromRef'].get('displayId')} -> {pr['toRef'].get('displayId')} |",
     f"| Head | {pr['fromRef'].get('latestCommit', '')[:12]} |",
     f"| Created / updated / closed (UTC) | {ts(pr.get('createdDate'))} / {ts(pr.get('updatedDate'))} / {ts(pr.get('closedDate'))} |",
     f"| Approvals | {len(appr['approved'])}: {', '.join(appr['approved']) or '-'} |",
     f"| Needs work / pending | {', '.join(appr['needs_work']) or '-'} / {', '.join(appr['pending']) or '-'} |",
     f"| Diff | {len(files)} files, +{add} -{rem} |",
     f"| Comments | {len(uniq)} ({sum(1 for c in uniq if c['severity'] == 'BLOCKER')} tasks) |",
     f"| Worktree | {out + '/worktree' if os.path.isdir(out + '/worktree') else '-'} |",
     "", "## Builds", ""]
L += [f"- Stash {v.get('state')}: {v.get('name') or v.get('key')}" for v in status] or ["- no build status"]
for b in builds:
    t = b["tests"] or {}
    L.append(f"- Jenkins {b['name']}: {b['result'] or ('BUILDING' if b['building'] else '-')}, "
             f"tests pass={t.get('passCount', '-')} fail={t.get('failCount', '-')} skip={t.get('skipCount', '-')}")
if failed:
    L += ["", f"## Failed tests ({len(failed)})", ""] + [f"- {f['class']}.{f['name']}" for f in failed[:20]]
L += ["", "## Jira", ""]
L += [f"- {j['key']}: {j['fields'].get('summary')} [{j['fields'].get('status')}] {j['url']}" for j in jira] or ["- no ticket key"]
L += ["", "## Largest file changes", ""]
L += [f"- {x['file']} +{x['add']} -{x['del']}" for x in sorted(files, key=lambda x: -(x['add'] + x['del']))[:15]] or ["- none"]
L += ["", "## Bundle errors", ""] + ([f"- {e}" for e in errors] or ["- none"])
open(f"{out}/summary.md", "w").write("\n".join(L) + "\n")
PY

# 8. Make sure no token value is in the bundle (the check reads the values from the environment only).
python3 - "$out" <<'PY' || { err "token check: a token value is in the bundle; bundle removed"; rm -rf "$out"/raw "$out"/jira "$out"/*.json "$out"/diff "$out"/summary.md; exit 1; }
import os, sys
vals = [os.environ.get(k) for k in ("STASH_ACCESS_TOKEN", "JENKINS_API_TOKEN", "JIRA_ACCESS_TOKEN", "JIRA_API_TOKEN")]
vals = [v.encode() for v in vals if v and len(v) >= 8]
for d, dirs, files in os.walk(sys.argv[1]):
    dirs[:] = [x for x in dirs if x != "worktree"]
    for f in files:
        data = open(os.path.join(d, f), "rb").read()
        if any(v in data for v in vals):
            sys.exit(1)
PY
rm -rf "$out/raw"
if [ -s "$out/errors.txt" ]; then echo "PARTIAL $out/summary.md"; exit 3; fi
echo "OK $out/summary.md"
