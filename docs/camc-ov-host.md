# CAMC host description for OV

`camc ov-host --json` prints the `ov-host/1` description maintained by CAMC.
`camc --json ov-host` and plain `camc ov-host` return the same JSON. The
`camc_version` field comes from the executable's own version. This command
does not initialize storage, read agent registries, query tmux/LSF, connect a
Server or start a process. It also works before the user's CAM Home exists.

The description is an optional integration boundary. CAMC imports no OV
package, installs no hook and starts no OV background worker. OV may cache the
description for the resolved executable path/mtime and retain its own fallback
when an older executable does not support this command.

## Identity

New `run`, reboot and launcher recovery executions supply these values to the
tool after inherited environment, tool overrides and runtime Home setup:

```text
CAMC_AGENT_ID=abc12345
CAMC_AGENT_ADDRESS=example.com:abc12345
```

The address names the **tmux-owning CAM Node**, even if the tool executes on a
different SSH/LSF host. Local, verified current-allocation, battach, SSH, qsub
and the final local fallback preserve this identity. The variables are hints,
not credentials or permission to impersonate another user. A child agent gets
its own values instead of inheriting its parent's identity.

Existing processes cannot receive a new environment retroactively. The
description retains a fallback for existing CAM-owned `cam-ID.sock` tmux
sockets, with the literal socket path checked against CAMC's record. Existing
adopted arbitrary-session/default-socket tools are not covered by that fallback;
do not restart them merely to make OV detect them. Custom user launcher code
that clears environment must preserve these values itself.

## Verify and state

The primary variant resolves the address and executes this argument array:

```json
["camc", "--json", "status", "{address}"]
```

The legacy tmux fallback queries the captured agent ID through the same status
command. A successful single-agent response is a JSON object with `id`,
`hostname`, `status`, `state`, `phase`, `tmux_session`, `tmux_socket`,
`session_id` and `pid`, among other fields. `pid` is the **monitor** PID; it
must not be compared to a native tool process as proof of identity.

The address variant verifies the returned `id`; the tmux variant verifies
`tmux_socket`. State reads the same query's `state` field, allowing OV to reuse
the verification response. CAMC `idle` maps to OV `idle`, `running` maps to
`busy`, and stopped/failed/killed map to `unknown`. Missing/error responses
must not be treated as an idle, deliverable agent.

Remote status/delivery still require an existing authorized CAM Server route.
Publishing an address does not create SSH connections, peers or grants.

## Delivery

```json
["camc", "msg", "send", "{address}", "--no-wait", "--text", "{line}"]
```

The legacy tmux variant uses `{id}`. Each replacement stays one argument;
message text must not pass through a shell. Before delivery, OV removes
`TMUX`, `TMUX_PANE`, `CAMC_TMUX_SESSION`, `CAMC_AGENT_ID`, `CAMC_AGENT_NAME`
and `CAMC_AGENT_ADDRESS`. CAMC then treats the sender as the external user,
rather than inferring an agent from its tmux context. The descriptor does not
change sender inference or bypass normal routing/authorization.

`queues: true` delegates queuing/injection to CAMC. `--no-wait` does not wait
for the agent's reply. Success output contains `MSG_ID=<hex>` and a status;
the descriptor extracts that message ID. It does not claim that an accepted
message has already been processed by the agent.

The description allows up to 15 seconds for each background command. A timed
out delivery has an **unknown outcome**: inspect/report it; do not resend or
deliver it again through a hook. CAMC's new description command itself does
not deliver anything.
