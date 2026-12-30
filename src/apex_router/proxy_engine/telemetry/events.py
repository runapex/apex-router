"""Telemetry event — §3.3, one jsonl line per proxied request.

The `bust_cause` taxonomy (ttl / transform / client_edit / frontier_rerender) is what keeps
the M4 tripwire from auto-reverting an innocent knob after a cache miss the knob didn't cause
(round 1 TTL confound; round 2 frontier re-render). M0 emits the envelope with transforms=[]
and bust=False; later milestones fill the transform/guard/ccr fields.
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

BustCause = Literal["none", "ttl", "transform", "client_edit", "frontier_rerender", "unknown"]
GuardAction = Literal["none", "fallback", "invalidate"]
# Matcher outcome per request. "unwired" = the matcher was not consulted for this row (no store
# on the handler path, or the fail-open guard dropped identification); any other value is a real
# §4 match event from the wired request path (session/wire.py). It documents the pre-wiring era.
# runs in the M0-derived identity layer, not decide()); the field exists so the TUI schema is total
# and shows "not identified" rather than a missing key. Real events (extend/new/client_edit/
# compaction) have landed since session/wire.py joined both handlers.
MatcherEvent = Literal["unwired", "extend", "new", "client_edit", "compaction", "error"]

# TELEMETRY_SCHEMA_VERSION — every emitted line carries this so a consumer can detect drift and, on
# a version it doesn't know, say so rather than guess field meanings. Bump on ANY change to the
# emitted shape (added/renamed/removed field, changed semantics), the same discipline as
# CLASSIFIER_VERSION / compiler_hash. (The Ink TUI that was the original strict consumer was removed
# from the product in c1c3835; the readout harness reads lines without a version gate, so a bump no
# longer rejects any live consumer — but the drift contract stands for whatever re-consumes these.)
# v2: added `endpoint_id` (where a wire was reached). The pre-shadow attribution field that lets
# shadow-era data be endpoint-attributed at birth (adding it later leaves the shadow week
# unattributable). NOT a constant — DERIVED from the resolved upstream by `Upstream.endpoint_id`
# (Codex cross-validation: codex traffic routes to openai, not anthropic, so a static "anthropic"
# mislabels it).
# v3: added `content_encoding` (the response's Content-Encoding, as seen by the usage scanner). The
# a measurement window) root-caused ~16.7% `usage=null` to the scanner self-disabling on
# undecodable encodings (brotli, uninstalled at the time); logging the encoding converts that from a
# silent, retro-unprovable gap into a monitored field — the discriminating instrument for the
# pre-registered brotli acceptance test (join content_encoding × usage-present on the next window).
# v4: added `upstream_error_wait_ms` AND changed `apex_added_ms` semantics on the upstream-raise
# error path. Pre-v4, a send_stream failure billed the whole elapsed wait (t0→raise) to
# apex_added_ms, so a 600s read-timeout read as 600s of apex latency (live finding the reference window:
# 42/127 errors mis-billed ~600_000ms). v4 bills apex only its own pre_forward cost and records the
# upstream wait-until-failure separately. Consumers pooling pre-v4 apex_added_ms across error rows
# will see an inflated tail; filter is_error or split on schema_version >= 4.
# v5: added `error_cause` — the DISCRIMINATING label for an errored row. Pre-v5, `is_error` was one
# undifferentiated bool: a read-timeout, a connection reset/pool-exhaustion, and an HTTP 5xx were
# indistinguishable, so a burst of failures couldn't be root-caused (live finding: a Sep-16/17 codex
# error cluster was mislabeled a "429 rate-limit storm" — the data literally could not confirm it was
# a 429 vs a connection-level raise). v5 records the exception class on the upstream-raise path
# (`ReadTimeout`/`ConnectError`/`PoolTimeout`/...) and `http_<status>` on a >=400 response, so an
# error's MECHANISM is provable from telemetry, not inferred. None on success rows.
# v6: added `matcher_error`, `connect_retries`, `connect_backoff_ms` + `matcher_event="error"` (xval
# improvement #3). Pre-v6, a matcher EXCEPTION (e.g. the state.db schema-drift outage: `no such
# column: sys_prompt_hash` on every request) was swallowed by fail-open and booked as the ambiguous
# `matcher_event="unwired"` — indistinguishable from 'matcher legitimately not consulted', so a total
# session-identity outage was INVISIBLE in telemetry. And connect-retry recoveries (v-nothing) left no
# trace: a request that succeeded only after N backoff sleeps looked identical to a clean one. v6
# records the matcher failure MECHANISM (`matcher_error` = exception class; `matcher_event="error"`)
# and the retry cost (`connect_retries` count + `connect_backoff_ms` apex-slept), so both a matcher
# outage and a flaky-upstream recovery are provable from telemetry, not silent.
# v7: added `error_detail` — the provider's OWN explanation of a rejection, the missing half of v5's
# `error_cause`. v5 made an error's mechanism provable (`http_429` vs `PoolTimeout` vs `ReadTimeout`);
# it did not make it ACTIONABLE. Live finding (2026-09-30): 247 rows logged `http_429` in one day, all
# of them the Claude Code auto-mode Bash-safety classifier, and telemetry could not say which ceiling
# was hit — an input-token-per-minute limit, a request-per-minute limit, and a subscription session
# cap are one indistinguishable label, and they have different fixes. The provider names it exactly,
# in the response body (`error.type`/`error.message`) and in `anthropic-ratelimit-*`/`retry-after` —
# both of which apex discarded, because `UsageScanner` tees the body only for `usage` and a 4xx/5xx
# carries none, so `captured` stayed False and every byte was dropped. v7 captures a BOUNDED prefix of
# that body plus the rate-limit/retry headers on any status >= 400 (None on clean rows), so a
# rate-limit cluster is diagnosable from the log instead of by reproducing it with curl. Same lesson
# as v3's `content_encoding`: an error you can see but not attribute is a measurement gap.
# v8: added `upstream_rejected` — True for ANY upstream response status >= 400 (4xx AND 5xx). It does
# NOT change `is_error`, which stays >=500-only BY DESIGN (a client-retried 429/4xx is not a proxy
# failure; the doctor error panel and the heartbeat `errors` counter are built on that meaning). Live
# finding (2026-10-02): 478 `http_429` rows in 7 days, every one `is_error=false`, countable only by
# string-matching `error_cause`. `upstream_rejected` makes "the provider said no" a first-class bool.
# False on success and on the upstream-RAISE path (no response ever existed there).
# Also v8 (semantics, no new field): `connect_retries` / `connect_backoff_ms` now also count read/TLS
# retries (SSLError/ReadError/WriteError/RemoteProtocolError before response headers) — fast-fail only
# (< APEX_RETRY_FAST_FAIL_MS, default 3000 ms) and on POST/GET completion endpoints only. A declined
# body-sent retry (slow failure or non-completion path) records `error_cause` as before.
# v9: added `cache_key_rewrite` — a row records when the proxy edited the forwarded body (the opt-in
# APEX_CODEX_CACHE_KEY stable prompt_cache_key; proxy.cache_key). None = forwarded byte-identical, so
# a with/without-rewrite cache-hit comparison is a filter, not an inference.
# v10: added `bytes_up` / `bytes_down` — wire bytes the proxy forwarded upstream (the request body
# as sent) and streamed back (the raw, still-encoded response body). Per session they are that
# agent's LLM network traffic; the menu-bar widget sums them (nettop only sees open sockets, and an
# agent's requests are short-lived connections that close before it can be sampled).
# v11: added `retry_policy` / `retry_arm` / `retry_propensity` — the retry-action A/B instrument
# (L1; docs/research/2026-10-08-l1-regime-and-retry-ab.md). Set only on rows whose request took at
# least one transport retry in send_stream; None everywhere else, so a pre-v11 consumer sees the same
# shape plus three nulls. retry_policy = the configured APEX_RETRY_POLICY, or "ab" under
# APEX_RETRY_AB=1; retry_arm = the action actually applied (immediate|wait|switch — switch is a
# logged placeholder, one upstream per wire today); retry_propensity = P(that arm) at assignment
# (1.0 when not randomised). Default config logs policy=arm="immediate", propensity 1.0: today's
# behaviour, now labelled.
# v12: added `stop_reason` / `refusal` — the provider's terminal reason as received (Anthropic stop_reason,
# chat finish_reason, Responses status[:incomplete reason]; bounded string, None when not reported) and a
# bool that is True when the provider refused (Anthropic `refusal`, chat `content_filter` or a refusal
# field, a Responses refusal part / content_filter). A refusal arrives as HTTP 200, so before v12 it was
# indistinguishable from a success. Usage is now also captured from non-SSE JSON bodies (ollama).
# v13: added `total_ms` — the END time of the request: request arrival -> the last byte streamed to the
# client, or -> the error (upstream raise, mid-stream break, client disconnect). Before v13 a row had a
# start (`ts`) and a first byte (`ttft_ms`) but no end, so the whole time of a request was not known
# (the studio's ms_total was always null). Set on every emit path of both handlers; None on rows
# written before v13 (the key is absent there), never 0 on a v13 row.
# v14: added `host_wake_age_s` and `transport_detail`. Live finding (2026-11-17): 37/37 ConnectError
# rows in 7 days started within 0-2 s of a macOS DarkWake or lid-open Wake (pmset log) — the laptop
# had no network, the upstream was fine — and telemetry could not tell that apart from an outage.
# `host_wake_age_s` = seconds since the writer last saw the host wake (HostWakeClock), on every row;
# None until a wake is seen. Readers use apex_router.host_sleep for the one rule. `transport_detail`
# = {"errno", "message", "chain"} for an error the proxy RAISED (no upstream response), so a
# connect failure names its mechanism (DNS, no route, refused); None elsewhere. `network_hold_ms` =
# awake time the upstream HELD a pre-write failure while the host looked offline (APEX_NETWORK_HOLD_S),
# 0.0 when it did not; `network_hold_end` = how it ended. Free text in transport_detail: local
# telemetry only, never folded into the reservoir (closed-vocabulary whitelist there).
TELEMETRY_SCHEMA_VERSION = 14

# A transport_detail message is capped: an exception string is not request text, but its size is
# not ours to choose.
TRANSPORT_DETAIL_MAX_CHARS = 200


def transport_detail(exc: BaseException) -> dict:
    """{"errno", "message", "chain"} for an exception the proxy raised on the way upstream.

    httpx wraps the OS error (ConnectError <- httpcore.ConnectError <- OSError/gaierror), so the
    errno sits on a cause, not on the top exception: walk __cause__/__context__ (bounded, cycle-safe)
    and take the first int errno. `chain` = the class names, outermost first."""
    chain: list[str] = []
    errno = None
    message = ""
    seen: set[int] = set()
    e: BaseException | None = exc
    while e is not None and id(e) not in seen and len(chain) < 6:
        seen.add(id(e))
        chain.append(type(e).__name__)
        e_errno = getattr(e, "errno", None)
        if errno is None and isinstance(e_errno, int):
            errno = e_errno
        if not message:
            message = str(e)
        # explicit cause first (httpx/httpcore chain with `raise ... from`); an implicit context only
        # when not suppressed — it can be an unrelated exception that was being handled
        e = e.__cause__ if e.__cause__ is not None else (None if e.__suppress_context__ else e.__context__)
    return {"errno": errno, "message": message[:TRANSPORT_DETAIL_MAX_CHARS], "chain": chain}


class HostWakeClock:
    """Sees the host wake from sleep: the wall clock keeps running while the host sleeps, the
    monotonic clock does not (macOS mach_absolute_time, Linux CLOCK_MONOTONIC). So a growth of
    (wall - monotonic) by more than JUMP_S between two samples = the host slept in between, and the
    wake is placed at the later sample. Sampled on every emit and on the ~15 s heartbeat, so a
    wake is seen at most one heartbeat late. A forward NTP step > JUMP_S reads as a wake (rare).
    The age is AWAKE time on the monotonic clock: a wall-clock step after the wake can not move it
    (cross-validation: a backward step pinned a wall-based age at 0 for hours)."""

    JUMP_S = 5.0

    def __init__(self, wall=time.time, mono=time.monotonic) -> None:
        self._wall, self._mono = wall, mono
        self._offset = wall() - mono()
        self._last_wake_mono: float | None = None

    def sample(self) -> None:
        offset = self._wall() - self._mono()
        if offset - self._offset > self.JUMP_S:
            self._last_wake_mono = self._mono()
        self._offset = offset  # follow every step (a backward NTP step must not hide the next wake)

    def age(self) -> float | None:
        """Seconds since the last seen wake (sampled now), or None when none was seen."""
        self.sample()
        if self._last_wake_mono is None:
            return None
        return round(max(0.0, self._mono() - self._last_wake_mono), 3)


# One clock per process: the writer samples it (emit, heartbeat), the upstream reads it (network hold).
HOST_WAKE_CLOCK = HostWakeClock()

# Default endpoint label. The handlers OVERRIDE this per request from `Upstream.endpoint_id(client)`
# (anthropic for the Anthropic wire, openai for codex) — this default is only the fallback for an
# event constructed without a handler (e.g. `start()` before routing). A real endpoints table
# (A-Proto) replaces the derivation with a lookup on the resolved endpoint profile.
ENDPOINT_ID = "anthropic"


@dataclass
class TransformRecord:
    name: str
    block_hash: str
    orig_tokens: int
    out_tokens: int
    fidelity_class: str
    offloaded_ms: float


@dataclass
class TelemetryEvent:
    # identity
    ts: float
    apex_version: str
    request_id: str | None
    session_id: str | None
    turn: int
    epoch_id: str | None
    client: str
    model_requested: str | None
    model_resolved: str | None
    stratum: str
    # endpoint the wire was reached through — set per request by the handler from the resolved
    # upstream (anthropic | openai). Attribution substrate: shadow-era data is endpoint-labeled from
    # line one, so a later multi-endpoint world can bucket it without re-collecting. See ENDPOINT_ID
    # for the derivation.
    endpoint_id: str = ENDPOINT_ID
    # schema version — first field a consumer checks (TUI refuses on an unknown version)
    schema_version: int = TELEMETRY_SCHEMA_VERSION
    # agent_id — sub-agent (Task) requests carry `x-claude-code-agent-id` (P0.2, 20/20 captures);
    # the freeze/CCR key is (session_id, agent_id), so sub-agent traffic must be attributable apart
    # from the main stream. None for main-session requests.
    agent_id: str | None = None
    # matcher outcome ("unwired" until the matcher joins the request path — see MatcherEvent).
    # "error" (v6) means the matcher was consulted but THREW (fail-open returned None); the
    # exception class is in matcher_error. This is distinct from "unwired" (not consulted).
    matcher_event: MatcherEvent = "unwired"
    # matcher_error (v6) — the exception class name when the matcher threw (e.g. "OperationalError"
    # from a schema-drift `no such column`), else None. Makes a session-identity OUTAGE visible in
    # telemetry instead of hidden behind a "unwired" that also means "not consulted".
    matcher_error: str | None = None
    # tokens
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # cache-safety
    bust: bool = False
    bust_cause: BustCause = "none"
    # transforms / guard / ccr
    transforms: list[TransformRecord] = field(default_factory=list)
    frontier_rerenders: int = 0
    guard_fired: bool = False
    guard_action: GuardAction = "none"
    ccr_retrievals: int = 0
    # timing / health
    ttft_ms: float = 0.0  # time from request arrival to FIRST byte streamed back to the client
    # t_upstream_ttfb_ms — time from issuing the upstream send to the upstream's first byte, taken
    # AROUND the upstream call (not inside it). Distinct from ttft_ms (which includes apex's own
    # pre-forward work + the upstream wait): the perf panel needs upstream latency separated from
    # apex-added latency to attribute a slow request. 0 until the first upstream byte arrives.
    t_upstream_ttfb_ms: float = 0.0
    apex_added_ms: float = 0.0
    # upstream_error_wait_ms — on the upstream-raise error path (send_stream throws, e.g. a read
    # timeout), how long apex waited on the upstream BEFORE it failed. Kept SEPARATE from
    # apex_added_ms so a 600s read-timeout is attributed to the upstream, not billed to apex (whose
    # own cost stays pre_forward_ms). 0 on success and on the mid-stream error path (there ttfb_ms
    # already captured the wait). A latency panel reads apex_added_ms for apex cost, this for the
    # upstream-failure tail. See the the reference window finding: 42/127 errors showed ~600_000ms mis-billed.
    upstream_error_wait_ms: float = 0.0
    # connect-retry accounting (v6): how many times send_stream retried a ConnectError (v8: or a fast
    # read/TLS error on a completion endpoint) before this
    # row resolved, and the total backoff apex SLEPT (already billed into apex_added_ms, not
    # upstream latency — see F4). 0/0.0 on the common no-retry path. A recovered-after-retry request
    # is otherwise indistinguishable from a clean one; these make flaky-upstream recovery provable.
    connect_retries: int = 0
    connect_backoff_ms: float = 0.0
    is_error: bool = False
    # error_cause — WHY a row errored, provable not inferred (v5). Upstream-raise path: the exception
    # class name (`ReadTimeout`, `ConnectError`, `PoolTimeout`, ...). Response path: `http_<status>`
    # for any status >= 400 (so a 429 rate-limit is captured even though it does NOT set is_error,
    # which triggers only on >= 500). None on clean success. This is the field that distinguishes a
    # concurrency/pool problem from an upstream rate-limit from a timeout — the prerequisite for any
    # targeted guard.
    error_cause: str | None = None
    # upstream_rejected (v8) — the upstream RESPONDED with a status >= 400 (4xx or 5xx). Orthogonal to
    # is_error (>=500 / raise / mid-stream only): a 429 is upstream_rejected=True, is_error=False.
    # False on success AND on the upstream-raise path (no response existed — see error_cause there).
    upstream_rejected: bool = False
    # error_detail (v7) — WHAT the provider said when it rejected the request, for any status >= 400:
    # {"body": <bounded decoded error envelope>, "headers": {<rate-limit/retry headers>}}. None on
    # clean rows AND on the upstream-RAISE path (no response ever existed there — `error_cause` alone
    # carries that case). This is what turns an `http_429` cluster from "rate-limited, somehow" into a
    # named ceiling with a `retry-after`. Body capture is capped (usage.ERROR_BODY_CAP_BYTES) and
    # marked when truncated, so a telemetry row can't balloon and a consumer can't mistake a clipped
    # envelope for a whole one.
    error_detail: dict | None = None
    # cache_key_rewrite (v9) — set when the opt-in stable Codex prompt_cache_key replaced the
    # client's key on the forwarded body ({"from": "client", "key": "apex:<head>:<shard>"}); None when
    # the request was forwarded byte-identical (the default, and every non-Responses request).
    cache_key_rewrite: dict | None = None
    # content_encoding — the response Content-Encoding the usage scanner saw (gzip/br/identity/...).
    # None when unset (non-shadow line, or no header). Logged so a `usage=null` row is attributable
    # to its encoding: the pre-registered acceptance test joins this against usage-present to
    # prove/refute that the ~16.7% censoring was brotli (vs zstd or a non-SSE shape). See v3 note.
    content_encoding: str | None = None
    # shadow mode (M6b Stage A): the per-request decide() diff + provider-usage capture. `shadow`
    # is the byte-only prediction (ShadowReport.to_dict — cell keys, chosen transforms, predicted
    # BYTES saved, floor outcomes, bytes_by_class = R1's regressor X); `usage` is the provider's own
    # token accounting (ProviderUsage.to_dict — input/cache/output tokens = R1's regressand y). Both
    # None outside shadow mode, so a non-shadow line is byte-identical to before (asdict drops
    # nothing but stays null). Together they are the (X, y) pair R1 consumes from request one.
    shadow: dict | None = None
    usage: dict | None = None
    bytes_up: int = 0      # v10: request body bytes forwarded upstream
    bytes_down: int = 0    # v10: response body bytes streamed back (as received, encoded)
    retry_policy: str | None = None       # v11: configured retry policy ("ab" when randomised)
    retry_arm: str | None = None          # v11: retry action applied (immediate|wait|switch)
    retry_propensity: float | None = None  # v11: P(retry_arm) at assignment
    stop_reason: str | None = None  # v12: provider terminal reason, as received (bounded)
    refusal: bool = False           # v12: the provider refused (HTTP 200, so not an error)
    # v13: request arrival -> last byte to the client, or -> the error (same clock as ttft_ms)
    total_ms: float | None = None
    # v14: seconds since the host woke from sleep, set by TelemetryWriter.emit (None = no wake seen)
    host_wake_age_s: float | None = None
    # v14: {"errno", "message", "chain"} when the proxy raised before any upstream response
    transport_detail: dict | None = None
    # v14: awake ms from the start of the network hold to its end (its sleeps AND held attempts —
    # the sleeps also count in connect_backoff_ms); 0.0 when the request was not held.
    network_hold_ms: float = 0.0
    # v14: how the hold ended: recovered | offline (budget spent) | client_gone | upstream; None = no hold
    network_hold_end: str | None = None
    network_hold_reason: str | None = None  # sleep (clock jump) | dns (awake)

    @classmethod
    def start(cls, *, apex_version: str, client: str) -> TelemetryEvent:
        """Open an event at request arrival with sane defaults; fill the rest before emit."""
        return cls(
            ts=time.time(), apex_version=apex_version, request_id=None, session_id=None,
            turn=0, epoch_id=None, client=client, model_requested=None,
            model_resolved=None, stratum="unknown",
        )

    def record_retry_arm(self, stats: dict) -> None:
        """Copy the retry-action A/B assignment send_stream left in `stats` (v11). A request that
        never retried has none, and its three fields stay None."""
        if stats.get("retry_arm") is not None:
            self.retry_policy = stats.get("retry_policy")
            self.retry_arm = stats.get("retry_arm")
            self.retry_propensity = stats.get("retry_propensity")

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), ensure_ascii=False)


class TelemetryWriter:
    """Append-only jsonl sink. One line per request; fail-open (never break the proxy).

    Two line shapes, both carrying `schema_version` so a consumer (the TUI) can tell them apart and
    detect drift:
      - a request event (`TelemetryEvent.to_json`), the common case;
      - a HEARTBEAT (`{"ev":"hb", ...}`), emitted on a timer by the app lifespan so an IDLE proxy is
        visibly alive rather than indistinguishable from a dead one. Carries running counters so a
        consumer that started mid-stream can still show totals.

    ROTATION (documented so the TUI survives it — Step 3 hint 4): this writer appends to a single
    file; size-based rotation (rename `telemetry.jsonl` → `telemetry.jsonl.1` at ~64 MB, reopen) is
    an operator/deploy concern, NOT done on the hot path here. A consumer MUST handle reopen on an
    inode change; `rotate_if_large()` is provided for a caller (the lifespan tick) to invoke off hot
    path. The proxy never blocks a request on rotation.
    """

    ROTATE_BYTES = 64 * 1024 * 1024  # 64 MB — rename + reopen threshold (operator-invoked)
    # Rotated generations are append-only: each rotation renames the live file to `.<N>`, N = highest existing
    # + 1, so a HIGHER number is NEWER and no file is ever renumbered or overwritten. Before 2026-10-12 rotation
    # did `replace(.1)`, silently destroying the previous `.1` (the 09-27..09-30 rows were lost); a first fix
    # that shifted `.k -> .k+1` needed a staging step whose crash recovery could itself drop history
    # (cross-validation), so the renumbering was removed. A pre-existing `.1` simply becomes the oldest
    # generation. The KEEP newest generations are kept (20 x 64 MB ~ 1.3 GB, ~6 months at today's volume);
    # override APEX_TELEMETRY_KEEP (>= 1).
    DEFAULT_KEEP = 20

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        try:
            self.KEEP = max(1, int(os.environ.get("APEX_TELEMETRY_KEEP", self.DEFAULT_KEEP)))
        except (TypeError, ValueError):
            self.KEEP = self.DEFAULT_KEEP
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # lightweight running counters for the heartbeat (a dead proxy emits nothing; a live-idle
        # one emits heartbeats with unchanging counters — the TUI shows "alive, 0 rpm").
        self.requests = 0
        self.errors = 0
        self.wake_clock = HOST_WAKE_CLOCK  # v14: host_wake_age_s, one clock for every emit path

    def emit(self, event: TelemetryEvent) -> None:
        self.requests += 1
        if event.is_error:
            self.errors += 1
        try:
            event.host_wake_age_s = self.wake_clock.age()
        except Exception:  # noqa: BLE001 — a clock read must never drop a telemetry row
            pass
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(event.to_json() + "\n")
        except OSError:
            pass  # telemetry must never take down the data plane

    def heartbeat(self) -> None:
        """Emit one heartbeat line (called on a ~15 s timer by the app lifespan). Fail-open."""
        try:
            self.wake_clock.sample()  # see a wake within one tick, even with no traffic
        except Exception:  # noqa: BLE001
            pass
        line = {
            "ev": "hb",
            "schema_version": TELEMETRY_SCHEMA_VERSION,
            "ts": time.time(),
            "requests": self.requests,
            "errors": self.errors,
        }
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(line, separators=(",", ":")) + "\n")
        except OSError:
            pass

    def _gens(self) -> list[int]:
        import re as _re
        pat = _re.compile(_re.escape(self.path.name) + r"\.(\d+)$")
        return sorted(int(m.group(1)) for q in self.path.parent.iterdir() if (m := pat.fullmatch(q.name)) and q.is_file())

    def rotate_if_large(self, prune: bool = True) -> None:
        """If the file exceeds ROTATE_BYTES, rename it to `.<highest+1>` (one rename: it happens or it doesn't),
        then delete the oldest generations beyond KEEP. A failed rename touches nothing; a failed prune only
        leaves extra files, retried next tick. Invoked off the hot path (lifespan tick), never from `emit`
        (which reopens by path, so the next write starts a fresh live file). Fail-open."""
        try:
            if not (self.path.exists() and self.path.stat().st_size >= self.ROTATE_BYTES):
                return
            gens = self._gens()
            target = self.path.with_name(f"{self.path.name}.{(gens[-1] if gens else 0) + 1}")
            if target.exists():  # never overwrite (single writer per file, so this is a should-not-happen guard)
                return
            self.path.replace(target)
            if prune:
                self.prune()
        except OSError:
            pass

    _prune_lock = threading.Lock()      # one prune at a time per process (tick thread vs caller)

    def prune(self) -> None:
        """Delete the generations beyond KEEP, each only after its rows are counted in the
        telemetry reservoir (`apex_router.telemetry_reservoir`).

        One rule for a generation the fold did not count (failed, or deferred by a busy store
        lock): it stays, unless more than 2 x KEEP generations exist; then the oldest goes, and a
        line on stderr names it. Disk use is bounded in every case. A short busy lock never reaches
        the cap: that takes about KEEP rotations (KEEP x 64 MB of new telemetry) without one
        successful fold. The fold reads and hashes a 64 MB file: the proxy runs this in a worker
        thread (`asyncio.to_thread`), never on the event loop. A second prune while one runs
        returns at once (it would only repeat work)."""
        if not self._prune_lock.acquire(blocking=False):
            return
        try:
            gens = self._gens()
            for i, n in enumerate(gens[:-self.KEEP]):
                gen = self.path.with_name(f"{self.path.name}.{n}")
                try:
                    from apex_router.telemetry_reservoir import fold_generation
                    got = fold_generation(gen)
                except Exception:  # noqa: BLE001 -- a fold bug must never break rotation
                    got = False
                if got is True:
                    gen.unlink(missing_ok=True)
                elif len(gens) - i > 2 * self.KEEP:
                    from apex_router.proxy_engine.logfmt import eprint
                    eprint(f"apex telemetry: {gen.name} deleted without a reservoir fold "
                           f"({got or 'failed'}; more than {2 * self.KEEP} generations)")
                    gen.unlink(missing_ok=True)
        finally:
            self._prune_lock.release()
