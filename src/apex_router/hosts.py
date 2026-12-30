"""Owner host names from local configuration. The repo holds no employer host name.

File: ``~/.apex-router/hosts.json`` (git does not track it; ``APEX_HOSTS_FILE`` sets another path).
Example: ``docs/hosts.example.json``. An environment variable wins over the file:

  key             env                    value
  stash           APEX_STASH_URL         host name or https URL of the Stash server
  jira            APEX_JIRA_URL          host name or https URL of the Jira server
  confluence      APEX_CONFLUENCE_URL    host name or https URL of the Confluence server
  jenkins         APEX_JENKINS_URL       host name or https URL of the Jenkins server (login check)
  jenkins_suffix  APEX_JENKINS_SUFFIX    domain suffix with a leading dot: Jenkins URLs that may get credentials
  jenkins_user    APEX_JENKINS_USER      default Jenkins user when JENKINS_USER is not set

A missing, bad or empty value gives "" (not configured). The caller then does nothing. Never raises.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

KEYS = ("stash", "jira", "confluence", "jenkins", "jenkins_suffix", "jenkins_user")
ENV = {"stash": "APEX_STASH_URL", "jira": "APEX_JIRA_URL", "confluence": "APEX_CONFLUENCE_URL",
       "jenkins": "APEX_JENKINS_URL", "jenkins_suffix": "APEX_JENKINS_SUFFIX", "jenkins_user": "APEX_JENKINS_USER"}
_HOST_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)+$")
_USER_RE = re.compile(r"^[A-Za-z0-9._@+-]{1,128}$")


def hosts_file() -> Path:
    env = os.environ.get("APEX_HOSTS_FILE")
    return Path(env) if env else Path.home() / ".apex-router" / "hosts.json"


def _file_values() -> dict:
    try:
        data = json.loads(hosts_file().read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _norm(key: str, raw) -> str:
    if not isinstance(raw, str):
        return ""
    v = raw.strip()
    if key == "jenkins_user":
        return v if _USER_RE.match(v) else ""
    if key == "jenkins_suffix":
        v = v.lower()
        return v if v.startswith(".") and _HOST_RE.match(v[1:]) else ""
    v = v.lower()
    if v.startswith("https://"):
        v = v[len("https://"):]
    v = v.rstrip("/")
    return v if _HOST_RE.match(v) else ""


def get(key: str) -> str:
    """The value of one key: env first, then the file. "" when not configured or not valid."""
    if key not in ENV:
        return ""
    env = os.environ.get(ENV[key])
    if env is not None and env.strip():
        return _norm(key, env)
    return _norm(key, _file_values().get(key))


def base_url(key: str) -> str:
    """``https://<host>`` of a host key, or "" when not configured."""
    h = get(key)
    return f"https://{h}" if h and key not in ("jenkins_suffix", "jenkins_user") else ""


def not_configured(key: str) -> str:
    return f"host not configured: set {key} in ~/.apex-router/hosts.json or {ENV.get(key, '?')}"


def main(argv: list[str] | None = None) -> int:
    """``python -m apex_router.hosts <key>``: print the value (for shell scripts). Exit 1 when not configured."""
    import sys
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m apex_router.hosts <key>", file=sys.stderr)
        return 2
    v = get(args[0])
    if not v:
        print(not_configured(args[0]), file=sys.stderr)
        return 1
    print(v)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
