"""Pi native Messages replay compatibility, catalog scope and opt-outs."""

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from camc_pkg import api_resolver, api_store, runtime_env


def plan_for(model="deepseek/deepseek-v4.1-flash", api="anthropic-messages"):
    return {"pi_api": api, "upstream_base_url": "https://ihub.example/v1",
            "pi_model": {"id": model, "name": model, "contextWindow": 128000,
                         "maxTokens": 4096, "reasoning": True, "input": ["text"]}}


def write_models(tmp_path, plan, base_url="http://127.0.0.1:1234/v1"):
    home = tmp_path / "owner"
    home.mkdir(mode=0o700)
    (home / runtime_env._RUNTIME_HOME_MARKER).write_text(json.dumps({
        "schema": "camc-runtime-home/1", "owner_id": "owner"}))
    api_resolver._write_pi_api_config(str(home), base_url, plan)
    return json.loads((home / "models.json").read_text())["providers"][api_resolver.PI_API_PROVIDER]


@pytest.mark.parametrize("model", [
    "deepseek/deepseek-v4.1-flash-1017", "deepseek/deepseek-v4-pro",
    "moonshotai/kimi-k3.1-pro", "z-ai/glm-5.3", "qwen/qwen3.5",
    "gemini-4-argon",
])
def test_non_claude_messages_preserves_empty_thinking(tmp_path, model):
    plan = plan_for(model)
    before = copy.deepcopy(plan)
    provider = write_models(tmp_path, plan)
    assert provider["models"][0]["compat"] == {
        "allowEmptySignature": True, "sendSessionAffinityHeaders": True}
    assert plan == before


@pytest.mark.parametrize("model,upstream", [
    ("anthropic/claude-opus-5-5", "https://openrouter.ai/api/v1"),
    ("aws/anthropic.claude-sonnet", "https://ihub.example/v1"),
    ("opaque-native-alias", "https://api.anthropic.com"),
])
def test_claude_and_native_anthropic_keep_signature_checks(tmp_path, model, upstream):
    plan = plan_for(model)
    plan["upstream_base_url"] = upstream
    assert "allowEmptySignature" not in write_models(tmp_path, plan)["models"][0]["compat"]


@pytest.mark.parametrize("api", ["openai-completions", "openai-responses"])
def test_other_protocols_do_not_gain_empty_signature_policy(tmp_path, api):
    assert "allowEmptySignature" not in write_models(tmp_path, plan_for(api=api))["models"][0]["compat"]


@pytest.mark.parametrize("enabled", [True, False])
def test_explicit_model_choice_wins_and_other_compat_survives(tmp_path, enabled):
    plan = plan_for()
    plan["pi_model"]["compat"] = {"allowEmptySignature": enabled,
        "sendSessionAffinityHeaders": False, "supportsTemperature": False}
    assert write_models(tmp_path, plan)["models"][0]["compat"] == plan["pi_model"]["compat"]


def test_each_catalog_item_uses_its_own_protocol_and_model(tmp_path):
    plan = plan_for()
    plan["pi_models"] = [dict(plan_for(model, api)["pi_model"], api=api) for model, api in [
        ("moonshotai/kimi-k3.1-pro", "anthropic-messages"),
        ("anthropic/claude-opus-5-5", "anthropic-messages"),
        ("qwen/qwen3.5", "openai-completions"),
    ]]
    before = copy.deepcopy(plan)
    models = write_models(tmp_path, plan)["models"]
    assert [m["compat"].get("allowEmptySignature") for m in models] == [True, True, None, None]
    assert all(m["compat"]["sendSessionAffinityHeaders"] for m in models)
    assert plan == before


@pytest.mark.parametrize("upstream,expected", [
    ("https://openrouter.ai/api/v1", "openrouter"),
    ("https://us.openrouter.ai/api/v1", "openrouter"),
    ("https://openrouter.ai.example/api/v1", None),
    ("https://ihub.example/v1?url=openrouter.ai", None),
])
def test_openrouter_affinity_uses_original_route_behind_proxy(tmp_path, upstream, expected):
    plan = plan_for()
    plan["upstream_base_url"] = upstream
    compat = write_models(tmp_path, plan)["models"][0]["compat"]
    assert compat.get("sessionAffinityFormat") == expected


def test_explicit_affinity_format_is_preserved(tmp_path):
    plan = plan_for(api="openai-completions")
    plan["upstream_base_url"] = "https://openrouter.ai/api/v1"
    plan["pi_model"]["compat"] = {"sessionAffinityFormat": "openai-nosession"}
    assert write_models(tmp_path, plan)["models"][0]["compat"]["sessionAffinityFormat"] == "openai-nosession"


def profile_plan(monkeypatch, compat=None):
    data = api_store._default_seed()
    entry = data["apis"]["deepseek-v4.1-flash"]
    entry.update(enabled=True, available_endpoints=["messages"])
    data["providers"][entry["provider"]]["compat"] = {
        "sendSessionAffinityHeaders": True, "allowEmptySignature": True}
    if compat is not None:
        entry["compat"] = compat
    monkeypatch.setattr(api_resolver, "ensure_ready", lambda: data)
    return data, api_resolver.resolve_run_plan("pi", "deepseek-v4.1-flash")


def test_profile_overrides_provider_and_survives_remote_plan(tmp_path, monkeypatch):
    data, plan = profile_plan(monkeypatch, {"allowEmptySignature": False, "sessionAffinityFormat": "openrouter"})
    assert plan["pi_model"]["compat"] == {"sendSessionAffinityHeaders": True,
        "allowEmptySignature": False, "sessionAffinityFormat": "openrouter"}
    path = api_resolver.prepare_target_api_config(plan, {}, "fixture", str(tmp_path / "runner"))
    transferred = json.loads(open(path).read())["api"]
    assert write_models(tmp_path, transferred)["models"][0]["compat"] == plan["pi_model"]["compat"]


@pytest.mark.parametrize("compat", [[], {"allowEmptySignature": "true"},
    {"sendSessionAffinityHeaders": 1}, {"sessionAffinityFormat": "typo"}])
def test_invalid_compat_fails_before_launch(monkeypatch, compat):
    with pytest.raises(ValueError, match="Pi compat"):
        profile_plan(monkeypatch, compat)


@pytest.mark.parametrize("upstream", ["https://ihub.example/v1", "https://us.openrouter.ai/api/v1"])
def test_actual_pi_two_turn_replay_without_network(tmp_path, upstream):
    module = Path(os.environ.get("CAM_TEST_PI_ANTHROPIC_MODULE", "/nonexistent/pi-adapter.js"))
    node = shutil.which("node")
    if not node or not module.is_file():
        pytest.skip("installed Pi/Node required for native adapter replay")
    plan = plan_for()
    plan["upstream_base_url"] = upstream
    write_models(tmp_path, plan)
    result = subprocess.run([node, str(Path(__file__).with_name("pi_messages_compat_runtime.mjs")),
        str(module), str(tmp_path / "owner/models.json")],
        env={"HOME": str(tmp_path), "PATH": os.path.dirname(node), "LANG": "C.UTF-8"},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=20)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["networkRequests"] == 0 and report["requests"] == 4
    assert report["unsignedThinkingPreserved"] and report["affinityHeaderVerified"]
