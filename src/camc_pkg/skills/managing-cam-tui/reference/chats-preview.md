# OV-mem setup and Chats preview

The ordinary `cam-tui` release handles agents, terminals and Node connections.
The separate `cam-tui-team` command provides the Chats preview. Shared command:

```sh
/opt/cam/shared/bin/cam-tui-team
```

The old `cam-tui-teams` name is a compatibility alias. The preview has separate
provider settings under `~/.config/cam-teams-preview/HOSTNAME/`; it does not
replace normal Client configuration. The wrapper initializes missing provider
settings, preserves existing files, and uses the user's own existing OV login.
Never copy credentials between users.

The provider reads the user's key (`api_key`) and base server (`url`) from
`~/.openviking/ovcli.conf`. API v1 and worker bridge overrides are `v1_url`
and `bridge_url` in `~/.ov-mem/ov-mem.json`; these have different roles.
Provider argv selects the executable and contains no credentials. See
`docs/cam-teams/provider-configuration.md` in the CAM checkout for precedence,
examples and provider reload; OV-specific parent environment variables are
not inherited automatically by the TUI's provider process.

## Default setup during a full managing-cam-tui workflow

1. Use this account's existing OV configuration and endpoints. Check presence
   and permissions without printing `api_key`. Keep custom Server settings;
   the site-specific defaults are API `http://example.com:1933` (v1 `/ov/v1`)
   and agent bridge `http://example.com:1935`.
2. If the key/provider/tool integration is missing, use the supported OV setup
   for this user. On the shared site-specific installation read
   `/opt/cam/shared/skills/ov-mem/ov-join/SKILL.md`; its idempotent
   `scripts/setup.sh` enrolls the Linux user, keeps a working key, and installs
   plugins/skills for supported tools. Set up only the requested user's own
   environments; do not join projects or publish/share sessions as a side
   effect. On systems without that setup, report the missing installation or
   enrollment path and request help while continuing Nodes/import work.
3. Configure/check the **current UI's** private settings directory:

   ```sh
   python3 SKILL_DIR/scripts/configure_ov.py --settings-dir SETTINGS_DIR
   ```

   Teams uses `~/.config/cam-teams-preview/<hostname>/`. Ordinary cam-tui uses
   its selected Client's `runtime_dir` (default `/var/tmp/cam-client-<uid>`).
   Resolve it from the selected config; do not blindly configure another host
   or a different Client. Existing argv/endpoints are retained; an explicitly
   disabled provider is reported as disabled. The helper prints a secret-free
   JSON result and exits 2 for blocked/unavailable OV. `--check-only` performs
   read-only verification. Never treat this exit as a reason to undo import
   or SSH work. No credentials are accepted on its command line.
4. After tool/plugin setup, follow OV's supported reload/resume instructions
   for each live session. Preserve conversation history and avoid a second
   writer. Ask for the required user reload when it cannot be done safely;
   keep that item pending, without blocking other sessions/Nodes.
5. Verify the session's actual OV identity and the exact CAM owner Node/agent
   binding. Use the provider's `bindings.resolve`/`bindings.bind` when needed;
   a shared name or an LSF execution hostname is not proof of ownership.
   Check the supported CAM host descriptor/delivery status before claiming
   autonomous notification delivery. Missing host support is a separate
   limitation; do not fabricate bindings or patch shared OV files.
6. Finish with separate results for configuration, account authentication,
   plugin/reload, session identity, binding and delivery. Do not send a chat
   message merely to turn an unverified item green. Broader sharing and live
   message tests require the user's requested recipients/scope.

## Settings page

**Settings / F3 → OV-mem server** shows Server URL, Key/account status and a
masked field for a replacement API key. Blank preserves the existing key.
**Test connection** checks the draft through a separate provider/private
temporary key file, without changing saved settings or interrupting the live
provider. **Save** preserves unrelated OV key-file fields and uses mode 0600.
**Advanced…** edits provider argv; Back/Esc returns with the Server/key draft.
Both dialogs keep × and Back. Key contents never enter argv, logs, provider
frames, CAM agent records or the SSH export. Provider selection keeps the
existing `{enabled, argv}` JSON schema for older previews; only nonsecret
endpoint and key-file path overrides may appear in an explicit env wrapper.

## Chat operation

Use the **Agents ▾ → Chats** dropdown (F7) in the existing sidebar. The filter
area switches to All/Unread/Notifications and chat search; the right side is
the chat room. Replies use the logged-in person's identity. Respect read-only
agent DMs. Enter sends; Shift+Enter adds a line. Inspect the quote and recipient
before sending. Reply/Done and Latest messages help navigate a long discussion.

Opening a conversation may mark it read; provider errors must not block agent
terminals. A write with unknown outcome must not be replayed automatically.
`Send to agent` is a separate explicit action requiring confirmation of its
bound target; a normal chat reply is not authorization to wake an agent.
Keep production tests within the user's approved recipients and write count.
