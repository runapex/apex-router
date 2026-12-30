"""apex_router.hosts: owner host names from local config; env wins; a bad value is not configured."""
import json

import pytest

from apex_router import hosts


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    for name in hosts.ENV.values():
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "hosts.json"
    monkeypatch.setenv("APEX_HOSTS_FILE", str(path))
    return path


def test_missing_file_gives_not_configured(cfg):
    assert all(hosts.get(k) == "" for k in hosts.KEYS)
    assert hosts.base_url("stash") == ""
    assert hosts.not_configured("stash").startswith("host not configured: set stash")


def test_file_values_load_back_and_env_wins(cfg, monkeypatch):
    saved = {"stash": "stash.example.invalid", "jira": "https://jira.example.invalid/", "confluence": "wiki.example.invalid",
             "jenkins": "ci.example.invalid", "jenkins_suffix": ".example.invalid", "jenkins_user": "u@example.invalid"}
    cfg.write_text(json.dumps(saved))
    got = {k: hosts.get(k) for k in hosts.KEYS}
    assert got == {**saved, "jira": "jira.example.invalid"}
    assert hosts.base_url("stash") == "https://stash.example.invalid"
    assert hosts.base_url("jenkins_suffix") == "" and hosts.base_url("jenkins_user") == ""
    monkeypatch.setenv("APEX_STASH_URL", "https://other.example.invalid")
    assert hosts.get("stash") == "other.example.invalid"
    monkeypatch.setenv("APEX_STASH_URL", "  ")                  # empty env: the file value stays
    assert hosts.get("stash") == "stash.example.invalid"


@pytest.mark.parametrize("key,value", [
    ("stash", "http://stash.example.invalid"), ("stash", "stash.example.invalid/x"), ("stash", "user@host.invalid"),
    ("stash", "localhost"), ("stash", 7), ("stash", None), ("stash", "a" * 300 + ".invalid"),
    ("jenkins_suffix", "example.invalid"), ("jenkins_suffix", "."), ("jenkins_user", "a b"), ("nope", "x.invalid")])
def test_bad_values_are_not_configured(cfg, key, value):
    cfg.write_text(json.dumps({key: value}))
    assert hosts.get(key) == ""


@pytest.mark.parametrize("text", ["{bad", "[1, 2]", "null", "[" * 100000 + "]" * 100000])
def test_bad_file_is_not_configured(cfg, text):
    cfg.write_text(text)
    assert hosts.get("stash") == ""


def test_cli_prints_value_or_not_configured(cfg, capsys):
    assert hosts.main(["stash"]) == 1 and "host not configured" in capsys.readouterr().err
    cfg.write_text(json.dumps({"stash": "stash.example.invalid"}))
    assert hosts.main(["stash"]) == 0 and capsys.readouterr().out == "stash.example.invalid\n"
    assert hosts.main([]) == 2


def test_example_file_has_placeholders_only():
    from pathlib import Path
    data = json.loads((Path(__file__).resolve().parents[1] / "docs" / "hosts.example.json").read_text())
    assert set(data) - {"_doc"} == set(hosts.KEYS)
    assert all(v.endswith("example.invalid") for k, v in data.items() if k != "_doc")
