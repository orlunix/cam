# Chats dropdown preview: 0.1.8-teams.2

Historical report. The preview entry now launches
[0.1.8-teams.3 with the Desktop-style chat layout](chat-layout-preview-20261103.md).
The owner's production reply documented below was sent from 0.1.8-teams.2;
OV Update 12 confirms it counts as the production test and cancels the planned
testuser DM. Default `cam-tui` remains 0.1.7.

Date: 2026-11-02. Branch: `cam-teams`. Implements owner Update 9/10 and the
direct clarification that only the Agents list gets a dropdown; the outer
layout must stay unchanged.

Run the installed preview:

```sh
~/.local/bin/cam-tui-teams
```

Click **Agents ▾** above the existing agent list and choose **Chats**. The
left list becomes the OV chat tree and the right main region becomes a chat
room. **Chats ▾ → Agents**, or F7, returns to the original terminal tabs.
The original New/Settings/Nodes row, Filters box, list bounds and right main
bounds retain their positions. There is no separate Teams page, Back to Agents
page navigation, Memory/Notes view or per-agent Teams menu.

Actual final-static-build PTY output, rendered to images using only disposable
fixture data:

- [Agents list dropdown](screenshots/agents-chats-dropdown.png)
- [Chat room and composer](screenshots/chats-room.png)

These images come from the running native UI's terminal buffer; they are not
design mockups. Production conversations and credentials were not captured.

## Behavior

- The provider remains optional. Without an enabled configuration the original
  Agents-only UI remains, with configuration available in Settings.
- Chat search and All/Unread/Notifications occupy the existing Filters box.
  Agent filters retain their values when switching modes.
- The unfiltered OV list loads pages automatically: Me, shared, private and
  others' agents; conversations under each, presence, previews/time, unread/
  notification badges, folding and offline groups. Searching also finds an
  offline agent that has no conversation yet.
- The chat room shows members, seen-as viewpoint, ordered messages, quotes,
  notification reasons, reply/done and an inline composer. The viewpoint's
  messages are indented; mentions and flagged messages are highlighted.
- Opening a conversation marks actually rendered message IDs as read. Done
  clears its separate notification flag. Refreshes retain loaded history and
  the user's scroll position; at the bottom, new messages remain followed.
- Enter sends, Shift+Enter or Alt+Enter inserts a newline, Esc clears a reply
  target, and paste does not send. Writes are always as the person. An owned
  agent's private DM without the person has no compose or send path.
- A DM exposes Send to agent / Go to terminal only after resolving a verified
  exact binding against the current CAM snapshot. Sending remains explicitly
  confirmed and coordinated through OV intent/result. Duplicate attempts keep
  their original key and do not inject more input. Go to terminal uses the
  existing CAM open/attach path. No automatic agent wakeup was added.
- Unknown chat writes retain the key across UI restarts, are reconciled by
  lookup and are never automatically resent. No business body is journaled.

Group create/add/leave remains absent because `chats.manage` is unsupported.
Provider data omits some foreign-agent owner/tool metadata; missing fields are
not guessed. An ambiguous foreign-agent principal is not guessed for alignment.
Binding discovery is bounded (up to 128 current CAM candidates / ten seconds);
an unverified binding never exposes a terminal/delivery target. The list loads at most 2,000 rows; message requests fetch 50 at a time.
Automatic refresh retains up to 500 messages; Older fetches additional pages.
History can be trimmed when the refresh retention limit is reached.

## Validation

| Check | Result |
| --- | --- |
| Final TUI library / CLI unit tests | **50 + 2 passed** |
| Final Chats PTY suite | **8 passed, 86.702 s** |
| Same key workflows against the final static binary | **3 passed, 19.498 s** |
| Existing menu Back/form, agent filters, sidebar collapse/resize and terminal-tab workflows | **4 executed cases passed** |
| Final static binary visual inspection | Dropdown and chat room rendered; test processes/agents reclaimed |
| Installed preview with real production provider | user identity, dropdown, automatically paged list, room surface, Back to Agents and clean exit passed |
| Owner's subsequent production room reply | OV Update 11 reports operation done, one message for its key and expected bridge delivery states; peer server-side evidence |
| Original installation / configuration / daemon | Version, links, checksums, provider files and daemon PID/start time unchanged |

The eight Chats cases cover later pages and offline search, reply/done/read,
read-only membership, exact binding/delivery dedup/terminal return, independent
preview configuration, ten provider faults, events without terminal injection,
two-Node forwarding while the disposable OV stack is paused, and unknown-write
restart/missing-provider recovery. Test messages went only to disposable state.

The two existing menu/sidebar cases were initially absent from the isolated
baseline's test file (loader errors); their current test methods were copied
into that private test source and both actually executed successfully. The
other two baseline cases passed directly. A cat-based test tool echoes and
prints the same input, so duplicate-delivery assertions use a unique delivery
row and an unchanged before/after capture count, rather than assuming one
visible occurrence means one submission.

In the controlled two-Node PTY sample, healthy terminal round trips were
225/231/225 ms, and paused-OV samples were 227/232/227 ms. This helper includes
its polling interval; these values do not establish raw input latency or a
100 ms SLO. CAM forwarding and lifecycle operations remained usable during
the OV outage.

## Installation and production-write boundary

Versioned release:
`/home/user/.cam/client/previews/v0.1.8-teams.2-50aa97997bb1/`.

Binary SHA-256:
`50aa97997bb1d3437f5120a8c012fc3e6c50c7ac08d28924ac3125f1302ec552`.
Linux x86_64 musl static PIE, with no ELF interpreter or required shared
libraries. Built from the isolated published Python-SDK baseline, with the
Chats/UI overlay; the unrelated native-camc migration is not released.

Only the `cam-tui-teams` preview link was atomically advanced. The previous
preview remains installed. An already-open 0.1.8-teams.1 user window was
preserved; exit that preview with Ctrl+Q and reopen `cam-tui-teams` to use
the new version. Default `cam-tui` is still **0.1.7**, and the existing
daemon remains PID 1099995 with the same start time. No Server, camc, SDK,
agent, monitor or tmux was installed/restarted by this update.

The preview reuses its existing private provider configuration and journal:
`/home/user/.config/cam-teams-preview/example.com/`.
The automated production UI check did not open an existing conversation, avoiding
mark-read side effects. The testuser test-DM form was filled and cancelled;
no production test DM or Send to agent was performed by that check. No CAM
reply was sent to the OV agent.

## Owner production reply verified by OV

Source: Update 11 (2026-11-02 20:15) in
`/workspace/user/demo-mem/docs/CAM-TEAMS-IMPLEMENTATION-STATUS.md`.
CAM read this evidence; the following server-side observations are OV's
verification, not an independent CAM database query.

At 20:11:36, the owner sent `hello` from preview **0.1.8-teams.2** as
`u:user`, replying in room `ov-mem` (`g-zghf6`) to `m-2d7dj`.

- Method: `messages.reply`; operation key:
  `713eeb7080794c31928f7a384f3b230d`; state: `done`.
- Result: message `m-x58hv`, `duplicate:false`; exactly one message has that
  key. This observation is specific to this operation, not a general
  exactly-once delivery guarantee.
- Bridge delivery to `ag:user/demomem` was acknowledged. Member deliveries to
  `ag:testuser/rvtracer-reviewer` and `u:testuser` remained queued; this does
  not establish that those recipients read or answered it.
- `cam_deliveries: 0`: production Send to agent was not exercised.

This owner-initiated reply completes the production chat-write check. The
previously planned testuser test DM is no longer a pending acceptance step;
no additional test message is needed unless the owner asks.

Private operational metadata: `/tmp/cam-chats-layout-gws6hbcq/`.
No commit or push was made. Unrelated dirty worktree changes were preserved.
