# CAM Teams implementation and joint review

Date: 2026-11-02. Branch: `cam-teams`. CAM baseline: `4550099`.
CAM status: a separate **0.1.8-teams.3** preview is available under the dedicated
name `cam-tui-team`; the old personal `cam-tui-teams` entry is retained as an
alias. Shared publication and source-commit verification are recorded in
[the publication report](team-publication-20261103.md). Default `cam-tui` 0.1.7,
its configuration and the running daemon are unchanged.
See [current Desktop-style chat preview and verification](chat-layout-preview-20261103.md).
The [original Chats preview](chats-preview-20261102.md) records the owner's
production reply from 0.1.8-teams.2.
The earlier [three-surface preview](preview-install-20261102.md) is retained as history.
OV status: owner reports 0.2.19 released; production provider and native TUI
read-only preflight independently passed. See
[production preflight](production-preflight-20261102.md). OV Update 11 also
reports a verified owner-initiated production reply from the installed preview;
see [production write evidence](chats-preview-20261102.md#owner-production-reply-verified-by-ov).

## Review outcome

The optional-provider boundary is agreed. CAM owns agents, terminals and routing;
OV owns team data and permissions. The provider is a child of the TUI, disabled
by default. It is not loaded by the Server, Client daemon, Python camc, launcher,
monitor, scheduler or agent SDK. No mandatory Node runtime, hook or MCP is added
to CAM. This CAM work did not change production OV services. The OV owner
subsequently deployed its 0.2.19 release under its own approval.

OV coordination source:
`/workspace/user/demo-mem/docs/CAM-TEAMS-IMPLEMENTATION-STATUS.md`.
The OV owner reports release `2685299`; the production provider independently
reports version 0.2.19. The separate CAM preview is installed. In Update 11,
OV reports verifying the owner's production `messages.reply` from the TUI:
the operation is done and exactly one message exists for its key. The planned
testuser test DM is no longer required as a production check. Production Send
to agent remains untested; OV reports `cam_deliveries: 0` for this reply.
Update 12 records the owner's confirmation that the reply counts as the
production test and the testuser DM is cancelled. Keep default `cam-tui` 0.1.7;
Teams stays in the separate preview until a normal CAM release.

| OV decision | CAM review |
| --- | --- |
| D1 strict delivery attempts | Agree. Only a newly created intent with `allow_submit:true` permits a CAM send. A lost answer stays unknown; no automatic replay or alternate hook. |
| D2 `invalid_request` / `too_large` | Agree. Display a scoped error; do not treat it as a CAM outage. |
| D3 notes require an owned OV agent | Agree. Explicit author choice; prefer an existing exact binding among the caller's owned agents. OV enforces ownership. |
| D4 flat agent-first conversation rows | Agree. Render headers and conversations without deriving identity from display names. |
| D5 exact `cam:<node_id>:agent:<agent_id>` ref | Agree. Other host/session refs are hints, never automatic bindings. |
| D6 operation keys retained without expiry | Agree for v1. Elapsed time does not make a retry safe. A later retention policy needs a new agreement. |

C1-C7 are accepted: intent → authorized CAM `agent.send` → result; closing stdin
does not imply successful writes; other Clients reconcile delivery changes by
lookup; explicit owned author/binding; separate deployment approval; test-only argv
may use `/usr/bin/env` to select the disposable Home/API without a shell.
The CAM operation ID is never stored in `cam_msg_id`.

## CAM implementation

| File | Change |
| --- | --- |
| `components/cam-router/crates/cam-tui/src/teams_provider.rs` | Optional child supervision, JSONL, 2 s hello / 5 s total request budget, bounded requests/frames/events, read breaker, auth stop, process-group cleanup, cursor/resync and event deduplication. |
| `components/cam-router/crates/cam-tui/src/teams.rs` | Chats-only tree/filters, room/composer, viewpoint/readonly membership, exact DM binding, intent/result, unknown-write journal and sanitized text. |
| `components/cam-router/crates/cam-tui/src/ui.rs` | Agents list-title dropdown / F7; preserve outer geometry, terminals, filters and global CAM dialogs. Consume Chats input before terminal handling. This file also has unrelated pre-existing UI edits. |
| `components/cam-router/crates/cam-tui/src/lib.rs` | Export the two optional modules. Other existing exports are unrelated. |
| `components/cam-router/tests/fixtures/teams_provider.py` | Disposable malformed/hung/crashed provider and process cleanup fixture. |
| `components/cam-router/tests/test_tui_teams.py` | Actual PTY workflows, faults, lost writes, events and real-provider / two-Node outage checks. |

Settings are separate: `<client runtime>/teams-provider.json`, mode 0600,
owner verified, at most 16 KiB, `{enabled, argv:[...]}`. No file means disabled.
`--teams-dir /absolute/directory` optionally isolates provider settings and the
last-operation journal while retaining the existing Client daemon/socket; this
is how the installed preview preserves the default TUI's configuration.
The child gets a small environment allowlist; CAM tokens, tool Homes, tmux
identity and arbitrary inherited variables are removed. It reads its own OV
credential; keys do not travel in CAM frames or saved argv.

The Agents list title now offers `Agents ▾` / `Chats ▾`; F7 toggles the same
modes. The outer layout is unchanged. Memory/Notes and the separate Teams page
were removed at the owner's direction. Forms retain Back/Esc and ×. Ctrl+U
clears a text field. Return preserves the selected terminal.
Copy uses the existing clipboard helper in a background task and retains the
existing platform/terminal limitations.

Before a write, only key/kind are saved in private
`<client runtime>/teams-last-operation.json`; no business body is journaled.
Check write queries OV. Duplicate delivery retains the original operation key.
Accepted means CAM accepted the prompt, not that an agent read or answered.
Unknown writes are not automatically re-submitted. Autonomous OV wakeup and
terminal capture are disabled/deferred from v1.

## Current Chats-only verification

Owner Update 9/10 and direct layout clarification supersede the original
three-surface design. The current Desktop-style chat preview passed 52 library
tests and 2 CLI tests, 9 Chats PTY cases and 4 additional PTY cases against the final
static binary. It adds a bounded centered page, left/right bubbles, nearby
reply controls and a return-to-latest action. The installed preview was checked
with the real production provider without opening a conversation or sending/
marking messages. The owner's earlier production reply from 0.1.8-teams.2 was
verified server-side by OV in Update 11 and confirmed in Update 12. This is
peer verification, separate from CAM's automated read-only checks. See
[current report](chat-layout-preview-20261103.md).

## Earlier three-surface verification (historical)

The candidate uses the committed **Python SDK** baseline, not the unrelated
dirty native-camc migration. Source/test fixtures were exported from `4550099`,
then the optional modules and current TUI view were overlaid in:

`/tmp/cam-teams-ov-build-7ofpj_2v`

Candidate binaries: `/tmp/cam-teams-ov-target/debug`. These are development
binaries, not an installed/released version. Test Servers/daemon use fresh
identities, private Homes/sockets and temporary cat-based agents. No existing
user agent, LSF job, global Home configuration or production service is restarted.
Test-owned agents and processes are reclaimed on exit.

Observed verification:

- CAM message/runtime/Server baseline: 45 + 74 tests passed.
- Final TUI unit run: **44 passed**, including provider fault/cleanup and
  terminal-focus isolation.
- Native fixture workflow passed: chat/send/reply, Memory search/create, Notes
  post/reply and explicit CAM delivery/deduplication.
- Real provider + real bridge/v1 + **fake OpenViking** passed the same workflows,
  Memory read and team scope, `cam_msg_id NULL`, and two-Node forwarding while
  bridge/v1 were SIGSTOPed. CAM status and run/stop/reboot remained usable.
  Services resumed; Teams reconnected through Retry.
- Final controlled PTY sample: healthy terminal round trips 91/91/103 ms;
  OV paused 114/157/120 ms. An earlier sample was 118/253/203 ms healthy and
  118/123/119 ms paused. These small samples do not establish causality for
  differences or an absolute 100 ms response bound. Input did not wait for the
  provider's seconds-long request timeouts.
- OV peer reports provider 20/20, plugin 118/118 and bridge 98/98. Those are peer
  evidence, distinct from CAM's independently driven PTY tests.

Final combined PTY run: **5/5 passed, 99.429 seconds**. Evidence is retained in
[`e2e-20261102.log`](e2e-20261102.log). The cases cover:

1. Ten provider faults: hang, garbage, wrong version, crash, slow, oversize,
   flood, unavailable, unauthenticated, stderr noise. Terminal input, status and
   Nodes remain usable; disabling Teams retains CAM.
2. Native fixture Chats/send/reply, Memory search/create, Notes post/reply,
   control-sequence sanitization and duplicate CAM delivery suppression.
3. Provider updates refresh chat without automatically injecting agent input.
4. Real provider/bridge/v1 with simulated OpenViking; two Nodes; chat/reply,
   Memory search/read/create, Notes post/reply, exact target delivery, original
   operation-key retention and `cam_msg_id NULL`; bridge/v1 paused while CAM
   forwarding, terminal resize/history, status and run/stop/reboot work; recovery.
5. Unknown writes and their key survive TUI restart without replay. Missing
   provider executable does not stop terminal input or CAM status.

The combined run and final unit run returned exit 0. After teardown, no process
for the candidate TUI/Servers/daemon, protocol fixture or disposable stack was
left running. Formatting, Python test compilation and focused diff checks passed.

Reproduce from the isolated source directory using the existing runtimes:

```sh
CARGO_HOME=/tmp/cam-router-cargo CARGO_TARGET_DIR=/tmp/cam-teams-ov-target \
  cargo test --locked --offline --manifest-path components/cam-router/Cargo.toml \
  -p cam-tui --lib -- --test-threads=2

CAM_OV_PROVIDER_FIXTURE=/workspace/user/demo-mem/plugins/ov-mem/provider/fixture.mjs \
CAM_OV_PROVIDER_NODE=/opt/cam/shared/tools/node/latest/bin/node \
CAM_OV_PROVIDER_STACK=/workspace/user/demo-mem/ov/tests/provider_stack.mjs \
CAM_ROUTER_BIN_DIR=/tmp/cam-teams-ov-target/debug \
CAM_CLIENT_TEST_DAEMON_BIN=/tmp/cam-teams-ov-target/debug/examples/router_test_client \
PYTHONPATH=components/cam-router/tests:src \
  python3 -m unittest test_tui_teams -v
```

## Limits and release boundary

- The isolated joint tests use real bridge/v1/provider against simulated
  OpenViking. After OV's separate 0.2.19 deployment, production handshake,
  identity, health, chats and notes passed, including in a private native TUI.
  Those read-only checks do not certify production writes or real memory
  extraction. OV Update 11 separately verifies one owner-initiated production
  reply; it does not certify production Send to agent or all delivery outcomes.
  CAM is installed as a separate preview; the default TUI remains unchanged.
- This implementation is native TUI. Desktop/Mobile are unchanged; Desktop
  should use its existing extension contract later.
- Group membership editing, memory/note editing, automatic wakeups, capture and
  automatic retries of unknown writes are not offered in v1.
- Some healthy baseline terminal samples exceed 100 ms. CAM operations completed
  while OV was paused; broader performance claims need a dedicated benchmark.
- Review the focused source and this spec in the current checkout. Do not reset
  or broadly stage it: unrelated Desktop, Mobile and native SDK work is present.
  Nothing in this report authorizes commit, push or release.
