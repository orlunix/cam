# Shared cam-tui-team preview

The dedicated preview command is **cam-tui-team**. Its version remains
**0.1.8-teams.3**; this is a separate preview, not a replacement for the
default `cam-tui` 0.1.7. The older personal `cam-tui-teams` entry is retained
as a compatibility alias.

```sh
/opt/cam/shared/bin/cam-tui-team
/opt/cam/shared/bin/cam-tui-team version
```

Shared release directory:
`/opt/cam/shared/tools/cam-tui-team/v0.1.8-teams.3-e22bc467fd37/`.
The independent `current` link selects that release. Personal entry:
`~/.local/bin/cam-tui-team`.

The static Linux x86_64 TUI binary has SHA-256
`e22bc467fd37145865b09ae4e0c5b4643e1f8d08efe29166150983e65c4e6683`.
It has no ELF interpreter or required shared libraries. The release contains
the existing stable 0.1.7 daemon, forwarder and Server bundle so a user without
a separate daemon installation can launch it. Existing daemons are reused.
The optional OV provider still needs a working Node runtime and that user's
existing OV credentials; those are not included in the release.

## Per-user setup

The version-controlled launcher is
`components/cam-router/scripts/cam-tui-team`. On its first UI invocation,
it initializes only the caller's private provider configuration from the
credential-free production example:

`~/.config/cam-teams-preview/<hostname>/teams-provider.json`

Directories use mode 0700 and the configuration uses 0600. Publishing the
complete file uses a temporary file and a non-overwriting hard link so
concurrent first launches cannot truncate or replace a saved configuration.
Existing provider choices and the write journal are retained. An explicit
`--teams-dir DIR` bypasses default setup; help/version do not create settings.
The provider reads credentials from the caller's HOME. No credentials,
business data, user configuration or shared runtime state are packaged.

Default personal/shared `cam-tui`, ordinary Client configuration, Node
connections and the running daemon retain their existing installation and
identity. Close an old preview with Ctrl+Q and run the new command to load it;
publishing does not terminate existing windows or agents.

## Source and verification

The commit includes the complete approved preview UI, optional provider,
Chats implementation, private settings/journal option, launcher, focused tests,
design references and verification notes. It excludes the unrelated dirty
native-camc migration, Server/protocol/daemon changes and Desktop/Mobile changes.
The preview's existing sidebar and dialog behavior is retained.

The exact source candidate was exported from published baseline `4550099`
with this TUI overlay, rather than compiling the unrelated dirty workspace.
Cargo source timestamps were refreshed after copying to ensure the final
approved UI was actually recompiled. The versioned manifest and lockfile in
the commit describe this candidate; unrelated workspace versions are retained
as unstaged changes.

Observed results:

- **52 library + 2 CLI tests passed**, final run 9.88 seconds for the library.
- **10 real PTY workflows passed against the final static binary** in
  **102.656 seconds**, using fresh test Homes, Nodes and agents. This includes
  the named launcher through a symlink/release path containing spaces,
  first-run private setup, help/version behavior, existing-setting preservation,
  and use of the same daemon without changing ordinary Client/provider config.
- Existing cases cover bounded message layout, right-click reply, read-only
  membership, binding/deduplication, return to terminal, provider faults, unknown
  writes, independent preview settings and two-Node operations during OV outage.
- Shell syntax and Python test syntax passed. Test-owned agents and processes
  were reclaimed after teardown.

The owner's earlier `hello` from 0.1.8-teams.2 remains the production write
test, confirmed by OV Updates 11/12. No additional production message or
production Send to agent is part of this publication. The later OV request
for launcher identity variables/autonomous wake-up is a separate change.

Shared `release.json` records the source commit, binary/source checksums,
target and reused base release. `SHA256SUMS` covers the packaged files.
Private build, publication and verification metadata:
`/tmp/cam-teams-commit-j_9_tsvy/`.
