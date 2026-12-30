#!/usr/bin/env python3
"""Read session errors and retry evidence. Never write live state or print prompt text."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import re

# Error text can carry a credential (an echoed header or URL). Mask it before any output (xval 2vvu P2).
_SECRET = re.compile(
    r"(?i)(\b(?:bearer|basic)\s+)[^\s\"',;]+"
    r"|(\b(?:[a-z0-9_-]*(?:key|token|secret|password|passwd|signature|sig)|authorization|cookie)\b[\"']?\s*[:=]\s*[\"']?(?:(?:bearer|basic)\s+)?)[^\s\"',;&]+"
    r"|\bsk-[A-Za-z0-9_-]{8,}"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_.-]+")


def redact(text):
    if not isinstance(text, str):
        return text
    return _SECRET.sub(lambda m: (m.group(1) or m.group(2) or "") + "[REDACTED]", text)


def entries(path):
    with path.open() as stream:
        for number, line in enumerate(stream, 1):
            try:
                yield number, json.loads(line)
            except ValueError:
                continue  # A running session can have an incomplete final line.


def session_errors(directory, since, until):
    rows = []
    for path in sorted(directory.glob("*.jsonl")):
        if "apexjob-" in path.name:
            continue
        events = list(entries(path))
        for index, (number, event) in enumerate(events):
            message = event.get("message", {})
            timestamp = event.get("timestamp", "")
            if not (since <= timestamp < until and message.get("role") == "assistant"
                    and message.get("stopReason") in ("error", "aborted")):
                continue
            following = []
            for next_number, next_event in events[index + 1:]:
                following.append((next_number, next_event))
                if next_event.get("message", {}).get("role") in ("assistant", "user"):
                    break
            next_message = following[-1][1].get("message", {}) if following else {}
            omitted = any(e.get("type") == "context_edit" and e.get("targetId") == event.get("id")
                          and e.get("replacement") is None for _, e in following)
            rows.append({
                "file": path.name, "line": number, "timestamp": timestamp,
                "request_start": (message.get("timestamp") or 0) / 1000,
                "model": message.get("model"), "stopReason": message["stopReason"],
                "errorMessage": redact(message.get("errorMessage", "")),
                "durationMs": message.get("durationMs"), "retry_prepared": omitted,
                "retry_observed": omitted and next_message.get("role") == "assistant",
                "next_role": next_message.get("role"), "next_stop": next_message.get("stopReason"),
            })
    return rows


def attach_telemetry(rows, directory):
    wanted = {row["model"] for row in rows}
    records = []
    for path in sorted(directory.glob("telemetry.jsonl*")):
        if path.name.endswith("bak"):
            continue
        for number, event in entries(path):
            if event.get("model_requested") in wanted and isinstance(event.get("ts"), (int, float)):
                records.append((path.name, number, event))
    for row in rows:
        end = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
        matches = []
        for name, number, event in records:
            if event.get("model_requested") != row["model"]:
                continue
            end_delta = event["ts"] + event.get("total_ms", 0) / 1000 - end
            start_delta = event["ts"] - row["request_start"]
            # Client timeouts can occur before proxy completion, especially during host sleep.
            delta = start_delta if row["errorMessage"] == "Request timed out." else end_delta
            tolerance = 1.0 if row["errorMessage"] == "Request timed out." else 0.25
            if abs(delta) <= tolerance:
                matches.append((abs(delta), name, number, event, end_delta, start_delta))
        if matches:
            _, name, number, event, end_delta, start_delta = min(matches, key=lambda item: item[0])
            row["telemetry"] = {key: event.get(key) for key in (
                "error_cause", "transport_detail", "total_ms", "ttft_ms", "connect_retries",
                "network_hold_end", "host_wake_age_s", "stop_reason", "bytes_down", "is_error")}
            row["telemetry"].update(source=f"{name}:{number}", matches=len(matches),
                                    end_delta_s=round(end_delta, 3), start_delta_s=round(start_delta, 3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", type=Path, required=True, help="pi session folder, e.g. ~/.pi/agent/sessions/<cwd slug>")
    parser.add_argument("--telemetry", type=Path, default=Path.home() / ".apex")
    parser.add_argument("--since", default="2026-12-08")
    parser.add_argument("--until", default="2026-12-29")
    args = parser.parse_args()
    rows = session_errors(args.sessions, args.since, args.until)
    attach_telemetry(rows, args.telemetry)
    print(json.dumps({"summary": {
        "errors": len(rows), "stopReasons": dict(Counter(row["stopReason"] for row in rows)),
        "texts": dict(Counter(row["errorMessage"] for row in rows)),
        "retry_prepared": sum(row["retry_prepared"] for row in rows),
        "retry_observed": sum(row["retry_observed"] for row in rows),
    }, "rows": rows}, indent=2))


if __name__ == "__main__":
    main()
