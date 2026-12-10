"""Versioned OV host contract; querying it never initializes agent services."""

import json
import sys


def agent_identity_environment(agent_id, owner_hostname):
    """Identify the owning CAM Node, independently of the tool's execution host."""
    return {"CAMC_AGENT_ID": str(agent_id),
            "CAMC_AGENT_ADDRESS": "%s:%s" % (owner_hostname, agent_id)}


def ov_host_description(version=None):
    if version is None:
        from camc_pkg import __version__
        version = __version__
    unset = ["TMUX", "TMUX_PANE", "CAMC_TMUX_SESSION", "CAMC_AGENT_ID",
             "CAMC_AGENT_NAME", "CAMC_AGENT_ADDRESS", "CAMC_AGENT_LAUNCH_ID",
             "CAMC_MESSAGE_MAILBOX", "CAMC_MESSAGE_WORKER"]
    state_map = {"idle": "idle", "running": "busy", "stopped": "unknown",
                 "failed": "unknown", "killed": "unknown"}

    def variant(name, detect, target, pick, node, match):
        query = ["camc", "--json", "status", target]
        return {
            "variant": name, "detect": {"env": detect}, "node": node,
            "verify": {"cmd": query, "pick": pick, "match_any": match},
            "state": {"cmd": query, "pick": "state", "map": dict(state_map)},
            "deliver": {
                "cmd": ["camc", "msg", "send", target, "--no-wait", "--text", "{line}"],
                "env_unset": list(unset), "queues": True,
                "pick": {"msg_id": "re:MSG_ID=([0-9a-f]+)"},
            },
        }

    # Prefer the owning Node's address: TMUX on a reused allocation may belong
    # to its original submitter, rather than this remotely launched agent.
    addressed = variant(
        "address", {"CAMC_AGENT_ADDRESS":
                    r"^(?<address>(?<cam_node>[A-Za-z0-9][A-Za-z0-9_.-]*):(?<id>[A-Za-z0-9_-]{1,128}))(?![\s\S])"},
        "{address}", "$json", "{cam_node}", {"id": "{id}"})
    tmux = variant(
        "tmux", {"TMUX": r"^(?<tmux_socket>/[^,]*/cam-(?<id>[A-Za-z0-9_-]{1,128})\.sock),"},
        "{id}", "$json", "{hostname}", {"tmux_socket": "{tmux_socket}"})
    return {
        "schema": "ov-host/1", "name": "camc", "camc_version": version,
        "paths": {"camc": ["~/.cam/camc", "~/.local/bin/camc", "~/bin/camc"]},
        "timeout_ms": 15000,
        "identity_env": {"id": "CAMC_AGENT_ID", "address": "CAMC_AGENT_ADDRESS"},
        "variants": [addressed, tmux],
    }


def early_ov_host_main(argv=None, version=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if "ov-host" not in args:
        return None
    index = args.index("ov-host")
    if (any(arg not in ("--json", "--verbose", "-v") for arg in args[:index])
            or args[index + 1:] not in ([], ["--json"])):
        return None  # Preserve argparse help and error handling.
    print(json.dumps(ov_host_description(version), indent=2))
    return 0
