# Advisor 0.2 independent runtime

The target architecture is specified in [Advisor unified spec](../../docs/advisor-spec.md)
(2026-12-01): one shared core, optional per-user/per-management-Node service,
CAMC as the agent-operation interface, shared-source but isolated skills, and
Desktop/Mobile/TUI views with a future voice input/output layer. Those client,
chat and action interfaces are planned, not delivered by this preview. This
document describes the current Node runtime implementation. The target role
is the user's CAM agent-management and interaction expert: shared-source CAM
skills, lightweight working-agent context, discovery of unfamiliar targets,
and verified startup, delivery, recovery and orchestration. Lightweight TODO
memory and progress-bar skills also summarize and reconcile work across Nodes.
The operator, preference-memory and task-ledger workflows in spec sections
3.4–3.7 are not implemented by the read-only collector.

```text
bin/adv -> packaged runtime/node -> CLI / event loop
  +-- timer + private wake socket + deterministic liveness
  +-- bounded cycle process (collector, incremental state, prompt/plugins)
        +-- immutable Pi engine child (JSONL configure/send/delta/done)
  +-- optional CAMC adapter / Cron lifecycle bridge
```

Advisor is a separate project: no CAMC import, Server, Electron, TUI or system
Python/Node is required by the default Node runtime. It takes the Desktop
assistant's headless Agent SDK and stdio/bundling approach; Desktop itself is
unchanged. SDK engines use Pi Agent Core/AI; health reviews are episodic, so
incremental state belongs to Advisor and is independent of Pi chat-session or
compaction formats. Do not import Desktop's Hub, shell tools, credential store,
UI or hardcoded model limits. Native Claude/Codex and the older Python controller
remain separate prototypes, not shipped Node features.

Each upstream Pi release gets an exact profile, lockfile, explicit module-layout
adapter and immutable bundle/manifest (version + source hash + Node requirement).
Only Node builtins may remain external. Newer SDK Node requirements are checked
at build, packaging and use; changing a version string alone is insufficient.
A tested catalog selects the release default. Runtime never downloads npm
packages. CI/package tests exercise actual new/old SDK behavior, not mocks of
Pi itself: three API protocols, single-request policy, failures, lifecycle and
state preservation. Providers are private local fixtures, not production calls.

Selection is private atomic metadata with current/previous engine IDs. A review
pins one engine for its full lifetime. A switch affects later cycles; rollback
does not restart/replay an in-flight request or delete checkpoints, prompt,
extensions, budgets or backoff. A damaged active payload must not prevent
selecting the validated previous payload. A bad unrelated engine is not an
excuse to break an explicitly selected good one. Checkpoint schema changes need
explicit migration; no automatic reset on corrupt/incompatible state.

Process control never depends on AI. Model work/plugins run outside the heartbeat
loop; whole worker groups have deadlines and are reaped on stop. Cycle and
start/selection locks prevent concurrent paid calls and duplicate daemons. Unknown
outcomes are not resent. Optional Cron mutual liveness uses CAMC's existing
lifecycle functions through a bounded Python 3.6 adapter; CAMC invokes Node's
external entry through the existing registration contract. Neither package ships
the other; no third permanent watchdog is added. No enrollment means no bridge.

Host baseline is Linux x86_64/kernel >=4.18/glibc >=2.28/libstdc++ with
GLIBCXX_3.4.25, validated on Rocky 8.9. Node is bundled and ABI-gated, with no
system npm/build prerequisite. ARM64 requires another package/test matrix;
musl and non-Linux hosts are not claimed. This reduces user runtime dependencies,
not a promise of one executable for every OS/architecture. Shared package modes
are explicitly normalized after creation (0755 dirs/executables, 0644 data).
Configurations, keys and reports remain private and are excluded from packages.

Current CAM collector is intentionally read-only: registry scope, current monitor
identity/exit receipts, Server hello/inspect and active-queue pressure. Remote
tool health, TCP, tmux and progress are unknown unless evidenced. Historical
completed messages do not count as active queue pressure. No automatic watched
agent/Server repair, model-chosen shell action, LSF operation or notification
is implemented. Optional plugins are trusted user code, not a security sandbox.
