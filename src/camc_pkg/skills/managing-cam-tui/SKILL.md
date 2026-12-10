---
name: managing-cam-tui
description: >
  Operate CAM TUI, import existing Claude/Codex/Cursor/Pi sessions, and
  reconnect owned VNC/LSF environments with staged NFS/SSH authorization.
  Connect Nodes, verify terminals/status, and report partial progress without
  undoing successful steps. Execution defaults to importing tool HOME/session
  histories, including ordinary terminals and LSF, and helping configure SSH
  keys and NFS/remote connections, and preparing the user's OV-mem integration.
  Use for cam-tui/cam-clientd workflows and the cam-tui-team Chats preview.
metadata:
  author: user
  category: infra
  tags: cam, cam-tui, terminal, agents, sessions, import, ssh, vnc, lsf
  requires-tools: cam-tui
---

# Managing CAM TUI

CAM TUI is the terminal Client for CAM Servers. One local `cam-clientd`
owns Node connections, shared agent metadata, forwarding and scheduled jobs;
multiple TUI windows share it. Each Server owns its machine's agent operations.

Agents can also use `~/.cam/camc` to address a specific remote agent through
these connections: `Node:agent` for `status`, `capture`, `send`, `msg`, `key`,
`stop`, `kill`, `reboot` and `rm`; `run --node Node` for creation. Bare names
prefer local matches. See managing-camc and camc-messaging for addressing and
replies. TUI fleet discovery/terminal attach and CLI per-agent routing are
different capabilities. With Server 0.1.8+, `~/.cam/camc list --all` also
discovers reachable agents without knowing names/Nodes beforehand; remote
terminal views remain a Client capability. camc 1.2.214+ can also attach through
saved SSH Nodes; see managing-camc for its separate CLI path.

For CLI requests to find all agents or locate an agent whose Node is unknown,
start with `~/.cam/camc list --all` (or `~/.cam/camc --json list --all`).
Plain `list` stays local. Use the returned Node:ID for targeted operations;
report partial/unavailable remote discovery instead of assuming no remote agents.
Per-Node sync queries must stay local; do not replace them with `--all`.

## Import and reconnect requests

When this skill is invoked, default to discovering and importing this user's
Claude/Codex/Pi sessions from each tool's HOME/session history, including
ordinary terminals and LSF, alongside reconnecting existing managed/tmux
sessions. Respect a narrower user request. Do the work; do not stop at command
suggestions. Preserve conversations and running processes. For transfer into a
new CAM agent, support resuming the old session just to produce a compact
handoff, then start a fresh agent with that handoff. A native fork is another
option when supported; respect the user's requested summary-transfer mode.
For a live source, request the summary through its existing terminal when idle;
do not open a second writer. Use same-session resume only for an explicit
request to continue that original conversation.
Discover all requested owned environments, classify unsupported cases honestly,
and connect verified owner Nodes to the **current** Client configuration.

Read [reference/import-sessions.md](reference/import-sessions.md) for existing
managed agents, in-place tmux adoption, custom sockets, name collisions and
ordinary-terminal/history recovery, native forks and the resume → summarize →
fresh-agent handoff. Verify both tool startup and receipt of the context;
report adoption, fork, same-session resume and summary transfer distinctly.

Read [reference/vnc-ssh-reconnect.md](reference/vnc-ssh-reconnect.md) for the
required progressive order:

1. Authorize this user's own public key in this NFS Home's `authorized_keys`;
   verify permissions and SSH separately. The helper
   [scripts/authorize_own_key.py](scripts/authorize_own_key.py) is idempotent.
2. On each distinct remote Home, do the same preparation, authorize the current
   Client's public key when necessary, then connect/sync that Node back into
   the current Client and verify its sessions.

Stage 1 must be attempted and recorded independently. Failure of any Stage 2.x
must retain successful Stage 1 work, other connected Nodes and adopted sessions.
Assist with public-key setup, NFS-share peers, saved remote Servers and verified
LSF environments; do not wait for the user to construct connection commands.
Ask for help when a password, unavailable key, live-session handoff, missing
workspace or inaccessible Home prevents progress; continue independent items.
Use private resumable checkpoints, bounded probes and per-target verification;
never use one global fail-fast chain. Finish with a per-stage success/blocked/
failed/unknown report and a next step for each incomplete target. Do not claim
SSH configuration, Node connectivity and attachable sessions are the same result.

## Default OV-mem setup

A full managing-cam-tui workflow also prepares OV-mem by default, unless the
user opted out or requested a narrower operation. Read
[reference/chats-preview.md](reference/chats-preview.md) and complete its
setup/check stage alongside Nodes and session import. Reuse this user's
existing OV key and Server; use the supported ov-join setup when enrollment
or tool plugins are missing. Keep the ordinary and Teams commands separate;
configure the settings directory of the UI the user is actually using.

The helper [scripts/configure_ov.py](scripts/configure_ov.py) configures the
provider and checks protocol, service health and authenticated identity.
It does not enroll an account, install plugins, publish sessions or send test
messages. Respect an existing disabled provider; `--enable` is for an explicit
request to turn it back on. Never copy another account's key.

OV setup is an independent stage: a missing key/provider, network/auth error,
or required tool reload must preserve successful SSH authorization, Nodes and
imports. Continue independent work and report provider configuration,
authenticated account, tool plugin/session registration and CAM binding/
delivery separately. A healthy chat provider alone does not prove every
imported agent can receive notifications. Keep agents private unless the user
asks to share; do not send production test messages without authorization.

## Start and inspect

```sh
cam-tui version
cam-clientd version
cam-server version --json
cam-tui
cam-tui daemon status
```

Use ordinary `cam-tui` for the standard release. `cam-tui-team` is a separate
Chats preview, also at `/opt/cam/shared/bin/cam-tui-team`;
`cam-tui-teams` is the older compatibility alias. Default OV preparation does
not replace the standard command or migrate Client configuration.

The TUI starts its daemon when needed. `cam-tui daemon start|stop` controls
only the local Client background; stopping it disconnects its routes and
pauses its jobs, while agents and their tmux sessions keep running.
Use the existing installation and Client configuration; preserve Node
identities, credentials and runtime data during an update.

## Connect a Node

Open **Nodes / F2 → + Add**. Supply Host and, as needed, Port (default 22),
Username, SSH key file and an optional display name.

- Username is optional: OpenSSH uses its SSH config or the current user.
- The key is optional: OpenSSH can use an agent/default key or password login.
- Authentication temporarily uses the native terminal for OpenSSH host-key,
  password or encrypted-key passphrase prompts, then returns to the TUI.
  User passwords/passphrases are not saved to CAM config, argv, IPC or logs.
- CAM discovers the remote Server and pairs the Client automatically.
  Missing/older Servers are installed or updated from the Client release
  bundle, then started and paired. The bundle also contains a standalone
  camc and the SDK; their versions are checked separately from the Server.
  Missing/older camc is installed at `~/.cam/camc` with user-bin entries;
  an older SDK is updated even when the Server version already matches.
  Current/newer components are retained without downgrading. A CLI-only
  update does not restart a healthy Server.
  Add/Edit/Connect preserve Node identity, config, grants and agent tmux.
  Keep cam-server.bundle and cam-server.bundle.json beside cam-clientd;
  Linux Python 3.6+ and a matching CPU release are required on the Node.
- The long Node ID is internal. Users select Host/display names; do not ask
  them to assemble a transport command, token file or Server ID.
- **Connect** can authenticate again after an SSH session expires. **Edit**
  changes a connection or its alias. Existing local/raw connections remain
  available through **Local / advanced**.

OpenSSH handles known_hosts and SSH authentication. Do not disable host-key
checks or copy login secrets into connection commands to bypass a failure.

## Sync a Node

Open **Nodes / F2**, select the Node, then **Sync Node**. It checks the
bundled Server, camc and SDK versions through the saved SSH connection,
installs missing/older components and refreshes that Node's agent status
into the local cache immediately. Add Node uses the same software checks.
Sync preserves the short name, host, port, username, key, Node identity,
grants and running agent/tmux sessions. A required Server/SDK update briefly
reconnects the Client; it does not reboot tools or restart monitors.

Local Nodes use the same owner-only setup locally. Legacy direct SSH
connections reuse their existing SSH options; an opaque custom transport
requires Nodes → Edit before software sync. Authentication prompts for managed
SSH connections still use native OpenSSH. No update timer or public download
is added: "newer" means the version in this installed Client release.

Agent status also refreshes automatically, normally every 30 seconds.
Manual sync reads the Server's current records; it does not heal a stale
remote monitor or infer actual tool state independently.

For automation, scoped `node.sync` accepts `node_id` resolved from the
snapshot: `cam-tui rpc node.sync '{"node_id":"NODE_ID"}'`.
The existing `cam-tui rpc node.sync '{}'` remains configured peer/route membership
synchronization; it does not synchronize software on every Node.

Server management follows versioned releases with atomic executable links,
like camc. `cam-server setup --bundle FILE` and `cam-server update --bundle FILE`
use the same verified installation flow; `cam-server status` inspects its
default configuration. Updates briefly reconnect Clients while leaving tools
and tmux running. Query an unknown operation by its original request ID; do
not replay it because of a Server restart. No automatic update cron is added.

Default group peering is optional and disabled unless each participating
Server has `CAM_DEFAULT_PEERING=1`. It uses authenticated Node identities,
never a hostname family or domain to grant trust. Existing explicit operation
limits remain effective. A forwarding Client must stay connected to both
ends. `cam-tui rpc node.sync '{}'` refreshes opted-in group membership;
`health.default_peers` reports its result. Scoped Node sync is separate.

## Agent list and terminals

The sidebar has separate Filters and Agents sections. Node/Tool/Status
filters combine with text search for names, IDs and `#tags`.
Agents sort by the Client's most recent visits. Background output and status
polling do not reorder them; visit history survives UI/daemon restarts.

Select an agent on the left. The right tab bar contains **that agent's
terminals**, rather than tabs for different agents:

- **Terminal 0** is fixed to the agent's primary tmux pane `0.0` and cannot be closed.
- **+** creates an auxiliary shell in the same agent session. Its tmux
  window has an independent pane, preserving the agent's screen area.
- **×** closes that auxiliary shell. It does not stop the agent pane.
- **↻** flushes the current screen and refreshes the pane list. It detaches
  this agent session's other clients, fits tmux to this TUI and reloads a fresh
  screen without restarting the tool. Other sessions on a shared socket are
  preserved. A live screen larger than the TUI prompts for this explicit flush;
  **Reconnect terminal (keep tool)** only reconnects the view.
  Switching agents restores its previous terminal; evicting an inactive view
  does not kill its shell.
- Auxiliary shells run on the owning Node. An agent launched through LSF
  may execute remotely; a new shell does not inherit that allocation.

Terminal panes need Server 0.1.2+ and a matching SDK. If unavailable, keep the
primary agent terminal usable and report the missing capability. Attach and
input ownership are per pane. A second view may be read-only; release/close
the writer view to hand over control rather than restarting the agent.
tmux windows in one session share geometry: the primary agent writer view
controls their size. Auxiliary views cannot resize another writer's agent.

Agent **…** opens name/tags settings, Stop, Remove and More actions. More
includes prompt, status, capture, reconnect, fresh reboot and kill. Reboot
keeps the agent ID and replaces the full tmux session; old auxiliary shells
end with it. Preserve run/reboot launcher, autorun and tool environment policy.

## Follow startup to an observable result

**New / F1** chooses Node, Tool, Workspace, optional launcher and prompt.
For an agent-start request, submitting the form/command is not completion:
follow its terminal and status until **started** with a usable tool input
UI, or report a concrete failure/blocker. This applies to all tools and
launch modes (direct, battach, SSH, auto, none, custom), reboot, resume, and
startup recovery via attach. Handle workspace-trust and ordinary startup
choices within the user's authorization.

When an initial task was supplied, also verify that exact submitted user
turn and the tool processing/reply or a matching acknowledgement. A draft
left in the input box, a busy indicator alone, or a successful send does not
prove acceptance. If the exact task is visibly awaiting submission, press
Enter once and inspect again; never resend the body or submit an unrelated
draft. Tool activity on that task proves readiness without waiting for its
completion. With no task, verify waiting-for-input without sending a test.
Follow managing-camc's startup supervision procedure for CLI checks.

LSF/qsub waiting happens inside tmux. Queueing remains alive/running with
phase initializing; do not infer failure from a long dispatch wait or
submit duplicates. Keep babysitting through dispatch; queueing is an interim
update, not startup completion. If observation cannot continue, explicitly
report pending/unverified. A returned/accepted operation alone does not
prove the tool is started. Check the actual terminal when metadata is stale.

Agent status is alive/dead. Alive is idle/running; initialization is a phase
of running. Dead reasons include stopped, failed or killed. Stale indicates
metadata freshness and is not a new tool lifecycle state.

## History, copy and exit

- PageUp/PageDown and the wheel browse CAM's terminal history; End returns live.
- Drag to select, release, then Ctrl+C copies. Without a selection Ctrl+C is
  sent to the tool. Terminal Paste does not append Enter; CAM's Ctrl+V paste
  shortcut is available while CAM keyboard shortcuts are On.
- The outer terminal's right-click Copy may be grey because it does not
  recognize CAM's selection. Use CAM's Ctrl+C and verify the native clipboard
  helper; do not assume mouse copy works everywhere.
- Native clipboard helpers are local to the TUI, not the remote Node. Do not
  silently enable OSC 52 when an unsupported terminal prints escape garbage.
- Settings → CAM keyboard shortcuts toggles global CAM keys, default On.
  Off forwards function keys, Ctrl+Q and Ctrl+V to the focused tool; menus,
  forms and Chats keep local focus handling. History and selection still work.
- With shortcuts On, F4 opens Help and F8 toggles tool mouse passthrough.
  Settings also has mouse entries for Help and tool mouse passthrough.
- Click the bottom-right Exit to close the UI and leave agents, auxiliary
  shells and the daemon running. Ctrl+Q does the same only with shortcuts On;
  outer applications such as Cursor may intercept it. Prefer mouse Exit in automation.

## Automation and diagnosis

`cam-tui rpc ACTION 'JSON'` talks to the local daemon. Useful read-only actions
are `health`, `snapshot` and `terminal.list`; resolve a target's internal Node
and full agent ID from the snapshot before an operation. Extract only needed
public fields when reporting; snapshots also contain private configuration.

Agent actions use `agent.operation` with `node_id`, `agent_id`, `operation`
and `options`. Terminal create/close are explicit side effects; a timeout
may mean an unknown outcome. Refresh/query before retrying instead of
replaying a creation or reboot automatically.

Separate a failed SSH login, unavailable Server, missing management/pane
capability, stale agent snapshot and a closed tool. Inspect daemon health and
the Node's connection result first. Native SSH diagnostics live in private
`cam-ssh-*.log` files under the Client runtime directory. Avoid stopping a
healthy agent to repair a UI or connection problem. Reclaim disposable test
agents, terminals and SSH fixtures after verification.
