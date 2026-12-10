# Advisor / Assistant — independent Node preview

The [unified architecture spec](../../docs/advisor-spec.md) defines the planned
CAMC operation adapter, Desktop/Mobile/TUI integration and Mobile voice support.
Version 0.3 adds the shared interactive Assistant core and Mobile Direct/Relay
source integration; new APK/MSI builds have not been installed. The existing
Desktop Assistant remains unchanged.
The planned role is the user's CAM agent-management expert, including CAM skills,
working-agent context and discovery, and verified startup/message/recovery
workflows, preference memory and lightweight cross-Node TODO/progress alignment.
See spec sections 0 and 3.3–3.7. Interactive CAMC operations now have a bounded
CLI adapter; task-ledger engineering and preference learning remain future work.

The supervision principle is to keep an assigned, unfinished goal moving:
observe blockers, recover within existing authorization, and verify continuation.
Restore execution continuity first, then evaluate meaningful goal progress.
Concrete checks, defaults and staged recovery cases live in the
[supervision reference](skills/advisor/references/supervision.md). The health
loop remains read-only. Interactive changes follow the user's actual request;
this does not enable autonomous repair by the background loop.

A standalone SDK Advisor, built as its own project. It borrows CAM Desktop
assistant's headless SDK/JSONL worker pattern and JS bundling route; Desktop's
code, installation and release are unchanged. Advisor uses the actual Pi
**Agent Core + AI SDK**, not Pi's interactive terminal CLI. Each health review
is bounded and starts with fresh normalized evidence; incremental memory and
budgets belong to Advisor, not a vendor chat-session format.

The 0.2 preview includes its own Node runtime, CLI, event loop, configuration,
prompt, SDK engines, skills/plugins and reports. Default standalone mode needs
no CAMC, Desktop, TUI, Python, npm, shell tools or user-installed Node. No paid
model is selected. The previous Python prototype remains under `legacy-python/`
for reference/regression and is **not** shipped in the Node package.

## Interactive Assistant (0.3 preview)

Two entries share one core: **Assistant** beside New Agent opens a global
conversation on the selected management Node; **Agent → Assistant** opens that
agent's conversation. The default reopens the latest matching thread. New chat
creates a new thread; older threads remain selectable. Agent scope binds the
management Node plus exact agent ID, not its LSF execution host or display name.
Global, individual-agent and background-health contexts do not mix.

```sh
/absolute/advisor/bin/adv assistant chat --config /private/advisor.json
/absolute/advisor/bin/adv assistant chat --agent owner-node:abcdef12 --config /private/advisor.json
# Optional observation-only conversation:
/absolute/advisor/bin/adv assistant chat --read-only --config /private/advisor.json
```

The configured model and key reference are reused; opening/listing a thread does
not call a model or start the health daemon. The CLI supports /exit, /new and
/history. Closing a view/CLI preserves its thread. A model worker exists only
during a turn, with at most 8 requests, 12 tool calls and the configured timeout.
There is no raw shell tool. `camc` invokes the configured absolute argv for
version/list/status/capture/run/reboot/stop/kill/rm/send/key; more CAMC verbs can
be added to the adapter later. Agent-scoped operations cannot target another
agent. Clear user requests need no extra confirmation; ambiguous requests must
be clarified. Operations still obey CAMC policy. A returned process code
is not treated as proof of startup or delivery; the prompt requires follow-up
observation, and an unfinished operation must be reported honestly.

```json
{
  "assistant": {
    "camc_argv": ["/bin/python3", "/absolute/path/camc"],
    "context_bytes": 32768,
    "prompt_file": "/private/assistant-rules.md"
  }
}
```

These optional fields belong in the existing Advisor config, alongside `model`.
The Assistant keeps its own packaged CAMC skill snapshot; the `skill` tool lists
names and reads Markdown/reference pages on demand. Optional `skills_root` points
at an explicitly selected documentation directory, not a vendor tool's HOME.
No other tool's skills or session files are modified.

Context is bounded before every turn, and a separate SDK guard bounds tool-loop
growth. Recent user/assistant exchanges are restored; tool logs and full agent
histories are not preloaded. The byte budget conservatively reserves output and
framing inside the model context. This is not exact token counting or automatic
semantic summarization. Older exchanges fall outside model context; a visible
notice says so. User-pinned goal/context (4 KB) survives context trimming.
Keep essential long-running goals there. The on-disk transcript is bounded to
128 messages / approximately 192 KB, and each scope can have multiple threads.
The preview caps all threads at 128. RPC `remove` deletes an old thread.

Client-neutral `adv assistant rpc` reads one JSON request from stdin and prints
one JSON result. Example: `{"protocol":1,"op":"open","scope":{"kind":"global"}}`.
Operations: open/list/history/send/memory/remove. Send requires session_id,
UUID request_id, text and optional allow_changes=false for read-only mode.
The latest 64 request IDs are
deduplicated; clients must never automatically replay timed-out writes, including
IDs outside that window. Conflicting reuse is rejected, and a saved pending
request with no result reports unknown. One turn per thread can run at a time.

Mobile uses authenticated existing Node SSH to `~/.local/bin/adv assistant rpc`;
install/configure the complete Advisor package and model credentials on that
management Node first. No new public port, remote shell environment repair, LSF
submission, CAMC install/update or additional daemon is performed by this entry.
Model credentials stay on the Node. Both native Direct and Desktop Relay have
POST /api/assistant transport adapters. Mobile shows the final answer; CLI streams
text. Voice, Mobile streaming/cancel, Desktop worker replacement, TUI integration,
automatic preference learning and a goal-aware background repair loop remain
unimplemented. The existing health loop is independent and remains read-only.

## Compatibility

First release target: **Linux x86_64**, kernel >=4.18, glibc >=2.28,
system libstdc++ providing GLIBCXX_3.4.25 or newer. Rocky Linux 8.9 is the validation
baseline; equivalent/newer glibc Linux environments are the intended target.
The release includes the tested Node rather than using a user's PATH runtime.
The packager checks Node's required ELF symbol versions and tests the actual
packaged runtime. There is no dependency install or network bootstrap at startup.
ARM64 needs its own tested Node/package. Alpine/musl and CentOS 7 are not covered
by this glibc build. A Linux build is not a Windows/macOS executable.

## Run

Extract/copy the complete version directory, then:

```sh
/absolute/advisor/bin/adv --version
/absolute/advisor/bin/adv engine list
/absolute/advisor/bin/adv status
/absolute/advisor/bin/adv start --config /private/advisor.json
/absolute/advisor/bin/adv check --config /private/advisor.json
/absolute/advisor/bin/adv report --config /private/advisor.json
/absolute/advisor/bin/adv stop --config /private/advisor.json
```

Default config: `~/.advisor/<hostname>.json`, then `~/.advisor/config.json`.
Copy `config.example.json`, set `enabled: true` and choose a target scope.
`adapter: none` means **no targets**; the loop works but does not claim it checked
CAMC or call a model. File/command collectors accept bounded structured evidence;
`adapter: camc` is the optional local CAM health collector. Foreign-host records
remain outside its scope; missing remote tool evidence stays unknown.

Minimal model-free file collector:

```json
{
  "enabled": true,
  "adapter": "file",
  "evidence_file": "/private/evidence.json",
  "model": null
}
```

Evidence format:

```json
{"complete":true,"agents":[{"id":"service"}],"findings":[{"id":"service/stale","target":"service","code":"stale","severity":"warning"}]}
```

A command collector uses `collector: {"argv":["/absolute/program","arg"]}`.
There is no implicit shell. Provide only normalized secret-free evidence, not
raw logs, histories, credentials or tool environments. The built-in CAMC adapter
is read-only and runs no LSF query/submission or agent-management command. It
checks current registry/monitor identity/exit evidence and Server hello/inspect;
TCP, tmux and monitor-progress coverage are not yet at the legacy Python
collector's full depth and must not be reported as verified by this preview.

All queries support `--json`. `prompt`, `config`, `skills`, `plugins` expose
editable rules and sanitized settings. `check --timeout SECONDS` waits for a
newly begun report; timeout means unknown, not permission to resend. `once` is a
bounded one-shot with the same exclusive cycle lock/budget. Reports are current
snapshot/report/last-change/checkpoint files, not an unbounded history queue.
Report/checkpoint schema is version 2; `observed_at` uses Unix milliseconds.
Default data directory: `~/.advisor/<hostname>/`. Config/evidence/extension files
must be owned and not group/world writable; report directories are 0700,
files 0600. Shared executable packages use 0755 directories/binaries, 0644 data.

## Pi version selection and rollback

This preview validates real SDK versions **1.7.0, 1.6.0, 0.73.1**. Each is a
separate immutable, checksum-verified JS engine with its own dependency lockfile.
Default is the release catalog's tested 1.7.0 engine, not an npm `latest` lookup.

```sh
adv engine use 1.7.0 --config /private/advisor.json
adv engine use 1.6.0 --config /private/advisor.json
adv engine rollback --config /private/advisor.json
```

An exact ID from `engine list` selects a particular build. Selection affects
subsequent review cycles; an in-flight request remains pinned to its original
engine. Rollback restores the previous SDK code, including when the current
engine payload is damaged. Checkpoints, prompts, extensions, daily counters and
unknown-outcome backoff are preserved. Failed inference never triggers an
automatic retry, npm download or downgrade. Keeping old engine files is required
for rollback; the build/package tools retain them. A new SDK is not assumed to
understand older SDK chat-state files (Advisor keeps its own versioned state).

For a future upstream version, add a `profiles/pi-X.Y.Z/package.json` with exact
matching Pi Agent Core/AI versions (follow an existing profile), generate/review
its npm lockfile, and use `npm ci --ignore-scripts` for reproducible builds.
The builder verifies installed package versions and their Node requirements,
applies the explicit legacy API-layout adapter only for the old package family,
and bundles dependencies. Unbundled non-Node dependencies are rejected.
Build/test/package into a new version directory; never modify a running release.

## Model and extensions

```json
{
  "model": {
    "id": "YOUR_AUTHORIZED_MODEL",
    "api": "openai-completions",
    "base_url": "https://provider.example/v1",
    "context_window": 32768,
    "key_env": "ADVISOR_API_KEY"
  },
  "extensions": {
    "root": "/private/advisor-extensions",
    "skills": ["health-rules"],
    "plugins": ["review-policy"]
  }
}
```

Protocols: openai-completions, openai-responses, anthropic-messages. Context/output
limits are explicit, not Desktop's former hardcoded model limits. Credentials
come from a named environment variable in the service/peer startup context and
are passed to the isolated SDK child through stdin. They are not stored in
reports/configuration. HTTPS or loopback HTTP only. No ambient provider auth,
MCP, SDK-native extension discovery, tool registry or shell tools are enabled.
Default Pi review permits one provider request; retries/follow-up calls are
blocked. Default limits: 24 attempts/day, 1024 output tokens, 32KB input, 30s
model deadline, 15-minute failure backoff. Healthy/empty scopes do not call AI.

Skills: `skills/NAME/SKILL.md`. Plugins: `plugins/NAME/plugin.json` with
`{"schema":"advisor-plugin/1","prompt_files":["rules.md"],"module":"index.mjs"}`.
The optional module exports `instructions(evidence)`, returning <=4096 bytes of
extra rules. Explicit names only; paths stay within the selected Advisor root.
Modules are trusted code, executed only in the bounded cycle worker, not the
heartbeat loop. They are not an OS sandbox. The single operator `/advisor` skill
lives under this project's `skills/`; CAMC skill installation does not install it.
Claude/Codex native harness prototypes remain in `legacy-python/`; they are not
claimed as Node-release features. Pi is the tested engine for this first build.

## Sleep, wake and optional CAMC peer

One service per UID/Home/data context. Node waits on timers/Unix IPC; slow SDK
calls run in a separate bounded process group. Repeated wakes coalesce, cycles
never overlap. Heartbeat/IPC stay independent of AI. PID start generations,
private start locks and persisted restart backoff protect replacement. Explicit
stop/disable intent prevents revival. No production service or OS startup unit
is installed by the build.

Optional mutual liveness:

```json
{"adapter":"camc","camc":{"cron_watchdog":true,"python":"/bin/python3","sdk_root":"/absolute/camc-release/sdk"}}
```

Only this optional Cron bridge needs Python 3.6/CAMC. It delegates scheduler
identity/recovery to CAMC's existing SDK; there is no second Cron implementation.
The existing Cron invokes the external Node Advisor entry with `--ensure` (the
legacy registration field named `python` is the opaque runtime executable).
`tmp_dir` defaults to the launching TMPDIR and must match the owned scheduler's
runtime. A private test Home uses a private tmp_dir too. Existing old Cron without
the watchdog handshake is reported for explicit refresh, not silently killed.
Each direction has bounded retries. If both peers die, an external start is
needed. Runtime state is node-local; reboot/tmp cleanup needs reenrollment.

## Build and test

```sh
npm ci --ignore-scripts
npm ci --prefix profiles/pi-1.7.0 --ignore-scripts
npm ci --prefix profiles/pi-1.6.0 --ignore-scripts
npm ci --prefix profiles/pi-0.73.1 --ignore-scripts
npm run build:engines
npm test
node scripts/package.mjs --node /absolute/tested/node --out /absolute/new-release-dir
```

The packager tests the actual copied runtime/engines before declaring a valid
release. Runtime packages contain no node_modules, npm, Desktop, CAMC or Python
prototype. Optional `adapters/camc-peer.py` is the only shipped Python file.
Node and bundled third-party licenses and lockfile provenance are included.
Source use needs explicit `ADVISOR_NODE=/absolute/node bin/adv ...`.
This is a development preview; nothing is deployed or enabled by these commands
except disposable test processes, which the tests clean up.
