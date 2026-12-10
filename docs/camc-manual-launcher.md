# Restoring an agent in pane 0

After a tool fails or is stopped, run `camc launcher` in its retained pane 0.
From another terminal on the owning Node use `camc launcher --agent ID`.
No new agent name, tool, workdir, launcher step or manual-mode flag is needed.
`camc launcher use` has been removed. `camc launcher inspect [--agent ID]`
remains read-only; it never connects, submits, saves a project or starts tools.

`camc status AGENT` also shows launch details. `Launcher` is the requested
mode; `Launch via` is the recorded transport (`direct`, `battach`, `ssh`,
`qsub`, `local`, or `custom`). `Launch host` is the tmux-owning management
host, `Tool host` is the selected execution host, and `Submit host` is the
LSF allocation's original submission host, which can differ when reusing it.
`LSF job`, physical `Queue`, `Virtual queue` (the qsub queue name), and
`Service class` describe the allocation. An allocation created through qsub
and then attached shows `Launch via: battach` plus `Allocation: new shell via
qsub`; a reused background request shows `reused shell`.

`camc --json status AGENT` includes the same facts in an additive `launcher`
object. Actual-start receipts override the initial candidate after fallback.
SSH is a host shell and does not claim membership in the job used to discover
that host; SSH/local clear allocation fields. Missing older metadata remains
unknown rather than querying LSF or inferring a queue. These are recorded
launch facts, not a live scheduler-status check. No scheduler calls or new
polling are added to status/list. Existing running agents are not restarted;
complete fallback receipts are produced by subsequent launches. Only selected
metadata fields are exposed; commands, environment and credentials are excluded.

Recovery reads the saved tool/name/workspace, explicit environment overrides,
tool arguments, launcher choice, explicit autorun choice, API profile and isolation policy. It starts a fresh tool
conversation with the same agent ID in the same pane; other terminal panes
remain. It does not replay the original task. Existing API compatibility
restrictions remain in effect. Local `none` does not inject permission flags;
launcher-managed paths default to native autorun. Run/reboot `--autorun` or
`--no-autorun` overrides and persists that choice for recovery. Missing saved credentials/settings fail
explicitly rather than silently changing the launch.

New run/reboot startup commands in shell history use `camc launcher --agent ID`.
After tool exit or failed startup, press Up then Enter in the same pane 0 to
run that command again. Legacy `_launch_worker ID` history entries also delegate
to this recovery entry when explicitly rerun in their own pane 0. Outside that
pane, a consumed worker request remains unavailable. An active tool or ambiguous
startup is never replaced by replay.

First launch preserves the complete pending request. Explicit launcher choices
(`auto`, `none`, or custom prefixes) are preserved on recovery and reboot. When
the user omitted `--tool-launcher`, save `null` rather than the resolved default:
run, reboot and recovery resolve the current default each time. The default
is now `none` on every host, including site-specific hosts, without environment or
LSF discovery. A legacy manual wait uses that default. Saved explicit auto or
custom settings still win and must be reviewed during the FARM pause through
2027-01-04 inclusive. Expiration does not automatically restore auto. `none`
means this host; it does not move a tool out of an existing LSF allocation.

When the selected launcher is `auto`, preparation uses the normal chain:

```
verified current allocation -> battach -> SSH -> qsub -> local (none)
```

For site-specific-managed execution the actual target must be Rocky Linux 8.9 with
glibc 2.28. Self checks its actual current namespace. Known legacy-container jobs are
excluded from battach, while their hosts remain independent SSH candidates.
Battach probes inside the job; SSH probes the host. Both verify the target
runtime before tool resolution, then recheck at actual execution. Qsub keeps
`interactive_16g`, `--qsla autorun`, `-m linux8`, `-app example-container`
and `-app affinity -Is`; it checks the actual runtime after dispatch, before
writing a tool-start receipt. Queue time has no startup deadline. Failed
checks advance auto before the tool starts. If every remote step fails before
tool startup, auto falls back to local `none`, with the local executable and
environment. The remote Rocky/glibc check does not apply to this local step.
If the tool started remotely and then exited, return its result without
starting another copy locally. Explicit local/custom/manual selections retain
their existing behavior. The same policy applies to run, reboot and recovery.

A user-approved restart still requires proof that pane 0 is an empty shell,
with no active tool/worker or ambiguous pending request. Selection is atomic
and tied to the launch generation; duplicate/concurrent restarts are refused.
`camc stop` retains an empty shell. When tmux itself is missing, use reboot.
Use the public `camc launcher` entry for new commands; legacy history is accepted
only through the same pane-0 recovery guards.
A returned launcher command means dispatch, not proof of a ready tool: follow
startup through `alive/started`, or report the submitted/queued job or concrete
failure. Existing running agents keep their original execution environment
until explicitly restarted; installing a new CLI does not migrate them.
