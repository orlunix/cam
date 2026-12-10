# Native camc migration

The native CLI and Server SDK candidate use a shared Rust engine. The frozen
Stage40 **Linux x86_64 static candidate** passes final acceptance without runtime
Python or system glibc. All 30 public root commands dispatch natively; retired
commands stay retired. The installed Python release is unchanged.

Candidate files for review are retained in `dist/camc-rust-stage40/` in this
checkout, with the tested CLI, matching Server bundle, metadata and secret-free
result JSON. Production installation is unchanged.

As of the 2026-11-15 development integration, the published runtime remains
Python CAMC 1.2.228; this document records the older 1.2.199 native candidate.
The whole-workspace rerun stopped at two API policy comparisons against the
newer Python model catalog. Current Python/native feature parity is not
established. See the [integration status](../components/cam-router/README.md#development-integration-status-2026-11-15)
before using native candidate packaging or considering production activation.

## Final evidence — 2026-10-31

The [final acceptance report](testing/camc-rust-final-20261031.md) records the
actual static executable: **115 CLI/SDK tests in 22 suites**, 62 empty-rootfs
checks, six Server lifecycle checks, nine CPU checks, 39 distro lifecycle checks,
and four real Claude/Codex lifecycle cases. Final CentOS 7.5 runtime verification was unavailable because its LSF attachment timed out. Both tools
pass direct current-allocation and battach start/reply/stop/reboot/reply/kill.
Test agents and the disposable allocation were reclaimed.

CLI: `/tmp/camc-rust-stage40-20261031/linux/x86_64-unknown-linux-musl/camc-rs`. Version `1.2.199`; 14,240,112 bytes;
SHA-256 `d620b14a2eac2b522da6fff202afc2d61e3e848fa4cb46a69741f42d3ad82bbc`. Its bundle contains the matching tested Server and CLI.
The report includes the paired 20-sample latency results and practical limits.

The implementation separates CLI grammar/presentation (`camc`), shared agent
engines (`cam-core`) and Unix/JSON compatibility (`cam-json`). The Server SDK calls
the same core directly. No production Python subprocess fallback or tool-hook
service is required. User configuration and old registry data remain usable.

Reboot home preservation, NFS cleanup, same-host LSF allocation reuse and Unix
path regressions are closed. Build/test inputs stayed frozen through acceptance.
At that acceptance checkpoint, production activation, commit and push had not
been performed. Source integration is recorded separately above.

## Compatibility contract

`components/cam-router/scripts/export-camc-contract.py` extracts all argparse
commands, aliases, hidden flags, defaults and mutually exclusive groups from the
current Python source without importing its runtime. The checked-in JSON is a
native build input. `--check` detects drift. The native runtime does not need
Python to read this contract. Internal daemon entrypoints, pre-parser routing and
the archive shorthand are recorded separately because argparse does not own
them. Retired commands stay retired.

The migration must retain CLI exit codes, JSON formats, filesystem locations,
unknown registry fields, lifecycle/launch-ID guards, lock interoperability,
tool-home isolation, adapter policies, shell environment, color, per-agent tmux
sockets, launcher fallback ordering, remote response/timeout/deduplication, and
permissions on credentials and launch files. Credentials must never enter logs
or runtime metadata. Existing Python state must remain usable throughout the
migration; no destructive schema conversion is required.

CAMC does not need tool event hooks (user clarification, 2026-10-30). The rewrite
must not install a hook service or add tool hooks as a completion requirement.
Existing user-owned tool configuration, including a tool's own hooks.json, stays
intact through home isolation and cleanup. Shell preparation and the independent
monitor remain ordinary native lifecycle components.

## Implementation boundaries

- `cam-core`: lifecycle, atomic registry/event storage, process identity, tmux,
  adapters, launch preparation, monitor and scheduling engines. Modules receive
  explicit paths, clocks, environment and process runners when needed for tests.
- `camc`: CLI grammar, presentation and dispatch. It uses the core directly.
- `cam-server`: retains routing and transport ownership. The candidate's SDK
  worker calls the shared native core; setup/update and Client bootstrap now
  use the native installer. Calling a Python CLI from Rust is not completion.
- `cam-tui` and Desktop/Mobile protocols retain their existing interfaces.

## Parity checklist

The final candidate passes the checks below. Switching installed software remains a separate activation step.

| Area | Required behavior | Current evidence / remaining limit |
| --- | --- | --- |
| CLI contract | Commands, aliases, options and errors | All 30 public root commands dispatch natively; reference parser tests pass. Unix argument/path regressions pass in the final acceptance. |
| Registry | Unknown fields, launch guards, locks and atomic writes | Differential/concurrent-writer and legacy transition tests pass. |
| Events | JSONL filtering, tail, rotation and concurrent writers | Native event-store and scheduler mirroring tests pass. |
| Agent information | list/status/history, legacy format/hash | Native CLI, SDK, metadata and real tmux tests pass. |
| Terminal | capture/send/key/attach/logs and literal input | Actual PTY, Ctrl-C, Unicode/Unix-byte inputs, socket selection and SDK tests pass. |
| Lifecycle | run/stop/exit/kill/rm/add/prune/reboot/migrate | Automated transition tests and real Claude/Codex lifecycle checks pass; three distro lifecycle fixtures pass. |
| Launch worker | tmux first, environment, preparation and supervision | Native shell-first worker passes real tools and manual/same-pane recovery tests; no runtime Python fallback. |
| Launcher | self/battach/SSH/qsub, OS/queue checks and failure handling | Automated ordering/verification tests pass. Real current-allocation/battach pass on Stage40; earlier SSH/qsub evidence is retained. |
| Adapters | Claude/Codex/Cursor/Pi/custom and isolated homes | Embedded-policy/configuration/trust/autorun tests pass; real Claude/Codex pass. CAMC requires no tool hooks. |
| Monitor/heal | idle/running, startup, launch identity and safe cleanup | Native monitor, stale-state repair, legacy adoption and owned-process tests pass. |
| Messaging | ledger, send/reply/wait/read/show/list and deadlines | Local tmux, Server IPC, legacy transport, reply/timeout/disconnect/dedup tests pass. |
| Server operations | snapshot, management, terminal and agent operations | Matching static Server SDK tests and private production setup/update/restart checks pass. |
| Routing | local-first, multiple routes and legacy bridges | Native clients/endpoints, keeper/reconnect, mailbox and cross-node SDK tests pass. Wire v1 remains Unicode-only, as in Python. |
| API | profiles, defaults, credentials and HTTP/TLS proxy | Managed Claude/Codex fixtures, streaming/retry, CA trust and ownership cleanup tests pass; real tools used login credentials. |
| Schedules | host jobs, prompt loops, daemon, limits and ownership | Stage36 core/CLI tests pass, including Unix paths/argv, actual execution and schema compatibility. |
| Archives | create/list/info/summary/show and session binding | Python bundle interoperability, Unix metadata, delayed Codex binding and private lifecycle/removal tests pass. |
| Maintenance | init/env/skills/update/upgrade and resources | Native resource, migration, monitor/scheduler repair and private installer/rollback tests pass. |
| Delivery | static linkage, version/update compatibility and Linux | Final Stage40 static x86_64 artifacts pass ELF/checksum/bundle, CPU and tested Linux userspace checks; other architectures/kernels are unverified. |

## Verified Linux scope

The final artifact runs on tested Linux x86_64 userspaces without system Python
or glibc. Alpine, Debian and Ubuntu lifecycle tests share the host kernel;
The final CentOS 7.5 attachment probe timed out; earlier read-only evidence belongs to its earlier artifacts. Other architectures and kernel
versions are unverified. tmux, shell and selected external launchers remain
runtime tools; fixed-path getent supplies host NSS/LDAP fallback when needed.

## Historical implementation checkpoints

The following entries record the migration as it developed. Their then-current
limits and pending work are historical; the final acceptance report above is
authoritative for this frozen candidate.

## First implementation checkpoint (2026-10-29)

The workspace has 66 passing tests (40 existing Router/Server/TUI tests and 26
native camc/core tests). The native tests include 1,408 lifecycle combinations
compared with Python, 197 generated CLI parsing cases, mixed Python/Rust writers
and lock interoperability, failed-read protection, unknown large integer
preservation, concurrent event appends, process timeout handling and real private
tmux tests. Five CLI tests also pass against the actual x86_64 static candidate.
The tool subprocess tests send Unicode/multiline payloads and shell characters
as literal bytes, check plain/ANSI captures and work without Python in PATH.
Fixtures are reclaimed. No real AI tool or LSF job has been started in this phase.

The generated contract contains 63 command nodes (including the root) and 161
arguments. Parsing all commands is distinct from implementing them. Unsupported
candidate dispatch returns exit 125 explicitly, including run/reboot/launcher,
remote routing, and commands not yet migrated. Version currently identifies the
migration candidate and is not the production camc version-information format.
No installed camc, cam-server or cam-tui has been updated. No commit/push was made.

Corrupt native registry reads return an error rather than the legacy reader's
empty array; mutations always abort instead of replacing unreadable state.
Event rotation is coordinated among native writers, but legacy Python writers
must be quiescent during native inode replacement. Rotation is not wired into a
production native scheduler yet. These differences must be resolved or explicitly
covered by integration tests before switching production.

Artifacts: `/tmp/camc-rust-stage1-20261029/release/camc-rs`,
`benchmark.json` and `verification.json` in that parent directory. The static
candidate has no ELF interpreter or NEEDED libraries. Tests ran on Rocky 8.9
x86_64; other distributions and architectures remain unverified. See the
[checkpoint measurements](testing/camc-rust-stage1-20261029.md).

Next implementation order: finish list/status/history and terminal presentation,
then adapters/environment, launch worker and lifecycle/launcher/monitor; migrate
the Server backend and message/tunnel/API/scheduler/archive/maintenance engines;
finally complete the Linux matrix, real tool/LSF tests and production packaging.

## Information and terminal checkpoint (2026-10-29)

Local list/status/history now support human and JSON output; status hashes retain
the legacy Python sorted-JSON/ASCII/float representation. The hash codec is
compared with Python over Unicode, large integers, edge cases and 2,000 generated
float inputs. Live tmux activity does not revive a dead/stopped tool or persist
dynamic timestamps. List retains host/status/tag filtering, tag grouping, stable
recency order and limit semantics. Query handlers are read-only.

Local capture/send/key/logs/attach are native. Real PTY tests attach, type a
command that writes a sentinel file, and detach while retaining the tool session;
both explicit-reference and most-recent attach paths pass. Log following handles
Ctrl-C cleanly. Known foreign records cannot be used as local terminal targets;
local names containing `:` still win before remote-target fallback. Missing/stale
session diagnostics retain the heal/remove hint. Commands are separated into
information and terminal modules; presentation does not live in the core engine.

The full workspace has **80 passing tests**; all **13 native CLI integration
tests** also pass against the actual musl static candidate. A mixed Python/Rust
writer test on the workspace's **NFS** filesystem retains all 120 records and
reclaims its fixture. The new artifact is
`/tmp/camc-rust-stage2-20261029/release/camc-rs`; first-checkpoint artifacts are
preserved. See [the measurements](testing/camc-rust-stage2-20261029.md). No installed
copy was changed. No commit/push.

Full lifecycle/launch/adapter/monitor parity, messaging/routing/API/scheduling/archive,
maintenance/resources and the native Server backend remain pending. The following
launcher checkpoint adds explicit wire-version-one numeric compatibility tests;
other generic JSON Value parsing in Server/client code still needs auditing
before a production Server release.

## Local launch implementation checkpoint (2026-10-29)

All seven adapter TOML assets are embedded at build time. Optional user configs
retain recursive map merge, list replacement, appended confirmation rules and
retired-rule handling. Effective login-shell environment capture uses a native
NUL-delimited helper. Overrides use literal argv parsing and environment variable
expansion without evaluating shell substitutions. Executables are resolved
before version probes and launch; probes use that same effective environment.

Tool homes retain adapter-selected donors regardless of an inherited CODEX_HOME.
Private configurations are snapshots; reusable assets are linked. Ownership
markers and locks protect reuse and cleanup. Host-local target directories exist
before their symlinks become visible; runtime PATH aliases are pruned. Tests cover
donor preservation, wrong ownership, symlink/traversal rejection, failure cleanup,
config boolean overrides, Codex split storage and Pi's optional private home.

Local run creates the interactive tmux shell first and pastes only the native
worker invocation. Preparation, probes and the tool run in pane 0. The worker
claims a private launch request under the registry lock. Startup confirmation and
readiness classifiers match the Python implementation across 576 cases. Basic
inline supervision supports known adapters; custom tools become started once
spawned. Stop replaces pane 0 while preserving other panes; kill removes the
session; reboot replaces the session with the same agent ID and a fresh launch ID,
preserving launch options and using an empty initial prompt rather than resume.

These are candidate capabilities, not a completed replacement. Native lifecycle
operations currently accept candidate-owned records only. Legacy monitor/proxy
cleanup and Server integration must pass before removing that guard. Explicit
remote/manual/custom launcher, API/profile-default, resume, system-prompt and
auto-exit requests still fail explicitly with exit 125 before creating a session.
Default site-specific auto selection remains in place and also fails explicitly until
its native launcher is implemented; it never silently starts a local tool.
Claude/Codex local candidate tests explicitly disable default API profiles.

No production Python launcher, installed binary, or running user agent is changed.
See [the local implementation verification](testing/camc-rust-stage3-20261029.md).

Required follow-up work includes login/API environment cleanup and real-tool
verification. Unsupported runtime-home isolation requests now fail
explicitly. The independent monitor is implemented in the later checkpoint.
The current Python source does not install tool thread-pool limits or a
last-input status hold; retain the approved executable wrappers and existing
user configuration rather than inventing replacement policies. Static musl account resolution also needs
explicit LDAP/NSS tests and a host-account fallback; local passwd tests alone do
not prove account/shell parity. These remain completion requirements alongside
the launcher, other command families, protocol compatibility and Linux matrix.

## Launcher implementation checkpoint (2026-10-29)

Native run/reboot now support `auto` and literal custom launcher prefixes. Auto
verifies a hinted current LSF job against owner, RUN status, service class,
interactive mode and execution host. Otherwise it ranks/rechecks reusable jobs,
probes battach contexts first and independent SSH host shells second, then prepares
qsub. site-specific-managed targets require actual Rocky 8.9 / glibc 2.28 verification;
legacy-container attachments are excluded. Explicit local/custom requests keep their
respective policies. Auto never starts a local tool after remote failure.

Launchers resolve and version-check an absolute executable on the target before
exec. They preserve target PATH and append visible caller directories, transfer
terminal context and caller-explicit environment, apply runtime-home bootstrap
directories, and clear inherited color suppression. Private shared-workspace
scripts bridge battach's executable-only interface; their paths and contents are
excluded from persisted launcher metadata. Transport retries stop once the target
writes its generation-specific receipt, including when the tool later exits
nonzero. qsub defaults and missing-project save behavior match the existing policy.

Preparation subprocesses participate in per-launch cancellation and are killed
and reaped before unwinding. Stop/reboot serialize against the final home setup,
publication and spawn section. Queue waiting remains initializing and does not
consume the tool's post-dispatch readiness timeout. Actual transport output stays
in pane 0. A custom-launcher real-tmux test verifies these paths and cancellation
before tool start.

`cam-json` separates lossless state decoding from version-one wire number
semantics. Literal serde-reserved object keys survive state reads/mutations;
wire digests retain the original JSON library's numeric canonicalization, checked
against 275 independent reference vectors. Relayed frames retain their original
encoded bytes. Native state and event readers use the lossless codec.

The full workspace passes 112 tests. The actual musl candidate passes 19 real CLI
terminal/lifecycle tests. LSF transports in these tests are local stand-ins, not
live queue validation. Manual launcher recovery, API integration, complete
monitor/heal, the remaining command families, Server backend and Linux matrix
remain completion requirements. No installed copy changed. See
[the verification record](testing/camc-rust-stage4-20261029.md).

## Independent monitor and recovery implementation (2026-10-29)

The native worker now starts a separate `_monitor` process. Screen policy lives
in a pure model, separately from terminal I/O and process lifecycle. It retains
the current Python hash normalization, two hashes, tail-based busy/done signals,
idle thresholds, native cursor safety gates, active boot-menu rules, confirmation
cooldowns/deduplication and bounded static feedback retries. A matching boot rule
uses its own configuration for the post-confirm sleep. Feedback extensions stay
lossless, including literal serde-reserved keys. Prompt submission requires
observed acknowledgement and records whether submit or fallback succeeded.

Foreground workers latch successful startup and stop treating registry activity
states as permission to kill the tool. Explicit stop/kill still act on the pane
or session. Generation-specific exit receipts and launch-ID guarded updates keep
old workers and monitors from completing a replacement launch. The final launch
operation lock is cancellation-aware so contention cannot block the runtime's
signal handler. A crashed child monitor is reaped while the foreground tool
continues running, rather than being retained as a zombie until tool exit.

Candidate `heal`/`heal --monitor`/`heal --restart` reconcile verified local tool
processes and restart/adopt monitors. PID birth, caller UID, executable/script
positions, agent ID, owning HOME and native generation protect process cleanup.
The repair transaction revalidates its observation. Unknown transport/process
evidence leaves the state alone; a retained shell does not revive a dead agent.
Auto-exit requires both enable switches and an unattached, idle terminal.

This is not full heal parity: legacy adoption/proxy cleanup, embedded resources,
scheduler maintenance and additional heal modes remain pending, along with the
other command families, native Server backend, live tools/LSF and Linux matrix.
The installed Python implementation remains unchanged.

The checkpoint passed 120 workspace tests, all 22 CLI integration tests against
the actual musl binary, and five basic CLI checks in an empty rootfs without
Python/libc/system libraries. It still has only Rocky 8.9 x86_64/current-kernel
verification; other distributions, architectures and real tools remain pending.
See [the independent-monitor verification](testing/camc-rust-stage5-20261029.md).

## API policy and preparation checkpoint (2026-10-30)

Native API modules now implement profile seed/refresh/migration, ordered aliases,
per-tool defaults, credential precedence, native endpoint selection, cost-map
normalization, reasoning policy and Codex model-catalog preparation. A generated
policy asset shares the current Python declarations without requiring Python at
runtime. `scripts/export-api-policy.py --check` catches source-policy drift.
Token values have a redacted debug representation and remain separate from
serializable profile/runtime metadata. The tests use dummy credentials only.

`api list` and `api default set/clear/show` retain reference human/JSON behavior.
Private atomic configuration writes take the sidecar lock before reading, so
concurrent refreshes cannot overwrite another writer's default change. Unknown
fields and large integers survive refresh; corrupt configuration aborts writes.
Profile alias collisions and Codex reasoning menus preserve Python insertion
order without changing wire-version-one JSON digests.

Claude API environment preparation and Codex provider/catalog configuration are
native library capabilities. Codex writes require the matching owned runtime
home and reject symlinked output paths, preserving the shared donor. These paths
are tested against the current Python source; they are not wired into live API
launches until the network/proxy layer is complete.

Ordinary login launches no longer require `--no-default-api`. A configured default
API is recorded and then fails explicitly at the pending proxy boundary inside
the retained tmux shell. It never silently becomes a login launch. Reboot retains
the original login/API choice even when global defaults subsequently change.
Explicit API launches and `api check` remain unsupported candidate operations.

The workspace passed **130 tests**. The actual x86_64 musl binary passed **24 CLI
integration tests** and **9 empty-rootfs checks**, including API list/default
read/write without Python, glibc or a shell. This remains current-kernel Rocky
8.9 x86_64 evidence. Full API, remaining command families, the native Server
backend, live tools/LSF and the Linux distribution/architecture matrix are still
required before production replacement. No install, commit or push was made.
See [the API checkpoint](testing/camc-rust-stage6-20261030.md).

A fresh 30-sample same-host benchmark of this candidate measured median
Python-to-Rust times of 397.0 to 5.5 ms for list JSON, 393.4 to 5.7 ms for status
JSON, 93.1 to 5.0 ms for plain capture, and 1097.6 to 284.1 ms for shell-first run
return. Run uses a disposable stand-in; it does not measure live tool readiness,
SSH or queue latency. Shared-host scheduling noise and the one-agent fixture
limit extrapolation. Raw samples and P95 values are retained with the checkpoint.

## Native API transport checkpoint (2026-10-30)

`api check` now fetches the authenticated model catalog and public cost map,
updates enabled flags/metadata and retains source human/JSON behavior. Missing
credentials, denied catalogs, disabled catalog synchronization and cost-map
fallbacks are tested against Python. Network I/O happens outside the settings
lock; the later transaction reloads current state and retains concurrent native
default changes. It rejects a provider configuration that changed in flight.

The native `_api_proxy` is loopback-only and supports native Messages, Responses
and Chat Completions without protocol conversion. It forwards streaming chunks,
retains a bounded response tail, expands cached tool-call continuations, applies
reasoning policy, retries only configured transient failures and retains rejected
400 bodies. Connection errors have bounded retries. Request/response framing and
compression headers preserve body bytes. Debug logs contain counters and shapes,
not credentials, prompts or query strings; the runtime debug toggle is retained.

HTTPS uses Rust TLS with system CA bundles and OpenSSL-style hashed certificate
directories, including SSL_CERT_FILE/SSL_CERT_DIR. No OpenSSL shared library is
linked. Host tests verify valid private trust, missing trust and hostname
rejection against Python controls. A proxy ignores ambient HTTP proxies and
redirects, matching http.client; catalog fetching retains normal proxy/redirect
handling. Per-read timeouts do not impose a total 90-second streaming lifetime.

Transport tests verify the source's ordering distinction: a check retains the
order it read for output/alias precedence, while settings saves sort keys.
Repeated save/read cycles are compared with Python, including alias collisions
and reasoning-menu order, without changing global JSON/wire serialization.
The complete workspace passed 137 tests
across 36 suites; final static-artifact results are recorded in
[the transport checkpoint](testing/camc-rust-stage7-20261030.md).

The final musl artifact passed all 27 CLI integration tests, ten basic empty-rootfs
checks and three transport suites with real HTTP/HTTPS inside a minimal rootfs.
The latter contains the candidate, a private fixture HOME/CA files and localhost
configuration, with no Python, shell, OpenSSL or shared libraries. All test
processes were reclaimed. This remains current-kernel x86_64 verification.

At that transport checkpoint the proxy was not connected to managed run/reboot and lifecycle ownership.
Explicit API runs remain blocked, and default API launches still stop at that
boundary rather than silently becoming login launches. Real provider/AI/LSF,
remaining feature families, Server backend, legacy cleanup and the Linux matrix
remain completion gates. No installed copy was changed. No commit or push.

## Managed API lifecycle checkpoint (2026-10-30)

Candidate run/reboot now select explicit or per-tool default API profiles inside
the existing tmux pane, resolve credentials before caller tool-env overrides,
start the native loopback proxy and prepare the tool with that resolved plan.
Claude retains its API environment and private API settings home. Codex receives
its provider/catalog in the owned per-agent overlay; shared donor configuration
and authentication remain intact. A reboot keeps the original API/login choice,
starts a fresh launch generation and does not persist a one-shot CLI token.

For API profiles, auto first verifies the current allocation and its environment.
Only local or verified current-allocation execution can use the local proxy.
Unverified auto and custom remote requests fail before battach/SSH/qsub work.
The ordinary non-API auto fallback remains unchanged. Focused LSF stand-ins cover
valid current ownership, PEND, foreign owner/host, non-autorun, batch mode, legacy
container and missing evidence; no real allocation is queried or submitted.

Proxy ownership requires process birth, UID, command slots, HOME and launch
generation. Stop/kill, tool exit and failed/cancelled preparation reclaim owned
proxies. Unexpected proxy exit is reaped while the tool remains alive. Managed
proxies also observe explicit revocation, registry removal and generation change;
an unreadable registry or stale dead status alone cannot revoke them. A readiness
publication race exposed by the new integration test is fixed: a dead record
written after monitor readiness but before the worker observes it cannot kill the
healthy tool. Heal repairs that record using verified process evidence.
Auto-exit and worker finalization also share the lifecycle operation lock, so
automatic teardown publishes stopped before a competing SIGHUP result.

The new API integration fixtures use real tmux, native workers/proxies and
loopback HTTP with synthetic credentials. Claude/Codex executables are explicit
test stand-ins. Real AI/provider/LSF validation, legacy adoption, remaining
command families, native Server backend and the Linux matrix remain required.
The full workspace passed **146 tests across 38 suites**. The actual x86_64
musl candidate passed **32 CLI integration tests**, **10 basic empty-rootfs
checks** and **3 API transport suites in a minimal rootfs**. All disposable test
processes were reclaimed. No installed copy was changed. No commit or push was made.
Final artifact and test evidence are recorded in
[the managed API checkpoint](testing/camc-rust-stage8-20261030.md).

## Manual launcher and same-pane restore checkpoint (2026-10-30)

Candidate `run`/`reboot --tool-launcher manual` create the tmux shell first,
retain a private launch request and show read-only launcher inspection in pane 0.
They do not start a worker, monitor, tool or transport until selected. Heal keeps
this intentional wait even when its timestamp is old. Inspection queries verified
LSF metadata and project resolution, but never probes tools/transports, saves a
project or submits work.

Bare `camc-rs launcher` inside pane 0, or `launcher --agent ID` outside it,
starts the saved tool through self -> battach -> SSH -> qsub. It requires a
verified empty shell and serializes against other lifecycle operations. A first
manual launch retains its request and prompt; recovery from failed/stopped starts
a fresh conversation and generation with saved settings, the same agent ID/pane,
and other panes retained. Failed command paste/Enter returns the unclaimed request
to manual wait so retry cannot duplicate a launch or concatenate stale input.
Active/busy panes, stale generations, unsafe request files and foreign-host
records reject without starting a tool. Missing replay environment values reject
before reboot destroys a live pane; explicit overrides can supply those values.

The CLI also now retains argparse's handling of quoted, hyphen-leading option
values and negative numeric values. Differential coverage contains 213 cases.
This is a compatibility fix, not permission to silently accept misspelled flags
or swallow a real option after another option's missing value.

The integration fixtures use real tmux and native workers/proxies with private
HOME/user/mount namespaces. Production tmux sockets are hidden; fixed LSF/SSH
executables and OS checks are bound to stand-ins only within those namespaces.
Claude/Codex are deterministic stand-ins. This proves native control and fallback
wiring, not real LSF/container/AI behavior. Legacy agents may be inspected, but
native legacy launcher adoption remains blocked until ownership and cleanup
transition support is complete. The installed Python implementation remains in
use. See [the launcher checkpoint](testing/camc-rust-stage9-20261030.md) for final
verification results and remaining gates.

The final workspace passed **155 tests across 39 suites**, including 213 parser
differential cases. The actual x86_64 static artifact passed **40 CLI integration
tests**, **10 basic empty-rootfs checks** and **3 API transport suites in a
minimal rootfs**. All disposable fixture processes were reclaimed. No installed
copy was changed; no commit or push was made.

## System prompts and lifecycle management checkpoint (2026-10-30)

Native `run --system-prompt` / `--system-file` now write per-agent blocks in
CLAUDE.md or AGENTS.md before tool exec. File input takes precedence, including
an empty file. Relative paths use the prepared workspace; home expansion supports
the current or a named local account. Existing content and other agent blocks,
symlinks, hardlinks, inodes and permissions are preserved. Native writers share
a cancellable sidecar lock. Literal replacement text is never regex code.

Reboot and same-pane restore retain saved instructions and re-inject them after
a workspace file is wiped, without needing the original input file. A failed
input-file request stays requested during retry; it cannot become an instruction-
free launch. Unknown tool mappings and write failures retain the reference
warning behavior. Status already displays the saved instruction summary. The
native block-removal helper is tested; native `rm` integration is still pending.
Legacy Python prompt writers do not participate in the native sidecar lock.

Native `exit` shares stop/kill's generation-guarded transition and cleanup. It
interrupts activity, sends the adapter's exit command (Pi uses `/quit`), verifies
process exit and retains the tmux session and other panes. An unresponsive or
unknown process falls back to resetting only pane 0. API proxies and monitors
are reclaimed. Pending startup exits through the normal stop path. Stored tool
PIDs authorize no host-wide signals; UID, birth, worker identity, HOME and direct
parent evidence bind exit verification to the native tool/transport child.

Lifecycle intents have an owner identity, generation and bounded expiry. The
monitor pauses automation while a verified intent is active and clears abandoned
intents. Worker finalization shares the operation lock and preserves the user's
stopped result. This prevents an interrupted CLI leaving permanent suppression.

Native `update` atomically changes name (including empty), auto-confirm and tags.
It retains launcher auto-confirm restrictions, flat legacy task conversion,
unrecognized record fields and tag order/duplicate-removal semantics. It never
signals or restarts a tool. Other legacy lifecycle operations remain guarded.

The final workspace passed **168 tests across 42 suites**. The actual x86_64
musl artifact passed **45 CLI integration tests**, **13 empty-rootfs checks**
and **3 API transport suites in a minimal rootfs**. All disposable fixture
processes were reclaimed. Final artifact/results and remaining gates are in the
[lifecycle checkpoint](testing/camc-rust-stage10-20261030.md). Production Python
camc remains installed; the native candidate is not a completed rewrite.

## Archives, session binding and removal checkpoint (2026-10-30)

Native archive creation and list/info/summary/show use Rust gzip/tar/SHA256.
Python and Rust consume each other's `camc-archive/1` bundles. Claude transcript
turns, tool results, subagents and conversation presentation are compared with
the reference implementation. Publication never overwrites an existing archive.

Codex launch binding uses the live pane descendant's open rollout descriptor,
with workspace, session ID, timestamp, isolated home and generation checks.
Delayed creation is retried for 30 seconds; ambiguity stays unavailable. Reboot
clears previous bindings. Native `rm [--archive]` reuses kill ownership guards,
strips only its instruction block, reclaims resources and removes the guarded
record. Legacy process deletion remains blocked until native adoption is ready.

See the [archive checkpoint](testing/camc-rust-stage11-20261030.md) for validation
and remaining gates. The installed Python implementation is unchanged.

The final workspace passed **184 tests across 46 suites**. The actual x86_64
musl artifact passed **16 focused CLI tests**, **20 empty-rootfs checks** and
**3 API transport suites in a minimal rootfs**. Disposable fixture processes
were reclaimed. These remain current-kernel Rocky 8.9 x86_64 results; real tools,
LSF and other distributions/architectures are still required before replacement.

## Adoption, prune and legacy lifecycle checkpoint (2026-10-30)

Native `add` adopts and re-adopts an existing session with the same agent ID,
preserving task/extension data and discovering its session ID. Native callers
serialize duplicate adoption. Existing matching monitors are retained and a
missing monitor is started natively. Local legacy lifecycle cleanup verifies
monitor/proxy command slots, owner, UID, process birth and HOME. PID hints alone
never authorize a signal. Re-adoption clears a stale exit receipt only when the
same live-tool evidence used by heal disproves it; unrelated paths and symlink
reads cannot become exit evidence or deletion targets.

`migrate` shares reboot's fresh-session path for all four tools and legacy records.
It preserves launch settings, validates replay before destroying the old session
and retains configured/other defaults when old records lack a saved selection. Missing
custom prefixes and malformed saved environment data fail before destruction.
`prune` defaults to no deletion. Explicit orphan cleanup keeps retained shells,
alive/foreign/unknown records, and rechecks generations and registry publication
before deleting records or files. Kernel socket bindings protect the interval
between bind and listen. A successful kill command must also result in the old
session disappearing before runtime resources are removed.

Final verification passed **189 workspace tests across 47 suites**, **22 CLI
tests on the actual musl artifact**, **23 empty-rootfs checks** and **3 minimal-
rootfs API transport suites**. Disposable fixtures were reclaimed. Python
references and dependency versions are unchanged; no install, commit or push.
See [the adoption checkpoint](testing/camc-rust-stage12-20261030.md) for the artifact,
reproduction commands and remaining full-rewrite gates.

## Legacy launch request checkpoint (2026-10-30)

Native same-pane restore now accepts private legacy Python manual requests and
local legacy failed/stopped records. It retains pending launch options and the
first prompt, converts ownership under the registry lock and rechecks request
bytes before the native worker claims them. Old Python workers reject the new
request format. Failed dispatch restores the original pending bytes and only
the metadata changed by this launcher, preserving concurrent extension updates.

The final workspace passed **195 tests across 47 suites**, with **20 focused
tests**, **32 CLI tests on the actual static artifact**, **23 empty-rootfs
checks** and **three minimal-rootfs HTTP/TLS suites**. Five actual source-reader/
claim scenarios and contract drift checks passed. Inputs and dependencies are
unchanged outside the scoped diff; disposable fixtures are reclaimed.

CAMC tool hooks are excluded by user instruction. Existing user-owned tool
configuration remains intact. Run resume/remote options, full maintenance/heal,
messaging/routing, scheduling, native Server backend, real tools/provider/LSF
and the Linux matrix remain full-rewrite requirements. No install, commit or
push. See [the legacy-request verification](testing/camc-rust-stage13-20261030.md).

## Run resume and manual preparation retry checkpoint (2026-10-30)

Native `run --resume SESSION_ID` now retains the Python Claude-only policy,
passes the selector instead of a new session ID, and records the matching
session. Old flat/native request formats remain readable. Reboot and recovery
after a started/failed tool use a new conversation. A private advisory lease
coordinates native writers from preparation through tool exit; visible source
processes and installed package wrappers are checked without signalling them.

Selected manual preparation failures before a spawn attempt preserve the
original request and return to manual wait. This retains resume, prompt,
system-file and API input instead of silently turning the retry into a new
conversation. Generation/worker identity and lifecycle locks protect stop and
replacement. Execution failures remain failed. Effective auto transport is
separate from the saved manual selection, retaining manual reboot behavior.

The final full workspace passed **202 tests across 48 suites**. The actual
static binary passed **38 affected/targeted CLI cases**, **23 empty-rootfs
checks** and **three minimal-rootfs HTTP/TLS suites**. All 128 native inputs
match their manifest, 108 Python reference files and dependency versions are
unchanged, and disposable test processes are reclaimed. Tools/LSF are stand-ins;
live validation and the Linux matrix remain outstanding. No install/commit/push.
See [the resume verification](testing/camc-rust-stage14-20261030.md).

Remote-node run, remaining heal/maintenance/resources, messaging/routing,
scheduling and native Server backend still require migration. CAMC hooks remain
excluded. The complete rewrite goal is active.

## Maintenance resources checkpoint (2026-10-30)

Native init/env/skills and Source version/tool inventory are implemented. The
seven adapter/boot templates and 13 skill resource files ship inside the binary.
Init preserves user edits without explicit force and omits retired context/machine
setup. Missing project skills install during launch; normal heal force-refreshes
local accessible workspaces. Installer contention yields before the agent
operation lock, and failed installs do not prevent tool startup.

Launch and heal --tmux share the exact Source v3 private template. Reloading
preserves other panes and the user's tmux config. Terminal resolution also honors
recorded custom sockets, fixing adopted sessions outside standard directories.
Env diagnostics are read-only, use the account login environment, and retain
inherited-env fallback even when /proc is absent.

The base workspace passed **212 tests**, including the **23 focused resource,
maintenance and terminal tests**; its musl candidate passed **28 CLI cases**.
A final env-only path-lookup fix then passed its targeted static regression and
**27 empty-rootfs checks**. Evidence distinguishes the pre-fix and final inputs.
The final candidate is `/tmp/camc-rust-stage15-20261030/release-final/camc-rs`.
See [the maintenance verification](testing/camc-rust-stage15-20261030.md).
No production installation, commit or push changed.

Legacy agent migration, upgrade/full scheduler maintenance, messaging/routing,
remote-node launch, native Server backend, real tools/LSF and the Linux matrix
remain incomplete. The full rewrite goal stays active; CAMC hooks stay excluded.

## Legacy maintenance checkpoint (2026-10-30)

Native `heal --agents` now backs up exact registry bytes, converts verified local
legacy records and renames existing sessions without restarting tools or
monitors. Unknown fields, runtime launch/storage state and flat reboot policies
survive conversion. Active preparation and foreign/remote targets are skipped.
Socket aliases retain private/custom routes; failed publication and alias races
have actual rollback coverage.

Detached tmux 2.7 can rename successfully and still exit 1 with `no current
client`. The native engine resolves exact names to session IDs and verifies the
ID/name postcondition instead of relying on exit status alone. This behavior was
reproduced independently and exercised through the real candidate.

`upgrade` and `heal --upgrade` now replace owned local monitors, fill only missing
adapter templates, name unnamed agents and refresh local skills without restarting
tools. PID birth, UID/HOME and command evidence exclude unrelated processes.
Normal heal accepts legacy session aliases and skips records lacking sessions.
Adoption stops creating retired context config files; existing metadata remains.
Scheduler repair is still explicitly pending in the candidate.

The current scope passed **87 host tests**, **13 actual static CLI cases** and
**29 empty-rootfs cases**. Source/reference manifests and a scoped patch are saved
under `/tmp/camc-rust-stage16-20261030/`. No installed copy, commit or push changed.
See [the maintenance evidence](testing/camc-rust-stage16-20261030.md).

Messaging/routing, remote-node run, schedules/scheduler repair, native Server
backend, real tools/providers/LSF, Linux/kernel/NSS/architecture validation and
production packaging still require work. The complete goal remains active.

## Messages and Server IPC checkpoint (2026-10-30)

Local `msg send/reply/wait/read/list/show` now use native durable ledger, mailbox,
terminal submission and reply observation modules. The current local CAM Server
Unix-socket protocol is wired into the dispatcher for the supported agent
operations, including remote-node run requests and node-scoped message threads.
Explicit remote targets resolve through Server; unqualified local targets retain
local precedence. Correlation, stdout/stderr/exit codes and fixed deadlines are
checked, and a submitted request is never retried through another transport.

Equal display names no longer override stable IDs when selecting a reply's other
party. Damaged saved contexts fail before publication; remote list remains
unsupported. Remote run leaves an unspecified launcher for the target Node to
default, while preserving explicit launcher choices.

The host regression passed **115 tests across 13 suites**. Its x86_64 musl
candidate passed **18 actual static CLI tests** and **36 empty-rootfs cases**.
Input manifests, cleanup and patch validation are recorded in
[the stage17 evidence](testing/camc-rust-stage17-20261030.md).
No production executable, tool hook, commit or push changed.

Legacy tunnel/fleet routing, schedules/scheduler maintenance, native Server
execution, live tool/provider/LSF checks and the Linux/kernel/NSS/architecture
matrix remain incomplete. The full rewrite goal stays active.

## Scheduling checkpoint (2026-10-30)

Host `cron add/list/rm/tick/run`, prompt loops and the node-local native scheduler
are implemented. Existing JSON schemas, failure/expiry policy, opaque commands,
logs/archives, local-host/idle-owner gates and Python loop locking are retained.
Heal repairs missing schedulers; upgrade safely replaces verified owned ones.
The real CLI tests also fixed the parser's incorrect required remainder argument.

The frozen host regression passed **35 tests across five suites**, including
actual native daemon/worker lifecycle and private tmux prompt delivery. Its musl
candidate passed **14 actual static CLI tests** and **46 empty-rootfs cases**.
Source/reference hashes, dependency lock and cleanup evidence are tracked in
[the scheduling checkpoint](testing/camc-rust-stage18-20261030.md).
No framework hooks or production installation changed.

Legacy tunnel/fleet transports, native Server execution, live tool/provider/LSF
checks, existing-worker transition and the Linux/kernel/NSS/architecture/release
matrix still require work. The full rewrite goal remains active.

## Legacy remote client checkpoint (2026-10-30)

Machine tunnel/fleet clients, raw argv routing, coverage/priority selection,
mailbox publication and flush/inbox/drain are native. Configured current Server
IPC retains precedence; known local colon names retain local terminal behavior.
File/stdin inputs become literal remote text. Failed connections may fall back;
uncertain delivery after writing never automatically retries. Native flush
claims requests before transmission and retains interrupted claims for explicit
reconciliation.

The frozen regression passed **38 tests across six suites**. The static musl
candidate passed **23 actual static CLI tests** and **54 empty-rootfs cases**.
See [the legacy client evidence](testing/camc-rust-stage19-20261030.md).
No production executable, user agent, framework hook, commit or push changed.

Native `tunnel serve/up/down/_tunnel_keep` lifecycle is still pending, followed
by the native Server execution backend and the live/transition/Linux release
gates. The client checkpoint does not complete those families or the full goal.

## Native tunnel runtime checkpoint (2026-10-30)

The native endpoint, concurrent `serve --ensure`, `tunnel up/down`, and SSH
keeper are implemented. Node-local leases and PID/HOME/birth/entrypoint evidence
separate runtime authority from shared HOME cards. Authentication, local-only
execution, request-ID journals, forward health/reconnect, safe orphan cleanup
and remote native bootstrap retain the legacy protocol without requiring a
remote Python interpreter. Wrong architecture and truncated sync preserve the
remote destination. The parser now accepts empty `*` positional lists and
rehydrates legacy global JSON flags before endpoint execution.

Frozen verification passed **50 host tests across eight suites**, **29 actual
static CLI tests**, and **60 empty-rootfs cases**. See
[the tunnel runtime evidence](testing/camc-rust-stage20-20261030.md).
No production endpoint, tool hook, user agent, install, commit or push changed.

The native Server SDK backend, remaining explicit fallback/legacy guard audit,
live OpenSSH/tools/providers/LSF, historical-worker transition, and Linux/NSS/
kernel/architecture/install/update matrix still require work. The complete
rewrite goal remains active.

## Native Server SDK checkpoint (2026-10-30)

Server business execution now uses a native framed worker and the same core as
camc. Existing configuration/protocol/metadata projections remain compatible;
optional backend executable injection supports embedding and private fault
tests. Shared lifecycle child entrypoints eliminate embedding-argv mistakes and
duplicate CLI branches. Launcher/archive/status output retains the shared
presentation instead of a shortened SDK-only version.

The broad host regression passed **75 tests across eleven suites**. Final musl
artifacts additionally passed **eight worker checks**, **five SDK e2e cases**,
**62 empty CLI-rootfs cases** and **two empty Server-rootfs requests**. The final
SDK test checks an empty optional agent name through the actual static backend.
Tests also exposed and fixed a worker shutdown hang, a tmux shutdown-connection
race and message-thread/metadata fallback differences. No installed binary,
real provider/tool/LSF allocation, hook, commit or push changed. See
[the implementation and artifact evidence](testing/camc-rust-stage21-20261030.md).

The production Server setup/update path still calls its Python installer.
Historical-worker/renamed-helper auditing, actual tool/provider/OpenSSH/LSF
checks, Linux/NSS/path/kernel/architecture coverage and install/update/performance
gates remain. The full Rust rewrite has not been marked complete.

## Native Server deployment checkpoint (2026-10-30)

The 0.1.7 candidate implements setup/update and Client local deployment in Rust.
SSH uses a POSIX bootstrap and the same native installer. Release bundles carry
static Server and camc rather than a Python SDK. Independent version policy,
owner checks, private files, original-byte config backups and rollback remain;
same-version Python CLI migration is explicit in the manifest. No framework
hooks or automatic update jobs are installed.

The installation regression passed **18 cases**, including real loopback SSH,
csh login, independent upgrades, agent survival and rollback. **41 Server/Client
library tests** (including three installer tests) and **three version/cache
reference cases** also passed. Parallel
tests initially shared a production Client lock; the fixture now uses its
existing isolated Client entry. The actual static Server additionally passed
**six lifecycle checks** with private HOME, machine locks and `/tmp`, normal
`/proc`, and no tools in the child PATH. The container rejects proc mounts, so
an empty-rootfs setup pass is not claimed. See [the deployment evidence and remaining
gates](testing/camc-rust-stage22-20261030.md). The candidate is not installed,
and the complete Rust rewrite remains active.

## Native GUI artifact compatibility checkpoint (2026-10-30)

Actual Desktop/Mobile callers assumed a Python version declaration and a remote
Python interpreter. Native release sidecars now provide validated version/CPU/
size/hash metadata; native upload uses CPU preflight, while legacy Python upload
retains its existing policy. Native builders, Desktop resources and Mobile asset
staging carry the descriptor. Ordinary runtime CLI invocation remains unchanged.

Four producer tests, six private Desktop sync scenarios, 189 existing Desktop
checks, Mobile metadata/policy tests and three real Mobile Hub version cases
passed. A cached native candidate build generated the pair in 2.09s without
changing CLI bytes. No MSI/APK or production install was made. The old released
TUI bootstrap, historical workers and live/platform acceptance still need work.
See [Stage23 evidence](testing/camc-rust-stage23-20261030.md) and the
[release metadata contract](camc-native-release.md).

## Transition and real-tool checkpoint (2026-10-30)

Actual Python-created pending launches and running monitors can be handed to
native camc without replacing their panes or interrupting the tool. Reboot keeps
the agent ID and creates a fresh generation. Real Claude/Codex SSH tests exposed
and fixed a worker/monitor startup-phase race and Claude's hidden regular-screen
cursor policy. Both real tools then passed replies, stop, reboot and kill with
private state and cleanup. TUI/Client 0.1.9 identifies native setup capability;
old Clients must be updated before deploying native bundles.

The focused tests and warm latency measurements are recorded in
[Stage24 evidence](testing/camc-rust-stage24-20261030.md). Standalone static build
and final artifact results are tracked with that checkpoint. Newly verified
non-UTF-8 argv/environment panics remain a compatibility defect. The rewrite
still requires those fixes, Linux/NSS/path/architecture coverage, real remaining
LSF paths and final release acceptance. It has not replaced the installed camc.
