# Advisor agent template

Copy this folder into a private, separate workspace before editing. It is a
recipe for the existing run, skill and cron/loop facilities. CAMC does not
parse template.json or add a template/Advisor command: the setup agent applies
its values using the instructions below. Desktop's Bots page remains separate.

| Editable file / field | Meaning |
| --- | --- |
| prompt.md / prompt_file | Review role and rules |
| template.json: skills | Skills the setup agent locates and the Advisor reads |
| template.json: targets | Explicit stable addresses, optionally exact session_file bindings |
| template.json: review | Lookback, idle observation, note limit and progress file |
| loop.md / loop.prompt_file | Recurring review prompt |
| template.json: loop | Idle-gated per-agent loop, enabled by default |
| template.json: cron | Alternative host cron sending the review prompt; disabled by default |
| progress.json | Independent checkpoints and delivery records, written by the Advisor |

## Prepare and launch

1. Copy the folder from this skill's templates/advisor directory into a new
   user-owned directory (0700). Do not use a watched project's workspace.
   A HOME-installed Codex copy is normally under
   ~/.codex/skills/managing-camc/templates/advisor; use the actual skill path
   for other tools. Keep progress and transcript observations private.
2. Edit template.json and prompt.md. Set targets explicitly, for example:

   ```json
   [
     {"address": "node-a:1234abcd"},
     {"address": "node-b:5678abcd", "session_file": "/verified/exact/session.jsonl"}
   ]
   ```

   Resolve names/ambiguity through existing CAM commands. Verify each source
   belongs to that address/current conversation and is accessible. Do not
   select the newest tool history file or infer access across LSF containers.
   Missing routes or unreadable evidence must be reported, not bypassed.
3. Locate every selected skill. The default three are already bundled with
   CAMC; normal run installs them when necessary. Custom skills must exist
   before launch. Record the resolved paths in the startup prompt. The skills
   list is a reading selection, not a permission boundary or a command to
   download untrusted packages. Report missing skills and request help.
4. Launch normally, substituting the actual workspace, name, tool and selected
   prompt file. For example:

   ```sh
   ~/.cam/camc run --name my-advisor --tool codex \
     --path /private/advisor-workspace \
     --system-file /private/advisor-workspace/prompt.md \
     'Read template.json and initialize per-target progress; do not schedule yourself. Read the selected skills at their resolved paths supplied by setup.'
   ```

   Tool and launcher defaults remain the ordinary run policy. Do not change
   the user's authentication, environment, or permission policy. Follow the
   managing-camc startup flow until phase=started, resolving trust/confirmation
   prompts within the user's authorization. Creation is not successful startup.
5. Use the returned stable Advisor agent ID to register exactly one mode below,
   if enabled. Empty targets, missing skills or failed startup mean no schedule.
   Reject loop.enabled=true together with cron.enabled=true; choose one.
   Both false means manual review via an ordinary message. Do not hand-write
   CAM's loop/cron registry or create another scheduler. Register on the
   Advisor's tmux management node, not its tool's temporary LSF host.

## Loop or cron

Apply the values from template.json using the existing camc-cron-loop skill.
For its default loop settings:

```sh
~/.cam/camc cron add --loop --owner ADVISOR_ID --name advisor-review \
  --every 30m --no-expire --max-attempts 3 \
  --prompt-file /private/advisor-workspace/loop.md
~/.cam/camc cron list --loop --owner ADVISOR_ID
```

The loop dispatches only when the Advisor is alive, started and observed idle.
It cannot guarantee the target tool is idle or that a review will finish.

For the alternative cron settings, render the configured prompt file as one
argv value to the existing host job (shell example below). Use a name unique
on that management node, for example advisor-review-ADVISOR_ID:

```sh
~/.cam/camc cron add --name advisor-review-ADVISOR_ID --every 30m \
  --no-expire --max-attempts 3 --timeout 60 -- \
  ~/.cam/camc msg send ADVISOR_ID --no-wait \
  --text "$(cat /private/advisor-workspace/loop.md)"
~/.cam/camc cron list
```

This job timeout bounds message dispatch, not model review. Unlike a loop,
host cron is not gated by Advisor idle state and can queue review prompts;
prefer the loop unless that behavior is intended. Do not enable both modes.
An unknown add/send outcome requires inspection before any manual retry.

## Edits, health and cleanup

The Advisor re-reads its prompt/config on each wake-up. Changing a schedule,
mode or the registered prompt file does not update the scheduler automatically:
remove the old entry and register the edited one through existing commands.
For changed skill selection, locate those skills and provide their paths.
Do not silently replace an instance with the built-in copy; edit your copy.

Inspect ordinary agent status, its actual progress file, cron/loop list and
runs.jsonl for failed or disabled delivery. An enabled schedule is not proof
of a healthy reviewer. Agent-written checkpoints and send claims are best
effort instructions, not runtime-enforced transaction or recovery guarantees.
No automatic no-change filter skips model turns before a loop wakes it.
Never claim the prior command prototype's tests prove this template's behavior.

Remove the selected schedule before stopping/removing the Advisor:

For host cron, first wait for any in-flight dispatch to finish; removing a job
does not cancel an already running command. Inspect its last run before cleanup.

```sh
~/.cam/camc cron rm --loop --owner ADVISOR_ID advisor-review
# Or, for host cron: ~/.cam/camc cron rm advisor-review-ADVISOR_ID
~/.cam/camc stop ADVISOR_ID
# Optional permanent cleanup: ~/.cam/camc rm ADVISOR_ID
```

Do not stop, reboot or modify watched agents during Advisor cleanup. Keep its
progress file if the same review assignment will be resumed. Delivered
advice, completed review and independently verified repair are separate facts.
