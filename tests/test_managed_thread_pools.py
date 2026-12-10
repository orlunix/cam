"""Managed pool defaults survive target environments without changing rlimits."""
import json
import os
import shlex
import subprocess
import sys

import pytest

from camc_pkg import runtime_env, tool_launcher as launcher
from test_tool_launcher import _capture_run, _executable


DEFAULTS = {"UV_THREADPOOL_SIZE": "4", "TOKIO_WORKER_THREADS": "4"}


@pytest.mark.parametrize("tool", ["claude", "codex"])
def test_pool_defaults_preserve_explicit_environment_without_mutating_it(tool):
    env = {"UV_THREADPOOL_SIZE": "8", "SECRET_TOKEN": "not-forwarded"}
    assert runtime_env.managed_thread_pool_environment(tool) == DEFAULTS
    assert runtime_env.managed_thread_pool_environment(tool, env) == {
        "UV_THREADPOOL_SIZE": "8", "TOKIO_WORKER_THREADS": "4"}
    assert env == {"UV_THREADPOOL_SIZE": "8", "SECRET_TOKEN": "not-forwarded"}


@pytest.mark.parametrize("tool", ["pi", "cursor", "custom"])
def test_other_tools_keep_their_existing_pool_policy(tool):
    assert runtime_env.managed_thread_pool_environment(tool) == {}


@pytest.mark.parametrize("tool", ["claude", "codex"])
@pytest.mark.parametrize("reboot", [False, True])
@pytest.mark.parametrize("transport", ["none", "ssh host {command}"])
def test_common_preparation_sets_pools_for_run_and_reboot(
        monkeypatch, tmp_path, tool, reboot, transport):
    captured = _capture_run(tmp_path, monkeypatch, tool, transport, reboot=reboot)
    env = captured["launch"][3]["env"]
    assert {k: env.get(k) for k in DEFAULTS} == DEFAULTS
    custom = captured["record"]["runtime"]["custom_launch"]
    # Defaults are recomputed, not converted into required user overrides
    # that would make a later reboot/recovery reject missing environment.
    assert custom["tool_env"] == []
    assert custom["tool_env_keys"] == []
    if transport != "none":
        command = captured["launch"][1][-1]
        for k, v in DEFAULTS.items():
            assert k + "=" + v in command


@pytest.mark.parametrize("tool", ["claude", "codex"])
def test_tool_env_override_is_preserved_in_target_command(
        monkeypatch, tmp_path, tool):
    captured = _capture_run(tmp_path, monkeypatch, tool, "ssh host {command}",
                            extra_tool_env=["UV_THREADPOOL_SIZE=8"])
    assert captured["launch"][3]["env"]["UV_THREADPOOL_SIZE"] == "8"
    assert "UV_THREADPOOL_SIZE=8" in captured["launch"][1][-1]
    assert captured["record"]["runtime"]["custom_launch"]["tool_env"] == [
        "UV_THREADPOOL_SIZE=8"]


def fake_tool(tmp_path, name):
    receipt = tmp_path / "pool-env.json"
    tool = tmp_path / name
    tool.write_text("#!%s\nimport json,os\n"
                    "with open(%r,'w') as f: json.dump({k:os.environ.get(k) "
                    "for k in %r},f)\n" %
                    (sys.executable, str(receipt), list(DEFAULTS)))
    tool.chmod(0o700)
    return str(tool), receipt


@pytest.mark.parametrize("tool", ["claude", "codex"])
@pytest.mark.parametrize("transport", ["battach", "ssh", "qsub"])
def test_target_receives_bounded_pools_even_if_allocation_has_larger_values(
        tmp_path, tool, transport):
    target, receipt = fake_tool(tmp_path, tool)
    body = "export UV_THREADPOOL_SIZE=99 TOKIO_WORKER_THREADS=99\n"
    body += ('exec "$2"' if transport == "battach" else
             'for last do :; done\nexec /bin/sh -c "$last"')
    remote = _executable(tmp_path, transport, body)
    argv = ([remote, "-L", "{command}", "123"] if transport == "battach"
            else [remote, "{command}"])
    status = str(tmp_path / "tool-exit")
    command, _directory = launcher.build_auto_launcher_command(
        argv, {"transport": transport, "_auto_plan": []}, [target],
        str(tmp_path), target, preferred_tool_path=target,
        target_env=launcher.launcher_target_environment(
            DEFAULTS, explicit_keys=list(DEFAULTS)), exit_status_path=status)
    result = subprocess.run(command, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, universal_newlines=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(receipt.read_text()) == DEFAULTS
    from pathlib import Path
    assert Path(status + ".launcher").read_text().strip() == transport


@pytest.mark.parametrize("tool", ["claude", "codex"])
def test_version_probe_uses_pool_policy_before_executing_tool(tmp_path, tool):
    target, receipt = fake_tool(tmp_path, tool)
    body = launcher._target_tool_probe_script(
        target, str(tmp_path), selected_tool=tool,
        thread_environment={"UV_THREADPOOL_SIZE": "6"})
    env = dict(os.environ, UV_THREADPOOL_SIZE="99", TOKIO_WORKER_THREADS="99")
    result = subprocess.run(["/bin/sh", "-c", body], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            universal_newlines=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(receipt.read_text()) == {
        "UV_THREADPOOL_SIZE": "6", "TOKIO_WORKER_THREADS": "4"}
