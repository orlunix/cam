# Main baseline integration validation

The common source baseline integrates CAMC, Server/TUI, Windows/macOS Desktop,
Android and Advisor. The baseline commit has no older commit parents. Existing
branches and tags retain their original history and are outside this cleaning.
No repository visibility change, old-ref deletion, installer release or live
service deployment is part of this integration.

## Canonical sources and portability

- Python CAMC and its SDK remain the shipped implementation. Generate the CLI
  from `src/camc_pkg`; embed the same sources in the Server bundle.
- Desktop platform packages share source. Their CI builds one canonical
  CLI/Server resource set and verifies checksums before staging it.
- Built-in skills have one source under `src/camc_pkg/skills`. Optional and
  developer skills are separate. Assistant engines are rebuilt from lockfiles.
- Deployment hosts, private paths, operational reports, screenshots, credentials,
  signing passwords and stale bundles are excluded. LSF/project/queue setup is
  operator configuration. Default local launch performs no scheduler discovery.
- Group peering is an explicit operator opt-in rather than hostname-based trust.

## Executed checks

| Check | Result |
| --- | --- |
| Python API, launcher, runtime, release/publication regressions | 468 passed, 2 optional Pi tests skipped |
| Installed Pi adapter two-turn offline replay | 2 passed separately |
| Actual Python 3.6 launcher/Pi/standalone proxy tests | 45 passed, 2 optional Pi tests skipped |
| Standalone CLI socket-level proxy tests | 15 passed |
| Extracted packaged SDK socket tests on Python 3.6 | 15 passed |
| Server, TUI and shared core library unit tests | 146 passed |
| Desktop/Mobile terminal, updater, forwarding/onboarding Node tests | 37 runner tests passed; embedded assertion suites also passed |
| Real Mobile Java/JSch through isolated SSH/tmux | 4 passed: detach, delayed exit status, network loss, remote error |
| Mobile native first-screen buffer and narrow grids | passed |
| Candidate publication scan | no findings in the staged source baseline |

CLI/SDK source verification checked all 33 fingerprinted modules and explicitly
required API proxy, API resolver, launcher and runtime environment sources. The
SDK archive for these checks used an existing static router 0.1.7 as a packaging
fixture; it is not a new Server release. The tested standalone CLI checksum is
`686699d4f700b6955a9c1d3f07a3bab8be11204d8b518365091ea3d37310393d`.
Generated binaries/bundles and private build logs are outside the source tree.

## Remaining migration and platform checks

The all-target Rust migration suite was attempted. Native CAMC parity failures
remain in API policy/runtime, removed legacy tunnel interfaces, launcher policy,
resource assumptions and CLI grammar. A long-running native session test was
stopped with its disposable test processes. These results do not block the
Python CLI path, and do not establish native CAMC replacement readiness. CI
keeps a visible, nonblocking native CLI migration job; production service/library
checks remain blocking. The native CLI is excluded from normal Linux packages.

Windows/macOS installers, packaged Electron SSH behavior and an Android APK on
real devices were not validated here. The additional full Mobile updater JVM
harness requires a compatible JDK 17+; this host's available JDK 22 binary is for
another CPU architecture. Existing Java 8 was sufficient for the terminal tests.
