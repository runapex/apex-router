# W2 — model-call errors

## Scope and result

The read-only inventory covers main avenger sessions from 2026-12-08 through 2026-12-28 UTC.
It excludes filenames that contain `apexjob-`.
The work changes only this worktree.
It does not change live settings, restart the proxy, push, or merge.

Run the inventory from this checkout:

```sh
python3 scripts/w2_model_errors.py --sessions ~/.pi/agent/sessions/<avenger cwd slug> > /tmp/w2-inventory.json
```

The script prints every error text, its session line, retry evidence, and nearby proxy telemetry.
It does not print user prompts or tokens.

| Measurement | Result |
|---|---:|
| Failed assistant attempts | 78 |
| `stopReason: error` | 75 |
| `stopReason: aborted` | 3 |
| Retry preparation markers | 45 |
| Observed retry attempts | 44 |
| Main-session 502 dates | 11 |
| Main-session 502 attempts on 2026-12-15 | 8 |
| User prompts containing `retry` or `resume` | 13 |
| User prompts equal to `retry` or `resume` | 7 |

The brief's 78 count includes aborted attempts and successful recovery attempts.
It does not mean 78 turns ended permanently.
The 15-date and 15-attempt claims do not match this main-session scope.

## Pi retry classification

The installed Pi version is `1.5.0`.
`dist/core/agent-session.js:3058` delegates to `isRetryableAssistantError` after the context-overflow check.
The implementation is in Pi's `node_modules/@earendil-works/pi-ai/dist/utils/retry.js:205`.

It requires `stopReason: error` and a nonempty `errorMessage`.
It excludes billing, quota, subscription limits, and context overflow.
It matches load errors, rate limits, HTTP 429/500/502/503/504/520/524, network failures, timeouts, `terminated`, and premature stream endings.
A direct call to the installed classifier accepts all 46 transient attempts in this inventory.
It rejects all 26 auth failures and all six abort messages.

`dist/core/agent-session.js:3108` prepares bounded retries with exponential backoff.
A `context_edit` with `replacement: null` omits the failed attempt from the next model request.
A subsequent assistant message before a user message proves that another attempt starts.
An external job notification can also start another assistant call.
Thus, a next assistant message alone does not prove an automatic retry.

Live settings already set `retry.enabled: true`, `maxRetries: 5`, and `baseDelayMs: 5000`.
The default maximum delay caps the fifth wait at 60 seconds.
The six-attempt DNS sequence lasts approximately 138 seconds, including request times.

## Root cause by class

Telemetry joins use the same model and the nearest completion time within 0.25 seconds.
Client-timeout joins use the nearest request start within one second.
Some start joins have multiple candidates.
They provide temporal evidence, not request-ID identity.
Proxy elapsed time uses an awake clock, while session timestamps use wall time.
Host sleep can make completion timestamps differ by many minutes.

| Class and exact text | Count | Retry evidence | Cause and action |
|---|---:|---|---|
| `502 {"error":"apex upstream unreachable"}` | 24 | 23 observed retries; one exhausted attempt | 18 header stalls hit the 180-second limit. Six DNS failures bypassed the network hold. Fix DNS classification. |
| `Request timed out.` | 8 | Eight observed retries | Nearby request-start rows show wrapped DNS failures, recent wake, and `network_hold_end: client_gone`. Host sleep interrupts client requests. |
| `Anthropic stream ended before message_stop` | 3 | Three observed retries | The upstream stream ends without a terminal event. Proxy rows show bytes, no stop reason, and no transport exception. |
| `terminated` | 11 | Ten observed retries; one prepared retry has a user message next | Nine matched streams last 303–320 seconds. One has `midstream_ReadError`. One lacks a close telemetry match. |
| `Operation aborted` / `This operation was aborted` | 6 | No automatic retry | Three explicit aborted responses and three error responses carry cancellation text. Do not replay cancellation. |
| `API key auth failed for provider foundry: Failed to resolve API key for provider "foundry" from shell command: ~/.local/bin/az-token-cached https://cognitiveservices.azure.com` | 26 | No automatic retry | The client token command fails before an upstream request. Job notifications explain repeated calls without user prompts. This change does not repair auth. |

### DNS: confirmed root node

Session A lines 12135–12145 contain six consecutive 502 responses.
The first five have retry omission markers.
The last has no marker and the next user prompt says `retry`.

Proxy rows `telemetry.jsonl.7:20577`, `20578`, `20580`, `20582`, `20586`, and `20591` match these responses.
Each records two connect retries, no network hold, and this transport detail:

```json
{"errno":null,"message":"[Errno 8] nodename nor servname provided, or not known","chain":["ConnectError","ConnectError"]}
```

Wake ages range from 216.933 to 355.384 seconds.
The host wake window no longer covers these requests.
`_looks_offline` previously required a retained `gaierror`, a retained offline errno, or a recent wake.
The HTTP transport discarded the resolver exception type and retained only its text.
Thus, the proxy failed after three short connect attempts instead of entering its existing network hold.
Pi then exhausted its five retries while DNS still failed.
The records identify resolver failure, but not the external DNS outage's ultimate cause.

The fix recognizes three exact OS resolver message forms in `_looks_offline`.
It does not broaden arbitrary provider errors or connection refusal.
The completion-only path check and client-liveness checks remain unchanged.
The W2 follow-up below replaces the separate hold and header budgets.
No new retry occurs after response headers or body bytes reach the client.
The existing body-sent retry policy remains unchanged.

### Header stalls: already retryable

Both handlers create the generic 502 response when `send_stream` raises.
The response does not mean every failure is a connect failure.
For example, session A:8294 matches `telemetry.jsonl.6:53223`, with `HeaderTimeout` and `no response header in 180s`.
All 18 matched header stalls have an observed Pi retry.
Do not add proxy retries for these body-sent requests.
The upstream can already process a completion before the timeout.
The records do not identify why the upstream fails to send headers.

### Stream cuts and terminated streams

Session A:7305, A:11081, and A:19285 match streams without a terminal stop reason.
They last approximately 7.7, 17.1, and 24.7 seconds.
The proxy sees normal transport EOF, but the Anthropic parser rejects the incomplete protocol.
The upstream or gateway ends the stream early.
The records do not identify its internal cause.

Nine matched `terminated` streams last approximately five minutes and contain partial output.
Pi's `dist/core/http-dispatcher.js:77` sets both body and header idle limits from `httpIdleTimeoutMs`.
The documented default is 300000 milliseconds.
Live settings contain no override.
These durations support a client idle-timeout cause, but the logs do not retain the underlying Undici error.
This explanation remains probable, not confirmed for each stream.

Session A:19650 is different.
It matches `telemetry.jsonl.7:70154`, with `midstream_ReadError`, after approximately 4.5 seconds.
`~/.apex-router/logs/com.apex-router.serve.err:40658–40672` shows the failed body iterator and `httpx.ReadError`.
Its log time is `2026-12-22T16:55:16.118-08:00`, which matches the session's UTC time.
The proxy cannot safely replay output that already reached the client.

### Exact settings proposal — not applied

CAUTION: A longer idle limit also increases the wait for a real stalled stream.

After owner approval, test this settings fragment on one long-thinking call:

```json
{
  "httpIdleTimeoutMs": 600000,
  "retry": {
    "enabled": true,
    "maxRetries": 5,
    "baseDelayMs": 5000,
    "provider": {
      "timeoutMs": 600000,
      "maxRetries": 0
    }
  }
}
```

Keep provider retries at zero to prevent nested retries.
Do not disable timeouts or increase the agent retry count for this incident.
This proposal cannot repair gateway EOF, explicit cancellation, auth failure, or host sleep.
No settings proposal proves that all `terminated` errors disappear.

## Evidence index

All session files are under `~/.pi/agent/sessions/<avenger cwd slug>/`.
All telemetry files are under `~/.apex/`.
The inventory command prints exact timestamps and every individual text.
The following lines cover all 78 attempts without storing prompt content.

| Alias | Session |
|---|---|
| A | session started 2026-11-24 (local file name not published) |
| B | session started 2026-12-03 (local file name not published) |
| C | session started 2026-12-15 (local file name not published) |
| D | session started 2026-12-18 (local file name not published) |

| Class | Observed automatic retry: session lines | No observed automatic retry: session lines |
|---|---|---|
| 502 | A:8294,11299,12135,12137,12139,12141,12143,12213,12530,13685,14419,14677,16273,18662,18779,19046,19422,19530,20131,20894; B:622; D:294,1064 | A:12145 |
| Timeout | A:6668,6670,9096,11240,11991,13222,14235,17195 | None |
| Stream EOF | A:7305,11081,19285 | None |
| Terminated | A:7191,9355,9771,13489,16950,17271,18893,19650,19971; D:1026 | A:11854, with retry prepared |
| Abort | None | A:8465,11654,17509,20797; C:94; D:205 |
| Auth | None | A:6672,6674,6676,6678,6680,6682,6684,6686,11242,11244,11246,11248,11250,11252,11254,12147,13224,14237,14239,14241,14243,15465,15467,16235,16237,16239 |

## W2 proxy follow-up: P3-1, P3-2, P3-3

| Finding | Correction | Regression test |
|---|---|---|
| P3-1: mistyped host waits 180 s | Hold DNS failures only after response headers prove that host resolved in this process. Unknown hosts fail immediately. | Raw and wrapped DNS failures send one attempt without a hold. |
| P3-2: hold plus headers exceeds pi's idle limit | Share one 270 s budget across normal retries, hold delays, and header waits. Each attempt uses the remaining time. | A 165 s hold leaves 105 s for headers. Stalled headers end at 270 s. |
| P3-3: awake DNS hold counts as sleep | Write `network_hold_reason`: `sleep` for a recent wake clock jump, or `dns` for an awake hold. | Both handlers serialize the reason. Awake DNS rows do not count as sleep. |

Successful response headers populate a process-local host set.
The proxy does not add DNS lookups or retain host history across process starts.
Unknown DNS hosts fail immediately even during the wake window.
The configured hold still has its existing 240 s maximum.
The shared deadline limits the complete pre-header request, including client-liveness probes.
The deadline ends when upstream response headers arrive.
It does not change response-body streaming or permit stream replay.
Legacy telemetry rows without a reason keep their previous classification.
The proxy stays running during this change.
No push, merge, or live settings change occurs.

### Follow-up validation

| Command | Exit | Result |
|---|---:|---|
| `APEX_TEST_PYTHON=~/dev/apex-router/.venv/bin/python PYTHONPATH=src scripts/test.sh tests/proxy_engine/test_network_hold.py -q` before the correction | 1 | Five new regression failures; 29 passed. |
| `APEX_TEST_PYTHON=~/dev/apex-router/.venv/bin/python PYTHONPATH=src scripts/test.sh tests/proxy_engine tests/test_w2_model_errors.py -q` after the correction | 0 | 782 passed; one skipped. One existing Starlette deprecation warning. |
| `git diff --check` | 0 | No whitespace errors. |

The X2 independent review used `claude -p --tools '' --no-session-persistence` with the source and test diff.
The review reached its 180 s command limit without a result.
Independent review remains open.
Remote CI remains open because this task prohibits a push.

## Tests and open work

The wrapped-DNS regression fails before the implementation change.
The test reproduces the recorded exception text and missing resolver cause after the wake window.
The fix also keeps refusal, disabled holds, file endpoints, disconnected clients, and bounded holds unchanged.
The inventory tests distinguish external continuations from retries and keep prompt text out of output.

| Command | Exit | Result |
|---|---:|---|
| `PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest tests/proxy_engine/test_network_hold.py -q` before the fix | 1 | Five new failures; 24 passed. The live isolation guard also reports concurrent job writes. |
| `PYTHONDONTWRITEBYTECODE=1 scripts/test.sh tests/proxy_engine/test_network_hold.py tests/proxy_engine/test_upstream_connect_retry.py tests/proxy_engine/test_upstream_transport_retry.py tests/proxy_engine/test_upstream_header_timeout.py tests/test_w2_model_errors.py -q` | 0 | 79 passed. |
| `PYTHONDONTWRITEBYTECODE=1 scripts/test.sh -q` | 0 | 4632 passed, six skipped, 35 subtests passed. One existing Starlette deprecation warning. |
| `node --test integrations/pi/tests/*.test.ts` | 0 | 481 passed. |
| `python3 scripts/w2_model_errors.py --sessions ~/.pi/agent/sessions/<avenger cwd slug> > /tmp/w2-inventory.json` | 0 | 78 attempts; 44 observed retries; all 24 502 responses have nearby proxy evidence. |
| Direct installed Pi classifier call through `node --input-type=module` | 0 | 46 transient attempts classify as retryable. Auth and abort messages classify as non-retryable. |
| `git diff --check` | 0 | No whitespace errors. |

Use `scripts/test.sh` for Python tests on a live development host.
It supplies a temporary HOME without weakening the isolation guard.
Direct pytest also passes all 77 targeted proxy tests after the fix.
Its exit remains one because unrelated live jobs change their files during the test.

The task class is X2.
The original worker had no independent review tool that met the read-only live-state restriction.
The normal `apex-router xval` wrapper writes live review state and uses the live proxy.
The follow-up review above also leaves independent review open.
No remote CI runs because the task prohibits a push.
Live rollout and settings testing remain open.
