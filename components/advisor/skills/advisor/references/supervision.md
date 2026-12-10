# Goal supervision reference

This reference supports the common rule in the Advisor skill: keep an assigned,
unfinished goal moving, recover blockers within existing authorization, and
verify useful continuation. It is not a list of autonomous actions already
available in the current runtime. Architecture: [unified spec](../../../../../docs/advisor-spec.md),
section 3.8. A standalone release may not include that repository-level spec;
the operational guidance below is self-contained.

## One loop, two stages

```text
Goal + acceptance conditions + last verified checkpoint
  -> bounded new evidence
  -> completed? verify acceptance and stop advancing this goal
  -> paused/cancelled? preserve intent
  -> blocked? smallest supported and authorized recovery
  -> verify usable execution, then continuation of the same task
  -> save evidence, next step and outstanding blockers
  -> sleep until an event or the next bounded check
```

Stage 1 restores execution continuity using high-confidence observations.
Stage 2 assesses progress toward acceptance using incremental work evidence.
Do not implement stage 2 by equating activity with progress or silence with
failure. A goal can survive agent restarts and tool changes; preserve its scope,
decisions, work products and pending external operations across recovery.

Explicit user pause/cancel/stop intent takes priority. A process exit or a
registry label alone does not establish that intent. An idle agent with no
assigned task is valid; do not invent a goal to keep it busy. An agent with an
unfinished task that has unexpectedly returned to input may need continuation,
but first distinguish completion, a genuine question and an execution blocker.

## Current read-only Node preview

The following checks exist with `adapter: camc`; scope is the configured user's
local management Node, not every reachable tool host. Excluded agents are skipped.

| Check | Observed evidence / finding |
| --- | --- |
| Registry | Readable agent records, valid IDs/status, known owner and coverage gaps. |
| CAM Server | Private Unix socket hello/inspect response; active message count at least 80% of configured capacity. Completed history does not consume this active quota. |
| Monitor | Process identity and `_monitor AGENT_ID` binding. This is not full launch-generation or heartbeat-progress validation. |
| Initialization | An alive agent initializing for more than 10 minutes; a missing monitor within the initial grace period is distinguished. |
| Recorded failure | A dead agent recorded as failed. Stopped/killed records are not automatically revived. |
| Exit mismatch | A generation-specific tool-exit receipt while registry still says alive, or an unreadable receipt. |
| Incremental report | Snapshot, changed/recovered finding IDs and persisted review budget; incomplete coverage cannot establish recovery of an unobserved target. |
| Model review | Bounded advice for observed findings only, when a model is explicitly configured. No action tools or arbitrary shell. |
| Cron mutual liveness | Separately enabled `camc.cron_watchdog`; bounded peer checks/recovery, preserving explicit stop intent. If both peers exit, external startup is needed. |

Default health interval: 300 seconds. Service heartbeat: 10 seconds. An
unchanged anomaly is eligible for model re-review after 3600 seconds; changed
findings/rules can make review due earlier. Model limits: 24 attempts/day,
30-second deadline, 1024 output tokens, 32 KiB input; failure backoff: 900 seconds.
All are current configuration defaults, not a requirement to poll this often.
Default `enabled: false`, `adapter: none`, `model: null` checks no CAM agents.

Remote tool liveness, full TCP/tmux checks, monitor progress, interactive
babysitting, notifications, automatic watched-agent/Server recovery and
goal-progress correction are not implemented by this preview. Cron peer repair
does not imply authority or support for repairing watched agents.

## Stage 1: deterministic recovery cases to implement and verify

| Blocker | Recovery and success evidence |
| --- | --- |
| Tool exited unexpectedly | Verify exit and old-process identity; preserve context; use the supported restart path; observe real readiness and continuation of the original task. A surviving tmux shell is not the tool. |
| Known startup/trust dialog | Handle a recognized choice within the user's authorized workspace/policy; follow through initialization. Authentication or a genuinely new decision stays a named blocker. |
| First input still in draft/queue | Inspect submission state; submit a confirmed draft once, then observe receipt/processing. A send return code is not acceptance; an unknown outcome is not permission to resend the body. |
| Monitor/transport unavailable | Diagnose that component separately; restore an existing supported connection/monitor within authorization. Do not reboot a healthy tool merely because observation failed. |
| External job or user decision pending | Keep the goal and concrete wait/resume condition. Use events or bounded checks; do not repeatedly ask the same question, resubmit a job or restart the agent for legitimate waiting. |

Every action binds owner Node, agent ID and current launch identity, and uses
the supported CAMC operation. Verify the outcome before trying another action.
If the same fault persists, back off and report the evidence/next dependency;
do not create a restart or message loop. Reuse work, pending jobs and native
session context where supported. Do not kill a shared allocation, bypass
permissions or submit/query LSF as a side effect of health checks.

## Stage 2: progress evidence

Compare only the slice since the last verified checkpoint: changed artifacts,
tests/benchmarks against acceptance, resolved blockers and the next intended
step. A failed experiment that narrows the problem can be progress; repeated
output or an alive process alone is not. Lack of fresh evidence is unknown.

When there is evidence of drift or repeated unproductive work, identify the
specific gap and suggest or deliver one authorized correction toward the same
goal. Verify the subsequent result, retaining checkpoint and source timestamps.
Completion requires the agreed acceptance evidence; readiness, a self-report,
or a large number of actions is insufficient. This progress evaluator and its
action adapter are future work, not enabled by changing the Prompt.
