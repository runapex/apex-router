import json
import os
import stat

import pytest

from apex_router import login_check as lc

SECRET = "SECRETTOKEN123"


def _fake(dirp, name, body):
    p = dirp / name
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    b = tmp_path / "bin"
    b.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(b) + os.pathsep + "/usr/bin:/bin")
    for v in ("STASH_ACCESS_TOKEN", "JENKINS_API_TOKEN", "JIRA_ACCESS_TOKEN", "JIRA_API_TOKEN",
              "CONF_ACCESS_TOKEN", "CONFLUENCE_ACCESS_TOKEN", "JENKINS_USER", "APEX_HOSTS_FILE", "APEX_JENKINS_USER"):
        monkeypatch.delenv(v, raising=False)
    for k, h in HOSTS.items():
        monkeypatch.setenv(f"APEX_{k.upper()}_URL", "https://" + h)
    return b, home


HOSTS = {"stash": "stash.example.invalid", "jenkins": "jenkins.example.invalid", "jira": "jira.example.invalid",
         "confluence": "confluence.example.invalid"}


def _all_good(b, code="200"):
    _fake(b, "az", "exit 0")
    _fake(b, "tsh", "echo '> Profile URL: x'; exit 0")
    _fake(b, "curl", f"cat >/dev/null; printf {code}")


def _tokens(monkeypatch):
    for v in ("STASH_ACCESS_TOKEN", "JENKINS_API_TOKEN", "JIRA_ACCESS_TOKEN", "CONF_ACCESS_TOKEN"):
        monkeypatch.setenv(v, SECRET)


def test_all_ok_exit0(env, monkeypatch, capsys):
    b, _ = env
    _all_good(b)
    _tokens(monkeypatch)
    assert lc.main([]) == 0
    out = capsys.readouterr()
    assert out.out.count(" ok") == 6 and out.err == ""


def test_states_and_request_line(env, monkeypatch, capsys):
    b, _ = env
    _fake(b, "az", "echo \"ERROR: Please run 'az login' to setup account.\" >&2; exit 1")
    _fake(b, "tsh", "echo 'ERROR: Not logged in' >&2; exit 1")
    _fake(b, "curl", "cat >/dev/null; printf 401")
    monkeypatch.setenv("STASH_ACCESS_TOKEN", SECRET)
    monkeypatch.setenv("JIRA_ACCESS_TOKEN", SECRET)
    assert lc.main(["--json"]) == 1
    cap = capsys.readouterr()
    st = {r["system"]: r["state"] for r in json.loads(cap.out)["systems"]}
    assert st == {"az": "missing", "tsh": "missing", "stash": "expired", "jenkins": "missing",
                  "jira": "expired", "confluence": "missing"}
    assert cap.err.startswith("LOGIN NEEDED:") and cap.err.count("\n") == 1
    assert "az login" in cap.err


def test_unreachable_and_expired_cli(env, monkeypatch):
    b, _ = env
    _fake(b, "az", "echo 'token has expired' >&2; exit 1")
    _fake(b, "curl", "cat >/dev/null; printf 000; exit 28")
    monkeypatch.setenv("JIRA_ACCESS_TOKEN", SECRET)
    assert lc.probe("az")["state"] == "expired"
    assert lc.probe("jira")["state"] == "unreachable"
    assert lc.probe("tsh")["state"] == "unreachable"  # tsh not in PATH


def test_only_and_unknown(env, monkeypatch, capsys):
    b, _ = env
    _all_good(b)
    assert lc.main(["--only", "az"]) == 0
    assert capsys.readouterr().out.count("\n") == 1
    assert lc.main(["--only", "nope"]) == 2


def test_timeout(env, monkeypatch):
    b, _ = env
    _fake(b, "az", "sleep 5")
    monkeypatch.setattr(lc, "TIMEOUT_S", 1)
    assert lc.probe("az")["state"] == "unreachable"


def test_no_secret_printed_and_not_in_argv(env, monkeypatch, capsys, tmp_path):
    b, home = env
    log = tmp_path / "argv.txt"
    _fake(b, "az", "exit 0")
    _fake(b, "tsh", "exit 0")
    _fake(b, "curl", f'echo "$@" >> {log}; cat >> {tmp_path}/stdin.txt; printf 401')
    (home / ".bash_profile").write_text(f'export JIRA_ACCESS_TOKEN="{SECRET}"\nexport STASH_ACCESS_TOKEN="{SECRET}"\n')
    monkeypatch.setenv("JENKINS_API_TOKEN", SECRET)
    monkeypatch.setenv("CONF_ACCESS_TOKEN", SECRET)
    lc.main([])
    lc.main(["--json"])
    cap = capsys.readouterr()
    assert SECRET not in cap.out and SECRET not in cap.err
    assert SECRET not in log.read_text()
    assert SECRET in (tmp_path / "stdin.txt").read_text()  # the token reached curl by stdin only


def test_profile_token_read_without_shell(env):
    _, home = env
    (home / ".bash_profile").write_text('export CONF_ACCESS_TOKEN="$(evil)"\nexport JIRA_ACCESS_TOKEN="abc"\n')
    assert lc._token(("CONF_ACCESS_TOKEN",)) == ""
    assert lc._token(("JIRA_ACCESS_TOKEN",)) == "abc"


def test_curl_has_q_first_and_explicit_get(env, monkeypatch, tmp_path):
    b, _ = env
    log = tmp_path / "argv.txt"
    _fake(b, "curl", f'echo "$@" >> {log}; cat >/dev/null; printf 200')
    monkeypatch.setenv("JIRA_ACCESS_TOKEN", SECRET)
    assert lc.probe("jira")["state"] == "ok"
    args = log.read_text().split()
    assert args[0] == "-q"
    assert args[args.index("-X") + 1] == "GET"


def test_az_validates_credential_without_printing_token(env, tmp_path):
    b, _ = env
    log = tmp_path / "az.txt"
    _fake(b, "az", f'echo "$@" >> {log}\n'
                   'case "$1 $2" in\n'
                   '"account show") exit 0;;\n'
                   '"account get-access-token") echo "AADSTS70043: token has expired" >&2; exit 1;;\n'
                   'esac')
    assert lc.probe("az")["state"] == "expired"
    args = log.read_text().split()
    assert args[:2] == ["account", "get-access-token"]
    assert args[args.index("--resource") + 1] == "https://cognitiveservices.azure.com"
    assert args[args.index("--query") + 1] == "expiresOn"
    assert args[args.index("-o") + 1] == "tsv"


def test_az_ok_when_token_call_works(env):
    b, _ = env
    _fake(b, "az", 'case "$1 $2" in "account get-access-token") echo 2027-01-01; exit 0;; esac; exit 1')
    assert lc.probe("az")["state"] == "ok"


def test_env_alias_beats_profile_of_earlier_name(env, monkeypatch):
    _, home = env
    (home / ".bash_profile").write_text('export JIRA_ACCESS_TOKEN="fromprofile"\n')
    monkeypatch.setenv("JIRA_API_TOKEN", "fromenv")
    assert lc._token(("JIRA_ACCESS_TOKEN", "JIRA_API_TOKEN")) == "fromenv"
    monkeypatch.delenv("JIRA_API_TOKEN")
    assert lc._token(("JIRA_ACCESS_TOKEN", "JIRA_API_TOKEN")) == "fromprofile"


def test_heredoc_export_lines_are_skipped(env):
    _, home = env
    (home / ".bash_profile").write_text(
        'export JIRA_ACCESS_TOKEN="real"\n'
        "cat <<'EOF'\n"
        'export JIRA_ACCESS_TOKEN="inheredoc"\n'
        "EOF\n"
        "cat <<-END > /dev/null\n"
        '\texport CONF_ACCESS_TOKEN="inheredoc2"\n'
        "\tEND\n"
        'export STASH_ACCESS_TOKEN="after"\n')
    assert lc._profile_value("JIRA_ACCESS_TOKEN") == "real"
    assert lc._profile_value("CONF_ACCESS_TOKEN") == ""
    assert lc._profile_value("STASH_ACCESS_TOKEN") == "after"


def test_heredoc_in_comment_or_quotes_and_two_heredocs_on_one_line(env):
    """xval nny3 P2: a heredoc in a comment or in quotes opens nothing; two heredocs on one line skip both bodies."""
    _, home = env
    (home / ".bash_profile").write_text(
        "# example: cat <<EOF\n"
        'export JIRA_ACCESS_TOKEN="real"\n'
        "echo 'cat <<X' \"<<Y\"\n"
        'export CONF_ACCESS_TOKEN="real2"\n'
        "cat <<FIRST <<'SECOND' # two bodies\n"
        'export STASH_ACCESS_TOKEN="inbody1"\n'
        "FIRST\n"
        'export STASH_ACCESS_TOKEN="inbody2"\n'
        "SECOND\n"
        'export JENKINS_API_TOKEN="after"\n')
    assert lc._profile_value("JIRA_ACCESS_TOKEN") == "real"
    assert lc._profile_value("CONF_ACCESS_TOKEN") == "real2"
    assert lc._profile_value("STASH_ACCESS_TOKEN") == ""
    assert lc._profile_value("JENKINS_API_TOKEN") == "after"


def test_double_quote_escapes_decoded_like_bash(env):
    _, home = env
    (home / ".bash_profile").write_text(
        'export A_TOK="a\\\\b\\"c\\$d\\`e\\xf"\n'
        'export B_TOK="has$var"\n'
        'export C_TOK="has`cmd`"\n')
    assert lc._profile_value("A_TOK") == 'a\\b"c$d`e\\xf'
    assert lc._profile_value("B_TOK") == ""
    assert lc._profile_value("C_TOK") == ""


def test_urls_come_from_host_config(env, monkeypatch, tmp_path):
    b, _ = env
    log = tmp_path / "argv.txt"
    _fake(b, "curl", f'echo "$@" >> {log}; cat >/dev/null; printf 200')
    _tokens(monkeypatch)
    for s in ("stash", "jenkins", "jira", "confluence"):
        assert lc.probe(s)["state"] == "ok"
    urls = [ln.split()[-1] for ln in log.read_text().splitlines()]
    assert urls == ["https://stash.example.invalid/rest/api/1.0/projects?limit=1",
                    "https://jenkins.example.invalid/me/api/json?tree=id",
                    "https://jira.example.invalid/rest/api/2/myself",
                    "https://confluence.example.invalid/rest/api/user/current"]


def test_host_not_configured_sends_no_request(env, monkeypatch, tmp_path):
    b, home = env
    log = tmp_path / "argv.txt"
    _fake(b, "curl", f'echo "$@" >> {log}; cat >/dev/null; printf 200')
    _tokens(monkeypatch)
    for k in HOSTS:
        monkeypatch.delenv(f"APEX_{k.upper()}_URL")
    r = lc.probe("jira")
    assert r["state"] == "missing" and r["command"].startswith("host not configured: set jira")
    assert not log.exists()
    # The hosts file below HOME is read when the env is not set; a bad file gives no host.
    (home / ".apex-router").mkdir()
    (home / ".apex-router" / "hosts.json").write_text(json.dumps({"jira": "jira.example.invalid", "stash": "x/y"}))
    assert lc.probe("jira")["state"] == "ok"
    assert lc.probe("stash")["command"].startswith("host not configured")
    (home / ".apex-router" / "hosts.json").write_text("{bad")
    assert lc.probe("jira")["state"] == "missing"


def test_jenkins_user_from_host_config(env, monkeypatch, tmp_path):
    b, home = env
    _fake(b, "curl", f'cat >> {tmp_path}/stdin.txt; printf 200')
    monkeypatch.setenv("JENKINS_API_TOKEN", SECRET)
    (home / ".apex-router").mkdir()
    (home / ".apex-router" / "hosts.json").write_text(json.dumps({"jenkins_user": "u@example.invalid"}))
    assert lc.probe("jenkins")["state"] == "ok"
    import base64
    assert base64.b64encode(f"u@example.invalid:{SECRET}".encode()).decode() in (tmp_path / "stdin.txt").read_text()
