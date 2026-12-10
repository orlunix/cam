"""Exact-route facts and native projections; no inference or live network."""

import copy
import io
import json
from pathlib import Path
import urllib.error

import pytest

from camc_pkg import api_metadata, api_resolver, api_store
from camc_pkg.api_tool_adapter import model_parameters, tool_model_parameters


@pytest.fixture
def route_models():
    path = Path(__file__).parent / "fixtures/api-model-limits-20261123.json"
    return json.loads(path.read_text())["models"]


def synced(route_models):
    data = api_store._default_seed()
    for name, profile in data["apis"].items():
        profile["model"] = api_store.CURATED_CATALOG_MODELS.get(
            name, [profile["model"]])[0]
    api_metadata.sync_metadata_in_data(data, data["providers"]["inference-hub"],
                                      cost_map={}, model_info=route_models)
    return data


def test_model_info_is_exact_and_secret_free(monkeypatch):
    body = {"data": [{"model_name": "gcp/google/argon", "api_key": "secret",
                      "litellm_params": {"api_key": "secret", "model": "other"},
                      "model_info": {"max_input_tokens": 1048576,
                                     "max_output_tokens": 65536,
                                     "supports_vision": True, "secret": "secret"}}]}
    requests = []

    def request(req, timeout):
        requests.append((req.full_url, req.get_header("Authorization"), timeout))
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr("urllib.request.urlopen", request)
    result = api_metadata.fetch_model_info({"base_url": "https://hub.test/v1"}, "test-token")
    assert requests == [("https://hub.test/model/info", "Bearer test-token", 5.0)]
    assert result["gcp/google/argon"]["context_window"] == 1048576
    assert result["gcp/google/argon"]["supports_vision"] is True
    assert "secret" not in json.dumps(result)
    assert "test-token" not in json.dumps(result)
    assert "other" not in result


def test_route_conflicts_use_minimum_and_missing_fields_stay_unknown():
    data = {"data": [
        {"model_name": "same", "model_info": {"max_input_tokens": 1000000,
             "max_output_tokens": 128000, "supports_vision": True}},
        {"model_name": "same", "model_info": {"max_input_tokens": 500000,
             "max_output_tokens": 32768, "supports_vision": False}},
        {"model_name": "partial", "model_info": {"max_tokens": 1000000,
             "max_input_tokens": True}},
    ]}
    result = api_metadata.metadata_from_model_info(data)
    assert result["same"]["context_window"] == 500000
    assert result["same"]["max_output_tokens"] == 32768
    assert result["same"]["supports_vision"] is False
    assert result["same"]["route_conflicts"]["max_output_tokens"] == [128000, 32768]
    assert "context_window" not in result["partial"]
    assert "max_output_tokens" not in result["partial"]
    data["data"].append({"model_name": "same", "model_info": {}})
    assert "context_window" not in api_metadata.metadata_from_model_info(data)["same"]


def test_live_route_overrides_stale_cost_map_and_preserves_budgets(route_models):
    data = synced(route_models)
    argon = data["apis"]["gemini-4-argon"]
    assert argon["metadata"]["context_window"] == 1048576
    assert argon["metadata"]["max_output_tokens"] == 1048576
    assert "tool_parameters" not in argon
    assert "parameters" not in argon  # No new cross-tool budget policy.
    argon["parameters"] = {"context_window": 400000, "max_output_tokens": 8192}
    argon["tool_parameters"] = {"pi": {"max_output_tokens": 4096}}
    argon["metadata"]["context_window"] = 128000
    before = copy.deepcopy(argon["parameters"])
    api_metadata.sync_metadata_in_data(data, data["providers"]["inference-hub"],
        cost_map={argon["model"]: {"max_input_tokens": 128000}}, model_info=route_models)
    assert argon["metadata"]["context_window"] == 1048576
    assert argon["metadata"]["field_sources"]["context_window"] == "model_info"
    assert argon["parameters"] == before
    assert argon["tool_parameters"]["pi"]["max_output_tokens"] == 4096


def test_sync_does_not_corrupt_another_provider(route_models):
    data = synced(route_models)
    data["providers"]["other"] = {"base_url": "https://other.test"}
    custom = {"provider": "other", "model": "gemini-4-argon",
              "metadata": {"context_window": 200000}, "parameters": {"max_output_tokens": 17}}
    data["apis"]["other-argon"] = copy.deepcopy(custom)
    api_metadata.sync_metadata_in_data(data, data["providers"]["inference-hub"],
                                      cost_map={}, model_info=route_models)
    assert data["apis"]["other-argon"] == custom


@pytest.mark.parametrize("name", [name for name, _, _ in api_store.CURATED_APIS])
def test_all_21_profiles_share_context_facts_across_tool_adapters(name, route_models, monkeypatch):
    data = synced(route_models)
    profile = data["apis"][name]
    profile["enabled"] = True
    expected = route_models[profile["model"]]["context_window"]
    monkeypatch.setattr(api_resolver, "ensure_ready", lambda: data)
    monkeypatch.setattr(api_resolver, "ensure_claude_api_config_dir", lambda: "/test/home")
    for tool in ("claude", "codex", "pi"):
        if not api_store.tool_supports_api(data, tool, name):
            with pytest.raises(ValueError, match="not supported"):
                api_resolver.resolve_run_plan(tool, name)
            continue
        plan = api_resolver.resolve_run_plan(tool, name)
        assert plan["model_parameters"]["context_window"] == expected
        assert plan["model_parameters"]["max_input_tokens"] == expected
        assert plan["model_parameters"]["max_output_tokens"] == route_models[profile["model"]]["max_output_tokens"]
        assert plan["model_parameters"]["output_budget_tokens"] is None
        if tool == "claude":
            assert plan["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == str(expected)
            assert plan["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == str(expected)
            assert "CLAUDE_CODE_MAX_OUTPUT_TOKENS" not in plan["env"]
        elif tool == "pi":
            assert plan["pi_model"]["contextWindow"] == expected
            assert plan["pi_model"]["maxTokens"] == 16384
            assert plan["pi_model"]["maxTokens"] <= profile["metadata"]["max_output_tokens"]
        else:
            row = api_metadata.codex_catalog_model(name, profile["metadata"],
                template={"input_modalities": ["text", "image"]})
            assert row["context_window"] == expected
            assert row["max_context_window"] == expected


def test_unknown_context_cannot_silently_turn_into_128k():
    with pytest.raises(ValueError, match="no known context_window"):
        model_parameters("unknown-custom", {"supports_vision": True})
    with pytest.raises(ValueError, match="no known context_window"):
        api_metadata.codex_catalog_model("unknown-custom", {}, template={})


@pytest.mark.parametrize("tool", ["claude", "codex", "pi"])
def test_target_launch_retains_the_same_model_parameters(tool, route_models, monkeypatch, tmp_path):
    data = synced(route_models)
    data["apis"]["gemini-4-argon"]["enabled"] = True
    monkeypatch.setattr(api_resolver, "ensure_ready", lambda: data)
    monkeypatch.setattr(api_resolver, "ensure_claude_api_config_dir", lambda: "/test/home")
    plan = api_resolver.resolve_run_plan(tool, "gemini4")
    filename = api_resolver.prepare_target_api_config(plan, {}, "owner", str(tmp_path / "launch"))
    transferred = json.loads(Path(filename).read_text())["api"]
    assert transferred["model_parameters"] == plan["model_parameters"]
    assert transferred["model_parameter_adapter"] == plan["model_parameter_adapter"]
    assert transferred["model_parameters"]["context_window"] == 1048576
    assert Path(filename).stat().st_mode & 0o777 == 0o600


def test_codex_runtime_uses_launch_snapshot_if_home_metadata_changes(route_models, monkeypatch, tmp_path):
    data = synced(route_models)
    profile = data["apis"]["gemini-4-argon"]
    profile["enabled"] = True
    profile.setdefault("tool_parameters", {})["codex"] = {"context_window": 400000}
    monkeypatch.setattr(api_resolver, "ensure_ready", lambda: data)
    monkeypatch.setattr(api_store, "load_api_models", lambda: data)
    monkeypatch.setattr(api_metadata, "load_codex_catalog_template", lambda: {})
    plan = api_resolver.resolve_run_plan("codex", "gemini4")
    profile["metadata"]["context_window"] = 128000
    profile["tool_parameters"]["codex"]["context_window"] = 100000
    api_resolver.configure_runtime_home_api(
        {"path": str(tmp_path)}, {"api_config_format": "codex"}, plan,
        api_base_url="http://127.0.0.1:1234/v1")
    rows = json.loads((tmp_path / "camc-model-catalog.json").read_text())["models"]
    assert rows[0]["context_window"] == 400000
    assert rows[0]["max_context_window"] == 400000


def test_user_budgets_and_known_vision_are_projected_without_mutating_facts():
    metadata = {"context_window": 1048576, "max_output_tokens": 131072,
                "supports_vision": False}
    params = model_parameters("model", metadata, {"context_window": 400000,
                                                 "max_output_tokens": 4096})
    assert tool_model_parameters("pi", params)["model"] == {
        "contextWindow": 400000, "maxTokens": 4096,
        "input": ["text"], "reasoning": True}
    assert tool_model_parameters("claude", params)["env"] == {
        "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "400000",
        "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "90",
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400000", "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "4096"}
    row = api_metadata.codex_catalog_model("model", metadata,
        template={"input_modalities": ["text", "image"]},
        parameters={"context_window": 400000})
    assert row["input_modalities"] == ["text"]
    assert row["context_window"] == 400000
    assert metadata["context_window"] == 1048576
    with pytest.raises(ValueError, match="Codex cannot apply.*max_output_tokens"):
        tool_model_parameters("codex", params)


@pytest.mark.parametrize("value", [0, -1, True, "many", None])
@pytest.mark.parametrize("key", ["context_window", "max_output_tokens"])
def test_invalid_user_budgets_are_rejected(key, value):
    with pytest.raises(ValueError, match="must be a positive integer"):
        model_parameters("model", {"context_window": 1000000}, {key: value})


def test_offline_managed_windows_are_verified_and_launch_does_not_fetch(monkeypatch):
    data = api_store._default_seed()
    data["apis"]["gemini-4-argon"]["enabled"] = True
    monkeypatch.setattr(api_resolver, "ensure_ready", lambda: data)
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k:
                        pytest.fail("ordinary launch fetched model metadata"))
    plan = api_resolver.resolve_run_plan("pi", "gemini4")
    assert plan["pi_model"]["contextWindow"] == 1048576
    assert plan["pi_model"]["maxTokens"] == 16384


def test_all_offline_model_limits_match_verified_routes(route_models):
    for name, model, _aliases in api_store.CURATED_APIS:
        model = api_store.CURATED_CATALOG_MODELS.get(name, [model])[0]
        facts = api_metadata.apply_metadata_fallbacks(name, {})
        for field in ("max_input_tokens", "max_output_tokens", "context_window"):
            assert facts[field] == route_models[model][field], (name, field)
            assert facts["field_sources"][field] == "verified_ihub_20261123"


@pytest.mark.parametrize("budget", [None, 4096, 65536])
def test_refresh_does_not_infer_pi_budget_from_old_cap(budget, route_models):
    data = api_store._default_seed()
    entry = data["apis"]["gemini-4-argon"]
    entry["metadata"] = {"context_window": 128000, "max_output_tokens": 131072}
    if budget:
        entry["tool_parameters"] = {"pi": {"max_output_tokens": budget}}
    api_metadata.sync_metadata_in_data(data, data["providers"]["inference-hub"],
                                      cost_map={}, model_info=route_models)
    assert entry.get("tool_parameters", {}) == (
        {"pi": {"max_output_tokens": budget}} if budget else {})
    params = model_parameters("gemini-4-argon", entry["metadata"],
                              api_metadata.model_policy(entry, "pi"))
    assert tool_model_parameters("pi", params)["model"]["maxTokens"] == (budget or 16384)


@pytest.mark.parametrize("existing", [None, 2048])
def test_tagged_legacy_pi_budget_migrates_once_without_corrupting_facts(existing):
    data = api_store._default_seed()
    entry = data["apis"]["gemini-4-argon"]
    entry["metadata"] = {"context_window": 1048576, "max_output_tokens": 16384,
        "field_sources": {"max_output_tokens": "legacy_pi_budget_preserved_20261121"}}
    if existing:
        entry["tool_parameters"] = {"pi": {"max_output_tokens": existing}}
    api_store.merge_curated_apis(data)
    assert entry["tool_parameters"]["pi"]["max_output_tokens"] == (existing or 16384)
    assert api_metadata.resolve_api_metadata("gemini4", data)["max_output_tokens"] == 1048576
    snapshot = copy.deepcopy(data)
    api_store.merge_curated_apis(data)
    assert data == snapshot


def test_output_cap_is_never_an_implicit_budget_and_budgets_are_bounded():
    meta = {"context_window": 1000000, "max_input_tokens": 500000,
            "max_output_tokens": 32768}
    params = model_parameters("model", meta)
    assert params["context_window"] == 500000
    assert params["output_budget_tokens"] is None
    assert tool_model_parameters("pi", params)["model"]["maxTokens"] == 16384
    params = model_parameters("model", meta, {"max_output_tokens": 900000})
    assert params["output_budget_tokens"] == 32768
    assert tool_model_parameters("claude", params)["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "32768"
    assert "max_output_tokens" not in api_metadata.metadata_from_cost_entry({"max_tokens": 1000000})


def test_claude_native_output_cap_is_separate_from_model_cap():
    params = model_parameters("argon", {"context_window": 1048576,
        "max_output_tokens": 1048576}, {"max_output_tokens": 1000000})
    assert params["max_output_tokens"] == 1048576
    assert tool_model_parameters("claude", params)["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "128000"


def test_third_party_aliases_keep_custom_context_and_old_references_resolve():
    data = api_store._default_seed()
    data["defaults"] = {"claude": ["claude-sonnet-5-gemini4"]}
    data["tool_supported_apis"]["claude"] = ["claude-sonnet-5-gemini4"]
    api_store.merge_curated_apis(data)
    assert api_store.resolve_api_name(data, "claude-sonnet-5-gemini4") == "gemini-4-argon"
    assert api_store.tool_supports_api(data, "claude", "gemini-4-argon")
    for name, legacy in api_store.LEGACY_CLAUDE_CLIENT_MODELS.items():
        assert api_store.resolve_api_name(data, legacy) == name
        assert not api_store.CLAUDE_CLIENT_MODELS[name].startswith("claude-")


def test_failed_route_refresh_keeps_cached_facts(tmp_path, monkeypatch, route_models):
    data = synced(route_models)
    provider = data["providers"]["inference-hub"]
    data["_model_info"] = {"provider": "inference-hub",
        "source_url": api_metadata.model_info_url(provider), "models": route_models}
    monkeypatch.setattr(api_store, "API_MODELS_FILE", str(tmp_path / "apis.json"))
    monkeypatch.setattr("camc_pkg.api_token.resolve_token", lambda *a, **k: ("test", "test"))
    monkeypatch.setattr(api_store, "fetch_model_catalog", lambda *a, **k:
        ({r["model"] for r in data["apis"].values()}, {}))
    monkeypatch.setattr(api_metadata, "fetch_litellm_cost_map", lambda *a: {})

    def fail(*a, **k):
        raise urllib.error.URLError("unavailable")

    monkeypatch.setattr(api_store, "fetch_model_info", fail)
    result = api_store.check_provider(data)
    assert result["reachable"] is True
    assert result["metadata_error"].startswith("model/info:")
    assert data["apis"]["gemini-4-argon"]["metadata"]["context_window"] == 1048576
    assert "test" not in json.dumps(data["_model_info"])


def test_all_route_models_have_native_compaction_at_or_before_ninety_percent(route_models):
    for name, metadata in route_models.items():
        params = model_parameters(name, metadata)
        context = params['context_window']
        claude = tool_model_parameters('claude', params)['env']
        assert int(claude['CLAUDE_AUTOCOMPACT_PCT_OVERRIDE']) <= 90
        codex = tool_model_parameters('codex', params)['catalog']
        assert 0 < codex['auto_compact_token_limit'] <= context * 90 // 100
        pi = tool_model_parameters('pi', params)
        assert context - pi['compaction']['reserveTokens'] <= context * 90 // 100
        assert pi['compaction']['reserveTokens'] >= pi['model']['maxTokens']


def test_pi_large_explicit_output_reserves_more_than_ten_percent():
    params = model_parameters('test', {'context_window': 1000000,
        'max_output_tokens': 200000}, {'max_output_tokens': 200000})
    pi = tool_model_parameters('pi', params)
    assert pi['compaction']['reserveTokens'] == 200000
