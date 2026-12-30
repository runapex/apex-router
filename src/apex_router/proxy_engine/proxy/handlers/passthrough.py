"""Passthrough handler — M0 byte-identical forwarding for both wires, with SSE streaming.

This is the walking skeleton's data plane: read the inbound request, forward it unchanged to
the upstream, stream the response back verbatim. The transform pipeline (M3+) will wrap this
by rewriting `content` before the forward and the response is untouched. Byte-identity here is
the M0 acceptance gate, so this path does NOT parse or re-serialize the body — it forwards raw
bytes.
"""
from __future__ import annotations

import time

from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response, StreamingResponse

from apex_router.proxy_engine.config import APEX_VERSION
from apex_router.proxy_engine.proxy.upstream import Upstream, filter_request_headers, filter_response_headers
from apex_router.proxy_engine.proxy.usage import ErrorBodyScanner, UsageScanner, capture_error_headers
from apex_router.proxy_engine.telemetry.events import TelemetryEvent, TelemetryWriter, transport_detail

_ANTHROPIC_ENDPOINTS = ("/messages",)
_OPENAI_ENDPOINTS = ("/chat/completions", "/completions", "/responses")


def detect_client(request: Request) -> str:
    """claude-code vs codex. Route by PATH first (authoritative), UA/headers as tiebreak
    (xval #10: a Codex-compatible client without 'codex' in its UA must still route right).

    The Anthropic wire ends in `/messages`; the OpenAI/Codex wire ends in `/chat/completions`,
    `/completions`, `/responses`. Matched as a path SEGMENT SUFFIX, not a `/v1/` prefix, because the
    real deployments carry a service prefix: Codex→a gateway `/<your-openai-path>` (the reference window
    wiring) and Anthropic→`/claude/v1/messages`, neither of which starts with `/v1/`. The suffix is
    the deterministic signal; headers only disambiguate an ambiguous non-endpoint probe (e.g. root,
    `/v1/models`). `/completions` is checked so that `/chat/completions` (which also ends in it) is
    caught either way — both are the OpenAI wire.
    """
    path = request.url.path
    # Anthropic FIRST: a path ending in /messages is the Anthropic wire even if it also contains an
    # openai-looking prefix (it won't, but ordering makes the intent explicit and future-proof).
    if path.endswith(_ANTHROPIC_ENDPOINTS):
        return "claude-code"
    if path.endswith(_OPENAI_ENDPOINTS):
        return "codex"
    h = request.headers
    if "x-claude-code-session-id" in h or h.get("anthropic-version"):
        return "claude-code"
    ua = h.get("user-agent", "").lower()
    if "codex" in ua or "openai" in ua:
        return "codex"
    return "claude-code"  # dominant traffic; Anthropic wire


def _session_id(request: Request) -> str | None:
    """The client's own session id: Claude Code's header, else Codex's ``session-id`` (codex-cli
    0.146 sends its thread id there — the same uuid as its rollout file, so the widget joins a
    Codex session's traffic to its row). Without either, the matcher derives one downstream."""
    h = request.headers
    return h.get("x-claude-code-session-id") or h.get("session-id") or None


def _requested_model(body: bytes) -> str | None:
    """The client-requested model from the request body `model` key (same on both wires). Read-only,
    TOTALLY fail-open: any parse failure → None (logged as absent, never guessed), never mutates the
    body. Broad catch on purpose — this runs before the compute try/except, and a raise here would
    break the request. Mirrors shadow's `_requested_model` (kept local to avoid a passthrough↔shadow
    import cycle: shadow already imports detect_client/_session_id from here)."""
    import json as _json
    try:
        obj = _json.loads(body)
    except Exception:  # noqa: BLE001 — total fail-open: any parse error → absent, never breaks traffic
        return None
    if not isinstance(obj, dict):
        return None
    model = obj.get("model")
    return model if isinstance(model, str) and model else None


async def handle(
    request: Request, upstream: Upstream, telemetry: TelemetryWriter, policy=None,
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
        body = await request.body()  # raw inbound bytes — forwarded unchanged in M0
    except ClientDisconnect:
        # The client left before its body arrived (live: a DarkWake thaw, 2026-11-16): nothing was
        # forwarded, so no telemetry row; answer 499 instead of an unhandled 500 traceback.
        return Response(status_code=499)
    event.model_requested = _requested_model(body)  # body `model` key (fail-open)

    # §4 matcher wiring: content-derived session identity. The client header (when present)
    # stays the telemetry session_id — downstream joins (cache-handoff-nudge) key on it —
    # while header-less traffic (Codex, header-less clients) gets a stable matcher-derived
    # id instead of null. matcher_event is recorded either way. Fail-open inside: any doubt
    # leaves session_id/matcher_event untouched and never affects the forward.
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
            # matcher was consulted but THREW (v6) — surface the mechanism instead of leaving the
            # default "unwired", which also means "not consulted" (improvement #3).
            event.matcher_event = "error"
            event.matcher_error = matcher_stats["matcher_error"]
    event.tokens_in = 0  # token accounting lands in M3 (needs body parse); M0 stays byte-pure

    # Composition side-read (R1's regressor X): the SAME byte-only shadow compute the shadow handler
    # runs, ported so the active (shipping) path keeps X flowing alongside y=usage — measurement is
    # always-on, not shadow-only (telemetry-contract: no side-read is handler-exclusive). Fail-open:
    # a parse/decide failure drops the prediction, never the request. Runs over a COPY; forwarded
    # bytes are the untouched original. NOTE: this makes active mode do decompose work (~ shadow's
    # per-request cost, within the G3 latency gate) — active is no longer bare M0 passthrough.
    from apex_router.proxy_engine.pipeline.shadow import run_shadow
    try:
        report = run_shadow(body, policy)
        event.shadow = report.to_dict()
        event.stratum = report.stratum
    except Exception:  # noqa: BLE001 — block-side observation: any doubt → drop the prediction
        event.shadow = None

    # Build the upstream target from the RAW ASGI scope: raw_path + query_string preserve
    # percent-encoding and `?query` params byte-for-byte (xval #1/#2). Raw header list
    # preserves duplicates/casing and blocks httpx default injection (xval #3/#5).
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
    # Opt-in Azure-AD auth injection (strict superset): mints a fresh token and adds Authorization
    # ONLY when enabled AND the client sent none. No-op (passthrough) otherwise. The client-auth check
    # uses the RAW (pre-filter) headers so a Connection-stripped auth can't be overridden. See
    # upstream.inject_auth.
    fwd_headers = await upstream.inject_auth(fwd_headers, client_kind, raw_headers=raw_req_headers)

    # Time apex's own request-path work (detect + header filter + body read) BEFORE the
    # upstream forward. Named pre_forward, not "overhead": it excludes connect/pool/upstream
    # wait, which are not apex's cost (xval #9).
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
        # sleep is inside send_stream, so it must NOT be billed as upstream wait — xval F4). The time
        # genuinely blocked on the upstream before it raised goes to upstream_error_wait_ms, NOT to
        # apex_added_ms — else a 600s read-timeout is mis-billed as apex latency (a measurement window).
        backoff_ms = send_stats.get("connect_backoff_s", 0.0) * 1000.0
        event.apex_added_ms = pre_forward_ms + backoff_ms
        event.upstream_error_wait_ms = (time.perf_counter() - t_send) * 1000.0 - backoff_ms
        event.connect_retries = send_stats.get("connect_retries", 0)  # v6: retries before this failed
        event.record_retry_arm(send_stats)  # v11: retry-action A/B arm, if it retried
        event.network_hold_ms = send_stats.get("network_hold_s", 0.0) * 1000.0  # v14
        event.network_hold_end = send_stats.get("network_hold_end")  # v14
        event.network_hold_reason = send_stats.get("network_hold_reason")
        event.connect_backoff_ms = backoff_ms
        event.total_ms = (time.perf_counter() - t0) * 1000.0  # v13: arrival -> the raise
        telemetry.emit(event)
        # fail-open: a 502 the client can retry, never a hang
        return Response(b'{"error":"apex upstream unreachable"}', status_code=502,
                        media_type="application/json")

    # model_resolved: x-model header, or fall back to the client-requested model (the anthropic wire omits
    # x-model → the field was 100% null on the shadow window). Same as the shadow handler.
    event.model_resolved = response.headers.get("x-model") or event.model_requested
    # v10: the forwarded body (after any opt-in rewrite) — set only once a response exists; on the
    # raise path above it may never have left (PoolTimeout/ConnectError), so it stays 0 there.
    event.bytes_up = len(fwd_body)

    # Usage capture — the SAME teed side-read the shadow handler runs, ported here so the shipping
    # (active) path emits the gates' inputs (usage/cache split/content_encoding), not just timing.
    # The telemetry contract must hold on EVERY handler (agent_id lesson, 3rd recurrence); pinned by
    # test_telemetry_contract_both_handlers. The scanner tees a COPY of each chunk through an
    # incremental decoder; the forwarded chunk is always the original bytes (fail-open inside — a
    # decode/parse error drops the observation, never the traffic). Byte-identity is unaffected.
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
                    # send → upstream first byte, MINUS apex's connect-retry backoff (that sleep is
                    # apex-controlled, not upstream latency — xval F4); the backoff is added to
                    # apex_added_ms in the finally so the ttft = apex + upstream decomposition holds.
                    backoff_ms = send_stats.get("connect_backoff_s", 0.0) * 1000.0
                    event.t_upstream_ttfb_ms = (now - t_send) * 1000.0 - backoff_ms
                    first = False
                event.bytes_down += len(chunk)  # v10: wire bytes back, as received
                scanner.feed(chunk)  # copy-scan; never raises (fail-open inside)
                if err_scanner is not None:
                    err_scanner.feed(chunk)  # copy-scan, bounded; never raises
                yield chunk  # forward the ORIGINAL bytes, unchanged
        except Exception as exc:
            event.is_error = True  # client disconnect / upstream stream error (xval #8)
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
            await response.aclose()  # release the upstream connection BEFORE sync telemetry I/O
            telemetry.emit(event)

    streamed = StreamingResponse(body_stream(), status_code=response.status_code)
    # Assign raw header pairs directly (preserves duplicates like set-cookie; dict() would
    # collapse them). StreamingResponse seeds Content-Type from media_type=None → we override.
    streamed.raw_headers = [
        (k.encode("latin-1"), v.encode("latin-1"))
        for k, v in filter_response_headers(response.headers)
    ]
    return streamed
