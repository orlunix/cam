# Teams preview installation and production read-only check

Date: 2026-11-02. CAM branch: `cam-teams`; published baseline `4550099`.

Historical report for **0.1.8-teams.1**. The entry now launches
[0.1.8-teams.3](chat-layout-preview-20261103.md). OV Update 11 verifies the owner's
subsequent production reply from [0.1.8-teams.2](chats-preview-20261102.md), so the test DM described below
is no longer a pending acceptance step. The original observations below are
retained as history; do not execute the superseded DM plan.

## Installed preview

The independently versioned preview is installed for user on SITE-A046:

```sh
~/.local/bin/cam-tui-teams
~/.local/bin/cam-tui-teams version
```

Version: **0.1.8-teams.1**. Open **Teams / F7**; F7 returns to Agents.
Ctrl+Q exits the UI and leaves the existing daemon and agents running.

| Item | Location / observation |
| --- | --- |
| Entry | `/home/user/.local/bin/cam-tui-teams` |
| Versioned release | `/home/user/.cam/client/previews/v0.1.8-teams.1-efb50bfae8fc/` |
| Binary SHA-256 | `efb50bfae8fc37db875b3f2133581752f8c2a83e2b60c3767ba4d343df0e01c0` |
| Target | `x86_64-unknown-linux-musl`; no ELF interpreter or required shared libraries |
| Separate Teams settings | `/home/user/.config/cam-teams-preview/example.com/teams-provider.json` |
| Separate write journal | Same preview directory, `teams-last-operation.json`; not created by this read-only check |
| Provider | Exact argv from [production-provider.example.json](production-provider.example.json); production OV 0.2.19 |
| Daemon | Existing 0.1.7 daemon, same PID/start time throughout; no new daemon or Server installed |

Release/settings directories are mode 0700 and provider configuration is 0600.
The wrapper supplies `--teams-dir` while leaving ordinary Client configuration
selection unchanged. The TUI uses the existing daemon, agent cache and Node
connections; Teams configuration and the last-operation journal use the separate
directory. The optional directory argument does not change CAM's IPC socket.

The original `~/.local/bin/cam-tui` still reports **0.1.7**. Its symlink,
executable checksum, saved Client configuration and existing Teams files were
compared before and after installation/UI testing and are unchanged. No tool,
monitor, tmux or production service was restarted. No commit or push was made.

The preview uses the previously tested isolated Python-SDK source baseline,
with the optional Teams modules and UI overlaid. The unrelated native-camc
migration in the working tree was not included. This is a TUI-only preview;
it does not release a Server/SDK bundle or replace the default Client.

## Verification

- TUI library tests: **45 passed**, including independent settings/journal with
  a shared CAM socket. CLI argument tests: **2 passed**.
- Full isolated Teams PTY suite: **6 passed, 101.211 seconds**. Includes a live
  preview using the shared test daemon, fixture writes only to its private
  state, default settings/journal unchanged, faults, unknown-write recovery and
  the disposable two-Node real-provider stack.
- Final static release binary: the preview-isolation PTY workflow independently
  passed, **1 test, 4.202 seconds**.
- Installed preview, real production provider, actual native UI in a PTY:
  shared daemon connected, **OV ready · user**, Chats/Memory/Notes opened,
  Back to Agents and clean exit all passed.
- The testuser test-DM form was filled and **cancelled without submitting**.
  No production message, mark-read, memory/note write, binding or Send to agent
  was performed; no write journal was created.
- After teardown, no preview UI or production provider process remained.
  The original daemon PID/start time was unchanged and its 10 Nodes were ready
  at the pre-install check.

Private operational metadata and scripts, without credentials or conversation
bodies: `/tmp/cam-teams-preview-ws4w3a8c/`. No live conversation screenshots or
terminal contents were retained.

## Pending production write

The forwarded OV Update 8 requests one test DM from user to testuser. The
checkout's [AGENTS.md](../../AGENTS.md) requires direct user authorization for
contacting others; a forwarded message is context rather than that authorization.
A direct authorization question was presented in this conversation. It remains
unanswered at the time of this report, so **the production DM has not been sent**.
No CAM message was sent to the OV agent either; this status file is available
for its read-only review.

Prepared message:

```text
cam-teams production check from cam-tui preview (test message, user -> testuser; 2026-11-02)
```

After direct authorization, submit exactly this one DM from the installed
preview's Teams view, retain its operation/message identifiers, and verify the
outcome by lookup. Do not automatically retry an unknown outcome, send to a room
or another recipient, or invoke production Send to agent.
