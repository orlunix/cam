# CAM TUI Team: OV connection configuration

CAM TUI Team starts OV's provider as a separate process and exchanges
`ov-provider/1` JSON Lines. The provider reads the current user's OV key and
calls OV API v1. CAM Server/Client forwarding credentials are separate.
The ordinary CAM TUI works without enabling OV.

## Provider command

**Settings / F3 → OV-mem server** is the normal configuration page. It shows
Server URL, masked replacement-key input, saved-key status and the authenticated
account after **Test connection**. Blank key input keeps the existing key.
Test uses an isolated provider and a private temporary credential file; it
does not save the draft or interrupt the live provider. Save preserves unrelated
OV credential fields and writes the user's key file with mode 0600. Advanced…
contains provider argv; Back/Esc returns with the draft, and × remains available.

The `cam-tui-team` wrapper uses:

```text
~/.config/cam-teams-preview/<hostname>/teams-provider.json
```

It creates a missing file from the release's credential-free example and
preserves existing configuration. `--teams-dir /absolute/path` selects a
different private directory. Provider configuration can also be edited from
the TUI's Chats settings. The normal production command is:

```json
{
  "enabled": true,
  "argv": [
    "/opt/cam/shared/tools/node/latest/bin/node",
    "/opt/cam/shared/tools/openviking/marketplace/ov-mem/bin/ov.mjs",
    "provider",
    "--stdio"
  ]
}
```

This file selects the executable and never contains the OV key. After saving
from the settings page, argv may use an explicit `/usr/bin/env` wrapper with
`OV_V1_URL` and `OPENVIKING_CLI_CONFIG_FILE`; these are an endpoint and file path,
not credentials. This keeps the original two-field provider JSON schema usable
by older previews. Existing custom argv is retained in Advanced settings.

## User key and base Server URL

OV reads JSON from `~/.openviking/ovcli.conf`:

```json
{
  "url": "http://example.com:1933",
  "api_key": "<this user's own OV API key>"
}
```

Use the user's existing OV enrollment (`ov-join`) rather than copying another
user's key. Merge changes into existing files instead of replacing unrelated
settings. Keep the key file private (0600), and never put the key in provider
argv, CAM Node configuration, SSH exports or diagnostic output.

The provider appends `/ov/v1` to this base URL. An explicit API v1 URL can be
configured in `~/.ov-mem/ov-mem.json`:

```json
{
  "v1_url": "http://example.com:1933/ov/v1",
  "bridge_url": "http://example.com:1935"
}
```

`v1_url` is the TUI provider's API endpoint. `bridge_url` is used by the OV
agent worker for registration, messages and heartbeat; it is not the TUI
provider endpoint. These are optional overrides, not two key files.

## Precedence and reload

- Key file: `OPENVIKING_CLI_CONFIG_FILE`, otherwise
  `$HOME/.openviking/ovcli.conf`.
- API v1 URL: `OV_V1_URL`, then `v1_url` in `ov-mem.json`, then
  `<ovcli.conf url>/ov/v1` (base fallback `http://example.com:1933`).
- Worker bridge: `OV_MEM_BRIDGE_URL`, then `bridge_url` in `ov-mem.json`,
  then `bridge_url` in `ovcli.conf`, then `http://example.com:1935`.
- `TEAM_MEM_HOME` changes the OV settings/runtime directory; it does not
  move the key file.

The TUI deliberately clears the provider's inherited environment and passes
only HOME/PATH and ordinary user/locale/temp/config variables. Exporting the
OV-specific overrides in the parent terminal therefore does not automatically
pass them to this provider. Prefer the configuration files above. An explicit
`/usr/bin/env` argv wrapper can pass nonsecret endpoint/config-path overrides
when needed; do not pass API keys in argv.

The provider loads its key and endpoint when it starts. After changing those
files, restart/reload the provider by reopening the preview (or applying its
provider settings). No agent, CAM Server or shared Client daemon restart is
required. Successful TUI login does not itself register/import every CAM
agent into OV or publish private agents.
