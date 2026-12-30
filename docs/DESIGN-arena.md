# Session arena, version 1 (reconciled rules)

Sources: `~/.apex-router/research/2026-12-30-arena/` (design-game.md, design-tui.md, data-sources.md).
Code: `src/apex_router/arena/` (model.py pure state, sources.py read-only feed, view.py pure keys and render, cli.py).

## Purpose and limits

`apex-router arena <session id | 4+ char prefix | latest>` shows one pi main session and its jobs as a live map.
The view is read-only. It never writes a job, label or session file. It never sends a signal.
Quit (`q`) stops only the view. All sessions and jobs continue.

## Data and links

| Fact | Source | Rule |
|---|---|---|
| Main session | `~/.pi/agent/sessions/<slug>/<time>_<id>.jsonl` | Own tailer; all lines carry a time |
| Child job | `agent_spawn` tool result, `details.id` | Parent is the main session |
| Nested job | `tool_execution_end` of `agent_spawn` in a job `events.jsonl` | Parent is that job |
| Parent link | `meta.parent_session_id`, else `meta.parentSession` (session file) | Set at spawn since this change |
| Job record | `~/.apex-router/pi-jobs/<id>/meta.json`, then `pi-jobs-archive/<id>` | Read again when size, mtime or inode changes |
| Job events | `events.jsonl` | Own byte offset; `meta.events_offset` is not used |
| xval verdict | plain text `VERDICT: GO` or `VERDICT: NO-GO` in xval `events.jsonl` | Last match wins |
| Owner STOP | session entry `custom` `apex-owner-stop` | `stopped` true or false |
| Done notice | session entry `custom_message` `apex-agent-done` | Result marker `<r` |

Tailer: partial lines wait in a buffer (8 MiB limit; a longer line is dropped and counted).
A new inode ends the old file generation, then the new file starts at byte 0. A smaller size starts again at 0.
A moved job folder keeps its offset (same inode). Dedupe key: file, generation, byte offset.
A deleted file: the tailer reads the rest, then closes the descriptor. A deleted job folder: the feed closes its tailer.
Each job folder scan removes the `scanned` and `links` entries of folders that are gone.
A job in this session's transcript whose meta parent link names another session is dropped (`drop` event removes
the unit, its roads, markers and log lines). A job with no parent link stays.

## Dependency and terminal

rich comes only with the optional extra `arena = ["rich>=13"]`; the core keeps `dependencies = []`.
Without rich, the command prints one line with the install command and exits 2.
SIGTERM and SIGHUP leave the alternate screen, show the cursor and end cbreak mode; the exit code is 128 + signal.

## Units, states and glyphs

| Role | Glyph | Family tag (from model and provider name) |
|---|---|---|
| main, coordinator | C | /A claude, /O gpt or codex, /L local, /? other |
| worker B, scout S, reviewer R, xval X | B S R X | same |

| State | UTF-8 | ASCII | Word | Rule |
|---|---|---|---|---|
| Owner STOP or job killed | # | # | STOP | highest |
| killed(cost) | ■ | $ | CAP | terminal |
| failed, timed_out | ✗ | x | FAIL | terminal |
| done | ✓ | + | OK | terminal |
| model error, retry | ! | ! | ERR | cleared by the next tool, message or owner input |
| queued | · | . | QUEUE | |
| open tool | » | t | TOOL | |
| agent_wait, wait_until, main waits for owner | … | : | WAIT | |
| running | ▶ | o | RUN | |
| no data | ? | ? | UNKNOWN | |

## Map, resources, alerts

The map is a tree: main first, children in spawn order, roads as `├─ └─ │`. The tile column is the cwd base name.
A message marker (`s>` spawn, `t>` tool, `<r` result, `+` GO, `!` NO-GO) stays on the road for 1 s.
Main USD and job USD stay separate. The session cap shows `?`. A missing value shows `?`, not 0.

| Alert | Trigger (design constants) | Level |
|---|---|---|
| STOP | owner STOP on the main session | critical |
| NO-GO | xval NO-GO, until a later GO in the same cwd (else repo) and branch, or 2 h (above 2 h) after the parent got the result | critical |
| CAP | cost at or above max_cost, or killed(cost) | critical |
| BUDGET | cost / max_cost at or above 0.80, job not ended | caution |
| QUIET | RUN or TOOL, last activity older than 120 s (above 120 s) | caution |
| TOOL | one open tool older than 120 s | caution |
| ERROR | ERR or FAIL | caution |

A cleared NO-GO leaves the alerts and shows in the event log as `NO-GO cleared (later GO <id>)` or
`NO-GO cleared (delivered 2h ago)`. "The parent got the result": `meta.delivered_at`, or the proof rule of
`agent_inbox.delivered` (`Unit.delivered_ts`). The needs set comes from `agent_inbox.collect(save_cache=False)`;
when it fails, the map folds nothing.

## Default map (fold)

| Unit | Default map |
|---|---|
| Main session, running unit (RUN, TOOL, WAIT, ERR, QUEUE with no end) | shown |
| Needs: active STOP or NO-GO alert, or FAIL, CAP or STOP that no parent got | shown |
| Ended `RECENT_S` (1800 s) ago or less; the end time is `ended`, else the result time, else the last activity | shown |
| Parent of a shown unit | shown |
| Other units | folded into one line `N older (A: show all)` |

`A` toggles all units; `--all` starts with all units; `0` keeps the setting. Key `a` stays the alerts view.
With no time known (no `now`, no event time), nothing folds. `model.older(state, now)` is pure.

## Keys and layouts

Keys: `space` pause, `j k ↓ ↑` move, `tab` next alert unit, `enter e` detail, `r` role filter, `f` state filter,
`+ -` zoom, `a` alerts view, `A` all units, `0` reset, `? h` help, `q ctrl-c` quit. `handle_key(view, key, state, now)` is pure.
Layouts: below 80x24 one line `Terminal too small`; 80x24 up to 139 columns compact; 140x40 and more wide.
No color when `NO_COLOR`, `TERM=dumb`, not a tty or `--no-color`. ASCII glyphs with `--ascii` or no UTF-8.
Frame rate 2 fps (option 3 or 4). A frame draws only on change, on a key or once each second.

## Conflicts between the two designs (simpler rule taken)

| Topic | design-game | design-tui | v1 rule |
|---|---|---|---|
| Map | regions and tiles in 2D | one line per unit | tree list with roads; tile = cwd column |
| Alerts | pinned top area | one line at row 23 | 2 rows at the top (4 in wide) plus a count row |
| Pause | alerts keep updating | screen stops changing | map, card and log freeze; header and alerts stay live |
| Animation | 2 to 4 frames per state | no motion with meaning | no state animation; only 1 s road markers |
| State glyphs | `. o > : * + ! #` | `▶ … ✓ ✗ ■ ?` | tui glyphs plus a word; table above |
| Role filter | none | all, main, scout, worker, reviewer | tui list plus xval |
| Layout at 100-139 columns | none | list plus detail | compact layout |

## Not in v1 (needs data)

Trust levels L0 to L3, A/B evidence rows, tokens of the main context limit, remote, Stash and Jira regions,
review target links (reviewer to producer), feed heartbeat (`FEED STALE`), session end detection.
