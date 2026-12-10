# Standalone CAM Server setup with Python 3.6

`src/camc_pkg/server_setup.py` is one copyable Python file.
It uses only the Python standard library, supports Linux Python 3.6+, and does
not need CAM TUI, cam-clientd, pip, a virtualenv, or a source checkout. It is a
local Server installation/startup entry point also used by Python camc 1.2.213+.
Existing Client calls with one JSON request argument remain supported.

See the [CAM Server Spec](cam-server-spec.md) for the current component roles,
Node management, LSF/TLS access, queue policy and release requirements. Versioned
kit details below describe the original standalone release.

The old `components/cam-router/scripts/server_setup.py` path is a checkout
compatibility wrapper. Copy the canonical source above or the full file in
the release kit when deploying without a checkout.

The script manages the existing static CAM Server; it does not replace the
Server implementation. First installation needs a matching Linux CPU release
bundle and its manifest. Python compatibility alone does not make an x86_64
Server executable run on ARM, Windows or macOS. The prepared kit currently
contains the Linux x86_64 Server 0.1.10 and Python camc/SDK 1.2.213.

## Run

With Python camc 1.2.213+ the same service policy is available as:

```sh
camc server                    # default: start
camc server status --json
camc server stop
```

First installation discovers a matching bundle beside the resolved camc
executable; `--bundle` and `--config` are also supported. Startup is explicit:
ordinary agent commands do not start a Server. `camc tunnel` and its keeper
are retired; existing machine configuration and mailboxes are preserved
without replaying queued requests. Current releases also provide
`camc node add HOST --name SHORT` and `camc node sync SHORT` through the matching
Client daemon, without a TUI window. The standalone Python file manages the
local Server only; it does not itself establish forwarding connections.

Copy these three files to a directory readable by the intended user:

```text
server_setup.py
cam-server.bundle
cam-server.bundle.json
```

The ready-to-copy kit is in `dist/cam-server-setup/`. Run as the actual user,
without sudo. No account name, hostname, internal Node ID or existing config
needs to be entered:

```sh
python3.6 server_setup.py
python3.6 server_setup.py status
python3.6 server_setup.py stop
```

No action means `start`. `python3` also works when it is Python 3.6 or newer.
Use `--bundle /path/to/cam-server.bundle` when release data is elsewhere.
An optional `--config /path/to/config.json` selects an existing custom config.
Do not share another user's config or credentials to initialize a new user.

After the first installation, starts can reuse the saved release bundle, so
the Python file can be called from any directory. Repeated starts reuse a
healthy process; stop/start retains the same Node identity and configuration.
Closing the invoking shell does not stop the background Server. No boot,
login, cron or automatic-update task is installed.

`--json` emits a credential-free receipt with `running`, `pid`, `hostname`,
`config`, `socket`, `node_id` and the running `server_version`. Exit codes are
0 for success, 2 for an error, and 3 for `status` when not running. Human errors
go to stderr. Merely querying status does not create configuration directories.

## User and host isolation

Paths are derived from the effective user's HOME, XDG config location,
hostname and UID:

```text
~/.config/cam-server/<hostname>.json
~/.cam/server/releases/<Linux-CPU-target>/<version-and-digest>/
~/.cam/server/service-<hostname>.json
~/.cam/server/logs/<hostname>.log
~/.local/bin/cam-server
```

New socket/database runtime is on local `/tmp`, namespaced by UID and stable
Node identity. Existing runtime, backend Python, peers, grants and identity
are retained. Each machine/user still has one production Server; another
configuration cannot bypass that singleton restriction. Other users get their
own service and private credentials, even on the same machine.

The script validates the bundle hash, lengths, CPU target, member paths and
component versions. Releases use private directories and atomic executable
links. Existing configuration/process identity checks and rollback are reused.
Unknown existing Server/camc versions fail instead of being treated as missing;
same/newer versions are retained. Setup calls through this file share one
Home-level lock, including across NFS-shared hosts. Other installed clients
with older independent deployment implementations do not automatically gain
this lock or failure policy.

`stop` signals only a verified same-user Server process with the exact config
and process start identity. It does not stop tmux, agents or monitors. Existing
Clients disconnect until the Server starts again.

Starting a Server does not discover remote machines or establish cross-machine
forwarding by itself. Existing TUI/Client connection and authorization flows
continue to supply those routes.

## Verification

The standalone regression suite uses only the Python standard library and
disposable Homes. Real protocol/lifecycle cases use the explicit test-node
fixture so they do not compete with the owner's running production Server.

```sh
CAM_SETUP_TEST_BUNDLE=/release/cam-server.bundle \
CAM_SETUP_TEST_SERVER=/release/cam-server \
CAM_SETUP_TEST_NODE=/test-build/examples/router_test_node \
python3.6 components/cam-router/tests/test_server_setup_standalone.py
```

Without these fixture paths, tests needing real processes are explicitly
skipped; a version or help check is not reported as a real startup test.
No production services need to be stopped to make the tests pass.
