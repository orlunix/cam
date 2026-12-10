# Desktop-style chat layout: 0.1.8-teams.3

Branch: `cam-teams`. Installed as the separate `~/.local/bin/cam-tui-teams`
preview. Default `cam-tui` remains **0.1.7** pending a normal CAM release,
as confirmed in OV Update 12. Source changes remain uncommitted.

## Reference and behavior

The Desktop Assistant's effective width comes from two containers:

- [Desktop shell](../../web/css/desktop.css): `--desktop-rail-wide: 1200px`;
  the extension view uses `width: min(100%, var(--desktop-rail-wide))` and
  automatic side margins.
- [Assistant extension](../../extensions/packages/assistant/index.html):
  right-aligned user bubbles have `max-width: 85%`; sender/time labels are
  quieter and the composer stays below the transcript.

The TUI follows that structure using terminal cells rather than pixels.
The chat toolbar, room frame, history and composer share a centered column
of at most **100 content cells**, plus two border cells. The outer sidebar,
Filters, Agents/Chats dropdown and terminal layout retain their positions.
Bubbles use 85% of the column on normal panes; very narrow panes use the
available width. The existing viewpoint determines which messages align
right. Bodies remain left-aligned within each bubble and wrap at word
boundaries; long paths/words fall back to cell wrapping.

Reply/done buttons sit below their message. Right-click anywhere in the
bubble starts a quoted reply without sending. The composer has a visible
reply-cancel × in addition to Esc. While browsing history, **Latest messages**
returns to the bottom; wheel, PageUp/PageDown and End remain available.
Refresh retains the existing scroll/follow behavior. Membership checks,
person-only writes, delivery confirmation and unknown-write suppression are
unchanged. No provider, Desktop or Server source changes are required.

Actual final-static-build PTY renders, with disposable fixture data only:

- [220-column terminal](screenshots/chat-room-bounded-wide.png)
- [90-column terminal](screenshots/chat-room-bounded-narrow.png)

## Verification

| Check | Observed result |
| --- | --- |
| Final TUI library / CLI unit tests | **52 + 2 passed** |
| Full Chats PTY suite | **9 passed, 98.216 s** |
| Final static preview, four key PTY workflows | **4 passed, 26.569 s** |
| Native visual inspection | Final static binary at 220 and 90 columns; centered frame, wrapped bubbles and fixed composer inspected |
| Installed preview with production provider, read-only | Existing daemon connected; user identity and paged Chats list loaded; return to Agents and clean exit passed |
| Existing installation | Default link/binary, Client configuration, provider settings/journals and daemon identity unchanged |

The new regression covers width bounds, left/right alignment, a complete long
message, right-click reply, cancelling a reply, returning from history, narrow
resize, draft input and terminal isolation. Existing cases cover read-only DMs,
exact binding/deduplication, ten provider faults, events, two-Node operations
during an OV outage, preview isolation and unknown-write recovery.
Initial concurrent PTY runs were interrupted by SIGTERM and are not counted
as passes; the final sequential runs above returned exit 0.
Final teardown reclaimed test-owned agents and processes. Two disposable
agents left by the interrupted runs were also removed through their exact
IDs and private test Homes; no existing user agent was removed.

The installed-preview check did not open a conversation or message form,
mark messages read, send a production message or invoke Send to agent.
The owner's earlier `hello` from 0.1.8-teams.2 remains the production write
test; OV Update 12 confirms the testuser test DM is cancelled.

## Installation and review

```sh
~/.local/bin/cam-tui-teams version
~/.local/bin/cam-tui-teams
```

Exit an already-open preview with Ctrl+Q and reopen it to load this version.
Existing user windows and agents were not terminated.

Versioned directory:
`/home/user/.cam/client/previews/v0.1.8-teams.3-bc9031f7ce9e/`.
Binary SHA-256:
`bc9031f7ce9e2e734077fa011ffccbeb6370d51bb62e789a2d549d2281c99d53`.
Linux x86_64 musl static PIE; no ELF interpreter or required shared libraries.
The build uses the isolated published Python-SDK baseline `4550099` with the
focused TUI overlay. The unrelated native-camc migration is not included.
No Server/SDK/camc or default TUI update, agent restart, commit or push.

Focused source changes: `crates/cam-tui/src/teams.rs` and
`tests/test_tui_teams.py` under `components/cam-router/`, plus this report,
screenshots and the current design/status notes. Review the pre-change patch
at `/tmp/cam-chats-natural-6ki9a26h/focused.patch`; operational metadata is
in the same private directory. Preserve unrelated dirty worktree changes.
