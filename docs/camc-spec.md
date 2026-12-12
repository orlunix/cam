# camc — Canonical Spec

> Status: canonical / current as of 2026-05-25.
> Scope: the `camc` standalone agent manager (`src/camc_pkg/`, built to `dist/camc`).
> See [Doc map](#doc-map) at the bottom for how this relates to other docs.

> Target architecture (2026-10-18): [CAM Client / Server Spec](cam-client-server-spec.md)
> defines camc as the legacy Client and retained fallback, with agent information
> management and runtime ownership migrating gradually into CAM Server.
> The first new Server scope is routing only; current camc agent information,
> lifecycle, runtime and existing Desktop/Mobile operation paths stay unchanged.
> This document describes the existing standalone implementation and its compatibility
> contract; it must not be read as the new architecture's dependency direction.

`camc` is the per-machine, single-file, stdlib-only Python CLI that owns the
local lifecycle of AI coding agents (Claude Code, Codex, Cursor, …). It is the
**source of truth** for agent execution on its host. The optional `cam` server
is a multi-machine API/UI aggregator that talks to camc over SSH and may cache
or present camc state, but camc owns the local runtime truth.

## 1. Design principles

- **camc-first.** Source of truth for local agent runtime state lives in
  `~/.cam/` JSON files. `cam` server is an aggregator/cache/UI surface for
  those runtime records; local execution state is born in camc.
- **Standalone.** Zero hard dependencies. Python 3.6+, stdlib only.
  Optional `rich` is feature-detected at runtime for pretty tables; ANSI
  fallback otherwise.
- **Thin CLI, fat services.** This is the direction, not the current state:
  today `cli.py` still contains substantial command logic. New work should
  push logic into service modules (`monitor`, `cron`,
  `transport`, `storage`, future `messaging`, …) and leave argparse handlers
  as thin shims.
- **Node-local scheduler.** Monitor observes an agent pane. Cron uses a
  node-local daemon to invoke `cron tick`; camc does not install or repair
  the user's system crontab.
- **One launch policy.** Run honors an explicit launcher or defaults to
  `none` (local), including on site-specific hosts. The FARM pause covers agents
  submitting/querying LSF and agents hosted inside LSF jobs through
  2027-01-04 inclusive; remote launch is opt-in for approved workflows.
  Expiration does not automatically restore the old default.
  Reboot reuses saved explicit `tool_launcher`, `tool_env`,
  `tool_dir`, `tool_args`, `autorun`, and `use_env_tool`, with explicit overrides winning.
  These settings live in `agents.json` (mode 0600); environment values and
  custom launcher prefixes are stored verbatim, including secrets. Legacy
  records missing values still require them to be supplied again. `auto` tries current allocation,
  battach, SSH, and qsub, then local if no transport starts the tool.
  Explicit `none` launches locally without injecting permission flags.
  Launcher-managed paths default to adapter-native autorun: Claude
  `--dangerously-skip-permissions`, Codex `--yolo`, Cursor `--force`, Pi `--approve`.
  Run/reboot accept `--autorun` and `--no-autorun` to override that default.
  Save the requested Boolean or null for reboot/recovery; explicit reboot
  overrides win. Tool-enforced restrictions remain authoritative.
  Reboot keeps the saved launcher; legacy records fall back to their effective
  `launcher_mode` when available. Only a record with neither uses the current
  default. Explicit reboot options override their saved counterparts.
  `--tl` abbreviates `--tool-launcher`. `q16g` selects
  `interactive_16g` with one core; `q128g` selects
  `interactive_128g` with sixteen cores. Both reuse project preparation
  and the Rocky 8.9/autorun qsub flags, without an automatic local fallback.
  `none` starts on the current host and does not migrate an LSF-hosted tool.

- **Stores own durable state.** JSON snapshots use fcntl-protected
  read-modify-write plus atomic rename where a store exists. Some legacy
  ledgers are still inline helpers in `cli.py`; the target is to move them
  behind service/store APIs.
- **Append-only ledgers.** `events.jsonl`, `messages.jsonl`, and
  `runs.jsonl` are append-only records. JSON snapshots are rewritten
  atomically.

## 2. File layout (`~/.cam/`)

| Path | Owner | Schema | Notes |
|---|---|---|---|
| `agents.json` | `AgentStore` | list-of-dicts, canonical schema below | Locked write, atomic rename |
| `agents.json.lock` | `AgentStore` | empty file, fcntl lock target | Held only during read-modify-write |
| `events.jsonl` | `EventStore` | one JSON record per line | Append-only; `rotate(max_age_days=30)` helper |
| `messages.jsonl` | inline (`cli.py`) | ledger of msg envelopes + turn records | Append-only best-effort today; see §6 |
| `cron/jobs.d/<job_id>.json` | `CronJobStore` | one active job per JSON file | Locked write, atomic rename, refuses corrupt overwrite |
| `cron/config.json` | `CronConfig` | global cron defaults | Auto-created on first cron add |
| `cron/runs.jsonl` | `cron.py` | per-fire history | Append-only |
| `cron/state.json` | `cron.py` | last tick state | Single-record |
| `cron/tick.lock` | `cron.py` | fcntl lock target | Prevents concurrent ticks |
| `cron/archive/` | `cron.py` | recycled job records | Removed/expired jobs are archived here |
| `configs/*.toml` | adapter loader | TOML adapter rules | Optional override of embedded configs |
| `context.json` | `_load_default_context` | legacy single-machine context | Optional env_setup |
| `archives/*.tar.gz` | `cli.cmd_archive_*` | transcript + agent metadata bundle | Created by `archive`, `rm --archive`, or pruning flows |
| `logs/monitor-<id>.log` | monitor subprocess | monitor loop log | Main monitor logger output |
| `logs/monitor-<id>.stderr` | monitor subprocess launcher | monitor subprocess stderr | Created by `run` / `heal` launch paths |
| `cron/cron.log` | node-local scheduler | cron tick stdout/stderr | Human-readable cron log |
| `pids/<id>.pid` | monitor subprocess | monitor process pid | Self-cleanup on exit |
| `tunnel/token` | `tunnel.py` serve | hex token (0600) | Auto-generated on first `tunnel serve` |
| `tunnel/serve.json` | `tunnel.py` serve | `{pid, port, ts}` | Removed on clean exit |
| `tunnels/<m>.json` | `tunnel.py` keeper | keeper state card `{state, local_port, ssh_pid, …}` | 60s TTL; stale = keeper dead |
| `tunnels/<m>.token` | `tunnel.py` keeper | remote token copy (0600) | Fetched over ssh at connect |
| `tunnels/<m>/outbox/<id>.json` | `tunnel.py` submit | queued request (tmp→rename) | Flushed by keeper when tunnel returns |
| `tunnels/<m>/inbox/<id>.json` | `tunnel.py` keeper | flushed reply | Read+deleted by `tunnel inbox` |
| `logs/tunnel-serve-audit.jsonl` | `tunnel.py` serve | one JSON record per request | Append-only; never logs tokens |
| `camb/serve.token` | camb `--serve` | hex token (0600) | Host endpoint auth; auto-generated |
| `camb/serve.json` / `camb/serve.pid` | camb `--serve` | endpoint card / pid | `--ensure` idempotent start |
| `camb/reverse.json` / `camb/reverse.pid` | camb `reverse` | maintainer state card / pid | `reverse up/down/status` |
| `camb/serve-audit.jsonl` | camb `--serve` | one JSON record per request | Append-only; never logs tokens |
| `pids/tunnel-<m>.pid` | `tunnel.py` keeper | keeper process pid | Self-cleanup on exit |

`/tmp/cam-sockets/cam-<id>.sock` holds the tmux server socket for each
agent. This is **machine-local** even on NFS-shared `~/.cam/` — that's how
camc isolates a session to one host across a cluster.

## 3. Canonical agent record

The single normative schema for agent records. Lifecycle-related store / CLI
commands produce or consume records in this shape. (See also
`src/cam/core/agent_schema.py` for the unified version on the cam side.)

```jsonc
{
  "id":             "8-char hex",                  // uuid5(hostname+ts+rand)[:8]
  "session_id":     "<id>-0000-0000-0000-000000000000 OR real Claude UUID",
  "task": {
    "name":         "human label",
    "tool":         "claude|codex|cursor|...",
    "prompt":       "initial prompt or empty for interactive",
    "auto_confirm": true,
    "auto_exit":    false,
    "auto_exit_enable": false,
    "tags":         []
  },
  "context_id":     "",                            // cam-side UUID (empty in pure camc)
  "context_name":   "",
  "context_path":   "/abs/workdir",
  "transport_type": "local|ssh",                   // how cam deployed it; NOT where tmux lives
  "status":         "alive",                         // alive|dead
  "state":          "running",                       // alive: idle|running; dead: stopped|failed|killed
  "phase":          "initializing",                  // alive: initializing|started; dead: null
  "tmux_session":   "cam-<id>",
  "tmux_socket":    "",                            // override; default /tmp/cam-sockets/<session>.sock
  "tmux_bin":       "/usr/bin/tmux",               // pinned per-session
  "tmux_version":   "tmux 3.4",
  "pid":            12345,                         // monitor subprocess pid
  "hostname":       "short-or-fqdn",               // tmux session host (machine-local!)
  "started_at":     "2026-05-25T00:00:00Z",
  "completed_at":   null,
  "exit_reason":    null,
  "retry_count":    0,
  "cost_estimate":  null,
  "files_changed":  []
}
```

**Legacy fields tolerated** (read-only, never written): `session` →
`tmux_session`, `path` → `context_path`, `monitor_pid` → `pid`, flat
`tool/prompt/name/auto_exit` → nested `task.*`. The `_sf()` / `_tf()`
helpers in `cli.py` provide transparent access across both shapes.

## 4. Module map (`src/camc_pkg/`)

Current snapshot as of the active 2026-06 refactor discussion. LOC is approximate
and should not be treated as a correctness metric; the generated `src/camc` /
`dist/camc` artifacts are built from these modules and are not edited directly.

| Module / area | Approx LOC | Responsibility | Refactor note |
|---|---:|---|---|
| `cli.py` | 6,840 | Main argparse parser + most `cmd_*` handlers | Biggest maintainability target; feature command adapters should move out |
| `cron.py` + `cron_loop.py` | 2,005 | Host cron, cron workers, per-agent loop records | Core/service logic is already partly modular; CLI shims still live in `cli.py` |
| `api_*` | ~1,500 | Direct API profiles, routing, tokens, metadata, and Codex catalog | Keep native endpoint contract small |
| `monitor.py` + `monitor_features.py` | ~1,030 | Long-running pane observer, auto-confirm, state management | Core monitor path; do not remove for size |
| `transport.py` + `runtime_env.py` | ~1,300 | tmux operations, tool/path/env hardening | Critical for SITE-A/DC stability |
| `fast_capture.py` + `prelude/*` | ~600 | Data-plane fast path for capture and simple send text using `agents.json`, `--no-fast-path` rollback, and build-time hook registry | Release-sensitive; see `docs/camc-refactor-development-plan.md` |
| `storage.py` | ~240 | Agent JSON store and event log | Preserve locking and atomic writes |
| `formatters.py`, `utils.py`, `detection.py`, `system_prompt.py` | ~1,000 | Supporting features and compatibility | Review deletion only with usage evidence |
| `machine_store.py`, `remote.py` | ~380 | Internal registry and SSH helpers required by the tunnel backend; legacy machine/context/sync commands remain retired | Tunnel dependency |
| `bridge.py` | ~440 | Fleet bridge ferry (hub mailbox + tunnel fast path, bridge-protocol-v1) | Hub-centric; see `docs/desktop/bridge-protocol-v1.md` |
| `tunnel.py` | ~700 | Per-machine persistent SSH tunnels: keeper + serve + route/submit + mailbox fallback | Hub-less peer path; §6a |

**Service boundary today.** Core feature modules exist, but the CLI adapter
layer is still monolithic. `cli.py` contains the parser and substantial feature
logic for lifecycle, archive, msg, cron, API, capture/send/key,
and maintenance commands. The simplification target (§9 and
`docs/camc-refactor-development-plan.md`) is to demote `cmd_*` handlers to thin
shims that delegate to feature services.

## 5. Monitor — observer-only contract

`run_monitor_loop(session, agent_id, config, store, …)` in `monitor.py`.
Spawned as `camc _monitor <id>` subprocess (`start_new_session=True`) so
it survives CLI exit.

Loop, every ~1s:

1. **Health check** (every 15s): retry failed tmux queries; retain the state
   if its server is still alive. Confirmed disappearance without an exit
   receipt becomes `dead/failed` with a reason.
2. **Capture** (`capture_tmux`) → hash (last status-bar line stripped to
   avoid Claude's spinner-alternation false changes).
3. **Aux signals** (optional, per-adapter): `busy_pattern` (working),
   `done_pattern` (just finished). Tuned per tool in `<tool>.toml`.
4. **Auto-confirm** (5s cooldown):
   - Build `tail_lines` from last 5 non-empty lines.
   - Compute `bare_prompt` (whole line is `❯` / `>` / `›`).
   - Run `should_auto_confirm(output, config)` — scans `lines[-config.confirm_recent_lines:]` against `[[confirm]]` rules.
   - **1-spam guard**: if response would be `1` and `tail_lines` already
     contain `1{3,}`, suppress and apply ~60s cooldown. Prevents
     blasting `1`s when an earlier confirm misfired into prose.
   - Dispatch via `tmux_send_input` / `tmux_send_key`.
5. **Activity**: changed output or busy signals → `alive/running/started`.
6. **Idle detection**: screen stable 60s + input prompt visible →
   `alive/idle/started`. Fast-track to 5s for done signal + bare prompt.
7. **Auto-exit** (opt-in): idle + nobody attached + `auto_exit=true` →
   stop the session and record `dead/stopped`.

There is no task-completion agent state. Finished work returns to idle;
normal process exit is stopped, unsuccessful exit is failed, explicit kill
is killed. The `completed_at` field is an exit timestamp only.
Legacy records normalize on read and persist in the new form on the next
write: legacy completed → dead/stopped; semantic work states → alive/running.
Adapter TOML state/completion sections and their camc parsers have been removed.

Startup remains `alive/running/initializing` until the monitor sees tool
readiness (and acknowledges the initial prompt when applicable). The pane
worker supervises startup: early exit, tool readiness timeout, or the overall
600-second launcher/tool deadline produces `dead/failed` with `exit_reason`.
Queue waiting does not consume the adapter's boot timer, but counts toward
that overall deadline. Arbitrary tools have no TUI readiness contract and
become started when their process is spawned. `run` returns after creating
the pane; startup supervision continues in its worker. Stale monitors cannot
write into a newer launch generation or replace a dead state with idle.

Pi uses separate bounded deadlines: 60 seconds for its version preflight,
then 180 seconds for startup readiness. These are deadlines rather than
fixed sleeps. A local `none` launch keeps its native permission flags;
the existing auto-confirm policy may accept the current workspace's initial
trust selection through `pi.boot.toml`. The trust menu is not readiness.
Only the actual editor/working UI can advance the agent to `started`.

**Self-heal**: monitor catches exceptions and restarts itself up to 5
times with exponential backoff (5s, 10s, 15s…). Crashes beyond that need
external heal. A monitor crash records `monitor_error`; it does not declare
a still-running tool dead.

**What monitor does NOT do**: it does not write to `messages.jsonl`, does
not run cron jobs, does not invoke other agents, does not modify
`agents.json` beyond lifecycle and monitor metadata. That separation
is the "observer" half of "monitor as observer only".

## 6. Mailbox — `camc msg` protocol

Ledger: `~/.cam/messages.jsonl` (append-only). Pane injection is a
best-effort wake-up; **the ledger is source of truth**.

Local and Server messages use the same reference policy. New internal IDs
are full 32-character hex UUIDs; text CLI output uses a unique eight-character
prefix, extending by four characters on collision. `read`, `show`, `wait`
and `reply` resolve short prefixes against the ledger and saved Server
contexts before executing. An ambiguous prefix reports candidates without
submitting or mutating anything. Exact legacy IDs retain priority, including
old eight-character and opaque IDs. Pane markers, reply instructions and
`reply_to` display blocks use the same short-reference policy. Wait matching
accepts unambiguous short markers and historical full markers. JSON, raw ledger
output and protocol envelopes keep full IDs; reply bodies are never reformatted.
No existing ledger or Server context is rewritten.

### 6.1 Record kinds

```jsonc
// On send (envelope):
{ "msg_id": "e03371f8",  "to": "<id|name>",  "tmux_session": "cam-<id>",
  "text": "...", "status": "sent", "timeout_s": 600,
  "target_id": "...", "target_name": "...", "expect_reply": true,
  "ts": "2026-05-25T08:25:24Z" }

// On delivery (envelope flip):
{ "msg_id": "e03371f8", "status": "delivered", "ts": "..." }

// Thread turn (also written for each send and reply):
{ "record": "turn", "schema": "camc-msg/1", "msg_id": "e03371f8",
  "seq": 1, "kind": "message", "from_id": "...", "from_name": "...",
  "to_id":  "...", "to_name":  "...", "text": "...", "ts": "..." }

// Delivery sidecar (used by `msg read`):
{ "record": "delivery", "schema": "camc-msg/1", "msg_id": "...",
  "seq": N, "mailbox_id": "agent:<id>", "to_id": "...", "to_name": "...",
  "ts": "..." }

// Read marker (set by `msg read --mark`):
{ "record": "read", "schema": "camc-msg/1", "msg_id": "...", "seq": N,
  "mailbox_id": "agent:<id>", "ts": "..." }
```

### 6.2 Commands

```
camc msg send <to> -t "<text>"             # blocks until reply / timeout
camc msg send <to> -t "<text>" --no-wait   # fire-and-forget
camc msg wait <msg_id>                     # later wait on a prior --no-wait send
camc msg reply <msg_id> -t "<text>"        # append reply to thread (from receiver side)
camc msg read [<msg_id>] [--next] [--mark] # inbox; --next pops oldest unread
camc msg show <msg_id>                     # raw ledger records for one id
camc msg list [--for <to>] [--limit N]     # recent legacy summary
```

`<to>` resolves via `AgentStore.get()`, which tries exact id, exact
`tmux_session`, id prefix, exact name, name prefix, and numeric `camc list`
index. Mailbox id is derived as `agent:<id>` when the receiver resolves,
otherwise `session:<tmux_session>` and finally `label:<arg>`.

### 6.3 State machine (current vs target)

Current (implemented):

```
SEND → ledger has {status:sent} + thread turn (seq=1)
DELIVER → injection succeeded → ledger has {status:delivered}
READ (--mark) → ledger has {record:read, mailbox_id, seq}
REPLY → ledger has thread turn (seq=2, kind=message) + first legacy status=replied
SENDER WAIT detects an existing status=replied, ledger-polls expected replies,
or legacy pane-scrapes and records the first reply; `msg read <id>` replays all turns
```

Target (**F-04**, see §9.4): add an explicit `claim → pending → reply`
state machine — the receiver explicitly *claims* a message before
processing, exposing a `pending` set so a crashed receiver can be
detected by the sender. The current model has no claim record; the
wait loop times out after `timeout_s` (default 600s) with no way to
tell "still processing" from "dead".

### 6.4 Known gaps

- **No claim phase.** Sender can't distinguish slow vs dead receiver. → **F-04**
- **Pane injection is brittle.** If the receiver is mid-Bash, the injected
  text is consumed by the running command. Mitigation today: best-effort
  retry + ledger-as-truth.
- **No fan-out.** `to` is single-recipient. Broadcast requires N sends.
- **No back-pressure.** Sender sees no queue depth.

## 6a. Local CAM Server lifecycle

Python camc 1.2.213+ exposes the shared Python 3.6 setup implementation
(`camc_pkg/server_setup.py`) as a local service command:

```sh
camc server                    # default: start; reuse a healthy process
camc server start --bundle /path/to/cam-server.bundle
camc server status --json      # read-only; exit 3 when absent
camc server stop
```

First installation requires a matching Linux CPU bundle and `.json` manifest.
Setup discovers release data beside the resolved camc executable or in a
previously installed release. `--config` selects an existing custom config.
Paths and credentials belong to the invoking user; nothing is hardcoded to
a particular account or hostname. Status output omits credentials. Stop
verifies process ownership/configuration/identity and leaves agents, tmux
sessions and monitors running. Ordinary run/list/version commands do not
start the service. See [standalone setup](cam-server-standalone.md) for
validation, rollback, isolation and release details.

Agent operations retain the local CAM Server routing path and the existing
fleet bridge compatibility path. A Server alone does not establish a route:
an authorized Client must connect the participating Servers. Remote setup and
connection management are available through CAM TUI Nodes or `camc node
add/sync` with the matching Client daemon; no TUI window is required. See the
[CAM Server Spec](cam-server-spec.md) for current roles, LSF/TLS access and
service/update behavior.

The Python `camc tunnel` command, `_tunnel_keep` daemon and machines.json
routing path are retired. Existing machine configuration and tunnel
inbox/outbox files are preserved without automatic migration or request
replay. Existing fleet bridge protocol support is retained for Desktop and
Mobile clients. Historical tunnel reports describe older versions only.

## 7. Cron — external tick contract

`cron.py` + `cmd_cron_*` in `cli.py`. Backed by one active job file per entry under `~/.cam/cron/jobs.d/`.

### 7.1 Commands

```
camc cron add --name N --every 10m  -- <command and args>
camc cron add --name N --daily HH:MM -- ...
camc cron add --name N --at  '2026-05-26T03:00Z' -- ...
camc cron add --name N --in  '30m' -- ...
camc cron list
camc cron rm <name|id>
camc cron tick                             # the external tick entry point
```

### 7.2 The tick

A node-local scheduler invokes `cron tick` for scheduled jobs and agent
loops. The manual tick entry point remains available. Legacy system
crontab entries are left untouched; camc no longer installs or repairs them.

`camc cron tick` then:

1. Acquires `~/.cam/cron/tick.lock` (fcntl). If held, exit immediately.
2. Loads `cron/config.json` and scans `cron/jobs.d/*.json`; corrupt files fail closed.
3. For each `is_due(job, now)` → fork+exec the job's command.
4. `_append_runs(record)` writes to `runs.jsonl` for each fire.
5. `_write_state(...)` updates `state.json` (last fire ts, etc.).
6. `recycle_job(...)` archives one-shot, expired, or over-failed jobs.

### 7.3 Hostname filtering

A job has an optional `host` field. On NFS-shared `~/.cam/cron/jobs.d/`,
only the host whose `socket.gethostname()` matches the `host` field
actually fires. This mirrors the agent-level `hostname` filter.

### 7.4 Self-heal hook

The maintenance phase of `camc heal` checks the node-local scheduler when
local cron work exists. It does not edit system crontab. Agent monitor
first reconciles local live-tool evidence regardless of the recorded label.
A verified tool process under pane 0 restores stale terminal records to
`alive/started`, clears old exit metadata/receipts, and classifies idle/running.
Empty shells and transport-only processes do not revive records. Preparation with a missing launch
worker becomes failed after a short spawn grace period.
Maintenance and orphan discovery also run with no running agents. Orphan
adoption requires an owned socket and the current HOME; sessions belonging
to another HOME are left alone.

## 8. Tmux transport contract

All session operations go through `transport.py`. Sockets in
`/tmp/cam-sockets/cam-<id>.sock`. tmux binary is pinned at session
creation (`tmux_bin` field) so a per-host tmux upgrade doesn't break
existing sessions.

| Op | Function | Notes |
|---|---|---|
| Create | `create_tmux_session(id, cmd, cwd, env_setup, inherit_env)` | Unsets `TMUX`/`TMUX_PANE` and `CLAUDECODE`; starts a 220x50 session with history-limit 50000 |
| Exists | `tmux_session_exists(id)` | Uses the session's pinned tmux binary and socket when available |
| Capture | `capture_tmux(id, lines=100)` | Captures visible/scrollback content, strips ANSI, falls back to `-a` on sparse output |
| Send text | `tmux_send_input(id, text, send_enter)` | Chunks long payloads; wraps multiline text in bracketed-paste markers |
| Send key | `tmux_send_key(id, key)` | Single-key dispatch |
| Attached | `tmux_is_attached(id)` | "Human in pane" check; suppresses auto-exit |
| Kill | `tmux_kill_session(id)` | Kills the tmux session; higher-level cleanup handles stale sockets/records |

**Multi-tmux-binary support**: `_tmux_bin_for_session(id)` reads the
running server's `argv[0]` so capture/send can target a session that was
created with a different `tmux` binary path than the one in `$PATH` today.
The runtime resolves the tmux binary before use and pins it to the session;
this does not require a machine registry.

## 9. Planned features (simplification roadmap)

The active implementation plan for this roadmap is now
`docs/camc-refactor-development-plan.md`. That document is the working plan for
control-plane/data-plane separation, fast-path policy, `agents.json` capture/send-text experiments, CLI feature-module extraction, and deletion/deprecation review.

Forward-looking work items. Each gets a stable feature ID (`F-NN`) so it
can be referenced from issues, commits, and other docs without re-typing
the description. §9.6 is **not** numbered — it documents the current
design that is already in place.

### 9.0 Planned features index

| ID | Feature | Section | Touches | Status |
|---|---|---|---|---|
| **F-01** | Thin CLI (move logic out of `cmd_*` handlers) | §9.1 | `cli.py`, new `messaging.py` / `archive.py` / `preflight.py` / `heal.py` | planned |
| **F-02** | Service module shape (uniform `XService` interface) | §9.2 | all service modules | planned |
| **F-03** | Common `BaseJsonStore` mixin (fcntl + atomic rename) | §9.3 | `storage.py`, `cron.py` | planned |
| **F-04** | Mailbox `claim → pending → reply` state machine | §9.4 + §6.3/§6.4 | `messages.jsonl` schema, new `messaging.py` | planned |
| **F-05** | Monitor observer-only + pluggable `rule_engine` | §9.5 + §5 | `monitor.py`, new `rule_engine.py` | planned |
| **F-07** | Control-plane/data-plane split + fast-path governance | refactor plan | `build_camc.py`, `prelude/*`, `fast_capture.py`, hot-path tests | active |

Cross-refs from earlier sections:

- §6.3 **Target** state machine → **F-04**
- §6.4 **Known gaps** (no claim phase) → **F-04**
- §5 **Monitor loop** (today: detection + auto-confirm + idle in one loop) → **F-05**
- §2 `messages.jsonl` row owner = "inline (`cli.py`)" → **F-01** + **F-04** move it behind a service

### 9.1 F-01 — Thin CLI

Today `cli.py` has 5371 lines with logic inside `cmd_*` handlers.
Target: each handler ≤ 20 lines, delegating to a service.

Move targets (already factored or pending):

| `cmd_*` | Move to |
|---|---|
| `cmd_msg`, `_msg_wait_loop`, `_msg_inject`, `_msg_ledger_*` | new `messaging.py` |
| `cmd_heal`, `_kill_all_monitors`, orphan-scan | `monitor.py` (or new `heal.py`) |
| `cmd_archive_*`, `_jsonl_summary` | new `archive.py` |
| `cmd_prune`, `_find_session_in_use` | `storage.py` |
| Preflight (`_preflight`) | new `preflight.py` |

Target: CLI remains pure dispatch; services become independently testable.

### 9.2 F-02 — Service modules

Stable interface for each service:

```python
class XService:
    def __init__(self, store, events, config): ...
    # public API mirrors the camc CLI surface
```

Today the only ones close to this shape are `CronStore` / `AgentStore` /
`EventStore`. The rest are loose-function modules.

### 9.3 F-03 — Common stores (`BaseJsonStore` mixin)

All stores should share:

- `~/.cam/<file>.json` for state, `~/.cam/<file>.json.lock` for fcntl, and
  `<file>.tmp` + atomic rename for writes.
- Optional `.bak` recovery files only if we deliberately add that feature
  later; current stores do not create backups.
- Append-only `.jsonl` for event ledgers.
- Atomic rename on every write.
- `from_dict` / `to_dict` schema accessors.

Target: share locking and atomic-write helpers between `AgentStore` and
cron job storage where their contracts match.

### 9.4 F-04 — Mailbox `claim → pending → reply` state machine

Today: `sent → delivered → (turn:reply) → resolved` with no explicit
"receiver is processing".

Target:

```
              ┌──── timeout ────────────┐
              ▼                          │
SENT ──► DELIVERED ──► CLAIMED ──► REPLIED
              │            │
              └─ orphan ───┴─► CANCELLED
```

New ledger record types:

```jsonc
{ "record": "claim",   "msg_id": "...", "by_id": "...", "ts": "..." }
{ "record": "cancel",  "msg_id": "...", "reason": "...", "ts": "..." }
```

Sender's `wait_loop` returns:

- `replied(text)` — normal completion
- `claimed_but_silent(elapsed)` — receiver claimed but exceeded
  `timeout_s` without reply → suggests stuck (not dead)
- `never_claimed(elapsed)` — receiver never claimed → suggests dead

### 9.5 F-05 — Monitor as observer only (pluggable rule engine)

Today `monitor.py` runs detection + auto-confirm + state + idle + auto-exit
+ stuck fallback inside one loop. Target:

```
monitor.capture(session)  ──┐
                            ├─► rule_engine.evaluate(output) → Actions
monitor.last_state          ┘                                  │
                            ┌──────────────────────────────────┘
                            ▼
                  transport.dispatch(Action)
```

`rule_engine` is pluggable — confirm rules, state rules, idle rules all
become discrete evaluators. Monitor only schedules captures and
dispatches actions. Easier to test, easier to extend with new tools.

### 9.6 Tool resolution

Tool resolution uses the runtime environment, adapter policy and explicit
`--tool-dir`. The former machine-registry proposal has been retired.

### 9.7 Cron scheduling

The node-local daemon schedules ticks. The tick and worker retain their
locking, host filtering and run-id deduplication contracts. System crontab
management has been removed.

## 10. Drift from older docs

Decisions taken while writing this spec:

| Older doc | Status | Action |
|---|---|---|
| `docs/archive/architecture-full.md` (2026-03-27) | Still mostly accurate for cam-side | Keep; this spec supersedes for camc-side specifics |
| `docs/archive/migration-v3-unified.md` | The roadmap that produced today's state | Keep; this spec is the *current state* version of that roadmap |
| `docs/heal-hooks-spec.md` | Implemented; details in §5 (self-heal) + `cmd_heal`; future move per **F-01** | Keep; pointer added |
| `docs/camc-cron-spec.md` | Implemented; details in §7 | Keep; pointer added |
| `docs/exit-stop-kill-migrate-spec.md` | Implemented; commands in §4 + `cli.py` subparsers | Keep |
| `docs/session-id-and-migrate-spec.md` | Implemented; canonical schema in §3 | Keep |
| `docs/auto-confirm-flow.md` + `docs/auto-confirm-strategy.md` | Implemented + extended (1-spam, anchors); §5 | Keep |
| `docs/archive/*` | Already labeled legacy | No action |

No docs were moved or deleted as part of this reorganization. The new
canonical entry point is `docs/camc-spec.md` (this file).

## 11. Quick-reference

```
# Lifecycle
camc init                                # first-time setup
camc run "<prompt>" -n <name> --tool claude --path ...
camc list                                # current host only
camc status <id>
camc attach <id>                         # tmux attach
camc attach <node>:<agent>               # saved SSH Node -> owner tmux (1.2.214+)
camc attach <agent> --client-config FILE # optional private Client config for remote attach
camc exit  <id>                          # graceful /exit, tmux stays
camc stop  <id>                          # SIGTERM tool, tmux stays
camc kill  <id>                          # tear down session
camc reboot [<id>]                       # fresh session; omitted ID means verified current agent
camc reboot --tl q128g                   # current agent, override launcher only
camc reboot --api opus55 --tl q128g      # override API and launcher; keep other settings
camc migrate <id>                        # alias for reboot

# Interact
camc capture <id> [--lines N]
camc send <id> -t "<text>"
camc key <id> --key Enter

# Inter-agent
camc msg send <to> -t "..."
camc msg read [<id>] [--next] [--mark]
camc msg reply <id> -t "..."

# Cleanup / maintenance
camc heal                                # restart dead monitors on this host
camc heal --upgrade                      # kill all monitors so they pick up a new binary
camc prune                               # drift fix; --orphans also removes records
camc rm <id> [--archive]
camc archive list
camc archive info <id-or-archive>
camc archive summary <id-or-archive>
camc archive show <id-or-archive>

# Scheduling
camc cron add --name <n> --every 10m -- <cmd>
camc cron tick                           # manual/internal scheduler tick
camc cron list
camc cron rm <id-or-name>

```

The retired `apply`, `machine`, `context` and `sync` commands are no longer
part of camc. Use `run --path` to select a workspace. Existing registry files
are left untouched for older CAM consumers. The one-time `db-migrate`
command and the no-op `skills add/rm` commands have also been removed;
`skills list` and `skills install` remain available. The latter explicitly
installs bundled skills into tool-specific HOME directories. `run` prefers a
current/newer HOME copy and otherwise installs a project fallback; it does not
update HOME automatically. Customized existing copies are preserved unless
explicitly forced. The one-time `managing-camc-connections` helper is kept
outside the bundled inventory. See [skill installation](camc-skills.md).

Headless connections use `node add`, `node list` and `node sync [NAME]`.
`add` and `sync` automatically start/reuse the existing background Client;
no separate public relay/connect command is required. Omitted NAME syncs every
configured Node, retaining successful Nodes if another fails. This scoped
`node sync` is separate from the retired top-level `sync` command.
See [Node connections](camc-node-connections.md).

## 12. Doc map

This file is the **canonical current spec** for camc. It cites the existing
detailed docs in place rather than copying their content:

- Architecture diagram (full system, cam + camc + transport): `docs/archive/architecture-full.md`
- Cross-interface CAM Server / Client behavior standard (Desktop / TUI / Mobile / routing / idempotency): `docs/hub-server-spec.md`
- Mermaid version: `docs/archive/architecture-mermaid.md`
- Roadmap that produced today's state: `docs/archive/migration-v3-unified.md`
- Active camc refactor plan: `docs/camc-refactor-development-plan.md`
- Heal details (Phase 1 / 2 / 2.5 / 3): `docs/heal-hooks-spec.md`
- Cron details (parsing grammar, lock, hostname filter): `docs/camc-cron-spec.md`
- Exit / stop / kill / migrate semantics: `docs/exit-stop-kill-migrate-spec.md`
- Session ID + migrate edge cases: `docs/session-id-and-migrate-spec.md`
- Auto-confirm rules & patterns: `docs/auto-confirm-flow.md`, `docs/auto-confirm-strategy.md`, `docs/claude-permission-patterns.md`
- Postmortems: `docs/postmortem-agent-lifecycle-bugs.md`, `docs/cases/`
- Legacy (do not depend on): `docs/archive/`

### Automatic allocation reuse order

Auto keeps the self → battach → SSH → qsub → local fallback order. Within
reusable allocations, try descending numeric LSF job ID (newest ID first),
independent of project or tool affinity. This is an ID ordering, not a
submission-timestamp guarantee across LSF job-ID rollover. Keep distinct
jobs on the same host; a full or failed candidate advances to the next one.
Existing ownership, RUN, standalone-shell, resource and target-environment
checks still apply. Explicit job/host selection is unchanged.

### Explicit resource launcher aliases (v1.2.238)

`--tool-launcher c<N>g<M>` (also `--tl`) requests a new allocation,
using `interactive_asic_<M>G_33D` and `-n N`. N is a positive integer;
M is one of 16, 32, 64, 128. Examples: c2g16, c4g32, c8g64,
c16g128, c4g128. These are qsub configuration names verified with
list_queues, not invented scheduler queue names. Core availability and
scheduler permission remain subject to submission validation. Explicit
resource launchers do not reuse allocations or silently fall back locally.
The auto policy is unchanged. This command is for human-authorized manual
submission; tests must not submit jobs. The 33D configuration has both
CPU and wall-time limits; do not promise 33 days for all workloads.

### Persistent Devin sessions on shared Home

Devin's adapter declares `[session_storage]`, independently of disposable
runtime overlays. New launches select native `DEVIN_SESSION_STORE=files` and
`DEVIN_SESSIONS_DIR=~/.cam/devin-sessions/<agent-id>` (expanded against the
effective user's Home). Devin appends `cli/`; native metadata and conversation
logs use `sessions/<native-id>/meta.json` and `log.jsonl`. Authentication, Home,
and XDG configuration are not relocated by CAMC.

All launcher targets receive the same two session variables. Local execution,
including auto's local fallback, inherits the prepared runtime environment.
Inherited parent session variables are recomputed for a child agent. Explicit
`--tool-env` session settings take precedence and remain the user's policy.
Default directories are private (0700); existing unsafe/symlink targets fail
with a clear preparation error rather than falling back to a global database.
The secret-free `runtime.sessions` record reports the selected path/backend.

The path follows the agent ID across reboot and execution hosts; stop/reboot/rm
do not delete history. Reboot still starts a fresh conversation unless a
separate supported native-resume workflow is used. Native session ownership
locks remain enabled: never open two writers on the same conversation.

Existing running agents and global `~/.local/share/devin/cli/sessions.db*` are
not changed. There is no automatic migration from that database, and an ATIF
transcript export is not assumed to be a native-importable session. Preserve
the old files; use a verified migration or an explicit history handoff. This
change removes cross-agent contention on the global SQLite store, not all NFS
failure modes. See [verification and recovery limits](testing/devin-nfs-session-storage-20261208.md).
