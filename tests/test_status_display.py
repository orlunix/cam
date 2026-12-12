from types import SimpleNamespace
import json

import pytest

from camc_pkg import cli
from camc_pkg.tool_launcher import launcher_status


def test_status_omits_unreliable_alive_probe(monkeypatch):
    agent = {
        "id": "abc12345",
        "task": {"name": "worker", "tool": "codex", "prompt": ""},
        "status": "alive",
        "state": "running", "phase": "initializing",
        "context_path": "/tmp/work",
        "tmux_session": "cam-abc12345",
        "started_at": "2026-08-13T00:00:00Z",
    }

    class Store(object):
        def list(self):
            return [agent]

    captured = {}
    monkeypatch.setattr(cli, "AgentStore", Store)
    monkeypatch.setattr(
        cli, "tmux_session_exists",
        lambda _session: (_ for _ in ()).throw(
            AssertionError("status must not perform an unreliable live probe")))
    monkeypatch.setattr(
        cli, "print_detail",
        lambda pairs, **_kwargs: captured.update(pairs=pairs))

    cli.cmd_status(SimpleNamespace(
        agent_id="abc12345", id=None, hash=None, json=False))

    fields = dict(captured["pairs"])
    assert fields["Status"] == "alive"
    assert fields["State"] == "running"
    assert fields["Phase"] == "initializing"
    assert "Alive" not in fields


def _launched_agent(tmp_path):
    return {
        "id": "abc12345", "hostname": "xterm-064",
        "task": {"name": "worker", "tool": "claude"},
        "runtime": {"launcher_mode": "auto", "launcher": {
            "transport": "battach", "job_id": "100", "host": "old-host",
            "queue": "old-queue", "virtual_queue": "old-virtual",
            "launch_status_file": str(tmp_path / "exit.launcher")}},
    }


def test_status_shows_allocation_and_distinct_host_roles(tmp_path, monkeypatch):
    agent = _launched_agent(tmp_path)
    agent["runtime"]["launcher"].update(submit_host="xterm-046")
    (tmp_path / "exit.launcher").write_text("battach\n")
    (tmp_path / "exit.launcher.host").write_text("site-a3-sim-e14-035\n")
    class Store(object):
        def list(self):
            return [agent]
    captured = {}
    monkeypatch.setattr(cli, "AgentStore", Store)
    monkeypatch.setattr(cli, "print_detail", lambda pairs, **kw: captured.update(pairs))
    cli.cmd_status(SimpleNamespace(agent_id="abc12345", json=False))
    assert captured["Launcher"] == "auto"
    assert captured["Launch via"] == "battach"
    assert captured["Node"] == "xterm-064"
    assert captured["Exec host"] == "site-a3-sim-e14-035"
    assert "Launch host" not in captured
    assert "Tool host" not in captured
    assert captured["Submit host"] == "xterm-046"
    assert captured["Queue"] == "old-queue"
    assert captured["Virtual queue"] == "old-virtual"


def test_actual_fallback_candidate_overrides_first_selected_job(tmp_path):
    agent = _launched_agent(tmp_path)
    (tmp_path / "exit.launcher").write_text("battach\n")
    (tmp_path / "exit.launcher.json").write_text(json.dumps({
        "transport": "battach", "job_id": "200", "host": "new-host",
        "queue": "o_long", "virtual_queue": "interactive_128g",
        "submit_host": "xterm-030", "secret": "must-not-leak"}))
    result = launcher_status(agent)
    assert result["job_id"] == "200"
    assert result["host"] == "new-host"
    assert result["queue"] == "o_long"
    assert result["launch_host"] == "xterm-064"
    assert "secret" not in result


def test_qsub_shell_receipt_supplies_actual_dispatched_allocation(tmp_path):
    agent = _launched_agent(tmp_path)
    (tmp_path / "exit.launcher").write_text("battach\n")
    (tmp_path / "exit.launcher.json").write_text(json.dumps({
        "transport": "battach", "allocation": "standalone-shell"}))
    (tmp_path / "exit.allocation").write_text(json.dumps({
        "transport": "battach", "allocation": "standalone-shell",
        "job_id": "300", "host": "exec-003", "queue": "o_long",
        "submit_host": "submit-046", "virtual_queue": "interactive_128g",
        "created": True, "environment": {"TOKEN": "secret"}}))
    result = launcher_status(agent)
    assert result["job_id"] == "300"
    assert result["submit_host"] == "submit-046"
    assert result["host"] == "exec-003"
    assert result["created"] is True
    assert "environment" not in result


@pytest.mark.parametrize("transport,host", [("local", "xterm-064"), ("ssh", "ssh-host")])
def test_host_launch_does_not_claim_membership_in_failed_lsf_job(tmp_path, transport, host):
    agent = _launched_agent(tmp_path)
    (tmp_path / "exit.launcher").write_text(transport)
    (tmp_path / "exit.launcher.json").write_text(json.dumps({
        "transport": transport, "host": host, "job_id": "123", "queue": "wrong"}))
    # A failed qsub stage can leave an allocation receipt behind.
    (tmp_path / "exit.allocation").write_text('{"job_id":"999","queue":"stale"}')
    result = launcher_status(agent)
    assert result["transport"] == transport and result["host"] == host
    assert not any(key in result for key in ("job_id", "queue", "virtual_queue", "submit_host"))


@pytest.mark.parametrize("data", ["{", "[]", '"text"', '"' + "x" * 17000 + '"'])
def test_invalid_receipt_does_not_break_legacy_status(tmp_path, data):
    agent = _launched_agent(tmp_path)
    (tmp_path / "exit.launcher.json").write_text(data)
    assert launcher_status(agent)["job_id"] == "100"


@pytest.mark.parametrize("runtime", ["legacy", {"launcher": "legacy"},
                                   {"launcher": {"launch_status_file": 123}}])
def test_legacy_runtime_shapes_do_not_break_status(runtime):
    assert launcher_status({"runtime": runtime})["transport"] == "unknown"


def test_direct_and_local_launches_need_no_lsf_or_subprocess(monkeypatch):
    from camc_pkg import tool_launcher
    monkeypatch.setattr(tool_launcher.subprocess, "Popen", lambda *a, **kw: pytest.fail("no subprocess"))
    direct = {"hostname": "exec-host", "runtime": {
        "launcher_mode": "auto", "launch_mode": "current_autorun_allocation",
        "allocation": {"job_id": "42", "host": "exec-host", "queue": "o_long"}}}
    assert launcher_status(direct)["transport"] == "direct"
    assert launcher_status(direct)["job_id"] == "42"
    local = {"hostname": "desktop", "runtime": {"launcher_mode": "none"}}
    assert launcher_status(local)["host"] == "desktop"
    assert launcher_status({})["transport"] == "unknown"


def test_json_status_and_hash_include_safe_launch_details(tmp_path, monkeypatch, capsys):
    agent = _launched_agent(tmp_path)
    class Store(object):
        def list(self):
            return [agent]
    monkeypatch.setattr(cli, "AgentStore", Store)
    monkeypatch.setattr(cli, "_agent_to_cam_json", lambda a: {"id": a["id"]})
    cli.cmd_status(SimpleNamespace(agent_id="abc12345", json=True))
    assert json.loads(capsys.readouterr().out)["launcher"]["job_id"] == "100"
    cli.cmd_status(SimpleNamespace(agent_id="abc12345", hash="old"))
    before = json.loads(capsys.readouterr().out)
    (tmp_path / "exit.launcher").write_text("local")
    cli.cmd_status(SimpleNamespace(agent_id="abc12345", hash=before["hash"]))
    after = json.loads(capsys.readouterr().out)
    assert after["hash"] != before["hash"]
    assert after["agents"][0]["launcher"]["transport"] == "local"


def test_fallback_receipt_survives_script_cleanup_and_reports_second_job(tmp_path):
    import socket
    import subprocess
    from camc_pkg import tool_launcher
    tool = tmp_path / "fake-tool"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o700)
    attach = tmp_path / "fake-battach"
    attach.write_text('#!/bin/sh\nexec "$2"\n')
    attach.chmod(0o700)
    status = str(tmp_path / "exit")
    command, directory = tool_launcher.build_auto_launcher_command(
        ["/bin/false", "-L", "{command}", "100"],
        {"transport": "battach", "job_id": "100", "host": "failed-host",
         "_auto_plan": [{"transport": "battach", "job_id": "200", "host": "good-host",
                         "queue": "o_long", "submit_host": "submit-host",
                         "argv": [str(attach), "-L", "{command}", "200"]}]},
        [str(tool)], str(tmp_path), str(tool), preferred_tool_path=str(tool),
        exit_status_path=status)
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    assert result.returncode == 0, result.stderr.decode()
    assert not __import__("os").path.exists(directory)
    agent = _launched_agent(tmp_path)
    details = launcher_status(agent)
    assert details["job_id"] == "200" and details["host"] == socket.gethostname()
    assert details["submit_host"] == "submit-host"
    assert (tmp_path / "exit.launcher.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("transport", ["custom", "ssh", "qsub", "battach"])
def test_actual_target_reports_execution_host_without_scheduler(tmp_path, transport):
    import os
    import socket
    import subprocess
    from camc_pkg import tool_launcher

    agent = _launched_agent(tmp_path)
    agent["runtime"]["launcher_mode"] = "custom"
    status = str(tmp_path / "exit.launcher")
    # Execute the actual target-side script; HOSTNAME is deliberately stale.
    command = tool_launcher.build_resolved_tool_command(
        ["/bin/true"], "/bin/true", str(tmp_path), version_args=[],
        started_status_path=status, started_transport=transport)
    environment = dict(os.environ, HOSTNAME="wrong-submit-host")
    subprocess.run(command, env=environment, check=True, timeout=10)
    details = launcher_status(agent)
    assert details["launch_host"] == "xterm-064"
    assert details["host"] == socket.gethostname()
    assert details["transport"] == transport
    assert (tmp_path / "exit.launcher.host").stat().st_mode & 0o777 == 0o600


def test_explicit_battach_records_host_before_tool_and_keeps_exit_code(tmp_path):
    import socket
    import subprocess
    from camc_pkg import tool_launcher

    status = str(tmp_path / "exit")
    command, _directory = tool_launcher.build_battach_launcher_command(
        ["battach", "-L", "{command}", "123"], ["/bin/sh", "-c", "exit 7"],
        str(tmp_path), exit_status_path=status)
    result = subprocess.run([command[2]], timeout=10)
    assert result.returncode == 7
    assert (tmp_path / "exit").read_text().strip() == "7"
    details = launcher_status(_launched_agent(tmp_path))
    assert details["transport"] == "battach"
    assert details["host"] == socket.gethostname()


@pytest.mark.parametrize("data", [b"", b"bad host", b"host\nother", b"x" * 300, b"\xff"])
def test_invalid_target_host_keeps_legacy_metadata(tmp_path, data):
    (tmp_path / "exit.launcher").write_text("battach\n")
    (tmp_path / "exit.launcher.host").write_bytes(data)
    assert launcher_status(_launched_agent(tmp_path))["host"] == "old-host"


def test_optional_host_receipt_failure_does_not_block_tool(tmp_path):
    import subprocess
    from camc_pkg import tool_launcher

    (tmp_path / "exit.launcher.host").mkdir()
    command = tool_launcher.build_resolved_tool_command(
        ["/bin/true"], "/bin/true", str(tmp_path), version_args=[],
        started_status_path=str(tmp_path / "exit.launcher"), started_transport="custom")
    subprocess.run(command, check=True, timeout=10)
    assert (tmp_path / "exit.launcher").read_text().strip() == "custom"


def test_metadata_write_failure_does_not_block_the_tool(tmp_path):
    import subprocess
    from camc_pkg import tool_launcher
    status = tmp_path / "started"
    (tmp_path / "started.json").mkdir()  # Cannot rename a file over this directory.
    command = tool_launcher.build_resolved_tool_command(
        ["/bin/true"], "/bin/true", str(tmp_path), version_args=[],
        started_status_path=str(status), started_transport="ssh",
        started_metadata={"transport": "ssh", "host": "target"})
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    assert result.returncode == 0
    assert status.read_text().strip() == "ssh"


def test_existing_lsf_verification_records_queue_and_original_submit_host(monkeypatch):
    from camc_pkg import tool_launcher
    from test_tool_launcher import _current_autorun_job, _mock_current_job_query
    output = _current_autorun_job() + "Submitted from host <original-submit-host>;\n"
    calls = _mock_current_job_query(monkeypatch, output)
    result = tool_launcher.detect_current_autorun_allocation(
        {"LSB_JOBID": "123", "USER": "tester"}, local_host="host-a", current_user="tester")
    assert result["submit_host"] == "original-submit-host"
    assert result["queue"] == "o_priority"
    assert result["virtual_queue"] == "interactive_128g"
    assert len(calls) == 1  # No additional LSF query for presentation metadata.
