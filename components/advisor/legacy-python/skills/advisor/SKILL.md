---
name: advisor
description: >
  Query and manage the independent SDK Advisor: show service health,
  findings, editable rules and configuration, or request an immediate review.
  Use for Advisor operations rather than ordinary agent task-review loops.
allowed-tools: Bash Read Edit Write
---

# Advisor CLI

Use `scripts/advisor.py` beside this skill. Resolve its actual path from the
loaded skill location; do not assume a particular tool's skill directory.
It uses the co-installed independent Advisor runtime on Linux Python 3.6+.
Keep this component together; it does not find or import a CAMC SDK by default.

```sh
python3 /absolute/path/to/advisor/scripts/advisor.py status
python3 /absolute/path/to/advisor/scripts/advisor.py report
python3 /absolute/path/to/advisor/scripts/advisor.py check
python3 /absolute/path/to/advisor/scripts/advisor.py prompt
python3 /absolute/path/to/advisor/scripts/advisor.py config
```

All commands accept `--config /absolute/config.json` and `--json`. Default invocation is `status`. The default config is
`~/.advisor/<hostname>.json`, with `config.json` as a legacy fallback.
Never choose another host's config by modification time.

| Slash-style invocation | What to do |
| --- | --- |
| `/advisor` or `status` | Show observed service/peer health, heartbeat and last cycle result. Distinguish process health from watched-agent findings. |
| `/advisor report` | Summarize the last report with its observation time, findings, recoveries and model outcome. It is a saved report, not a new inspection. |
| `/advisor check` | Request one immediate review and wait for a report begun after the request. Report findings and completion time; acceptance alone is not completion. |
| `/advisor prompt` | Show current rules. If the user asks to change them, edit the returned user Prompt file, preserving ownership/private permissions. Changes apply on the next review. |
| `/advisor config` | Show scope, intervals, limits and selected model. Edit only requested settings in the chosen user config; do not replace it with defaults. |
| `/advisor harness` | Show the configured SDK adapter and model. A configured adapter is not proof that its optional runtime is installed. |
| `/advisor skills` or `plugins` | List the selected Advisor-only extensions and their root; do not import the tool's own extension inventory. |
| `/advisor start` | Start/reuse the explicitly configured service. Report `disabled`, missing runtime or legacy Cron instead of claiming mutual liveness is active. |
| `/advisor stop` | Persist stop intent so Cron will not revive Advisor. Watched agents and ordinary Cron jobs stay untouched. |

`check` never starts a stopped service. It may use the already configured model
and budget. `--timeout SECONDS` bounds waiting; timeout is an unknown result,
not permission to submit the same check again. Inspect `report` before a retry.
Repeated wake-ups coalesce; one review may satisfy multiple callers.
After `start`, verify that the heartbeat advances. Cron should report `disabled`
in standalone mode; require `running` only when CAMC Cron mutual liveness was
explicitly enabled. A `starting` receipt is not proof of service health.

Read-only commands do not start processes, collect terminal history, change
state or call a model. `not_configured`, `no_report`, `not_running` and stale
timestamps must remain visible. Missing optional SDK/adapter requirements need an explicit compatible
installation, not a guessed checkout or a copied private configuration.

When setup is requested, create a host-specific private config and Prompt.
An initial independent config can keep `model: null`. With `adapter: none`
the scope is empty (`no_targets`), not a successful CAMC health inspection:

```json
{"enabled": true, "adapter": "none", "model": null, "prompt_file": "/absolute/private/prompt.md"}
```

Choose a model only from the user's requested/authorized configuration; no
automatic paid fallback or credential copying. Keep the referenced credential
available to both peers at startup. Do not rewrite configuration just to query
it, start a normal tool agent as a substitute, or restart watched agents.

This skill belongs to Advisor's own skill directory, outside CAMC built-ins.
Ordinary agent startup and `~/.cam/camc skills install` do not install it.
Load only the configured Advisor skills/plugins; never inherit tool HOME,
project or CAMC extensions.

To watch CAMC, explicitly choose `adapter: camc`, name `camc.sdk_root`, and
separately opt into `camc.cron_watchdog` if mutual liveness is wanted. Default
setup must not create `.cam`, start Cron or import `camc_pkg`. OS-independent
execution is not claimed; the current service backend is Linux-specific.
