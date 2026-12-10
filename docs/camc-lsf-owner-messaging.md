# LSF tools retain their tmux owner's message identity

camc 1.2.216 adds an owner-side message mailbox for managed remote launches.
It does not require an SSH connection from an LSF tool back to its tmux owner.

```text
LSF tool: camc msg send/reply/wait/read
    -> private files on shared Home (same user, same absolute path)
    -> original management Node's monitor
    -> existing camc message command and local CAM Server
    -> existing authorized Client route -> target Server -> target agent

reply -> original management Server -> tmux pane0 -> launcher PTY -> LSF tool
```

For example, a tool on e14-027 whose tmux is on 064 still sends as the 064
Node and its original agent ID. An execution-host Server cannot impersonate
064 simply by changing a source field; this design submits at the real owner.

## Scope and requirements

- Python 3.6+, standard library only, Linux, same UID and a shared writable Home.
  The new directory must be visible at the same absolute path on both sides.
  Filesystem locking must work; the live test uses the existing site-specific NFS.
- The tool's camc, launcher and owner's monitor must use 1.2.216+. Existing tools must be
  restarted through their normal authorized run/reboot flow to receive the
  new environment. Do not reboot unrelated production agents during an update.
- Existing owner Server/Client routes and peer permissions are still required
  for cross-Node messaging. This change does not install keys or start Servers.
- Only the six existing `msg` actions are relayed. `list`, `status`, `reboot`,
  attach, OV's user-level verify/deliver path, and general remote execution are
  not added to this mailbox. Ordinary local commands retain their existing path.

The launcher sets `CAMC_MESSAGE_MAILBOX` to
`~/.cam/owner-messages/<agent-id>.<launch-id>` and exports the original
`CAMC_AGENT_ADDRESS` and launch identity. Runtime metadata records the mailbox
path, without credentials. A locally accessible matching tmux pane keeps the
normal local path; a same-hostname container with an inaccessible tmux does not.

## Delivery, failure and retention

Directories are 0700 and files 0600. Owner, file type, launch ID and message
action are checked. The monitor runs argv without a shell and never accepts
arbitrary operations through this mailbox. It claims each request by rename
before spawning the existing command. A launch lock prevents two monitors from
consuming the same mailbox. Children are bounded to four and do not block the
monitor's screen/status work; output is bounded to 64 KiB per stream.

Requests are atomically published. Heartbeats and pre-created result files
keep a stable inode and use file locks, avoiding new-file negative caching for
responses across NFS. The heartbeat refreshes every ten seconds; a stale or
closed monitor causes an explicit failure. Polling adds approximately one
monitor cycle plus filesystem/route latency, not a real-time guarantee.

An expired unclaimed request is not executed. A caller can cancel an unclaimed
request. A timeout after claiming, interrupted worker or monitor restart is an
unknown outcome and is never automatically re-executed or sent via another
transport. The error includes a request ID. Already delivered business replies
that overtake the delivery acknowledgement count as successful async delivery.

Successful callers remove their result files. Current consumers prune abandoned
results and temporary files after one day; only pending files count toward the
32-request queue limit. Closed launch directories may remain for diagnostics;
this is not a fleet-wide garbage collector.

## Validation

`tests/test_owner_messages.py` covers owner identity, missing IPC visibility,
same-hostname/inaccessible tmux, send/reply/wait output, private-file rejection,
launch fencing, interrupted claims without replay, consumer exclusivity,
concurrent slow/fast requests, stable response inodes, and historical results.

`tests/test_owner_messages_e2e.py` uses real Servers, Client, monitors and tmux
with two disposable stdin-based tool fixtures. Run it normally for local
validation. To explicitly reuse an already authorized allocation:

```sh
CAMC_LSF_TEST_JOB_ID=<verified-owned-running-job-id> \
CAMC_LSF_TEST_PYTHON=/path/to/working/python3 \
python3 -m pytest -q -s tests/test_owner_messages_e2e.py
```

This opts into a custom battach fixture rather than changing the normal
auto launcher's Rocky policy. It neither submits nor kills the allocation.
No external AI inference or business messages are used. All fixture agents,
monitors, Servers, Client and shared test directories are removed after testing.

The subsequent [transport matrix](testing/camc-owner-bridge-transports-20261105.md)
separately verified direct qsub tool startup, battach and SSH. All three
remote tools failed to connect to the actual original-owner socket and
successfully used the message bridge. The local `none` control connected
directly without a mailbox. SSH reached a host shell rather than the LSF
container; the owner communication requirement still applied.
