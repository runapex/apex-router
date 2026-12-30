#!/usr/bin/env bash
# devbox-suite.sh: start ultron suites on a dev box, wait with a bounded check loop, write a pass/fail table.
# Use:  devbox-suite.sh --box HOST --testbed NAME --cfg CFG.yml --suites s1,s2 [--out DIR]
#                       [--timeout S] [--interval S] [--check-timeout S] [--box-env FILE] [--bundle VER] [--dry-run]
#       --box-env FILE: a script on the box; only its `export NAME=...` lines are loaded before the launch (creds,
#       PATH, the schema gem path). --bundle VER: launch with `bundle _VER_ exec ruby` (the box framework Gemfile).
# Exit: 0 all suites pass, remote rc 0 and the JUnit file is newer than the run start (box clock);
#       1 a suite fails, is a gap or is inconclusive (also: the JUnit file is old or missing), or the remote rc is
#       not 0; 2 usage; 4 preflight failed;
#       5 launch failed; 6 timeout (the remote run continues; see remote_log in results.json); 7 too many failed checks.
# Reuses (not copies): ultron-regression-repro/scripts/run_ultron_suites.sh (--dry-run gives the remote command),
# classify_results.py (outcome for each suite) and avenger-ssh-troubleshooting/scripts/pce_ssh.sh (ssh).
# Every ssh call has a time limit (--check-timeout). --dry-run prints the plan and calls no box.
# Env: APEX_SKILLS_DIR (default ~/.claude/skills), ULTRON_RUNNER, ULTRON_CLASSIFY, PCE_SSH (paths of the reused
#      scripts), DEVBOX_SUITE_ROOT (default $TMPDIR/devbox-suites).
set -u -o pipefail
umask 077

usage() { sed -n 2,4p "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
SKILLS="${APEX_SKILLS_DIR:-$HOME/.claude/skills}"
RUNNER="${ULTRON_RUNNER:-$SKILLS/ultron-regression-repro/scripts/run_ultron_suites.sh}"
CLASSIFY="${ULTRON_CLASSIFY:-$SKILLS/ultron-regression-repro/scripts/classify_results.py}"
PCE_SSH="${PCE_SSH:-$SKILLS/avenger-ssh-troubleshooting/scripts/pce_ssh.sh}"
box="" testbed="" cfg="" suites="" out="" dry=0 box_env="" bundle_ver=""
total=1800 interval=30 check_s=120 max_bad=3

while [ $# -gt 0 ]; do
	case "$1" in
		--box) box="${2:-}"; shift 2 || usage ;;
		--testbed) testbed="${2:-}"; shift 2 || usage ;;
		--cfg) cfg="${2:-}"; shift 2 || usage ;;
		--suites) suites="${2:-}"; shift 2 || usage ;;
		--out) out="${2:-}"; shift 2 || usage ;;
		--timeout) total="${2:-}"; shift 2 || usage ;;
		--interval) interval="${2:-}"; shift 2 || usage ;;
		--check-timeout) check_s="${2:-}"; shift 2 || usage ;;
		--box-env) case "${2:-}" in ""|-*) echo "devbox-suite: --box-env needs a file" >&2; exit 2 ;; esac; box_env="$2"; shift 2 ;;
		--bundle) case "${2:-}" in ""|-*) echo "devbox-suite: --bundle needs a version" >&2; exit 2 ;; esac; bundle_ver="$2"; shift 2 ;;
		--dry-run) dry=1; shift ;;
		-h|--help) usage ;;
		*) echo "devbox-suite: unknown argument $1" >&2; exit 2 ;;
	esac
done
[[ "$box" =~ ^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$ ]] || { echo "devbox-suite: bad or missing --box" >&2; exit 2; }
[[ "$testbed" =~ ^[A-Za-z0-9._-]{1,64}$ ]] || { echo "devbox-suite: bad or missing --testbed" >&2; exit 2; }
[[ "$cfg" =~ ^[A-Za-z0-9._/-]{1,128}$ ]] || { echo "devbox-suite: bad or missing --cfg" >&2; exit 2; }
[[ "$suites" =~ ^[A-Za-z0-9_.-]+(,[A-Za-z0-9_.-]+)*$ ]] || { echo "devbox-suite: bad or missing --suites" >&2; exit 2; }
[ -z "$box_env" ] || [[ "$box_env" =~ ^[A-Za-z0-9._/~-]{1,128}$ ]] || { echo "devbox-suite: bad --box-env" >&2; exit 2; }
[ -z "$bundle_ver" ] || [[ "$bundle_ver" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){1,2}$ ]] || { echo "devbox-suite: bad --bundle" >&2; exit 2; }
for v in total interval check_s; do
	[[ "${!v}" =~ ^[0-9]{1,5}$ ]] && [ "${!v}" -ge 1 ] || { echo "devbox-suite: bad number for $v" >&2; exit 2; }
done
[ -r "$RUNNER" ] || { echo "devbox-suite: run_ultron_suites.sh not found: $RUNNER" >&2; exit 2; }
[ -r "$CLASSIFY" ] || { echo "devbox-suite: classify_results.py not found: $CLASSIFY" >&2; exit 2; }

bound() {
	local s=$1; shift
	if command -v timeout >/dev/null 2>&1; then timeout -k 5 "$s" "$@"
	elif command -v gtimeout >/dev/null 2>&1; then gtimeout -k 5 "$s" "$@"
	else perl -e 'alarm shift; exec @ARGV or exit 127' "$s" "$@"; fi
}

# The remote command comes from the runner's own --dry-run (last line). The runner calls no box in that mode.
remote_cmd=$(bash "$RUNNER" --box "$box" --testbed "$testbed" --cfg "$cfg" --suites "$suites" --dry-run </dev/null | tail -n 1) \
	|| { echo "devbox-suite: runner --dry-run failed" >&2; exit 2; }
ultron_dir=$(printf '%s' "$remote_cmd" | sed -n 's/^cd \([^ ]*\) && .*/\1/p')
[ -n "$ultron_dir" ] || { echo "devbox-suite: cannot read the ultron folder from the runner command" >&2; exit 2; }
# The skill runner gives a plain `ruby FrameWorkStart.rb`; the box framework needs its bundle and env (devtest22
# 2026-12-30: plain ruby failed with "cannot load such file -- log4r").
if [ -n "$bundle_ver" ]; then
	remote_cmd=${remote_cmd/ && ruby FrameWorkStart.rb/ \&\& bundle _${bundle_ver}_ exec ruby FrameWorkStart.rb}
	case "$remote_cmd" in *"bundle _${bundle_ver}_ exec ruby FrameWorkStart.rb"*) ;; *) echo "devbox-suite: cannot add --bundle to the runner command" >&2; exit 2 ;; esac
fi
if [ -n "$box_env" ]; then
	# export lines only: the file can also run a suite (run_regression.sh does), so it is never sourced whole
	# Only whole `export NAME=VALUE` lines: a value with ; | & ` $( or text after it is dropped (xval dpwg P2).
	# A missing file or no export line stops the launch (exit 97 on the box -> remote rc not 0).
	remote_cmd='e=$(grep -E '"'"'^export [A-Za-z_][A-Za-z0-9_]*=("[^"`;|&]*"|[^ "`;|&()]*)[[:space:]]*$'"'"' '"$box_env"' | grep -vF '"'"'$('"'"') && [ -n "$e" ] || { echo "devbox-suite: no export lines in '"$box_env"'"; exit 97; }; eval "$e" && '"$remote_cmd"
fi

# Remote commands. Tagged lines: expect (pce_ssh) adds its own lines and CR characters to the output.
pre_cmd='echo "===BOX_NOW=$(date +%s)==="'
fetch_cmd='m=$(stat -c %Y '"$ultron_dir"'/Jenkins-CI.xml) && echo "===JUNIT_MTIME=$m===" && cat '"$ultron_dir"'/Jenkins-CI.xml'

if [ "$dry" = 1 ]; then
	cat <<EOF
# devbox-suite plan (dry run: no box call)
1. preflight: $PCE_SSH $box -c '$pre_cmd'   (limit ${check_s}s; run start on the box clock)
2. launch:    $PCE_SSH $box --async -c '$remote_cmd'   (limit ${check_s}s)
3. wait:      $PCE_SSH $box --tail <remote log> 200, every ${interval}s, total ${total}s, each check ${check_s}s, stop after $max_bad failed checks in a row
4. fetch:     $PCE_SSH $box -c '$fetch_cmd'   (limit ${check_s}s)
5. classify:  python3 $CLASSIFY --junit <out>/junit.xml --expected $suites
6. write:     <out>/results.md and <out>/results.json (PASS needs remote rc 0 and a JUnit file newer than step 1)
EOF
	exit 0
fi
[ -x "$PCE_SSH" ] || { echo "devbox-suite: pce_ssh.sh not executable: $PCE_SSH" >&2; exit 2; }

[ -n "$out" ] || out="${DEVBOX_SUITE_ROOT:-${TMPDIR:-/tmp}/devbox-suites}/$box-$testbed-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$out" || exit 2
out="$(cd "$out" && pwd)"
started=$(date +%s)
remote_log="" remote_rc="" checks=0 bad=0 state="" box_start="" junit_mtime=""

write_table() {  # write_table STATE ; uses junit.xml if present
	python3 - "$out" "$CLASSIFY" "$suites" "$1" "$box" "$testbed" "$remote_log" "${remote_rc:-}" "$checks" \
		"$(( $(date +%s) - started ))" "$box_start" "$junit_mtime" <<'PY'
import json, os, subprocess, sys
import xml.etree.ElementTree as ET
out, classify, suites, state, box, testbed, log, rc, checks, wall, box_start, mtime = sys.argv[1:13]
expected = suites.split(",")
junit = f"{out}/junit.xml"
counts = {}
outcome = {s: state for s in expected}
# A JUnit file from an earlier run must not give PASS (xval 1qij P2): it must be newer than the run start.
# An old or missing file gives the classifier's own outcome for no usable result: inconclusive.
fresh = box_start.isdigit() and mtime.isdigit() and len(mtime) < 20 and int(mtime) > int(box_start)
if state == "done" and not fresh:
    outcome = {s: "inconclusive" for s in expected}
elif state == "done":
    res = subprocess.run([sys.executable, classify, "--junit", junit, "--expected", suites],
                         capture_output=True, text=True, timeout=60)
    for ln in res.stdout.splitlines():
        name, _, o = ln.partition("\t")
        if name in outcome:
            outcome[name] = o
    try:
        for s in ET.parse(junit).getroot().iter("testsuite"):
            counts[s.get("name", "")] = {k: int(s.get(k, "0") or "0") for k in ("tests", "failures", "errors", "skipped")}
    except (OSError, ET.ParseError):
        pass
verdict = {"ok": "PASS", "regression": "FAIL"}
rows = [{"suite": s, "result": verdict.get(outcome[s], outcome[s].upper()), "outcome": outcome[s], **counts.get(s, {})}
        for s in expected]
res = {"box": box, "testbed": testbed, "state": state, "remote_log": log or None, "remote_rc": rc or None,
       "junit_fresh": fresh, "checks": int(checks), "wall_s": int(wall), "rows": rows,
       "pass": state == "done" and rc == "0" and fresh and all(r["result"] == "PASS" for r in rows)}
json.dump(res, open(f"{out}/results.json", "w"), indent=1)
L = [f"# Suites on {box} ({testbed})", "",
     f"State: {state}. Remote rc: {rc or '-'}. JUnit newer than start: {'yes' if fresh else 'no'}. Checks: {checks}. Wall: {wall}s.", "",
     "| Suite | Result | Tests | Failures | Errors | Skipped |", "|---|---|---|---|---|---|"]
for r in rows:
    L.append(f"| {r['suite']} | {r['result']} | {r.get('tests', '-')} | {r.get('failures', '-')} | {r.get('errors', '-')} | {r.get('skipped', '-')} |")
open(f"{out}/results.md", "w").write("\n".join(L) + "\n")
print("\n".join(L[4:]))
PY
}

# 1. Preflight. The box clock gives the run start for the JUnit age check (no clock skew to this host).
pre=$(bound "$check_s" "$PCE_SSH" "$box" -c "$pre_cmd" </dev/null 2>/dev/null | tr -d '\r') || pre=""
box_start=$(printf '%s\n' "$pre" | sed -n 's/^===BOX_NOW=\([0-9]\{9,11\}\)===$/\1/p' | head -n 1)
if ! printf '%s\n' "$pre" | grep -q '===DONE rc=0===' || [ -z "$box_start" ]; then
	echo "devbox-suite: preflight failed: $box is not reachable or not clean" >&2
	write_table preflight-failed >/dev/null; exit 4
fi
# 2. Launch (detached on the box).
launch=$(bound "$check_s" "$PCE_SSH" "$box" --async -c "$remote_cmd" </dev/null 2>&1) || true
remote_log=$(printf '%s\n' "$launch" | sed -n 's/.*--tail \(\/tmp\/pce_ssh_[0-9]*\.log\).*/\1/p' | head -n 1)
[ -n "$remote_log" ] || { echo "devbox-suite: launch failed (no remote log path)" >&2; write_table launch-failed >/dev/null; exit 5; }
echo "devbox-suite: started on $box, remote log $remote_log" >&2
# 3. Bounded check loop.
deadline=$(( started + total ))
while :; do
	now=$(date +%s)
	[ "$now" -lt "$deadline" ] || { state=timeout; break; }
	nap=$interval; [ $(( deadline - now )) -lt "$nap" ] && nap=$(( deadline - now ))
	sleep "$nap"
	checks=$((checks + 1))
	if tail_out=$(bound "$check_s" "$PCE_SSH" "$box" --tail "$remote_log" 200 </dev/null 2>/dev/null); then
		bad=0
		if printf '%s\n' "$tail_out" | grep -q '===DONE rc='; then
			remote_rc=$(printf '%s\n' "$tail_out" | sed -n 's/.*===DONE rc=\([0-9]*\)===.*/\1/p' | tail -n 1)
			state="done"; break
		fi
	else
		bad=$((bad + 1))
		echo "devbox-suite: check $checks failed ($bad in a row)" >&2
		[ "$bad" -lt "$max_bad" ] || { state=check-failed; break; }
	fi
done
if [ "$state" != "done" ]; then
	write_table "$state"
	[ "$state" = timeout ] && exit 6 || exit 7
fi
# 4. Fetch the age (box clock) and the text of the JUnit file. Keep only the lines after the mtime tag; drop DONE.
fetched=$(bound "$check_s" "$PCE_SSH" "$box" -c "$fetch_cmd" </dev/null 2>/dev/null | tr -d '\r') || true
junit_mtime=$(printf '%s\n' "$fetched" | sed -n 's/^===JUNIT_MTIME=\([0-9]\{1,11\}\)===$/\1/p' | head -n 1)
printf '%s\n' "$fetched" | awk 'f && !/===DONE rc=/ {print} /^===JUNIT_MTIME=[0-9]+===$/ {f=1}' > "$out/junit.xml" || true
# 5. Classify and write the table.
write_table "done"
python3 -c 'import json,sys;sys.exit(0 if json.load(open(sys.argv[1]))["pass"] else 1)' "$out/results.json"
rc=$?
echo "devbox-suite: $( [ $rc = 0 ] && echo PASS || echo FAIL ) $out/results.md" >&2
exit $rc
