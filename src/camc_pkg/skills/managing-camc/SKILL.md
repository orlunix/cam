---
name: managing-camc
description: >
  Manage AI coding agents (Claude Code, Codex, Cursor, Pi, Devin) locally or on
  connected CAM Servers with camc — the stdlib-only Python CLI. Use when
  the user wants to start an agent, send it a prompt, capture its
  output, attach to it, resume / reboot it, or clean up records.
  For inter-agent messaging use the camc-messaging skill. For cron/loops use
  camc-cron-loop. For diagnosing stuck agents use camc-diagnose.
  List local agents by default; use list --all for reachable remote agents.
  Target operations use Node:agent when needed. Interactive attach can reuse
  saved CAM Client SSH Nodes; CAM TUI provides managed terminal views.
compatibility: Requires ~/.cam/camc deployed by the camc release.
metadata:
  author: user
  tags: camc, cam, agent, agents, tmux, claude, claude-code, codex,
    cursor, pi, monitor, session, attach, capture, send, key, prune,
    reboot, resume, migrate, heal, server, node, forwarding, ai-agent,
    coding-agent, pm2, run, lifecycle
  category: infra
  requires-tools: camc, tmux
disable-model-invocation: false
argument-hint: "[run | list | capture <agent> | send <agent> -t '...' | reboot <agent> | attach <agent> | status <agent>]"
allowed-tools: Bash Read Glob Grep
---

# camc — local and cross-Server agent operations

camc starts AI coding agents (claude / codex / cursor / pi / devin) inside tmux
sessions, lets you send them prompts and read their output, and tracks
each agent's lifecycle. Every agent has its own tmux session, monitor
process, and tool conversation identity. Reboot preserves the agent ID
but starts a new tool conversation.
With a local CAM Server and an authorized Client forwarding connection,
the same CLI can address agents on other Nodes. A missing local agent is
not proof that the target does not exist remotely.

> **When in doubt, run `--help` first — never guess.** Flags drift
> between releases; the binary is the source of truth. `~/.cam/camc --help`
> for subcommands; `camc <subcommand> --help` for flags.

Agents are addressable by name or ID prefix. Use the displayed Node:ID target
for remote agents; legacy numeric indexes only address the local registry.

Resolve the exact name first, then the full agent ID or a unique ID prefix
(like Git: `2cd` can mean `2cd448a1`); explicit "ID ..." gives IDs priority.
If neither matches, grep both names and IDs, ignoring case. Find unknown
owners with `~/.cam/camc --json list --all`; include dead agents for recovery
and report unavailable Nodes. Act on a unique result using its full `Node:ID`;
otherwise show the candidates and ask, never guess or use a list index.
Agent abbreviations are separate from message/thread IDs. Read your own
identity from `CAMC_AGENT_ID` / `CAMC_AGENT_ADDRESS`, not the execution host.

## Quick Reference

| Task | Command |
|---|---|
| Start agent | `~/.cam/camc run "task" -n <name>` |
| Start interactively | `~/.cam/camc run -n <name>` |
| Resume Claude session | `~/.cam/camc run -t claude -n <name> --resume <session-id>` |
| Find agents across Nodes / unknown location | `~/.cam/camc list --all` |
| List local agents | `~/.cam/camc list` (or `ls`) |
| Start/reuse local CAM Server | `~/.cam/camc server` (or `server start`) |
| Inspect local CAM Server | `~/.cam/camc server status --json` |
| Stop local CAM Server | `~/.cam/camc server stop` |
| Status detail | `~/.cam/camc status <agent>` |
| Capture screen | `~/.cam/camc capture <agent> --lines 200` |
| Send text + Enter | `~/.cam/camc send <agent> --text "msg"` |
| Send text only | `~/.cam/camc send <agent> --text "..." --no-enter` |
| Send special key | `~/.cam/camc key <agent> --key Escape` |
| Attach interactively | `~/.cam/camc attach <agent>` (Ctrl+B D to detach) |
| Logs | `~/.cam/camc logs <agent> -f` |
| Reboot (fresh session, same agent ID) | `~/.cam/camc reboot [<agent>]`; omit the target only inside its verified agent context |
| Reboot locally (override a saved launcher) | `~/.cam/camc reboot <agent> --tool-launcher none` |
| Reboot through LSF (approved workflows only during the FARM pause) | `~/.cam/camc reboot <agent> --tool-launcher auto` |
| Update name/tag | `~/.cam/camc update <agent> --name x --tag T` |
| Stop pane 0 (keep tmux) | `~/.cam/camc stop <agent>` |
| Kill (force) | `~/.cam/camc kill <agent>` |
| Remove | `~/.cam/camc rm <agent>` (always kills tmux; `--archive` to save first) |
| Bulk cleanup | `~/.cam/camc prune --orphans` |
| Start with system prompt | `~/.cam/camc run "task" -n name --system-prompt "..."` or `--system-file <path>` |
| Run with an API profile | `~/.cam/camc run -t codex --api <name> --tool-launcher none -n <name> "task"` |
| Check/list API profiles | `~/.cam/camc api check` / `~/.cam/camc api list` |
| Show API defaults | `~/.cam/camc api default show` |
| Set a per-tool API default | `~/.cam/camc api default set -t codex <name>` |
| Clear a default (login) | `~/.cam/camc api default clear -t codex` |
| Use login for one run | `~/.cam/camc run -t codex --no-default-api -n <name>` |

**Other skill areas:**

| Area | Skill |
|------|-------|
| Inter-agent messaging (delegation) | camc-messaging |
| Cron jobs & prompt loops | camc-cron-loop |
| Diagnose stuck/failed agents | camc-diagnose |
| Set up local/VNC/LSF Servers and SSH connections | managing-camc-connections |

## Editable agent templates

For an independent Advisor watching one or multiple agents, read
`templates/advisor/README.md` beside this skill. Copy that folder into a
private workspace, then edit `template.json`, `prompt.md` and `loop.md`.
Prompt, skill selection, watched targets, loop and cron settings are editable.
Use the existing `run --system-file`, messaging and `cron` commands; do not
invent an Advisor command or another scheduler. Supervise startup through
`phase=started` before registering the selected schedule. Keep each target's
incremental progress in the Advisor's workspace, leaving watched workspaces
untouched. These are agent instructions, not enforced delivery/checkpoint
guarantees. A sent message, a reviewed slice and a repaired Worker are separate
facts. Never automatically resend an unknown delivery or revive a stopped
agent. Follow the template's setup, edit and cleanup instructions.

## Local CAM Server

Python camc 1.2.213+ provides `camc server [start|status|stop]`; the default
is `start`. First installation needs a matching `cam-server.bundle` and its
`.json` manifest beside the resolved camc executable, or supplied with
`--bundle /path/to/cam-server.bundle`. Later starts reuse the saved release
and a healthy process. An optional `--config` selects an existing custom
configuration. The command uses Linux Python 3.6+ and the standard library.

`server status` is read-only (exit 3 when not running); `--json` emits no
credentials. `server stop` stops the verified local Server only, leaving
agents, tmux and monitors running. Ordinary `run`, `list` and `version` do
not automatically start a Server. A running Server alone does not establish
remote routes: an authorized Client connection is still required.

For headless connections, first check `~/.cam/camc node --help` (older CLI
releases do not have it), then use:

```sh
~/.cam/camc node add HOST --name SHORT       # optional --port/--user/--key
~/.cam/camc node list
~/.cam/camc node sync SHORT                 # prepare/reconnect and refresh
~/.cam/camc node sync                       # all configured Nodes
```

`add` and `sync` start or reuse the existing `cam-clientd` in the background;
no TUI window or separate relay/connect command is needed. The matching
Client release, including its Server bundle, must be installed; Python camc
does not embed that binary. Existing Client configuration/identity is reused.
SSH authentication must already work. Connect both the local management Node
and remote Nodes for cross-Server forwarding. A failed Node remains configured
and does not roll back successful Nodes. See managing-camc-connections.

The old `camc tunnel` command and its keeper are retired; old machine
configuration and mailbox files remain untouched and pending legacy requests
are not automatically replayed.

## Bundled skills and HOME

```sh
~/.cam/camc skills list
~/.cam/camc skills install                 # all four supported tools
~/.cam/camc skills install --tool claude   # one tool only
```

HOME destinations are `~/.claude/skills`, `~/.codex/skills`,
`~/.cursor/skills` and `~/.pi/agent/skills`. `run` checks HOME content and
managed version metadata first. A current/newer HOME copy avoids a new
project copy; missing or stale HOME skills get a project-local fallback.
Ordinary launches never update HOME. Managed local copies can be refreshed
without replacing customized or untracked skills. Explicit `--force` on
`skills install` permits replacing an existing official skill in HOME.

`managing-camc-connections` is a one-time setup helper at a fixed location,
outside the bundled official inventory. Use the separately installed helper
(shared installation: `/opt/cam/shared/skills/managing-camc-connections/`);
neither `run` nor `skills install` distributes it into every project.

## API profiles and login

`--api NAME` explicitly selects a profile from `~/.cam/api-models.json` for
Claude, Codex or Pi. Run `~/.cam/camc api check` before relying on a profile.
API profiles support local and remote launchers. New API runs connect directly
by default. Add `--proxy` to enable CAMC retries, effort remapping and cache
statistics; direct mode uses the tool's native behavior and upstream model IDs.
Each profile selects its own provider URL and credential source; multiple
providers coexist without sharing credentials. `api check --provider ID` checks
a specific provider. With `--proxy`, local/current-allocation runs use a local
loopback proxy; remote launchers start it beside the tool. Direct remote runs
start no proxy. Both remote modes use private 0600 credential launch files,
removed after tool startup, without secrets in launcher argv. Reboot/launcher
retain the saved choice; `--no-proxy` changes a saved proxy run to direct.
Existing running agents are unaffected. See `docs/api-routing.md` for setup.
API defaults are per-tool and opt-in: `api default set` makes ordinary runs
use that profile; `api default show` displays the selection.

When a default is configured, use `--no-default-api` for one normal login
run. This skips the default without changing configuration. To permanently
return a tool to login, run `api default clear --tool <tool>`; an explicit
`--api NAME` still wins for a single run. Codex login and API runs use the
same thin `~/.codex/<agent-id>` home, linking safe donor state while retaining
a private config snapshot and host-local runtime paths. Only API runs add
provider/catalog settings to that snapshot.

Pi examples: `~/.cam/camc run -t pi --api deepseek-v4.1-flash -n pi-review` and
`~/.cam/camc api default set deepseek-v4.1-flash --tool pi`. Pi API runs select the
managed `camc-ihub` provider and use a private `~/.pi/agent/<agent-id>` Home;
ordinary Pi runs retain the user's shared settings and provider selection.
Do not disable home isolation for a Pi API run. The generated picker contains
the enabled API models belonging to the selected provider.
For a saved Pi conversation use `~/.cam/camc run -t pi --resume /absolute/session.jsonl`
(equivalent to Pi's `--session`, not its interactive `--resume` picker).
Reboot remains a fresh conversation with the saved API/launcher/env/options.

## 1. Starting an agent

Always pass `--name`. The name is how you and other tools find this
agent later. Use the user's name if given, otherwise generate a short
clear one (`fix-ecc`, `bug5893270`, `regr-fn100`).

```bash
~/.cam/camc run "fix the ECC error" -n fix-ecc                # codex (default)
~/.cam/camc run "add tests" -t claude -n add-tests
~/.cam/camc run "review this tree" -t pi -n pi-review
~/.cam/camc run -n debug-mem                                   # interactive (no prompt)
~/.cam/camc run "x" -n x --tag NR10 --tag WORK
~/.cam/camc run "..." -t claude -n redo --resume <session-id>            # resume Claude session
~/.cam/camc run "x" -p /path/to/proj -n proj-dev               # explicit path (default: CWD)
~/.cam/camc run "x" -n y --system-prompt "You are a reviewer." # inject system prompt inline
~/.cam/camc run "x" -n y --system-file path/to/SKILL.md        # inject system prompt from file
~/.cam/camc run "x" -n y --isolate-tool-home 0               # override adapter home-isolation default
~/.cam/camc run "x" -n auto --tool-launcher auto              # approved LSF workflow: direct -> battach -> SSH -> qsub -> local
~/.cam/camc run "x" -n batch --tool-launcher 'bsub -q interactive -n 4 -Is'
```

### Restoring pane 0

When a tool fails or is stopped and pane 0 retains its shell, run:

```sh
camc launcher
```

The agent identity is inferred inside pane 0. From another terminal on its
owning Node use `camc launcher --agent ID`. Camc restores the saved tool,
name, workspace, env, options, API, isolation settings and saved launcher choice.
`none` stays local; `auto` uses `self -> battach -> SSH -> qsub -> local`; custom prefixes
are retained. Omitted launcher choices stay unset: run, reboot and recovery
use the current default each time (none/local on every host). Only explicit
choices are reused. No prior manual-launch mode, `use` subcommand or `_launch_worker` invocation is needed.
The same agent ID, tmux and other terminal panes survive. Restart is a fresh
tool conversation and does not replay the original task. `~/.cam/camc stop` leaves
an empty pane for recovery; if tmux itself is gone, use reboot.

New startup commands left in pane-0 shell history use `camc launcher --agent ID`.
After tool exit or failed startup, Up then Enter can rerun that exact command.
Old `_launch_worker ID` history entries also recover when explicitly rerun in
their own retained pane 0; calls outside it cannot resurrect consumed requests.
A running tool is never replaced by history replay.

`camc launcher inspect` is read-only: it reports LSF eligibility/project
metadata, without connecting, submitting or launching. A known `legacy-container`
job is excluded from battach but its host may still be checked by SSH.
Only when `CAMC_LAUNCHER_REQUIRE_ROCKY89=1`, automatic execution requires
actual Rocky Linux 8.9 and glibc 2.28:
check inside self/battach allocations, on the SSH host, and after qsub dispatch
before starting the tool. A queue/Application name or tool version alone is
insufficient. Explicit local launches and custom prefixes retain their policy.

Recovery requires a verified empty shell and no active startup worker.
Duplicate requests and stale generations fail closed. Supervise startup to
verified readiness and initial-input acceptance as described below.

### Startup supervision is part of the task

A successful `~/.cam/camc run` command means the launch request was handed to
tmux; it does not mean the tool is ready. Babysit every requested agent start,
regardless of tool or transport: current-allocation direct, battach, SSH,
`auto`, `none`, and custom launchers all have the same acceptance criteria.
This also applies to reboot, launcher recovery, resume, and attachment used
to recover a startup. An already healthy attachment needs no restart or test
prompt; verify its current tool UI.

Complete only after `status=alive, phase=started` and an observed usable tool
input UI. When an initial task was supplied, also verify that exact input was
submitted and accepted; tool activity processing it is valid evidence of
readiness, so do not wait for it to finish and return idle.

LSF/qsub waiting remains inside tmux. Keep supervising through dispatch;
queueing is an interim update, not a completed agent start. Leave
`alive/running/initializing` while pending. Do not submit duplicates, kill
queued jobs because of elapsed time, or add scheduler polling; follow the
existing pane and recorded lifecycle state. If observation cannot continue, report the
startup as pending/unverified with the agent/job ID, never as completed.

1. Keep the returned agent ID and poll its status and visible pane:
   ```bash
   ~/.cam/camc --json status <agent-id>
   ~/.cam/camc capture <agent-id> --lines 80
   ```
2. If initialization is waiting on workspace trust, first-run confirmations,
   theme/editor selection, or another routine startup choice, inspect the
   visible choices and select the appropriate one yourself. Trust the
   workspace the user asked you to run in; use the normal/default choice
   when the user gave no preference. Do not send the choice back to the user
   merely because the tool asks for it. Use the actual UI's key sequence:
   ```bash
   ~/.cam/camc key <agent-id> --key Enter
   ~/.cam/camc key <agent-id> --key Down
   ~/.cam/camc send <agent-id> --text "1"   # only if the visible menu accepts 1 + Enter
   ```
   Re-capture after each action; never blindly loop Enter/1. If the monitor
   already handled the screen, do not duplicate its input. Launcher autorun
   flags do not guarantee that first-run trust/onboarding screens disappear.
   In particular, remote launcher policy can disable monitor auto-confirm,
   including startup confirmation. A visible Devin workspace-trust screen
   still needs handling before the startup deadline; a successful attachment
   is not tool readiness. Confirm only the requested workspace, not login or
   session-ownership prompts. Do not globally disable workspace trust to
   work around a single startup failure.
3. Continue through launcher/queue waiting and tool boot. Verify both the
   recorded `phase=started` and an actual ready input UI or tool activity.
   A shell prompt, connected SSH/battach, or healthy tmux alone is insufficient.
4. If an initial task was supplied by argv, startup injection, or a later
   send, inspect the conversation for that exact submitted user turn and
   the tool processing or replying to it. An explicit matching acknowledgement
   also proves acceptance. Text left in the editable input box is a draft;
   an empty box, busy indicator, send exit code, or `phase=started` alone
   does not establish acceptance. If the exact task is visibly still a draft,
   press Enter once and re-capture. Do not resend its body or press Enter on
   an unrelated draft, dialog, or shell. Respect an explicit no-submit request.
   If acceptance remains ambiguous, report it as unverified and inspect
   further rather than declaring success or injecting duplicate input.
5. For missing credentials, unavailable resources, or an error that cannot be
   resolved within the requested scope, report the agent ID, exact blocker,
   and recorded failure reason. Do not claim started or force it into the
   registry. Authentication requiring the user remains a real blocker.

Launcher waiting has no startup deadline. A target-side receipt starts the
tool startup timers only after target resolution, immediately before exec,
for both auto and custom launcher prefixes. The worker's tool startup deadline
is at least 600s; the adapter also has its boot-readiness timeout. An early exit
or tool startup timeout is
`dead/failed`, with `exit_reason`. Keep the failed pane available for diagnosis.
When reporting a ready tool, include the final agent ID, observed readiness,
and whether the initial task was accepted (or no initial task was supplied).
An asynchronous submission alone never completes startup supervision.

Every tool defaults to `--tool-launcher none` (local), including on site-specific
hosts and for custom PATH tools. `none` does not move an existing LSF session
elsewhere. Remote launcher choices are
`auto`, `q16g`, `q128g`, or a custom argv prefix; `manual` pauses for explicit selection. The caller owns the behavior of a custom
prefix (for example, submitting its own qsub command); camc appends the tool
command. `none` is the local direct-launch sentinel, not a separate remote
launcher mode. Pass `--tool-launcher auto` to opt into the automatic path
explicitly.
Run uses an explicit launcher or the local default. Reboot uses an
explicit override, otherwise the saved launcher (including a custom prefix)
or the effective legacy launcher mode. Only records without either use the
current default. Other saved launch settings stay intact unless overridden.
`--tl` is the short spelling of `--tool-launcher`: `camc reboot --tl q128g`
restarts the current agent on `interactive_asic_128G_33D` (16 cores); `q16g`
selects `o_pri_interactive_cpu_16G` (1 core). These aliases reuse project and
Rocky/autorun preparation and never fall back to local. FARM approval still
applies during the pause. Without a verified current identity, supply the
target explicitly; never guess from the latest record or working directory.
Launcher-managed launches use the adapter's native autorun arguments:
Claude `--dangerously-skip-permissions`, Codex `--yolo`, Cursor `--force`,
and Pi `--approve`. Local `--tool-launcher none` adds no permission flags;
the tool's own configuration and managed restrictions apply. Explicit user
tool arguments remain unchanged. Workspace settings remain.
Use `--autorun` to request those native flags locally, or `--no-autorun` to
disable their injection. Both work with run/reboot; an explicit choice is saved
for later reboot and pane-0 recovery. A reboot override wins. These options
do not select LSF or bypass restrictions enforced by the tool itself.
With `auto`, camc first checks whether this process is inside its own RUN
interactive `autorun` allocation. It verifies `LSB_JOBID` against
the LSF record, current user, service class, and local execution host. When
verified and the allocation has at least 16 cores, 128GB and a free agent slot,
it runs the tool directly in that allocation with the adapter's
`launcher_autorun_args`, avoiding a nested qsub or SSH hop. Missing or
mismatched allocation context falls through to normal launcher selection;
custom launcher templates remain authoritative. Otherwise, `auto` first
limits reuse to standalone shell allocations (`tcsh`, `bash`, etc., with
optional login/interactive flags). An allocation whose command starts an
agent, executes a script, or uses `shell -c` is not automatically reused:
its container lifetime can end with that first tool and disconnect every
attached agent. Unknown commands and undersized/full jobs are skipped.
Separate jobs on the same host retain separate capacity.
The remaining RUN interactive `autorun` jobs are ranked by current project, matching
`CAM_TOOL`, generic shell, preferred interactive queue, and recency.
After rechecking each candidate's long job metadata and `EXEC_HOST`, it uses
LSF `battach -L` to run a private probe inside that job's container/cgroup.
The probe resolves the tool to an absolute path there, and the actual launch
uses the same job attachment and resolved executable. All battach candidates
are tried before independent SSH connections to the verified execution hosts.
SSH uses batch authentication and bounded connection timeouts; missing public
keys advance to qsub. SSH reaches the host shell and does not claim to enter
the job's container or cgroup. The tool must pass its version check in that
host environment before SSH is selected.
The order is current allocation direct -> battach -> SSH -> qsub -> local.
If all remote preparation/launch attempts fail before the tool starts, auto
prints the fallback and launches locally with the same command/options and
the local environment, as `none` would. Remote-only executable paths and OS
requirements do not carry into local fallback. Once any target starts the
tool, its later exit is final; do not retry and start a duplicate tool locally.
Explicit custom and manual selections retain their no-fallback behavior.
The automatic qsub fallback requests `interactive_asic_128G_33D`, 16 cores
on one host (`-n 16 -R 'span[hosts=1]'`), with service class `autorun`
and example-container. Its LSF memory limit is 128GB. The queue has a 33-day time
limit; it is not an indefinite allocation. Custom prefixes retain their queue.
For `auto`, this qsub starts a standalone `/bin/tcsh -f` in a private detached
tmux keeper, then `battach -L` starts the prepared tool. The keeper has no
CAMC agent identity and is independent of agent pane 0. Concurrent requests
on the same management host reuse its pending request; a genuine PEND job
waits for dispatch rather than submitting another job or starting locally.
The keeper socket and creation lock live in an owner-only directory under
`/tmp`, independent of an NFS-backed `TMPDIR`. A failed submission or attachment
can continue to the existing local fallback; a started tool's exit cannot.
Custom qsub prefixes still run the user's command directly.
Each automatically managed allocation admits at most 16 tools. Shared-home
atomic slot claims enforce this across management nodes without NFS flock.
The target supervisor releases a slot only after its native child exits.
A lost transport or forcibly killed supervisor can leave an occupied claim;
never clear one merely because its timestamp is old. Check the job and native
writer first. Full pools advance to another independent shell request.
An independent shell allocation can still be removed externally; LSF RUN
is metadata, not proof that its container or native frontend is alive.
If strict per-agent allocation separation is needed, use a custom qsub
prefix. Never automatically resume after an uncertain disconnect: first
verify the old writer is gone and explicitly preserve the conversation.

Default remote tool resolution follows the local company-path-before-PATH
policy and resolves the selected company release's symlink before launch.
`--tool-dir`, configured custom binaries and `--use-env-tool` keep their
explicit precedence. This avoids silently selecting a mutable personal or
shared npm installation instead of the selected company tool release.

Managed Claude and Codex launches default `UV_THREADPOOL_SIZE=4` and
`TOKIO_WORKER_THREADS=4` in their effective environment. Run, reboot and
pane recovery share this preparation; battach/SSH probes and actual remote
launch commands receive the same values. Explicit environment/tool-env
settings retain precedence and saved tool-env overrides survive reboot.
These cap the named worker pools, not total process-tree threads: the
previous roughly 20-thread Claude observation is not a hard 20-task limit.
Verilator/build-job parallelism needs its own workload setting. Do not use
`ulimit -u 20` as a per-agent limit: RLIMIT_NPROC counts tasks for the real
UID and can prevent every new child/thread once other processes consume it.

Auto startup prints brief `[launcher]` progress to stdout: self allocation
check, battach/SSH probes, qsub preparation, and any final local fallback/failure.
Messages show job/host and exit codes without raw commands or credentials.
After the detached tmux pane starts, actual transport attempts and fallback
messages appear in that pane; qsub submission/dispatch output stays there.
The qsub project is resolved and validated from the requested workdir with
an explicit `CAMC_PROJECT_WRAPPER` when configured. Project registration is
an operator action; CAMC never saves/registers a project implicitly. Automatic
submission requires `CAMC_LSF_QUEUE`; resource classes may use
`CAMC_LSF_QUEUE_16G`, `CAMC_LSF_QUEUE_32G`, `CAMC_LSF_QUEUE_64G`, or
`CAMC_LSF_QUEUE_128G`. Local launch is the default on every machine.

For auto/current-allocation Claude and Codex runs, an initial task is passed
as the tool's positional prompt, avoiding terminal paste/Enter races. The
monitor does not submit it again. Queue dispatch time does not consume the
tool startup timeout. Codex isolated homes exclude donor daemon socket/lock
directories so agents on different execution hosts cannot reuse those locks.

Probe and launch preserve the allocation's PATH and append target-visible
absolute submit-host directories plus `/opt/cluster/bin`, `/home/user/bin`, and
`/opt/lsf/bin`. Duplicate, absent, relative, and transient submit paths
are skipped. Loader variables and arbitrary submit-host secrets are not
copied. Remote/current-allocation Codex home snapshots set
`allow_login_shell = false` so command shells retain that PATH; ordinary local
Codex settings are preserved. Already running agents need reboot to pick up
this environment repair.

Remote launchers are rejected while an explicit or default API profile is
active because the per-agent loopback proxy is not reachable from the attached
job or new allocation. A verified current `autorun` allocation runs
directly and can use the API profile. Pass `--tool-launcher none` to use an API
profile locally, or `--no-default-api` to use normal tool login with a remote
launcher. `battach` runs directly from the submit host without SSH and places
the process inside the verified job context. SSH is a separate later fallback.

`battach -L` requires an absolute executable **file path**, followed by the
job ID: `battach -L /absolute/path/to/launch-file JOBID`. A whole command
string such as `env KEY=value /path/to/tool ...` is not that file path, even
when quoted. Use CAMC's prepared battach path; when implementing a custom
integration, reuse `build_battach_launcher_command` to stage a private
executable file and clean it up. A raw `battach -L {command} JOBID` template
does not provide that staging. A helper must preserve the tool's exit status
and must not kill the shared allocation during cleanup.

For a custom launcher prefix, `--tool-launcher LAUNCHER` parses `LAUNCHER`
with POSIX `shlex` rules and appends the complete POSIX-shell-quoted tool
command as one argv. A single standalone `{command}` remains accepted for
older templates. camc does not use `eval`. The launcher executable is checked
locally, while the tool name is deliberately left unresolved for the
qsub/SSH target environment.
Launcher-managed Claude runs add `--dangerously-skip-permissions`; Codex adds
`--yolo`, Cursor adds `--force`, and Pi adds `--approve`, unless explicitly
disabled with `--no-autorun`. Local launches request them only with `--autorun`.
Custom tools only
receive autorun options if their adapter declares them.
Remote-launcher and verified current-allocation autorun runs disable the local
monitor's `auto_confirm`; the adapter's autorun option is the sole
confirmation policy in those modes.
With `--tool-launcher none`, tools run locally with native permissions. A
launcher/tool failure records its exit status and retains the
tmux shell for inspection.

`--isolate-tool-home 1|0` overrides the selected adapter's Boolean
`isolate_tool_home` default for one run. Codex defaults to
an isolated `~/.codex/<agent-id>` home. Claude, Cursor, and Pi default to their
ordinary shared homes; Pi can be explicitly isolated under `~/.pi/agent/`.
An adapter must declare its runtime-home layout before isolation can be enabled.

`--system-prompt` / `--system-file` writes the content into a
marker-delimited block inside the tool's auto-loaded config file in the
workdir (`CLAUDE.md` for claude, `AGENTS.md` for codex/cursor/pi).
The tool picks it up on startup via its own auto-load mechanism.

**Naming gotcha:** don't use `camflow-*` for personal dev agents.
camflow's pre-run cleanup matches `name.startswith("camflow-")` and
will kill them. Use `cf-dev`, `flowdev`, etc.

## 2. Send request / get response

Once an agent is running, you talk to it through three commands.

### Send a prompt

```bash
~/.cam/camc send <agent> --text "please refactor src/foo.py to ..."
```

`--text` payload is sent literally to the agent's tmux pane, then a
trailing Enter submits it. Use `--no-enter` to type without submitting.

### Read what the agent wrote

```bash
~/.cam/camc capture <agent>                    # last 100 lines (default)
~/.cam/camc capture <agent> --lines 500        # more
~/.cam/camc capture <agent> --lines 0          # full scrollback (60s timeout)
~/.cam/camc --json capture <agent>             # JSON with content hash
```

Capture reads the tmux pane buffer — exactly what a user attached to
the session would see.

### Special keys

```bash
~/.cam/camc key <agent> --key Escape           # cancel a tool call / interrupt
~/.cam/camc key <agent> --key Enter
~/.cam/camc key <agent> --key C-c              # SIGINT to foreground process
~/.cam/camc key <agent> --key C-d              # EOF
```

### Typical interaction loop

```bash
~/.cam/camc send <agent> --text "summarize the diff"
sleep 5                                  # let the model think
~/.cam/camc capture <agent> --lines 80          # read the answer
# ...iterate
```

When the agent is mid-tool-call and you want to stop it:

```bash
~/.cam/camc key <agent> --key Escape
```

### Attach for interactive work

```bash
~/.cam/camc attach <agent>     # join the tmux session; Ctrl+B D detaches
```

### Inter-agent messaging (delegation)

For asking another agent to do something, use the **camc-messaging** skill:

```bash
~/.cam/camc msg send <to> -t "..."             # block until reply
~/.cam/camc msg send <to> -t "..." --no-wait   # return message id immediately
~/.cam/camc msg reply <msg_id> -t "..."        # reply on same thread
~/.cam/camc msg read [--next] [--mark]         # read inbox
```

Full protocol, wire format, and patterns: see the camc-messaging skill.

## 3. Manage / lifecycle

### Inspect

For "all agents", "can you see this agent?", or an unknown agent name/Node,
start with `~/.cam/camc list --all` (or `~/.cam/camc --json list --all`).
Plain `list` only checks this Node; a missing local row does not mean the
agent is absent remotely. Use the returned Node:ID for a specific target.
Report partial/unavailable remote discovery rather than claiming a complete list.

```bash
~/.cam/camc list                          # this node only (also ls)
~/.cam/camc list --all                    # local + reachable remote agents; no row limit
~/.cam/camc list --local                  # this host only
~/.cam/camc --json list --local -n 0      # full per-node inventory for sync clients
~/.cam/camc status <agent>                # detailed JSON-like state
~/.cam/camc logs <agent> -f               # follow monitor log
```

### Reboot

```bash
~/.cam/camc reboot <agent>                # reuse saved launch settings
~/.cam/camc reboot <agent> --tool-launcher auto
~/.cam/camc reboot <agent> --tool-launcher none
~/.cam/camc reboot <agent> --tool-launcher none --api opus55  # login/API -> API
~/.cam/camc reboot <agent> --tool-launcher none --no-default-api  # API -> login
~/.cam/camc reboot <agent> --tool-launcher 'bsub -q interactive -Is'
```

Reboot destroys this agent's entire old tmux session (all windows/panes), then
creates a new tmux and starts a **fresh tool session with the same agent ID**.
It works with Claude, Codex, Cursor, Pi, and arbitrary tool executables, including
stopped agents whose tmux is gone. It does not recover or resume conversations,
reuse session UUIDs, or replay the previous task prompt. Old scrollback is lost.
Name, tool, working directory, tags, system prompt, API profile and tool-home
isolation policy are retained. Preparation and launcher progress run in the new
pane, just as for `run`; attach to see failures after terminal creation.

Explicit `--api NAME` changes the profile after validating it before destroying
the old tmux. `--no-default-api` forces normal login, ignoring saved and global
API defaults. Omit both to preserve the saved API/login choice. These options
are mutually exclusive and work for addressed remote reboots on updated Nodes.

Reboot reuses `tool_launcher` (including custom prefixes), `tool_env`,
`tool_dir`, `tool_args`, and `use_env_tool` from `runtime.custom_launch` in
`agents.json` (mode 0600). Environment entries and launcher prefixes are saved
verbatim, including any secrets; environment references expand again at launch.
Explicit `--tool-env` overrides merge by variable name; `--tool-args` replaces
the saved argument list. Legacy records that lack values need them supplied once.
Auto reboot uses the same final local fallback as run and launcher recovery.
Killing the local tmux does not
cancel a reused LSF allocation or prove that a detached remote process exited.
`migrate` remains an alias; `--to` is rejected (use a launcher instead).

#### Change tool or LLM while keeping working context

Read [reference/reboot-handoff.md](reference/reboot-handoff.md) **before stopping
the old session**. Save and verify a private handoff first. Same-tool LLM
changes use reboot --api; a different tool currently needs a fresh run with
an initial handoff prompt and a new agent ID. The current reboot parser has
no --tool/--model/prompt option. Supervise startup and verify the new tool
actually received and read the handoff; reboot alone never transfers context.

### Update

```bash
~/.cam/camc update <agent> --name new-name
~/.cam/camc update <agent> --tag SMOKE
```

### Stop / kill / remove

```bash
~/.cam/camc stop <agent>           # reset pane 0 to an empty shell; tmux stays alive
~/.cam/camc kill <agent>           # force: tears down tmux session
~/.cam/camc rm <agent>             # remove record + always kills tmux + unlinks socket
~/.cam/camc rm <agent> --archive   # also tar.gz the history under ~/.cam/archives/
```

`stop` uses `respawn-pane -k` on window 0 / pane 0, independent of tool
type. It replaces the pane's program with an empty shell and marks the
agent `dead/stopped` only after tmux succeeds. Other panes are retained; the
reset pane's screen and scrollback are cleared. Capture/archive first if
needed. For remote launchers this stops the local pane/transport; it does
not confirm that detached remote processes have exited or cancel a reused
LSF allocation. Use `exit` when a graceful tool exit is wanted.

### Bulk cleanup

```bash
~/.cam/camc prune                  # preserve recorded lifecycle; no automatic revival
~/.cam/camc prune --orphans        # actually delete dead-tmux records + stale files
~/.cam/camc prune --orphans --dry-run
```

### Adopt an existing tmux session

```bash
~/.cam/camc add my-existing-session --tool claude --name my-agent
```

## Files

```
~/.cam/
├── agents.json                          # agent registry
├── messages.jsonl                       # inter-agent mailbox ledger
├── events.jsonl                         # append-only event log (auto-rotates 30d)
├── logs/monitor-<id>.log                # monitor stdout
├── pids/<id>.pid
├── archives/                            # tar.gz from `~/.cam/camc archive`
├── cron/jobs.d/<job_id>.json            # host cron job files
└── loops/<agent_id>/
    ├── agent.loop.json                  # per-agent prompt loop registry
    └── runs.jsonl                       # loop dispatch event log
/tmp/cam-sockets/                        # tmux sockets (per-machine)
```

## Troubleshooting

| Symptom | First thing to try |
|---|---|
| Status says `alive` but tmux is dead | `~/.cam/camc heal` |
| Need to replace a healthy local monitor | `~/.cam/camc heal --restart` |
| Need to refresh the managed tmux configuration | `~/.cam/camc heal --tmux` |
| Agent not responding to `send` | `~/.cam/camc capture <agent> --lines 30` to see; then `~/.cam/camc attach` for manual |
| Want to find an agent's Claude JSONL | `~/.claude/projects/<encoded-cwd>/<sid>.jsonl` — see `reference/sessions.md` |

### Agent lifecycle

- `status`: `alive` or `dead`.
- `state`: alive → `idle`/`running`; dead → `stopped`/`failed`/`killed`.
- `phase`: `initializing` until readiness, then `started`; dead → null.
- `run` returns after creating tmux. The pane worker supervises startup;
  early exit or timeout becomes `dead/failed` with `exit_reason`.
- Work finishing returns to idle, not completed. Monitor errors alone do
  not imply the tool is dead.

### Heal modes

- `~/.cam/camc heal` and `~/.cam/camc heal --monitor` are the default monitor heal: they
  inspect local tool processes even for terminal records. A verified live tool
  repairs stale `complete`/`completed`/`stopped`/`failed`/`killed` labels to
  `alive/running` or `alive/idle`, with `phase=started`. Empty tmux shells and
  SSH/qsub/battach processes alone do not prove a live tool. Then heal recovers
  missing monitors without forcing healthy ones to restart.
  Use `~/.cam/camc reboot <agent>` to start the tool again.
  Cron repair, event maintenance, and same-HOME orphan discovery also run
  when no agent is currently running.
- `~/.cam/camc heal --restart` restarts verified local monitors one at a time, then
  runs the normal monitor heal.
- `~/.cam/camc heal --tmux` rewrites CAMC's managed `tmux.conf` and sources it in
  every local agent tmux socket; it does not run monitor or agent migration.
- `~/.cam/camc heal --agents` migrates only verified legacy agent records; it does
  not touch monitors.
- `~/.cam/camc heal --upgrade` is hidden and deprecated compatibility only; do not
  use it for normal maintenance.

For deeper diagnosis (stuck agents, exit reasons, heal details):
use the **camc-diagnose** skill.

## Cross-Server operations

An unqualified agent name/ID resolves locally first, then through the local
CAM Server when no local match exists. Use `Node:agent` to choose the owner
explicitly, especially when names collide. Ambiguous targets fail instead
of selecting an arbitrary agent. Node means a configured Server hostname,
alias or internal ID; use the existing hostname/alias when available.

Examples assume the registered Node alias `node-b`:

```sh
~/.cam/camc status node-b:worker
~/.cam/camc capture node-b:worker --lines 100
~/.cam/camc send node-b:worker -t "Continue the authorized task"
~/.cam/camc run --node node-b --tool codex --path /work/repo -n worker
```

Remote operations are `msg`, `send`, `capture`, `status`, `run`, `stop`, `kill`,
`reboot`, `rm` and `key`. `run` uses `--node`; the others use `Node:agent`.
`msg reply` uses its saved message context. Output, errors and exit status
return to the caller; delivery is not a business reply or proof that a
newly submitted tool has started.

With Server 0.1.8+, `~/.cam/camc list --all` discovers local agents first, then
reachable remote agents with Node/name/ID/status and a qualified target.
Plain `list` (or `list --local`) stays on this Node; `--all` also removes
the row limit. Use `--all` for cross-Node discovery. You do not
need to know an agent name or owner beforehand. Ambiguous remote names
show candidates instead of executing an operation. Partial/legacy Client
directories are reported on stderr; local results survive remote failures.
`attach` 1.2.214+ separately uses saved SSH Nodes: `~/.cam/camc attach Node:agent`.
Names/prefixes resolve on the owning Node, with a numbered chooser for multiple
matches. Bare remote names require Server resolution; local matches win.
It attaches to the tmux owner, even when the tool executes elsewhere in LSF.
Remote `logs`, `update`, `heal`, cron and bulk operations remain
outside this routing path. Shared records
only enrich agents independently discovered over authorized Client routes. LSF launcher execution does not change the agent's owner Node.

The local Server endpoint, connected forwarding Client and peer permissions
must be available. After submission, a timeout can mean an unknown outcome:
do not resend a mutation or switch to SSH/legacy execution automatically.
For connection checks, returned results and remote startup supervision, read
[reference/cross-server.md](reference/cross-server.md). The old `cam` CLI is retired.

## Reference (deep-dives — load on demand)

| File | When to read |
|---|---|
| `reference/cross-server.md` | Address remote agents, inspect routes, interpret results and recover from uncertainty |
| `reference/sessions.md` | Find / resume a Claude session JSONL |

### Other skills

| Skill | Covers |
|-------|--------|
| camc-messaging | Delegation protocol, wire format, mailbox/read protocol |
| camc-cron-loop | Host cron jobs, per-agent prompt loops |
| camc-diagnose | Heal deep-dive, monitor details, stuck/failed fix workflows |

## Devin CLI

Use `~/.cam/camc run --tool devin --name NAME --path WORKSPACE --tool-launcher none`
for a local Devin session. CAMC prefers the managed Devin installation under
`/opt/ai-tools/cognition/devin/latest/bin/devin`, then the shared installation
and PATH. Use `--tool-dir` for an explicit installation. The adapter uses
`--process-model in-process` so stop/reboot controls the actual tool process.
Ordinary local starts preserve native permissions; `--autorun` or a remote
launcher adds Devin's `--permission-mode dangerous`. An explicit permission
mode in `--tool-args` wins. Stop, same-ID fresh reboot, attach, send and key
use the normal CAMC commands. `run --resume SESSION_ID` passes Devin's native
resume option. Authenticate with `devin auth login`; CAMC does not automate
SSO or inject Claude credentials. CAMC `--api` and tool-home isolation are
not supported for Devin. Workspace trust is handled only during startup;
unknown login/dialog screens remain initializing rather than marked ready.
No new default LSF submissions are implied by Devin support.

Install bundled skills with `~/.cam/camc skills install --tool devin`. The default
user location is `~/.config/devin/skills`; project fallback uses `.devin/skills`.
