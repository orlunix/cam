"""Pi API routing, private settings, defaults and launch lifecycle."""

import argparse
import json
from pathlib import Path

import pytest

from camc_pkg import api_resolver, api_store, cli, runtime_env
from camc_pkg.adapters import _load_config


@pytest.fixture
def profiles(tmp_path, monkeypatch):
    path = tmp_path / "api-models.json"
    monkeypatch.setattr(api_store, "API_MODELS_FILE", str(path))
    monkeypatch.setattr(api_store, "CAM_DIR", str(tmp_path))
    data = api_store._default_seed()
    for row in data["apis"].values():
        row["enabled"] = True
    path.write_text(json.dumps(data))
    return path, data


@pytest.mark.parametrize("endpoints,expected", [
    (["completions", "responses"], "openai-completions"),
    (["responses"], "openai-responses"),
    (["messages"], "anthropic-messages"),
])
def test_pi_selects_a_native_protocol(profiles, endpoints, expected):
    path, data = profiles
    data["apis"]["gemini-4-argon"]["available_endpoints"] = endpoints
    path.write_text(json.dumps(data))
    plan = api_resolver.resolve_run_plan("pi", "gemini4")
    assert plan["pi_api"] == expected
    assert plan["model"] == "gemini-4-argon"
    assert plan["pi_model"]["id"] == plan["model"]
    assert not plan["proxy_required"] and plan["local_base_url"].endswith("/v1")
    assert plan["env"]["_API_USE_RESOLVED_TOKEN"] == "1"
    env = api_resolver.apply_resolved_token("pi", plan["env"], "private-token")
    assert env == {"CAMC_PI_API_KEY": "private-token"}
    assert "private-token" not in repr(plan)


def test_pi_default_and_explicit_override(profiles):
    _, data = profiles
    api_store.set_tool_default_api(data, "pi", "ds-v4.1-flash")
    assert api_store.resolve_run_api_name("pi", data=data) == ("deepseek-v4.1-flash", "default")
    assert api_store.resolve_run_api_name("pi", cli_api="gemini4", data=data) == ("gemini4", "cli")
    assert api_store.resolve_run_api_name("pi", no_default_api=True, data=data) == (None, "login")
    api_store.clear_tool_default_api(data, "pi")
    assert api_store.resolve_run_api_name("pi", data=data) == (None, "login")


def test_old_api_config_gains_pi_without_changing_defaults(profiles):
    path, data = profiles
    for field in ("tool_supported_apis", "tool_supported_endpoints", "tool_base_url_suf"):
        data[field].pop("pi")
    data["defaults"] = {"claude": ["gemini-4-argon"]}
    path.write_text(json.dumps(data))
    ready = api_store.ensure_ready()
    assert ready["defaults"] == data["defaults"]
    assert api_store.tool_supports_api(ready, "pi", "deepseek-v4.1-flash")


def test_pi_api_private_home_preserves_user_configuration(profiles, tmp_path):
    home = tmp_path / "home"
    donor = home / ".pi/agent"
    donor.mkdir(parents=True)
    settings = {"theme": "light", "defaultModel": "user-model", "retry": {"maxRetries": 2}}
    (donor / "settings.json").write_text(json.dumps(settings))
    (donor / "models.json").write_text('{"providers":{"user-provider":{}}}')
    (donor / "auth.json").write_text('{"user-provider":"user-login"}')
    before = {p.name: p.read_bytes() for p in donor.iterdir()}
    runtime = runtime_env.RuntimeEnv(env={"HOME": str(home)}, source="test", shell="", path="")
    plan = api_resolver.resolve_run_plan("pi", "gemini4")
    config = _load_config("pi")
    info = runtime_env.configure_agent_runtime_home(
        "agent", config, runtime, api_plan=plan, api_base_url="http://127.0.0.1:1234/v1")
    overlay = Path(runtime.env["PI_CODING_AGENT_DIR"])
    assert overlay == donor / "agent" and info["isolate_tool_home"] is True
    assert not (overlay / "models.json").is_symlink()
    assert (overlay / "auth.json").is_symlink()
    assert (overlay / "models.json").stat().st_mode & 0o777 == 0o600
    models = json.loads((overlay / "models.json").read_text())
    provider = models["providers"]["camc-ihub"]
    assert provider["baseUrl"] == "http://127.0.0.1:1234/v1"
    assert provider["apiKey"] == "$CAMC_PI_API_KEY"
    assert {m["id"] for m in provider["models"]} == {m["id"] for m in plan["pi_models"]}
    actual = json.loads((overlay / "settings.json").read_text())
    assert actual["theme"] == "light" and actual["retry"] == settings["retry"]
    assert actual["defaultModel"] == plan["model"]
    for name, raw in before.items():
        assert (donor / name).read_bytes() == raw
    # Updating the target's ephemeral port must never write via a shared link.
    (overlay / "models.json").unlink()
    (overlay / "models.json").symlink_to(donor / "models.json")
    with pytest.raises(ValueError, match="shared files"):
        api_resolver._write_pi_api_config(str(overlay), "http://127.0.0.1:99/v1", plan)
    assert (donor / "models.json").read_bytes() == before["models.json"]


def test_normal_pi_home_and_explicit_api_no_isolation(profiles, tmp_path):
    runtime = runtime_env.RuntimeEnv(env={"HOME": str(tmp_path)}, source="test", shell="", path="")
    config = _load_config("pi")
    info = runtime_env.configure_agent_runtime_home("normal", config, runtime)
    assert info["isolate_tool_home"] is False
    with pytest.raises(ValueError, match="requires an isolated"):
        runtime_env.configure_agent_runtime_home("api", config, runtime,
            api_plan=api_resolver.resolve_run_plan("pi", "gemini4"), isolate_tool_home=False)


@pytest.mark.parametrize("protocol", [
    "openai-responses", "openai-completions", "anthropic-messages",
])
def test_pi_responses_affinity_is_explicit_stable_and_agent_scoped(
        profiles, tmp_path, protocol):
    config = _load_config("pi")
    plan = api_resolver.resolve_run_plan("pi", "gemini4")
    plan["pi_api"] = protocol
    original_model = json.loads(json.dumps(plan["pi_model"]))
    headers = []
    for owner in ("first", "second"):
        runtime = runtime_env.RuntimeEnv(
            env={"HOME": str(tmp_path / "home")}, source="test", shell="", path="")
        runtime_env.configure_agent_runtime_home(
            owner, config, runtime, api_plan=plan,
            api_base_url="http://127.0.0.1:1234/v1")
        home = Path(runtime.env["PI_CODING_AGENT_DIR"])
        path = home / "models.json"
        provider = json.loads(path.read_text())["providers"]["camc-ihub"]
        model = provider["models"][0]
        headers.append(model.get("headers", {}).get("x-session-affinity"))
        # Target-side proxy setup may rewrite the URL before starting Pi.
        api_resolver._write_pi_api_config(str(home), "http://127.0.0.1:4321/v1", plan)
        updated = json.loads(path.read_text())["providers"]["camc-ihub"]
        assert updated["models"][0] == model
        assert updated["baseUrl"] == "http://127.0.0.1:4321/v1"
        assert path.stat().st_mode & 0o777 == 0o600
    if protocol == "openai-responses":
        assert all(value and len(value) == 32 for value in headers)
        assert headers[0] != headers[1]
    else:
        assert headers == [None, None]
    assert plan["pi_model"] == original_model


def test_pi_responses_preserves_explicit_affinity_header(profiles, tmp_path):
    plan = api_resolver.resolve_run_plan("pi", "gemini4")
    plan["pi_api"] = "openai-responses"
    plan["pi_model"]["headers"] = {"X-Session-Affinity": "caller-key", "X-Test": "kept"}
    runtime = runtime_env.RuntimeEnv(
        env={"HOME": str(tmp_path / "home")}, source="test", shell="", path="")
    runtime_env.configure_agent_runtime_home(
        "explicit", _load_config("pi"), runtime, api_plan=plan,
        api_base_url="http://127.0.0.1:1234/v1")
    path = Path(runtime.env["PI_CODING_AGENT_DIR"]) / "models.json"
    model = json.loads(path.read_text())["providers"]["camc-ihub"]["models"][0]
    assert model["headers"] == {"X-Session-Affinity": "caller-key", "X-Test": "kept"}


def test_reboot_preserves_pi_api_and_launch_policy(tmp_path):
    agent = {"id": "pi-agent", "context_path": str(tmp_path),
             "task": {"tool": "pi", "name": "pi-test"},
             "api": {"name": "deepseek-v4.1-flash"},
             "runtime": {"storage": {"isolate_tool_home": True},
                         "custom_launch": {"tool_launcher": "auto", "tool_env": []}}}
    args = cli._restart_run_args(agent, argparse.Namespace())
    assert args.api == "deepseek-v4.1-flash"
    assert args.tool == "pi" and args.tool_launcher == "auto"
    assert args.isolate_tool_home is True and args.prompt == ""
    assert not getattr(args, "resume_session", None)


def test_pi_cli_default_wiring(profiles, monkeypatch):
    _, data = profiles
    monkeypatch.setattr(cli, "_ensure_logs_on_scratch", lambda: None)
    monkeypatch.setattr(api_store, "ensure_ready", lambda: data)
    monkeypatch.setattr("sys.argv", ["camc", "api", "default", "set", "gemini4", "--tool", "pi"])
    cli.main()
    assert data["defaults"]["pi"] == ["gemini-4-argon"]


def test_pi_compaction_config_cannot_be_disabled_or_overridden_later_than_ninety(profiles, tmp_path):
    (tmp_path / runtime_env._RUNTIME_HOME_MARKER).write_text(json.dumps({
        'schema': 'camc-runtime-home/1', 'owner_id': tmp_path.name}))
    plan = api_resolver.resolve_run_plan('pi', 'gemini4')
    key = 'camc-ihub/' + plan['pi_model']['id']
    settings = {'theme': 'light', 'compaction': {'enabled': False,
        'keepRecentTokens': 12000, 'modelOverrides': {key: {'reserveTokens': 1}}}}
    (tmp_path / 'settings.json').write_text(json.dumps(settings))
    api_resolver._write_pi_api_config(str(tmp_path), 'http://127.0.0.1:1/v1', plan)
    result = json.loads((tmp_path / 'settings.json').read_text())
    assert result['theme'] == 'light'
    c = result['compaction']
    assert c['enabled'] and c['keepRecentTokens'] == 12000
    assert c['modelOverrides'][key]['reserveTokens'] >= (plan['pi_model']['contextWindow'] + 9) // 10
    c['modelOverrides'][key]['reserveTokens'] = 300000
    (tmp_path / 'settings.json').write_text(json.dumps(result))
    api_resolver._write_pi_api_config(str(tmp_path), 'http://127.0.0.1:2/v1', plan)
    assert json.loads((tmp_path / 'settings.json').read_text())['compaction']['modelOverrides'][key]['reserveTokens'] == 300000


def test_claude_three_slots_and_single_override(profiles):
    plan = api_resolver.resolve_run_plan('claude', 'gemini4', proxy=True)
    env = plan['env']
    assert env['ANTHROPIC_DEFAULT_SONNET_MODEL'] == 'sonnet-argon'
    assert env['ANTHROPIC_DEFAULT_HAIKU_MODEL'] == 'haiku-dsv41f'
    assert env['ANTHROPIC_DEFAULT_OPUS_MODEL'] == 'opus-k31p'
    assert plan['model_routes']['opus']['model'].endswith('kimi-k3.1-pro')
    assert plan['model_routes']['opus-k31p[1m]'] == plan['model_routes']['opus']
    other = api_resolver.resolve_run_plan('claude', 'grok-4.7', proxy=True)
    assert other['env']['ANTHROPIC_DEFAULT_SONNET_MODEL'] == 'sonnet-grok47'
    assert other['env']['ANTHROPIC_DEFAULT_OPUS_MODEL'] == env['ANTHROPIC_DEFAULT_OPUS_MODEL']
    assert other['env']['ANTHROPIC_DEFAULT_HAIKU_MODEL'] == env['ANTHROPIC_DEFAULT_HAIKU_MODEL']


def test_claude_disabled_slot_not_silently_routed(profiles, monkeypatch):
    path, data = profiles
    data['apis']['kimi-k3.1-pro']['enabled'] = False
    path.write_text(json.dumps(data))
    monkeypatch.setattr(api_resolver, 'check_provider', lambda data: None)
    plan = api_resolver.resolve_run_plan('claude', 'gemini4', proxy=True)
    assert plan['env']['ANTHROPIC_DEFAULT_OPUS_MODEL'] == 'opus-unavailable'
    assert 'opus' not in plan['model_routes']
    assert 'opus-unavailable' not in plan['model_routes']


def test_pi_disabled_models_not_advertised(profiles):
    path, data = profiles
    data['apis']['kimi-k3.1-pro']['enabled'] = False
    path.write_text(json.dumps(data))
    plan = api_resolver.resolve_run_plan('pi', 'gemini4')
    assert len(plan['pi_models']) > 3
    assert not any('kimi-k3.1' in item['id'] for item in plan['pi_models'])
    assert all(item['id'] in plan['model_routes'] for item in plan['pi_models'])
