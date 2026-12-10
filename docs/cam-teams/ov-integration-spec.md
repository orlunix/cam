# CAM Teams: optional OV integration

Date: 2026-11-02. Branch: `cam-teams`.
Status: **Chats-only design updated from owner direction; separate preview, default TUI unchanged**.
Companion: [proposal review](../../CAM-TEAMS-REVIEW.md).
Observed implementation evidence: [implementation status](implementation-status.md).

## 1. Outcome and non-negotiable boundary

CAM TUI supports OV chats and conversations as an optional mode. Memory and
Notes are deliberately outside the TUI scope after the owner's Update 9/10. CAM remains fully usable with OV disabled, uninstalled,
unreachable, slow, misconfigured or crashed. OV failure never changes an
agent's lifecycle state or disables terminal/Node/routing functionality.

| Owner | Responsibilities | Must not become dependent on OV |
| --- | --- | --- |
| CAM Server / camc / SDK | Agent identity, lifecycle, launcher, status, capture, mailbox and routing authorization | Everything in this column |
| CAM Client daemon | Node connections, snapshots, forwarding, scheduling, terminal transport | Startup, health, locks, queues, IPC and persistent state |
| CAM TUI | Native layout, agent and terminal interactions, optional Teams presentation | UI event loop, terminal writer, resize/history/copy/paste and exit |
| Optional OV provider | OV connection/auth, capability discovery, business API mapping, bounded cache and updates | CAM does not import its runtime or business libraries |
| OV service / agent integration | Teams, membership, ACLs, chats/messages, memory, notes and OV delivery coordination | Cannot rewrite CAM identity, lifecycle, tmux or configuration to repair OV |

OV data stays in OV. CAM agent records, grants, messages, schedules and terminal
buffers keep their existing formats and authority. No mandatory hooks, MCP,
Node runtime, Python package or OV service is added to CAM startup. Existing
user-installed OV integrations remain separately managed and independently optional.

```mermaid
flowchart LR
    TUI[CAM TUI Agents and Terminals] --> CD[cam-clientd]
    CD --> CS[CAM Servers / agent SDK]
    TV[Optional Chats mode] --> PW[Isolated provider worker]
    PW --> OV[OV APIs and storage]
    TV -. explicit go to agent .-> TUI
    OVA[Optional OV agent integration] -. authorized CAM message transport .-> CS
```

Solid CAM control/terminal paths never wait on the OV path. OV agent delivery
is distinct from the TUI data provider and is not required for browsing Teams.

## 2. UI and capability scope (owner Update 9/10, supersedes original scope)

Keep the existing outer layout and geometry: New/Settings/Nodes, Filters,
left list and right main area. The **Agents list title is a dropdown**:
`Agents ▾` / `Chats ▾`. F7 toggles the same two modes when CAM global shortcuts
are enabled under the approved policy below. No separate Teams page,
Back to Agents navigation, Memory surface, Notes surface or per-agent Teams
menu is added. Without a configured/enabled provider the original Agents-only
UI remains; provider configuration is available in Settings.

The **CAM keyboard shortcuts: On / Off** setting (ordinary 0.1.14 / Team 0.1.14-teams.1)
is shared with ordinary TUI; see [terminal input contract §4.1](../cam-tui-terminal-spec.md#41-全局快捷键开关与焦点规则).
Default On preserves compatibility. Off disables CAM global shortcuts, including
F7 and Ctrl+Q, while the Agents/Chats dropdown, Settings and footer Exit remain
clickable. Composer/menu/form keys stay local to their focused control; a chat
draft never becomes agent-terminal input. The switch is a local UI preference,
independent of OV/provider health, and does not restart the provider or daemon.
UI preferences retain their existing location in the selected Client runtime;
the ordinary and Team windows share them when using the same Client. Provider
configuration and write journals keep their separate Team settings directory.
Auto appearance follows the user's terminal; explicit Light/Dark remains optional.

Switching modes retains CAM terminal tabs, selection, history, filters and
processes. The existing Filters box applies to the active list. Agent filters
remain Node/Tool/Status. Chats have their own search and All/Unread/Notifications
filters; Notifications uses `for_me`, separately from unread acknowledgements.

The OV flat agent-first list is paged without an agent filter. Render Me,
My shared agents, My private agents and Others' agents in that order. Fold
agent nodes and aggregate offline nodes. Display conversation previews, time,
notification/unread counts and newest conversations first. Search matches the
agent, conversation or last-message text; matching offline agents remain
findable. Provider metadata is authoritative: a missing owner/tool is not
invented, and ambiguous principal resolution does not guess a viewpoint.

The original right main region becomes a chat room: conversation/member header,
seen-as viewpoint, members, oldest-first message cards, author/time, quotes,
reason/notification highlights and reply/done actions. Follow the Desktop
Assistant's bounded page and bubble pattern: the shell extension page is
centered with a 1200px cap, and its user bubbles have an 85% width limit.
The TUI uses a centered column with at most 100 content cells (plus borders),
shared by the toolbar, room, history and composer. Bubbles use up to 85% of
that column, becoming full width on very narrow panes. The existing viewpoint's
own messages align right; other messages align left. Sender/time labels are
muted and bodies wrap at word boundaries, falling back to character wrapping
for long paths or words. Reply/done actions stay with their message; right-click
starts a reply without sending. The quoted reply above the composer has a
visible cancel button as well as Esc.

Preserve the user's scroll position on updates and follow new output only
when already at the bottom. While browsing history, offer Latest messages to
return to the bottom; PageUp/PageDown, the wheel and End remain available.
Opening a conversation
acknowledges message IDs actually rendered; `done` clears the separate flag.

The bottom composer sends as the person, using `messages.send` or
`messages.reply`. Enter sends; Shift+Enter (Alt+Enter where a terminal cannot
encode Shift+Enter) inserts a newline; Esc cancels the reply target. Paste does
not submit. An owned agent's private DM excludes the person from membership:
it has no composer and cannot send as that agent. Group create/add/leave is
omitted because `chats.manage` is unsupported. Messages remain untrusted text.

Only a direct conversation with a **verified exact** OV/CAM binding exposes
Send to agent and Go to terminal. Resolve against the current CAM snapshot
with bounded read-only lookups, not fuzzy names or provider host-ref hints.
Intent/result coordination and unknown-write suppression remain mandatory.
Send to agent requires an explicit confirmation; browsing/events never inject
terminal input. Go to terminal reuses CAM's existing open/attach path.

OV Memory/Notes capabilities can remain in the provider but are not called by
this TUI. Desktop/Mobile integration is outside this change; no MSI rebuild.

## 3. Process placement and lifetime

First implementation: the TUI starts an explicitly configured, versioned
provider executable as its own child **only when Teams is enabled**. The
provider owns OV credentials and HTTP/CLI adaptation; the CAM binary has no
OV runtime dependencies. Do not add OV RPC handling to `cam-clientd` or the
Server for this first version. A future shared worker requires separate review.
OV proposes `ov provider --stdio` backed by its Node.js 20+ runtime; this command
is available in OV 0.2.19. OV installs/manages it, not CAM. A host unable to run
that optional runtime must still run CAM normally with Teams unavailable.

TUI exchanges bounded JSON Lines with the worker through an independent
background task/channel. The render loop does not run provider commands,
parse unbounded output, or await network I/O. No CAM relay, terminal writer,
snapshot or configuration mutex is held during provider work. Each TUI owns
its own worker; terminating it never stops a shared OV service or agent worker.
This is fault isolation, not a permission sandbox for arbitrary executables:
the selected provider runs as the user. CAM loads data from it, not native
plugin code into its own process, and treats provider content as untrusted.

- Disabled/uninstalled: no worker, probes, OV connections or periodic jobs.
- Startup: draw CAM immediately; detect provider availability asynchronously.
- Exit/disable: cancel pending OV requests, close pipes, terminate and reap only
  the owned child/process group. Stuck cleanup cannot delay CAM exit indefinitely.
- Failure: show OV unavailable and retain bounded last-known content labelled
  stale; clear account-private cache on logout/account change.
- Recovery: bounded backoff and a manual Retry. Do not restart CAM, its daemon,
  an agent or an OV service in response to an OV failure.

Initial limits: normal reads including identity 5 seconds; handshake 2 seconds;
at most 4 OV requests in flight, 128 queued events, 256 KiB per JSON frame,
50 records per page and 2 MiB aggregate Teams cache per TUI. Large content is
paged or rejected explicitly. Overload coalesces refresh events and requires
resync; it does not grow an unbounded backlog. Three consecutive read failures
open a 30-second circuit breaker, then permit one read-only probe. Auth and
permission failures need explicit user action, not a retry storm. A malicious
or stuck worker is closed and asynchronously reaped within a bounded grace
period (initial proposal: 500 ms TERM, then KILL and reap). These are acceptance
targets to measure, not claims about current code.

## 4. Provider protocol proposal

`ov-provider/1` is the agreed optional TUI transport. OV's working-tree provider
implements it as `ov provider --stdio`, released in production plugin 0.2.19. OV owns the executable and business API mapping.
The explicit user configuration stores an argv array and non-secret provider
ID; no shell interpolation, downloaded code execution, or auto-install occurs.

```json
{"v":1,"id":"r1","method":"hello","params":{"protocol":"ov-provider/1"}}
{"v":1,"id":"r1","result":{"protocol":"ov-provider/1","provider":"ov","capabilities":["chats.read","chats.write","memory.read","notes.read"]}}
{"v":1,"id":"r2","method":"conversations.list","params":{"agent_ref":{"node_id":"owner-node","agent_id":"opaque-agent-id"},"limit":50,"cursor":null}}
{"v":1,"id":"r2","result":{"items":[],"next_cursor":null}}
{"v":1,"event_id":"e1","event":"unread.changed","data":{"conversation_id":"opaque-conversation-id","count":1}}
{"v":1,"id":"r3","error":{"code":"unavailable","message":"OV is unreachable","retryable":true,"outcome":"not_started"}}
```

Required method groups (advertise capabilities individually):

- `hello`, `identity.get`, `health.get`, `cancel` and `updates.subscribe` /
  `updates.resume` with an opaque cursor and explicit resync response.
- `conversations.list/get`, `messages.list/send/reply/mark_read`,
  `operations.get` for unknown write outcomes. Direct/group creation and
  membership actions use explicit separate capabilities.
- `memory.search/read/create` with scope and provenance. Versioned/conflict-safe
  `memory.update` is optional, not a first-version acceptance requirement.
- `notes.list/read/create/reply` with author and actual sharing scope.
  `notes.update` is optional and requires a separate version/conflict capability.
- `bindings.resolve` for exact OV ↔ CAM references; no fuzzy name routing.
- `deliveries.intent` with `{ov_mid,target:{node_id,agent_id},cam_operation_id}`
  and `deliveries.result` with `{delivery_id,outcome,cam_msg_id?}`. These are
  proposed coordinator methods persisted on the OV server, not existing APIs.
  Intent is idempotent on OV message plus exact CAM target. A returned existing
  intent never authorizes a fresh send; the contract must explicitly distinguish
  a new submission decision from an existing row. Results distinguish accepted,
  failed_pre_submit and unknown; none means read or replied.

An envelope includes a correlated request ID and exactly one of result/error.
Mutation requests carry a persisted client-generated operation key and intent;
a repeated key must return the same operation/result or an explicit retained
unknown, not create a second mutation. Advertise upstream idempotency per
operation: bridge chat messages currently support `client_key`, while memory
and notes do not. For those writes, a lost result remains unknown and the
provider must not repeat the upstream request. `operations.get` reads saved
state and may return unknown; calling a create-capable POST again is an
idempotent retry, not a read-only lookup. Document key retention/expiry and bind
the key to actor, destination, operation and original payload. Event replay is
at-least-once with stable IDs and
deduplication; an expired cursor requires a paged resync. Do not promise an
unqualified lossless/exactly-once event stream. Request IDs, OV message IDs and
CAM transport IDs are different values and remain opaque.

Required record fields include stable opaque IDs, UTC timestamp, authenticated
author/principal, visibility/scope, body as untrusted text and version where supported.
Allowed error codes include unavailable, timeout, unauthenticated, forbidden,
not_found, unsupported, conflict, invalid_response, rate_limited and cancelled.
For a write, the error also distinguishes `not_started` from `unknown`.

The provider must supply an implementation mapping from each method to the
actual versioned OV API and a contract test. `OV-HOST-API.md` currently describes
`/ov/v1`, `X-API-Key`, optional `X-OV-Agent`, `v:1` responses and CLI equivalents;
those descriptions alone do not prove every endpoint/capability is implemented.
Memory and Notes are explicitly excluded from the TUI after Update 9;
provider support for them does not make them a TUI completion requirement.

OV-side readiness response (2026-11-02), checked against `ov/run/ov_v1.py`
and `bridge/ov_bridge.py` where noted:

| Surface | Current source / peer evidence | Remaining contract work |
| --- | --- | --- |
| Chats/messages | v1 `msg/chat/{rooms,timeline,thread,conversation,say,poll,refs}`; bridge message `client_key` uniqueness confirmed | Agent-first `tree` and lookup by external ref are bridge-only; publish through v1 |
| Memory | v1 `mem/{find,search,grep,read,ls,write,remember,forget}` confirmed | Bounded results, per-operation scope, idempotency and conflict semantics need contract tests |
| Notes | v1 `note/{post,reply,read,list,boards}` confirmed | Current notes are team-readable per OV owner; do not offer unsupported private notes/edit semantics |
| Updates | Existing chat events endpoint; no agreed resumable TUI cursor contract | Define cursor, dedup, expiry and bounded resync |
| Identity | Bridge verifies agent owner and keeps external refs | Current refs use hostname; migrate to owner Node ID and exact bindings |
| Errors/version | Current gateway `upstream()` normalizes upstream HTTP errors; no provider envelope/version negotiation | Normalize every path, including validation/non-JSON responses, in the provider and test it |

The OV response calls errors generally unnormalized; the inspected gateway
already handles upstream HTTP errors. Remaining normalization work must be
based on failing contract cases, not an assumption that no handling exists.
`client_key` uniqueness is confirmed for bridge messages only; do not extend
that claim to memory/notes or to the CAM pane-submission hop.

## 5. Identity, permissions and content

Canonical CAM context is `{node_id, agent_id}` from CAM's authenticated Node
directory, plus optional display names. The owner Node is not necessarily the
tool's LSF execution host. OV keeps its own principal, agent and conversation
IDs and the external mapping; it does not modify CAM IDs. Reboot preserves the
CAM agent reference while a tool conversation ID can change. A removed/recreated
agent is a new binding even if its display name matches.

An inherited TMUX path, environment variable, `/proc` ancestor, process ID or
tool `session_id` is only a discovery hint. Match against the exact owner record;
when LSF prevents verification, leave the binding unknown and allow explicit
authorized binding instead of guessing. TUI context needs no ancestor walk.

OV authenticates users and enforces team, membership, private-agent and content
ACLs on its server. CAM separately enforces management permissions. An OV
agent header is not authority to impersonate another agent. Never pass CAM
grant tokens/SSH keys to OV, put OV keys in argv/logs/agent records, or forward
all user environment variables. Secrets remain in the user's OV private config.
The owner's OV settings requirement permits a masked replacement-key input in
the local TUI. It writes that same private OV file (0600), preserving unrelated
fields; existing key contents are never displayed. Draft connection tests use
a separate provider/private temporary credential file and leave saved/live
configuration unchanged. Keys never enter provider argv, protocol frames,
CAM RPC/records, write journals or SSH exports. The normal page exposes Server,
Key/account status and Test connection; provider argv is under Advanced with
Back preserving the draft. A full managing-cam-tui skill workflow prepares OV
by default while retaining successful Nodes/import work when OV setup fails.

CAM renders OV bodies as data. Escape control sequences, OSC hyperlinks and
clipboard commands; do not interpret text/notes/attachments as shell commands,
CAM operations, tool flags, navigation instructions or approved agent requests.
Explicitly selecting Send to agent is a separate authorized action with the
visible target and original OV attribution. Reading Teams never sends input.

## 6. Agent delivery is a separate optional capability

CAM's existing mailbox is durable transport evidence; pane injection is a
best-effort wake-up. It is not an atomic idle queue. For the initial pilot,
user-initiated delivery can use exact `Node:agent` addressing through CAM's
existing authorization. Autonomous wake-up remains disabled by default until
its guarded submission/race behavior is agreed and tested for each tool.

For the TUI pilot, the **TUI owns the user-initiated CAM action**. The provider
never returns an executable command or triggers a CAM operation by itself.
Use the existing authorized `agent.operation` / `agent.send` path for a prompt
containing the OV actor, OV message ID and OV reply hint. It produces a CAM
operation receipt, **not** a `camc msg` mailbox receipt. Record that distinction
in the OV coordinator (`cam_operation_id` versus optional `cam_msg_id`).
Before submission, TUI allocates the CAM request ID and asks the provider to
persist intent with that ID and the exact target. If OV cannot persist intent,
only this OV-originated send fails; ordinary CAM sends remain available. After
CAM submission, record the CAM result with OV asynchronously; failure to record
it leaves the existing intent unknown, without replaying the CAM operation.

This uses the existing prompt transport deliberately: current SDK
`message.send` hardcodes `expect_reply=True` and appends a CAM reply instruction.
OV replies must stay in OV, so a one-way CAM mailbox operation would require a
separately reviewed compatibility change. Do not silently introduce that change
or spawn camc from the TUI business dispatcher. The original OV agent-side
adapter remains a separate, disabled-by-default mailbox pilot.

OV owns one persistent delivery decision per `(OV message ID, CAM agent ref)`
across worker/hook/TUI paths. Serialize attempts and store intent before calling
CAM. A successful `MSG_ID` receipt means transport acceptance, not read/replied.
A timeout or failed command may follow a committed message: mark unknown,
reconcile via the existing reference if available, and suppress automatic
alternate-path replay. Without a recoverable reference, require resolution
rather than claim exactly once. A future atomic wake-up or idempotent CAM submit
API is a separate scoped CAM change, not an assumed capability.

`camc msg list --for ... --limit ...` may help an operator inspect a local
mailbox; it is not a general reconciliation API. Current output truncates text
to 60 characters, filters the literal original `to` label, scans the ledger
despite the display limit, and does not route this query to a remote owner Node.
A matching preview is only a hint and no match must remain unknown. Prefer the
preallocated CAM operation ID; a future bounded structured mailbox query needs
its own explicit contract. Unknown resubmission requires user confirmation
that the first operation might already have executed. A hook may show a single
read-only pointer to the OV message, but must not repeat its body, send Enter
or treat the pointer as a delivery/read acknowledgement.

OV read/reply status comes from OV acknowledgements and explicit OV replies.
Never scrape capture output to infer a business reply or copy it into CAM's
reply ledger. Clearing sender environment removes accidental CAM attribution;
the visible notice still states OV actor/principal and original OV message ID.

Capture is optional and off by default. On explicit request, authorize the
owner Node/agent and the OV audience; fetch at most 40 lines, at most once every
two seconds per target. Show a preview; never silently publish a terminal
sample into shared chat/memory/notes. Redaction cannot guarantee secret removal.
Capture is deferred from the first provider version and is not required for
the chat/message/memory/notes acceptance gates.

## 7. Failure behavior and acceptance gates

| Failure / scenario | Required OV behavior | CAM assertion |
| --- | --- | --- |
| No provider / disabled | Unavailable/disabled Teams; no child or probes | Agents, Nodes and terminals work at normal startup |
| Service down, DNS/connect failure | Bounded error, stale label, backoff | Input/output, resize, copy/history and status continue |
| Hung child / pipe / network | Deadline, cancel, terminate owned worker | No render/event-loop stall or shared CAM lock wait |
| Worker crash/repeated crash | Mark unavailable, bounded restart policy | Existing agent PID/tmux/monitor/route survive |
| Invalid JSON, wrong version, oversized/flooded output | Reject/close; bounded memory and resync | CAM daemon and TUI remain responsive |
| Auth revoked / forbidden content | No data leakage, no automatic privilege change | CAM credentials and grants unchanged |
| Write times out after commit | Retain unknown/key; reconcile | No duplicate agent input or OV writes |
| Duplicate/out-of-order events | Stable-ID dedup, cursor/resync | No unread inflation or terminal keystroke replay |
| Identity ambiguity / LSF exec host differs | Unknown binding; no auto-delivery | Correct owner Node remains authoritative |
| OV disabled/uninstalled/recovered | Local Teams cleanup or async reload | No agent/server/daemon restart or lost terminal view |

Test levels:

1. Contract fixtures for every supported provider method, scope/ACL and error.
2. Isolated TUI process/PTY tests with missing, healthy, crashed, hung and hostile
   providers. While each fails, exercise terminal input/output, history/resize,
   agent status and CAM operations. Use two Nodes to verify forwarding survives.
3. Mutation reconciliation and worker/hook/TUI arbitration with post-commit
   timeout and restart. No duplicated delivery; no claimed read/reply from receipt.
4. Real OV chats/message/reply in the native TUI; private-DM membership,
   viewpoint, notifications, exact owner Node binding and reconnect. Verify actual rendered UI,
   navigation, keyboard focus, copy/paste and unchanged terminal tabs.
5. Repeat the healthy CAM baseline with OV disabled and after uninstall.
   Record before/after response timings, resource bounds and process cleanup;
   initial target is no added OV wait on any CAM operation and no input/render
   stall over 100 ms caused by provider work in the controlled PTY fixture.

Run failure injection against a disposable OV fixture/provider, not the shared
production OV service. Do not reboot or disrupt existing user agents to test.
Release requires observed evidence for every failure row and the current
Chats-only scope. See implementation status for the observed test evidence.

## 8. Work split and decision gates

1. CAM reviewer + demo-mem-064 finalize this boundary and the six proposal answers.
2. OV owner supplies actual API readiness, schema/examples and a fixture provider;
   CAM owner implements the minimal optional TUI worker/view only after review.
3. Both run contract/fault tests, then a real TUI integration test and cleanup.
4. User reviews the evidence before any production installation/release. Existing
   user authorization controls commit/push; this draft does not request either.

Open decisions requiring concrete OV-side evidence: implemented API paths and
capabilities, principal/ACL enforcement, provider executable packaging/runtime,
idempotency retention/query behavior, cross-path delivery coordinator, and
guarded idle delivery. No open item is silently treated as already implemented.

OV owner has confirmed the optional boundary and the six source-level findings
in `/workspace/user/demo-mem/docs/CAM-TEAMS-CAM-REVIEW-RESPONSE.md`.
Its second-round review accepts nonzero exits as potentially unknown,
persistent server-side delivery intent shared by worker/hook/TUI, default-off
autonomous wake-up, deferred capture and completion requiring native TUI plus
fault tests. The review also agrees that memory/note editing is unsupported in
v1 and optional later. Its **round-3 final response says AGREED, with no remaining
objection**, including the TUI prompt-transport/receipt distinction and provider
coordinator flow. Subsequent working-tree implementation and acceptance evidence
are tracked in implementation status. Production installation remains a separate
owner decision.
