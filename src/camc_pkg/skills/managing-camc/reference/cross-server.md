# Address agents on connected CAM Servers

camc keeps its standalone local behavior and can use a local CAM Server for
specific remote-agent operations. The path is:

```text
camc -> local CAM Server -> connected Client forwarding -> owner CAM Server
```

The Client can be cam-clientd or another authorized relay. It must connect
both Nodes; a Server running on each machine alone does not provide a route.

Python camc 1.2.213+ can manage the local service directly:

```sh
camc server                    # start or reuse the local Server
camc server status --json      # read-only; exit 3 when not running
camc server stop               # agents/tmux/monitors keep running
```

First use needs a matching `cam-server.bundle` plus its manifest beside the
resolved camc executable, or `camc server --bundle /path/to/cam-server.bundle`.
Ordinary agent commands do not start the service automatically. There is no
`camc node` command; use CAM TUI Nodes for remote setup and connection.
The old `camc tunnel` path is retired, with its on-disk configuration and
mailboxes preserved; it is no longer a routing fallback.

Default group peering is optional and disabled unless each participating
Server has `CAM_DEFAULT_PEERING=1`. It uses authenticated Node identities,
never a hostname family or domain to grant trust. Existing explicit operation
limits remain effective. A forwarding Client must stay connected to both
ends. `cam-tui rpc node.sync '{}'` refreshes opted-in group membership;
`health.default_peers` reports its result. Scoped Node sync is separate.

## Find and address the owner

Bare names/IDs prefer a local match. Only a local lookup miss goes to Server
resolution. A local ambiguity/error is not a reason to dispatch elsewhere.
Use a full agent ID or qualify the owner when names or prefixes are ambiguous.

`Node:agent` selects a configured Server hostname, peer alias or internal
Node ID. A TUI display-only nickname is not necessarily a Server peer alias.
Prefer configured hostnames/aliases rather than asking users to type IDs.
An explicit Node and full eight-character agent ID avoids the name cache.

For fleet-wide requests or an unknown agent name/machine, start with
`~/.cam/camc list --all`. Plain `list` only checks the local Node; do not
use its missing rows to conclude that a remote agent does not exist.
Use the displayed Node:ID for subsequent operations.

```sh
~/.cam/camc list                   # this node only (also ls)
~/.cam/camc list --all             # local + reachable remote agents; unlimited rows
~/.cam/camc list --local           # local only
~/.cam/camc --json list --all      # one JSON array; warnings go to stderr
```

Server 0.1.8+ queries the connected Clients' authorized, fresh directories,
deduplicates by Node + ID, and displays a usable Node:ID target. The default
local limit is 50; --all opts into fleet discovery without a row limit. Plain
list never queries the remote directory. A legacy Client may omit unnamed agents;
that directory is explicitly partial. Client disconnects, query timeouts and
metadata failures preserve local results. With an older Server, listing stays
local and reports discovery unavailable. Shared `agents.json` records can
enrich a discovered row only when its ID and owning host match a configured
peer alias; they never prove remote reachability. Cached fields are identified
by metadata_source; use status on the displayed target for a fresh query.
Remote names that match multiple agents print qualified candidates and send
no business operation. Shared records do not make remote tmux sessions local.

For automation, `cam-tui rpc snapshot '{}'` returns Client metadata. Extract
only needed public agent/Node names, IDs and freshness fields: the full
snapshot also contains private connection configuration. Do not paste it
unfiltered.

## Commands

Examples assume `node-b` is a configured alias and `worker` is on that Node.
Perform mutations only within the user's task.

```sh
~/.cam/camc status node-b:worker
~/.cam/camc --json status node-b:worker
~/.cam/camc capture node-b:worker --lines 100
~/.cam/camc send node-b:worker -t "Continue the authorized task"
~/.cam/camc send node-b:worker -t "draft text" --no-enter
~/.cam/camc key node-b:worker --key Enter
~/.cam/camc msg send node-b:worker -t "Report the result" --no-wait
```

Supported lifecycle commands use the same qualifier:

```sh
~/.cam/camc run --node node-b --tool codex --path /work/repo -n worker
~/.cam/camc stop node-b:worker
~/.cam/camc reboot node-b:worker
~/.cam/camc kill node-b:worker
~/.cam/camc rm node-b:worker
```

These are separate choices, not a sequence to run against an existing agent.
The workspace and explicit tool paths must exist on the target Node. An
omitted launcher is resolved in the target environment. Preserve the usual
autorun/launcher policy: `--node` selects the management owner, while a tool
launcher can execute the tool in a different LSF allocation.

## Results and startup

Target stdout, stderr and exit status return to the caller. Capture returns
terminal output; `--json status` returns structured state. `send`/`key`
success confirms input delivery, not task completion. `msg send` normally
waits for an explicit business reply; `--no-wait` returns delivery information.
Reply on the receiving Node with `~/.cam/camc msg reply <msg_id> -t "result"`;
saved context supplies the destination. See camc-messaging for thread details.

After `run` or `reboot`, follow the returned ID with remote `status` and
`capture` until `status=alive, phase=started`, or report a specific failure
or queueing reason. Resolve ordinary startup confirmations within the user's
authorization. A long LSF dispatch wait can remain initializing; do not
submit another run just because the queue is slow.

## Connection failures and uncertain results

camc discovers its machine-specific local Server endpoint automatically;
`CAM_SERVER_SOCKET` can select an existing local endpoint. Do not guess a
remote Unix socket path or start a second production Server.
Use `cam-tui daemon status` and filtered `cam-tui rpc health '{}'` output to
distinguish a missing Server, disconnected Client, stale name cache, unknown
alias and missing operation permission. Health alone does not prove
end-to-end forwarding.

Server errors include correlation information when available. After
submission, camc does not automatically retry through a legacy path. A
timeout/disconnection can leave the outcome unknown: inspect the existing
target/result before retrying a run, reboot, removal or message. For an async
message, use `~/.cam/camc msg wait <msg_id> --timeout 600` on its source Node
to wait on the existing request without resubmitting it.

Unsupported routed operations include logs, update, heal, cron and bulk cleanup.
Discovery is a read-only local control query, not agent.list.
Perform local maintenance on the owner Node when authorized.

## Interactive attach through saved SSH Nodes (1.2.214+)

```sh
~/.cam/camc attach node-b:worker
~/.cam/camc attach worker
~/.cam/camc attach node-b:beefcafe --client-config /private/client.json
```

Plain local attach keeps native tmux behavior. An interactive ambiguity shows
a numbered chooser with agent name and owner; cancellation starts nothing.
Local matches win. If no local match exists, a bare name needs the local Server
to resolve its owner. A qualified Node can match a saved Client name, SSH host
or short hostname; users do not need to enter internal Node IDs. Remote names
and ID prefixes are looked up through that owner's local JSON list before
attaching, so an older remote camc cannot silently pick the first duplicate.

The default saved config is `~/.config/cam-client/HOSTNAME.json`, respecting
XDG_CONFIG_HOME; `--client-config` selects another private Client config.
The selected Node must have a supported SSH profile accessible on this machine.
Desktop-only routes or opaque transports do not supply such a profile; use
CAM TUI's terminal view in those cases. An unconfigured host is never guessed.

camc reuses SSH host/user/port/key/jump options and opens a separate PTY channel
running `~/.cam/camc attach` on the **tmux-owning Node**, not the tool's LSF
execution host. SSH handles input and resizing. This is separate from Server
message forwarding and does not bootstrap Nodes, submit jobs or reboot tools.
Detach leaves the agent alive; connection loss exits without automatic retries
or local fallback. Normal SSH authentication and host-key policy are retained.
