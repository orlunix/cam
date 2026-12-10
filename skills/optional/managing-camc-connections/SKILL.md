---
name: managing-camc-connections
description: Set up, reconnect and verify CAM Server connections across local, VNC and existing LSF environments. Use when adding a Node, a VNC SSH port changes, or list --all cannot discover remote agents. Preserve working connections and distinguish Server availability from routing.
metadata:
  author: user
  category: infra
  tags: camc, server, connections, ssh, nfs, vnc, lsf
---

# Managing camc connections

This is a one-time setup helper at a fixed skill location, not a bundled
official skill. Install/discover it globally once (shared location:
`/opt/cam/shared/skills/managing-camc-connections/`). Do not add it to camc's
embedded inventory or copy it into each agent workspace on launch.

Execute the requested setup, rather than only suggesting commands. Default to
the current user's local host, saved Nodes, owned VNC environments and existing
owned LSF environments; respect a narrower request. Keep successful stages when
another target fails. This workflow configures management connections, not new
agents or LSF jobs.

## Server and Client roles

This skill is read by the operating agent or Advisor, not by the Server daemon.
Use this existing skill for Server/connection setup; a second server-management
skill is unnecessary for the same workflow.

`camc server` starts/reuses the local service. It does not automatically discover
new VNC endpoints or connect them to other Servers. For Client forwarding,
one authorized background Client must connect both the requesting Server and
the destination Server. Reuse that Client; no TUI window or additional Client
on the new Node is required. Check both Nodes are `ready` in that Client.

A new Node can have zero agents and still discover remote agents. Plain
`camc list` is local; `camc list --all` uses reachable remote directories.
Shared Home files and a successful `server status` do not establish routing.

## Discover and checkpoint

Record the actual user, hostname, HOME and Python version. Prefer the installed
`~/.cam/camc`; Python camc 1.2.213+ provides `server`. Inspect `version` and
`server --help` before assuming an older CLI has these commands. Python 3.6+
needs no pip or virtualenv. The static Server bundle must match the Linux CPU;
Python compatibility alone does not make an x86_64 bundle work on ARM.

Check `~/.cam/camc node --help` separately: older releases do not provide it.
For this interface, install the matching `cam-clientd` and its Server bundle
alongside camc or on PATH; use `--clientd /path/to/cam-clientd` when needed.
No TUI executable/window is required. Preserve the existing Client identity
and private config at `~/.config/cam-client/<hostname>.json` (or XDG_CONFIG_HOME).
Use `--client-config FILE` for another existing config, rather than silently
starting a second Client identity.

Build a deduplicated inventory from:

- The local host, existing CAM Client Nodes and the user's SSH config. Preserve
  saved host, port, optional username, selected key and short name. Read only
  needed public fields; full Client configs contain private data.
- The user's `my_vnc.pl` session inventory. Locate its executable, inspect its
  help or readable source, then use its documented **listing** operation.
  Do not invoke a bare command that might create a desktop. Retain each actual
  container/host and SSH endpoint; VNC display numbers do not imply SSH ports.
- Existing owned LSF jobs: use `bjobs -w`, then detailed verification of RUN,
  owner, interactive status, service class and EXEC_HOST. Treat `LSB_JOBID` only
  as a hint. Do not submit qsub merely to discover or connect a management Node.

Identify the **tmux owner**, separately from the tool's LSF execution host.
An agent managed on xterm-062 but executing on e14-013 is still owned by 062.
Start with its owner Server, not a new record on the execution machine.

Keep a private, resumable per-run checkpoint: host/port/user/alias, stage,
public-key fingerprint, Server Node ID/version, result and bounded error.
Never include passwords, private keys, pairing tokens or whole environments.

## Stage 1: this user's Home and local Server

Attempt this stage independently, even if remote discovery or a Client is down.

1. Select the user's existing SSH key. Ensure its public key is authorized in
   this user's own `~/.ssh/authorized_keys`, appending only if missing and
   retaining existing entries/options. Keep `.ssh` 0700 and authorized_keys
   0600; preserve owned symlink targets and managed restrictions. Do not copy
   private keys, overwrite keys or recursively chmod HOME. If the installed
   managing-cam-tui skill supplies `scripts/authorize_own_key.py`, its idempotent
   Python 3.6 helper can perform this step; otherwise make the equivalent narrow
   public-key update. Report an unavailable key or foreign/managed file.
2. Query before starting:
   ```sh
   ~/.cam/camc server status --json
   ```
   Exit 3 means not running. Other errors are not evidence of absence. Keep a
   healthy existing Server and its Node identity, grants and configuration.
3. Start or reuse it with the matching release data:
   ```sh
   ~/.cam/camc server
   # Explicit first-install bundle, if it is not beside the resolved camc:
   ~/.cam/camc server --bundle /path/to/cam-server.bundle
   ~/.cam/camc server status --json
   ```
   Run as the actual user, without sudo. Verify running=true, hostname, Node ID,
   socket and version. One Server serves this user on this host, including all
   VNC displays; do not start one per display or agent. Closing the invoking
   shell leaves it running. No login/cron updater is needed.

Save the local result before attempting remote stages. Authorization ready,
SSH verified and Server running are distinct outcomes.

## Stage 2.x: each owned remote environment

For each target independently:

1. Reuse its saved OpenSSH connection, including port/user/key/jump settings.
   Probe with bounded `BatchMode=yes`, `ConnectTimeout=8` and one connection
   attempt. Use native interactive authentication if needed; do not disable
   host-key verification. A missing password, unavailable key or changed host
   key needs user help, while other targets can proceed.
2. Identify the remote user, HOME, hostname, Python and CPU. On a distinct Home,
   perform Stage 1's public-key preparation there. Also authorize the initiating
   user's public key through the established login when needed. Shared NFS HOME
   can share authorization, but each endpoint still needs an actual SSH probe.
   Do not transfer private keys or silently enable SSH agent forwarding.
3. Check the remote CLI version and Server status. Install only missing/older
   camc from the tested versioned release, with a matching bundle and manifest
   for first Server setup. Preserve newer versions; an unreadable or unknown
   version is a blocker, not permission to overwrite. Validate the artifact
   hash before switching an executable link atomically. Retain previous versions.
4. Run the same `~/.cam/camc server` flow **on that target**, then read its JSON
   status. Reuse existing identity/config/backend; leave agents, tmux and
   monitors running. For csh/tcsh login shells, send POSIX inspection scripts
   to `ssh ... /bin/sh -s`, rather than assuming the login shell parses Bash.
5. From the initiating management host, add a new SSH Node or sync its saved
   short name. `add` performs the initial connection and sync together:
   ```sh
   ~/.cam/camc node add HOST --name SHORT
   # Optional SSH fields: --port PORT --user USER --key /path/to/private-key
   ~/.cam/camc node list
   ~/.cam/camc node sync SHORT
   ~/.cam/camc node sync                 # every configured Node
   ```
   These operations automatically start/reuse the existing background Client,
   prepare supported software updates without downgrading, reconnect, and
   refresh agent metadata. No separate relay/start/connect command is needed.
   Connect the local management Node too (its actual SSH hostname is valid),
   so the Client can forward between it and the remote Nodes. An existing TUI
   local Node profile can be reused. Do not move this Client to each target.
   Keep SSH host-key verification and request help for missing authentication;
   no passwords are stored by this CLI. If the Client lacks scoped sync, report
   the required Client update rather than claiming success. Preserve successful
   Nodes on partial failure; a timeout after submission is an unknown outcome,
   so inspect the saved Node before retrying.

A running Server alone does not establish remote paths. When the background
Client is unavailable, report **Server ready; forwarding unavailable** and the
missing connection. Do not claim routing merely because services started.

## New or recreated VNC: refresh its SSH endpoint

A recreated VNC can reuse a hostname and saved Server Node ID while changing
its SSH port. A refused old port does not prove the Server is down. Obtain the
current SSH endpoint from the user's VNC inventory or login command; do not
guess port 22 from the hostname or substitute a VNC display number.

After verifying SSH, back up the existing private Client config and update the
Node from the management host using the same Client config:

```sh
~/.cam/camc node add HOST --port CURRENT_PORT --name EXISTING_NAME
~/.cam/camc node list
```

Retain any selected username, key and jump settings; use `--client-config FILE`
when managing a non-default existing Client. `add` updates/connects the resolved
Node and syncs it. `node sync` alone reuses the saved endpoint; it does not find
a replacement SSH port. Check that the intended Node identity was retained;
an unexpected identity change needs investigation before removing old entries.
Keep host-key validation and existing grants. Do not reset Server identity,
restart healthy agents or create a new agent to repair an endpoint.

Read-only fleet verification, from the initiating management host:

```sh
~/.cam/camc --json list --all
~/.cam/camc --json status NODE:AGENT_ID
```

Also run `camc list` and `camc list --all` inside the newly connected Node,
using its verified SSH endpoint. This checks its outgoing discovery path,
not just the management Client's local inventory. Zero local agents with
remote agents present is an expected success. If a known reachable Node has
agents but the new Node sees none, report routing unverified and inspect
the shared Client's connections and peer permissions. Record partial-directory
warnings and unreachable Nodes separately; partial results are not a complete
fleet check. A `ready` connection alone is not proof of agent visibility.

Plain list is local. Use an existing authorized disposable agent for a fresh
remote status check when available; do not create/reboot production tools as
a connectivity test. An empty fleet can be valid and does not prove routing.
For interactive attach, camc 1.2.214+ uses a saved SSH Node profile to the tmux
owner: `~/.cam/camc attach NODE:AGENT_ID`. Bare remote names/IDs additionally
need local CAM Server resolution. Forwarding alone does not supply SSH access.

## LSF and namespace boundaries

A normal SSH login reaches the host shell, not necessarily a job's application
container. Check actual hostname, OS/context and socket visibility before
claiming access to a tmux inside an allocation. If tmux really lives there,
use supported `battach -L` to inspect that verified job context when available;
do not assume SSH plus battach is always required or interchangeable.

An expired job, unavailable attachment mechanism or inaccessible private socket
is a partial failure. Do not start a second Server for the same host/user or
claim a host Server owns container-private tmux. Keep the known owner connection
working and report the missing namespace access. Do not start a replacement job
or move a running agent to fix a connection request.

## Finish progressively

Bound read-only retries. After a setup timeout, inspect version/status and
process identity before repeating a mutation. Keep successful key preparation,
Servers and connections when another item fails. Repeated runs should reuse
them, not duplicate keys, profiles or services. Remove only disposable probes.

Report one row per host with discovery source, SSH, CLI version, Server status,
forwarding and any visible agent count. State local Stage 1 separately and give
the reason/next step for blocked, failed or unknown stages. Distinguish a private
test from production verification; never report untested targets as connected.
