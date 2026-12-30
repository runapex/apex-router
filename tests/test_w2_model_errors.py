"""Retry evidence must distinguish automatic retries, external continuations, and aborts."""
import importlib.util
import json
from pathlib import Path


spec = importlib.util.spec_from_file_location(
    "w2_model_errors", Path(__file__).parents[1] / "scripts/w2_model_errors.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_retry_inventory_uses_context_edit_not_just_next_assistant(tmp_path):
    def error(identifier, reason="error"):
        return {"type": "message", "id": identifier, "timestamp": "2026-12-15T02:00:00Z",
                "message": {"role": "assistant", "stopReason": reason,
                            "errorMessage": "terminated", "model": "m"}}

    events = [error("a"),
              {"type": "context_edit", "targetId": "a", "replacement": None},
              {"type": "message", "message": {"role": "assistant", "stopReason": "stop"}},
              error("b"),
              {"type": "custom_message", "customType": "apex-agent-done"},
              {"type": "message", "message": {"role": "assistant", "stopReason": "stop"}},
              error("c"),
              {"type": "context_edit", "targetId": "c", "replacement": None},
              {"type": "message", "message": {"role": "user", "content": "secret prompt"}},
              error("d", "aborted")]
    text = "\n".join(json.dumps(event) for event in events) + "\n{incomplete"
    (tmp_path / "main.jsonl").write_text(text)
    (tmp_path / "apexjob-worker.jsonl").write_text(text)
    rows = module.session_errors(tmp_path, "2026-12-08", "2026-12-29")
    assert len(rows) == 4
    assert [row["retry_prepared"] for row in rows] == [True, False, True, False]
    assert [row["retry_observed"] for row in rows] == [True, False, False, False]
    assert "secret prompt" not in json.dumps(rows)


def test_telemetry_join_requires_same_model_and_close_time(tmp_path):
    records = [
        {"ts": 100, "model_requested": "wrong", "total_ms": 2000, "error_cause": "wrong"},
        {"ts": 100, "model_requested": "m", "total_ms": 2000, "error_cause": "HeaderTimeout"},
    ]
    (tmp_path / "telemetry.jsonl").write_text("\n".join(map(json.dumps, records)))
    rows = [{"timestamp": "1970-01-01T00:01:42Z", "request_start": 100, "model": "m",
             "errorMessage": "502"},
            {"timestamp": "1970-01-01T00:01:42Z", "request_start": 110, "model": "m",
             "errorMessage": "Request timed out."}]
    module.attach_telemetry(rows, tmp_path)
    assert rows[0]["telemetry"]["source"] == "telemetry.jsonl:2"
    assert rows[0]["telemetry"]["error_cause"] == "HeaderTimeout"
    assert "telemetry" not in rows[1]


def test_error_text_secrets_are_redacted():
    """xval 2vvu P2: a credential echoed in an error message never reaches the output."""
    for raw in ("401: Authorization: Bearer SYNTHETIC_AUDIT_SECRET_42 rejected",
                "bad key api-key=SYNTHETIC_AUDIT_SECRET_42&x=1",
                "token: SYNTHETIC_AUDIT_SECRET_42", "used sk-SYNTHETICAUDITSECRET42",
                'password="SYNTHETIC_AUDIT_SECRET_42"',
                "403 https://example.invalid/?key=SYNTHETIC_AUDIT_SECRET_42",
                "x?refresh_token=SYNTHETIC_AUDIT_SECRET_42&a=1", "sv=1&sig=SYNTHETIC_AUDIT_SECRET_42",
                "client_secret: SYNTHETIC_AUDIT_SECRET_42", "x-api-key: SYNTHETIC_AUDIT_SECRET_42"):
        out = module.redact(raw)
        assert "SYNTHETIC_AUDIT_SECRET_42" not in out and "SYNTHETICAUDITSECRET42" not in out, out
        assert "[REDACTED]" in out
    assert module.redact("502 Bad Gateway") == "502 Bad Gateway"
    assert module.redact(None) is None
