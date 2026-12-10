# Production OV read-only preflight

Date: 2026-11-02. CAM branch: `cam-teams`.

The OV owner reports that release 2685299 / plugin 0.2.19 is deployed on riscv.
This preflight independently verifies the production provider and native UI,
without installing CAM, replacing the owner's TUI, or sending messages.

## Provider checks

Argv matches [the production example](production-provider.example.json).
HOME was `/home/user`, using the owner's existing credential. The credential
was not printed, copied, changed or put in argv. stdout was parsed as protocol
frames, and only the following metadata was retained:

| Read | Observed result | Time |
| --- | --- | --- |
| hello | ov-provider/1; provider version 0.2.19; key present | 555 ms |
| identity.get | u:user; 102 owned OV agents | 361 ms |
| health.get | healthy | 30 ms |
| conversations.list | 10 requested rows returned | 319 ms |
| notes.list | 5 requested rows returned | 17 ms |

The provider exited and was reaped after stdin closed. No write method,
mark-read, CAM delivery, production configuration change or service restart was
performed.

## Native TUI check

Candidate: `/tmp/cam-teams-ov-target/debug/cam-tui`, from the already tested
isolated Python-SDK baseline. It is a development candidate reporting 0.1.6,
not a published replacement for the owner's installed 0.1.7.

Candidate SHA-256:
`a86d35e3e8ce6651b215e2df47f2a648c732c77f34f10bf2797de8470b702f07`.
The candidate's Teams module sources match the current checkout by SHA-256.

The actual TUI ran in a PTY with a fresh private configuration/runtime and an
isolated test daemon with **zero CAM endpoints**. Its optional provider used
the real owner's Home and production OV. This did not attach to, replace or
restart the owner's existing TUI/daemon, Node connections or agents.

Observed checks, all passed:

- Teams opened and displayed `OV ready · user` and the loaded Chats view.
- Notes loaded in the native view.
- Back to Agents returned successfully.
- TUI exited cleanly; its provider and the private daemon were stopped.
- No production message was sent. No conversation bodies or credentials were
  retained in screenshots, logs or this report.

## Installation scope still requiring a decision

The tested code is concrete and available in the current checkout and candidate
path above. The owner still uses `~/.local/bin/cam-tui` 0.1.7; that link and the
owner's saved provider configuration were not changed. A deployment should use
a separately versioned Teams preview first, preserve the existing release and
its configuration, and validate the existing daemon connection before switching
any default executable. A production test message must have an explicit test
recipient and user authorization. The forwarded OV release approval alone is
not CAM installation or message-send approval.
