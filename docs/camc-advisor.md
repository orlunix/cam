# Advisor as an editable agent template

Advisor is an ordinary CAM agent created from a template. It adds no command,
subcommand, CLI flag, runtime module or scheduler. It can watch one or multiple
explicitly selected agents and keeps independent incremental progress in its
own private workspace.

The separately requested per-Node SDK health-checking Agent (2026-11-28) is
specified in [CAM Server health Advisor](cam-server-health-advisor-spec.md).
That planned service checks the local Server, monitors and all locally owned
agents; it is not implemented by this ordinary-agent template.
The 2026-11-30 implementation lives in the independent
[Advisor component](../components/advisor/README.md), outside CAMC and the Server
bundle. It uses an SDK event loop with optional CAMC/Cron mutual liveness. It remains separate from this optional task-review template;
ordinary-agent prompting is not the per-Server health service's mechanism.

The built-in bundle lives at
[src/camc_pkg/skills/managing-camc/templates/advisor](../src/camc_pkg/skills/managing-camc/templates/advisor/README.md).
It ships through the existing skills installation. Copy it before editing:

| Configuration | Editable source |
| --- | --- |
| Role / investigation and delivery rules | prompt.md |
| Skills to read | template.json: skills |
| Watched addresses and optional exact session files | template.json: targets |
| Incremental checkpoints and delivery records | progress.json |
| Recurring review text | loop.md |
| Idle-gated prompt loop | template.json: loop |
| Alternative host cron job | template.json: cron |

The setup agent reads this recipe, locates the selected skills, launches via
`~/.cam/camc run --system-file`, supervises the returned agent through started,
and applies exactly one enabled schedule with the existing cron commands.
CAMC does not parse template.json automatically. Both modes disabled means a
manual message starts a review. Both enabled is a setup error. No targets or
missing prerequisites mean no schedule is created.

See the [template README](../src/camc_pkg/skills/managing-camc/templates/advisor/README.md)
for launch, edits, health inspection and cleanup commands. The loop is the
default because it respects the reviewer's observed idle state. Host cron sends
on its schedule and may queue prompts while the reviewer is busy.

The Advisor reads exact session history when bound and accessible, otherwise
uses a labeled terminal capture. It must not guess the newest tool history.
Missing routes/evidence are reported per target so healthy targets can proceed.
Instructions require sparse evidence-based advice, independent checkpoints,
respect for human pauses and no automatic retries of uncertain sends. These
are agent-executed rules, not a runtime-enforced transaction protocol or OS
sandbox. Sending a message, finishing a review and fixing a Worker are separate
facts. A periodic loop still wakes the model when there is no new content.

The previous unreleased command-based prototype has been removed. Its 391
passing tests and ten real Codex decision probes are historical evidence about
that prototype, not proof of this template's end-to-end model behavior.
[Historical record](testing/camc-advisor-20261106.md).
[Template verification](testing/camc-advisor-template-20261106.md).
[Evaluation plan](camc-advisor-evaluation.md).

The template now has 36 matched real-Codex main trials plus 12 pilot trials.
All arms passed the small-task acceptance suite; no success-rate or speed
benefit was demonstrated, while input usage increased.
[Quantitative results](testing/camc-advisor-ab-20261106.md).

OMP-derived role text retains the pinned revision and MIT notice in the bundle.
No OMP runtime, SDK, hooks, dependency or extra daemon is added. No install,
production watch list, release, commit or push is implied by these source edits.
