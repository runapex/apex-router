"""W11 joins use temporary sessions and W5 labels. No Stash requests occur."""
import json

from apex_router import w11


def save(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert [json.loads(line) for line in path.read_text().splitlines()] == rows
    return path


def request(arm="solo", request="u1", **extra):
    return {"schema": 1, "arm": arm, "request": request, "pr_key": "EYE/avenger#42", "started": 0, **extra}


def entry(kind, data):
    return {"type": "custom", "customType": "apex-w11-" + kind, "data": data}


def test_join_request_unit_cost_children_unknown_and_legacy(tmp_path):
    a = request()
    b = request("spawn", "u2")
    sessions = save(tmp_path / "session.jsonl", [
        {"type": "session", "id": "s"}, entry("arm", a),
        entry("end", {**a, "wall_ms": 1000, "main_cost_usd": 2, "children": []}),
        entry("arm", b),
        entry("end", {**b, "wall_ms": 3000, "main_cost_usd": 1, "children": ["j1", "j1"]}),
        entry("arm", request("spawn", "u3", pr_key="EYE/avenger#43")),
        {"type": "custom", "customType": "old", "data": {}},
    ])
    labels = save(tmp_path / "pr_outcomes.jsonl", [
        {"repo": "EYE/avenger", "pr": 42, "merge_ready": True, "state": "MERGED", "jobs": ["unrelated"]},
        {"repo": "EYE/avenger", "pr": 43, "merge_ready": True, "state": "OPEN"},
    ])
    child_dir = tmp_path / "j1"
    child_dir.mkdir()
    save(child_dir / "events.jsonl", [{"type": "message_end", "message": {
        "role": "toolResult", "toolName": "agent_spawn", "details": {"id": "j2"}}}])
    scan = {"j1": ({"usage": {"cost": 3}, "ended": 10}, child_dir),
            "j2": ({"usage": {"cost": 4}, "ended": 10}, tmp_path)}
    result = w11.join([sessions, sessions], labels, scan)
    solo, spawn = result["arms"]
    assert solo["n"] == 1
    assert solo["merge_ready"] == solo["merge_ready_n"] == 1
    assert solo["wall_s_mean"] == 1
    assert solo["cost_usd_mean"] == 2
    assert spawn["n"] == 2
    assert spawn["completed"] == 1
    assert spawn["merge_ready_unknown"] == 1
    assert spawn["cost_usd_mean"] == 8
    assert spawn["wall_s_mean"] == 3
    assert spawn["need"] == 28
    assert not result["minimum_met"]
    assert w11.join([sessions], labels, {})["arms"][1]["cost_n"] == 0


def test_minimum_exactly_30_and_missing_numbers(tmp_path):
    rows = [{"type": "session", "id": "s"}]
    for arm in ("solo", "spawn"):
        for n in range(30):
            data = request(arm, f"{arm}{n}")
            rows.append(entry("arm", data))
            rows.append(entry("end", {**data, "wall_ms": 10**400, "main_cost_usd": 10**400, "children": []}))
    path = save(tmp_path / "session.jsonl", rows)
    empty = save(tmp_path / "empty.jsonl", [])
    result = w11.join([path], empty, {})
    assert result["minimum_met"]
    assert all(a["need"] == 0 and a["n"] == 30 and a["cost_n"] == a["wall_n"] == 0 for a in result["arms"])
    assert all(a["merge_ready_unknown"] == 30 for a in result["arms"])
    assert json.loads(json.dumps(result, allow_nan=False)) == result


def test_cli_empty_and_invalid_rows(tmp_path, capsys, monkeypatch):
    from apex_router import cli
    monkeypatch.setattr(w11.jr, "_scan", lambda: {})
    path = save(tmp_path / "old.jsonl", [{"type": "session", "id": "s"}, entry("arm", {"arm": "none"})])
    assert cli.main(["w11", "--sessions", str(tmp_path), "--outcomes", str(path), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert all(a["n"] == 0 and a["need"] == 30 for a in result["arms"])
    assert w11._number(float("nan")) is None
    assert w11._number(float("inf")) is None
    assert w11._number(True) is None


def test_forks_deduplicate_and_latest_end_includes_verdict(tmp_path):
    data = request()
    rows = [entry("arm", data), entry("end", {**data, "wall_ms": 1000, "main_cost_usd": 1, "children": []})]
    first = save(tmp_path / "first.jsonl", [{"type": "session", "id": "s1"}, *rows,
        entry("end", {**data, "wall_ms": 5000, "main_cost_usd": 3, "children": []})])
    clone = save(tmp_path / "clone.jsonl", [{"type": "session", "id": "s2"}, *rows])
    empty = save(tmp_path / "empty.jsonl", [])
    result = w11.join([clone, first], empty, {})["arms"][0]
    assert result["n"] == 1
    assert result["wall_s_mean"] == 5
    assert result["cost_usd_mean"] == 3


def test_xval_zero_is_unknown_without_telemetry(tmp_path, monkeypatch):
    data = request()
    path = save(tmp_path / "session.jsonl", [{"type": "session", "id": "s"}, entry("arm", data),
        entry("end", {**data, "wall_ms": 1000, "main_cost_usd": 2, "children": ["xval"]})])
    empty = save(tmp_path / "empty.jsonl", [])
    scan = {"xval": ({"kind": "xval", "ended": 1, "usage": {"cost": 0}}, tmp_path)}
    monkeypatch.setattr(w11.jr, "xval_costs", lambda _jobs: {})
    assert w11.join([path], empty, scan)["arms"][0]["cost_n"] == 0
    monkeypatch.setattr(w11.jr, "xval_costs", lambda _jobs: {"xval": {"usd": 0.7}})
    assert w11.join([path], empty, scan)["arms"][0]["cost_usd_mean"] == 2.7
    scan["xval"][0].update(review_backend="pi-claude", xval_run_id="123456abcdef", usage={"cost": 1.5})
    def codex_only(jobs):
        assert jobs == {}  # A Claude run must not enter a Codex time-window match.
        return {}
    monkeypatch.setattr(w11.jr, "xval_costs", codex_only)
    assert w11.join([path], empty, scan)["arms"][0]["cost_usd_mean"] == 3.5
    scan["xval"][0]["usage"]["cost"] = 0
    assert w11.join([path], empty, scan)["arms"][0]["cost_usd_mean"] == 2
