# Managed TCP access from launcher tools

CAM Server retains its Unix socket, Node identity, routing, protocol and operation
deduplication. camc 1.2.227 adds a managed mutual-TLS transport to that socket.
The transport runs independently of tmux and monitors, with Python 3.6 stdlib.

Development update (2026-11-28, not deployed): the Server now implements the
same mTLS entry in its own process. The updated manager detects `native_tcp: 1`
and uses it on explicit `server start --tcp` / `--tcp-port`; ordinary sync keeps
an existing legacy bridge until that migration is requested. Credentials, Node,
port and client profile are retained. TCP and Unix use the same router; no
loopback Unix connection or extra listener daemon is needed on the native path.
Upgrade the management CLI/Client before migration: old wire clients remain
compatible, but old installers do not understand integrated-process receipts.
Lifecycle and release limits are in [the lifecycle spec](cam-server-lifecycle-spec.md).

```text
launcher on the tmux owner
  -> remote tool environment: CAMC_SERVER_CONNECTION=<private connection file>
     -> camc: local owner uses Unix socket, checking Node identity
              remote owner uses authenticated TCP/TLS directly
                -> existing Unix CAM Server -> existing local/remote operations
```

Enable on each management host, using the versioned Python release and its
matching bundle:

```sh
camc server start --tcp                    # listen on 0.0.0.0; save a high port
camc server start --tcp --tcp-port 34567   # optional explicit high port
camc server status --json
camc server restart
camc server update --bundle /path/to/cam-server.bundle
camc server start --no-tcp                 # retain Unix access
camc server stop                          # stop the transport and Server
```

Repeated start reuses a healthy listener. Stop validates the process owner,
command and start time before signalling. The listener also exits when its
actual backend Server process exits; a subsequent start/update repairs it.
No daemon is attached to an agent's pane, and no agent/monitor is stopped.
Status includes enabled/running, PID, host, bind address, saved port, transport
version and certificate expiry, without key material. It checks the authenticated
connection, not merely PID existence. This release does not install a cron job
or system service; `server start` repairs a failed transport.

Only a remote launcher receives the connection variable. Direct/self launches
and auto's local fallback do not receive it; inherited parent context is cleared.
Without the variable or a recoverable CAM identity, ordinary camc retains its
previous host-local behavior, even when TCP is enabled. On the owner host,
missing/refused Unix sockets can select TCP;
wrong identities, unsafe credentials, TLS failures and post-submission errors
fail closed. No mutation is retried on another transport.

The unified-connection change in camc 1.2.229 selects TCP directly when the saved owner
is another host. It does not try an execution host's Unix socket with the same
pathname. Server 0.1.15 alone does not change an older CLI's selection behavior;
the caller must also have the updated Python CLI.
See [the shared connection model](cam-server-spec.md#4-连接模型).

From camc 1.2.228, a legacy remote tool does not need to restart to receive this
new variable. The CLI can recover the owner profile from its existing agent
ID/address and launch generation, or a private owner mailbox identity, checked
against the current same-user registry. A supplied generation must match; older
ID/address-only contexts recover the transport without inventing a sender
generation. Dead, stale, duplicate, mismatched or unsafe metadata does not select
a Server. The owner profile must be enabled and its hostname/Node must match.
This changes only the current CLI subprocess, not the live tool's environment.
Ordinary terminals without CAM identity, and local/self/fallback contexts on the
owner host, retain their existing behavior. There is no scan for arbitrary
reachable Servers and no use of a directory name as proof of agent identity.

The launcher knows the tmux owner's hostname; it does not guess that hostname
from an LSF container. A launched camc routes supported Server operations to
the owner, including a bare owner-local agent name/ID and run without --node.
Plain list remains scoped to that owner; --all uses existing cross-Node discovery.
The owner inventory still uses the shared user registry after authenticating the
Server. Existing inbox read/show/list compatibility retains its owner mailbox
adapter; this transport does not add new Server operations.

Credentials/configuration live privately under
`~/.cam/server/tcp-<owner-hostname>/` (0700 directory, 0600 files). The client
connection file contains the owner hostname, port, Node ID, socket path and TLS
file paths. It contains no embedded key bytes. Each host has a private CA and
separate server/client certificates; the CA signing key is deleted after creation.
TLS verifies both the server hostname and client certificate. Only camc hello
streams are accepted, with at most 32 concurrent connections. The Unix peer UID
and Node identity are checked before forwarding. Certificate generation requires
OpenSSL at setup time; runtime has no pip dependency. Certificates last one year;
expiry is exposed for planned renewal. Automatic credential rotation is not part
of this release.

This initial launcher deployment uses the existing same-user shared HOME for
credential paths. An execution environment without those files needs deliberate
credential provisioning; a TCP address alone is insufficient. The network must
allow the selected high port. No LSF RES/lsrun service, SSH key or monitor is
required for the TCP connection itself.
