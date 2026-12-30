"""Shadow handler — passthrough emission + full-pipeline compute + provider-usage capture.

Wire-switch rung A (M6b Stage A). This is the passthrough handler with two teed side-computations
bolted on, neither of which touches the bytes on the wire:

  1. BEFORE the forward: parse a COPY of the request body, run `decide()` over the frontier under
     the loaded policy, and attach the byte-only prediction to telemetry (`event.shadow`). The body
     forwarded upstream is the ORIGINAL bytes, unchanged — shadow predicts, never rewrites.
  2. DURING the response stream: tee each forwarded chunk through a `UsageScanner` to capture the
     provider's `usage` accounting (`event.usage`), then yield the chunk onward untouched.

Together `event.shadow.bytes_by_class` (R1's X) and `event.usage.input_tokens` (R1's y) are logged
on the SAME line from request one, so the wire-usage regression calibrates immediately — the whole
reason usage capture cannot be retrofitted after a week of shadow.

Byte-identity with the M0 passthrough is preserved: same raw_path/query/header handling, same
`aiter_raw` forward, same fail-open 502. The only additions are pure side-computations wrapped in
their own try/except (a shadow-compute or usage-scan failure must never degrade the forward — the
fail-open-for-blocks / fail-closed-for-authority split: shadow is a BLOCK-side observation, so any
doubt drops the observation, never the traffic).
"""
from __future__ import annotations

import json
import time

from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response, StreamingResponse

from apex_router.proxy_engine.config import APEX_VERSION
from apex_router.proxy_engine.pipeline.shadow import run_shadow
from apex_router.proxy_engine.policy import PolicyVersion
from apex_router.proxy_engine.proxy.handlers.passthrough import _session_id, detect_client
from apex_router.proxy_engine.proxy.upstream import Upstream, filter_request_headers, filter_response_headers
from apex_router.proxy_engine.proxy.usage import ErrorBodyScanner, UsageScanner, capture_error_headers
from apex_router.proxy_engine.telemetry.events import TelemetryEvent, TelemetryWriter, transport_detail


async def handle(
    request: Request,
    upstream: Upstream,
    telemetry: TelemetryWriter,
    policy: PolicyVersion | None,
    store=None,
) -> Response:
    t0 = time.perf_counter()
    client_kind = detect_client(request)
    event = TelemetryEvent.start(apex_version=APEX_VERSION, client=client_kind)
    event.session_id = _session_id(request)
    event.agent_id = request.headers.get("x-claude-code-agent-id")  # sub-agent attribution (P0.2)
    event.request_id = request.headers.get("x-request-id")
    event.endpoint_id = upstream.endpoint_id(client_kind)  # where the wire is reached (not a const)

    try:
        body = await request.body()  # raw inbound bytes — forwarded UNCHANGED (shadow = passthrough)
    except ClientDisconnect:
        # The client left before its body arrived (live: a DarkWake thaw, 2026-11-16): nothing was
        # forwarded, so no telemetry row; answer 499 instead of an unhandled 500 traceback.
        return Response(status_code=499)

    # requested vs resolved model attribution: `model_requested` is what the client ASKED for (the
    # body's `model` field, same key on both wires); `model_resolved` (set post-forward from the
    # upstream `x-model` header) is what actually served. Today they match — but logging both from
    # shadow line one is the substrate a future session-granular router's counterfactual study needs
    # (a routing decision IS requested≠resolved; data not logged now is a study you can't run).
    # Read-only over a copy: the bytes forwarded upstream are still the untouched original.
    event.model_requested = _requested_model(body)

    # §4 matcher wiring (same contract as the passthrough handler — telemetry contract: no
    # field is handler-exclusive): content-derived identity for header-less traffic; the
    # client header stays the telemetry session_id when present. Fail-open inside.
    if store is not None:
        from apex_router.proxy_engine.session.wire import identify_into_store
        matcher_stats: dict = {}
        ident = identify_into_store(
            body=body, client=client_kind, wire_hint=event.session_id,
            agent_id=event.agent_id, store=store,
            epoch_id=policy.policy_epoch if policy is not None else "m0",
            stats=matcher_stats,
        )
        if ident is not None:
            derived_sid, turn, mev = ident
            event.turn = turn
            event.matcher_event = mev
            if event.session_id is None:
                event.session_id = derived_sid
        elif matcher_stats.get("matcher_error"):
            # matcher consulted but THREW (v6) — surface the mechanism vs. the ambiguous "unwired".
            event.matcher_event = "error"
            event.matcher_error = matcher_stats["matcher_error"]

    # (1) Shadow compute: full pipeline decision over a COPY of the body. Byte-only, plane-clean,
    # fail-open — a parse/decide failure drops the prediction, never the request.
    try:
        report = run_shadow(body, policy)
        event.shadow = report.to_dict()
        event.stratum = _stratum_of(report)
        event.tokens_in = 0  # tokens are R1's offline job (plane separation); bytes live in .shadow
    except Exception:  # noqa: BLE001 — shadow is a block-side observation: any doubt → drop it
        event.shadow = None

    raw_path = request.scope.get("raw_path") or request.url.path.encode("latin-1")
    if isinstance(raw_path, bytes):
        raw_path = raw_path.split(b"?", 1)[0].decode("latin-1")
    url = upstream.build_url(client_kind, raw_path, request.scope.get("query_string", b""))
    # Opt-in stable Codex cache key (identity unless APEX_CODEX_CACHE_KEY=1). Measurement above ran
    # on the client's original bytes; only the forwarded copy carries the edit (proxy.cache_key).
    prepare = getattr(upstream, "prepare_body", None)  # duck-typed upstreams (tests) forward as-is
    fwd_body, event.cache_key_rewrite = prepare(client_kind, raw_path, body) if prepare else (body, None)
    raw_req_headers = request.scope.get("headers", [])
    fwd_headers = filter_request_headers(raw_req_headers)
    # Opt-in Azure-AD auth injection (strict superset): adds Authorization ONLY when enabled AND the
    # client sent none (checked on the RAW pre-filter headers); a no-op passthrough otherwise. Same
    # call the active handler makes. See upstream.inject_auth.
    fwd_headers = await upstream.inject_auth(fwd_headers, client_kind, raw_headers=raw_req_headers)
    pre_forward_ms = (time.perf_counter() - t0) * 1000.0

    t_send = time.perf_counter()  # AROUND the upstream call — for t_upstream_ttfb_ms at first byte
    send_stats: dict = {}  # out-param: connect-retry backoff apex slept (xval F4), billed to apex
    try:
        response = await upstream.send_stream(
            request.method, url, headers=fwd_headers, content=fwd_body, stats=send_stats,
            # the network hold stops when the client left (real Upstream only; test fakes are duck-typed)
            **({"client_gone": request.is_disconnected}
               if isinstance(upstream, Upstream) and hasattr(request, "is_disconnected") else {}),
        )
    except Exception as exc:
        event.is_error = True
        event.error_cause = type(exc).__name__  # provable mechanism (ReadTimeout/ConnectError/PoolTimeout/…), not inferred
        event.transport_detail = transport_detail(exc)  # v14: errno + message (DNS / no route / refused)
        # apex's OWN cost is pre_forward_ms PLUS any connect-retry backoff apex chose to sleep (that
        # sleep is inside send_stream, so it must NOT be billed as upstream wait — xval F4); the
        # upstream wait-until-failure goes to upstream_error_wait_ms, not apex_added_ms — else a
        # 600s read-timeout is mis-billed as apex latency (the reference window finding, 42/127 errors).
        backoff_ms = send_stats.get("connect_backoff_s", 0.0) * 1000.0
        event.apex_added_ms = pre_forward_ms + backoff_ms
        event.upstream_error_wait_ms = (time.perf_counter() - t_send) * 1000.0 - backoff_ms
        event.connect_retries = send_stats.get("connect_retries", 0)  # v6
        event.record_retry_arm(send_stats)  # v11: retry-action A/B arm, if it retried
        event.network_hold_ms = send_stats.get("network_hold_s", 0.0) * 1000.0  # v14
        event.network_hold_end = send_stats.get("network_hold_end")  # v14
        event.network_hold_reason = send_stats.get("network_hold_reason")
        event.connect_backoff_ms = backoff_ms
        event.total_ms = (time.perf_counter() - t0) * 1000.0  # v13: arrival -> the raise
        telemetry.emit(event)
        return Response(b'{"error":"apex upstream unreachable"}', status_code=502,
                        media_type="application/json")

    # model_resolved: prefer the upstream's x-model header; fall back to the client-requested model
    # when the upstream omits it (the anthropic wire returns no x-model → the field was 100% null on a measurement window
    # shadow window, blinding per-model attribution). A real x-model still wins, so a future
    # multi-endpoint world isn't masked by the guess.
    event.model_resolved = response.headers.get("x-model") or event.model_requested
    # v10: the forwarded body (after any opt-in rewrite) — set only once a response exists; on the
    # raise path above it may never have left (PoolTimeout/ConnectError), so it stays 0 there.
    event.bytes_up = len(fwd_body)

    # (2) Usage capture: tee the streamed body through the scanner. content-encoding drives the
    # decoder; the forwarded chunk is always the original bytes. Record the encoding on the event so
    # a `usage=null` row is attributable to it (brotli acceptance test).
    content_encoding = response.headers.get("content-encoding", "")
    event.content_encoding = content_encoding or None
    scanner = UsageScanner(content_encoding)
    # v7: on a >=400 the body is the provider's explanation of the rejection, and UsageScanner is
    # blind to it (it looks only for `usage`, which an error response never carries). Tee a BOUNDED
    # copy through a second scanner so an `http_429` row names its ceiling. Only allocated on the
    # error path — a clean response pays nothing.
    err_scanner = ErrorBodyScanner(content_encoding) if response.status_code >= 400 else None

    async def body_stream():
        first = True
        midstream = None
        try:
            async for chunk in response.aiter_raw():
                if first:
                    now = time.perf_counter()
                    event.ttft_ms = (now - t0) * 1000.0  # arrival → first byte to client (incl. backoff — real client wait)
                    # send → upstream first byte, MINUS apex's connect-retry backoff (apex-controlled,
                    # not upstream latency — xval F4); the backoff is added to apex_added_ms below.
                    backoff_ms = send_stats.get("connect_backoff_s", 0.0) * 1000.0
                    event.t_upstream_ttfb_ms = (now - t_send) * 1000.0 - backoff_ms
                    first = False
                event.bytes_down += len(chunk)  # v10: wire bytes back, as received
                scanner.feed(chunk)  # copy-scan; never raises (fail-open inside)
                if err_scanner is not None:
                    err_scanner.feed(chunk)  # copy-scan, bounded; never raises
                yield chunk  # forward the ORIGINAL bytes, unchanged
        except Exception as exc:
            event.is_error = True
            midstream = type(exc).__name__  # labeled in finally, AFTER any http_<status>
            raise
        finally:
            # v13 end time: arrival -> last byte to the client, or -> the mid-stream error / client
            # disconnect. Taken FIRST, so the usage parse and aclose below are not in it.
            event.total_ms = (time.perf_counter() - t0) * 1000.0
            # apex's own request-path cost = pre-forward compute + any connect-retry backoff slept
            event.apex_added_ms = pre_forward_ms + send_stats.get("connect_backoff_s", 0.0) * 1000.0
            event.connect_retries = send_stats.get("connect_retries", 0)  # v6
            event.record_retry_arm(send_stats)  # v11: retry-action A/B arm, if it retried
            event.network_hold_ms = send_stats.get("network_hold_s", 0.0) * 1000.0  # v14
            event.network_hold_end = send_stats.get("network_hold_end")  # v14
            event.network_hold_reason = send_stats.get("network_hold_reason")
            event.connect_backoff_ms = send_stats.get("connect_backoff_s", 0.0) * 1000.0
            event.is_error = event.is_error or response.status_code >= 500
            event.upstream_rejected = response.status_code >= 400  # v8: any 4xx/5xx, is_error unchanged
            # a >=400 status is a labeled cause even when it does NOT flag is_error (429/4xx < 500):
            # captures rate-limits/client errors the is_error>=500 rule intentionally ignores.
            if event.error_cause is None and response.status_code >= 400:
                event.error_cause = f"http_{response.status_code}"
            # A stream that broke AFTER the response started had is_error but no cause, so it read as
            # unlabeled — 56% of all error rows on the live box (zeno discovery). The prefix keeps it
            # apart from the upstream-raise path (pressure.py ignores midstream_* — measure only).
            if event.error_cause is None and midstream is not None:
                event.error_cause = f"midstream_{midstream}"
            # v7: pair the mechanism label with the provider's own words + its rate-limit headers.
            if err_scanner is not None:
                event.error_detail = {
                    "body": err_scanner.text(),
                    "headers": capture_error_headers(response.headers),
                }
            scanner.finish()  # v12: parse a non-SSE JSON body once; idempotent, never raises
            event.stop_reason = scanner.stop_reason
            event.refusal = scanner.refusal
            if scanner.usage.captured:
                event.usage = scanner.usage.to_dict()
                event.tokens_in = scanner.usage.input_tokens  # provider truth, not a token guess
                event.cache_read_tokens = scanner.usage.cache_read_tokens
                event.cache_write_tokens = scanner.usage.cache_creation_tokens
                event.tokens_out = scanner.usage.output_tokens
            await response.aclose()
            telemetry.emit(event)

    streamed = StreamingResponse(body_stream(), status_code=response.status_code)
    streamed.raw_headers = [
        (k.encode("latin-1"), v.encode("latin-1"))
        for k, v in filter_response_headers(response.headers)
    ]
    return streamed


def _stratum_of(report) -> str:
    """The request's context-size stratum for the top-level telemetry column (blocks carry their own
    cell keys). See ShadowReport.stratum ("oversize" / "unknown")."""
    return report.stratum


def _requested_model(body: bytes) -> str | None:
    """The client-requested model from the request body (`model` key — same on the Anthropic and
    OpenAI wires). Read-only and TOTALLY fail-open: any parse failure yields None (logged as absent,
    never guessed), never mutates or re-serializes the body. The catch is broad on purpose — this
    runs on the hot path BEFORE the shadow-compute try/except, so a raise here would break the
    request itself, violating the handler's "a parse failure drops the prediction, never the
    request" contract. `json.loads` can raise more than ValueError/TypeError: a deeply-nested
    adversarial body raises RecursionError (a RuntimeError, NOT a ValueError) — so catch Exception,
    the same discipline `run_shadow`'s own except uses."""
    try:
        obj = json.loads(body)
    except Exception:  # noqa: BLE001 — total fail-open: any parse error → absent, never breaks traffic
        return None
    if not isinstance(obj, dict):
        return None
    model = obj.get("model")
    return model if isinstance(model, str) and model else None
