# CAM Teams design references

## Current Teams preview

The dedicated command is **`cam-tui-team`**. It uses the approved Chats UI,
including the Agents/Chats dropdown, a bounded centered chat page, message
bubbles and inline replies. Default `cam-tui` stays at 0.1.7 until a normal
CAM release. The older `cam-tui-teams` personal entry is a compatibility alias.

Shared entry on the NFS installation:

```sh
/opt/cam/shared/bin/cam-tui-team
```

The versioned shared installation is under
`/opt/cam/shared/tools/cam-tui-team/`, selected by its `current` link.
The launcher's first UI invocation initializes only the user's separate
`~/.config/cam-teams-preview/<hostname>/teams-provider.json`, mode 0600,
from [the credential-free example](production-provider.example.json).
Existing settings are retained; `--teams-dir DIR` selects another directory.
OV authentication uses that user's own HOME and existing OV credentials.
Help/version do not initialize provider settings. No credentials or chat
state are stored in the shared release, and ordinary Client config is retained.

- [Current UI and verification](chat-layout-preview-20261103.md)
- [Implementation status](implementation-status.md)
- [Integration design](ov-integration-spec.md)

## Branch origin

`cam-teams` starts from `cam-tui` at `ef0b460aaa7aeb14afe7fd284d10563fe1f99864`. It retains the TUI and Desktop
implementation, design documents and history already present in that branch.
Existing uncommitted work remains in this checkout; it is not part of the
branch's committed baseline until explicitly committed.

## TUI design

The TUI design stays in its original locations, including current workspace
updates. These are the starting references for CAM Teams:

- [TUI layout and behavior](../cam-tui-v0.1.md)
- [Terminal tabs, history, selection and clipboard](../cam-tui-terminal-spec.md)
- [Local Client daemon and agent loops](../cam-client-daemon-spec.md)
- [Client forwarding](../cam-client-forwarding-spec.md)
- [Client and Server responsibilities](../cam-client-server-spec.md)
- [Server lifecycle](../cam-server-lifecycle-spec.md)
- [Server and TUI implementation plan](../superpowers/plans/2026-10-14-cam-server-and-tui.md)

## Desktop design snapshot

The current Desktop source is `camui-desktop-v2` at `3917219480f6e98bc18014cd1655fda13f5b1b3a`.
Its design documents are preserved verbatim under
[`reference/cam-desktop/`](reference/cam-desktop/) with their original repository
paths, separately from the TUI versions of shared specifications.

- [Desktop design index](reference/cam-desktop/docs/desktop/README.md)
- [UI and product design](reference/cam-desktop/docs/desktop-ui-spec.md)
- [Requirement registry](reference/cam-desktop/docs/desktop/requirements.md)
- [Development and architecture guide](reference/cam-desktop/docs/desktop/development-guide.md)
- [Terminal architecture](reference/cam-desktop/apps/cam-desktop/TERMINAL-ARCHITECTURE.md)
- [Terminal interactions](reference/cam-desktop/docs/desktop/terminal-tmux-interactions-spec.md)
- [Fast agent switching](reference/cam-desktop/docs/desktop/agent-fast-switch-spec.md)
- [Shared Client/Server target](reference/cam-desktop/docs/cam-client-server-spec.md)
- [Cross-interface Server contract](reference/cam-desktop/docs/hub-server-spec.md)
- [Bridge and forwarding](reference/cam-desktop/docs/desktop/bridge-protocol-v1.md)
- [Extensions](reference/cam-desktop/docs/desktop/extensions-spec.md)

The snapshot contains 39 Markdown files (697945 bytes). Source-relative
links to implementation files, images or unrelated historical documents still
refer to the source repository; those assets are not copied into this design
snapshot. The source commit remains the authority for those references.
Archived designs retain their historical/superseded status.

## Using both designs

Use these as source material for the new CAM Teams design. This branch does not
yet define a merged Teams specification, resolve differences between the two
sources, or merge newer Desktop implementation code. Preserve both sources
when deciding the eventual UI, terminal, daemon and routing behavior.

## OV integration review

- [CAM–OV boundary and TUI integration draft](ov-integration-spec.md)
- [Six-question proposal review](../../CAM-TEAMS-REVIEW.md)

The initial review is retained as history. The optional provider integration
is now implemented and available in the separate preview; the owner confirmed
the production reply test. OV failure must not interrupt CAM agents,
terminals, status or routing.
