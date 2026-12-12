# Advisor (adv) — independent preview

Advisor owns its CLI, event loop, prompt, SDK workers, skills/plugins, config,
checkpoints and packaging. CAMC, CAM Server, tmux and their Python modules are
not required in the default mode. It is not installed or started by CAMC.

The present controller/service backend supports **Linux + Python 3.6 standard
library**. Optional model review additionally needs a compatible Node and the
chosen SDK. This is dependency separation, **not OS-independent execution**.
See [design and portability boundary](DESIGN.md).

## Run from source or an extracted Advisor package

Keep this directory together. No CAM repository or PYTHONPATH is required:

```sh
python3 /absolute/advisor/adv --version
python3 /absolute/advisor/adv status
python3 /absolute/advisor/adv start --config /private/advisor.json
python3 /absolute/advisor/adv check --config /private/advisor.json
python3 /absolute/advisor/adv report --config /private/advisor.json
python3 /absolute/advisor/adv stop --config /private/advisor.json
```

`status` is the default. Other actions: `prompt`, `config`, `harness`, `skills`,
`plugins`; `--json` supports scripts. No `camc advisor` command is added.

Copy `config.example.json` and `prompt.md` into your own private directory,
change the Prompt path, and set `enabled: true`. Config and evidence must be
owned by you, regular files, not group/world writable. Default config selection
is `~/.advisor/<hostname>.json`, falling back to `~/.advisor/config.json`, never
another host's most recently edited file. Reports default to
`~/.advisor/reports/<hostname>/`; extensions to `~/.advisor/extensions/<hostname>/`.
No legacy `.cam` configuration is automatically migrated, discovered or enabled.

`adapter: "none"` is the default: an **empty monitoring scope**. The loop, CLI,
checkpointing and configured harness work without CAMC; empty scope reports
`no_targets`, does not claim CAM health, and does not call a model. The Python
`advisor.core.run(cfg, collect=...)` API accepts a structured snapshot provider;
additional target adapters can be added separately. No tool/session scanning is
implicit. `--once --config FILE` runs one cycle; ordinary `check` wakes an already
running service and waits for a newly begun report. It does not start a stopped
service. Timeout means unknown outcome: inspect `report` before retrying.

## Optional CAMC adapter

Explicitly select CAMC as a monitoring target and name its installed SDK:

```json
{
  "enabled": true,
  "adapter": "camc",
  "camc": {
    "sdk_root": "/absolute/camc-release/sdk",
    "cron_watchdog": false
  },
  "prompt_file": "/absolute/private/prompt.md",
  "model": null
}
```

Only this adapter imports CAMC modules. It checks the current user's agents
owned by this management hostname, monitor generations/progress, CAM Server,
SDK worker presence and enabled TCP entry. It does not modify agents, heal,
reboot, kill, send messages or run any LSF queries/submissions. A live remote
launcher is not proof that its tool is alive; missing evidence stays unknown.
Partial scans do not claim recovery. No terminal/session contents are read.

Set `camc.cron_watchdog: true` only to explicitly enroll mutual liveness with a
matching CAMC Cron. Advisor registers its **external entry path**, Python and
config; Cron does not need to ship Advisor or a model SDK. The reverse check
uses the selected CAMC SDK's scheduler lifecycle functions. An older scheduler
without the handshake reports `legacy_scheduler_requires_restart`; it is not
silently killed. Both peers must retain any model credential reference in their
startup environment. Config `enabled: false` and explicit `stop` prevent revival;
Cron `enabled: false` prevents its restoration. Neither peer repairs watched
agents automatically. Removing the external Advisor makes the optional Cron
check fail harmlessly, without blocking ordinary jobs.

## Optional SDK harness

`model: null` needs no Node, SDK or credentials. For model review, configure an
explicit, authorized model and local harness (no download or paid fallback):

```json
{
  "harness": {
    "type": "pi",
    "node": "/absolute/node",
    "sdk_dir": "/absolute/pi-coding-agent"
  },
  "model": {
    "id": "YOUR_AUTHORIZED_MODEL",
    "api": "openai-completions",
    "base_url": "https://provider.example/v1",
    "context_window": 32768,
    "key_env": "ADVISOR_API_KEY"
  }
}
```

The Pi 1.6.x/1.7.x Agent-core + AI SDK package layout is supported. Pi 1.6.0
requires Node >=22.19, which also needs a compatible Linux runtime. Its real SDK
is tested against a private loopback provider. Other optional `type` values:
`claude` (`@anthropic-ai/claude-agent-sdk`, anthropic-messages), `codex`
(`@openai/codex-sdk`, openai-responses), and `custom`. Claude/Codex are currently
SDK-interface-fixture tests, not production/native CLI end-to-end validation.
Optional absolute `executable` and package-relative `sdk_entry` select explicit
SDK resources. Legacy `model.node`/`model.sdk_dir` remain supported.

SDK workers receive bounded JSON through stdin, a fresh empty private HOME/CWD,
no ambient CAMC/tool skills, no automatic tools, and a deadline. Keys are passed
through stdin, never saved to reports. Default Pi allows one provider request
per review; native SDK review budgets count attempts, not audited internal
provider calls. Default bounds: 30s, 32KB input, 1024 output tokens, 24 attempts
per UTC day; failures back off 15 minutes. Unchanged active findings are reviewed
at most hourly. Healthy/empty scopes do not call a model. Prompt and extension
edits change the review fingerprint. Errors are recorded by type, without raw
provider bodies or keys. Keep persisted budgets after uncertain outcomes.

## Isolated extensions and skill

Configure only explicitly selected names:

```json
{"extensions":{"root":"/private/advisor-extensions","skills":["health-rules"],"plugins":["review-policy"]}}
```

Skills are `skills/NAME/SKILL.md`. Plugins are `plugins/NAME/plugin.json`:

```json
{"schema":"advisor-plugin/1","prompt_files":["rules.md"],"module":"index.mjs"}
```

Both plugin fields are optional. A module exports `instructions(evidence)` and
returns at most 4096 bytes of extra review rules. It runs only in the bounded
SDK worker, never the heartbeat loop. Selected paths are confined to their
Advisor directories; missing paths/symlink escapes/unsafe permissions fail
closed. `custom` harness selects an absolute `entry` inside the extension root,
exporting `review(input)` with `{assessment, usage, sdk_version}` output.
User modules are trusted code; this isolation is not an OS security sandbox.

The single `/advisor` operator skill is `skills/advisor/SKILL.md`. Its helper
uses the **co-installed Advisor runtime**, never searches CAMC installations.
It is not part of CAMC built-in skills and is not installed by `camc run` or
`camc skills install`. Copying only the skill without its runtime is insufficient.

## Lifecycle and packaging

One loop per UID/real Home/host. It sleeps in select, wakes on a timer or local
Unix request, and keeps only one pending wake while a bounded analysis process
runs. Heartbeats remain responsive during slow SDK calls. PID/start-generation
checks, private start/instance locks, stale grace and bounded exponential retry
protect optional peer recovery. Default standalone mode neither enrolls nor
starts CAMC Cron. No extra permanent watchdog process is created.

Runtime is node-local under `/tmp/advisor-<uid>/`; stop intent/registration must
be reestablished after reboot or runtime cleanup. If both mutual-liveness peers
exit, an explicit start or external service bootstrap is required. No OS startup
service is installed. Query `report` with its timestamp: `ready` describes the
inspection, not that watched agents are healthy. Reports/snapshots/state/change
files are bounded current snapshots, not an unbounded history.

Build an independent test package with Python 3.6:

```sh
python3 /absolute/advisor/package.py /tmp/advisor.tar
```

The archive contains Advisor and a checksum manifest, **no CAMC, Server or model
SDK**. CAMC/Server bundles reciprocally contain no Advisor. This preview is not
yet installed, released or enabled in production.
