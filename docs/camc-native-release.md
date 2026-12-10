# Native camc release metadata

Native camc runs as one static Linux executable. Desktop on Windows/macOS and
Mobile on Android cannot execute that Linux file to read its version. Their
release assets therefore carry a small JSON sidecar next to the binary. The
sidecar is for packaging and synchronization; the installed CLI does not need it.

The current format is:

```json
{
  "format": 1,
  "engine": "rust",
  "version": "1.2.199",
  "target": "x86_64-unknown-linux-musl",
  "size": 14240112,
  "sha256": "d620b14a2eac2b522da6fff202afc2d61e3e848fa4cb46a69741f42d3ad82bbc"
}
```

This example describes the frozen Stage40 static migration candidate. No user paths, auth
tokens or settings enter the sidecar. The producer is
`components/cam-router/scripts/package-camc.py BINARY SIDECAR TARGET`.
It checks ELF CPU, static linkage and, on the matching build host, the actual
CLI version against the checkout. Cross builds rely on their matching source
build; a metadata check alone does not prove execution on another CPU.

Both native build scripts emit `camc-rs` and `camc-rs.json`, and include both in
`SHA256SUMS`. When activating a native release for GUI packaging, stage the same
pair as `dist/camc` and `dist/camc.json`. Desktop packages both as
`resources/camc/{camc,camc.json}`; Mobile packages them as
`assets/camc/{camc,camc.json}`. This activation is not performed by candidate
builds. The Server bundle's own manifest remains separate and already records
its CLI/SDK version and checksums; its native installer executes the CLI directly.

Clients recognize ELF by its magic, then verify metadata format, engine,
version, target, ELF machine, byte count and SHA-256. Native metadata is limited
to 64 KiB. Missing, malformed or stale metadata rejects deployment before upload.
An ELF is never parsed as Python text or executed on the client for inspection.
Legacy Python bundles retain their existing version declaration and Python probe;
they do not require a sidecar.

Sync preserves the existing newer-or-equal remote-version policy. When a native
upload is needed, the existing authenticated SSH channel runs `uname -m` and
checks the CPU before SFTP. A mismatch preserves the remote executable. Native
uploads do not probe for Python. Legacy uploads still use `command -v python3`.
Connection failures retain their connection error; they are not reported as a
missing interpreter. The SSH transport, algorithms, authentication and terminal
attach protocols are unchanged.

The metadata format recognizes x86_64, aarch64 and riscv64gc; uname aliases are
normalized. Execution has only been verified for the x86_64 candidate so far.
This format does not establish a distribution, kernel, NSS or CPU-support matrix.
The executable has no dynamic-library dependency. On systems whose accounts
come from NSS/LDAP, home and login-shell lookup can use the host's fixed-path
`getent passwd UID` when the static libc has no local entry. This optional host
utility must be configured for that account service; USER/LOGNAME alone never
provide account identity. Local passwd entries and an explicit HOME retain
their direct paths.
Existing released clients need their normal application update to gain native
artifact deployment support. Already installed native camc can still be invoked
through the existing direct executable command interface.

## Client deployment order

Update the Client before using it to deploy the native Server/CLI bundle.
The TUI and Client daemon candidate identify themselves as version `0.1.9`.
`cam-tui version --json` and `cam-clientd version --json` return:

```json
{"version":"0.1.9","protocol":1,"native_setup":1,"server_version":"0.1.7"}
```

These queries need no HOME, saved configuration, running daemon or Server, and
write no configuration. The ordinary `version`/`--version` text stays unchanged.
`native_setup: 1` identifies the installer capability, separately from the
transport protocol and bundled Server version.

Older released TUI installers invoke camc through Python and expect a Python
SDK module path. They cannot safely install or repair a native backend. Updating
the source in this checkout does not update an already released Client. Upgrade
that Client before setup/sync/update of a native Node; keep its existing Python
Server/CLI bundle until then. Desktop/Mobile likewise need the artifact-aware
application update before deploying a native executable. Ordinary agent commands
against an already installed executable keep their existing protocol.

Python-created records and pending launch requests do not need conversion. The
native candidate can take over a pending launch in the same pane, replace an old
monitor without restarting its tool, and reboot with the same agent ID and a new
launch generation. The original Python Codex session-binding helper can finish
its existing 30-second polling window after a reboot; transition tests let that
bounded helper exit while retaining the native six-second cleanup check.
