# Removing a Node

Removing a Node in Mobile or Desktop removes its connection/context records
and the associated agent mirrors from that client's Hub store. It does not
run SSH, `camc rm`, stop/kill an agent, terminate tmux, or remove the remote
registry, sessions, or workspace. Re-adding and syncing the Node discovers
its agents again. Other clients keep their own connections and lists.

The shared Nodes screen and the older Mobile machines screen both use
`DELETE /api/contexts/:id/local`. This authenticated operation updates the
local store only, matching stamped agents by host, user and SSH port. Legacy
rows without a stamped endpoint are matched through their context name.
Using the context ID prevents name-based selection of the wrong connection.
Host metadata is removed only after all its context removals succeed.

An older Hub does not implement this route and returns an error. The UI
reports the failure and does not retry through the remote agent removal API.
Offline remote hosts do not prevent local removal.

Explicit agent deletion and the separate **Delete Context** action keep their
existing behavior. Delete Context still warns about remote agent cleanup;
it is not the same operation as removing a Node.

## Verification (2026-12-06)

- `apps/cam-desktop/test/node-removal.test.cjs`: real temporary Hub HTTP,
  bearer authentication, offline endpoint success, persisted local removal,
  same agent ID on different hosts/users/ports, no SSH calls, repeat removal,
  and executable shared click-handler success/unsupported-Hub paths.
- `apps/cam-mobile/test/lockrepro/run-node-removal.sh <org.json.jar>`:
  actual Direct Hub Java sources compiled with Android stubs; authentication,
  unknown routes, persisted local removal, endpoint isolation, offline
  endpoint success and repeat removal. Eight cases passed.
- Nodes form regression: 58 assertions passed. Extension navigation:
  75 assertions passed. JavaScript syntax and tracked diff checks passed.

These are source/Hub tests. No APK or MSI has been built or installed for
this change, and no production Node, agent, session or server was removed.
Mobile source version is 2.5.0; installed older applications retain their
existing behavior until updated.
