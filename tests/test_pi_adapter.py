"""Pi adapter contract for interactive regular-mode launches."""

import pytest

from camc_pkg import adapters
from camc_pkg.adapters import _load_config
from camc_pkg.detection import is_ready_for_boot, is_ready_for_input, should_confirm_initializing
from camc_pkg.system_prompt import target_file
from camc_pkg import runtime_env


@pytest.fixture(autouse=True)
def builtin_config_only(monkeypatch, tmp_path):
    """A user's installed overrides must not change the built-in contract."""
    monkeypatch.setattr(adapters, "CONFIGS_DIR", str(tmp_path / "configs"))


def test_pi_launch_and_launcher_trust_policy():
    config = _load_config("pi")
    assert config.command == ["pi", "--tui-mode", "regular"]
    assert config.prompt_after_launch is True
    assert config.launcher_autorun_args == ["--approve"]
    assert config.readiness["binary"] == "pi"
    assert config.readiness["version_timeout"] == 60
    assert config.cursor_flag_support is False
    assert config.startup_wait == 180.0


@pytest.mark.parametrize("cursor_flag", [0, 1])
def test_pi_boot_trust_is_not_readiness(cursor_flag):
    config = _load_config("pi")
    boot = adapters._load_boot_config("pi")
    menu = ("─" * 80 + "\n\n Trust project folder?\n /work\n\n"
            " → Trust\n   Trust parent folder (/tmp)\n"
            "   Trust (this session only)\n   Do not trust\n"
            "   Do not trust (this session only)\n\n"
            " ↑↓ navigate  enter select  escape/ctrl+c cancel\n\n" + "─" * 80)
    assert boot.startup_wait == 180.0
    assert not is_ready_for_boot(menu, boot, config, cursor_flag=cursor_flag)
    assert not is_ready_for_input(menu, config, cursor_flag=cursor_flag)
    hit, selected = should_confirm_initializing(menu, boot, config)
    assert hit and hit[0] == "" and hit[1] is True
    assert selected is boot
    assert not should_confirm_initializing(menu.replace("→ Trust\n", "→ Do not trust\n"),
                                          boot, config)[0]


def test_pi_boot_can_wait_past_old_deadline_then_start():
    from types import SimpleNamespace
    from camc_pkg.monitor_features import BootPromptFeature, MonitorRuntime

    config = _load_config("pi")
    boot = adapters._load_boot_config("pi")
    runtime = MonitorRuntime("pi-test", config)
    runtime.boot_config = boot
    runtime.in_initializing = True
    runtime.boot_deadline = boot.startup_wait
    feature = BootPromptFeature()
    empty = SimpleNamespace(now=45, output="", screen_busy=False,
                            idle_for=45, cursor_flag=0)
    assert feature.after_confirm(empty, runtime) == []
    idle = SimpleNamespace(now=90, output="Pi\n" + "─" * 80 + "\n \n" + "─" * 80,
                           screen_busy=False, idle_for=15, cursor_flag=0)
    actions = feature.after_confirm(idle, runtime)
    fields = [a["fields"] for a in actions if a["kind"] == "store_update"]
    assert fields == [{"state": "idle", "phase": "started"}]


def test_pi_version_timeout_reaches_the_subprocess(monkeypatch, tmp_path):
    config = _load_config("pi")
    for name in ("tmux", "pi"):
        path = tmp_path / name
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o700)
    runtime = runtime_env.RuntimeEnv(
        env={"HOME": str(tmp_path), "PATH": str(tmp_path)})
    monkeypatch.setattr(runtime_env, "_GOLDEN_TOOL_PATHS", {})
    calls = []

    def probe(_runtime, argv, timeout=5):
        calls.append((argv, timeout))
        if argv[0].endswith("/tmux"):
            return 0, "tmux 3.4"
        # Reproduce a healthy Pi that needs longer than the old 5s default.
        return (0, "1.6.0") if timeout >= 18 else (-1, "")

    monkeypatch.setattr(runtime_env, "run_probe", probe)
    result = runtime_env.check_tool_readiness(runtime, "pi", readiness=config.readiness,
                                               tool_dir=str(tmp_path))
    assert not [message for level, message in result["issues"] if level == "error"]
    assert ([str(tmp_path / "pi"), "--version"], 60) in calls


@pytest.mark.parametrize("value", [0, -1, True, "60", float("inf")])
def test_version_timeout_rejects_invalid_values(value):
    with pytest.raises(ValueError, match="version_timeout"):
        adapters.AdapterConfig({"readiness": {"version_timeout": value}})


def test_pi_idle_editor_is_ready_but_working_editor_is_not():
    config = _load_config("pi")
    idle = "header\n" + "─" * 80 + "\n \n" + "─" * 80 + "\n~/repo\n0.0%/200k"
    busy = "header\n── Working (esc to interrupt) " + "─" * 40 + "\n \n" + "─" * 80

    assert is_ready_for_input(idle, config, cursor_flag=1) is True
    assert is_ready_for_input(idle, config, cursor_flag=0) is True
    assert is_ready_for_input(busy, config, cursor_flag=1) is False
    assert is_ready_for_input(busy, config, cursor_flag=0) is False


def test_pi_home_policy_and_system_prompt_mapping():
    config = _load_config("pi")
    assert config.isolate_tool_home is False
    assert config.runtime["environment"] == "PI_CODING_AGENT_DIR"
    assert config.runtime["shared_home"] == "~/.pi/agent"
    assert "sessions" in config.runtime["overlay"]["shared_exclude"]
    assert target_file("pi", "/work") == "/work/AGENTS.md"


def test_pi_prefers_our_share_over_tools_ai(monkeypatch):
    share = "/opt/cam/shared/tools/pi/latest/bin/pi"
    upstream = "/opt/ai-tools/earendil-works/pi-coding-agent/latest/bin/pi"
    monkeypatch.setattr(runtime_env, "_is_executable_file",
                        lambda path: path in (share, upstream))
    result = runtime_env.resolve_tool_with_source(None, "pi")
    assert result["bin"] == share


def test_pi_explicit_tool_dir_still_overrides_shared_default(monkeypatch):
    explicit = "/custom/pi/bin/pi"
    monkeypatch.setattr(runtime_env, "_is_executable_file", lambda path: True)
    result = runtime_env.resolve_tool_with_source(None, "pi",
                                                  tool_dir="/custom/pi/bin")
    assert result["bin"] == explicit
    assert result["source"] == "tool-dir"
