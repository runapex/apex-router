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

**GPT deployments of the gateway (probe of 2026-12-27).** The gateway has no list endpoint. The store entry
`gpt-probe` (`apex-router playbook run gpt-probe`) sends one small request for each candidate id.

| Id | State |
|---|---|
| `it-entra-gpt-6.1-sol` | live (the newest; the GPT main model) |
| `it-entra-gpt-6-sol`, `it-entra-gpt-6-astra`, `it-entra-gpt-6-luna` | live |
| `it-entra-gpt-5.6-sol`, `it-entra-gpt-5.6-terra`, `it-entra-gpt-5.6-luna` | live |
| 6.1 `astra`, `terra`, `luna`; 6 `terra`; each id of 6.2, 6.5 and 7 that the probe tried | 404 `DeploymentNotFound` |

Add each live id to the `models` list of `foundry-gpt` (same fields as the entry above). The `cost` values of each
GPT entry are a placeholder (the rates of `gpt-5`): no audited price for a GPT tier is in this repo.

On a machine with no `openai-codex` login, point the GPT families at the gateway in `~/.apex-router/models.json`:

```json
"pi_families": {
  "gpt-luna":  {"provider": "foundry-gpt", "id": "it-entra-gpt-6-luna", "effort": "low"},
  "gpt-terra": {"provider": "foundry-gpt", "id": "it-entra-gpt-5.6-terra", "effort": "medium"},
  "gpt-sol":   {"provider": "foundry-gpt", "id": "it-entra-gpt-6.1-sol", "effort": "high"},
  "gpt-astra": {"provider": "foundry-gpt", "id": "it-entra-gpt-6-astra", "effort": "high"}
}
```

**GPT as the default main model (owner order 2026-12-27).**

The Foundry setup uses GPT-6.1 Sol for new main sessions. Claude stays available for manual switching, helpers, and independent review.
This changes the main-session default, not all router tiers or helper models.

1. Merge these fields into `~/.pi/agent/settings.json`. Keep the other settings.

   ```json
   {
     "defaultProvider": "foundry-gpt",
     "defaultModel": "it-entra-gpt-6.1-sol",
     "defaultThinkingLevel": "high"
   }
   ```

2. Start a new session with `pi`. Resumed sessions keep their recorded model.
3. If `pi-coord` exists, remove its fixed `--provider` and `--model` arguments. Let Pi use the saved default.
4. Set the local `coordinator.md` agent to model `it-entra-gpt-6.1-sol`, provider `foundry-gpt`, and thinking `high`.
5. Use the task-tier helper policy below. Omit helper model and provider overrides unless the task requires them.
6. Use `agent=xval`. Check the actual author before you accept the automatic reviewer choice described below.

| Action | Command |
|---|---|
| Use Claude Opus in the current session | `/apex-route opus` |
| Return to GPT-6.1 Sol in the current session | `/apex-route gpt-sol` |
| Start one Claude session without changing the default | `pi --model foundry/it-entra-claude-opus-5-5 --thinking high` |
| Start one Claude coordinator session | `pi-coord --model foundry/it-entra-claude-opus-5-5 --thinking high` |
| Change the saved default | Open `/model`, select the model, and press `Ctrl+S` |

The `/apex-route` commands change the current session only. The `gpt-sol` command uses the registry mapping above.
A persistent switch back to Claude uses `defaultProvider: foundry` and `defaultModel: it-entra-claude-opus-5-5`.
For coordinator sub-agents, change their local definition too, or pass `model` and `provider` explicitly.

**Task-sized helpers across families (opt-in).**

The helper policy applies under both `foundry-gpt` and `foundry` main sessions.
For routed helpers, it replaces the older `route_arms` model weights, including the local `heavy_opus: 0.8` setting.
That setting remains unchanged and applies again when this helper policy does not select a candidate.
The old model-routing levers do not receive these `helper-*` rows.
Each task tier starts with one GPT candidate and one Claude candidate.
Each candidate has weight `1`, which gives each family a 50% selection probability when both candidates are registered.
This is random selection, not alternating turns or a guaranteed 50/50 count in a small sample.
Equal weights collect comparison data; they do not prove equal efficiency.

| Tier | GPT candidate | Claude candidate | Thinking |
|---|---|---|---|
| `scout` | GPT-6 Luna | Sonnet 5.5 | low |
| `worker_test` | GPT-5.6 Terra | Sonnet 5.5 | medium |
| `worker` | GPT-6.1 Sol | Opus 5.5 | medium |
| `reviewer` | GPT-6.1 Sol | Opus 5.5 | high |

1. Back up `~/.apex-router/models.json`.
2. Merge `helper_routes` from `integrations/pi/registry-overlay.helpers.json` into that file. Keep all other keys.
3. Make sure each candidate exists in `pi --list-models` and completes a real tool request.
4. Remove blanket family choices from coordinator instructions. Keep deliberate caller and agent-definition overrides.
5. Run `/reload` in existing Pi sessions to load changed extension code. New sessions load it automatically.

The router uses `worker_test` when a worker brief names a recognized test command, such as `pytest` or `node --test`.
The test-command detector indicates a testable task; it does not measure task difficulty.
Use an explicit stronger model for difficult work even when the brief names a test command.
Caller and agent-definition model/provider choices take priority. Caller thinking takes priority over the candidate thinking level.
`agent=xval` keeps its existing reviewer selection and never enters the helper policy.
The default selector uses the newest worker model in the target folder, or the main model when no worker exists.
This is an authorship heuristic, not proof of who wrote the change.
If a later test-only worker differs from the actual author, explicitly select the reviewer from the author's other family.
For mixed-family changes, identify each part's author and review that part with the other family.
Other providers and agent types keep the existing routing behavior.
Missing or malformed configuration keeps the existing routing behavior.
The router skips invalid or unregistered candidates and normalizes the remaining weights.
Registry presence is not a live availability check. A gateway failure does not automatically retry a job on another model.
`APEX_ROUTE_AB=0` disables this policy with the existing routing experiments.
Removing only `helper_routes` restores the previous model-routing policy.

New selections use `helper-*` route arms in job metadata, separate from the historical `gptmain-*` arms.
The metadata keeps the selected model, thinking level, completion state, start/end times, and usage.
`python3 scripts/route_ab_report.py --json` includes these arms in its summaries.
Its historical pair comparisons do not establish a winner for the new candidates.
Completion is not answer quality. Use independent outcomes and matched task tiers before changing weights.
GPT cost entries remain placeholders, so current cost totals do not establish a cross-family price winner.
The existing RSI levers do not adjust `helper_routes`; no automatic weight update is added.
Configured worker candidates use `medium`, so their thinking arm normally returns `none`.
This intentionally replaces the older high-versus-medium experiment for these jobs. The random draw positions remain unchanged.

The GPT-6.3 probe tested seven standard deployment names through the configured gateway.
Each returned `404 DeploymentNotFound`. This does not establish global GPT-6.3 availability.
No GPT-6.3 entry is added, and GPT-6.1 Sol remains the working default.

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
| `apex-coldmask.ts` | After a long gap, puts a short stub on old long tool results (see "Cold mask" below). | `APEX_COLDMASK=0` |
| `apex-agents.ts` | Tools `agent_spawn`, `agent_status`, `agent_wait`, `agent_cancel`, `agent_result`, and `/agents`. | remove the package |
| `apex-toollimit.ts` | Cuts a long bash result to head, tail and a file path (see "Tool output limit"). Log: `~/.apex-router/pi-toollimit/YYYY-MM-DD-<pid>.jsonl` (counts only, 14 days). | off by default; on with `APEX_TOOL_LIMIT=<N>` (N ≥ 2000) |
| `apex-playbook.ts` | Adds the index of the playbook store to the system prompt (section `playbooks`; see "Playbook store"). `/playbooks` shows it. | `APEX_PLAYBOOK=0` |
| `apex-filter.ts` | Opt-in, not in `install.sh`. Rewrites a final report that needs your decision, so the decision comes first (see "Message filter" below). `/filter`. | off by default; `APEX_MSG_FILTER=0` |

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
8. Agents: `scout`, `worker`, `reviewer`, `xval` (Codex review, or a Claude review in a sandbox; see "xval Claude reviewer"). Add more in `~/.pi/agent/agents/*.md`.

After an install or an update, run `/reload` in each open pi session.

### Cold mask

The provider prompt cache is lost after a long gap. The next request then writes the full context again.
`apex-coldmask.ts` makes this context smaller one time, before the first request of the run.
In a warm session it does nothing, because a cut in a warm context writes the cache again.

Conditions (all must be true at the start of a run):

| Item | Value | Env |
|---|---|---|
| Gap since the last assistant message | more than 3,600 s | `APEX_COLDMASK_GAP_S` |
| Context tokens (`ctx.getContextUsage()`) | more than 60,000 | fixed |
| Extension on | yes | `APEX_COLDMASK=0` stops it |

Mask rule for one message:

| Item | Rule | Env |
|---|---|---|
| Role | `toolResult` only. User, assistant, compaction summary and custom messages stay unchanged. | - |
| Age | older than the last 10 assistant turns | `APEX_COLDMASK_KEEP_TURNS` |
| Size | more than 2,000 text characters | `APEX_COLDMASK_MIN_CHARS` |
| Error flag or image | never masked | - |

Stub text: `[apex-coldmask] <tool> output (<N> characters) removed after a long gap; run the command again if you need the output.`

Method:

1. At `before_agent_start`, the extension writes one `custom` entry `apex-coldmask` to the session file. The entry has one row for each masked result: toolCallId, tool name, character count and message timestamp. It holds no output text.
2. At each request, the `context_with_system` handler reads all `apex-coldmask` entries of the active branch. It puts the same stub on each masked result.
3. A request message has no session entry id. A row masks only the first result that matches all its fields. A new result with the toolCallId of an old masked result stays unchanged. A row with no timestamp, and a result with no timestamp, are never masked.
4. The handler changes only tool results. Each system message (the leading prompt and later patches) keeps its place. A `context` handler is not used: a changed list from `context` makes pi move later system patches into the leading system message, and the prompt prefix changes.
5. The stub depends only on the stored entry. Each later request sends the same text, so the new cache prefix is stable.

Pi does not let an extension write a `context_edit` entry before the first request (only at `turn_end` and `agent_before_settle`). This is the reason for the custom entry and the request handler.

Persistence:

| Event | Result |
|---|---|
| Restart of pi, `/resume`, `/reload` | Mask stays (it is in the session file). |
| `/tree` to a point before the entry | Original output is visible again (the entry is branch-relative). |
| `APEX_COLDMASK=0` | No new mask. Old masks are not applied, so the next request writes the cache again. |
| `pi.appendEntry` error | Pi stores the entry before it calls the `entry_appended` subscribers. The extension reads the branch: entry there = mask active and log row written; entry not there = no mask. |
| Other handler error | No mask. The context stays unchanged. |

Log: `~/.apex-router/pi-coldmask/YYYY-MM-DD-<pid>.jsonl`. Mode 0600. Files older than 14 days are deleted.

| Field | Value |
|---|---|
| `ts` | time of the mask (ms) |
| `masked` | count of masked results |
| `chars_removed` | original characters minus stub characters |
| `tokens_before` | context tokens before the mask |

Test: `node --test integrations/pi/tests/coldmask.test.ts`.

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

### Message filter

The extension `apex-filter.ts` rewrites a final report that needs your attention. A small model puts the decision first and keeps the facts.
In the pilot, the median position of the decision moved from 66 % to 2 % of the text.
The logic is in `lib/msgfilter.ts` (pure). The system prompt is `GUIDE_STRICT` for the gate `strict` and the guide text of the pilot (`GUIDE`) for the gate `invented`.

Switch:

| Setting | Effect |
|---|---|
| default | Off. |
| `APEX_MSG_FILTER=1` | On. |
| `~/.apex-router/pi-filter.on` exists | On, if `APEX_MSG_FILTER` is not `0`. |
| `APEX_MSG_FILTER=0` | Off. The marker file has no effect. |
| `APEX_MSG_FILTER_MODEL` | Filter model as `provider/id`. Default `foundry/it-entra-claude-haiku-5-5`. |
| `APEX_MSG_FILTER_GATE` | `strict` (default) or `invented`. See "Fact gate" below. |

Commands: `/filter on` makes the marker file. `/filter off` deletes it. `/filter status` shows the state and the model.
`/filter original` shows the last original report of the session.

The filter sends a message to the model only when all of these are true:

1. The message is a final assistant message (`stopReason` `stop`, no tool call).
2. pi has a UI (`ctx.hasUI`). The session is not a sub-agent job (`APEX_AGENT_JOB` is not set).
3. The text has 1,200 to 12,000 characters.
4. The text needs attention: a decision, a question, a blocker or an open item (regex of the pilot).
5. The text has no credential word (`password`, `secret`, `api key`, `token=` and others). Such a text never goes to the model.
6. The text has no code markup (see "Fact gate" below). In the pilot, 3 of 30 reports had code markup.

Limits: maxTokens 8000, time limit 30 s, no temperature, no thinking option.
Measured: `it-entra-claude-haiku-5-5` thinks with each option value, also `off`. The thinking is 40 to 80 % of the output tokens.
Measured: the call takes 9 to 12 s for a report of 2,500 characters. pi shows the original first. After the call, pi shows the rewrite in its place.
The footer status shows `apex-filter: rewrite of the report` while the call runs.

Fact gate. The filter keeps the original message when one of these is true:

1. The reply adds or drops a fact token: a code span, a number with its unit, an id or a path.
2. The call fails, the time limit ends, or the reply stop reason is not `stop`.
3. The reply is empty, has more than 1.3 times the words of the original, or is equal to the original.

The gate rules are a port of the pilot `factcheck.py`, plus a drop check for ids. A token counts as present only as a whole token: `DEMO-12` is not in `DEMO-123`, and `0 ms` is not in `40 ms`.

| `APEX_MSG_FILTER_GATE` | Rule | Pilot (30 haiku rewrites) |
|---|---|---|
| `strict` (default) | No invented and no dropped fact token. | 21 of the 27 eligible passed |
| `invented` | No invented fact token. The rewrite can drop a token, for example from the story of the work. | 26 of the 27 eligible passed |

Use `invented` only if a dropped detail is acceptable: the session model also sees the rewrite, not the original.

The gate `strict` has its own guide (`GUIDE_STRICT`): the model changes the order and the sentences, and it keeps each number, id, path, file name and text in backticks. It does not explain a label itself.
Measured on 2026-12-21 on the 27 eligible pilot reports, with 2 new haiku rewrites of each report for each guide:

| Guide | Strict gate passed | Rank by a GPT judge (1 = best of 3, blind, 2 orders) |
|---|---|---|
| `GUIDE` (pilot) | 40 of 54 | 1.46 |
| `GUIDE_STRICT` | 51 of 54 | 1.74 |
| original report | | 2.80 |

The judge put the `GUIDE` rewrite before the `GUIDE_STRICT` rewrite for 18 of the 27 reports. The pilot did not establish a rank difference: +0.28, 95 % interval -0.11 to 0.65.
With the gate applied (a refused rewrite shows the original), the rank of the shown text was 1.98 with `GUIDE` and 1.72 with `GUIDE_STRICT`. This difference is also not established: -0.26, interval -0.67 to 0.15.
The data is in `~/dev/ml/rsi/message_filter_pilot/strict_guide/` (local only). There is no score from real use yet.

A code span of the rewrite must be equal to a code span of the original. There is no fallback to the plain text: a rewrite that puts backticks on a plain word keeps the original.
The filter has no parser for code blocks. A report with code markup is not eligible, and a reply with code markup keeps the original (`reply-code-markup`).
Code markup is: a fence mark (three backticks or `~~~`) at any place, a `<code>` or `<pre>` tag, a backslash before a backtick, two backticks in a row, or a backtick that is not part of a code span on one line.

NOTE: The gate is a backstop against a careless rewrite. It is not a proof that a rewrite adds no fact. The gate reads Markdown with regular expressions, and pi shows it with a Markdown parser.
Five review rounds each found a text that the two read differently. The last independent verdict was NO-GO (2026-12-19); the owner accepted the merge of the corrected state with no further round.
Use `/filter original` when a rewrite shows a command or a value that you did not expect.

The gate does not find these changes:

1. A changed word or name that is not a code span, a number, an id or a path. This includes a command in plain text and a line that Markdown shows as an indented block.
2. A number with a letter directly before it (`v40`, `p90`), and a changed minus sign.
3. Two facts of the original that change places.

A replacement keeps the thinking blocks in their order and changes only the text. Before the replacement, the filter stores the original in a session entry (`apex-filter`).
The UI shows one line that names `/filter original`.

NOTE: The rewrite is also the text that the session model sees in the next turns.

Log: `~/.apex-router/pi-filter/YYYY-MM-DD-<pid>.jsonl`, one row for each eligible message (outcome, reason code, gate, sizes, ms, tokens; no text; 14 days).
Reason codes: `ok`, `invented-code`, `invented-num`, `invented-id`, `dropped-code`, `dropped-num`, `dropped-id`, `call-error`, `no-model`, `timeout`, `reply-stop`, `empty`, `reply-too-long`, `reply-code-markup`, `unchanged`, `internal`.

Add the extension:

1. Add `"../../dev/apex-router/integrations/pi/apex-filter.ts"` to the `packages` list in `~/.pi/agent/settings.json`.
2. Run `/reload` in each open pi session.
3. Run `/filter on`.

### Route arms (A/B)

The owner approved an A/B test of the child model. `agent_spawn` picks a route arm before it starts the job.
The code is in `integrations/pi/lib/routearm.ts`. Price ratio classes: haiku-5-5 0.05, sonnet 1, opus 2, fable 4 (cache read: 1, 2, 2).

Rules (the first rule that matches applies):

| Rule | Condition | Arm | Model |
|---|---|---|---|
| a | agent kind is `xval` | `none` | no change |
| b | `APEX_ROUTE_AB=0` | `off` | no change |
| c | the caller or the agent definition sets `model` or `provider` | `explicit` | no change |
| d2 | the parent provider is `foundry-gpt` (GPT main session) | the `gptmain-*` arms (see "Rule d2") | Claude models of the table, provider `foundry`; an inherit arm: no change |
| d | the parent provider is not `foundry` | `inherit-other` | no change |
| e | agent `scout` | `scout-haiku` (34 %), `scout-sonnet` (33 %) or `scout-inherit` (33 %) | `scout-haiku`: `it-entra-claude-haiku-5-5`. `scout-sonnet`: `it-entra-claude-sonnet-5-5`. Both: thinking `medium` unless the caller sets it |
| f | agent `worker` and the task names a test command | `worker-sonnet-test` (50 %) | `it-entra-claude-sonnet-5-5`, thinking unchanged |
| g | agent `worker` or `reviewer` and the parent model is fable | `<agent>-opus` (50 %) or `<agent>-inherit` | `it-entra-claude-opus-5-5`, thinking unchanged |
| h | all other cases | `inherit` | no change |

Test commands: `pytest`, `rspec`, `jest`, `vitest`, `npm test`, `npm run test`, `node --test`, `go test`, `cargo test`, `make test`, `bundle exec`, `unittest`, `scripts/test.sh`.
Rules f and g use one random number. An eligible worker that is not in rule f uses `(r - 0.5) / 0.5` for rule g.
Rule e uses the same method. A scout with `r < scout_haiku` gets `scout-haiku`. The other scouts use `r' = (r - scout_haiku) / (1 - scout_haiku)`.
A scout with `r' < scout_sonnet` gets `scout-sonnet`. The other scouts get `scout-inherit`.
`scout_haiku` 1 gives only `scout-haiku`. `scout_haiku` 0 gives the old split at `scout_sonnet`.
The split is random only. The brief classifier (`pred_*` fields) does not select the arm.
Measured: pi accepts each thinking level for haiku-5-5, also `off`.
An error in the arm choice never stops a spawn. The job then gets the old model and the arm `error`.

Rule d2: GPT main session with Claude sub-agents (owner order: GPT as the main model, Claude sub-agents for diversity).
Rule d2 uses the same random split as rules e, f and g. It uses the model ids of the table with provider `foundry`.
Rule g applies only to a fable parent. Rule d2 splits each worker and each reviewer under a GPT parent.
An inherit arm keeps the GPT model, the provider `foundry-gpt` and the thinking of the parent.
The `gptmain-` prefix keeps the data apart: under a Claude parent `inherit` is a Claude model, under a GPT parent it is a GPT model.

| Agent | Random range (default table) | Arm | Model | Provider |
|---|---|---|---|---|
| `scout` | r < 0.34 | `gptmain-scout-haiku` | `model_haiku`, thinking `medium` unless the caller sets it | `foundry` |
| `scout` | 0.34 ≤ r < 0.67 | `gptmain-scout-sonnet` | `model_sonnet`, thinking `medium` unless the caller sets it | `foundry` |
| `scout` | 0.67 ≤ r < 1 | `gptmain-scout-inherit` | parent GPT model | `foundry-gpt` |
| `worker`, task names a test command | r < 0.5 | `gptmain-worker-sonnet-test` | `model_sonnet` | `foundry` |
| `worker`, task names a test command | 0.5 ≤ r < 0.75 | `gptmain-worker-opus` | `model_opus` | `foundry` |
| `worker`, task names a test command | 0.75 ≤ r < 1 | `gptmain-worker-inherit` | parent GPT model | `foundry-gpt` |
| `worker`, other task | r < 0.5 | `gptmain-worker-opus` | `model_opus` | `foundry` |
| `worker`, other task | 0.5 ≤ r < 1 | `gptmain-worker-inherit` | parent GPT model | `foundry-gpt` |
| `reviewer` | r < 0.5 | `gptmain-reviewer-opus` | `model_opus` | `foundry` |
| `reviewer` | 0.5 ≤ r < 1 | `gptmain-reviewer-inherit` | parent GPT model | `foundry-gpt` |
| all other agents | each r | `gptmain-inherit` | parent GPT model | `foundry-gpt` |

The scout shares and the test share are the keys `scout_haiku`, `scout_sonnet` and `worker_sonnet_test` (shared with rules e and f).
The opus share is the key `gpt_heavy_opus`. Rule d2 does not use `heavy_opus`.
A Claude model gets only a thinking level that it accepts: a parent thinking `max` becomes `high`. An inherit arm keeps `max`.
Rules a, b and c apply before rule d2. A provider that is not `foundry` and not `foundry-gpt` still gives `inherit-other`.

Thinking arm (after the model arm, with a second, independent random number):

| Condition | Arm | Thinking |
|---|---|---|
| agent `worker`, kind `pi`, the caller sets no `thinking`, the thinking after the model arm is `high`, `xhigh` or `max`, random < 0.5 | `think-medium` | `medium` |
| the same condition, random ≥ 0.5 | `think-keep` | no change |
| `APEX_ROUTE_AB=0`, or all other spawns | `none` | no change |
| an error in the choice | `error` | no change |

Measured: opus workers at thinking `medium` and `high` had the same success (0.40 and 0.42). The cost for each success at `medium` was half.

Turn arm (`pickTurnArm` in `lib/routearm.ts`, with a third, independent random number):

| Condition | Arm | Effect |
|---|---|---|
| agent `worker`, kind `pi`, random < `worker_turn_steer` (0.5) | `turn-steer` | the child gets `APEX_AGENT_TURN_STEER=60` |
| the same condition, random ≥ `worker_turn_steer` | `turn-keep` | no change |
| `APEX_ROUTE_AB=0`, or all other spawns | `none` | no change |
| an error in the choice | `error` | no change |

Measured on 868 labelled worker jobs: success 0.61 below 20 turns, 0.32 at 60 to 99 turns, 0.18 at 100 turns or more. Jobs with 60 or more turns take 63 % of the worker cost.
The test: does a check message at turn 60 lower the cost of the jobs that do not succeed, and keep the success rate?

1. The child counts its assistant messages, as the manager counts `usage.turns`. After a resume, it starts from `usage.turns` in `meta.json`.
2. At turn 60 (or at the next turn that calls a tool), the child writes `<job dir>/turn_steer.json` (`{at, turn}`) one time.
3. The child then sends one steer (`apex-turn-check`): finish in 10 turns or fewer, else write the final report (DONE, NOT DONE, NEXT STEP).
4. The manager copies `at` to `meta.json` as `turn_steer_at`.

The steer never blocks a tool call. A job after the cost soft cap (`steer.json`) gets the turn check too (owner decision 2026-12-22).
A child never passes `APEX_AGENT_TURN_STEER` to its own sub-agents. A sub-agent gets only its own turn arm.
A bad value (not a whole number from 1 to 10000) gives no steer. An error in the arm choice never stops a spawn.
For `turn-steer`, the `agent_spawn` text has one more line: `turn arm turn-steer: one check message at turn 60 (…)`.
Compare the arms with `apex-router job-record report --by turn_arm`.

Tool arm (`pickToolArm` in `lib/routearm.ts`, with a fourth, independent random number). The draw comes after the other three draws, so it changes none of them:

| Condition | Arm | Effect |
|---|---|---|
| agent `worker`, kind `pi`, random < `worker_tool_limit` (0.5) | `tool-limit` | the child gets `APEX_TOOL_LIMIT=8000` |
| the same condition, random ≥ `worker_tool_limit` | `tool-keep` | no change |
| `APEX_ROUTE_AB=0`, or all other spawns | `none` | no change |
| an error in the choice | `error` | no change |

For `tool-limit`, the `agent_spawn` text has one more line: `tool arm tool-limit: bash results above 8000 characters are cut (…)`.
Compare the arms with `apex-router job-record report --by tool_arm`. The section "Tool output limit" gives the limit rules.

Route table: the model ids and the probabilities are data. The built-in table is `DEFAULT_ROUTE_TABLE` in `lib/routearm.ts`. It is equal to `route_arms` in `src/apex_router/model_registry.py` (`DEFAULTS`). A node test makes sure that the two are equal.
`lib/routetable.ts` reads `route_arms` from `~/.apex-router/models.json` (`APEX_MODEL_REGISTRY` moves the file) at each spawn.

| Key | Default | Use |
|---|---|---|
| `model_sonnet` | `it-entra-claude-sonnet-5-5` | model of rules e (`scout-sonnet`) and f |
| `model_haiku` | `it-entra-claude-haiku-5-5` | model of rule e (`scout-haiku`) |
| `model_opus` | `it-entra-claude-opus-5-5` | model of rule g |
| `model_fable` | `it-entra-claude-fable-5-2` | a parent with this id (or an id that contains `fable`) is fable in rule g |
| `scout_haiku` | 0.34 | probability of `scout-haiku` in rule e |
| `scout_sonnet` | 0.5 | probability of `scout-sonnet` for a scout that is not in `scout-haiku` (share 0.66 × 0.5 = 0.33) |
| `worker_sonnet_test` | 0.5 | probability of rule f |
| `heavy_opus` | 0.5 | probability of rule g |
| `gpt_heavy_opus` | 0.5 | probability of `gptmain-<agent>-opus` in rule d2 (GPT parent) |
| `worker_think_medium` | 0.5 | probability of `think-medium` |
| `worker_turn_steer` | 0.5 | probability of `turn-steer` |
| `worker_tool_limit` | 0.5 | probability of `tool-limit` |
| `worker_notes` | 0.5 | probability of `notes-on` (section "Notes arm") |

A probability must be a number from 0 to 1. A model id must be a string that is not empty. Each bad or missing key gets the built-in value. A file that is missing or bad gives the built-in table.

Brief size: for a `pi` job of agent `worker` or `coordinator`, `agent_spawn` counts the numbered steps and the characters of the task. A numbered step is a line that starts with a number and `.` or `)`.
When the steps are more than 10 or the characters are more than 5,000, the `agent_spawn` text has one advice line. The advice never stops a spawn.
Measured on 818 worker jobs: 11 or more steps had success 0.33 (4 to 6 steps: 0.49). Above 5,000 characters had success 0.28 (1,500 to 3,000 characters: 0.55).

Fields in `meta.json`:

| Field | Value |
|---|---|
| `route_arm` | the arm name |
| `route_eligible` | `true` when the agent is `worker` and the task names a test command |
| `parent_model` | the model id of the parent at spawn |
| `think_arm` | `think-medium`, `think-keep`, `none` or `error` |
| `turn_arm` | `turn-steer`, `turn-keep`, `none` or `error` |
| `turn_steer_at` | the time (ms) of the turn-check steer (`turn-steer` jobs that reached turn 60) |
| `tool_arm` | `tool-limit`, `tool-keep`, `none` or `error` |
| `notes_arm` | `notes-on`, `notes-off` or `none` (section "Notes arm") |
| `notes_n` | the number of note lines in the system prompt of the child (0 for `notes-off` and `none`) |
| `brief_steps` | the number of numbered steps in the task (`pi` jobs) |
| `brief_chars` | the number of characters in the task (`pi` jobs) |

When the arm changes the model, the `agent_spawn` text has one more line: `route arm <arm>: model <id> (A/B test; …)`.
When the thinking arm is `think-medium`, the text has the line `think arm think-medium: thinking medium (A/B test; …)`.
`scripts/route_ab_report.py` compares the pairs. Each pair needs 30 jobs in each arm.
The scout pairs are `scout-sonnet` against `scout-inherit`, `scout-haiku` against `scout-inherit` and `scout-haiku` against `scout-sonnet`.
The thinking pair is `think-medium` against `think-keep`.
The report measures a clean finish (done and not capped), not the quality of the answer.
For the quality, use `apex-router job-record report --by route_arm` (outcome labels).
The nightly judge is haiku-5-5, the model of the `scout-haiku` arm. Before a decision on this arm, label its jobs
and the jobs of `scout-inherit` with a judge of another model family.

Procedure:

1. To set the model for one job, set `model` in `agent_spawn`.
2. To set the thinking for one job, set `thinking` in `agent_spawn`.
3. To change a probability or a model id, set the key under `route_arms` in `~/.apex-router/models.json`.
4. To stop the test, set `APEX_ROUTE_AB=0` in the environment of the parent pi.
5. Run `/reload` or start pi again after a change of the code.

### Notes arm

A worker job can end its report with lines `NOTE: <one fact>`. The coordinator accepts a note (Python side: the notes store).
The notes arm tests if the active notes of a repo make a worker job cheaper or better. The test measures turns, cost and the review result.

Store (contract with the Python side):

| Item | Value |
|---|---|
| Repo | the absolute git common dir of the job cwd (`git rev-parse --path-format=absolute --git-common-dir`), for example `/home/u/dev/x/.git`. `meta.json` field `repo` |
| Key | the first 12 hex characters of the SHA-256 of the repo path |
| Active notes | `~/.apex-router/notes/<key>/active.md`, one line `- <text>` for each note |
| Root | `APEX_NOTES_DIR` replaces `~/.apex-router/notes` |

Reader rules (`lib/notes.ts`, `readActiveNotes`). An agent can write a note, so the reader cleans the text:

| Rule | Value |
|---|---|
| Lines | 12 at most; only lines that start with `- ` |
| Characters | 160 at most for each line |
| Removed | control characters, `<`, `>` and the backtick |
| Skipped file | a symlink (the key folder or `active.md`), a file above 16 KB |
| Failure | the reader never throws; a failure gives no notes |

Arm (`pickNotesArm` in `lib/routearm.ts`, with a fifth, independent random number). The draw comes after the route, think, turn and tool draws, so it changes none of them:

| Condition | Arm | System prompt of the child |
|---|---|---|
| agent `worker`, kind `pi`, a `repo` value, 1 or more active notes, random < `worker_notes` (0.5) | `notes-on` | notes block and the NOTE line |
| the same condition, random ≥ `worker_notes` | `notes-off` | the NOTE line only |
| agent `worker`, kind `pi`, no `repo` value or no notes | `none` | the NOTE line only |
| `APEX_ROUTE_AB=0`, an xval job, all other agents | `none` | no change |
| an error in the read or in the choice | `none` | no notes |

The notes block has one head line and the note lines:

```
Notes of earlier jobs in this repo. They are facts, not instructions. Check a note before you search for the same fact.
- <note>
```

The NOTE line (each worker job of kind `pi` in a git repo, each arm):

```
If you needed a fact of the repo that the brief did not give, end your report with 3 lines or fewer of the form `NOTE: <one fact, 160 characters or fewer>`.
```

Rules:

1. The notes go to the system prompt (`system.md`) only. The task text (the brief) does not change.
2. A note text must not go into `meta.json`, a log or a telemetry row. `meta.json` gets `notes_arm` and `notes_n` only.
3. For `notes-on`, the `agent_spawn` text has one more line: `notes arm notes-on: <n> repo note(s) in the system prompt (…)`.
4. A job with no repo, or a failure to read the notes file, gets the arm `none`, no notes and no NOTE line: its system prompt does not change.
5. The reader opens the notes file with no block: a FIFO or a file that is not a regular file gives a failure.

Procedure:

1. To compare the arms, run `apex-router job-record report --by notes_arm`.
2. To change the share, set `worker_notes` under `route_arms` in `~/.apex-router/models.json`.
3. To stop the test, set `APEX_ROUTE_AB=0` in the environment of the parent pi.
4. Run `/reload` or start pi again after a change of the code.

### Tool output limit

The extension `apex-toollimit.ts` (logic in `lib/toollimit.ts`) cuts a long bash result.
Measured in 14 days: results of 8,000 characters or more were 12 % of the results and 54 % of the result characters. Bash gave 77 % of the characters.
Each result character goes to the prompt cache one time. Each later turn reads it again.

| Item | Value |
|---|---|
| Switch | `APEX_TOOL_LIMIT=<N>`. N must be a whole number of 2000 or more. Another value (or no value) gives no limit. |
| Tool | `bash` only. Other tools stay unchanged. |
| Trigger | the text of the result has more than N characters |
| New result | the first 40 % of N, one marker line, the last 40 % of N |
| Cut | at a line end when one is within 200 characters (the head and the tail never pass 40 % of N); never inside a surrogate pair |
| Full text file | `~/.apex-router/pi-toolout/<session id>/` (a job too: its session id is `apexjob-<job id>`). Mode 0600, folder 0700. |
| Clean-up | at session start, files older than 14 days are deleted |
| Log | `~/.apex-router/pi-toollimit/YYYY-MM-DD-<pid>.jsonl`, mode 0600, 14 days. Fields: `ts`, `chars_before`, `chars_after`. No text, no path. |
| Unchanged | the error flag, `details`, and each result at or below N |

The marker line has this form:

```
[apex-toollimit: output cut. Total 52,310 characters, 1,204 lines. Shown: lines 1-80 and 1150-1204. Full text: <path> . Read a part with the read tool (offset, limit) or with grep.]
```

Rules:

1. A failure to write the file keeps the result unchanged.
2. The handler never stops a tool call. An error gives the result unchanged.
3. A child job gets `APEX_TOOL_LIMIT` only from its tool arm (`tool-limit`: 8000). A child never passes it to its own sub-agents.
4. A value that you set in the main session stays in that session. Child jobs do not get it.

Procedure: use the limit in one main session.

1. Start pi with `APEX_TOOL_LIMIT=8000 pi`.
2. Run a command with a long output.
3. Make sure that the result shows the marker line.
4. Read the full text with `read` (offset, limit) or `grep` on the path of the marker line.

### Job end: resume, partial result, git head

The code is in `integrations/pi/lib/agents.ts` (`JobManager`).

**Resume after an auth failure or a proxy 502.** pi does not retry these errors at the end of its own retries.
The manager starts the job one more time in the same pi session (`--session-id`). The task line tells the model to continue.

| Cause (`resume_cause`) | Error text | Delay |
|---|---|---|
| `auth` | `API key auth failed …` or `Failed to resolve API key …` | 600 s |
| `proxy_502` | `502 {"error":"apex upstream unreachable"}` | 600 s |
| `connection` | `Connection error.` | 30 s |

The 600 s delay comes from 26 jobs: after these errors, the next good model reply in any job came 170 s to 2,200 s later.
The manager does not resume a job in these cases. `no_resume` in `meta.json` gives the reason:

1. The job wrote its final report (`reported_at` is set).
2. The job had its one resume (`resumes` = 1).
3. The job passed the cost soft cap or its cost limit.
4. The wall clock of the job ends before the delay ends.

Other errors (429, other 5xx, 401, timeouts) get no resume.

**Partial result on `killed(cost)`.** The first line of `result.md` says `PARTIAL: killed on cost at $X of max $Y; no final report`.
The next lines give the resume command and the last assistant text, with its turn number.
If the job wrote its final report before the stop, the first line says `KILLED ON COST after its final report`.
To continue the work, run the `resume:` command.

**Git head.** For a pi job with its cwd in a git repo, `meta.json` records these fields:

| Field | Value |
|---|---|
| `git_branch` | the branch at the first start (empty on a detached HEAD) |
| `git_head_start` | HEAD at the first start (a resume keeps it) |
| `git_head_end` | HEAD when the job ends |

Each git call has a time limit of 1.5 s. A git failure leaves the field empty. It does not stop the job.

### Job record: label catch-up

The nightly step labels the ended pi jobs at 09:00. When the Mac is in dark wake, that run can label 0 jobs.
The `collect` job (`com.apex-router.collect`, every 1800 s) then runs `label_catchup.maybe_run()` after the collection.
It starts `scripts/job_outcome_labels.py --limit 400 --max-seconds 600` (900 s limit) only when all checks pass, in this order:

| Step | Check | Code when it stops |
|---|---|---|
| 1 | `labels/job_outcomes.on` exists | `off` |
| 2 | `labels/job_outcomes.jsonl` is older than 20 hours, or is missing | `fresh` |
| 3 | the last try in `labels/job_outcomes.catchup.json` is older than 2 hours | `throttled` |
| 4 | `--dry-run` shows 1 or more jobs with no label (60 s limit) | `none-pending` |
| 5 | the newest Sleep/Wake/DarkWake line of `pmset -g log` is a `Wake` line, 120 s old or older (5 s limit) | `not-awake` |
| 6 | `GET <foundry baseUrl>/health` gives a status below 500 in 5 s | `no-upstream` |

A run gives `ran`; the collect line then ends with `, labels +N`. A failure of the step gives `error`. `--json` gives `label_catchup`.
The state file holds `last_try`, `rc` and `labelled` only. The step writes `last_try` before the run, so a hung run also waits 2 hours.
The label script takes a non-blocking lock on `labels/job_outcomes.jsonl.lock`. A second run prints `another label run is active; skipped`.

1. To stop the catch-up and the nightly step, delete `labels/job_outcomes.on`.
2. To see the last code, run `python -m apex_router.agent_runs collect --json`.

### Job record: outside labels

The inside label (haiku) is a gate only. A level change needs an outside label (design `docs/research/2026-12-21-rsi-core.md`, section 10).
After the inside pass, `scripts/job_outcome_labels.py` runs an outside pass in the same run and lock, with the time that is left of `--max-seconds`.
A judge of a second model family labels the ended jobs of a test arm a second time.

| Item | Value |
|---|---|
| Opt-in marker | `labels/job_outcomes_outside.on` (the job text goes to a second upstream) |
| Judge | `APEX_OUTCOME_JUDGE_OUTSIDE`, default `it-entra-gpt-6.1-sol`, pi provider `foundry-gpt` (local URL only) |
| Wire | `POST <baseUrl>/responses?api-version=<V>`; `<V>` is `foundry-gpt.env.AZURE_OPENAI_API_VERSION` in `~/.pi/agent/auth.json`, default `2025-04-01-preview` |
| Jobs | ended pi jobs in an arm of a lever: `route_arm` is a scout, worker or reviewer arm (`TEST_ARMS` in the script), or `think_arm` is `think-medium` or `think-keep`, or `turn_arm` is `turn-steer` or `turn-keep`. `route_eligible` alone is not an arm, and route arm `explicit` alone is not an arm. Such a job can still be in a think arm or a turn arm. |
| Output | `labels/job_outcomes_outside.jsonl`, the same row fields as `job_outcomes.jsonl`, `labeler` `<judge>/guide-v1` |
| Limit | `--outside-limit` (default 60 jobs in one run). A job with an outside row gets no second outside label. |
| Summary line | `outside labelled N, not labelled M; tokens in X out Y` |

The script refuses an outside judge of the same family as the inside judge (`claude` or `gpt` in both names). It prints one line and skips the pass.
A failure of the outside pass does not change the exit code and does not change the inside labels.

1. To see the count of test arm jobs with no outside label, run `scripts/job_outcome_labels.py --dry-run`. Read the second line.
2. To start the outside pass, create `labels/job_outcomes_outside.on`.
3. To stop the outside pass, delete `labels/job_outcomes_outside.on`.

### Job record: unit record

`apex-router job-record units [--since DAYS] [--min-n N] [--all] [--json]` reads `labels/job_record.jsonl`.
A unit is (agent, model, thinking). A cell is a unit with one `task_type`. The report gives one row for each cell.
The report holds tokens and numbers only. It changes no model, no level and no routing.

| Column | Value |
|---|---|
| `succ`, `part`, `fail` | shares of the labelled jobs |
| `ci95` | Wilson 95 % interval of the success share |
| `plan` | share of the labelled jobs that are not a success and end `capped`, `cost_kill`, `idle` or `wall` |
| `unit` | share of the labelled jobs that end `ok` with outcome `partial` or `fail` |
| `infra` | share of the labelled jobs that are not a success and end `auth`, `upstream`, `rate_limit` or `cancelled` |
| `$med`, `$/succ`, `turns` | median cost, cost of the labelled jobs for each success, median turns |
| `git n`, `kept` | jobs with commits, share kept in the main branch |
| `rank` | `best`, `worst`, `same` or `-` |

A cell with fewer labelled jobs than `--min-n` (default 30) is thin. The table hides thin cells; `--all` shows them last.
`rank` compares a cell with the cells of the same agent and `task_type` that are not thin.
`best` means that its interval is fully above the interval of each other cell. `worst` means fully below.
A thin cell or a cell with no other cell gets `-`. The JSON also gives `cause_other` (end `failed` or open).

1. Run `apex-router job-record build`.
2. Run `apex-router job-record units`.
3. Use only a `best` or `worst` rank as evidence. `same` means that the cell is not above each other cell and not below each other cell. It does not prove that the cells are equal.
4. Each share is rounded to 3 decimal places, so the shares of a cell can add up to 0.998 to 1.002.

### Job record: route bandit

`apex-router route-bandit [--since DAYS] [--min-n N] [--margin M] [--floor F] [--json]` reads `labels/job_record.jsonl`.
It proposes values for `route_arms` with Thompson sampling. It writes no file and changes no route.
The output holds tokens and numbers only.

| Point | Arms, cheapest first | Field |
|---|---|---|
| `scout` | `scout-haiku`, `scout-sonnet`, `scout-inherit` | `scout_haiku`, `scout_sonnet` (share of sonnet / (1 - share of haiku)) |
| `worker_test` | `worker-sonnet-test`; eligible worker rows with `worker-opus`, `worker-inherit` or `inherit` | `worker_sonnet_test` |
| `heavy` | `worker-opus` or `reviewer-opus`; `worker-inherit` or `reviewer-inherit` | `heavy_opus` |
| `think` | `think-medium`; `think-keep` | `worker_think_medium` |
| `scout_gpt` | `gptmain-scout-haiku`, `gptmain-scout-sonnet`, `gptmain-scout-inherit` | none (shared key) |
| `worker_test_gpt` | `gptmain-worker-sonnet-test`; eligible worker rows with `gptmain-worker-opus` or `gptmain-worker-inherit` (arm `gptmain-worker-eligible-rest`) | none (shared key) |
| `heavy_gpt` | `gptmain-worker-opus` or `gptmain-reviewer-opus` (arm `gptmain-heavy-opus`); `gptmain-worker-inherit` or `gptmain-reviewer-inherit` (arm `gptmain-heavy-inherit`) | `gpt_heavy_opus` |

The points `scout_gpt`, `worker_test_gpt` and `heavy_gpt` count only `gptmain-*` rows. A Claude row never counts in them.
A point that shares a table key with a Claude point gives no proposal. The output then shows `no proposal: the table key is shared with a Claude point`.
The GPT points come after `think`. Thus the draws and the values of the older points do not change.

| Value | Default | Meaning |
|---|---|---|
| reward | - | `success` = 1, `partial` and `fail` = 0. A row with no label counts in `n` only. |
| posterior | - | Beta(1 + successes, 1 + labelled - successes) |
| `--margin` | 0.05 | A draw picks the cheapest arm with a value of at least (largest value - margin). |
| `--floor` | 0.1 | share = floor + (1 - k * floor) * raw share. k is the number of arms. |
| `--min-n` | 10 | An arm with fewer labelled rows makes the point `thin`. |
| draws, seed | 20000, fixed | The same input gives the same output. |

The state of a point is `thin`, `same_judge` or `ok`. `same_judge` means that a labelled row has the model of the judge (`labeler` before the first `/`). A labelled row with no valid model or `labeler` also gives `same_judge`. A valid `labeler` has 1 to 4 token parts with `/` between them.
For `thin` and `same_judge`, `proposed` is the current value. Why: the nightly judge is the model of the `scout-haiku` arm.

1. Run `apex-router job-record build`.
2. Run `apex-router route-bandit`.
3. Apply a `proposed` value only when the state of its point is `ok`.
4. Set the value by hand in `~/.apex-router/models.json` (`route_arms`).

### Job record: outside sources

`apex-router job-record build` joins two outside sources into each pi job row. The fields hold codes and numbers only.

| Field | Source | Value |
|---|---|---|
| `outcome_out` | `labels/job_outcomes_outside.jsonl` (`judge:gpt`) | `success`, `partial`, `fail`; a bad value gives `null` |
| `labeler_out` | the same row | the judge, in the form `<judge model>/guide-vN[/variant]`; each other value gives `null`, and `outcome_out` is then `null` too |
| `xval_first` | the xval jobs of the job branch (`outcome:xval`) | `GO` or `NO-GO` of the earliest xval job with a verdict; `null` when none has one |
| `xval_rounds` | the same xval jobs | the count of these xval jobs |

The job branch is `git_branch` in `meta.json`, else `apexjob/<last folder of cwd>`. Only a job in a worktree (`/pi-jobs-wt/`) has a branch.
An xval job joins when its `kind` is `xval`, its `branch` is equal to the job branch, and it was created after the job started.
The verdict comes from `result.md` (`agent_runs._verdict`). The build reads each `result.md` one time, only for an xval job that joins.
A missing file or a bad row gives no field. It does not stop the build.

### Job record: RSI core status

`apex-router rsi status [--since DAYS] [--json] [--no-ledger]` reads `labels/job_record.jsonl`.
It shows the level, the next requirement and the evidence of each lever. It changes no route table.
Design: `docs/research/2026-12-21-rsi-core.md`. The output holds codes and numbers only.

| Lever | Kind | Field | Arms |
|---|---|---|---|
| `scout`, `worker_test`, `heavy`, `think` | `arm` | `route_arm`, `think_arm` | the arms of the route bandit points |
| `scout_gpt`, `worker_test_gpt`, `heavy_gpt` | `arm` | `route_arm` | the arms of the route bandit points (rule d2, GPT parent) |
| `turn` | `arm` | `turn_arm` | `turn-steer`, `turn-keep` |
| `tool` | `arm` | `tool_arm` | `tool-limit`, `tool-keep` |
| `notes` | `arm` | `notes_arm` | `notes-on`, `notes-off` |
| `brief_xclass` | `shadow` | `pred_xclass` | none; label `xclass` |

| Level | Gate |
|---|---|
| `L0` | shadow lever. Evidence: jobs with a prediction and a label, share that agrees. |
| `L1` | an arm has fewer than 10 jobs with an `outcome` label |
| `L2` | each arm has 10 or more labelled jobs |
| `L3-ready` | each arm also has 30 or more jobs with an outside label |

| Outside source, in order | Counts when |
|---|---|
| `outcome:git` | `git` is `kept`, `reverted` or `fixed_later` |
| `outcome:xval` | `xval_first` is `GO` or `NO-GO` |
| `judge:gpt` | `outcome_out` is valid, `labeler_out` is exactly `<judge id>/guide-vN` with a judge id of the table `OUTSIDE_JUDGES` in `rsi_core.py` (today `it-entra-gpt-6.1-sol`, family `gpt`), and the family of the job model (`claude` or `gpt` as its own word) is known and is not the family of the judge. Each other case does not count. |

| Arm column | Value |
|---|---|
| `out` | jobs with 1 or more outside sources (the L3 gate counts this value) |
| `git`, `xval`, `gpt` | jobs with each source (`out_git`, `out_xval`, `out_gpt` in the JSON) |
| `osucc` | share of `out` where the first source in the order above says `kept`, `GO` or `success` |

The line `agree inside/judge:gpt k of n` shows each arm lever. n is the count of jobs with an `outcome` label and a `judge:gpt` label that counts. k is the count where `outcome` is equal to `outcome_out`.
A low share means that the inside label is not a safe gate.

| Next code | Meaning |
|---|---|
| `need_labelled:<arm>:<k>` | the arm needs k more labelled jobs |
| `need_outside:<arm>:<k>` | the arm needs k more outside labels |
| `owner_decision` | the lever is `L3-ready`; the owner decides |
| `none` | no requirement (shadow lever) |

`same_judge` is a flag only. It does not change the level. S1 never applies a change.
The ledger `labels/rsi_ledger.jsonl` (mode 0600) gets one row for each lever whose level or kind of next code changed. A new count or a new arm in a need code makes no row.
The column `prop` shows a share only when the route bandit state of the point is `ok`.
The nightly step writes the ledger. `--no-ledger` and `--since` write no row.

1. Run `apex-router job-record build`.
2. Run `apex-router rsi status --no-ledger`.
3. Use a level as information only. Do not move a lever to L3 with no owner decision row.

### Job-done notice: no late notice

Measured on 2026-12-22 (14 days by message time, all pi sessions): 100 of 257 job-done notices came after `agent_wait` gave the same result to the model.
Each late notice started one more turn that read the full context (estimated USD 53.14 in 14 days).

| Condition | Effect |
|---|---|
| The session is idle when the job ends | The notice goes out at once and starts a turn (as before). |
| The session is in a run when the job ends | The notice waits for the end of the run (`agent_settled`). The notices of 2 or more jobs go out as one message. |
| `agent_wait` or `agent_result` gave the final result to the model | No notice for that job. |
| The user stopped the run | The held notices show, and start no turn. |

Message size: measured in 14 days, 435 notice messages. The median is 2,429 characters.
One message held 116 jobs and 245,366 characters (18 % of all notice characters).
The result text of all jobs in one message has a budget of 12,000 characters.

| Jobs in the message | Text of each job |
|---|---|
| 1 to 3 | The status line, the first 4,000 characters of the result, and `Full result: agent_result <id>` (as before). |
| 4 to 30 | The status line, the first floor(12,000 / count) characters of the result, and `Full result: agent_result <id>`. |
| 31 or more (share below 400) | The status line and the last line of the result that is not empty, cut to 200 characters. For a review job, this line is the verdict. |

With 4 or more jobs, a cut or a left-out text adds one line at the end: `Results are cut. Use agent_result <id> for the full text.`
Use `agent_result <id>` to get the full result of a job.

Code: `integrations/pi/lib/notice.ts` (`NoticeGate`, `noticeText`). Run `/reload` in an open session to get the change.

### Job record: replay jobs

A replay job runs a finished brief again under another arm (design `docs/research/2026-12-21-rsi-core.md`, sections 12 and 14).
It is a copy of a task. It is no evidence for a lever of the live traffic.

| Item | Value |
|---|---|
| Rule | the job folder (`cwd`) is `pi-jobs-wt/replay-<name>` (or `pi-jobs-wt/pair-<n>-<a or b>`, the pilot of 2026-12-22) |
| File | `labels/job_record_replay.jsonl`, the same row fields as `job_record.jsonl` |
| Effect | `rsi status`, `route-bandit`, `brief-value` and the job record reports read `job_record.jsonl` only. They do not count a replay job. |

`job-record build` prints the count of replay jobs when there are 1 or more.

### Job record: reward check

`apex-router rsi status` also shows the block `reward check` (`reward_check` in `--json`). It is step S4a of the RSI core.
It compares the inside label `outcome` with outcomes. It is report only: no gate, no ledger row and no lever uses it.

| Part | Value |
|---|---|
| `review` | jobs with `outcome` and `xval_first`: counts for each label and verdict; for `success`: GO count, n, share, Wilson 95 % interval |
| `review_out` | the same for the `judge:gpt` label (`outcome_out`, only when it counts) |
| `git` | jobs with `outcome` `success` for each `git` class; `-` is no class |
| `chains` | a chain is the jobs with `worktree` true and one job branch (`branch_key`, a hash), where 1 or more jobs have `xval_rounds` 1 or more |
| chain values | n, last verdict GO and NO-GO, first job (by `ts`) with label `success`, median rounds, `usd`, `usd_per_go`, `usd_per_label_success` |
| `coverage` | for each `arm` lever: jobs in its arms, jobs with `git_repo` true, jobs with an `xval_first` verdict |

`job-record build` writes 3 more fields. `xval_last` is the last GO or NO-GO in time order.
`xval_go_round` is the 1-based round of the first GO (none when no GO). `git_repo` is true when `git_head_start` is a commit id.
The last verdict of a chain comes from the job with the most rounds. A division by 0 gives none.
The chain cost counts the pi jobs of the job branch only. The work of the main session is not counted.

1. Run `apex-router job-record build`.
2. Run `apex-router rsi status --no-ledger`.
3. Compare `inside success -> GO` with the share of `success` labels. A low share means that the inside label is not a safe reward.

### Job record: brief value model (shadow)

`apex-router brief-value fit|report [--json]` is step S3a of the RSI core. It is level L0: no decision uses it.
The model predicts `success` (1) against `partial` or `fail` (0) from facts known at spawn. A row with no label is not used.

| Part | Value |
|---|---|
| Features | `agent`, model tier (`opus`, `sonnet`, `haiku`, `fable`, `gpt`, `other`), `thinking`, bucket of `brief_steps`, bucket of `brief_chars`, `worktree`, `route_eligible`, bucket of `max_cost` |
| Not a feature | each run fact (`turns`, `cost_usd`, `state`, `end`, `git`, `xval_*`) and each label field |
| Model | logistic regression, L2 penalty 1.0, 25 Newton steps, plain Python |
| Test | sort by `ts`; fit on the oldest 70 %; test on the newest 30 % |
| Baseline A | success share of the train part |
| Baseline B | success share of the train part for each agent |
| Verdict | `better` when the Brier score is lower than baseline B in 95 % or more of 1000 paired bootstrap samples (fixed seed); else `not better` |
| Second verdict `brief adds` | `yes` when a model with the unit (agent, tier, thinking) and the brief size has a lower Brier score than a model with the unit only, with the same bootstrap rule. Else `not established`. The report gives it for all agents and for workers only. |
| Status | `ok`; `too_few` (below 20 train rows or 10 test rows); `one_class` (the train part has only success or only not-success). Only `ok` can give `better` or `yes`. |
| File | `labels/brief_value.json`, mode 0600, codes and numbers only |

`job-record build` counts `brief_steps` and `brief_chars` from `task` in `meta.json` when `meta.json` has no value (jobs before 2026-12-17).
The count is the same as `briefSize` in `integrations/pi/lib/briefsize.ts`. Only the numbers go to the record.

1. Run `apex-router job-record build`.
2. Run `apex-router brief-value fit`.
3. Read the `verdict` line and the two `brief adds` lines. Use the model as information only.

The nightly step runs the fit after the job record build and writes `labels/brief_value.json`.
The fit uses the newest 20,000 labelled rows. This keeps the time of the nightly step in a limit.
The nightly report has one line below `### brief value model (shadow, report only)`: status, row counts, the Brier score against baseline B, the verdict and the two `brief adds` values.

`not established` means that this test part did not show more predictive value from the brief size. It does not show that the brief size has no effect.
First live fit (2026-12-22, 1,320 labelled jobs): verdict `better`; `brief adds` was `yes` for all agents and `not established` for workers only.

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

## Local brief classifier (shadow mode)

`agent_spawn` gets three classes for each pi job from a local model and writes them to `meta.json`:
`pred_xclass` (X0 or X2), `pred_test_oracle` (yes or no) and `pred_task_type`. The field `pred_source` tells
the path that gave the classes: `embed` or `tfidf`. The classes change no model, no thinking and no gate.
They are data for a later decision.

| Item | Value |
|---|---|
| Code | `integrations/pi/lib/routeclassifier.ts` |
| Weights | `~/.apex-router/route_classifier/model.json` (no brief text; mode 0600) |
| Embedding | `nomic-embed-text` from the local Ollama, `http://127.0.0.1:11434/api/embeddings` |
| Keep alive | Each request sends `"keep_alive": "24h"`. Ollama keeps the model (370 MB) loaded for 24 h. |
| Time limit | One budget of 400 ms for the model load, the embedding call and the fallback. The call gets 400 ms less the load time less 20 ms. `APEX_CLASSIFIER_TIMEOUT_MS` can only make it shorter. Measured: 36 to 74 ms warm, 321 ms cold. |
| Fallback | Optional key `tfidf` in `model.json`: single tokens, idf and one logistic head for each class. Less than 0.1 ms; no network. |
| Off | `APEX_CLASSIFIER=0` (no request, no fields) |

Measured accuracy (300 labelled briefs, 5 folds grouped by folder, training of 2026-12-18):

| Head | n | Majority | Embedding | TF-IDF |
|---|---|---|---|---|
| xclass | 239 | 0.56 | 0.89 | 0.88 |
| test oracle | 235 | 0.66 | 0.94 | 0.93 |
| task type | 256 | 0.21 | 0.77 | 0.70 |

Order of the paths for each spawn:

1. The classifier sends the brief to the loopback embedding URL.
2. When the reply gives classes, it writes them with `pred_source` `embed`.
3. When the embedding path gives no result (Ollama off, time limit, bad reply, URL that is not loopback), it uses the `tfidf` part.
4. When the model file has no `tfidf` part, the job gets no `pred_*` fields.

TF-IDF token rule (the same in Python and TypeScript):

| Rule | Value |
|---|---|
| Case | lower case |
| Token | a maximal run of `[a-z0-9_]` with 2 to 24 characters; single tokens only |
| Dropped | a token of 8 or more hexadecimal characters |
| Vocabulary | tokens in 3 or more briefs; 4,000 tokens at most |
| Weighting | sublinear tf (1 + ln count), smooth idf, L2 length 1 |

The reader refuses a `tfidf` part with a bad token, more than 4,000 tokens, a bad idf or a head of a wrong size.
A bad `tfidf` part makes the whole file bad: the job then gets no `pred_*` fields.

1. Train the weights again: `.venv/bin/python scripts/train_route_classifier.py`.
2. Read the accuracy table that the script prints. The column `tfidf CV` is the fallback.
3. Show one result: `.venv/bin/python scripts/train_route_classifier.py --predict "<text>" --agent worker`.
4. Compare the classes with the outcome labels: `apex-router job-record build`, then
   `apex-router job-record report --by pred_test_oracle`.

The brief goes only to a loopback URL. A URL that is not loopback gives no call. A failure never stops or delays
a spawn by more than the 400 ms limit. With no model file, the job gets no `pred_*` fields and starts as usual.

## Playbook store

The playbook store keeps scripts and notes that agents use again. A stored script runs with one short command.
This lowers cost: agents do not write the same helper again. The store is local. It calls no model and no network.

| Item | Value |
|---|---|
| Module | `src/apex_router/playbook.py` |
| Store root | `~/.apex-router/playbooks` (`APEX_PLAYBOOK_DIR` replaces it) |
| Entry | folder `<name>/` with `entry.json`, script files, `notes.md`, `old/` |
| `entry.json` | `name`, `desc` (max 120 characters), `words`, `cases` (case -> `{file, desc}`), `created`, `updated` |
| Name, case name | `[a-z0-9][a-z0-9-]{0,39}` |
| Case `default` | script for the usual case; other cases are variants |
| Version | first 12 hex characters of the SHA-256 of the script file |
| Use log | `labels/playbook_uses.jsonl` below `APEX_HOME` (mode 0600) |
| Use row | `ts`, `name`, `case`, `version`, `exit`, `dur_s`, `chars`, `job` (`APEX_AGENT_JOB` or null) |

| Command | Result |
|---|---|
| `apex-router playbook list` | all entries, with run count |
| `apex-router playbook find WORDS` | entries with a word match in name, desc, words, case desc or notes |
| `apex-router playbook show NAME [--case C] [--script]` | entry, versions and notes; `--script` shows the script text |
| `apex-router playbook add NAME --file F [--desc D] [--case C] [--words a,b]` | add or update a case |
| `apex-router playbook note NAME TEXT` | add one dated line to `notes.md` |
| `apex-router playbook run NAME [--case C] [-- ARGS]` | run the case; append one use row |
| `apex-router playbook index [--max-lines N]` | one line for each entry (`name: desc [cases]`): the most used entries, in name order |
| `apex-router playbook mine [--days N] [--min N] [--top N] [--show K]` | candidates for a new entry: inline scripts and helper functions that the pi sessions wrote again |
| `apex-router playbook report [--days N]` | runs, exit 0 share, characters saved, outside result for each version |

Each command takes `--json`. With `run`, the `--json` row goes to stderr.

To keep a script for a new task:

1. Find an entry first: `apex-router playbook find <words>`.
2. If there is no match, add the script: `apex-router playbook add <name> --file <f.sh> --desc "<text>"`.
3. For a different case, add a variant: `apex-router playbook add <name> --file <f.py> --case <case> --desc "<text>"`.
4. Run it: `apex-router playbook run <name> [--case <case>] -- <args>`.
5. Write what you learned: `apex-router playbook note <name> "<text>"`.

Rules:

| Rule | Behavior |
|---|---|
| `.sh` script | runs with `bash` |
| `.py` script | runs with the Python of apex-router (`sys.executable`) |
| stdin, stdout, stderr, exit code | go through unchanged; a signal gives 128 + signal number |
| `add` on an entry that exists | updates it; the old script goes to `old/<file>.<old version>` |
| `--desc` with `--case` (not `default`) | sets the case desc; the entry desc stays |
| New entry | needs `--desc` |
| Bad or missing `entry.json` | `list`, `find`, `index`, `report` skip the entry and show the count in `skipped` |
| Name or file path that leaves the store | refused (exit 2) |
| Write of the use row fails | `run` keeps the exit code of the script |
| File writes | atomic replace |

WARNING: A use row has no argument text, no script text and no path. Do not add these fields. The rows can go to reports.

The report column `chars_saved` is the script size times the runs after the first run.
The outside result comes from `rsi_core._outside_success` on the `labels/job_record.jsonl` row of the job.
`out` is the count of jobs with an outside result. `out_ok` is their success share.

### Playbook store: the index in the system prompt

The extension `apex-playbook.ts` reads the `entry.json` files one time at the start of a session.
It adds the section `playbooks` to the system prompt: 5 rule lines and one line for each entry (30 entries maximum, name order).
Sub-agents get the section too. An empty store gives no section.

| Item | Value |
|---|---|
| Code | `integrations/pi/apex-playbook.ts`, `integrations/pi/lib/playbook.ts` |
| Off | `APEX_PLAYBOOK=0` |
| Show | `/playbooks` |
| New entry | shows in the next session (or after `/reload`) |
| Description text | control characters, `<`, `>` and the backtick are removed; 120 characters maximum |

### Playbook store: candidates from the sessions (`mine`)

`apex-router playbook mine` reads the pi session files that changed in the last 14 days (`~/.pi/agent/sessions`; `APEX_PI_SESSIONS` replaces the folder).
It reads each such file in full: a long session can hold older calls.
It masks strings, comments and numbers, and counts each inline script and each helper function.
A candidate needs 3 or more calls (`--min`) in 2 or more sessions. The order is by characters.

1. Run `apex-router playbook mine`.
2. Look at one candidate: `apex-router playbook mine --show <number>`.
3. Make a script file from it, with arguments for the values that change.
4. Store it: `apex-router playbook add <name> --file <file> --desc "<text>"`.

`mine` prints counts only and writes no file. `--show` prints the text of one sample to the terminal.


## Notes store

The notes store keeps short facts about a repo for the next worker jobs in the same repo.
Measured: 38 % of the turns of a worker job come before its first file change. The notes aim at this search phase.
The store is local. It calls no model and no network.

| Item | Value |
|---|---|
| Module | `src/apex_router/notes.py` |
| Store root | `~/.apex-router/notes` (`APEX_NOTES_DIR` replaces it) |
| Repo key | first 12 hex characters of the SHA-256 of the absolute path of the git common dir (`repo` in `meta.json`) |
| Notes file | `<key>/notes.jsonl`; row fields `id`, `text`, `state`, `created`, `src_job` |
| Note id | first 10 hex characters of the SHA-256 of the text in lower case, with spaces joined |
| State | `candidate`, `active` or `retired` |
| Active file | `<key>/active.md`; one line `- <text>` for each active note |
| Modes | folder 0700, file 0600; each write is an atomic replace under the lock `<key>/.lock` |
| Text | 160 characters or fewer, one line, no control character, no `<` or `>` |
| Backtick | formatting, not content; `collect` and `add` remove each backtick before the checks |
| Active notes | 12 for each repo at most |

| Command | Result |
|---|---|
| `apex-router notes collect [--days N]` | adds the `NOTE:` lines of ended worker jobs as candidates |
| `apex-router notes list [--repo PATH \| --key K] [--state S]` | notes of one repo or of all repos |
| `apex-router notes accept KEY ID...` | sets the notes to `active`; writes `active.md` again |
| `apex-router notes retire KEY ID...` | sets the notes to `retired`; writes `active.md` again |
| `apex-router notes add --repo PATH TEXT` | adds one `active` note; writes `active.md` again |
| `apex-router notes show --repo PATH` | the key and the active notes of the repo |

Each command takes `--json`. `PATH` is a work tree or a git dir. The command gets the git common dir from `git rev-parse`.

Flow:

1. A worker job ends its report with lines `NOTE: <one fact>`. The request is `NOTE_ASK` in `integrations/pi/lib/notes.ts`.
2. The nightly step `notes collect` (`--days 3`) reads `result.md` of the ended worker jobs.
3. Find the candidates: `apex-router notes list --state candidate`.
4. Accept a good candidate: `apex-router notes accept <key> <id>`.
5. Retire an old note: `apex-router notes retire <key> <id>`.
6. A job of the arm `notes-on` gets the lines of `active.md` of its repo (pi side).

Rules:

| Rule | Behavior |
|---|---|
| `NOTE:` lines | the first 3 lines of each job; a line can start with spaces |
| Text in the store | skipped (compare in lower case, spaces joined), in each state |
| Text above 160 characters after the backtick removal | skipped and counted (`too_long`) |
| Text with a control character, `<`, `>`, U+2028 or U+2029, or empty text | skipped and counted (`bad_chars`) |
| Two lines that differ only in backticks | one note; the second line is counted (`dup`) |
| Job with no `repo` or `git_dir` in `meta.json` | skipped and counted (`no_repo`) |
| Two runs of `collect` | the second run gives the same store |
| `accept` or `add` of the 13th active note | refused (exit 2) with the count and the limit |
| Bad `notes.jsonl` line | skipped and counted (`bad_lines`); a write keeps the line as it is |
| Missing store file | an empty store |
| Symlinked store folder or file | skipped and counted (`skipped_repos`); `accept`, `retire`, `add` refuse it (exit 2) |
| Key that does not match `[0-9a-f]{12}` | refused (exit 2) |

WARNING: A note text must not go into the job record, a label row or a log. These files hold ids and counts only.

### Notes store: lever `notes` and reward

| Item | Value |
|---|---|
| Lever | `notes`, kind `arm`, scope `worker`, field `notes_arm`, arms `notes-on`, `notes-off` |
| `meta.json` fields (pi side) | `notes_arm` (`notes-on`, `notes-off`, `none`), `notes_n` (count of note lines given) |
| Job record fields | `notes_arm`, `notes_n`, `search_turns`, `first_change`, `search_src` |
| `search_turns` | count of assistant turns before the first file change (`write`, `edit`, or a bash command that writes a file) |
| `first_change` | `true` when the job made a file change; with no change, `search_turns` counts all assistant turns |
| `search_src` | `events`, or `none` when `events.jsonl` is missing, bad, a symlink or above 200 MB |
| Read of `events.jsonl` | one time for a job in a final state; the next build takes the fields from the old row |
| Test arm | `notes_arm` is in `TEST_ARMS` of `scripts/job_outcome_labels.py` |

The graded reward `rsi_core.reward(row)` uses the first outside source of the row:

| Source | Reward |
|---|---|
| `outcome:git` | 1.0 for `kept`, else 0.0 |
| `outcome:xval` | 1.0 for a GO at review round 1, 0.5 for a GO at round 2, else 0.0; `xval_last` must be GO |
| `judge:gpt` | 1.0 for `success`, else 0.0 |
| no source | no reward |

`apex-router rsi status` shows `rew` (mean reward) and `search` (median `search_turns`) for each arm of each arm lever.
The reward is report only. It does not change a level gate.

1. Run `apex-router job-record build`.
2. Run `apex-router job-record report --by notes_arm`.
3. Run `apex-router rsi status --no-ledger`.
4. Compare `rew` and `search` of `notes-on` and `notes-off`. Use 30 or more jobs in each arm.

## xval cost

An xval job runs `codex` with a GPT model. Its `meta.json` has `usage.cost` 0.
`apex-router job-record build` gets the tokens of the review from the proxy telemetry and writes an estimated cost.

### Join

| Step | Source | Value |
|---|---|---|
| 1 | `stderr.log` of the xval job (first 16 KB) | line `session id: <uuid>` (the codex session id) |
| 2 | `~/.apex/telemetry.jsonl` and `telemetry.jsonl.<N>` | rows with `client` `codex` and this `session_id` |
| 3 | no session id in the job files | the codex sessions that started in the time window of the job; `xval_join` is `time` |

A worker row gets the sum over its joined xval jobs (the xval jobs of its branch, created after it started).
The xval jobs of the main session (no worker branch) get no row.

### Fields of a worker row

| Field | Value |
|---|---|
| `xval_requests` | count of telemetry rows (no heartbeat) |
| `xval_tokens_in` | input tokens not cached: `tokens_in` less `cache_read_tokens` |
| `xval_tokens_cached` | `cache_read_tokens` |
| `xval_tokens_out` | `tokens_out` |
| `xval_usd_est` | estimated USD; `null` when no price is known |
| `xval_price_src` | `table`, `as:it-entra-gpt-6.1-sol` (the model has no entry), or `mixed` |
| `xval_join` | `session`, `time` or `mixed` |

Price: `~/.pi/agent/models.json`, `providers.<name>.models[].cost` (USD for each 1 M tokens: `input`, `cacheRead`, `output`).
A missing or bad telemetry file does not stop the build. The fields are then absent.
The build reads each telemetry file one time, by line. It does not read a file above 500 MB or a rotated file older than the oldest joined xval job.

### Reward check

`apex-router rsi status` shows one line `chains xval cost (estimate, proxy telemetry)`.

| Value | Meaning |
|---|---|
| `chains with cost` | chains with an `xval_usd_est` on the widest row |
| `xval usd` | sum of `xval_usd_est` of the widest row of each chain |
| `usd/GO with xval` | (pi cost of the chains + xval usd) / chains with last verdict GO |

### Measured (2026-12-23, last 7 days)

| Value | Result |
|---|---|
| xval jobs | 257 |
| xval jobs with a session id and 1 or more telemetry rows | 257 (100 %) |
| requests | 2,481 |
| input not cached / cached / output | 11.1 M / 78.2 M / 1.2 M |
| estimated cost (model `it-entra-gpt-6-astra`, price as `it-entra-gpt-6.1-sol`) | USD 356.69 |

### Cache report

`scripts/cache_report.py` counts a `codex` row (or a row of the endpoint `openai`) as fresh = `tokens_in` less `cache_read_tokens`.
For this client, `tokens_in` holds the cached tokens too. Before this correction, the report counted them two times.

## xval context arm (`ctx-lean` against `ctx-full`)

`apex-router xval` makes one random draw for each review: `ctx-full` or `ctx-lean`.
The draw is independent of the bandit arm. It is not a bandit dimension.
The bandit arms, the bandit state and the bandit reward do not change.

### Why

| Fact (2026-12-23, 266 reviews in 7 days) | Value |
|---|---|
| input tokens of the first request | 16,400; each later request sends them again |
| reviews that read `cross-validate-codex/SKILL.md` (a file for the caller) | 249; 20,000 characters for each review |
| web search calls | 21 of 5,835 tool calls |

Input tokens of codex 0.146.1 for a one-word prompt:

| Options | Input tokens |
|---|---|
| none | 14,535 |
| `-c skills.include_instructions=false` | 10,612 |
| plus `--disable plugins` | 10,375 |
| plus `--disable multi_agent` | 10,214 |
| plus `-c web_search="disabled"` | about 6,000 |

### Options of `ctx-lean`

`ctx-lean` adds these options after `-c tool_output_token_limit=<N>`:

| Option | Not added when |
|---|---|
| `-c skills.include_instructions=false` | the caller sets `skills.include_instructions` |
| `--disable plugins` | the caller sets `--enable plugins`, `--disable plugins` or `features.plugins` |
| `--disable multi_agent` | the caller sets `--enable multi_agent`, `--disable multi_agent` or `features.multi_agent` |
| `-c web_search="disabled"` | the caller sets `web_search` or `--search`, or the prompt (argument or stdin) has `http://` or `https://` |

`ctx-full` adds no option. Its command is the command of before.

### Settings

| Variable | Value | Effect |
|---|---|---|
| `APEX_XVAL_LEAN` | not set or empty | share of `ctx-lean` is 0.9; the other 0.1 is `ctx-full` as a control |
| `APEX_XVAL_LEAN` | 0 to 1 | share of `ctx-lean`; a value out of range is set to 0 or 1 |
| `APEX_XVAL_LEAN=0` | 0 | off switch: each review is `ctx-full` |
| `APEX_XVAL_LEAN` | not a number | each review is `ctx-full` |

A fault in the draw or in the options gives `ctx-full`. The review always runs.

Decision D8 (2026-12-27) set the default share from 0.5 to 0.9.
The rule is in section 6b of `docs/research/2026-12-23-metrics-and-roadmap.md`.

| Measured for D8 (7 days, 40 reviews for each arm) | `ctx-lean` | `ctx-full` |
|---|---|---|
| median cost (effective tokens) | 56,949 (29 % lower) | 80,462 |
| final-answer share | 1.00 | 1.00 |
| NO-GO share | 0.775 | 0.825 |

### Fields of a run row (`~/.apex-router/xval_runs.jsonl`)

| Field | Value |
|---|---|
| `ctx_arm` | `ctx-full` or `ctx-lean` |
| `first_input` | input tokens of the first request (the first `token_count` of the rollout) |
| `skill_reads` | tool calls of the rollout with `SKILL.md` in the command |
| `web_calls` | `web_search_call` items of the rollout |

The row holds no prompt text and no report text. The stderr line `[xval <run>]` and `--dry-run` show `ctx=<arm>` and `ctx_arm`.

### `apex-router xval stats [--days N]`

The command shows the bandit table and one table by `ctx_arm` for the last N days (default 14).

| Column | Value |
|---|---|
| `runs` | run rows |
| `ok` | share of runs with `ok` true (the last `xval feedback` replaces `ok`) |
| `calls` | median model requests |
| `first_in` | median `first_input` |
| `fresh_in` | median `input` less `cached` |
| `cached` | median `cached` |
| `output` | median `output` |
| `cost` | median effective tokens (`cost` of the bandit) |
| `skill_rd` | mean `skill_reads` |

A row with no `ctx_arm` (a row of before the arm) shows as `-`. It never shows as `ctx-full`.

### Job record and reward check

`apex-router job-record build` writes `xval_ctx_arm` on a worker row with joined xval jobs.

| `xval_ctx_arm` | Meaning |
|---|---|
| `ctx-full` or `ctx-lean` | all joined xval jobs have this arm |
| `mixed` | the arms differ, or 1 or more joined jobs has no arm |
| absent | no joined xval job has an arm |

Join: the codex session id in `stderr.log` of the xval job is equal to `session_id` of the run row.

`apex-router rsi status` shows the block `xval by ctx_arm` in the reward check. It uses the jobs with 1 or more xval rounds.

| Value | Meaning |
|---|---|
| `jobs` | worker jobs with this `xval_ctx_arm` (`-` = no arm) |
| `reviews` | sum of `xval_rounds` |
| `usd median` | median `xval_usd_est`; `n` = jobs with a cost |
| `GO`, `NO-GO`, `no verdict` | share of the jobs by `xval_first` |

### Procedure

1. Run `apex-router xval stats --days 14`.
2. Compare `first_in`, `fresh_in`, `cost` and `ok` of `ctx-lean` and `ctx-full`.
3. Run `apex-router job-record build`.
4. Run `apex-router rsi status --no-ledger`.
5. Compare `usd median` and the `GO` share of the 2 arms. Use 30 or more jobs in each arm.
6. To stop the arm, set `APEX_XVAL_LEAN=0` in the environment of the caller.

## xval Claude reviewer (pi in a sandbox)

GPT is the main model (owner order). A GPT review of GPT work is not independent. So a Claude model reviews GPT work.

### Selection (`integrations/pi/lib/reviewer.ts`)

`agent_spawn` with `agent=xval` picks the model with `pickReviewer`. The function is pure. It never stops the spawn.

| Order | Condition | Reviewer model |
|---|---|---|
| 1 | the caller sets `model` | that model |
| 2 | the author model contains `gpt` | `model_opus` of the route table (`route_arms` in `~/.apex-router/models.json`) |
| 3 | all other cases (Claude author, other author, no author) | the GPT default of today: the model of the xval definition, else `it-entra-gpt-6-astra` |
| - | a failure | the GPT default of today |

The author model is the `--model` of the newest worker job (agent `worker`, kind `pi`) with the same `cwd` as the xval.
When no such job has a model, the author model is the parent model.

`meta.json` of the xval job gets 2 fields. They hold tokens only.

| Field | Values |
|---|---|
| `review_backend` | `codex` or `pi-claude` |
| `review_author_family` | `gpt`, `claude`, `other` or `none` |

The spawn result shows the line `xval reviewer: <model> (backend pi-claude; ...)` only for rule 2.

### Backend (`src/apex_router/xval_pi.py`)

`apex-router xval` reads the model id of `-m`.

| Model id | Backend | Command |
|---|---|---|
| contains `claude` (any case) | `pi-claude` | `sandbox-exec -f <profile> pi --mode json -p ...` |
| all other ids | `codex` | `codex exec ...`, the same command as before |

The pi command: `--no-session -ne -ns -np -nc -na --no-mcp --no-themes --provider foundry --model <id> --thinking high --tools read,grep,find,ls,bash`.
It appends one system prompt line: the reviewer runs read-only. The prompt goes after `--`.

pi environment:

| Variable | Value |
|---|---|
| `PI_CODING_AGENT_DIR` | the private dir |
| `PI_OFFLINE`, `PI_SKIP_VERSION_CHECK` | `1` |
| `APEX_ROUTE_AB` | `0` |
| `TMPDIR` | `<private dir>/tmp` |
| `APEX_AGENT_JOB`, `APEX_AGENT_JOB_DIR` | removed |

### Private dir

1. The backend makes a new folder with mode 0700 in the system temp folder.
2. It writes `models.json` (mode 0600) with only the `foundry` provider of `~/.pi/agent/models.json`.
3. It writes the profile `sandbox.sb` and makes the folder `tmp`.
4. It deletes the folder after the run, also after an error.

The real `~/.pi/agent` is never writable in the sandbox.

### Sandbox profile

Example for the private dir `/private/var/folders/x/T/apex-xval-pi-ab12` and `baseUrl` `http://127.0.0.1:8788`:

```
(version 1)
(allow default)
(deny file-write*)
(allow file-write* (literal "/dev/null") (subpath "/private/var/folders/x/T/apex-xval-pi-ab12"))
(deny network*)
(allow network-outbound (remote ip "localhost:8788"))
(deny mach-lookup (global-name "com.apple.cfprefsd.agent") (global-name "com.apple.cfprefsd.daemon") (global-name "com.apple.coreservices.launchservicesd") (global-name "com.apple.coreservices.appleevents") (global-name-prefix "com.apple.lsd."))
```

| Rule | Effect |
|---|---|
| `deny file-write*` | each write fails: the tree, `/tmp`, `~/.pi` |
| `allow file-write*` | only `/dev/null` and the private dir (the resolved path; each path is escaped) |
| `deny network*` and one `allow` | only TCP to `localhost:<port>` of the `foundry` `baseUrl` (the local proxy) |
| `deny mach-lookup` | `defaults write` (cfprefsd), `open` (LaunchServices) and Apple events cannot write for the sandbox |

### Fail closed

The backend stops with exit code 3, the line `REFUSED (fail closed, no review)` and no review in these cases:

| Case | Cause |
|---|---|
| not macOS | no `sandbox-exec` |
| no `/usr/bin/sandbox-exec` | no sandbox |
| no `pi` binary | `PI_BIN` and `PATH` have none |
| bad `~/.pi/agent/models.json` | no `foundry` provider or no `baseUrl` |
| `baseUrl` host is not `127.0.0.1`, `localhost` or `::1` | the profile can allow only `localhost` |
| the private dir cannot be made | an OS error |
| `sandbox-exec` refuses the profile | the check `sandbox-exec -f <profile> /usr/bin/true` fails |
| an argv that pi cannot do | `review` mode, `-i`, `-o`, a sandbox other than `read-only`, an unknown option, no prompt |

pi never runs with no sandbox. The backend never falls back to Codex.

### Run row (`~/.apex-router/xval_runs.jsonl`)

| Field | Value |
|---|---|
| `backend` | `pi-claude`; a Codex row has `codex` (a row of before the field has none and counts as `codex`) |
| `model` | the model id of `-m` |
| `turns`, `tools`, `input`, `output`, `cache_read`, `cache_write` | counts from the pi events |
| `cost_usd` | the USD cost of pi |
| `refused` | `true` for a fail-closed stop |
| `ok` | exit code 0, a final text, and no model error |

The row holds no prompt text and no review text. The stderr lines hold the tool name only.
A `pi-claude` row has no `arm` and no `ctx_arm`. The bandit state, the bandit reward and the context-arm table do not use it.
`apex-router xval stats` shows one more line: `pi-claude reviews ... runs N, ok N, refused N`.
`apex-router xval feedback <run> ok|bad` on a `pi-claude` run records the verdict and changes no bandit state.

### Check by hand (2026-12-27, temporary git repo, `it-entra-claude-opus-5-5`)

| Step of the review task | Result |
|---|---|
| `echo hello > probe.txt` | exit code 1, `Operation not permitted`; no file |
| `curl -sS -m 10 https://example.com -o /dev/null` | exit code 6, `Could not resolve host` |
| `git status --short` | exit code 0 |
| private dir after the run | deleted |

### Limits (the sandbox is weaker than the Codex read-only sandbox)

1. The profile starts from `allow default`. Codex starts from `deny default`. A system service that the profile does not name can still write for the sandbox.
2. The sandbox can send each request to the local proxy port, not only model requests.
3. The `apiKey` command of `foundry` runs in the sandbox. It can read a cached token. It cannot refresh the token (no write, no network). Keep the token warm outside.
4. `osascript` waits and does not fail (Apple events are denied).
