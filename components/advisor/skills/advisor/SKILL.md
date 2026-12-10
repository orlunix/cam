---
name: advisor
description: >
  Operate the independent Advisor: query health/reports, run incremental checks,
  edit monitoring rules and selected extensions, select or roll back a pinned Pi
  engine. This is separate from CAMC and ordinary coding-agent prompt loops.
allowed-tools: Bash Read Edit Write
---

# Independent Advisor

Use the installed Advisor's `bin/adv` (or the user's `adv` entry). Resolve the
co-installed component, not a guessed CAMC/SDK path. Published packages include
Node; no system Python, Node, npm, Desktop or TUI is needed for standalone use.
Linux x86_64/glibc >=2.28 is the initial compatibility target. Python 3.6+ is
required only by the explicitly enabled CAMC Cron adapter.

## Supervision principle

Keep an assigned, unfinished goal moving until its acceptance conditions are
met, unless the user pauses or cancels it. Identify blockers, apply the smallest
implemented and authorized recovery, and verify that the original work resumes.
Check execution continuity first; assess meaningful progress against the goal
as that capability becomes available. Respect healthy waiting and explicit stop
intent; missing evidence is unknown, not proof of a stalled agent.

For concrete checks, defaults, babysitting and staged recovery, read
[references/supervision.md](references/supervision.md). The current SDK preview
provides read-only findings and advice; this principle grants no action tools.

| Invocation | Action |
| --- | --- |
| `/advisor` | `adv status`: distinguish service health from findings about watched targets. |
| `/advisor report` | `adv report`: show the saved report and its original timestamp. |
| `/advisor check` | `adv check`: wake an already running service and wait for a newly begun report. |
| `/advisor start` | Start/reuse the explicitly configured loop; verify advancing heartbeat. |
| `/advisor stop` | Persist stop intent; watched agents remain untouched. |
| `/advisor prompt` | Show the configured Prompt; edit only when requested. |
| `/advisor config` | Show sanitized model/scope/runtime choices. |
| `/advisor skills` or `plugins` | List only explicitly selected Advisor extensions. |
| `/advisor engines` | `adv engine list`: show local pinned SDK engine IDs and Pi versions. |
| `/advisor use VERSION` | `adv engine use VERSION`: validate and select a packaged Pi engine for subsequent cycles. |
| `/advisor rollback` | `adv engine rollback`: restore the previous engine, preserving checkpoints/budgets. |

All commands accept `--config /absolute/config.json` and `--json`. Default config
is `~/.advisor/<hostname>.json`, then `~/.advisor/config.json`; never pick another
host's file by mtime. Queries do not create services, install dependencies or
call models. The default `adapter: none` is an empty scope (`no_targets`), not
proof that CAMC agents are healthy. Use an explicit file/command/CAMC scope.

`check --timeout SECONDS` bounds waiting. Timeout is an unknown outcome; inspect
`report` before retrying. A wake acknowledgement alone is not completion. Repeated
wake requests coalesce. `once` runs a separate bounded cycle and shares the same
cycle lock and budget. Never clear state to bypass budgets or unknown outcomes.

Use only the user's explicit model/credential reference. No automatic paid
fallback or credential copying. Own skills/plugins are loaded from the configured
Advisor root only, never tool HOME, project or CAMC inventories. They are trusted
user code, not an OS sandbox. No watch-target repair or shell tools are granted
to the default SDK review. Production `start` needs explicit user authorization.

Pi upgrades are a build/release action: resolve the desired upstream version,
pin matching Agent Core/AI dependencies, keep lockfiles, build a new engine and
run package tests before installing it. Runtime selection never downloads npm
packages. Failed model/SDK calls do not automatically retry or downgrade. Rollback
selects the existing known package, it does not reset memory/checkpoints/budgets.

CAMC integration is optional. Choose `adapter: camc`; enable `camc.cron_watchdog`
separately, with explicit CAMC SDK/Python paths. TMPDIR must match that scheduler's
node-local runtime. Neither peer can restore both processes after both have
exited; an external bootstrap is then needed. This skill is not a CAMC builtin.
