# Headless Node connections

The public interface is `camc node add`, `camc node list` and `camc node sync`.
There is no separate public `connect` or `relay` command.

```sh
camc node add machine-a --name local
camc node add machine-b --name work --port 22 --user alice --key ~/.ssh/id_ed25519
camc node list
camc node sync work
camc node sync                     # every configured Node
```

Username, key, port and name are optional. SSH must already authenticate with
the selected key or saved OpenSSH configuration. Existing host-key validation
is preserved. Adding a Node does not prompt for or persist a password.

`add` saves/connects the SSH Node and immediately syncs it. `sync` prepares the
Node using the existing Client software lifecycle, reconnects when necessary
and refreshes agent metadata. A successful sync reports its agent count.
One failing Node does not prevent the remaining Nodes from syncing; exit 2
reports partial failure while preserving working profiles and connections.
Neither operation creates agents, reboots tools or submits LSF jobs.

Internally, both operations start or reuse `cam-clientd`, the existing background
Client that maintains Server connections and forwarding after the command exits.
A TUI window is unnecessary. The matching Client binary and Server bundle are
separate release files: place them beside camc or use a Client on PATH; an
explicit `--clientd PATH` selects the binary only when startup is needed.
An already running Client is reused without restart. Unsupported scoped sync
is an error requiring a Client update, not a successful metadata refresh.

The existing private config is reused at
`${XDG_CONFIG_HOME:-~/.config}/cam-client/<hostname>.json`.
`--client-config FILE` selects another existing config. A first `add` creates
one only if missing; `list` and `sync` do not create an identity. Each request
verifies the daemon's UID and config path before sending. A conflicting Client
does not get restarted, stopped or silently replaced. Read-only `list` never
starts a daemon and shows saved Nodes as disconnected when it is absent.
Public output omits pairing tokens, key paths and raw transport commands.

For cross-Server operations, connect both the local management Server and the
remote Server to this Client. Adding only a remote Node does not automatically
pair the local Server. `camc server` manages the local Server service; it remains
separate from `node sync`, which manages connections and synchronization.
Once routes are available, existing `list --all`, `status NODE:AGENT` and other
targeted operations continue to use the established Server protocol.

The connection model is shared with CAM TUI: local Unix entry, direct
TCP/mTLS entry for reachable LAN machines, and authorized Client forwarding
between Servers on separate networks. Entry selection belongs to camc;
target routing belongs to the selected Server. This does not create a second
Node registry or require a TUI window. Client SSH connections and camc mTLS
credentials retain their separate authorization roles. See
[CAM Server Spec §4](cam-server-spec.md#4-连接模型) for context precedence,
owner selection and compatibility boundaries.

IPC requests have unique IDs and bounded waits. A submitted mutation is never
automatically resent after a lost response. An unknown outcome instructs the
user to inspect the saved Node before retrying. No Desktop/Mobile transport,
native SSH algorithm policy or ordinary local camc operation changes here.
