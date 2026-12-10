"""Remote default resolution follows the local golden/PATH contract."""
import subprocess

import pytest

from camc_pkg import runtime_env, tool_launcher as launcher
from test_tool_launcher import _executable


@pytest.fixture
def installs(tmp_path, monkeypatch):
    release = tmp_path / "2.1.test"
    release.mkdir()
    golden = _executable(release, "claude", "echo company")
    latest = tmp_path / "latest"
    latest.symlink_to(release, target_is_directory=True)
    personal = tmp_path / "personal"
    personal.mkdir()
    path_tool = _executable(personal, "claude", "echo personal")
    monkeypatch.setattr(runtime_env, "_GOLDEN_TOOL_PATHS", {
        "claude": (str(latest / "claude"),)})
    return golden, path_tool, latest, {"PATH": str(personal)}


def test_remote_default_prefers_company_release_over_personal_path(installs):
    golden, _path_tool, _latest, env = installs
    assert launcher.resolve_local_target_tool_path(
        "claude", "claude", env) == golden


def test_remote_use_env_tool_keeps_explicit_personal_selection(installs):
    _golden, path_tool, _latest, env = installs
    assert launcher.resolve_local_target_tool_path(
        "claude", "claude", env, use_env_tool=True) == path_tool


def test_remote_tool_dir_keeps_explicit_selection(installs):
    _golden, path_tool, _latest, env = installs
    from pathlib import Path
    assert launcher.resolve_local_target_tool_path(
        "claude", "claude", env, tool_dir=str(Path(path_tool).parent)) == path_tool


def test_remote_configured_absolute_binary_keeps_explicit_selection(installs):
    _golden, path_tool, _latest, env = installs
    assert launcher.resolve_local_target_tool_path(
        "claude", "claude", env, configured_binary=path_tool) == path_tool


def test_remote_custom_adapter_binary_keeps_explicit_selection(
        installs, tmp_path):
    _golden, _path_tool, _latest, env = installs
    from pathlib import Path
    custom = _executable(Path(env["PATH"]), "custom-claude", "echo custom")
    assert launcher.resolve_local_target_tool_path(
        "claude", "custom-claude", env) == custom


def test_default_pins_release_even_if_latest_moves_before_target_start(
        installs, tmp_path):
    golden, _path_tool, latest, env = installs
    selected = launcher.resolve_local_target_tool_path("claude", "claude", env)
    next_release = tmp_path / "next"
    next_release.mkdir()
    _executable(next_release, "claude", "echo changed-release")
    latest.unlink()
    latest.symlink_to(next_release, target_is_directory=True)
    command = launcher.build_resolved_tool_command(
        ["claude"], "claude", str(tmp_path), preferred_tool_path=selected)
    result = subprocess.run(command, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, universal_newlines=True)
    assert selected == golden
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "company"
