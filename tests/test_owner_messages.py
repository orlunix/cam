"""Owner-side messaging with a tool that cannot access the owner's IPC socket."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import uuid

import pytest

from camc_pkg.owner_messages import (
    OwnerMessageRelay, _owner_read, _owner_write, prepare_owner_message_mailbox,
)
from camc_pkg.server_protocol import cam_operation_result
from test_cam_server_protocol import ipc, standalone_camc


@pytest.fixture
def owner(ipc, monkeypatch):
    for key, value in ipc.env.items():
        monkeypatch.setenv(key, value)
    for key in ("TMUX", "TMUX_PANE", "CAMC_MESSAGE_WORKER"):
        monkeypatch.delenv(key, raising=False)
    agent = {"id": "feed1234", "launch_id": uuid.uuid4().hex,
             "hostname": socket.gethostname(), "status": "alive",
             "tmux_session": "cam-feed1234", "task": {"name": "owner-sender"}}
    path = prepare_owner_message_mailbox(agent["id"], agent["launch_id"], agent["hostname"])
    agent["runtime"] = {"message_mailbox": path}
    (ipc.home / ".cam/agents.json").write_text(json.dumps([agent]))
    env = dict(ipc.env, CAMC_MESSAGE_MAILBOX=path, CAMC_AGENT_ID=agent["id"],
               CAMC_AGENT_LAUNCH_ID=agent["launch_id"],
               CAMC_AGENT_ADDRESS=agent["hostname"] + ":" + agent["id"],
               CAM_SERVER_SOCKET="/not-mounted-in-tool/server.sock")
    relay = OwnerMessageRelay(agent, [sys.executable, "-m", "camc_pkg"])
    relay.tick()
    ipc.respond = lambda msg: cam_operation_result(msg, "MSG_ID=%s\nSTATUS=sent\n" % msg["message_id"])
    yield ipc, agent, env, relay
    relay.close()


def run_tool(owner, argv, artifact=None):
    ipc, agent, env, relay = owner
    stop, errors = threading.Event(), []

    def consume():
        try:
            while not stop.wait(.025):
                relay.tick()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=consume)
    thread.start()
    try:
        command = [sys.executable, str(artifact)] if artifact else [sys.executable, "-m", "camc_pkg"]
        result = subprocess.run(command + argv, env=env, cwd=str(ipc.home),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True, timeout=15)
    finally:
        stop.set()
        thread.join(5)
    assert not errors
    return result


@pytest.mark.parametrize("bundled", [False, True])
def test_remote_tool_send_uses_owner_node_and_agent_without_socket(owner, standalone_camc, bundled):
    ipc, agent, env, relay = owner
    text = "literal ' \" $(touch /tmp/should-not-exist)\n消息"
    result = run_tool(owner, ["msg", "send", "node-b:beefcafe", "-t", text, "--no-wait"],
                      standalone_camc if bundled else None)
    assert result.returncode == 0, result.stderr
    assert "STATUS=sent" in result.stdout
    assert len(ipc.messages) == 1
    message = ipc.messages[0]
    assert message["source"] == {"node_id": "node-a", "agent_id": agent["id"]}
    assert message["payload"]["args"]["text"] == text
    assert not list(Path(relay.path).glob("*.pending"))
    assert not list(Path(relay.path).glob("*.working"))
    assert not list(Path(relay.path).glob("*.result"))


def test_reply_from_remote_tool_uses_saved_owner_context(owner):
    from camc_pkg.server_client import cam_save_message_context
    from camc_pkg.server_protocol import cam_message_expiry
    ipc, agent, env, relay = owner
    mid = uuid.uuid4().hex
    original = {"version": 1, "type": "message", "message_id": mid,
                "source": {"node_id": "node-b", "agent_id": "beefcafe"},
                "target": {"node_id": "node-a", "agent_id": agent["id"]},
                "operation": "message.send", "expires_at": cam_message_expiry(60),
                "payload": {"args": {"text": "question"}}}
    cam_save_message_context(original, "incoming")
    result = run_tool(owner, ["msg", "reply", mid, "-t", "owner reply"])
    assert result.returncode == 0, result.stderr
    assert "REPLIED_TO=" + mid[:8] + "\n" in result.stdout
    reply = ipc.messages[0]["message"]
    assert reply["reply_to"] == mid
    assert reply["source"] == original["target"]
    assert reply["target"] == original["source"]


def test_blocking_reply_stdout_returns_to_tool(owner):
    ipc, agent, env, relay = owner
    ipc.respond = lambda msg: cam_operation_result(msg, "confirmed reply\n")
    result = run_tool(owner, ["msg", "send", "node-b:beefcafe", "-t", "question", "--timeout", "5"])
    assert (result.returncode, result.stdout) == (0, "confirmed reply\n"), result.stderr


def test_fast_business_reply_is_success_for_no_wait(owner):
    from camc_pkg.server_protocol import cam_message_expiry
    ipc, agent, env, relay = owner
    ipc.respond = lambda msg: {"type": "message", "version": 1,
        "message_id": uuid.uuid4().hex, "reply_to": msg["message_id"],
        "source": msg["target"], "target": msg["source"], "operation": "message.send",
        "expires_at": cam_message_expiry(60), "payload": {"args": {"text": "fast reply"}}}
    result = run_tool(owner, ["msg", "send", "node-b:beefcafe", "-t", "question", "--no-wait"])
    assert result.returncode == 0, result.stderr
    assert "MSG_ID=" in result.stdout and "STATUS=sent" in result.stdout
    assert "fast reply" not in result.stdout
    assert len(ipc.messages) == 1


def enqueue(relay, agent, argv=None, **extra):
    identity = uuid.uuid4().hex
    request = dict(argv=argv or ["msg", "read", "--json"],
                   launch_id=agent["launch_id"], expires_at=time.time() + 10)
    request.update(extra)
    _owner_write(os.path.join(relay.path, identity + ".pending"), request)
    return identity


@pytest.mark.parametrize("change", ["expired", "wrong-launch", "other-command", "nul", "bad-expiry"])
def test_invalid_requests_never_spawn(owner, monkeypatch, change):
    ipc, agent, env, relay = owner
    values = {"expired": {"expires_at": 0}, "wrong-launch": {"launch_id": "old"},
              "other-command": {"argv": ["kill", "feed1234"]},
              "nul": {"argv": ["msg", "read", "bad\0arg"]},
              "bad-expiry": {"expires_at": float("nan")}}[change]
    identity = enqueue(relay, agent, **values)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not execute"))
    relay.tick()
    assert _owner_read(os.path.join(relay.path, identity + ".result"))["code"] == 2


def test_interrupted_claim_is_unknown_and_not_replayed(owner, monkeypatch):
    ipc, agent, env, relay = owner
    identity = enqueue(relay, agent)
    os.rename(os.path.join(relay.path, identity + ".pending"),
              os.path.join(relay.path, identity + ".working"))
    relay.close()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not replay"))
    fresh = OwnerMessageRelay(agent, relay.command)
    try:
        fresh.tick()
        result = _owner_read(os.path.join(fresh.path, identity + ".result"))
        assert result["code"] == 2
        assert "unknown" in result["stderr"]
        assert not list(Path(fresh.path).glob("*.working"))
    finally:
        fresh.close()


def test_second_monitor_cannot_claim_requests(owner):
    ipc, agent, env, relay = owner
    second = OwnerMessageRelay(agent, relay.command)
    try:
        assert second.path is None
        second.tick()
    finally:
        second.close()


@pytest.mark.parametrize("change", ["identity", "permissions", "closed"])
def test_bad_mailbox_fails_without_local_or_server_fallback(owner, change):
    ipc, agent, env, relay = owner
    if change == "identity":
        env["CAMC_AGENT_LAUNCH_ID"] = "old-launch"
    elif change == "permissions":
        os.chmod(relay.path, 0o755)
    else:
        relay.close()
    result = run_tool(owner, ["msg", "send", "node-b:beefcafe", "-t", "must not send", "--no-wait"])
    assert result.returncode == 2
    assert "not submitted" in result.stderr
    assert not ipc.messages
    os.chmod(agent["runtime"]["message_mailbox"], 0o700)


def test_normal_local_tmux_uses_existing_path(owner, monkeypatch):
    from camc_pkg import cli
    from camc_pkg.owner_messages import owner_message_route
    ipc, agent, env, relay = owner
    env["TMUX"] = "/not-a-real-tmux,1,0"
    monkeypatch.setattr(cli, "_msg_sender_identity", lambda **kw: {"sender_id": agent["id"]})
    assert owner_message_route(None, ["msg", "send", "local", "-t", "hello"], env) is None


def test_same_hostname_with_inaccessible_tmux_uses_mailbox(owner):
    ipc, agent, env, relay = owner
    env["TMUX"] = "/not-visible-in-tool/cam-feed1234.sock,1,0"
    result = run_tool(owner, ["msg", "send", "node-b:beefcafe", "-t", "same host", "--no-wait"])
    assert result.returncode == 0, result.stderr
    assert ipc.messages[0]["source"]["agent_id"] == agent["id"]


def test_historical_results_do_not_consume_queue_capacity(owner):
    ipc, agent, env, relay = owner
    for _ in range(40):
        _owner_write(os.path.join(relay.path, uuid.uuid4().hex + ".result"),
                     {"stdout": "", "stderr": "", "code": 0})
    result = run_tool(owner, ["msg", "send", "node-b:beefcafe", "-t", "new", "--no-wait"])
    assert result.returncode == 0, result.stderr


def test_old_launch_cannot_change_worker_sender(owner, monkeypatch):
    from camc_pkg.cli import _msg_sender_identity
    ipc, agent, env, relay = owner
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("CAMC_MESSAGE_WORKER", "1")
    monkeypatch.setenv("CAMC_AGENT_LAUNCH_ID", "old")
    with pytest.raises(ValueError, match="no longer belongs"):
        _msg_sender_identity()


def test_response_updates_keep_the_readers_inode(owner):
    ipc, agent, env, relay = owner
    identity = uuid.uuid4().hex
    path = os.path.join(relay.path, identity + ".result")
    _owner_write(path, {"pending": True})
    before = os.stat(path).st_ino
    relay._finish(identity, "answer", "", 0)
    assert os.stat(path).st_ino == before
    assert _owner_read(path)["stdout"] == "answer"


def test_slow_message_does_not_block_other_requests_or_monitor_ticks(owner):
    ipc, agent, env, relay = owner
    relay.command = [sys.executable, "-c",
        "import sys,time; time.sleep(10) if sys.argv[-1]=='slow' else print('fast')"]
    slow = enqueue(relay, agent, argv=["msg", "read", "slow"])
    fast = enqueue(relay, agent, argv=["msg", "read", "fast"])
    deadline = time.monotonic() + 5
    while not os.path.exists(os.path.join(relay.path, fast + ".result")):
        assert time.monotonic() < deadline
        relay.tick()
        time.sleep(.025)
    assert _owner_read(os.path.join(relay.path, fast + ".result"))["stdout"] == "fast\n"
    assert slow in relay.children


def test_symlink_request_is_rejected_without_reading_or_execution(owner, monkeypatch):
    ipc, agent, env, relay = owner
    outside = ipc.home / "outside-request.json"
    outside.write_text('{}')
    identity = uuid.uuid4().hex
    Path(relay.path, identity + ".pending").symlink_to(outside)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not execute"))
    relay.tick()
    assert _owner_read(os.path.join(relay.path, identity + ".result"))["code"] == 2
    assert outside.read_text() == '{}'
