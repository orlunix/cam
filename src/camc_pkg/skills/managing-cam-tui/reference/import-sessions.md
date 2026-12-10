# Import current tool sessions into CAM TUI

Default to importing this user's Claude, Codex and Pi sessions from tool HOME
and saved history, including sessions started in ordinary terminals and LSF.
Reconnect live managed/tmux sessions too. Cursor is best-effort when installed
resume support and readable metadata are available. A transcript is not an
alive agent. This is the default **skill execution** workflow, not an automatic
scan on every TUI program startup.

For transfer into a **new** CAM agent, use the user's selected mode: native
fork, or resume the source to generate a compact handoff and seed a fresh
agent. The summary-transfer path also works when a tool lacks a CLI fork
option. Continuing the original session ID is a separate, explicit choice.

## Discover tool Homes and history

Inspect the user's selected tool environment and saved CAM runtime metadata
on each owner Node. Read only named HOME variables and transcript metadata;
never dump full environments, credentials or conversation bodies. Include
custom Homes, not just dot directories beneath the current shell's HOME.

| Tool | Home/history discovery | Native resume |
|---|---|---|
| Claude | `CLAUDE_CONFIG_DIR`, otherwise `~/.claude`; `projects/*/*.jsonl`; include known legacy `~/.cam/claude-api/projects` | `claude --resume SESSION_ID` |
| Codex | `CODEX_HOME`, otherwise `~/.codex`; `sessions/**/*.jsonl`, `archived_sessions/**/*.jsonl`, known managed overlays | `codex resume SESSION_ID` |
| Pi | `PI_CODING_AGENT_DIR`, otherwise `~/.pi/agent`; `sessions/**/*.jsonl`; honor `PI_CODING_AGENT_SESSION_DIR` and known `--session-dir` | `pi --session /absolute/session.jsonl` |
| Cursor | Installed CLI chat listing/picker and selected config/data directories; verify chat ID and workspace | `cursor-agent --resume CHAT_ID` |

Verify these options against the installed binary's `--help` before use.
Read bounded JSONL headers/metadata to recover exact session ID, cwd, tool and
mtime. Skip malformed/unreadable files individually and report them. Resolve
owned symlink targets and deduplicate shared NFS files by real path plus tool
and conversation ID; the same Home visible on multiple hosts is not multiple
conversations. Exclude subagent transcripts and sessions already mapped to CAM.
Group histories by tool/workspace and report counts before a large batch;
import the requested scope, checkpointing each recovered conversation. Do not
silently start every archived transcript when the user requested current sessions.

Use the original conversation's workspace and authentication/Home. A missing
workspace or inaccessible custom Home needs help, not an invented replacement
path. Preserve original files, permissions and configuration.

## Inventory first, without restarting tools

1. Read the current Client's `snapshot` and existing Node profiles. Inventory
   this user's managed records and tmux servers on each reachable owner Node.
   Inspect the default tmux server, `$TMUX`, known CAM socket directories and
   owned VNC/LSF environments. Do not scan other users' sessions.
2. Enumerate each actual socket explicitly:
   ```sh
   tmux -S "$SOCKET" list-sessions -F '#{session_name}'
   tmux -S "$SOCKET" list-panes -a -F '#{session_name}:#{window_index}.#{pane_index} #{pane_pid} #{pane_current_path} #{pane_current_command}'
   ```
   Omit `-S` only when inspecting the default server. Follow owned pane child
   processes to identify the real tool. `node`, `bash` or `ssh` alone does not
   identify Claude/Codex/Cursor/Pi. Extract executable identities; do not print
   full argv, environment or conversation content.
3. Track `(owner Node, namespace, socket, tmux session, pane)` and tool type,
   workdir and existing agent ID. Shared Home is not a machine-local inventory.
   Two VNC displays on one host can share the same tmux server; deduplicate it.
   An LSF tool's execution host is not necessarily its tmux/agent owner.

Classify every result:

| Existing session | Action |
|---|---|
| Already registered and reachable | Keep its ID; sync its owner Node and reattach |
| Unregistered tmux with tool at `0.0` | Adopt in place, then sync and verify |
| Custom socket or conflicting tmux name | Resolve socket/name compatibility first; otherwise report blocked |
| Tool in another pane | Preserve layout; report that primary-pane mapping is needed |
| Live process in an ordinary terminal, without tmux | Use its existing terminal for a summary when idle; seed a fresh CAM agent, or use a verified native fork |
| Saved conversation only | Fork, or briefly resume it to write a handoff and start a fresh CAM agent; reuse the original ID only when requested |

Do not kill/reboot/resume a running session to make an import appear successful.
The current backend cannot move an arbitrary live terminal's process, stdin and
history into tmux merely from its PID. Invasive terminal reparenting is outside
this workflow. The import request authorizes recovering inactive histories.
For active ordinary terminals, use the existing session for the summary rather
than resuming it concurrently. Request help when that terminal cannot be
controlled; retain `handoff pending` and continue other sessions. A native fork
must have a verified distinct conversation ID before both processes continue.
Do not describe a fork, resumed process or summary transfer as in-place adoption.

## Transfer context through a compact handoff

Use this mode when requested, including for Cursor, or when native forking is
unavailable. It creates an independent conversation from a summary; the full
original history stays at its source.

1. **Resume the source for summarization.** For an inactive session, reopen
   its exact ID with the original tool, Home and workspace. Ask only for a
   handoff; do not continue the old task or replay past commands. For a live
   source, ask through its existing terminal when idle. If neither is possible,
   report the access/login/handoff blocker rather than starting a second writer.
2. **Write the handoff.** Have the source produce a concise Markdown file in
   a private owner directory, for example a unique subdirectory of
   `~/.cam/imports/` (directory 0700, file 0600). Include source tool/session ID,
   workspace and checkpoint time, then:

   ```text
   Goal and user constraints
   Completed work and verification evidence
   Current changes and key file paths
   Decisions and reasons
   Open issues, blockers and uncertain findings
   Next actions
   ```

   Preserve exact facts needed to continue, including uncommitted work and
   running jobs whose outcomes are pending. Prefer file references over long
   logs. Exclude keys, tokens and unrelated conversations. Native `/compact`
   or `/summarize`, if supported, may help; its completion alone is not an
   exported handoff. Verify the file is complete and readable before proceeding.
3. **Make it available on the destination.** Verify the new agent's execution
   environment can read the file, including through an LSF launcher. Reuse an
   owned shared Home when available; otherwise transfer only the handoff through
   an existing authorized connection, preserve private permissions and compare
   its hash. A matching path on two Nodes is not proof of matching content.
4. **Start a fresh CAM agent.** Use a unique name and the normal tool/Home,
   workspace, launcher and API policy. Supply a short initial prompt pointing
   to the handoff; leave out resume/fork options in this mode. For example,
   after verifying the selected Node can access the file:

   ```sh
   ~/.cam/camc run -t cursor -n imported-cursor -p /original/workspace \
     'Read /absolute/private/handoff.md. Confirm the goal, current progress and next step, then continue within the recorded user instructions. Do not replay completed actions.'
   ```

   Use `run --node Node` for a verified remote owner. Avoid `--system-file`
   for this transfer: a per-session handoff belongs in the initial prompt,
   not in shared workspace instructions. A resumed temporary source helper
   can exit after its summary is verified; keep an existing source session
   available unless the user requested a move. Coordinate concurrent edits
   to the same workspace.
5. **Verify delivery and readiness.** Follow Terminal 0 through trust/startup
   choices to `started`. Check the new agent acknowledges the actual goal,
   progress and next action from the file; a running prompt alone does not
   prove context arrived. Sync its Node into the current TUI. Retain the
   handoff and original history if any later stage fails.

Checkpoint source tool/Home/session ID, handoff path/hash/time, transfer mode,
destination Node:agent and new tool session ID when available. Retry the
pending stage using the same handoff and target; do not create another agent
after a timeout with unknown outcome. Report `summary transferred` separately
from full-history forks or same-session resumes. This mode preserves a compact
working context, not the original terminal process or complete scrollback.

## Native fork or explicit same-session resume

For a requested full-history copy, installed versions may support
`claude --resume SESSION_ID --fork-session`, `codex fork SESSION_ID`,
`pi --fork SESSION_PATH_OR_ID`, or Cursor's interactive `/fork`. Verify the
installed tool and CAM adapter can launch and track the distinct new session;
Cursor's interactive command is not a `--fork` CLI flag. If a fork changes the
source terminal to the new chat, release that writer before resuming the copy
under CAM. Otherwise use the summary-transfer path. Do not label an ordinary
resume as a fork.

Use the following original-ID resume flow only when the user wants to continue
that same conversation. Confirm its prior writer has exited before resuming.

Run on a reachable owner Node with the history and workspace available. Let
the normal launcher policy choose the execution environment: local (`none`)
is the default everywhere. Explicit `auto` uses self → battach → SSH →
configured submission → local, without implicit project registration.
LSF job IDs are hints until verified; SSH host access does not imply container
attachment. Preserve the tool Home in an LSF allocation/shared filesystem.

Use a unique short name. With no new prompt, examples are:

```sh
~/.cam/camc run -t claude -n imported-claude -p /original/workspace --resume SESSION_ID
~/.cam/camc run -t codex -n imported-codex -p /original/workspace --tool-args 'resume SESSION_ID'
~/.cam/camc run -t pi -n imported-pi -p /original/workspace --tool-args '--session /absolute/session.jsonl'
```

Current `camc --resume` supports Claude and Pi; check the installed help for
older releases. Codex/Cursor use native resume options through `--tool-args`;
shell-quote paths containing spaces within that argument.
For custom Homes, inspect adapter runtime policy first: a `--tool-env` HOME
override may be superseded by a managed overlay. Verify the final selected
Home can read the original history; do not claim a fresh conversation was
imported. Do not edit the shared adapter or disable isolation globally.
If that Home cannot be selected safely, report the exact per-session blocker
and request help rather than moving transcripts or auth secrets blindly.

Supervise the new agent to `started` and check its tool's resume identity and
visible conversation. Handle routine trust/onboarding choices yourself as in
managing-camc. For qsub waiting, report the job/agent and `queued`, not `started`.
Missing login, an active-writer lock or a failed restore needs help; a launch
exit code alone is not proof of a recovered conversation. Import is idempotent:
record `(tool, Home, conversation ID) -> Node:agent` and reuse it on reruns.

## Adopt eligible tmux sessions

Run on the actual owner Node, inside the namespace that owns the tmux socket.
Use that Node's current Python `~/.cam/camc`; Rust camc is development-only.
Verify executable versions first; never downgrade a newer camc during Node sync.

```sh
~/.cam/camc add --help
# Run with the existing pane's working directory as CWD:
~/.cam/camc add "$SESSION" --tool claude --name "$NAME"
```

Use `codex`, `cursor` or `pi` as appropriate. Record the returned ID. Existing
registered sessions need a sync, not repeated adoption. Before adoption inspect
records across the shared registry: this CLI deduplicates by tmux session name.
Never re-adopt another host's same-named session and change its ownership.
Resolve a collision with a unique tmux name only when that rename is authorized;
otherwise report that individual session as blocked and continue with others.

The current Python `add` accepts no `--socket` flag. For an owned custom socket,
a compatible alias at `/tmp/cam-sockets/SESSION.sock` can allow the existing
lookup to find it. Create that alias only after verifying socket ownership,
user-owned directory, safe session filename, and no conflicting record or alias.
Preserve the original socket; never replace an existing path. A matching alias
can be reused. If these conditions cannot be established, report blocked rather
than inventing `camc add --socket` or editing the registry blindly.

Capture and status must work from a fresh shell with no inherited `$TMUX`, not
only from inside the original session. This checks that Server-side attachment
can resolve the same socket. Verify monitor activity separately from tool
activity. A retained shell or an `alive` label alone does not prove a live tool.

## Bring imported agents into the current Client

Resolve the owner Node in the same current Client configuration, connect it,
then perform scoped sync:

```sh
cam-tui rpc node.sync '{"node_id":"RESOLVED_NODE_ID"}' --config "$CLIENT_CONFIG"
cam-tui rpc snapshot '{}' --config "$CLIENT_CONFIG"
```

Check the sync result as well as the snapshot. An older Client may return only
`members`/`updated_nodes` (configured peering), even with `node_id`; this is not a scoped
agent refresh. Retain adoption and a working connection, wait for normal
snapshot refresh, and report manual scoped sync unsupported on that release.
A successful request is not proof that the tunnel is ready or a terminal works.

Verify each ID appears under the correct Node and select it in the TUI. For
adoption, compare Terminal 0 with the original pane and preserve its process,
conversation, scrollback and auxiliary panes. For a fork or summary transfer,
verify the new conversation and context receipt instead; preserve the source
separately. A second writer may make a view read-only; do not evict another
viewer automatically.

A successful adoption remains useful even if Client connection/sync fails:
record `adopted; visibility pending` and retry only the pending connection step.
Report counts by tool and Node: discovered, already visible, adopted, connected,
blocked and failed, with an individual reason and next step for every remainder.
