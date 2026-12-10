"""Isolated protocol/CLI tests; no user agent, SSH session or job is touched."""

import contextlib
import copy
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import pytest

from camc_pkg.server_protocol import (
    CAM_AGENT_OPERATIONS, CamProtocolError, cam_encode_frame,
    cam_message_expiry, cam_operation_result, cam_read_frame,
    validate_cam_message,
)


ROOT = Path(__file__).resolve().parents[1]


def message(operation="agent.capture", args=None):
    return {"version": 1, "type": "message", "message_id": "request-1",
            "source": {"node_id": "node-a"},
            "target": {"node_id": "node-b", "agent_id": "beefcafe"},
            "operation": operation, "payload": {"args": args or {}},
            "expires_at": cam_message_expiry(60)}


@pytest.fixture
def ipc(tmp_path):
    # Keep AF_UNIX paths below the platform's 108-byte limit.
    with tempfile.TemporaryDirectory(prefix="cam-ipc-") as directory:
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    hello = cam_read_frame(self.rfile)
                    assert hello == {"type": "hello", "version": 1, "role": "camc"}
                    self.wfile.write(cam_encode_frame({"type": "hello", "version": 1, "node_id": "node-a"}))
                    while True:
                        frame = cam_read_frame(self.rfile)
                        if frame["type"] == "resolve":
                            self.server.resolutions.append(frame)
                            self.wfile.write(cam_encode_frame(self.server.resolve_answer or
                                {"type": "resolved", "node_id": "node-b",
                                 "agent_id": self.server.agent_id if frame["agent"] else None}))
                            continue
                        if frame["type"] == "discover":
                            self.server.discoveries.append(frame)
                            time.sleep(self.server.directory_delay)
                            self.wfile.write(cam_encode_frame(self.server.directory))
                            continue
                        self.server.messages.append(frame)
                        if frame["type"] == "publish":
                            self.wfile.write(cam_encode_frame({"type": "accepted", "message_id": frame["message"]["message_id"]}))
                            break
                        answer = self.server.respond(frame)
                        for response in answer if isinstance(answer, list) else [answer]:
                            self.wfile.write(cam_encode_frame(response))
                        break
                except (OSError, CamProtocolError):
                    pass

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        server = Server(os.path.join(directory, "server.sock"), Handler)
        server.messages, server.resolutions = [], []
        server.agent_id = "beefcafe"
        server.resolve_answer = None
        server.discoveries = []
        server.directory_delay = 0
        server.directory = {"type": "directory", "agents": [], "complete": True}
        server.respond = lambda value: cam_operation_result(value, "OK\n")
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        home = tmp_path / "home"
        (home / ".cam").mkdir(parents=True)
        (home / "logs").mkdir()
        (home / ".cam" / "logs").symlink_to(home / "logs")
        env = dict(os.environ, HOME=str(home), PYTHONPATH=str(ROOT / "src"),
                   CAM_SERVER_SOCKET=server.server_address, CAM_SERVER_TIMEOUT="2")
        env.pop("TMUX", None)
        for key in list(env):
            if key.startswith("CAMC_"):
                env.pop(key)
        server.env, server.home = env, home
        try:
            yield server
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)


def run_cli(ipc, *args, stdin=None, env=None):
    command = ([os.environ.get("CAMC_TEST_PYTHON", sys.executable), os.environ["CAMC_TEST_BINARY"]]
               if os.environ.get("CAMC_TEST_BINARY") else [sys.executable, "-m", "camc_pkg"])
    return subprocess.run(command + list(args),
                          env=env or ipc.env, cwd=str(ipc.home), input=stdin,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, timeout=12)


@pytest.fixture(scope="module")
def standalone_camc(tmp_path_factory):
    """Build in /tmp without changing the version or the checked-in dist."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("camc_server_test_build", str(ROOT / "build_camc.py"))
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    artifact = tmp_path_factory.mktemp("cam-server-artifact") / "camc"
    artifact.write_text(builder.build())
    artifact.chmod(0o700)
    return artifact


@pytest.mark.parametrize("argv", [["--json", "status", "node-b:beefcafe"],
                                  ["capture", "node-b:beefcafe"],
                                  ["run", "--node", "node-b", "--tool", "codex"],
                                  ["msg", "send", "node-b:beefcafe", "-t", "hello", "--no-wait"]])
def test_standalone_artifact_uses_same_protocol(ipc, standalone_camc, argv):
    ipc.respond = lambda value: cam_operation_result(value, "raw output\n", "warning\n", 7)
    result = subprocess.run([str(standalone_camc)] + argv, env=ipc.env,
                            cwd=str(ipc.home), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            universal_newlines=True, timeout=15)
    assert (result.stdout, result.stderr, result.returncode) == ("raw output\n", "warning\n", 7)
    assert len(ipc.messages) == 1


def test_standalone_local_agent_with_server_enabled_stays_local(ipc, standalone_camc):
    (ipc.home / ".cam/agents.json").write_text(json.dumps([
        {"id": "beefcafe", "status": "dead", "task": {"name": "local-worker"}}
    ]))
    result = subprocess.run([str(standalone_camc), "--json", "status", "local-worker"],
                            env=ipc.env, cwd=str(ipc.home), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, universal_newlines=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["id"] == "beefcafe"
    assert not ipc.messages


@pytest.mark.parametrize("argv,operation", [
    (["capture", "node-b:beefcafe", "--lines", "12"], "agent.capture"),
    (["--json", "status", "node-b:beefcafe"], "agent.status"),
    (["send", "node-b:beefcafe", "--text", "hello", "--no-enter"], "agent.send"),
    (["key", "node-b:beefcafe", "--key", "Escape"], "agent.key"),
    (["stop", "node-b:beefcafe"], "agent.stop"),
    (["kill", "node-b:beefcafe"], "agent.kill"),
    (["rm", "node-b:beefcafe"], "agent.remove"),
    (["reboot", "node-b:beefcafe", "--tool-launcher", "none"], "agent.reboot"),
    (["run", "--node", "node-b", "--tool", "codex", "--path", "/tmp/test"], "agent.run"),
    (["msg", "send", "node-b:beefcafe", "-t", "hello", "--no-wait"], "message.send"),
])
def test_real_cli_serializes_all_ten_operations(ipc, argv, operation):
    result = run_cli(ipc, *argv)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "OK\n"
    sent, = ipc.messages
    assert sent["operation"] == operation
    assert sent["source"]["node_id"] == "node-a"
    assert sent["target"]["node_id"] == "node-b"
    assert sent["target"]["agent_id"]
    validate_cam_message(sent, "node-b")
    if operation == "agent.run":
        assert len(sent["target"]["agent_id"]) == 8
        assert sent["payload"]["args"]["tool_launcher"] is None


@pytest.mark.parametrize("argv,operation", [
    (["send", "node-b:beefcafe", "-t", "unchanged"], "agent.send"),
    (["msg", "send", "node-b:beefcafe", "-t", "unchanged", "--no-wait"], "message.send"),
])
def test_relationship_tags_do_not_gate_or_rewrite_messages(ipc, argv, operation):
    import socket
    records = [
        {"id": "11111111", "hostname": socket.gethostname(), "status": "alive",
         "task": {"name": "child-a", "tool": "claude", "tags": ["parent:node-c:aaaaaaaa"]}},
        {"id": "beefcafe", "hostname": "foreign-host", "status": "alive",
         "task": {"name": "child-b", "tool": "codex", "tags": ["parent:node-c:aaaaaaaa"]}},
    ]
    registry = ipc.home / ".cam/agents.json"
    registry.write_text(json.dumps(records))
    env = dict(ipc.env, CAMC_AGENT_ID="11111111")
    result = run_cli(ipc, *argv, env=env)
    assert result.returncode == 0, result.stderr
    sent, = ipc.messages
    assert sent["operation"] == operation
    assert sent["target"] == {"node_id": "node-b", "agent_id": "beefcafe"}
    assert sent["payload"]["args"]["text"] == "unchanged"
    assert json.loads(registry.read_text()) == records


@pytest.mark.parametrize('flags,expected', [
    (['--api', 'opus55'], {'api': 'opus55'}),
    (['--no-default-api'], {'no_default_api': True}),
])
def test_remote_reboot_forwards_explicit_api_choice(ipc, flags, expected):
    result = run_cli(ipc, 'reboot', 'node-b:beefcafe', '--tool-launcher', 'none', *flags)
    assert result.returncode == 0, result.stderr
    sent, = ipc.messages
    assert sent['operation'] == 'agent.reboot'
    values = sent['payload']['args']
    assert values['tool_launcher'] == 'none'
    for key, value in expected.items():
        assert values[key] == value


@pytest.mark.parametrize('verb,target', [('run', ['--node', 'node-b']),
                                         ('reboot', ['node-b:beefcafe'])])
@pytest.mark.parametrize('flags', [['--tl', 'q128g'], ['--tl=q128g']])
def test_launcher_short_option_keeps_explicit_value_across_nodes(ipc, verb, target, flags):
    result = run_cli(ipc, verb, *target, *flags)
    assert result.returncode == 0, result.stderr
    sent, = ipc.messages
    assert sent['payload']['args']['tool_launcher'] == 'q128g'


def test_implicit_reboot_routes_to_current_agents_owner(ipc, monkeypatch):
    import argparse
    from camc_pkg import cli
    from camc_pkg.server_client import cam_server_route
    parser = argparse.ArgumentParser()
    parser.add_argument('command')
    parser.add_argument('id', nargs='?')
    parser.add_argument('--tool-launcher', '--tl')
    monkeypatch.setattr(cli, '_reboot_agent_reference', lambda args: 'node-b:beefcafe')
    assert cam_server_route(parser, ['reboot', '--tl', 'q128g'], env=ipc.env) == 0
    sent, = ipc.messages
    assert sent['target'] == {'node_id': 'node-b', 'agent_id': 'beefcafe'}
    assert sent['operation'] == 'agent.reboot'
    assert sent['payload']['args']['tool_launcher'] == 'q128g'


def test_implicit_reboot_without_identity_does_not_guess_a_target(ipc):
    result = run_cli(ipc, 'reboot', '--tl', 'q128g')
    assert result.returncode == 2
    assert 'Cannot identify the current agent' in result.stderr
    assert not ipc.messages and not ipc.resolutions


def test_reboot_rejects_conflicting_api_options_before_routing(ipc):
    result = run_cli(ipc, 'reboot', 'node-b:beefcafe', '--api', 'opus55', '--no-default-api')
    assert result.returncode == 2
    assert 'not allowed with argument' in result.stderr
    assert not ipc.messages


@pytest.mark.parametrize("argv", [
    ["reboot", "node-b:beefcafe"],
    ["reboot", "node-b:beefcafe", "--tool-args=--session /example/session.jsonl"],
    ["run", "--node", "node-b", "--tool", "claude"],
])
def test_omitted_autorun_remains_compatible_with_legacy_receiver(ipc, argv):
    # Freeze the old receiver's table here; production must not keep a second
    # copy of the CLI option schema just to support this compatibility test.
    legacy_options = {
        "agent.reboot": {"id", "to", "tool_launcher", "tool_env", "tool_dir", "tool_args", "use_env_tool", "json"},
        "agent.run": {"prompt", "tool", "path", "name", "auto_exit", "auto_exit_enable", "tag",
                      "resume_session", "use_env_tool", "tool_dir", "tool_env", "tool_args",
                      "tool_launcher", "isolate_tool_home", "system_prompt", "system_file",
                      "api", "no_default_api", "api_token", "json"},
    }

    def legacy_receiver(value):
        allowed = legacy_options[value["operation"]]
        unknown = set(value["payload"]["args"]) - allowed
        return cam_operation_result(value, "OK\n" if not unknown else "",
                                    "unsupported operation options\n" if unknown else "",
                                    2 if unknown else 0)

    ipc.respond = legacy_receiver
    result = run_cli(ipc, *argv)
    assert result.returncode == 0, result.stderr
    assert "autorun" not in ipc.messages[0]["payload"]["args"]


@pytest.mark.parametrize("command", ["run", "reboot"])
@pytest.mark.parametrize("option,value", [(None, None), ("--autorun", True), ("--no-autorun", False)])
def test_cli_to_native_backend_preserves_autorun_and_reboot_override(ipc, monkeypatch, command, option, value):
    import socket
    from camc_pkg import cli, storage
    from camc_pkg.server_operations import cam_native_operation

    record = {"id": "beefcafe", "hostname": socket.gethostname(),
              "task": {"name": "test", "tool": "claude"},
              "context_path": str(ipc.home),
              "runtime": {"custom_launch": {"autorun": True, "tool_launcher": "none"}}}

    class Store:
        def get(self, unused):
            return record if command == "reboot" else None

    monkeypatch.setattr(storage, "AgentStore", Store)
    monkeypatch.setattr(cli, "_CAMC_SCRIPT", cli._CAMC_SCRIPT)

    def run(args, agent_id=None):
        print(json.dumps({"autorun": args.autorun}))

    monkeypatch.setattr(cli, "cmd_run", run)
    monkeypatch.setattr(cli, "cmd_migrate", lambda args: run(cli._restart_run_args(record, args)))

    def respond(value):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cam_native_operation(value)
        return cam_operation_result(value, output.getvalue())

    ipc.respond = respond
    argv = (["run", "--node", "node-b", "--tool", "claude"] if command == "run"
            else ["reboot", "node-b:beefcafe"])
    if option:
        argv.append(option)
    result = run_cli(ipc, *argv)
    assert result.returncode == 0, result.stderr
    expected = True if command == "reboot" and value is None else value
    assert json.loads(result.stdout)["autorun"] is expected
    sent = ipc.messages[0]["payload"]["args"]
    if option:
        assert sent["autorun"] is value
    else:
        assert "autorun" not in sent


@pytest.mark.parametrize("operation", ["agent.run", "agent.reboot"])
@pytest.mark.parametrize("value", [0, "false", [], {}])
def test_execution_backend_rejects_non_boolean_autorun(operation, value):
    from camc_pkg.server_operations import cam_native_operation

    with pytest.raises(CamProtocolError, match="autorun must be a Boolean or null"):
        cam_native_operation(message(operation, {"autorun": value}))


def _echo_operation_args(value):
    print(json.dumps(value["payload"]["args"], sort_keys=True))


@pytest.mark.parametrize("operation", ["agent.run", "agent.reboot"])
def test_receiver_passes_new_options_to_backend_unchanged(tmp_path, operation):
    from camc_pkg.server_operations import CamOperationReceiver

    args = {"autorun": False, "future_option": {"text": "$(literal); 'quoted'", "values": [0, None, True]}}
    receiver = CamOperationReceiver("node-b", str(tmp_path / "forward.db"), handler=_echo_operation_args)
    result = receiver.execute(message(operation, args))
    assert result["payload"]["exit_code"] == 0
    assert json.loads(result["payload"]["stdout"]) == args


@pytest.mark.parametrize("operation", ["agent.run", "agent.reboot"])
def test_native_adapter_does_not_filter_handler_options(monkeypatch, operation):
    import socket
    from camc_pkg import cli, storage
    from camc_pkg.server_operations import cam_native_operation

    record = {"id": "beefcafe", "hostname": socket.gethostname()}
    class Store:
        def get(self, unused):
            return None if operation == "agent.run" else record

    monkeypatch.setattr(storage, "AgentStore", Store)
    monkeypatch.setattr(cli, "_CAMC_SCRIPT", cli._CAMC_SCRIPT)
    received = []
    def handler(args, agent_id=None):
        received.append(args.future_option)
        assert args.autorun is False

    monkeypatch.setattr(cli, "cmd_run", handler)
    monkeypatch.setattr(cli, "cmd_migrate", handler)
    cam_native_operation(message(operation, {"autorun": False, "future_option": "retained"}))
    assert received == ["retained"]


def test_stdout_stderr_exit_code_are_not_reformatted(ipc):
    output, errors = "\x1b[31m颜色\x1b[0m\n\n", "warning\n"
    ipc.respond = lambda value: cam_operation_result(value, output, errors, 7)
    result = run_cli(ipc, "capture", "node-b:beefcafe", "--format", "ansi")
    assert (result.stdout, result.stderr, result.returncode) == (output, errors, 7)


def test_json_output_is_clean(ipc):
    ipc.respond = lambda value: cam_operation_result(value, '{"state":"idle"}\n')
    result = run_cli(ipc, "--json", "status", "node-b:beefcafe")
    assert json.loads(result.stdout) == {"state": "idle"}
    assert result.stderr == ""


def test_send_stdin_is_resolved_before_transport(ipc):
    text = "a\n$HOME; echo 'literal'\n中文"
    result = run_cli(ipc, "send", "node-b:beefcafe", "--stdin", stdin=text)
    assert result.returncode == 0
    payload = ipc.messages[0]["payload"]["args"]
    assert payload["text"] == text and payload["stdin"] is False and payload["file"] is None


def test_local_first_does_not_connect_to_server(ipc):
    (ipc.home / ".cam" / "agents.json").write_text(json.dumps([
        {"id": "beefcafe", "status": "dead", "state": "stopped", "task": {"tool": "codex"}}
    ]))
    result = run_cli(ipc, "--json", "status", "beefcafe")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["id"] == "beefcafe"
    assert ipc.messages == [] and ipc.resolutions == []


def test_shared_home_foreign_record_does_not_shadow_local_agent(ipc):
    (ipc.home / ".cam" / "agents.json").write_text(json.dumps([
        {"id": "aaaa0001", "hostname": "foreign-machine", "task": {"name": "worker"}},
        {"id": "beefcafe", "status": "dead", "task": {"name": "worker"}},
    ]))
    result = run_cli(ipc, "--json", "status", "worker")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["id"] == "beefcafe"
    assert not ipc.messages


def test_foreign_record_is_resolved_through_server(ipc):
    (ipc.home / ".cam" / "agents.json").write_text(json.dumps([
        {"id": "beefcafe", "hostname": "foreign-machine", "task": {"name": "worker"}},
    ]))
    result = run_cli(ipc, "status", "beefcafe")
    assert result.returncode == 0 and len(ipc.messages) == 1


def test_remote_run_without_endpoint_never_starts_locally(ipc):
    env = dict(ipc.env)
    env.pop("CAM_SERVER_SOCKET")
    result = run_cli(ipc, "run", "--node", "node-b", env=env)
    assert result.returncode == 2 and "requires a local CAM Server" in result.stderr
    assert not (ipc.home / ".cam" / "agents.json").exists()


def test_remote_list_discovers_without_sending_message(ipc):
    result = run_cli(ipc, "list", "--all")
    assert result.returncode == 0, result.stderr
    assert ipc.discoveries == [{"type": "discover"}]
    assert ipc.messages == []


def test_list_unknown_names_local_first_and_scoped_shared_cache(ipc):
    import socket
    (ipc.home / ".cam/agents.json").write_text(json.dumps([
        {"id": "aabbccdd", "hostname": socket.gethostname(), "status": "dead", "task": {"name": "local"}},
        {"id": "beefcafe", "hostname": "other.host", "status": "alive", "state": "running",
         "task": {"name": "previously-unknown", "tool": "claude", "env": {"TOKEN": "PRIVATE"}}},
        {"id": "11223344", "hostname": "not-reachable", "task": {"name": "stale-record"}}
    ]))
    ipc.directory["agents"] = [{"node_id": "node-b", "agent_id": "beefcafe", "node": "other", "aliases": ["other"]}] * 2
    result = run_cli(ipc, "--json", "list", "--all")
    assert result.returncode == 0, result.stderr
    rows = json.loads(result.stdout)
    assert [a["task"]["name"] for a in rows] == ["local", "previously-unknown"]
    assert rows[1]["address"] == "other:beefcafe"
    assert rows[1]["metadata_source"] == "shared-registry"
    assert "PRIVATE" not in result.stdout and "stale-record" not in result.stdout
    assert not ipc.messages


def test_directory_ids_from_old_client_enriched_with_readonly_status(ipc):
    ipc.directory["agents"] = [{"node_id": "node-b", "agent_id": "beefcafe", "node": "b"}]
    ipc.respond = lambda value: cam_operation_result(value, json.dumps(
        {"id": "beefcafe", "status": "alive", "task": {"name": "unknown", "tool": "codex", "env": {"SECRET": "PRIVATE"}}}))
    result = run_cli(ipc, "--json", "list", "--all")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[0]["task"]["name"] == "unknown"
    assert "PRIVATE" not in result.stdout
    assert [m["operation"] for m in ipc.messages] == ["agent.status"]
    assert not ipc.resolutions


def directory_summary(**overrides):
    return dict({"version": 1, "observed_at": int(time.time()), "tool": "claude",
                 "state": "running", "phase": "started", "hostname": "remote.host",
                 "tags": ["team"]}, **overrides)


@pytest.mark.parametrize("count", [20, 100, 500])
def test_complete_directory_never_fans_out_status_requests(ipc, count):
    ipc.directory["agents"] = [
        {"node_id": "node-b", "agent_id": "%08x" % i, "node": "remote",
         "name": "worker-%d" % i, "status": "alive", "summary": directory_summary()}
        for i in range(count)]
    result = run_cli(ipc, "--json", "list", "--all")
    assert result.returncode == 0, result.stderr
    rows = json.loads(result.stdout)
    assert len(rows) == count
    assert all(a["task"]["tool"] == "claude" and a["task"]["tags"] == ["team"]
               and a["state"] == "running" and a["phase"] == "started"
               and a["hostname"] == "remote.host" and a["metadata_source"] == "directory"
               and a["observed_at"] > 0 for a in rows)
    assert len(ipc.discoveries) == 1
    assert not ipc.messages and not ipc.resolutions


def test_directory_snapshot_precedes_shared_cache_and_keeps_filtering(ipc):
    (ipc.home / ".cam/agents.json").write_text(json.dumps([
        {"id": "beefcafe", "hostname": "remote.host", "status": "dead",
         "state": "idle", "task": {"name": "old", "tool": "codex", "tags": []}}]))
    ipc.directory["agents"] = [
        {"node_id": "node-b", "agent_id": "beefcafe", "node": "remote", "aliases": ["remote.host"],
         "name": "current", "status": "alive", "summary": directory_summary(env={"KEY": "PRIVATE"})},
        {"node_id": "node-b", "agent_id": "aaaaaaaa", "node": "remote",
         "name": "filtered", "status": "alive", "summary": directory_summary(tags=[])}]
    result = run_cli(ipc, "--json", "list", "--all", "--tag", "team", "--status", "alive")
    assert result.returncode == 0, result.stderr
    rows = json.loads(result.stdout)
    assert len(rows) == 1 and rows[0]["task"]["name"] == "current"
    assert rows[0]["task"]["tool"] == "claude" and rows[0]["state"] == "running"
    assert "PRIVATE" not in result.stdout
    assert not ipc.messages


@pytest.mark.parametrize("change", [
    {"version": 2}, {"version": True}, {"observed_at": 1},
    {"observed_at": 99999999999}, {"tags": "bad"}, {"tags": [5]},
    {"tool": ["bad"]}, {"hostname": "x" * 257}, {"state": 3},
])
def test_invalid_directory_summary_keeps_legacy_status_fallback(ipc, change):
    ipc.directory["agents"] = [{"node_id": "node-b", "agent_id": "beefcafe", "node": "b",
                                "name": "worker", "status": "alive", "summary": directory_summary(**change)}]
    ipc.respond = lambda value: cam_operation_result(value, json.dumps(
        {"id": "beefcafe", "status": "alive", "task": {"name": "worker", "tool": "codex"}}))
    result = run_cli(ipc, "--json", "list", "--all")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[0]["metadata_source"] == "remote-status"
    assert [m["operation"] for m in ipc.messages] == ["agent.status"]


def test_missing_summary_field_is_legacy_but_explicit_unknown_is_not_idle(ipc):
    from camc_pkg.fleet_listing import _directory_agent
    row = {"node_id": "node-b", "agent_id": "beefcafe", "name": "worker", "status": "alive",
           "summary": directory_summary(state=None, phase=None, tool=None, tags=None, hostname=None)}
    value = _directory_agent(row)
    assert value["state"] is None and value["task"]["tool"] is None
    del row["summary"]["state"]
    assert _directory_agent(row) is None


def test_mixed_directory_only_queries_legacy_rows(ipc):
    ipc.directory["agents"] = [
        {"node_id": "node-b", "agent_id": "aaaaaaaa", "node": "b", "name": "new", "status": "alive",
         "summary": directory_summary()},
        {"node_id": "node-b", "agent_id": "beefcafe", "node": "b", "name": "old", "status": "alive"}]
    ipc.respond = lambda value: cam_operation_result(value, json.dumps(
        {"id": "beefcafe", "status": "alive", "task": {"name": "old", "tool": "codex"}}))
    result = run_cli(ipc, "--json", "list", "--all")
    assert result.returncode == 0, result.stderr
    rows = {a["id"]: a for a in json.loads(result.stdout)}
    assert rows["aaaaaaaa"]["metadata_source"] == "directory"
    assert rows["beefcafe"]["metadata_source"] == "remote-status"
    assert [m["target"]["agent_id"] for m in ipc.messages] == ["beefcafe"]


def test_list_enriches_slow_but_healthy_remote_status(ipc):
    ipc.directory["agents"] = [{"node_id": "node-b", "agent_id": "beefcafe", "node": "b"}]

    def respond(value):
        # Real routed status reads can exceed two seconds on healthy Nodes.
        time.sleep(2.2)
        return cam_operation_result(value, json.dumps(
            {"id": "beefcafe", "status": "alive", "state": "idle",
             "task": {"name": "slow-remote", "tool": "claude"}}))

    ipc.respond = respond
    result = run_cli(ipc, "--json", "list", "--all")
    assert result.returncode == 0, result.stderr
    agent = json.loads(result.stdout)[0]
    assert agent["task"]["name"] == "slow-remote"
    assert agent["status"] == "alive"
    assert agent["metadata_source"] == "remote-status"
    assert "metadata only" not in result.stderr
    assert [m["operation"] for m in ipc.messages] == ["agent.status"]


@pytest.mark.parametrize("directory", [
    {"type": "error", "error": "unsupported local frame"},
    {"type": "directory", "agents": [], "complete": False, "unreachable_nodes": ["node-b"]},
])
def test_list_partial_or_old_server_preserves_local_json(ipc, directory):
    (ipc.home / ".cam/agents.json").write_text(json.dumps([
        {"id": "aabbccdd", "status": "dead", "task": {"name": "local"}}
    ]))
    ipc.directory = directory
    result = run_cli(ipc, "--json", "list", "--all")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[0]["task"]["name"] == "local"
    assert "remote" in result.stderr


def test_text_list_flushes_local_rows_before_remote_directory_wait(ipc):
    (ipc.home / ".cam/agents.json").write_text(json.dumps([
        {"id": "aabbccdd", "status": "dead", "task": {"name": "local-visible"}}
    ]))
    ipc.directory_delay = 1
    process = subprocess.Popen([sys.executable, "-m", "camc_pkg", "list", "--all"],
                               env=ipc.env, cwd=str(ipc.home), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, universal_newlines=True)
    try:
        first = process.stdout.readline()
        assert first and process.poll() is None
        output = process.stdout.read()
        unused, errors = process.communicate(timeout=10)
        assert process.returncode == 0, errors
        assert "local-visible" in first + output
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_fleet_list_shows_one_owner_node_column(ipc):
    import socket
    owner = "example.com"
    (ipc.home / ".cam/agents.json").write_text(json.dumps([
        {"id": "aabbccdd", "hostname": socket.gethostname(), "status": "dead",
         "task": {"name": "local"}},
        {"id": "beefcafe", "hostname": owner, "status": "alive", "state": "idle",
         "task": {"name": "remote", "tool": "claude"},
         "runtime": {"launcher": {"host": "lsf-execution-host"}}},
    ]))
    ipc.directory["agents"] = [{"node_id": "node-b", "agent_id": "beefcafe",
                                "node": "work", "aliases": [owner]}]
    env = dict(ipc.env, COLUMNS="240", NO_COLOR="1")
    result = run_cli(ipc, "list", "--all", env=env)
    assert result.returncode == 0, result.stderr
    headers = [line.split() for line in result.stdout.splitlines() if line.startswith("ID")]
    assert headers == [["ID", "NAME", "TOOL", "STATUS", "STATE", "NODE"]] * 2
    assert socket.gethostname().split(".", 1)[0] in result.stdout
    assert "work" in result.stdout and "beefcafe" in result.stdout
    assert "work:beefcafe" not in result.stdout
    assert "lsf-execution-host" not in result.stdout
    assert not ipc.messages


def test_fleet_list_keeps_json_address_and_legacy_hostname(ipc):
    (ipc.home / ".cam/agents.json").write_text(json.dumps([
        {"id": "aabbccdd", "status": "dead", "task": {"name": "legacy-local"}},
    ]))
    result = run_cli(ipc, "--json", "list", "--all")
    assert result.returncode == 0, result.stderr
    row = json.loads(result.stdout)[0]
    assert row["hostname"] == ""
    assert row["address"] == "aabbccdd"
    result = run_cli(ipc, "--json", "list")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[0]["hostname"] == ""


def test_fleet_list_directory_only_rows_keep_node_column(ipc):
    ipc.directory["agents"] = [{"node_id": "node-b", "agent_id": "beefcafe",
                                "node": "work", "name": "remote"}]
    ipc.respond = lambda value: cam_operation_result(value, "", "offline", 2)
    result = run_cli(ipc, "list", "--all", env=dict(ipc.env, COLUMNS="240", NO_COLOR="1"))
    assert result.returncode == 0, result.stderr
    headers = next(line.split() for line in result.stdout.splitlines() if line.startswith("ID"))
    assert headers == ["ID", "NAME", "TOOL", "STATUS", "STATE", "NODE"]
    assert "work" in result.stdout and "beefcafe" in result.stdout
    assert "directory metadata only" in result.stderr


@pytest.mark.parametrize("command", ["list", "ls"])
@pytest.mark.parametrize("tags", [[], ["work"]])
def test_local_list_replaces_prompt_with_owner_node(ipc, command, tags):
    import socket
    owner = socket.gethostname()
    prompt = "PRIVATE_INITIAL_TASK"
    (ipc.home / ".cam/agents.json").write_text(json.dumps([
        {"id": "aabbccdd", "hostname": owner, "status": "dead",
         "task": {"name": "worker", "tool": "claude", "tags": tags, "prompt": prompt},
         "runtime": {"launcher": {"host": "lsf-execution-host"}}},
    ]))
    result = run_cli(ipc, command, env=dict(ipc.env, COLUMNS="240", NO_COLOR="1"))
    assert result.returncode == 0, result.stderr
    headers = next(line.split() for line in result.stdout.splitlines() if line.startswith("ID"))
    assert headers == (["ID", "NAME"] + (["TAG"] if tags else []) +
                       ["TOOL", "STATUS", "STATE", "NODE", "UPDATED"])
    assert owner.split(".", 1)[0] in result.stdout
    assert prompt not in result.stdout and "lsf-execution-host" not in result.stdout
    result = run_cli(ipc, "--json", command)
    assert result.returncode == 0, result.stderr
    row = json.loads(result.stdout)[0]
    assert row["task"]["prompt"] == prompt and row["hostname"] == owner
    assert not ipc.discoveries and not ipc.messages


@pytest.mark.parametrize("argv", [("list",), ("ls",), ("list", "--local"), ("list", "--local", "--all")])
def test_list_local_never_queries_server(ipc, argv):
    result = run_cli(ipc, "--json", *argv)
    assert result.returncode == 0 and json.loads(result.stdout) == []
    assert not ipc.discoveries and not ipc.messages


@pytest.mark.parametrize("argv,count", [
    (("list",), 50), (("ls",), 50),
    (("list", "--local"), 50), (("list", "-n", "0"), 64),
    (("list", "--local", "--all"), 64),
])
def test_legacy_list_inventory_keeps_node_ownership_with_shared_home(ipc, argv, count):
    import socket
    hostname = socket.gethostname()
    local = [{"id": "%08x" % i, "hostname": hostname, "status": "alive", "state": "idle",
              "task": {"name": "local-%d" % i, "tool": "claude"},
              "runtime": {"launcher": {"exec_host": "other-lsf-host"}}}
             for i in range(64)]
    foreign = {"id": "beefcafe", "hostname": "foreign-host", "status": "alive",
               "task": {"name": "foreign-agent", "tool": "codex"}}
    (ipc.home / ".cam/agents.json").write_text(json.dumps(local + [foreign]))
    ipc.directory["agents"] = [{"node_id": "node-b", "agent_id": "beefcafe",
                                "node": "foreign-host", "name": "foreign-agent"}]
    result = run_cli(ipc, "--json", *argv)
    assert result.returncode == 0, result.stderr
    rows = json.loads(result.stdout)
    assert len(rows) == count
    assert all(a["hostname"] == hostname for a in rows)
    assert "foreign-agent" not in result.stdout
    assert not ipc.discoveries and not ipc.messages and not ipc.resolutions


def test_standalone_legacy_json_list_stays_local_with_server(ipc, standalone_camc):
    import socket
    (ipc.home / ".cam/agents.json").write_text(json.dumps([
        {"id": "aabbccdd", "hostname": socket.gethostname(), "status": "dead", "task": {"name": "local"}},
        {"id": "beefcafe", "hostname": "foreign-host", "status": "alive", "task": {"name": "foreign"}},
    ]))
    ipc.directory["agents"] = [{"node_id": "node-b", "agent_id": "beefcafe", "node": "foreign-host"}]
    result = subprocess.run([str(standalone_camc), "--json", "list"], env=ipc.env,
                            cwd=str(ipc.home), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            universal_newlines=True, timeout=12)
    assert result.returncode == 0, result.stderr
    assert [a["id"] for a in json.loads(result.stdout)] == ["aabbccdd"]
    assert not ipc.discoveries and not ipc.messages


def test_ambiguous_resolution_lists_qualified_candidates_and_sends_nothing(ipc):
    ipc.resolve_answer = {"type": "ambiguous", "candidates": [
        {"node_id": "node-b", "node": "b", "agent_id": "beefcafe", "name": "worker"},
        {"node_id": "node-c", "node": "c", "agent_id": "aabbccdd", "name": "worker"}]}
    result = run_cli(ipc, "status", "worker")
    assert result.returncode == 2
    assert "b:beefcafe" in result.stderr and "c:aabbccdd" in result.stderr
    assert not ipc.messages


def test_standalone_list_includes_remote_directory(ipc, standalone_camc):
    ipc.directory["agents"] = [{"node_id": "node-b", "agent_id": "beefcafe", "node": "b", "name": "remote"}]
    ipc.respond = lambda value: cam_operation_result(value, "", "offline", 2)
    result = subprocess.run([str(standalone_camc), "--json", "list", "--all"], env=ipc.env,
                            cwd=str(ipc.home), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            universal_newlines=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[0]["task"]["name"] == "remote"
    assert "directory metadata only" in result.stderr


@pytest.mark.parametrize("field,value", [("source", {"node_id": "impostor", "agent_id": "beefcafe"}),
                                        ("reply_to", "other-request")])
def test_unrelated_result_cannot_become_stdout(ipc, field, value):
    def respond(request):
        answer = cam_operation_result(request, "must not print")
        answer[field] = value
        return answer
    ipc.respond = respond
    result = run_cli(ipc, "capture", "node-b:beefcafe")
    assert result.returncode == 2 and result.stdout == ""
    assert len(ipc.messages) == 1  # no legacy replay after Server submission


def test_delivery_ack_does_not_complete_blocking_msg(ipc):
    def respond(request):
        ack = cam_operation_result(request, "delivery only\n")
        ack["payload"]["kind"] = "delivery"
        reply = cam_operation_result(request, "actual answer\n")
        reply["payload"]["kind"] = "reply"
        return [ack, reply]
    ipc.respond = respond
    result = run_cli(ipc, "msg", "send", "node-b:beefcafe", "-t", "hello")
    assert result.returncode == 0 and result.stdout == "actual answer\n"


def test_protocol_validation_keeps_envelope_unchanged():
    value = message()
    original = copy.deepcopy(value)
    validate_cam_message(value, "node-b")
    assert value == original


@pytest.mark.parametrize("change", [
    {"operation": "agent.list"}, {"target": {"node_id": "node-b"}},
    {"target": {"node_id": "node-b", "agent_id": "*"}},
    {"expires_at": "2000-01-01T00:00:00Z"},
])
def test_invalid_or_node_wide_operations_are_rejected(change):
    value = message()
    value.update(change)
    with pytest.raises(CamProtocolError):
        validate_cam_message(value, "node-b")


@pytest.mark.parametrize("data", [b"{}", b"[]\n", b"broken\n", b'{"x":NaN}\n'])
def test_bad_frames_are_rejected(data):
    with pytest.raises(CamProtocolError):
        cam_read_frame(io.BytesIO(data))


def _effect(message_value):
    path = message_value["payload"]["args"]["id"]
    with open(path, "a") as stream:
        stream.write("executed\n")
    print("output")
    sys.stderr.write("error\n")
    raise SystemExit(9)


def _slow_effect(message_value):
    with open(message_value["payload"]["args"]["id"], "a") as stream:
        stream.write("executed\n")
    time.sleep(30)


def test_timeout_is_unknown_persisted_and_does_not_replay(tmp_path):
    import multiprocessing
    from camc_pkg.server_operations import CamOperationReceiver
    calls = tmp_path / "calls"
    receiver = CamOperationReceiver("node-b", str(tmp_path / "timeout.db"),
                                    handler=_slow_effect, timeout=1)
    value = message(args={"id": str(calls)})
    children_before = {p.pid for p in multiprocessing.active_children()}
    first = receiver.execute(value)
    assert first["payload"]["status"] == "unknown"
    assert first["payload"]["exit_code"] != 0
    assert receiver.execute(value) == first
    assert calls.read_text() == "executed\n"
    assert {p.pid for p in multiprocessing.active_children()} == children_before


def test_receiver_rejects_unaddressable_frames_without_fabricated_results(tmp_path):
    from camc_pkg.server_operations import CamOperationReceiver
    receiver = CamOperationReceiver("node-b", str(tmp_path / "reject.db"))
    for value in (None, {}, dict(message(), target={"node_id": "elsewhere"})):
        with pytest.raises(CamProtocolError):
            receiver.execute(value)
    assert receiver.execute(message("agent.list"))["payload"]["exit_code"] == 2


def test_native_receiver_persists_results_and_never_replays(tmp_path):
    from camc_pkg.server_operations import CamOperationReceiver
    effect = tmp_path / "calls"
    value = message(args={"id": str(effect)})
    receiver = CamOperationReceiver("node-b", str(tmp_path / "operations.db"), handler=_effect)
    first = receiver.execute(value)
    second = CamOperationReceiver("node-b", receiver.path, handler=_effect).execute(value)
    assert first == second
    assert first["payload"] == {"status": "error", "stdout": "output\n", "stderr": "error\n", "exit_code": 9}
    assert effect.read_text() == "executed\n"
    changed = copy.deepcopy(value)
    changed["payload"]["args"]["id"] = str(tmp_path / "different")
    assert "MESSAGE_CONFLICT" in receiver.execute(changed)["payload"]["stderr"]
    assert not (tmp_path / "different").exists()


def test_concurrent_duplicate_operations_execute_once(tmp_path):
    from camc_pkg.server_operations import CamOperationReceiver
    effect = tmp_path / "calls"
    receiver = CamOperationReceiver("node-b", str(tmp_path / "concurrent.db"), handler=_effect)
    value = message(args={"id": str(effect)})
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(receiver.execute, [value] * 4))
    assert effect.read_text() == "executed\n"
    assert sum(result["payload"]["status"] == "error" for result in results) >= 1
    assert receiver.execute(value)["payload"]["stdout"] == "output\n"


def test_ambiguous_local_target_cannot_be_forwarded(ipc):
    (ipc.home / ".cam" / "agents.json").write_text(json.dumps([
        {"id": "beef0001", "task": {"name": "worker-a"}},
        {"id": "beef0002", "task": {"name": "worker-b"}},
    ]))
    result = run_cli(ipc, "status", "worker")
    assert result.returncode == 2 and "ambiguous local" in result.stderr
    assert not ipc.messages and not ipc.resolutions


def test_msg_timeout_follows_its_own_option(ipc):
    env = dict(ipc.env)
    env.pop("CAM_SERVER_TIMEOUT")
    start = time.time()
    result = run_cli(ipc, "msg", "send", "node-b:beefcafe", "-t", "hello", "--timeout", "600", env=env)
    # Use a business reply, rather than a delivery ack, to finish immediately.
    assert result.returncode == 0, result.stderr
    from camc_pkg.server_protocol import cam_message_time
    assert cam_message_time(ipc.messages[0]["expires_at"]) - start > 590


def test_real_cli_to_native_status_backend(ipc, tmp_path, monkeypatch):
    from camc_pkg.server_operations import CamOperationReceiver
    target_home = tmp_path / "target"
    (target_home / ".cam").mkdir(parents=True)
    records = target_home / ".cam" / "agents.json"
    records.write_text(json.dumps([{"id": "beefcafe", "status": "dead", "state": "stopped",
                                    "task": {"tool": "codex", "name": "target-only"}}]))
    monkeypatch.setenv("HOME", str(target_home))
    receiver = CamOperationReceiver("node-b", str(tmp_path / "native.db"))
    ipc.respond = receiver.execute
    result = run_cli(ipc, "--json", "status", "node-b:beefcafe")
    assert result.returncode == 0, result.stderr
    record = json.loads(result.stdout)
    assert record["id"] == "beefcafe" and record["task"]["name"] == "target-only"
    assert not (ipc.home / ".cam" / "agents.json").exists()


def test_native_receiver_cannot_operate_a_foreign_host_record(ipc, tmp_path, monkeypatch):
    from camc_pkg.server_operations import CamOperationReceiver
    target_home = tmp_path / "target"
    (target_home / ".cam").mkdir(parents=True)
    (target_home / ".cam/agents.json").write_text(json.dumps([
        {"id": "beefcafe", "hostname": "foreign-machine", "task": {"tool": "codex"}}
    ]))
    monkeypatch.setenv("HOME", str(target_home))
    ipc.respond = CamOperationReceiver("node-b", str(tmp_path / "foreign.db")).execute
    result = run_cli(ipc, "kill", "node-b:beefcafe")
    assert result.returncode != 0 and "owned by another machine" in result.stderr


def test_remote_reply_is_an_independent_publication(ipc, monkeypatch):
    from camc_pkg.server_client import cam_save_message_context
    original = message("message.send", {"text": "request"})
    original["source"] = {"node_id": "node-b", "agent_id": "beefcafe"}
    original["target"] = {"node_id": "node-a", "agent_id": "cafebeef"}
    monkeypatch.setenv("HOME", str(ipc.home))
    cam_save_message_context(original, "incoming")
    result = run_cli(ipc, "msg", "reply", "request-1", "-t", "the answer")
    assert result.returncode == 0, result.stderr
    publication, = ipc.messages
    reply = publication["message"]
    assert publication["type"] == "publish"
    assert reply["message_id"] != original["message_id"]
    assert reply["reply_to"] == original["message_id"]
    assert reply["target"] == original["source"]
    assert reply["payload"]["args"]["text"] == "the answer"


def test_repeated_reply_to_user_keeps_the_business_message_context(ipc, monkeypatch):
    from camc_pkg.server_client import cam_save_message_context, cam_message_context_directory
    monkeypatch.setenv("HOME", str(ipc.home))
    original = message("message.send", {"text": "question"})
    original.update(source={"node_id": "node-b"},
                    target={"node_id": "node-a", "agent_id": "cafebeef"})
    cam_save_message_context(original, "incoming")
    for text in ("first update", "second update"):
        result = run_cli(ipc, "msg", "reply", "request-1", "-t", text)
        assert result.returncode == 0, result.stderr
        reply = ipc.messages[-1]["message"]
        assert reply["reply_to"] == original["message_id"]
        assert reply["source"] == original["target"]
    context = json.loads((Path(cam_message_context_directory("node-a")) / "request-1.json").read_text())
    assert context["message"]["operation"] == "message.send"


@pytest.mark.parametrize("peer_node", ["node-a", "node-b"])
def test_same_node_repeated_replies_keep_the_calling_agent_and_original_request(ipc, monkeypatch, peer_node):
    from camc_pkg.server_client import cam_save_message_context
    import socket
    monkeypatch.setenv("HOME", str(ipc.home))
    actor, peer, launch = "cafebeef", "beefcafe", "current-test-launch"
    host = socket.gethostname()
    (ipc.home / ".cam/agents.json").write_text(json.dumps([
        {"id":actor, "hostname":host, "status":"alive", "launch_id":launch,
         "task":{"name":"test-replier", "tool":"codex"}}
    ]))
    env = {k:v for k,v in ipc.env.items() if not k.startswith("CAMC_")}
    env.update(CAMC_AGENT_ID=actor, CAMC_AGENT_LAUNCH_ID=launch,
               CAMC_AGENT_ADDRESS=host + ":" + actor)
    original = message("message.send", {"text":"question"})
    original.update(source={"node_id":peer_node, "agent_id":peer},
                    target={"node_id":"node-a", "agent_id":actor})
    cam_save_message_context(original, "incoming")
    for index in range(10):
        reply = run_cli(ipc, "msg", "reply", "request-1", "-t", "update %d" % index, env=env)
        assert reply.returncode == 0, reply.stderr
        value = ipc.messages[-1]["message"]
        assert value["source"] == original["target"]
        assert value["target"] == original["source"]
        assert value["reply_to"] == original["message_id"]
        # The same Node also receives the reply on the peer agent's behalf.
        # Its latest direction must not change the caller of the next reply.
        cam_save_message_context(value, "incoming")


@pytest.mark.parametrize("fault", ["own-request", "unrelated", "stale-launch"])
def test_agent_followup_does_not_reply_to_its_own_request_or_another_agent(ipc, monkeypatch, fault):
    from camc_pkg.server_client import cam_save_message_context
    import socket
    monkeypatch.setenv("HOME", str(ipc.home))
    actor, host, launch = "cafebeef", socket.gethostname(), "current-test-launch"
    (ipc.home / ".cam/agents.json").write_text(json.dumps([
        {"id":actor, "hostname":host, "status":"alive", "launch_id":launch,
         "task":{"name":"test-sender", "tool":"codex"}}
    ]))
    env = {k:v for k,v in ipc.env.items() if not k.startswith("CAMC_")}
    env.update(CAMC_AGENT_ID=actor, CAMC_AGENT_LAUNCH_ID=launch,
               CAMC_AGENT_ADDRESS=host + ":" + actor)
    if fault == "stale-launch":
        env["CAMC_AGENT_LAUNCH_ID"] = "previous-launch"
    original = message("message.send", {"text":"question"})
    original.update(source={"node_id":"node-a", "agent_id":"deadbeef" if fault == "unrelated" else actor},
                    target={"node_id":"node-a", "agent_id":"beefcafe"})
    cam_save_message_context(original, "outgoing")
    result = run_cli(ipc, "msg", "reply", "request-1", "-t", "followup", env=env)
    if fault != "own-request":
        error = "another agent" if fault == "unrelated" else "identity could not be verified"
        assert result.returncode == 2 and error in result.stderr
        assert not ipc.messages
    else:
        assert result.returncode == 0, result.stderr
        followup = ipc.messages[-1]["message"]
        assert followup["source"] == original["source"] and followup["target"] == original["target"]
        assert followup["thread_id"] == original["message_id"]
        assert "reply_to" not in followup


def test_reply_recovers_an_old_thread_alias_pointing_to_a_result(ipc, monkeypatch):
    from camc_pkg.server_client import cam_save_message_context, cam_message_context_directory
    monkeypatch.setenv("HOME", str(ipc.home))
    original = message("message.send", {"text": "question"})
    original.update(source={"node_id": "node-b"},
                    target={"node_id": "node-a", "agent_id": "cafebeef"})
    cam_save_message_context(original, "incoming")
    result = cam_operation_result(original, "earlier update")
    result["payload"]["kind"] = "reply"
    result.update(message_id="old-reply", thread_id="request-1")
    cam_save_message_context(result, "outgoing")
    # Emulate the alias written by old camc; the individual original survives.
    directory = Path(cam_message_context_directory("node-a"))
    original.update(message_id="individual-request", thread_id="request-1")
    cam_save_message_context(original, "incoming")
    result["reply_to"] = "individual-request"
    (directory / "request-1.json").write_text(json.dumps({"direction":"outgoing", "message":result}))
    reply = run_cli(ipc, "msg", "reply", "request-1", "-t", "next update")
    assert reply.returncode == 0, reply.stderr
    publication = ipc.messages[-1]["message"]
    assert publication["reply_to"] == "individual-request"
    assert publication["source"] == original["target"]


@pytest.mark.parametrize("operation,kind", [("operation.result", "delivery"),
                                             ("operation.delivery", None)])
def test_receipts_cannot_replace_a_business_thread_context(ipc, monkeypatch, operation, kind):
    from camc_pkg.server_client import cam_save_message_context, cam_message_context_directory
    monkeypatch.setenv("HOME", str(ipc.home))
    original = message("message.send", {"text": "question"})
    original.update(source={"node_id": "node-b"},
                    target={"node_id": "node-a", "agent_id": "cafebeef"})
    cam_save_message_context(original, "incoming")
    receipt = cam_operation_result(original, "delivered")
    receipt.update(message_id="receipt-1", thread_id="request-1", operation=operation)
    receipt["payload"]["kind"] = kind
    cam_save_message_context(receipt, "outgoing")
    directory = Path(cam_message_context_directory("node-a"))
    assert json.loads((directory / "request-1.json").read_text())["message"] == original
    assert json.loads((directory / "receipt-1.json").read_text())["message"] == receipt


@pytest.mark.parametrize("fault", ["delivery", "receipt", "cycle", "missing", "long-chain"])
def test_invalid_reply_context_fails_without_publishing(ipc, monkeypatch, fault):
    from camc_pkg.server_client import cam_save_message_context
    monkeypatch.setenv("HOME", str(ipc.home))
    original = message("message.send", {"text": "question"})
    original.update(source={"node_id": "node-b"},
                    target={"node_id": "node-a", "agent_id": "cafebeef"})
    context = cam_operation_result(original, "earlier reply")
    context.update(message_id="request-1", reply_to="request-1")
    context["payload"]["kind"] = "reply"
    if fault == "delivery":
        context["payload"]["kind"] = "delivery"
    elif fault == "receipt":
        context["operation"] = "operation.delivery"
    elif fault == "missing":
        context["reply_to"] = "missing-request"
    elif fault == "long-chain":
        for i in range(17):
            context.update(message_id="request-1" if i == 0 else "chain-%d" % i,
                           reply_to="chain-%d" % (i + 1))
            cam_save_message_context(context, "outgoing")
    cam_save_message_context(context, "outgoing")
    result = run_cli(ipc, "msg", "reply", "request-1", "-t", "must not be sent")
    assert result.returncode == 2, result.stderr
    assert "CAM Server reply:" in result.stderr
    assert not ipc.messages


def test_remote_short_ids_keep_full_wire_context_and_reply(ipc):
    ipc.respond = lambda value: cam_operation_result(
        value, "MSG_ID=%s\nSTATUS=sent\n" % value["message_id"])
    sent = run_cli(ipc, "msg", "send", "node-b:beefcafe", "-t", "question", "--no-wait")
    assert sent.returncode == 0, sent.stderr
    original = ipc.messages[0]
    mid = original["message_id"]
    assert len(mid) == 32
    assert sent.stdout == "MSG_ID=%s\nSTATUS=sent\n" % mid[:8]

    def wait_response(frame):
        assert frame["type"] == "wait" and frame["message_id"] == mid
        result = cam_operation_result(original, "saved answer\n")
        result["payload"]["kind"] = "reply"
        return result

    ipc.respond = wait_response
    waited = run_cli(ipc, "msg", "wait", mid[:8], "--timeout", "5")
    assert waited.returncode == 0, waited.stderr
    assert waited.stdout == "saved answer\n"
    assert len([m for m in ipc.messages if m.get("operation") == "message.send"]) == 1
    replied = run_cli(ipc, "msg", "reply", mid[:8], "-t", "follow-up")
    assert replied.returncode == 0, replied.stderr
    publication = ipc.messages[-1]["message"]
    assert publication["reply_to"] == mid and publication["thread_id"] == mid
    assert "THREAD_ID=%s\n" % mid[:8] in replied.stdout
    shown = run_cli(ipc, "msg", "read", mid[:8], "--json")
    assert shown.returncode == 0, shown.stderr
    assert {turn["msg_id"] for turn in json.loads(shown.stdout)} == {mid}


def test_remote_reply_body_is_never_shortened(ipc):
    body = "MSG_ID=a1b2c3d4111122223333444455556666\n"

    def respond(value):
        result = cam_operation_result(value, body)
        result["payload"]["kind"] = "reply"
        return result

    ipc.respond = respond
    result = run_cli(ipc, "msg", "send", "node-b:beefcafe", "-t", "question", "--timeout", "5")
    assert result.returncode == 0, result.stderr
    assert result.stdout == body


def test_shared_home_contexts_are_separate_for_both_nodes(ipc, monkeypatch):
    from camc_pkg.server_client import cam_save_message_context, cam_message_context_directory
    monkeypatch.setenv("HOME", str(ipc.home))
    original = message("message.send", {"text": "question"})
    original["source"]["agent_id"] = "cafebeef"
    cam_save_message_context(original, "outgoing")
    cam_save_message_context(original, "incoming")
    assert cam_message_context_directory("node-a") != cam_message_context_directory("node-b")
    result = run_cli(ipc, "msg", "reply", "request-1", "-t", "follow-up")
    assert result.returncode == 0, result.stderr
    assert ipc.messages[0]["message"]["source"] == original["source"]
    assert ipc.messages[0]["message"]["target"] == original["target"]


@pytest.mark.parametrize("collision", [False, True])
def test_received_prompt_uses_short_id_and_replies_with_full_server_context(ipc, monkeypatch, collision):
    from camc_pkg import cli, storage
    from camc_pkg.server_client import cam_save_message_context
    from camc_pkg.server_operations import cam_native_operation
    monkeypatch.setenv("HOME", str(ipc.home))
    monkeypatch.setattr(storage, "AGENTS_FILE", str(ipc.home / ".cam/agents.json"))
    monkeypatch.setattr(cli, "_MSG_LEDGER_PATH", str(ipc.home / ".cam/messages.jsonl"))
    monkeypatch.setattr(cli, "_CAMC_SCRIPT", None)
    storage.AgentStore().save({"id": "beefcafe", "tmux_session": "short-marker-fixture",
                               "task": {"name": "receiver", "tool": "codex"}})
    original = message("message.send", {"to": "beefcafe", "text": "question"})
    original.update(message_id="a1b2c3d4111122223333444455556666",
                    source={"node_id": "node-b", "agent_id": "cafebeef"},
                    target={"node_id": "node-a", "agent_id": "beefcafe"})
    if collision:
        other = copy.deepcopy(original)
        other["message_id"] = "a1b2c3d4222233334444555566667777"
        cam_save_message_context(other, "incoming")
    notifications = []
    monkeypatch.setattr(cli, "_msg_submit_notification",
                        lambda *args, **kwargs: notifications.append(args) or True)
    cam_native_operation(original)
    reference = original["message_id"][:12 if collision else 8]
    assert "[camc msg#%s]" % reference in notifications[0][1]
    assert "camc msg reply %s " % reference in notifications[0][1]
    assert original["message_id"] not in notifications[0][1]
    assert notifications[0][2] == original["message_id"]
    result = run_cli(ipc, "msg", "reply", reference, "-t", "answer")
    assert result.returncode == 0, result.stderr
    publication = ipc.messages[-1]["message"]
    assert publication["reply_to"] == original["message_id"]
    assert publication["target"] == original["source"]
    assert publication["source"] == original["target"]


def test_native_message_turns_share_thread_but_keep_distinct_message_ids(tmp_path, monkeypatch):
    from camc_pkg import cli, storage
    from camc_pkg.server_client import cam_record_message_turn, cam_save_message_context, cam_message_context_directory
    from camc_pkg.server_operations import cam_native_operation
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(storage, "AGENTS_FILE", str(tmp_path / "agents.json"))
    ledger = tmp_path / "messages.jsonl"
    monkeypatch.setattr(cli, "_MSG_LEDGER_PATH", str(ledger))
    monkeypatch.setattr(cli, "_CAMC_SCRIPT", None)
    storage.AgentStore().save({"id": "beefcafe", "tmux_session": "disposable-test-session",
                               "task": {"name": "receiver", "tool": "codex"}})
    notifications = []
    monkeypatch.setattr(cli, "_msg_submit_notification",
                        lambda *args, **kwargs: notifications.append(args) or True)
    first = message("message.send", {"to": "beefcafe", "text": "question"})
    first["thread_id"] = first["message_id"]
    first["source"]["agent_id"] = "cafebeef"
    # Simulate two Nodes sharing Home: outgoing and incoming views must not
    # create two turns for the same transport message in the shared ledger.
    cam_save_message_context(first, "outgoing")
    cam_record_message_turn(first)
    cam_native_operation(first)
    reply = copy.deepcopy(first)
    reply.update(message_id="reply-2", reply_to=first["message_id"],
                 source=dict(first["target"]), target=dict(first["source"]))
    reply["payload"]["args"] = {"text": "answer", "to": "cafebeef"}
    cam_save_message_context(reply, "outgoing")
    cam_record_message_turn(reply)
    followup = copy.deepcopy(first)
    followup.update(message_id="followup-3", reply_to="reply-2")
    followup["payload"]["args"]["text"] = "next question"
    cam_native_operation(followup)
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    turns = [r for r in rows if r.get("record") == "turn"]
    assert [(r["msg_id"], r["seq"], r["message_id"]) for r in turns] == [
        ("request-1", 1, "request-1"), ("request-1", 2, "reply-2"),
        ("request-1", 3, "followup-3")]
    assert "[camc msg#request-1]" in notifications[-1][1]
    assert "camc msg reply followup-3" in notifications[-1][1]
    assert notifications[-1][2] == "request-1"  # monitor watches the visible thread marker
    context = json.loads((Path(cam_message_context_directory("node-b")) / "request-1.json").read_text())
    assert context["message"]["message_id"] == "followup-3"


def test_real_native_lifecycle_in_isolated_home(ipc, tmp_path, monkeypatch):
    """A disposable local tool exercises real tmux; no AI login/LSF is used."""
    # Unlike mock IPC tests, this request is retried after real tool startup.
    # Keep its deadline live while testing native reboot deduplication.
    ipc.env["CAM_SERVER_TIMEOUT"] = "30"
    import shutil
    if not shutil.which("tmux"):
        pytest.skip("tmux not installed")
    from camc_pkg.server_operations import CamOperationReceiver
    target_home = tmp_path / "target-home"
    target_home.mkdir()
    tool = tmp_path / "disposable-tool"
    tool.write_text("#!/bin/sh\nprintf 'CAM_NATIVE_READY\\n'\nexec /bin/cat\n")
    tool.chmod(0o700)
    monkeypatch.setenv("HOME", str(target_home))
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))
    monkeypatch.delenv("CAM_SERVER_SOCKET", raising=False)
    receiver = CamOperationReceiver("node-b", str(target_home / "operations.db"))
    ipc.respond = receiver.execute
    agent_id = None

    def current():
        path = target_home / ".cam" / "agents.json"
        return next((a for a in json.loads(path.read_text()) if a["id"] == agent_id), None) if path.exists() else None

    def call(*argv):
        result = run_cli(ipc, *argv)
        assert result.returncode == 0, (argv, result.stdout, result.stderr)
        return result

    def ready():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            record = current()
            if record and not record.get("runtime", {}).get("preparing"):
                result = call("capture", "node-b:" + agent_id, "--lines", "30")
                if "CAM_NATIVE_READY" in result.stdout:
                    return record
            time.sleep(0.1)
        raise AssertionError("disposable tool did not become ready: %r" % current())

    try:
        call("run", "--node", "node-b", "--tool", str(tool), "--path", str(tmp_path),
             "--tool-launcher", "none", "--no-default-api")
        agent_id = ipc.messages[0]["target"]["agent_id"]
        ipc.agent_id = agent_id
        original = ready()
        call("send", "node-b:" + agent_id, "-t", "CAM_NATIVE_INPUT")
        call("key", "node-b:" + agent_id, "--key", "Enter")
        call("msg", "send", "node-b:" + agent_id, "-t", "CAM_NATIVE_MESSAGE", "--no-wait")
        assert "CAM_NATIVE_MESSAGE" in call("capture", "node-b:" + agent_id).stdout
        status = json.loads(call("--json", "status", "node-b:" + agent_id).stdout)
        assert status["id"] == agent_id
        call("reboot", "node-b:" + agent_id, "--tool-launcher", "none")
        reboot_request = ipc.messages[-1]
        rebooted = ready()
        assert rebooted["id"] == agent_id and rebooted["launch_id"] != original["launch_id"]
        assert receiver.execute(reboot_request)["payload"]["exit_code"] == 0
        assert current()["launch_id"] == rebooted["launch_id"]  # native reboot is not replayed
        call("stop", "node-b:" + agent_id)
        assert (current()["status"], current()["state"]) == ("dead", "stopped")
        call("reboot", "node-b:" + agent_id, "--tool-launcher", "none")
        ready()
        call("kill", "node-b:" + agent_id)
        assert (current()["status"], current()["state"]) == ("dead", "killed")
        call("rm", "node-b:" + agent_id)
        assert current() is None
    finally:
        # Cleanup is restricted to the ID created by this test and its HOME.
        if agent_id and current():
            cleanup = message("agent.remove", {"id": agent_id})
            cleanup["message_id"] = uuid.uuid4().hex
            cleanup["target"]["agent_id"] = agent_id
            result = receiver.execute(cleanup)
            assert result["payload"]["exit_code"] == 0, result
