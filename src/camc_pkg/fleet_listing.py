"""Local-first agent discovery through the user's local CAM Server (Python 3.6)."""

import json
import socket
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from camc_pkg.server_client import CamServerConnection
from camc_pkg.server_protocol import cam_message_expiry


def _public_agent(value):
    """Directory output never copies a remote task's env, tokens or prompt."""
    task = value.get("task") if isinstance(value.get("task"), dict) else value
    return dict({key: value.get(key) for key in
                 ("id", "status", "state", "phase", "hostname", "updated_at")},
                task={key: task.get(key) for key in ("name", "tool", "tags")})


def _cached_agent(row, records):
    # Shared Home is only an enrichment cache, never proof of reachability.
    # A scoped directory row must exist first, and its owning host must match.
    aliases = row.get("aliases", []) + [row.get("node", "")]
    hosts = {alias.split(".", 1)[0] for alias in aliases if isinstance(alias, str) and alias}
    return next((a for a in records if a.get("id") == row["agent_id"]
                 and a.get("hostname") and a["hostname"].split(".", 1)[0] in hosts), None)


def _directory_agent(row):
    """Use a complete public snapshot without starting a remote SDK operation."""
    summary = row.get("summary")
    if not isinstance(summary, dict) or type(summary.get("version")) is not int or summary["version"] != 1:
        return None
    observed = summary.get("observed_at")
    if type(observed) is not int or observed <= 0 or not -5 <= time.time() - observed <= 3600:
        return None
    for key, limit in (("tool", 128), ("state", 64), ("phase", 64), ("hostname", 256)):
        if key not in summary:
            return None
        value = summary[key]
        if value is not None and (not isinstance(value, str) or len(value.encode("utf-8")) > limit):
            return None
    if "tags" not in summary:
        return None
    tags = summary["tags"]
    if tags is not None and (not isinstance(tags, list) or len(tags) > 64 or any(
            not isinstance(tag, str) or len(tag.encode("utf-8")) > 128 for tag in tags)):
        return None
    if any(not isinstance(row.get(key), str) or len(row[key].encode("utf-8")) > 256
           for key in ("name", "status")):
        return None
    return _public_agent(dict(id=row["agent_id"], status=row["status"],
                              state=summary["state"], phase=summary["phase"],
                              hostname=summary["hostname"],
                              task={"name": row["name"], "tool": summary["tool"], "tags": tags}))


def _remote_agent(endpoint, row, records, deadline):
    value = _directory_agent(row)
    if value is not None:
        value.update(node_id=row["node_id"], node=row.get("node") or row["node_id"],
                     address="%s:%s" % (row.get("node") or row["node_id"], row["agent_id"]),
                     metadata_source="directory", observed_at=row["summary"]["observed_at"])
        return value, None
    value = _cached_agent(row, records)
    cached = value is not None
    problem = None
    if value is None and time.monotonic() < deadline:
        try:
            with CamServerConnection(endpoint, min(5, max(.1, deadline - time.monotonic()))) as server:
                request = {"type": "message", "version": 1, "message_id": uuid.uuid4().hex,
                           "source": {"node_id": server.node_id},
                           "target": {"node_id": row["node_id"], "agent_id": row["agent_id"]},
                           "operation": "agent.status", "payload": {"args": {"agent_id": row["agent_id"], "json": True}},
                           "expires_at": cam_message_expiry(10)}
                out, unused, code = server.submit(request)
                if code:
                    raise ValueError("status unavailable")
                value = json.loads(out)
                if not isinstance(value, dict) or value.get("id") != row["agent_id"]:
                    raise ValueError("invalid status identity")
        except (OSError, ValueError) as exc:
            problem = str(exc)
    elif value is None:
        problem = "metadata deadline exceeded"
    value = _public_agent(value or {"id": row["agent_id"], "name": row.get("name"),
                                    "status": row.get("status") or "unknown"})
    for key in ("name", "status"):
        if isinstance(row.get(key), str) and row[key]:
            if key == "name":
                value["task"]["name"] = row[key]
            else:
                value[key] = row[key]
    value.update(node_id=row["node_id"], node=row.get("node") or row["node_id"],
                 address="%s:%s" % (row.get("node") or row["node_id"], row["agent_id"]),
                 metadata_source="shared-registry" if cached else "remote-status")
    if problem:
        value["metadata_source"] = "directory"
    return value, problem


def list_agents(args, endpoint):
    from camc_pkg.cli import (_agent_to_cam_json, _compute_updated_at, _is_same_host,
                              _sort_agents_by_updated_at, _tf, _want_json)
    from camc_pkg.storage import AgentStore
    from camc_pkg.formatters import print_table

    records = AgentStore().list()
    hostname = socket.gethostname()
    if isinstance(endpoint, dict):
        from camc_pkg.server_client import cam_server_connection_config
        hostname = cam_server_connection_config(endpoint)['host']
    local = [a for a in records if _is_same_host(a.get("hostname"), hostname)]
    limit = 0 if getattr(args, "fleet_all", False) else getattr(args, "last", 50)

    def selected(values):
        values = [a for a in values
                  if (not args.status or a.get("status") == args.status)
                  and (not args.tag or args.tag in (_tf(a, "tags") or []))]
        return values[:limit] if limit > 0 else values

    recency = {id(a): _compute_updated_at(a) or "" for a in local}
    local = selected(_sort_agents_by_updated_at(local, lambda a: recency[id(a)]))
    local = [dict(_agent_to_cam_json(a, _updated_at_override=recency[id(a)]),
                  node=hostname.split(".", 1)[0], address=a["id"]) for a in local]

    def show(values, title):
        rows = [[a["id"], _tf(a, "name") or "?", _tf(a, "tool") or "?",
                 a.get("status") or "unknown", a.get("state") or "-",
                 a["node"]] for a in values]
        print_table(["ID", "NAME", "TOOL", "STATUS", "STATE", "NODE"], rows,
                    title=title, no_truncate_cols={0, 1, 5})
        sys.stdout.flush()

    if not _want_json(args):
        if local:
            show(local, "Local agents")
        else:
            print("No local agents.", flush=True)
    remote = []
    try:
        with CamServerConnection(endpoint, 4) as server:
            directory = server.discover()
            own_node = server.node_id
        rows, seen = [], set()
        for row in directory["agents"]:
            key = (row["node_id"], row["agent_id"])
            if row["node_id"] != own_node and key not in seen:
                rows.append(row)
                seen.add(key)
        # Allow bounded waves of routed reads on slower Nodes; local rows have
        # already been flushed and only read-only metadata uses this budget.
        deadline = time.monotonic() + 15
        with ThreadPoolExecutor(max_workers=4) as pool:
            enriched = list(pool.map(lambda row: _remote_agent(endpoint, row, records, deadline), rows))
        remote = sorted((a for a, unused in enriched),
                        key=lambda a: (a["node"], _tf(a, "name") or "", a["id"]))
        incomplete = sum(bool(problem) for unused, problem in enriched)
        if not directory.get("complete", False):
            sys.stderr.write("camc: remote directory is partial (%d unreachable Nodes, %d unavailable Clients, %d legacy Clients)\n" %
                             (len(directory.get("unreachable_nodes", [])), len(directory.get("unavailable_clients", [])), len(directory.get("legacy_clients", []))))
        if incomplete:
            sys.stderr.write("camc: %d agents listed with directory metadata only\n" % incomplete)
        total = len(remote)
        remote = selected(remote)
        if total > len(remote) and not args.status and not args.tag:
            sys.stderr.write("camc: showing %d/%d remote agents; use --all for every row\n" % (len(remote), total))
    except (OSError, ValueError) as exc:
        sys.stderr.write("camc: remote discovery unavailable: %s; local results retained\n" % exc)
    if _want_json(args):
        print(json.dumps(local + remote, indent=2))
    elif remote:
        show(remote, "Remote agents")
    else:
        print("No remote agents discovered.")
