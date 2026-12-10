# CAM — Coding Agent Manager

CAM manages coding-tool sessions locally and across connected machines.
`main` is the integration branch for the command line, Server, TUI, Desktop
(Windows and macOS), and Android client.

| Component | Canonical source | Purpose |
| --- | --- | --- |
| CAMC | `src/camc_pkg/` | Python 3.6+ standalone agent management |
| CAM Server / native core | `components/cam-router/` | Routing, connections and native shared libraries |
| CAM TUI | `components/cam-router/crates/cam-tui/` | Terminal client |
| CAM Desktop | `apps/cam-desktop/` | One Electron application for Windows/macOS |
| CAM Mobile | `apps/cam-mobile/` | Android shell and native transport |
| Shared browser UI | `web/js/shared/` | Browser API and terminal behavior used by clients |
| Tool adapters | `src/cam/adapters/configs/` | Canonical declarative tool policies |
| Built-in skills | `src/camc_pkg/skills/` | Canonical skill text embedded into releases |
| Advisor | `components/advisor/` | Optional independent assistant and health loop |

Existing source paths remain stable during integration. Generated distributions
are build outputs, never another editable source. The older `src/cam/` entry
points remain available for compatibility.

## Build and try CAMC

```sh
python3 scripts/build_artifacts.py
./dist/camc version
./dist/camc run -t claude --tool-launcher none
./dist/camc list
```

Install tmux and the coding tool separately. Standalone CAMC needs Python 3.6+
and the standard library; the older full Python application has its separate
requirements in `pyproject.toml`. No company network, shared installation path,
or provider credential is assumed.

Local launch is the default. SSH nodes, remote authentication and API providers
are explicitly configured by the user. API keys belong in private user files
or environment variables, never in this repository. API profiles start disabled
until the user configures and verifies their own endpoint.

For LSF, use a custom launcher prefix or explicitly configure the automatic
launcher. See [portable launcher configuration](docs/portable-launchers.md).

## Clients and development

- Desktop: `cd apps/cam-desktop && npm ci && npm run dev`.
  Prepare matching CLI/Server resources and build `extensions/vendor/cam-assist`
  with `npm ci && npm run build` before building an installer. Skill Manager
  is optional and is installed separately. Windows and macOS
  use the same application sources with platform-specific packaging.
- TUI and Server: see [the Rust workspace](components/cam-router/README.md).
- Android: see [the build notes](apps/cam-mobile/AGENTS.md); provide your own
  signing credentials through `CAM_MOBILE_KEYSTORE_PASSWORD`.
- Advisor SDK engines are generated from pinned profiles using its build
  script; prebuilt third-party engine bundles are not source-controlled.

Run `python3 scripts/check_public_tree.py` before publishing. See
[repository boundaries and integration](docs/development/repository.md).
