# Repository integration and ownership

`main` is the common baseline. Desktop Windows/macOS share one source tree;
Mobile has its own native transport while sharing browser modules. Rust crates
share their existing workspace. Preserve these buildable boundaries before any
mechanical source moves.

Canonical sources are listed in the root README. Single-file CAMC, packaged
Server/SDK bundles, client resources, installed skills and Advisor engines are
generated outputs. Never edit their copies independently. Build client resources
from the same source revision and verify their manifests/checksums. Client update
guards must continue to reject downgrades and same-version content mismatches.

The publication baseline starts fresh without older commit parents. Old branches
and tags are outside that baseline and are not made safe merely by cleaning
`main`. Do not delete recovery refs or rewrite their histories implicitly. New
features should use short-lived branches and reviewable commits; squash a feature
batch when merging if that improves its review and rollback boundary.

Private logs, sessions, screenshots, deployment hosts, signing material, user
configuration, old artifacts and personal recovery scripts are excluded. Example
addresses and paths describe hypothetical deployments. Run the publication check
and component tests before pushing. Scan results supplement review; they do not
prove the absence of every possible secret.

Keep the Python 3.6 standalone path and wire contracts compatible. Independently
implemented Rust, Python, Java and JavaScript adapters must share contract
fixtures. Do not introduce a cross-platform runtime dependency just to share
source text. Connection/auth changes require tests using packaged Electron;
Android layout and input changes require device verification before release.

Packaging/installing a new binary does not repair already running services or
agents. Report source tests, packaged tests, deployment and live recovery
separately. This source integration is not an installer release.
