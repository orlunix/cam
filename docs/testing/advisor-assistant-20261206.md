# Shared Assistant interactive preview — 2026-12-06

Implemented in the existing independent Advisor project, version
`0.3.0-preview`. Desktop's existing Assistant was inspected as the reference:
its Host owns a thread index and per-thread event log, and its Pi Coding SDK
owns persistent sessions and automatic compaction. The new core borrows thread
isolation/resumption and a headless SDK worker, not Desktop's direct shell or
Hub-based agent-management tools.

## Delivered source behavior

- Mobile's global menu has Assistant beside New Agent. Agent menus have their
  own Assistant entry. Both show the same conversation view.
- Global and exact management-Node/agent-ID scopes have separate threads and
  recent-thread resumption, New chat and older-thread selection. Names and LSF
  execution hosts are not used as identity. Agent-scoped mutations cannot
  target another agent; other targets require a global conversation.
- `adv assistant chat` provides a standalone streaming CLI; `assistant rpc`
  is the shared one-request stdin/stdout contract. Mobile Direct and Relay
  adapters use existing authenticated Node SSH; they do not install CAMC,
  submit LSF work, create a public listener or implement another model loop.
- Natural-language changes follow the user's request, with clarification for
  ambiguity rather than an extra per-message approval UI. `--read-only` /
  RPC `allow_changes:false` optionally enforce observation-only conversations.
  The existing background health loop remains read-only.
- Agent discovery/management use the bounded absolute-argv CAMC adapter
  (version/list/status/capture/run/reboot/stop/kill/rm/send/key). It has no raw
  shell tool. This is a command subset, not full CAMC capability negotiation.
- The package carries its own CAMC skill documentation snapshot. A paginated
  read tool progressively loads skills/references; no other tool's skills,
  HOME or sessions are installed/modified.
- Per-thread pinned goal/context, bounded recent history, conservative input
  budget and an SDK context guard prevent unbounded context accumulation.
  This preview trims older turns and says so; it does not implement Desktop's
  automatic semantic compaction or preference learning.
- Duplicate recent request IDs do not re-execute a turn. Conflicting reuse is
  rejected. Saved pending intent after a crash is unknown, not permission to
  replay; clients must not automatically retry a timed-out write. Concurrent
  turns on one thread are rejected, with bounded worker/tool deadlines.
- CLI input arriving during an answer is queued. The new regression also
  covers piped input ending before the answer: later prompts do not operate
  on a closed readline interface, and all queued lines are processed.

## Verification

All model calls use local mock SSE providers and private temporary Homes.
No production model credentials, business-agent operations or messages were
used. Real Pi SDK engines 1.7.0, 1.6.0 and 0.73.1 were exercised.

- Source suite before the final CLI regression: 41 passed, 2 package-only
  checks skipped. Extra three-protocol chat cases and the CLI regression are
  included in the final package gate.
- Final standalone package gate: **53 passed, zero failures/skips** using
  the actual bundled Node 24.22.0, all three SDKs/protocols, interactive CLI,
  tools, persistence, context limits, failures and lifecycle checks. See
  the validated release manifest and
  `validation.log` in
  `experiments/advisor-interactive-20261206/preview-0.3.0-r3/`.
  Manifest SHA-256:
  `3fb6b8fdce4f99936b54f8a6a2e3a1560b093246f80c051944288ec2402c4fba`;
  validation log SHA-256:
  `fa6d1f4e3b98fb8d09232f20808528c97df5c019945b054bbab5c974acfec12e`.
- Mobile view/Relay helper and real temporary Hub HTTP: 6 passed. These use
  a DOM fixture and SSH test doubles, not an installed phone/Electron app.
- Real Java Mobile Hub authentication/target-routing tests: 3 passed, JDK 21
  compiling the actual Hub/SSH sources (two pre-existing annotation warnings).
- Original Mobile CAMC guarded-updater suite: 13 passed after the new Hub
  endpoint was added. Extension navigation: 75 passed.
- Changed Mobile modules pass module syntax checks; tracked diff whitespace
  checks pass.

The package gate uses the CAMC SDK from this checkout's `src/` for optional
Cron mutual-recovery tests. It does not establish that the previously installed
older production SDK has gained those changes.

## Deployment and limits

No personal/shared entry point, running Desktop Assistant, Server, health
service or business agent was replaced. No commit/push or new APK/MSI build
was performed. Mobile version source is 2.4.99, but a version edit is not an
APK release. The selected management Node needs the complete Advisor package
at `~/.local/bin/adv` and a configured model/credential reference before the
Mobile entry can run. Credentials remain on that Node.

Mobile streaming/cancel, voice, TUI integration, replacing the original
Desktop worker, automatic semantic summarization, preferences and cross-Node
task-ledger engineering remain separate work. Existing clients continue to
use their previously installed behavior until actually rebuilt/installed.
