"""API launch defaults, validation and user precedence; no live inference."""

import copy

import pytest

from camc_pkg import api_resolver, api_store
from camc_pkg.api_tool_adapter import api_tool_overrides, merge_api_tool_options


def test_argon_default_is_only_for_claude_and_preserves_user_settings(monkeypatch):
    data = api_store._default_seed()
    profile = data["apis"]["gemini-4-argon"]
    profile["enabled"] = True
    monkeypatch.setattr(api_resolver, "ensure_ready", lambda: data)
    monkeypatch.setattr(api_resolver, "ensure_claude_api_config_dir", lambda: "/test/home")
    assert api_resolver.resolve_run_plan("claude", "gemini4")["tool_overrides"] == {
        "tool_env": {"DISABLE_PROMPT_CACHING": "1"}}
    assert api_resolver.resolve_run_plan("pi", "gemini4")["tool_overrides"] == {}
    assert api_resolver.resolve_run_plan("codex", "gemini4")["tool_overrides"] == {}
    assert all("tool_overrides" not in entry for name, entry in data["apis"].items()
               if name != "gemini-4-argon")
    profile["tool_overrides"]["claude"]["tool_env"]["DISABLE_PROMPT_CACHING"] = "0"
    api_store.merge_curated_apis(data)
    assert profile["tool_overrides"]["claude"]["tool_env"]["DISABLE_PROMPT_CACHING"] == "0"


def test_profile_does_not_seed_a_foreign_provider():
    data = api_store._default_seed()
    profile = data["apis"]["gemini-4-argon"]
    profile.pop("tool_overrides")
    profile["provider"] = "custom"
    api_store.merge_curated_apis(data)
    assert "tool_overrides" not in profile


@pytest.mark.parametrize("options", [
    [], {"typo": True}, {"tool_env": []}, {"tool_env": {"BAD-NAME": "1"}},
    {"tool_env": {"GOOD": True}}, {"tool_env": {"GOOD": "bad\x00value"}},
    {"tool_env": {"BAD\n": "1"}},
    {"tool_args": "--flag"}, {"tool_args": [False]},
    {"tool_args": ["bad\x00value"]}, {"tool_args": {"mode": "prepend"}},
    {"tool_args": {"value": "--flag"}}, {"tool_args": {"unknown": []}},
    {"tool_dir": "relative"}, {"tool_dir": False}, {"tool_launcher": []},
])
def test_invalid_options_fail_before_launch(options):
    with pytest.raises(ValueError, match="tool_overrides"):
        api_tool_overrides({"tool_overrides": {"claude": options}}, "claude")


@pytest.mark.parametrize("overrides", [[], {"cluade": {}}])
def test_invalid_override_container(overrides):
    with pytest.raises(ValueError, match="tool_overrides"):
        api_tool_overrides({"tool_overrides": overrides}, "claude")


def test_env_and_scalar_overrides_keep_explicit_caller_values():
    profile = {"tool_env": {"KEEP": "profile", "CHOICE": "profile"},
               "tool_dir": "/profile/bin", "tool_launcher": "auto"}
    caller = {"tool_env": ["CHOICE=caller", "EXTRA=a=b"],
              "tool_args": [], "tool_dir": "/caller/bin", "tool_launcher": "none"}
    before = copy.deepcopy((profile, caller))
    result = merge_api_tool_options(profile, caller)
    assert result["tool_env"] == ["KEEP=profile", "CHOICE=profile", "CHOICE=caller", "EXTRA=a=b"]
    assert result["tool_dir"] == "/caller/bin" and result["tool_launcher"] == "none"
    assert (profile, caller) == before
    result = merge_api_tool_options(profile, {"tool_dir": None, "tool_launcher": None})
    assert result["tool_dir"] == "/profile/bin" and result["tool_launcher"] == "auto"


def test_caller_can_extend_the_profile_environment():
    from argparse import Namespace
    from camc_pkg.cli import _apply_tool_env
    runtime = Namespace(env={"PATH": "/inherited"}, path="/inherited")
    options = merge_api_tool_options({"tool_env": {"PATH": "/profile/bin"}}, {
        "tool_env": ["PATH=$PATH:/caller/bin"]})
    _apply_tool_env(runtime, options["tool_env"])
    assert runtime.env["PATH"] == runtime.path == "/profile/bin:/caller/bin"


@pytest.mark.parametrize("mode,explicit,caller,expected", [
    ("append", True, ["--caller"], ["--profile", "two words", "--caller"]),
    ("replace", True, ["--caller"], ["--caller"]),
    ("replace", True, [], []),
    ("replace", False, [], ["--profile", "two words"]),
])
def test_extra_argv_merge_modes(mode, explicit, caller, expected):
    profile = {"tool_args": {"mode": mode, "value": ["--profile", "two words"]}}
    result = merge_api_tool_options(profile, {
        "tool_args": caller, "tool_args_explicit": explicit})
    assert result["tool_args"] == expected


def test_argv_array_is_append_shorthand_and_empty_profile_is_compatible():
    caller = {"tool_args": ["--caller"], "tool_env": ["K=v"]}
    assert merge_api_tool_options({}, caller) == caller
    assert merge_api_tool_options({"tool_args": ["--profile"]}, caller)["tool_args"] == [
        "--profile", "--caller"]
