"""Read-only login check at task start.

``apex-router login-check [--json] [--only az,tsh,stash,jenkins,jira,confluence]``

One bounded probe per system, run in parallel. It never logs in, never refreshes and never writes a
credential. curl runs with -q (no ~/.curlrc) and an explicit GET. A token goes to curl through stdin (`-K -`), so it is not in argv. No token, cookie or password
is printed: the report holds the state and the human command only.
States: ok, expired, missing, unreachable. Exit 0 if all requested systems are ok, else 1.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from . import hosts

TIMEOUT_S = 15
SYSTEMS = ("az", "tsh", "stash", "jenkins", "jira", "confluence")
# (token env names, host key, path, human command). The host comes from ~/.apex-router/hosts.json (apex_router.hosts).
_HTTP = {
    "stash": (("STASH_ACCESS_TOKEN",), "stash", "/rest/api/1.0/projects?limit=1",
              "Make a new Stash personal access token and set STASH_ACCESS_TOKEN in ~/.bash_profile"),
    "jenkins": (("JENKINS_API_TOKEN",), "jenkins", "/me/api/json?tree=id",
                "Make a new Jenkins API token and set JENKINS_API_TOKEN in ~/.bash_profile"),
    "jira": (("JIRA_ACCESS_TOKEN", "JIRA_API_TOKEN"), "jira", "/rest/api/2/myself",
             "Make a new Jira personal access token and set JIRA_ACCESS_TOKEN in ~/.bash_profile"),
    "confluence": (("CONF_ACCESS_TOKEN", "CONFLUENCE_ACCESS_TOKEN"), "confluence", "/rest/api/user/current",
                   "Make a new Confluence personal access token and set CONF_ACCESS_TOKEN in ~/.bash_profile"),
}
_CMD = {"az": "az login", "tsh": "tsh login"}


_HEREDOC = re.compile(r"<<(-?)\s*(?:'([^']*)'|\"([^\"]*)\"|\\?([A-Za-z_][A-Za-z0-9_]*))")
_DQ_ESC = {"\\": "\\", '"': '"', "$": "$", "`": "`"}


def _dq_value(raw: str):
    """Decode the inside of a bash double-quoted string. None if it has an unescaped $ or backtick."""
    out, i = [], 0
    while i < len(raw):
        c = raw[i]
        if c == "\\" and i + 1 < len(raw):
            n = raw[i + 1]
            out.append(_DQ_ESC.get(n, "\\" + n))
            i += 2
            continue
        if c in "$`\"":
            return None
        out.append(c)
        i += 1
    return "".join(out)


def _profile_value(name: str) -> str:
    """Read `export NAME="value"` from ~/.bash_profile. No shell, no eval. Skips heredoc bodies."""
    try:
        with open(os.path.expanduser("~/.bash_profile"), encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return ""
    pat = re.compile(r'^export %s="((?:[^"\\]|\\.)*)"\s*$' % re.escape(name))
    value, ends = "", []   # open heredocs of earlier lines, in order: (terminator, strip tabs)
    for line in lines:
        if ends:
            end, strip = ends[0]
            if (line.lstrip("\t") if strip else line) == end:
                ends.pop(0)
            continue
        m = pat.match(line)
        if m:
            v = _dq_value(m.group(1))
            if v is not None:
                value = v
        # Heredoc operators count only outside a comment and outside quotes (xval nny3 P2);
        # one line can open more than one heredoc: bash reads their bodies in order.
        code = _code_part(line)
        for h in _HEREDOC.finditer(code):
            ends.append((h.group(2) or h.group(3) or h.group(4), h.group(1) == "-"))
    return value


def _code_part(line: str) -> str:
    """The line with `<` in quotes or after a backslash masked and a trailing `# comment` removed (bash rules, simplified).
    Quoted heredoc terminators such as <<'EOF' keep their text."""
    out, quote, prev, i = [], "", " ", 0
    while i < len(line):
        c = line[i]
        if c == "\\" and quote != "'" and i + 1 < len(line):
            nxt = line[i + 1]
            out += [c, " " if nxt in "<#" else nxt]
            prev, i = nxt, i + 2
            continue
        if quote:
            if c == quote:
                quote = ""
            out.append(" " if c == "<" else c)
        elif c in "'\"":
            quote = c
            out.append(c)
        elif c == "#" and prev in " \t;&|(":
            break
        else:
            out.append(c)
        prev, i = c, i + 1
    return "".join(out)


def _token(names) -> str:
    for n in names:  # all environment names first, then the profile
        if os.environ.get(n):
            return os.environ[n]
    for n in names:
        v = _profile_value(n)
        if v:
            return v
    return ""


def _run(argv, stdin_text=None):
    """Return (rc, text) or (None, reason) on timeout or missing program."""
    try:
        p = subprocess.run(argv, input=stdin_text, capture_output=True, text=True, timeout=TIMEOUT_S,
                           stdin=None if stdin_text is not None else subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except OSError:
        return None, "no-program"
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _probe_cli(system: str) -> str:
    # az: get-access-token checks the credential; --query keeps the token out of the output
    argv = (["az", "account", "get-access-token", "--resource", "https://cognitiveservices.azure.com",
             "--query", "expiresOn", "-o", "tsv"] if system == "az" else ["tsh", "status"])
    rc, text = _run(argv)
    if rc is None:
        return "unreachable"
    low = text.lower()
    if "expired" in low:
        return "expired"
    if rc == 0:
        return "ok"
    if "not logged in" in low or "az login" in low or "please run" in low or "no active profile" in low:
        return "missing"
    return "unreachable"


def _probe_http(system: str) -> str:
    names, key, path, _ = _HTTP[system]
    tok = _token(names)
    if not tok:
        return "missing"
    base = hosts.base_url(key)
    if not base:
        return "missing"   # host not configured: no request
    url = base + path
    if system == "jenkins":
        user = os.environ.get("JENKINS_USER") or _profile_value("JENKINS_USER") or hosts.get("jenkins_user")
        hdr = "Basic " + base64.b64encode(f"{user}:{tok}".encode()).decode()
    else:
        hdr = "Bearer " + tok
    cfg = 'header = "Authorization: %s"\n' % hdr.replace("\\", "\\\\").replace('"', '\\"')
    rc, text = _run(["curl", "-q", "-sS", "-X", "GET", "-o", "/dev/null", "-w", "%{http_code}", "--connect-timeout", "8",
                     "-m", str(TIMEOUT_S - 3), "-K", "-", url], stdin_text=cfg)
    code = text.strip()[-3:] if rc == 0 else ""
    if code[:1] == "2":
        return "ok"
    if code in ("401", "403"):
        return "expired"
    return "unreachable"


def probe(system: str) -> dict:
    try:
        state = _probe_cli(system) if system in _CMD else _probe_http(system)
    except Exception:  # a probe must never break the report
        state = "unreachable"
    cmd = "" if state == "ok" else (_CMD.get(system) or _HTTP[system][3])
    if state == "missing" and system in _HTTP and _token(_HTTP[system][0]) and not hosts.base_url(_HTTP[system][1]):
        cmd = hosts.not_configured(_HTTP[system][1])
    if state == "unreachable":
        cmd = "Check network or VPN, then run apex-router login-check --only " + system
    return {"system": system, "state": state, "command": cmd}


def run(systems) -> list:
    with ThreadPoolExecutor(max_workers=len(systems) or 1) as ex:
        return list(ex.map(probe, systems))


def request_line(rows) -> str:
    bad = [r for r in rows if r["state"] != "ok"]
    return "LOGIN NEEDED: " + "; ".join(f'{r["system"]} ({r["state"]}): {r["command"]}' for r in bad)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="apex-router login-check", description=__doc__.split("\n")[0])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--only", default="", help="comma list of: " + ",".join(SYSTEMS))
    a = ap.parse_args(argv)
    want = [s.strip() for s in a.only.split(",") if s.strip()] or list(SYSTEMS)
    unknown = [s for s in want if s not in SYSTEMS]
    if unknown:
        print("unknown system: " + ",".join(unknown), file=sys.stderr)
        return 2
    want = list(dict.fromkeys(want))
    rows = run(want)
    ok = all(r["state"] == "ok" for r in rows)
    if a.json:
        print(json.dumps({"ok": ok, "systems": rows}, indent=2))
    else:
        for r in rows:
            print(f'{r["system"]:<11}{r["state"]:<12}{r["command"]}'.rstrip())
    if not ok:
        print(request_line(rows), file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
