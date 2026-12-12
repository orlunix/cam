# Independent Advisor design

## Dependency direction

```text
adv (own CLI/config/prompt/skills/plugins/checkpoints/loop)
  +-- optional model harness: Pi / Claude / Codex / custom SDK
  +-- target adapter: none / optional CAMC
                          +-- CAMC SDK / local evidence
                          +-- optional CAMC Cron mutual liveness

CAMC -- optional external invocation --> adv
```

Advisor must start, stop, sleep, wake and answer queries without CAMC installed.
CAMC's ordinary operations must work with no Advisor/Node/model SDK installed.
Neither includes or version-locks the other's distribution. The CAMC adapter
is loaded only after explicit selection. No CAMC source imports appear outside
that adapter. The CAMC side retains only a fixed optional external invocation
record; it must not import Advisor. There is no new CAMC advisor-mode command
in this extraction. A later user-facing entry can delegate to the same external
program, without implementing a second loop or embedding its dependencies.

Defaults own `~/.advisor` and `/tmp/advisor-<uid>`, not `.cam`. No automatic
migration of the unpublished earlier `.cam/health-advisor` prototype occurs.
Explicit legacy config/report paths remain usable; choose `adapter: camc` and
the CAMC SDK root when opting in. Skills are co-installed with Advisor; copying
a CAMC release or installing CAMC skills cannot replace them.

The SDK worker is a separate bounded process using JSON stdin/stdout, with
explicit paths and private HOME. It receives normalized evidence and returns
validated review findings. It never owns process liveness or peer recovery.
The service can be useful with no SDK/model (deterministic-only mode).
Without a selected target adapter/collector it reports `no_targets`, rather than
pretending it inspected CAMC. Structured `collect` callbacks provide the
library integration point for other scopes; no automatic extension discovery.

## Portability boundary (current implementation)

This extraction does not make an OS-independent binary. The controller remains
Python 3.6 stdlib on Linux, and uses `fcntl`, Unix sockets/SO_PEERCRED, `/proc`
PID generations, POSIX signals and process groups. Model analysis separately
needs a compatible Node/SDK. CAMC still needs only its own supported runtime.

For a future portable Advisor, preserve these boundaries:

- Reasoning/state: structured evidence, incremental checkpoints, prompt and
  SDK harness are independent of the monitored operating system.
- Target adapters: collect evidence or perform explicitly permitted management
  through local/remote interfaces; do not put `/proc` or CAMC registry assumptions
  in the reasoning contract.
- Host backend: locking, process identity, wake IPC and child cleanup need an
  implementation per supported OS, or an explicitly chosen portable runtime.
- Packaging: ship a runtime matching the user's OS/architecture. A static Linux
  binary avoids glibc dependencies but does not become a Windows/macOS binary.

A remotely hosted SDK worker or direct HTTP API backend may reduce local runtime
requirements. Neither is implemented by this extraction. Do not promise zero
OS/runtime dependencies or production native-Claude/Codex validation from the
current Python/Node Linux tests.

## Compatibility and failure behavior

The earlier prototype was uninstalled/unreleased: there are no shipped Advisor
command aliases to preserve. Keep the old ordinary CAMC agent template intact;
it is a different feature. Missing optional integration must not affect CAMC
Cron dispatch, agent run/reboot, messaging or Server startup. No enrollment means
no external process/import. Disabling/removing Advisor cannot trigger model
fallbacks or turn into agent cleanup. Preserve daily budgets, stop intent and
unknown outcomes. Do not run legacy one-shot schedules beside the service.
