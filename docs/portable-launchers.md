# Portable launchers

`none` launches locally and is the default on every machine. Custom launcher
prefixes are literal argv parsed with shlex; `{command}` may appear once as a
standalone argument, or CAMC appends the tool command.

```sh
camc run -t claude --tool-launcher none
camc run -t codex --tool-launcher 'ssh -tt user@compute.example.org'
camc run -t pi --tool-launcher 'bsub -q interactive -n 4 -Is'
```

Automatic LSF reuse retains the verified current allocation → battach → SSH →
submission → local chain. It never registers or changes a project implicitly.
Only explicitly requested remote/autorun paths enable the tool's autorun flags;
ordinary local fallback retains the local policy.

Before automatic submission, set `CAMC_LSF_QUEUE` to an actual queue on your
cluster. `CAMC_LSF_SUBMIT_BIN` defaults to `bsub` (then a PATH `qsub` fallback).
Use `CAMC_LSF_SERVICE_CLASS` and `CAMC_LSF_EXTRA_ARGS` only when appropriate for
your scheduler. Extra arguments are parsed into argv, not evaluated as shell.
`CAMC_LSF_QUEUE_16G`, `32G`, `64G`, and `128G` may override queues per memory
class. Resource presets preserve their core/memory request; each site's LSF
memory accounting and scheduling policy must be verified by its operator.
Without a configured queue, auto cannot submit and continues to local fallback.

Reuse verifies the `autorun` service class by default. Set
`CAMC_LSF_SERVICE_CLASS` consistently on the management process to select
another service class. This is independent of the queue name.

An optional explicit `CAMC_PROJECT_WRAPPER` executable may implement
`resolve_validate` and `run PROJECT COMMAND ...`; `CAMC_LSF_PROJECT` can select
its project. No wrapper is required. Unknown or failed project resolution fails
closed for submission. Registration is always the operator's responsibility.
A strict Rocky runtime check is an opt-in compatibility policy through
`CAMC_LAUNCHER_REQUIRE_ROCKY89=1`, not a portable default.
