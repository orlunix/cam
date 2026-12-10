# Explicit default peering

Servers use configured peers and authenticated management connections. There
is no hostname/domain-based automatic trust. Optional group synchronization
requires `CAM_DEFAULT_PEERING=1` in each participating Server's environment;
it is disabled by default. Restart that Server after changing this setting.

With this operator opt-in, a connected Client may synchronize its authenticated
Node identities through `node.peers.sync`. Each snapshot must include the
receiving Server's own identity. Conflicting Node/hostname mappings, invalid
identities, unowned state and oversized snapshots are rejected. Existing
explicit operation grants continue to take precedence.

`cam-tui rpc node.sync '{}'` refreshes this optional membership. It does not
install software. Scoped `node.sync` with a Node ID performs software/status
synchronization. `health.default_peers` reports membership and errors.
A forwarding Client must remain connected to both ends; membership alone
creates no network transport. Routing and credential policies remain explicit.
