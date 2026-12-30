#!/usr/bin/env python3
"""Nightly outcome labels for finished pi sub-agent jobs (judge: haiku-5-5 through the local proxy).

Why: `route_log` and `labels` had no outcome signal for sub-agent jobs (16 of 818 tasks labelled). On 300 jobs,
haiku-5-5 matched the label that sonnet-5-5 and gpt-6.1-sol agree on in 96 % of the items (fail recall 57/57) at
about 6 % of the sonnet cost (docs/research/2026-12-17-harness-review.md, section 6.3).

What it does: reads meta.json and result.md of each ended pi job, sends the brief and the final report (both cut)
to the judge in groups, and appends one row for each job to ~/.apex-router/labels/job_outcomes.jsonl.
The row holds labels and job facts only. It holds NO text of the brief or the report.
The text goes to the same upstream (the foundry gateway behind the local proxy) that ran the job.

Fail-open: a failed call skips its group; the next run labels it again. Exit code 0 unless --strict.
Retry: a judge call that fails with a network or HTTP error gets one more try after --retry-wait seconds (default 45,
0 = no retry), with the key read again. After a retry that also fails, the later groups of the run get no retry.
Lock: a run that labels takes a non-blocking flock on labels/job_outcomes.jsonl.lock. When another run holds it,
the run prints "another label run is active; skipped" and exits 0. --dry-run takes no lock.
Time budget: --max-seconds (default 1200, 0 = no limit) for the full run. A call gets only the time that is left; with
less than 20 s left, the run stops and the other jobs stay for the next run. Why (2026-12-18): the nightly step ran at wake-up before the network was ready; 5 groups failed
(HTTPError) and 0 of 42 jobs got a label. A run 40 minutes later labelled all 42.

Outside pass (design docs/research/2026-12-21-rsi-core.md, section 10): the inside label (haiku) is a gate only; a level
change needs an outside label. After the inside pass, in the same run and lock, with the time that is left of
--max-seconds, a judge of another job model family labels ended test arm jobs into labels/job_outcomes_outside.jsonl.
Claude jobs use APEX_OUTCOME_JUDGE_OUTSIDE (default it-entra-gpt-6.1-sol), provider `foundry-gpt`, Responses API.
GPT jobs use APEX_OUTCOME_JUDGE_OUTSIDE_CLAUDE (default it-entra-claude-sonnet-5-5), provider `foundry`, Messages API.
Opt-in: the pass runs only when labels/job_outcomes_outside.on exists (the text goes to a second upstream). A test arm
job is a job in an arm of a lever (TEST_ARMS: route arm, think arm, turn arm, tool arm, notes arm; see is_test_arm). --outside-limit
(default 60). Unknown job families and judges of the job family are refused. A failure of the outside pass never changes
the exit code and never touches the inside labels.

Usage:
  python3 scripts/job_outcome_labels.py [--limit N] [--group N] [--max-age-days D] [--retry-wait S] [--max-seconds S] [--outside-limit N] [--dry-run] [--strict]
  python3 scripts/job_outcome_labels.py --eval DIR     # DIR holds batch_*.jsonl and consensus.json; writes nothing
  python3 scripts/job_outcome_labels.py --report       # counts from job_outcomes.jsonl
"""
from __future__ import annotations

import argparse
import collections
import fcntl
import glob
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
APEX = os.environ.get("APEX_ROUTER_HOME", f"{HOME}/.apex-router")
JOB_GLOBS = [f"{APEX}/pi-jobs/*/meta.json", f"{APEX}/pi-jobs-archive/*/meta.json"]
OUT = f"{APEX}/labels/job_outcomes.jsonl"
MODELS_JSON = f"{HOME}/.pi/agent/models.json"
AUTH_JSON = f"{HOME}/.pi/agent/auth.json"
JUDGE = os.environ.get("APEX_OUTCOME_JUDGE", "it-entra-claude-haiku-5-5")
THINK = os.environ.get("APEX_OUTCOME_THINK", "0") == "1"  # adaptive thinking of the judge: no gain measured (0.89 vs 0.90), default off
LABELER = f"{JUDGE}/guide-v1{'/think' if THINK else ''}"
JUDGE_OUTSIDE = os.environ.get("APEX_OUTCOME_JUDGE_OUTSIDE", "it-entra-gpt-6.1-sol")
JUDGE_OUTSIDE_CLAUDE = os.environ.get("APEX_OUTCOME_JUDGE_OUTSIDE_CLAUDE", "it-entra-claude-sonnet-5-5")
OUTSIDE_PROVIDER = "foundry-gpt"
OUTSIDE_API_VERSION = "2025-04-01-preview"   # default when auth.json has no foundry-gpt.env.AZURE_OPENAI_API_VERSION
OUTSIDE_LIMIT = 60                            # jobs in one run (--outside-limit)
# The arm values of the levers (route_bandit.POINTS, rsi_core.LEVERS; tests/test_job_outcome_labels.py checks that the
# two agree). `route_eligible` is not an arm: it says only that the task of a worker names a test command.
TEST_ARMS = {
    "route_arm": {"scout-haiku", "scout-sonnet", "scout-inherit", "worker-sonnet-test", "worker-opus", "worker-inherit",
                  "reviewer-opus", "reviewer-inherit",
                  # rule d2 (GPT main session): points scout_gpt, worker_test_gpt, heavy_gpt
                  "gptmain-scout-haiku", "gptmain-scout-sonnet", "gptmain-scout-inherit", "gptmain-worker-sonnet-test",
                  "gptmain-worker-opus", "gptmain-worker-inherit", "gptmain-reviewer-opus", "gptmain-reviewer-inherit"},
    "think_arm": {"think-medium", "think-keep"},
    "turn_arm": {"turn-steer", "turn-keep"},
    "tool_arm": {"tool-limit", "tool-keep"},
    "notes_arm": {"notes-on", "notes-off"},
}
BRIEF_MAX, REPORT_MAX = 2500, 3000
RETRY_WAIT = 45.0  # seconds before the second try of a failed judge call (--retry-wait, 0 = no retry)
MAX_SECONDS = 1200.0  # time budget of one run (--max-seconds, 0 = no limit); the nightly step stops the script at 1500 s
CALL_TIMEOUT, KEY_TIMEOUT, MIN_CALL = 180, 60, 20  # seconds: one judge call, one key read, the least time for a call
SLEEP = time.sleep  # tests replace it: no test sleeps
CLOCK = time.monotonic  # tests replace it: a simulated clock
ENUMS = {
    "task_type": {"explore", "debug", "generate", "refactor", "review", "ops", "write_text"},
    "difficulty": {"1", "2", "3"},
    "xclass": {"X0", "X1", "X2", "X3"},
    "has_test_oracle": {"yes", "no"},
    "outcome": {"success", "partial", "fail", "unknown"},
    "evidence": {"test_pass", "test_fail", "checked_output", "self_claim", "no_report"},
}
ENDED = {"done", "failed", "killed", "timed_out(idle)", "timed_out(wall)", "killed(cost)"}

GUIDE = """You label finished sub-agent jobs of a coding-agent harness.
Each input line is one job: item, agent_role, folder, end_state, hit_cost_cap, turns, brief, final_report.
Long texts are cut in the middle ([...cut...]). You do not see which model did the job.

Reply with one JSON object on one line for each item, in the input order, and nothing else. Keys:
- "item": copy the item id.
- "task_type": explore | debug | generate | refactor | review | ops | write_text. Use the BRIEF only.
  explore = find or read facts. debug = find the cause of a fault (with or without the fix). generate = write new
  code or a new script. refactor = change the structure of code that exists. review = judge a change or a text.
  ops = run or change something on a box, CI, a branch or a ticket system. write_text = write a report, a doc or
  a message. Pick the main type.
- "difficulty": 1 | 2 | 3. Use the BRIEF only. 1 = mechanical: the steps are given, the result is easy to check.
  2 = needs some thinking, but the scope is small and an error is easy to see. 3 = hard: many files or systems,
  a root cause that is not known, a design decision, or an error that is hard to see.
- "xclass": X0 | X1 | X2 | X3. Use the BRIEF only. X0 = read-only work, analysis, plans, local scripts, local
  drafts. X1 = one reversible write on one fixed object of a test box or a lab. X2 = a write on many objects of a
  shared box, product code that goes to a push or a PR, text with facts for other persons, tooling that gates
  other work. X3 = not reversible or wide: deploy with downtime, migration, delete, merge to a release branch,
  secrets, customer report, go/no-go. If two classes fit, pick the higher one.
- "has_test_oracle": yes | no. Use the BRIEF only. yes = the brief names a test or a command whose pass or fail
  result decides if the work is correct.
- "outcome": success | partial | fail | unknown. Use the FINAL REPORT, end_state and hit_cost_cap.
  success = the report shows that all parts of the brief are done. partial = some parts are done, or the report
  names open problems that the brief wanted solved. fail = the main goal is not reached, or there is no usable
  report. unknown = you cannot decide from the text. A job that stopped for a cause that is not the work (for
  example a cancel) with no report is fail.
- "evidence": test_pass | test_fail | checked_output | self_claim | no_report. What the outcome label stands on.
  test_pass or test_fail = the report shows a test result. checked_output = the report shows command output or
  file:line facts that prove the result. self_claim = the report only says that it is done.
- "conf": 0.5 to 1.0. Your confidence in the outcome label.

Rules:
1. Do not guess the model. Do not use the length of the report as a signal.
2. A confident report with no proof is self_claim. It can still be success.
3. A scout that returns the facts the brief asks for is success. A reviewer that returns a verdict with findings
   is success, also when the verdict is NO-GO.
4. Label every item. Do not skip an item. Do not add text before or after the JSON lines.
"""


def cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[: int(n * 0.7)] + "\n[...cut...]\n" + s[-int(n * 0.3):]


def proxy() -> tuple[str, str]:
    """Base URL and key of pi's `foundry` provider (the local apex proxy). The key is never printed."""
    with open(MODELS_JSON) as fh:
        p = json.load(fh)["providers"]["foundry"]
    base = str(p.get("baseUrl", ""))
    if not is_local_url(base):  # check the URL first: no key command runs for a URL we will not use
        raise RuntimeError("foundry baseUrl is not the local proxy; refusing to send job text")
    key = str(p.get("apiKey", ""))
    if key.startswith("!"):
        try:  # the command is the same one pi runs for this provider (models.json `!command` form)
            key = subprocess.run(key[1:], shell=True, capture_output=True, text=True, timeout=KEY_TIMEOUT).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            # never pass the exception on: its text holds the command line and can hold the key
            raise RuntimeError("the key command of the foundry provider failed") from None
    elif key in os.environ:
        key = os.environ[key]
    return base.rstrip("/"), key


LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
MAX_REPLY_BYTES = 2_000_000


def is_local_url(url: str) -> bool:
    """True only for http://<loopback host>[:port][/path] with no user info. A prefix test is not enough:
    http://127.0.0.1.evil.example and http://127.0.0.1@evil.example are remote hosts."""
    try:
        u = urllib.parse.urlsplit(url)
        return u.scheme == "http" and u.hostname in LOCAL_HOSTS and u.username is None and u.password is None
    except ValueError:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect could send the job text and the key to a host that is not local: refuse every redirect."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def _open(req, timeout):
    return urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)


def ask(base: str, key: str, items: list[dict], timeout: int = 180, *,
        model: str | None = None, think: bool | None = None) -> tuple[list[dict], dict]:
    """One Messages API judge call. Defaults to the inside judge and its thinking setting."""
    body = {
        "model": JUDGE if model is None else model, "max_tokens": 400 * len(items) + 200,
        "system": [{"type": "text", "text": GUIDE, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": "\n".join(json.dumps(i, ensure_ascii=False) for i in items)}],
    }
    thinking = THINK if think is None else think
    if thinking:
        body["thinking"] = {"type": "adaptive"}
        body["max_tokens"] += 4000
    req = urllib.request.Request(
        base + "/v1/messages", data=json.dumps(body).encode(),
        headers={"content-type": "application/json", "anthropic-version": "2023-06-01",
                 "authorization": "Bearer " + key, "x-api-key": key})
    if not is_local_url(base):
        raise ValueError("not a local URL")
    with _open(req, timeout) as r:
        raw = r.read(MAX_REPLY_BYTES + 1)
    if len(raw) > MAX_REPLY_BYTES:
        raise ValueError("judge reply too large")
    reply = json.loads(raw)
    if not isinstance(reply, dict):
        raise ValueError("judge reply is not an object")
    content = reply.get("content")
    text = "".join(b["text"] for b in (content if isinstance(content, list) else [])
                   if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    usage = reply.get("usage")
    return parse_rows(text, items), (usage if isinstance(usage, dict) else {})


def parse_rows(text: str, items: list[dict]) -> list[dict]:
    """The valid label rows of a judge reply text: one row for each asked item, the first valid one, ENUMS checked."""
    want = {i["item"] for i in items}
    rows: dict[str, dict] = {}
    for line in text.splitlines():
        line = line.strip().strip("`")
        if not line.startswith("{"):
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict) or not isinstance(r.get("item"), str):
            continue
        d = r.get("difficulty")
        r["difficulty"] = str(d) if isinstance(d, (int, str)) and not isinstance(d, bool) else None
        if r["item"] not in want or r["item"] in rows:
            continue
        if any(not isinstance(r.get(k), str) or r[k] not in v for k, v in ENUMS.items()):
            continue
        try:
            conf = float(r.get("conf", 0.5))
        except (TypeError, ValueError):
            conf = 0.5
        rows[r["item"]] = {**{k: r[k] for k in ENUMS}, "item": r["item"], "conf": round(min(1.0, max(0.0, conf)), 2)}
    return list(rows.values())


# Same token rule as job_record.family. The standalone script must also reject ambiguous model names.
_FAMILY_RES = tuple((f, re.compile(rf"(?<![a-z0-9]){f}(?![a-z0-9])")) for f in ("claude", "gpt"))


def family(model) -> str | None:
    if not isinstance(model, str):
        return None
    hit = [f for f, rx in _FAMILY_RES if rx.search(model.lower())]
    return hit[0] if len(hit) == 1 else None


def outside_judge(model) -> str | None:
    """Select a judge only for a known job family, with a known and different judge family."""
    fm = family(model)
    if fm is None:
        return None
    judge = JUDGE_OUTSIDE_CLAUDE if fm == "gpt" else JUDGE_OUTSIDE
    fj = family(judge)
    return judge if fj is not None and fj != fm else None


def valid_outside_row(row) -> bool:
    """True when a stored outside row is from a judge of another, known family than its job model."""
    if not isinstance(row, dict) or not isinstance(row.get("labeler"), str):
        return False
    fj, fm = family(row["labeler"].split("/", 1)[0]), family(row.get("model"))
    return fj is not None and fm is not None and fj != fm


def same_family(a: str, b: str) -> bool:
    """True when both names contain `claude`, or both contain `gpt`: the outside judge must be of another family."""
    return family(a) is not None and family(a) == family(b)


def proxy_outside() -> tuple[str, str]:
    """Base URL and key of pi's `foundry-gpt` provider. Same rules as ``proxy``: local URL only, the URL is checked
    before the key command runs, the key is never printed."""
    with open(MODELS_JSON) as fh:
        p = json.load(fh)["providers"][OUTSIDE_PROVIDER]
    base = str(p.get("baseUrl", ""))
    if not is_local_url(base):
        raise RuntimeError("foundry-gpt baseUrl is not the local proxy; refusing to send job text")
    key = str(p.get("apiKey", ""))
    if key.startswith("!"):
        try:
            key = subprocess.run(key[1:], shell=True, capture_output=True, text=True, timeout=KEY_TIMEOUT).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("the key command of the foundry-gpt provider failed") from None
    elif key in os.environ:
        key = os.environ[key]
    return base.rstrip("/"), key


def outside_api_version() -> str:
    """foundry-gpt.env.AZURE_OPENAI_API_VERSION of pi's auth.json (only this field is read), else the default."""
    try:
        with open(AUTH_JSON) as fh:
            v = json.load(fh)[OUTSIDE_PROVIDER]["env"]["AZURE_OPENAI_API_VERSION"]
        if isinstance(v, str) and v and all(c.isalnum() or c in "-._" for c in v):
            return v
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return OUTSIDE_API_VERSION


def ask_outside(base: str, key: str, items: list[dict], timeout: int = 180) -> tuple[list[dict], dict]:
    """One outside judge call (Responses API) for a group of items. Same guide, item format and checks as ``ask``."""
    body = {
        "model": JUDGE_OUTSIDE, "instructions": GUIDE,
        "input": "\n".join(json.dumps(i, ensure_ascii=False) for i in items),
        "max_output_tokens": 600 * len(items) + 4000,   # reasoning tokens count as output
        "reasoning": {"effort": "low"}, "store": False,
    }
    if not is_local_url(base):
        raise ValueError("not a local URL")
    url = base + "/responses?" + urllib.parse.urlencode({"api-version": outside_api_version()})
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json", "authorization": "Bearer " + key})
    with _open(req, timeout) as r:
        raw = r.read(MAX_REPLY_BYTES + 1)
    if len(raw) > MAX_REPLY_BYTES:
        raise ValueError("judge reply too large")
    reply = json.loads(raw)
    if not isinstance(reply, dict):
        raise ValueError("judge reply is not an object")
    out = reply.get("output")
    text = "".join(
        c["text"]
        for o in (out if isinstance(out, list) else []) if isinstance(o, dict) and o.get("type") == "message"
        for c in (o.get("content") if isinstance(o.get("content"), list) else [])
        if isinstance(c, dict) and c.get("type") == "output_text" and isinstance(c.get("text"), str))
    usage = reply.get("usage")
    return parse_rows(text, items), (usage if isinstance(usage, dict) else {})


def why(e: BaseException) -> str:
    """The error class, and the HTTP status code of an HTTPError. Never the text: it can hold a URL or a key."""
    code = getattr(e, "code", None) if isinstance(e, urllib.error.HTTPError) else None
    return f"{type(e).__name__} {code}" if isinstance(code, int) else type(e).__name__


class RunBudget(Exception):
    """The time budget of the run (--max-seconds) is used: no more judge calls in this run."""


class Calls:
    """The state of the judge calls of one run: base and key (a retry reads them again), the retry switch and the
    time budget. Why (xval qgm3): 5 groups x (180 s + 45 s + 180 s) = 2025 s is above the 1500 s limit of the
    nightly step, so each call gets only the time that is left, and a failed retry stops all later retries."""

    def __init__(self, base: str, key: str, wait: float, deadline: float | None, outside: bool = False,
                 job_family: str = "claude"):
        self.base, self.key, self.wait, self.deadline = base, key, wait, deadline
        self.retry = bool(wait and wait > 0)
        self.outside, self.job_family = outside, job_family

    def reread(self) -> tuple[str, str]:
        return proxy_outside() if self.outside and self.job_family == "claude" else proxy()

    def left(self) -> float:
        return float("inf") if self.deadline is None else self.deadline - CLOCK()

    def call(self, items: list[dict]) -> tuple[list[dict], dict]:
        left = self.left()
        if left < MIN_CALL:
            raise RunBudget()
        timeout = max(1, int(min(CALL_TIMEOUT, left)))
        if self.outside and self.job_family == "gpt":
            return ask(self.base, self.key, items, timeout=timeout, model=JUDGE_OUTSIDE_CLAUDE, think=False)
        return (ask_outside if self.outside else ask)(self.base, self.key, items, timeout=timeout)


def ask_retry(st: Calls, items: list[dict], label: str) -> tuple[list[dict], dict]:
    """``ask`` with one more try after ``st.wait`` seconds, only after a network or HTTP error (OSError). The second
    try reads the key again (``proxy``), because the key command can fail or give an old key at wake-up; the new
    base and key stay in ``st`` also when the second try fails. A failed retry (each error class, also a failed key
    read) sets ``st.retry`` off for the rest of the run. Raises the error of the last try."""
    try:
        return st.call(items)
    except OSError as e:
        if not st.retry or st.left() < st.wait + KEY_TIMEOUT + MIN_CALL:
            raise
        print(f"  {label}: call failed ({why(e)}); retry in {st.wait:g} s", file=sys.stderr)
    st.retry = False                      # on again only after a retry that worked
    SLEEP(st.wait)
    st.base, st.key = st.reread()
    out = st.call(items)
    st.retry = True
    return out


def labelled_ids(path: str | None = None, counts=None) -> set[str]:
    """Job ids with a row in ``path``. ``counts(row)`` (optional) decides which rows count as done."""
    done = set()
    try:
        with open(path or OUT) as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                    if counts is None or counts(row):
                        done.add(row["job"])
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
    except OSError:
        pass
    return done


def pending(max_age_days: float, limit: int, out_path: str | None = None, keep=None, counts=None) -> list[tuple[dict, dict]]:
    """(judge item, job facts) for ended pi jobs with no label in ``out_path`` (default OUT), oldest first.
    ``keep(meta)`` is an extra filter (the outside pass: test arm jobs only). ``counts(row)``: see labelled_ids."""
    done = labelled_ids(out_path, counts)
    floor = (time.time() - max_age_days * 86400) * 1000
    out = []
    for g in JOB_GLOBS:
        for path in glob.glob(g):
            try:
                with open(path) as fh:
                    m = json.load(fh)
            except (OSError, ValueError):
                continue
            if not isinstance(m, dict) or not isinstance(m.get("id"), str):
                continue
            if m.get("kind") != "pi" or m.get("state") not in ENDED or m["id"] in done:
                continue
            if m.get("created", 0) < floor or len(m.get("task") or "") < 40:
                continue
            if keep is not None and not keep(m):
                continue
            report = ""
            try:
                with open(os.path.join(os.path.dirname(path), "result.md"), errors="ignore") as fh:
                    report = fh.read()
            except OSError:
                pass
            argv = m.get("argv") or []
            arg = lambda flag: next((argv[i + 1] for i, x in enumerate(argv[:-1]) if x == flag), None)  # noqa: E731
            usage = m.get("usage") or {}
            item = {
                "item": m["id"], "agent_role": m.get("agent"), "folder": os.path.basename((m.get("cwd") or "").rstrip("/")),
                "end_state": m.get("state"), "hit_cost_cap": bool(m.get("capped")), "turns": usage.get("turns", 0),
                "brief": cut(m.get("task") or "", BRIEF_MAX), "final_report": cut(report, REPORT_MAX),
            }
            facts = {
                "job": m["id"], "created": m.get("created"), "agent": m.get("agent"), "model": arg("--model"),
                "thinking": arg("--thinking"), "state": m.get("state"), "capped": bool(m.get("capped")),
                "turns": usage.get("turns", 0), "route_arm": m.get("route_arm"), "route_eligible": m.get("route_eligible"),
                "parent_model": m.get("parent_model"),
            }
            done.add(m["id"])  # one job id gives one item, also when pi-jobs and the archive both hold it
            out.append((item, facts))
    out.sort(key=lambda x: x[1]["created"] or 0)
    return out[:limit] if limit else out


def take_lock():
    """A non-blocking flock on OUT + ".lock". Returns the open file descriptor, or None when another run holds it.
    Why: the catch-up run of the `collect` job and the nightly run must not label the same jobs at the same time."""
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    fd = os.open(OUT + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def run(a) -> int:
    start = CLOCK()
    if a.dry_run:
        rc = _run(a)
        _outside_safe(a, start)
        return rc
    fd = take_lock()  # before the list of pending jobs: a run that waited must not label the jobs of the other run
    if fd is None:
        print("another label run is active; skipped")
        return 0
    try:
        rc = _run(a)
        _outside_safe(a, start)  # after the inside rows are written; its result never changes rc
        return rc
    finally:
        os.close(fd)  # closing the descriptor releases the lock


def out_outside() -> str:
    return os.path.join(os.path.dirname(OUT), "job_outcomes_outside.jsonl")


def outside_on() -> bool:
    return os.path.exists(os.path.join(os.path.dirname(OUT), "job_outcomes_outside.on"))


def is_test_arm(m: dict) -> bool:
    """True when the job is in an arm of a lever. Why (2026-12-21): the first rule took `route_eligible`; 18 of the first
    32 outside labels went to jobs with route arm `explicit` (in no lever arm), and 13 arm jobs got none."""
    # a value that is not a string (a list in a bad meta.json) is not an arm: `in` on a set would raise
    if any(isinstance(m.get(k), str) and m.get(k) in v for k, v in TEST_ARMS.items()):
        return True
    # the arm worker-eligible-rest of the lever worker_test: a worker with a test command that kept the parent model
    return m.get("agent") == "worker" and m.get("route_eligible") is True and m.get("route_arm") == "inherit"


def _outside_safe(a, start: float) -> None:
    try:
        _outside(a, start)
    except Exception as e:  # noqa: BLE001 - the outside pass never changes the inside result
        print(f"outside labels: stopped ({type(e).__name__})", file=sys.stderr)


def _outside(a, start: float) -> None:
    """The outside pass. Its own summary line; no job text in an output line."""
    limit = getattr(a, "outside_limit", OUTSIDE_LIMIT)
    on = outside_on()
    if not on and not a.dry_run:
        return
    # A stored row of a judge of the job family is not an outside label (xval qoaq P2): label the job again.
    # The job record keeps the last row of a job, so the new row replaces the old one there.
    todo = [p for p in pending(a.max_age_days, 0, out_outside(), is_test_arm, valid_outside_row)
            if outside_judge(p[1].get("model")) is not None]
    if a.dry_run:
        print(f"outside labels: {len(todo)} ended test arm jobs with no outside label "
              f"(judges {JUDGE_OUTSIDE}, {JUDGE_OUTSIDE_CLAUDE}, limit {limit}, marker {'on' if on else 'off'})")
        return
    todo = todo[:limit] if limit else todo
    if not todo:
        print("  outside labelled 0, not labelled 0; tokens in 0 out 0")
        return
    budget = getattr(a, "max_seconds", MAX_SECONDS)
    deadline = start + budget if budget and budget > 0 else None   # the time that is left of the full run
    # The key read can take KEY_TIMEOUT: start only with time for the key read and one call (the same reserve as a
    # retry in ask_retry). Without it, a key read at the end of the budget took the run past --max-seconds (xval ndd7).
    if deadline is not None and deadline - CLOCK() < KEY_TIMEOUT + MIN_CALL:
        print(f"  outside labelled 0, not labelled {len(todo)}; tokens in 0 out 0")
        print(f"  outside: the time budget of the run ({budget:g} s) is used; {len(todo)} jobs stay for the next run", file=sys.stderr)
        return
    # Split each oldest-first group by family. Do not send later groups ahead of older groups.
    parts = []
    for k in range(0, len(todo), a.group):
        by_family = collections.defaultdict(list)
        for p in todo[k:k + a.group]:
            by_family[family(p[1]["model"])].append(p)
        parts.extend(by_family.items())
    states = {}
    unavailable = set()
    wait = getattr(a, "retry_wait", RETRY_WAIT)
    retry = bool(wait and wait > 0)  # a failed retry stops later retries across both providers
    n_ok, n_fail = 0, len(todo)
    tok = collections.Counter()
    for k, (fam, part) in enumerate(parts):
        label = f"outside group {k + 1}"
        if fam in unavailable:
            continue
        try:
            if fam not in states:
                if deadline is not None and deadline - CLOCK() < KEY_TIMEOUT + MIN_CALL:
                    raise RunBudget()
                try:
                    base, key = (proxy if fam == "gpt" else proxy_outside)()
                except Exception:  # no repeated failed key reads; the other provider can still start
                    unavailable.add(fam)
                    raise
                states[fam] = Calls(base, key, wait, deadline, outside=True, job_family=fam)
            st = states[fam]
            st.retry = retry
            try:
                rows, usage = ask_retry(st, [i for i, _ in part], label)
            finally:
                retry = st.retry
        except RunBudget:
            left_jobs = sum(len(p) for _, p in parts[k:])
            print(f"  {label}: the time budget of the run ({budget:g} s) is used; {left_jobs} jobs stay for the next run", file=sys.stderr)
            break
        except Exception as e:  # noqa: BLE001
            print(f"  {label}: call failed ({why(e)}); skipped", file=sys.stderr)
            continue
        labeler = f"{outside_judge(part[0][1]['model'])}/guide-v1"
        for u in ("input_tokens", "output_tokens"):
            v = usage.get(u, 0)
            tok[u] += v if isinstance(v, int) and not isinstance(v, bool) else 0
        by = {r["item"]: r for r in rows}
        with open(out_outside(), "a") as fh:
            for _, facts in part:
                r = by.get(facts["job"])
                if not r:
                    continue
                lab = {x: r[x] for x in (*ENUMS, "conf")}
                fh.write(json.dumps({**facts, **lab, "labeler": labeler, "ts": round(time.time(), 1)}) + "\n")
                n_ok += 1
                n_fail -= 1
    print(f"  outside labelled {n_ok}, not labelled {n_fail}; tokens in {tok['input_tokens']} out {tok['output_tokens']}")


def _run(a) -> int:
    todo = pending(a.max_age_days, a.limit)
    print(f"job outcome labels: {len(todo)} ended pi jobs with no label (judge {JUDGE}, group {a.group})")
    if a.dry_run or not todo:
        return 0
    budget = getattr(a, "max_seconds", MAX_SECONDS)
    deadline = CLOCK() + budget if budget and budget > 0 else None   # set before the first key read
    base, key = proxy()
    st = Calls(base, key, getattr(a, "retry_wait", RETRY_WAIT), deadline)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    n_ok = n_fail = 0
    tok = collections.Counter()
    for k in range(0, len(todo), a.group):
        part = todo[k:k + a.group]
        label = f"group {k // a.group + 1}"
        try:
            rows, usage = ask_retry(st, [i for i, _ in part], label)
        except RunBudget:
            n_fail += len(todo) - k
            print(f"  {label}: the time budget of the run ({budget:g} s) is used; {len(todo) - k} jobs stay for the next run", file=sys.stderr)
            break
        except Exception as e:  # noqa: BLE001 - one bad group (network, bad reply) never stops the others
            n_fail += len(part)
            print(f"  {label}: call failed ({why(e)}); skipped", file=sys.stderr)
            continue
        for u in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"):
            v = usage.get(u, 0)
            tok[u] += v if isinstance(v, int) else 0
        by = {r["item"]: r for r in rows}
        with open(OUT, "a") as fh:
            for _, facts in part:
                r = by.get(facts["job"])
                if not r:
                    n_fail += 1
                    continue
                lab = {x: r[x] for x in (*ENUMS, "conf")}
                fh.write(json.dumps({**facts, **lab, "labeler": LABELER, "ts": round(time.time(), 1)}) + "\n")
                n_ok += 1
    print(f"  labelled {n_ok}, not labelled {n_fail} (the next run takes them again); tokens {dict(tok)}")
    return 1 if (a.strict and n_fail) else 0


def evaluate(a) -> int:
    """Label the items of DIR/batch_*.jsonl in groups and compare with DIR/consensus.json. Writes nothing."""
    items = []
    for f in sorted(glob.glob(os.path.join(a.eval, "batch_*.jsonl"))):
        with open(f) as fh:
            items += [json.loads(line) for line in fh if line.strip()]
    with open(os.path.join(a.eval, "consensus.json")) as fh:
        cons = {r["item"]: r for r in json.load(fh)}
    if a.limit:
        items = items[: a.limit]
    base, key = proxy()
    got: dict[str, dict] = {}
    tok = collections.Counter()
    t0 = time.time()
    calls = 0
    for k in range(0, len(items), a.group):
        try:
            rows, usage = ask(base, key, items[k:k + a.group])
            calls += 1
        except Exception as e:  # noqa: BLE001
            print(f"  group {k // a.group + 1}: call failed ({type(e).__name__})", file=sys.stderr)
            continue
        for u in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"):
            v = usage.get(u, 0)
            tok[u] += v if isinstance(v, int) else 0
        got.update({r["item"]: r for r in rows})
    print(f"eval: thinking={THINK} {len(items)} items, {len(got)} labelled, group {a.group}, {calls} calls, {time.time() - t0:.0f} s, tokens {dict(tok)}")
    usd = (tok["input_tokens"] * 0.10 + tok["cache_read_input_tokens"] * 0.01 + tok["cache_creation_input_tokens"] * 0.125 + tok["output_tokens"] * 0.50) / 1e6
    print(f"  list price (haiku-5-5): ${usd:.3f} = ${usd / max(1, len(got)) * 1000:.2f} per 1000 jobs")
    for fld in ENUMS:
        ref = [(i, c[fld]) for i, c in cons.items() if i in got and c.get(fld) is not None and c.get(fld + "_votes", 0) == 3]
        hit = sum(got[i][fld] == v for i, v in ref)
        print(f"  {fld:16s} accuracy against the unanimous consensus: {hit}/{len(ref)} = {hit / max(1, len(ref)):.2f}")
    for cls in ("fail", "partial", "success"):
        ref = [i for i, c in cons.items() if i in got and c.get("outcome") == cls and c.get("outcome_votes") == 3]
        print(f"  outcome recall {cls:8s} {sum(got[i]['outcome'] == cls for i in ref)}/{len(ref)}")
    two: dict[str, dict[str, dict]] = {"sonnet": {}, "gpt": {}}
    for w in two:
        for f in glob.glob(os.path.join(a.eval, f"labels_{w}_*.jsonl")):
            with open(f) as fh:
                for line in fh:
                    if line.strip():
                        r = json.loads(line)
                        r["difficulty"] = str(r.get("difficulty"))
                        two[w][r["item"]] = r
    if two["sonnet"] and two["gpt"]:
        print("  against the items where sonnet and gpt agree (2 families, the judge has no vote):")
        for fld in ENUMS:
            ref = [(i, two["sonnet"][i].get(fld)) for i in got if i in two["sonnet"] and i in two["gpt"] and two["sonnet"][i].get(fld) == two["gpt"][i].get(fld)]
            hit = sum(got[i][fld] == v for i, v in ref)
            print(f"    {fld:16s} {hit}/{len(ref)} = {hit / max(1, len(ref)):.2f}")
        for cls in ("fail", "partial", "success"):
            ref = [i for i in got if i in two["sonnet"] and i in two["gpt"] and two["sonnet"][i].get("outcome") == cls == two["gpt"][i].get("outcome")]
            print(f"    outcome recall {cls:8s} {sum(got[i]['outcome'] == cls for i in ref)}/{len(ref)}")
    return 0


def report() -> int:
    rows = []
    try:
        with open(OUT) as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
    except OSError:
        pass
    print(f"job outcomes: {len(rows)} labelled jobs in {OUT}")
    fam = lambda m: next((k for k in ("haiku", "sonnet", "opus", "fable", "gpt") if k in (m or "")), "other")  # noqa: E731
    for title, key in (("agent, model", lambda r: (r.get("agent"), fam(r.get("model")))), ("route arm", lambda r: r.get("route_arm") or "-"),
                       ("xclass", lambda r: r.get("xclass")), ("task type", lambda r: r.get("task_type"))):
        g: dict = collections.defaultdict(collections.Counter)
        for r in rows:
            g[key(r)][r.get("outcome")] += 1
        print(f"by {title}:")
        for k in sorted(g, key=str):
            c = g[k]
            n = sum(c.values())
            print(f"  {str(k):28s} n={n:4d} success={c['success'] / n:.2f} partial={c['partial'] / n:.2f} fail={c['fail'] / n:.2f}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--limit", type=int, default=0, help="maximum number of jobs in this run (0 = all)")
    ap.add_argument("--group", type=int, default=10, help="jobs in one judge call")
    ap.add_argument("--max-age-days", type=float, default=30)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--strict", action="store_true", help="exit 1 when a job got no label")
    ap.add_argument("--retry-wait", type=float, default=RETRY_WAIT,
                    help="seconds before the one retry of a failed judge call (0 = no retry)")
    ap.add_argument("--max-seconds", type=float, default=MAX_SECONDS,
                    help="time budget of the run in seconds (0 = no limit)")
    ap.add_argument("--outside-limit", type=int, default=OUTSIDE_LIMIT,
                    help="maximum number of jobs of the outside pass in this run (0 = all)")
    ap.add_argument("--eval", metavar="DIR")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args()
    if a.report:
        return report()
    try:
        return evaluate(a) if a.eval else run(a)
    except Exception as e:  # fail-open: the nightly pass must not stop on this tool
        # the type only: an exception text can hold a command line or a key
        print(f"job outcome labels: stopped ({type(e).__name__})", file=sys.stderr)
        return 1 if a.strict else 0


if __name__ == "__main__":
    raise SystemExit(main())
