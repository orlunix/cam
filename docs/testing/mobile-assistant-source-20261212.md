# Mobile Advisor/Assistant source integration — 2026-12-12

This change commits the independent Advisor preview and the Mobile Assistant
integration to the `cam-tui` development branch. It is not an APK/MSI release.

## Included behavior

- Global Assistant and exact management-Node/agent Assistant entries.
- Chat history, separate threads, New chat and bounded pinned context.
- Authenticated Mobile Direct and Desktop Relay transport to the selected
  Node's separately installed `adv assistant rpc`; model credentials stay there.
- Independent Advisor CLI/SDK core, pinned Pi engines/profile locks, tests,
  packaging source and architecture documentation. The optional Cron peer hook
  is inactive without an explicit private Advisor registration.
- Generated SDK bundle bytes are preserved across Git checkouts so their
  checksum-pinned engine IDs remain valid.

## Verification of the proposed commit

Tests ran from an archive of the isolated commit index, with public source
file modes extracted under umask 022. The initial umask-002 extraction produced
group-writable engine files; Advisor rejected them with `unsafe_file`, as
intended. Source permission checks were not relaxed.

- Advisor source suite, Node 24.22.0: 51 passed, 2 package-only checks skipped.
  Includes actual Pi SDKs 1.7.0, 1.6.0 and 0.73.1 against local mock model
  endpoints, conversation persistence, bounded failures, scope controls and
  optional Cron mutual recovery using the SDK from the same clean snapshot.
- Mobile view and authenticated Relay HTTP: 6 passed. Existing installed
  Desktop npm dependencies supplied the test runtime through NODE_PATH.
- Real Java Direct Hub auth/target routing: 3 cases passed using JDK 21.0.2;
  two existing deprecation-annotation warnings remain.
- Extension navigation regression: 75 passed.
- Scoped Git diff whitespace check passed. New source files were checked for
  common credential-token/private-key patterns; no matches were found.

These are source/mock-transport checks, not a production-model or phone test.
The management Node still needs a complete configured Advisor installation.
Windows 0.2.49 MSI Assistant native-mode/scrollback reconstruction and the
Mobile installed-APK end-to-end checks remain outstanding. No existing app,
Server, running business agent or shared release entry was replaced here.
