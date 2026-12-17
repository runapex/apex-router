# RUNBOOK — pi integration (per-task model/family switching)

Wire the [pi](https://github.com/earendil-works/pi) coding agent to apex-router so
that pi can **switch model and family per task**, and so every frontier/Kimi turn
flows through the apex-router measuring proxy while local turns go straight to
ollama.

There are two layers, usable independently or together:

| Layer | File | What it does |
|-------|------|--------------|
| **Proxy wiring** | `integrations/pi/models.json` | Points pi's `anthropic` + `moonshotai` providers at the apex-router proxy (`:8788`). pi always speaks its normal API; apex-router measures and can re-route underneath. |
| **Per-task router** | `integrations/pi/apex-route.ts` | A pi extension that switches the active model per task, by inline cue (`>>local …`) or sticky command (`/apex-route …`). |

## 1. Prerequisites

- pi installed (`pi --version`).
- The apex-router proxy running and healthy:
  ```bash
  apex-router serve            # starts the measuring proxy on :8788
  curl -s localhost:8788/status
  # {"status":"ok",...,"posture":"measure-only",...}
  ```
- ollama running with at least one Ornith tier pulled (for `>>local`):
  ```bash
  curl -s localhost:11434/api/tags | jq '.models[].name'
  ```

## 2. Install the proxy wiring

Merge the `providers` block from `integrations/pi/models.json` into
`~/.pi/agent/models.json` (create it if absent). If you have no other custom
providers you can copy the file wholesale:

```bash
cp integrations/pi/models.json ~/.pi/agent/models.json
```

Overriding only the `baseUrl` of the built-in `anthropic` and `moonshotai`
providers keeps pi's full model catalogue but sends the traffic through the
proxy. `~/.pi/agent/models.json` reloads whenever you open `/model` — no restart.

Verify pi sees the proxied models:

```bash
pi --list-models | grep -E 'anthropic|moonshotai'
```

## 2b. GPT on a ChatGPT subscription through the proxy (optional)

Do this to measure GPT turns: proxy telemetry, mesh `pressure` and `errors15m`.
pi sends `openai-codex` requests to `<baseUrl>/codex/responses` (default base:
`https://chatgpt.com/backend-api`). The proxy forwards `upstream + path` unchanged.

1. Start the proxy with the ChatGPT backend as its OpenAI upstream:
   ```bash
   APEX_OPENAI_UPSTREAM=https://chatgpt.com/backend-api apex-router serve
   ```
2. Add a `baseUrl` to the `openai-codex` provider in `~/.pi/agent/models.json`. Keep any `modelOverrides`:
   ```json
   "openai-codex": { "baseUrl": "http://127.0.0.1:8788" }
   ```
3. Set `"transport": "sse"` in `~/.pi/agent/settings.json`. The proxy does not relay WebSockets.
4. Run one pi turn on a GPT model. Then make sure the proxy logged it:
   ```bash
   grep -c '"client": *"codex"' ~/.apex/telemetry.jsonl
   ```

CAUTION: This upstream applies to all OpenAI-wire traffic of this proxy. A Codex CLI on an
API key (`api.openai.com`) cannot share it. Codex CLI on a ChatGPT login can: use a custom
provider with `base_url = "http://127.0.0.1:8788/codex"` and `requires_openai_auth = true`.

The ChatGPT login token goes through the proxy in the `Authorization` header. The proxy
forwards it and does not log it. Bind the proxy to `127.0.0.1` only (the default).

## 3. Install the per-task router extension

```bash
pi install ~/.apex-router/integrations/pi/apex-route.ts     # persists in settings
# or, ad hoc for one session:
pi -e ~/.apex-router/integrations/pi/apex-route.ts
```

### Use it

**Inline cue** — prefix a single message with `>>`; only that task runs on the
family, and the prefix is stripped before the model sees it. (`>>` is used
rather than `@` because pi reserves `@` for file mentions.)

```
>>local    fix this flaky test           # active local family (ollama, no proxy hop)
>>kimi      summarise this diff           # Kimi K2 (via the apex proxy)
>>frontier  design the migration plan     # Claude Sonnet alias (medium effort)
>>deep      audit this for race hazards   # Claude Opus alias (high effort)
>>haiku     grep and summarise these files # Anthropic light tier (no effort knob)
>>sonnet    explore this subsystem         # Anthropic mid tier (medium effort)
>>opus      review this implementation     # Anthropic heavy tier (high effort)
>>fable     refute this load-bearing proof # Fable reasoning ceiling (max effort)
>>gpt-luna  locate the config loader       # GPT-5.6 Luna (Codex)
>>gpt-terra implement a feature           # GPT-5.6 Terra (Codex)
>>gpt-sol   audit a concurrency design    # GPT-5.6 Sol (Codex)
>>review    cross-validate this diff      # GPT-6.1 Sol via foundry-gpt, or openai-codex on a subscription setup
```

**Sticky switch** — changes the active model until you change it again:

```
/apex-route            # list families + show the active model
/apex-route local      # switch and stay there
```

The active family shows in the status bar (`⟿ local`).

### Customise the family table

Families resolve from the **shared model registry** `~/.apex-router/models.json` — the
same file codeqa's tier_router and `/learn` read, so a tier bump moves every component.
A family pins `{"provider","id"}`, references a tier `{"provider","tier"}` (resolved via
the registry's `tiers` map, optionally with `"effort"`), or — for `local` — follows the
ACTIVE ornith tier (`{"source":"ornith.env"}`, so `>>local` never loads a second tier).
The Anthropic families follow the model-routing policy: `haiku` is the light,
mechanical tier (and receives no unsupported effort field), `sonnet` is mid/medium,
`opus` is heavy/high, and `fable` is the max-effort ceiling for exceptional pure
reasoning. `frontier` and `deep` remain compatibility aliases for `sonnet` and `opus`.
Routine independent cross-validation uses `review` — GPT-6.1 Sol, a different vendor than
the Claude families that write the code, so author and reviewer can disagree. `opus`/`deep`
stay the heavy Claude tier; Fable is opt-in when a review is explicitly escalated or
genuinely load-bearing.

The Claude families (and `/learn`) use pi's `foundry` provider: ids are Azure deployment
names, built as `provider_id_prefix[provider]` + the tier id (`it-entra-claude-sonnet-5-5`).
Each id must have an entry under `providers.foundry.models` in `~/.pi/agent/models.json`,
including `it-entra-claude-fable-5-2` (Fable moved from `anthropic` to `foundry` with 5.2).

Fable 5.2 binds each signed thinking block to the conversation prefix. After a compaction the
prefix changes, and every request fails with `400 Invalid signature in thinking block. The block is
bound to a different conversation`. pi sends `thinking.block_binding.prefix_mismatch_behavior:
"drop_block"` only when the model has `compat.supportsMidConvoEffort: true`. The provider header
`anthropic-beta: context-1m-2025-08-07` replaces all automatic betas, so the model entry must name
the two betas itself:

```json
{ "id": "it-entra-claude-fable-5-2", "name": "Claude Fable 5.2 (foundry)", "reasoning": true,
  "input": ["text", "image"], "contextWindow": 400000, "maxTokens": 128000,
  "cost": { "input": 10, "output": 50, "cacheRead": 0.25, "cacheWrite": 12.5 },
  "compat": { "forceAdaptiveThinking": true, "supportsMidConvoEffort": true },
  "headers": { "anthropic-beta": "context-1m-2025-08-07,mid-conversation-output-config-2026-07-01,thinking-binding-controls-2026-08-01" },
  "thinkingLevelMap": { "off": null, "xhigh": "xhigh", "max": "max" } }
```

Opus 5.5 and Sonnet 5.5 do not bind thinking blocks (probe 2026-11-24) and need no change.
`review` uses a second provider, `foundry-gpt`, for Azure GPT through the proxy's
`/gpt5/openai` path. Add it to `~/.pi/agent/models.json`:

```json
"foundry-gpt": {
  "baseUrl": "http://127.0.0.1:8788/gpt5/openai",
  "api": "azure-openai-responses",
  "apiKey": "!az account get-access-token --resource https://cognitiveservices.azure.com --query accessToken -o tsv",
  "authHeader": true,
  "models": [{ "id": "it-entra-gpt-6.1-sol", "name": "GPT-6.1 Sol (foundry)", "reasoning": true,
               "input": ["text", "image"], "contextWindow": 272000, "maxTokens": 128000,
               "cost": { "input": 15, "output": 60, "cacheRead": 1.5, "cacheWrite": 0 },
               "thinkingLevelMap": { "off": null, "minimal": null, "max": null } }]
}
```

The gateway 404s on pi's default Azure `api-version` (`v1`), so pin the one Codex uses in
`~/.pi/agent/auth.json`:

```json
"foundry-gpt": {
  "type": "api_key",
  "key": "!az account get-access-token --resource https://cognitiveservices.azure.com --query accessToken -o tsv",
  "env": { "AZURE_OPENAI_API_VERSION": "2025-04-01-preview" }
}
```

Check: `pi -p --model foundry-gpt/it-entra-gpt-6.1-sol --thinking low "say pong"`.

**Subscription setup (no Foundry).** On a machine where Claude runs on a Claude Pro/Max
subscription (OAuth) and GPT on a ChatGPT/Codex subscription, pi cannot use the Claude
families: Anthropic bills a third-party client's subscription OAuth to extra usage and
rejects the request with `400 … Third-party apps now draw from your extra usage` when none
is available. Claude stays in Claude Code; pi's Claude-named families move to `openai-codex`.
Merge `integrations/pi/registry-overlay.subscription.json` into `~/.apex-router/models.json`,
replacing each family whole (a plain deep merge, `jq '.[0] * .[1]'`, leaves the old `tier` next
to the new `id`; the `id` wins, but the leftover is misleading):

```bash
cd ~/.apex-router && cp models.json models.json.bak
jq -s '.[0] as $b | (.[1] | del(._comment)) as $o | ($b * $o)
       | .pi_families = (($b.pi_families // {}) + $o.pi_families) | .learn = $o.learn' \
  models.json.bak integrations/pi/registry-overlay.subscription.json > models.json
```

A legacy `~/.apex-router/pi-routes.json` still wins per family — move it aside if it pins
`anthropic`.


| family | model (openai-codex) | effort |
|---|---|---|
| `haiku` | gpt-5.6-luna | low |
| `sonnet`, `frontier` | gpt-5.6-terra | medium |
| `opus`, `deep` | gpt-5.6-sol | high |
| `fable` | gpt-6.1-sol (272k ctx, not 1M) | xhigh |
| `review` | gpt-6.1-sol | high |
| `/learn` | validate gpt-5.6-terra, explain gpt-5.6-sol | — |

`>>auto` follows the same remap: a tier id from `resolve` (e.g. `claude-sonnet-5-5`) is sent
through that tier's family. The overlay keeps `tiers` on the Claude ids — Claude Code,
codeqa and route conformance still read them. An overlay family that pins an `id` replaces a
default `tier` (it no longer deep-merges into it). Check:
`pi -p --model openai-codex/gpt-6.1-sol --thinking low "say pong"`.

Outcome logging on this setup: the extension logs each pi turn with the model that ran as
`--start-tier` (e.g. `gpt-5.6-terra`) and the cued family as `--family` (e.g. `sonnet`). The
tier comes from the model, not the family name, so these rows land in the GPT tiers
`gpt-luna` < `gpt-terra` < `gpt-sol` < `gpt-sol-6.1`, never in a Claude tier. `route-readout`
and `route-join` show them as indented per-tier rows under each task type. The headline
per-task-type rate, which `route-advise` prices at Claude cost, leaves them out. Escalation
is ranked within one family only: a row that asked for a Claude tier and ran on GPT, or the
other way round, is marked `cross_family` and is left out of every rate. `route-check` does
not count a remapped family as drift: the extension checks the resolved id against the
family's id, and a pi row recorded without a verdict is checked against the family's id in
the active `models.json`.

The `gpt-*` families use Pi's `openai-codex` provider: `gpt-luna` (low
reasoning), `gpt-terra` (medium), and `gpt-sol` (high). They use the existing Codex
provider directly; they are not sent through the Anthropic/Kimi measuring proxy.

Per-family overrides without touching the registry still work via
`~/.apex-router/pi-routes.json` (back-compat overlay):

```json
{
  "frontier": { "provider": "anthropic",  "id": "claude-sonnet-4-6" }
}
```

Keep explicit `id` values in sync with `pi --list-models`.

#### Declaring a machine-local family (`local_families` overlay)

The `>>local` family resolves to whichever entry `LOCAL_FAMILY` names in the
`local_families` section of `~/.apex-router/models.json`. Ornith ships as the
default, but you can declare any ollama-served model here without touching source.

**Shape** (`~/.apex-router/models.json` fragment):

Add only the *new* family — the committed `ornith` family (with its measured tier
sizes) is already present and is merged under your overlay, so do **not** redeclare
it here. The bare-string form below is a convenience shorthand for `{"api_model": …}`;
it carries no `weights_gb`, so a shorthand tier is treated as unknown-size and skips
the RAM fit-check. Give a `weights_gb` (object form) for any tier you want the
capacity gate to guard.

```json
{
  "local_families": {
    "mymodel": {
      "small": "mymodel:8b-q4",
      "large": { "api_model": "mymodel:27b-q4", "weights_gb": 18 }
    }
  }
}
```

**Selection** — `~/.apex-router/ornith.env` pins the active family and tier:

```
LOCAL_FAMILY=mymodel
ORNITH_TIER=small
ORNITH_API_MODEL=mymodel:8b-q4
```

Switch via `apex-router ornith-tier --family mymodel small` (writes `ornith.env`
and restarts the Ornith launchd consumers (`com.ornith.worker`, `com.ornith.overnight`)).
Those units read `ornith.env` at startup — no plist edits required.

### Beyond switching

- `>>auto <task>` — `apex-router resolve` classifies the task and picks the model
  (adaptive core; static floor until gate cells promote).
- **Per-family effort** — a family's `"effort"` in the registry is applied through
  Pi's thinking-level API per request: `output_config.effort` for Anthropic and
  `reasoning_effort` for OpenAI/Codex (the cache-free output-cost dial).
- **Session attribution** — the extension adds `x-claude-code-session-id` (pi's session
  id) to every proxied request, so per-session cost reports include pi traffic.
- **Escalation auto-log** — a one-shot `>>cue` turn logs ok/escalated to `route-log`
  (observable failure only: provider error or empty answer).
- `/apex-offload codegen <spec> --tests <file>` — queue a gated-codegen job on the
  local tier (the lane that books frontier savings when tests pass).
- `apex-ground` (separate extension) — runs the deterministic grounding oracle on every
  assistant message that cites `file:line`; warns on STALE citations.

## 3b. STE format, hang guard and sub-agents

`install.sh --pi-integration` installs three more extensions. Each one is independent.

| Extension | Function | Off |
|---|---|---|
| `apex-ste.ts` | Adds the ASD-STE100 rules to the system prompt (see `docs/STE.md`). `/ste` shows them. | `APEX_STE=0` |
| `apex-hangguard.ts` | Changes bash calls that can hang (see below). Log: `~/.apex-router/pi-hangguard/YYYY-MM-DD-<pid>.jsonl` (no command text, 14 days). | `APEX_HANGGUARD=0`, or `# apex-hangguard: off` in one command |
| `apex-agents.ts` | Tools `agent_spawn`, `agent_status`, `agent_wait`, `agent_cancel`, `agent_result`, and `/agents`. | remove the package |

Hang guard rules:

1. A bash call with no timeout gets 600 s (`APEX_PI_BASH_TIMEOUT`).
2. `codex exec`, `apex-router xval`, `claude -p` and `pi -p` get `< /dev/null` if they have no stdin.
3. `ssh` and `scp` get `-o BatchMode=yes -o ConnectTimeout=15`.
4. The guard blocks `sleep N` (N > 120) while a sub-agent job runs. Use `agent_wait` for a job and `wait_until` for a build, a deploy or a box.

The guard changes the command text only when it understands the full command (quotes balance, no heredoc).
A replay over 14,659 old bash calls changed 43 commands. `bash -n` accepts all 43.

Sub-agents:

1. `agent_spawn` starts `pi --mode json -p` in the background and returns a job id at once.
2. When the job ends, the parent gets an `apex-agent-done` message and starts a new turn.
3. In `-p` mode no message can arrive after the run ends. The tool result tells the model to call `agent_wait`.
4. Each job ends in one state: `done`, `failed`, `killed`, `timed_out(idle)`, `timed_out(wall)` or `killed(cost)`.
5. Job files are in `~/.apex-router/pi-jobs/<id>/`: `meta.json`, `events.jsonl`, `result.md`, `stderr.log`.
6. Limits: 4 jobs at a time (`APEX_AGENT_CAP`), 2 at AMBER pressure, 0 at RED (the jobs wait in a queue).
7. A sub-agent cannot start a sub-agent (`APEX_AGENT_MAX_DEPTH=1`).
8a. Rate limits (429): after a 429 in any job, new jobs start one at a time for 2 minutes. A job that pi retried and that recovered ends as `done`. A job that stays limited ends as `failed (rate limited (429) …)` with the resume command.
8b. pi's default retry (2 s, 4 s, 8 s) is shorter than Azure's 60 s output-token window. Set `"retry": {"enabled": true, "maxRetries": 5, "baseDelayMs": 5000}` in `~/.pi/agent/settings.json` (155 s in total).
8. Agents: `scout`, `worker`, `reviewer`, `xval` (Codex review). Add more in `~/.pi/agent/agents/*.md`.

After an install or an update, run `/reload` in each open pi session.

### wait_until

The extension `apex-wait.ts` adds the tool `wait_until`. The tool waits for a condition with no model calls.
A sleep loop in bash costs one model call for each poll. On 818 worker jobs, wait and poll briefs were 35 % of the cost.

Use:

1. Write a shell check that exits 0 when the condition is true. Example: `curl -fsS http://box:8443/health`.
2. Optional: set `pattern` to a regular expression. The output (stdout and stderr) must also match it.
3. Call `wait_until` with `command`, and optional `pattern`, `interval_s`, `timeout_s`, `check_timeout_s`.
4. Read the result: the state (`met`, `timeout`, `aborted`), the number of checks, the time, and the last 2,000 characters of the last output.
5. Use `agent_wait` for a sub-agent job. Do not use `wait_until` for it.

Limits:

| Parameter | Default | Range | Note |
|---|---|---|---|
| `interval_s` | 30 | 10 to 600 | Time between the end of one check and the start of the next check. |
| `timeout_s` | 1800 | 10 to 3300 | Time limit for the full wait. 3300 s (55 minutes) keeps the 1-hour prompt cache. |
| `check_timeout_s` | 60 | 1 to 600 | Time limit for one check. The last check gets at least 10 s, so a wait can pass `timeout_s` by up to 10 s. |

A value out of range is set to the nearest limit, and the result shows a note. A wrong type, an empty command or a bad regular expression stops the call with an error.

Behaviour:

1. One check runs at a time. The check runs as `bash -c` in the session folder, in its own process group, with stdin closed.
2. On a check time-out or an abort (Esc), the tool sends SIGTERM to the process group, and SIGKILL after 2 s.
3. A check that times out counts as "not met". The wait continues.
4. After each check, and every 60 s during a long check, the tool sends a progress update.
5. In `pi --mode json` each update is a `tool_execution_update` line in `events.jsonl`. A parent job does not count the wait as idle.

CAUTION: A process that leaves the process group (`setsid`, a daemon) stays alive after a time-out or an abort. Stop it in the check command.

Add the extension:

1. Open `~/.pi/agent/settings.json`.
2. Add `"../../dev/apex-router/integrations/pi/apex-wait.ts"` to the `packages` list, after `apex-agents.ts`.
3. Run `/reload` in each open pi session, or start pi again.
4. To test it once without a change of the settings, run `pi -e ./integrations/pi/apex-wait.ts`.

### Route arms (A/B)

The owner approved an A/B test of the child model. `agent_spawn` picks a route arm before it starts the job.
The code is in `integrations/pi/lib/routearm.ts`. Price ratio classes: sonnet 1, opus 2, fable 4 (cache read: 1, 2, 2).

Rules (the first rule that matches applies):

| Rule | Condition | Arm | Model |
|---|---|---|---|
| a | agent kind is `xval` | `none` | no change |
| b | `APEX_ROUTE_AB=0` | `off` | no change |
| c | the caller or the agent definition sets `model` or `provider` | `explicit` | no change |
| d | the parent provider is not `foundry` | `inherit-other` | no change |
| e | agent `scout` | `scout-sonnet` (50 %) or `scout-inherit` | `it-entra-claude-sonnet-5-5`, thinking `medium` unless the caller sets it |
| f | agent `worker` and the task names a test command | `worker-sonnet-test` (50 %) | `it-entra-claude-sonnet-5-5`, thinking unchanged |
| g | agent `worker` or `reviewer` and the parent model is fable | `<agent>-opus` (50 %) or `<agent>-inherit` | `it-entra-claude-opus-5-5`, thinking unchanged |
| h | all other cases | `inherit` | no change |

Test commands: `pytest`, `rspec`, `jest`, `vitest`, `npm test`, `npm run test`, `node --test`, `go test`, `cargo test`, `make test`, `bundle exec`, `unittest`, `scripts/test.sh`.
Rules f and g use one random number. An eligible worker that is not in rule f uses `(r - 0.5) / 0.5` for rule g.
An error in the arm choice never stops a spawn. The job then gets the old model and the arm `error`.

Fields in `meta.json`:

| Field | Value |
|---|---|
| `route_arm` | the arm name |
| `route_eligible` | `true` when the agent is `worker` and the task names a test command |
| `parent_model` | the model id of the parent at spawn |

When the arm changes the model, the `agent_spawn` text has one more line: `route arm <arm>: model <id> (A/B test; …)`.

Procedure:

1. To set the model for one job, set `model` in `agent_spawn`.
2. To stop the test, set `APEX_ROUTE_AB=0` in the environment of the parent pi.
3. Run `/reload` or start pi again after a change of the code.

## 4. Test

```bash
# proxy reachable + measure-only posture
curl -s localhost:8788/status | jq '.status, .posture'

# models.json is valid and the proxied families load
pi --list-models | grep -E 'anthropic|moonshotai|openai-codex' | head

# the extension loads cleanly (no throw on startup) and registers its command
pi -e integrations/pi/apex-route.ts --list-models >/dev/null && echo "extension OK"
```

For an end-to-end check, start pi and run `>>local say hi` — the reply should come
from the Ornith tier, and `apex-router route-log` / `curl localhost:8788/stats`
should show the frontier turns that went through the proxy.

## 5. How it routes (mental model)

```
                 pi (/model, >>cue, /apex-route)
                 │
    ┌────────────┼─────────────────────────────┐
    │            │                              │
 >>local     >>kimi / Anthropic tier cues    (built-in /model)
    │            │                              │
 ollama ──►  apex-router proxy :8788  ◄─────────┘
 (Ornith)        │  measure + route
                 ▼
        upstream frontier / Kimi backends
```

- pi owns the **manual** switch (`/model`, `Ctrl+P`) and the **per-task** switch
  (this extension).
- apex-router owns **measurement and routing underneath** a stable API surface —
  so you can change routing policy without touching pi config.
