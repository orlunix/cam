# CAM Server and terminal client

`cam-server` is the per-user, per-machine service. It routes authenticated
requests and supervises an SDK worker. `cam-tui` and its `cam-clientd` daemon
are clients; `cam-forwarder` is a reference forwarding client for tests and
embedding. Shared protocol and relay code lives in this Rust workspace.

## Build

From the repository root:

```sh
cargo build --locked --manifest-path components/cam-router/Cargo.toml -p cam-server -p cam-tui --bins
cargo test --locked --manifest-path components/cam-router/Cargo.toml -p cam-server -p cam-tui -p cam-core --lib
python3 scripts/build_artifacts.py
```

For distribution, install the Rust musl target and a matching musl C compiler,
then run `sh components/cam-router/scripts/build-linux.sh x86_64` (or
`aarch64` on that CPU). This packages one generated Python CAMC and its matching
SDK with the static router. It verifies source fingerprints and checksums.
Signing, cross-account installation and device tests are separate release gates.

The normal package uses the canonical Python 3.6+ CAMC/SDK. A staged native
`camc-rs` rewrite remains in this workspace for development; it is **not the
release CLI**. Its all-target parity suite currently includes failures against
newer Python API, launcher and removed legacy-interface behavior. Do not ship it
as a replacement based only on passing Server/TUI library tests. Run the full
workspace suite when working on that migration and keep its failures visible.

## Connections and configuration

Use explicit SSH Nodes and owner-controlled authentication. Default group
peering requires `CAM_DEFAULT_PEERING=1` on every participating Server; hostname
families and corporate domains confer no trust. See
[peering](../../docs/cam-default-peering-spec.md),
[Server lifecycle](../../docs/cam-server-lifecycle-spec.md), and
[TUI design](../../docs/cam-tui-v0.1.md).

Local CAMC launch is the default. LSF auto submission needs the operator's
queue configuration; see [portable launchers](../../docs/portable-launchers.md).
Credentials, runtime registries and deployment-specific overrides remain outside
this repository. Generated bundles/installers are not committed source.
