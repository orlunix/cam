"""The OV contract is read-only, versioned and usable without agent services."""

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from camc_pkg import __version__
from camc_pkg.ov_host import early_ov_host_main, ov_host_description


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", params=["source", "standalone"])
def entry(request, tmp_path_factory):
    if request.param == "source":
        return [sys.executable, "-m", "camc_pkg"]
    spec = importlib.util.spec_from_file_location("ov_host_build", ROOT / "build_camc.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    path = tmp_path_factory.mktemp("ov-host") / "camc"
    path.write_text(builder.build())
    path.chmod(0o755)
    return [sys.executable, str(path)]


@pytest.mark.parametrize("args", [["ov-host"], ["ov-host", "--json"],
                                  ["--json", "ov-host"], ["--verbose", "ov-host", "--json"]])
def test_query_is_pure_json_without_home_or_external_programs(entry, args, tmp_path):
    home = tmp_path / "does not exist"
    env = dict(os.environ, HOME=str(home), PATH="/nonexistent", CAMC_DATA_DIR=str(tmp_path / "data"),
               PYTHONPATH=str(ROOT / "src"), PYTHONDONTWRITEBYTECODE="1", CAMC_PRELUDE_DISABLE="all",
               SECRET_TOKEN="must-not-appear", CAMC_AGENT_ADDRESS="wrong:inherited")
    result = subprocess.run(entry + args, env=env, cwd=str(tmp_path),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    data = json.loads(result.stdout)
    assert data["schema"] == "ov-host/1" and data["name"] == "camc"
    assert data["camc_version"] == __version__
    assert "must-not-appear" not in result.stdout and "wrong:inherited" not in result.stdout
    assert not home.exists() and not (tmp_path / "data").exists()


def test_source_query_does_not_import_cli_storage_or_transport(tmp_path):
    program = """
import runpy, sys
sys.argv = ['camc', 'ov-host', '--json']
try:
    runpy.run_module('camc_pkg', run_name='__main__')
except SystemExit as exc:
    assert exc.code == 0
for name in ('cli', 'storage', 'transport', 'fast_capture', 'bridge', 'tunnel'):
    assert 'camc_pkg.' + name not in sys.modules
"""
    result = subprocess.run([sys.executable, "-c", program],
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src"), HOME=str(tmp_path / "home")),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("args", [[], ["run"], ["ov-host", "unexpected"],
                                  ["ov-host", "--help"], ["--unknown", "ov-host"]])
def test_early_query_does_not_consume_other_commands(args, capsys):
    assert early_ov_host_main(args) is None
    assert not capsys.readouterr().out


def test_help_and_invalid_options_still_use_argparse(entry, tmp_path):
    env = dict(os.environ, HOME=str(tmp_path), PYTHONPATH=str(ROOT / "src"), CAMC_PRELUDE_DISABLE="all")
    for args, expected in [(["ov-host", "--help"], 0), (["ov-host", "--invalid"], 2)]:
        result = subprocess.run(entry + args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        assert result.returncode == expected
        assert b"ov-host" in (result.stdout if expected == 0 else result.stderr)


def _match(pattern, text):
    # The host schema uses ECMAScript named groups; equivalent Python syntax
    # checks the actual emitted regex rather than a second hand-written one.
    return re.search(pattern.replace("(?<", "(?P<"), text)


def test_address_precedes_tmux_and_maps_current_states():
    desc = ov_host_description()
    address, tmux = desc["variants"]
    assert address["variant"] == "address"
    for variant in desc["variants"]:
        assert variant["state"]["cmd"] == variant["verify"]["cmd"]
        assert variant["verify"]["pick"] == "$json"
        assert variant["state"]["map"]["running"] == "busy"
        assert variant["state"]["map"]["idle"] == "idle"
        for dead in ("stopped", "failed", "killed"):
            assert variant["state"]["map"][dead] == "unknown"
        assert variant["deliver"]["queues"] is True
        assert variant["deliver"]["cmd"][-3:] == ["--no-wait", "--text", "{line}"]
        assert all("sh" != arg for arg in variant["deliver"]["cmd"])
    assert desc["timeout_ms"] == 15000


@pytest.mark.parametrize("value", ["owner.example:abc12345", "example.com:abc12345",
                                   "node_1:externally-created_id"])
def test_address_identity_matches_owner_not_execution_host(value):
    variant = ov_host_description()["variants"][0]
    match = _match(variant["detect"]["env"]["CAMC_AGENT_ADDRESS"], value)
    assert match and match.group("address") == value
    assert match.group("cam_node") == value.split(":")[0]
    assert variant["node"] == "{cam_node}"


@pytest.mark.parametrize("value", ["owner:abc12345 extra", "owner:bad/id", ":abc12345", "owner:abc\n"])
def test_invalid_addresses_are_not_recognized(value):
    pattern = ov_host_description()["variants"][0]["detect"]["env"]["CAMC_AGENT_ADDRESS"]
    assert not _match(pattern, value)


def test_legacy_tmux_identity_requires_literal_socket_suffix():
    desc = ov_host_description()["variants"][1]
    pattern = desc["detect"]["env"]["TMUX"]
    match = _match(pattern, "/tmp/cam-sockets/cam-abc12345.sock,123,0")
    assert match.group("id") == "abc12345"
    assert match.group("tmux_socket") == "/tmp/cam-sockets/cam-abc12345.sock"
    assert not _match(pattern, "/tmp/cam-sockets/cam-abc12345Xsock,123,0")
    # pid in status is the monitor PID, so it cannot verify the tool PID.
    assert "pid" not in desc["verify"]["match_any"]


def test_delivery_clears_agent_sender_identity(monkeypatch):
    from camc_pkg import cli
    desc = ov_host_description()["variants"][0]
    for name in desc["deliver"]["env_unset"]:
        monkeypatch.setenv(name, "inherited-agent")
    for name in desc["deliver"]["env_unset"]:
        monkeypatch.delenv(name)
    monkeypatch.setattr(cli, "AgentStore", lambda: pytest.fail("external sender must not inspect agent state"))
    assert cli._msg_sender_identity() is None
