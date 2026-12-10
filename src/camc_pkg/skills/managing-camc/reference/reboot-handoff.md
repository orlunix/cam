# Reboot or replace an agent without losing working context

Read this before restarting an agent or changing its tool or LLM. This is an operator/skill
workflow using existing commands, not automatic context migration by CAMC.

For this owner's requests, "restart/reboot an agent" includes restoring its
working context by default, unless the owner explicitly requests a blank
conversation. Prefer a verified native resume when it is safe and supported;
otherwise start a fresh session and ramp it up from the exact saved history
and a current handoff. Supervise it until ready and verify a concrete context
acknowledgement. The CLI `reboot` itself still starts a fresh conversation;
do not claim that it automatically resumes or delivers a handoff.

## Choose the supported operation

| Request | Current operation | Context behavior |
| --- | --- | --- |
| Same tool, different configured LLM | reboot TARGET --api PROFILE | Same agent ID; fresh conversation; deliver the handoff afterward. |
| Same tool, normal login instead of a configured profile | reboot TARGET --no-default-api | Same agent ID; fresh conversation; deliver the handoff afterward. |
| Different tool | run -t NEW_TOOL with a unique name and the same workspace | New agent ID; give the handoff as the initial prompt. |

Prefix commands with `~/.cam/camc`. First inspect `~/.cam/camc reboot --help`
and `~/.cam/camc run --help` on the owning Node; installed releases may differ.
The current reboot parser has no --tool, --model, --resume or initial-prompt
option. Do not invent those flags, edit agents.json to change tools, or promise
same-ID cross-tool replacement. If preserving the ID across tools is essential,
report that limitation before stopping the source. An external script with
additional behavior is not a standard reboot command.

`--api PROFILE` selects a configured model/profile; consult
`~/.cam/camc api list` for supported choices. It is distinct from the tool's
native model selector. Native login models, and slots inside a multi-model
profile, may require that tool's documented model selection. Check its actual
help/configuration and the effective model after startup; the chosen profile
name alone does not prove which slot/model is in use. There is no universal
CAMC --model flag. For reboot, --tool-args replaces the whole saved extra-argv
list: preserve necessary options, remove obsolete model/session options and
never append a contradictory selector blindly. --tool-env overrides merge by
variable name; review obsolete tool-specific settings when changing tools.

## Save before stopping

For Devin builds with `runtime.sessions`, use that recorded storage path;
the adapter selects native file storage in `~/.cam/devin-sessions/<agent-id>`
and keeps authentication/configuration shared. Devin appends `cli/` and stores
native session metadata in `sessions/<native-id>/meta.json`, with `log.jsonl`
beside it. Stop/reboot/rm retain this history, and the same agent ID uses the
same path on another shared-Home host. Reboot alone still starts a fresh
conversation. Never resume a native session while its original writer lives.

Legacy SQLite histories are not automatically imported or deleted. Do not
remove `sessions.db-journal`, disable SQLite/native session locks, or assume
an exported transcript JSON can be passed directly to native resume. A local
`/proc/locks` result cannot exclude a lock on a different NFS client. Find the
exact owning host/process before arranging a normal exit; if native migration
is unavailable, preserve the original files and use a labelled context handoff.

1. Identify the exact Node:agent, tool, workspace, source session ID and tool
   Home (including isolated Homes). Record launch/API/model settings, launcher,
   tool-env names, tool-dir and tool-args without exposing credentials. Check
   ongoing edits, child agents, loops and jobs; arrange their handoff separately
   rather than assuming reboot stops or recreates them.
2. For a live source, ask it through its existing terminal when safe to write
   a compact handoff. Never open a second writer on the same session. For an
   inactive source, use its original tool/Home/workspace to summarize its exact
   saved session when possible. If it cannot run, use available saved history,
   checkpoints and repository evidence; label the summary reconstructed and
   identify missing context. Do not claim a complete memory transfer.
3. Save a unique handoff outside temporary launcher directories, for example
   in an owner-private subdirectory of ~/.cam/recovery/ (directory 0700,
   file 0600). Include:

   ```text
   Source Node:agent, tool, session ID, Home, workspace, checkpoint time
   User goal and constraints
   Completed work and verification evidence
   Decisions and reasons
   Uncommitted changes and important file paths
   Open issues, pending jobs/messages and uncertain outcomes
   Next actions and how to resume them
   Original session/history locations for follow-up lookup
   ```

   Preserve the original history and worktree. Exclude secrets and unrelated
   conversations; prefer paths and evidence over dumping a full transcript.
   Tool-native compaction is not itself an exported handoff file.
4. Read back the file before destroying tmux. Verify the destination execution
   environment can read the same contents, including for remote launchers.
   Shared path spelling alone is not proof; compare a hash after transferring
   over an authorized connection. If this stage fails, keep the source intact.

## Execute and deliver

**Same tool, change configured LLM:** after the handoff is verified, on the
owning Node (or through its existing routed address):

```sh
~/.cam/camc reboot Node:AGENT --api opus55
# After the new tool input UI is ready:
~/.cam/camc send Node:AGENT --text 'Read /absolute/private/reboot-handoff.md. State the goal, completed work and next step, then continue. Do not repeat completed or unknown-outcome actions.'
```

`opus55` is an example: use a profile supported by the actual tool. Omitting
launcher/env options on reboot preserves their saved values; an explicit
`--tl none` requests local execution, while another approved launcher must be
chosen deliberately. Do not silently move an agent to LSF or inherit a stale
model override that defeats the requested profile. Reboot kills all old tmux
panes and starts a fresh session; it does not replay the handoff automatically.
For API-to-login, use `--no-default-api` instead of `--api`, then verify the
native model explicitly. Do not combine both options.

**Different tool:** create a fresh replacement on the verified owning Node,
with a unique name, original workspace, supported API/login choice and the
explicitly selected launch policy. For example, from that Node:

```sh
~/.cam/camc run -t claude -n replacement-cc -p /original/workspace --api opus55 --tl none \
  'Read /absolute/private/reboot-handoff.md. State the goal, completed work and next step, then continue. Do not repeat completed or unknown-outcome actions.'
```

This example intentionally selects local launch. For a different destination,
use `run --node Node` and verify both workspace and handoff access there.
`run` does not inherit the old agent's launch settings: explicitly transfer
only compatible settings, tags and user instructions. Do not copy source-tool
session/resume arguments, tool executable paths, credentials or Home settings
into a different tool. Do not use --system-file for a per-session handoff.
Native --resume only applies to a compatible source-tool conversation; it
cannot turn another tool's history into a native session.

Coordinate the cutover so the old and replacement tools do not concurrently
edit the workspace. Keep the source record/history until the replacement is
verified; stop/remove it only within the requested migration/cleanup scope.
A replacement has a new address: explicitly review parent/children tags,
loops and consumers of the old ID. Copying tags does not update counterpart
records or transfer those responsibilities automatically.

## Verify before reporting success

Babysit every transport through alive/started and an observed usable tool UI.
Resolve routine trust/startup choices within the user's instructions; report
login/authorization blockers. Verify the effective tool, LLM/profile, workspace
and launch policy. For a multi-model profile, verify the active slot as well.

Confirm the initial handoff instruction was submitted (not left waiting for
Enter), and that the new agent actually read the file and can state concrete
goal/progress/next-step facts. A started process, an echoed command or a generic
acknowledgement alone does not prove context receipt. Keep startup, input
acceptance, summary transfer and native full-history resume distinct.

On timeout, inspect the existing target before retrying; do not create duplicate
agents or resend a possibly accepted task automatically. Keep the handoff and
original history if startup or transfer fails. Record source/target addresses,
old/new tool and model, handoff path/hash, and any pending stage. Self-reboot
kills the source pane: use an independent operator for post-start verification,
or report that verification remains pending instead of claiming it survived
its own reboot and supervised the result.
