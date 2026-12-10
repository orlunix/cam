"""Model catalog refresh, compatibility and existing-configuration regressions."""

import copy
import io
import json
import urllib.error

import pytest

from camc_pkg import api_store
from camc_pkg.api_metadata import sync_metadata_in_data, load_codex_catalog_template
from camc_pkg.api_resolver import resolve_run_plan


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(api_store, "API_MODELS_FILE", str(tmp_path / "apis.json"))
    monkeypatch.setattr(api_store, "CAM_DIR", str(tmp_path))
    monkeypatch.setattr("camc_pkg.api_token.resolve_token", lambda *a, **k: ("test", "test"))
    monkeypatch.setattr("camc_pkg.api_metadata.fetch_litellm_cost_map", lambda p: {})
    return api_store._default_seed()


def refresh(data, monkeypatch, models):
    monkeypatch.setattr(api_store, "fetch_model_catalog",
                        lambda *a, **kw: (set(models), models))
    return api_store.check_provider(data)


@pytest.mark.parametrize("name,model,tool", [
    ("gpt-6.1-sol", "gpt-6.1-sol", "codex"),
    ("gpt-6.1-terra", "gpt-6.1-terra", "codex"),
    ("claude-opus-5.5", "claude-opus-5.5", "claude"),
    ("claude-sonnet-5.5", "claude-sonnet-5.5", "claude"),
    ("claude-haiku-5.5", "claude-haiku-5.5", "claude"),
    ("deepseek-v4.1-flash", "deepseek-v4.1-flash", "codex"),
    ("glm-5.3-flash", "glm-5.3-flash", "claude"),
    ("qwen3.8-flash-next", "qwen3.8-flash-next", "codex"),
    ("gemini-4-argon", "gemini-4-argon", "claude"),
    ("grok-4.7", "grok-4.7", "codex"),
    ("nemotron-3.5-super", "nemotron-3.5-super", "claude"),
])
def test_new_profiles_refresh_and_resolve_without_changing_login(store, monkeypatch, name, model, tool):
    # An existing installation has older lists, not the new seed's lists.
    store["tool_supported_apis"] = {"claude": ["glm-5.2"], "codex": ["glm-5.2"]}
    result = refresh(store, monkeypatch, {model: {"mode": "responses" if tool == "codex" else "chat"}})
    assert result["reachable"]
    assert store["apis"][name]["enabled"] is True
    plan = resolve_run_plan(tool, name)
    assert plan["model"] == model
    assert store.get("defaults", {}) == {}
    assert store["apis"]["gpt-6-luna"]["enabled"] is False


def test_refresh_uses_same_model_catalog_id_and_cached_reload_keeps_it(store, monkeypatch):
    canonical = "provider/zai-org/glm-5.3"
    store["defaults"] = {"codex": ["glm-5.3"]}
    store["apis"]["glm-5.3"]["reasoning"] = {"mapping": {"codex": {"low": "low"}}}
    refresh(store, monkeypatch, {canonical: {"max_input_tokens": 1048576}})
    again = api_store.ensure_ready()
    assert again["apis"]["glm-5.3"]["model"] == canonical
    assert again["apis"]["glm-5.3"]["client_models"]["codex"] == canonical
    assert again["defaults"] == {"codex": ["glm-5.3"]}
    assert again["apis"]["glm-5.3"]["reasoning"]["mapping"]["codex"]["low"] == "low"


def test_catalog_does_not_switch_model_generations_or_import_non_coding_models(store, monkeypatch):
    refresh(store, monkeypatch, {
        "provider/zai-org/glm-5.3": {},
        "provider/nemotron-3.5-embed-1b-bf16": {"mode": "embedding"},
    })
    assert store["apis"]["glm-5.2"]["enabled"] is False
    assert not any("embed" in name for name in store["apis"])


def test_refresh_keeps_custom_profiles_provider_and_allowed_entries(store, monkeypatch):
    store["providers"]["inference-hub"]["base_url"] = "https://my-hub.example/v1"
    store["providers"]["other"] = {"base_url": "https://other.example"}
    custom = {"provider": "other", "model": "private", "enabled": True,
              "available_endpoints": ["responses"], "allow_run": True, "aliases": ["mine"]}
    store["apis"]["private"] = copy.deepcopy(custom)
    store["tool_supported_apis"]["codex"].append("private")
    refresh(store, monkeypatch, {"gpt-6.1-sol": {}})
    assert store["apis"]["private"]["enabled"] is True
    assert store["apis"]["private"]["model"] == "private"
    assert "private" in store["tool_supported_apis"]["codex"]
    assert store["providers"]["inference-hub"]["base_url"] == "https://my-hub.example/v1"


def test_refresh_failure_preserves_enabled_models_and_last_catalog(store, monkeypatch):
    store["apis"]["glm-5.3"]["enabled"] = True
    store["_catalog"] = {"provider": "inference-hub", "ids": ["old"]}
    before = copy.deepcopy(store)

    def fail(*a, **kw):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(api_store, "fetch_model_catalog", fail)
    assert api_store.check_provider(store)["reachable"] is False
    assert store == before


def test_unknown_policy_alias_does_not_disable_valid_models(store):
    store["tool_supported_apis"]["codex"].insert(0, "retired-model-alias")
    assert api_store.tool_supports_api(store, "codex", "gpt-6.1-sol")
    assert not api_store.tool_supports_api(store, "claude", "gpt-6.1-sol")
    assert api_store.tool_supports_api(store, "claude", "kimi-k3.1-pro")


def test_ordinary_load_preserves_explicit_tool_restriction(store):
    store["tool_supported_apis"]["codex"] = ["glm-5.2"]
    api_store.merge_curated_apis(store)
    assert store["tool_supported_apis"]["codex"] == ["glm-5.2"]


def test_live_catalog_limits_override_stale_cost_map_without_claiming_new_endpoints(store):
    model = "claude-sonnet-5.5"
    store["_catalog"] = {"provider": "inference-hub", "models": {
        model: {"max_input_tokens": 1000000, "max_output_tokens": 128000, "mode": "chat"}}}
    sync_metadata_in_data(store, store["providers"]["inference-hub"], cost_map={
        model: {"max_input_tokens": 200000, "supports_function_calling": True}})
    metadata = store["apis"]["claude-sonnet-5.5"]["metadata"]
    assert metadata["context_window"] == 1000000
    assert metadata["max_output_tokens"] == 128000
    assert metadata["supports_tools"] is True
    assert store["apis"]["gpt-6.1-sol"]["available_endpoints"] == ["responses"]


def test_fetch_preserves_old_id_only_contract_and_returns_secret_free_details(monkeypatch):
    body = json.dumps({"data": [{"id": "model", "max_input_tokens": 4000,
                                 "mode": "responses", "secret": "do-not-store"}]}).encode()

    class Response(io.BytesIO):
        pass

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: Response(body))
    provider = {"base_url": "https://hub.example", "catalog_path": "/v1/models"}
    assert api_store.fetch_model_catalog(provider, "test-token") == {"model"}
    ids, metadata = api_store.fetch_model_catalog(provider, "test-token", include_metadata=True)
    assert ids == {"model"}
    assert metadata == {"model": {"max_input_tokens": 4000, "mode": "responses"}}


@pytest.mark.parametrize("slug", ["gpt-6.1-sol", "gpt-reserve"])
@pytest.mark.parametrize("message_instructions", [False, True])
def test_current_codex_cache_works_without_retired_gpt55(tmp_path, slug, message_instructions):
    path = tmp_path / "models_cache.json"
    row = {"slug": slug, "supported_in_api": True,
           "visibility": "hide" if slug == "gpt-reserve" else "list",
           "shell_type": "shell_command", "base_instructions": "coding instructions",
           "context_window": 272000}
    if message_instructions:
        row.pop("base_instructions")
        row["model_messages"] = {"instructions_template": "coding instructions"}
    path.write_text(json.dumps({"models": [row]}))
    template = load_codex_catalog_template(str(path))
    assert template == row
    template["slug"] = "my-api"
    assert json.loads(path.read_text())["models"][0]["slug"] == slug


def test_incomplete_or_hidden_codex_cache_is_not_a_model_template(tmp_path):
    path = tmp_path / "models_cache.json"
    path.write_text(json.dumps({"models": [
        {"slug": "embedding", "supported_in_api": True, "visibility": "list"},
        {"slug": "auto-review", "supported_in_api": True, "visibility": "hide",
         "shell_type": "shell_command", "base_instructions": "review", "context_window": 200000},
    ]}))
    assert load_codex_catalog_template(str(path)) is None


RETIRED_PROFILES = [
    ("deepseek-v4-flash", "deepseek-ai", "deepseek-v4-flash", "ds-v4-flash", "claude-haiku-5-dsv4f"),
    ("kimi-k2.6", "moonshotai", "kimi-k2.6", "kimi", "claude-sonnet-5-kimi26"),
    ("kimi-k2.7", "moonshotai", "kimi-k2.7", "k2.7", "claude-sonnet-5-kimi27"),
    ("qwen3-5-397b", "qwen", "qwen3-5-397b-a17b", "qwen3.5", None),
]


def test_seed_has_21_profiles_and_no_retired_metadata():
    from camc_pkg import api_metadata

    data = api_store._default_seed()
    assert len(data["apis"]) == 21
    assert {"deepseek-v4.1-flash", "kimi-k3.1-pro", "qwen3.8-27b",
            "qwen3.8-flash-next", "deepseek-v4-pro"}.issubset(data["apis"])
    for name, _vendor, _model, alias, client in RETIRED_PROFILES:
        assert name not in data["apis"]
        assert name not in api_metadata.DISPLAY_NAMES
        assert name not in api_metadata.CURATED_METADATA_FALLBACKS
        for reference in (name, alias, client):
            if reference:
                with pytest.raises(ValueError, match="unknown API"):
                    api_store.resolve_api_name(data, reference)


@pytest.mark.parametrize("name,vendor,model,alias,client", RETIRED_PROFILES)
@pytest.mark.parametrize("prefix", ["models", "site"])
@pytest.mark.parametrize("refresh_tool_support", [False, True])
def test_retired_profiles_and_references_are_removed_without_replacement(
        store, name, vendor, model, alias, client, prefix, refresh_tool_support):
    model_id = "%s/%s/%s-%s" % (prefix, vendor, "dep" if prefix == "models" else "eccn", model)
    store["apis"][name] = {
        "provider": "inference-hub", "model": model_id, "enabled": True,
        "aliases": [alias] + ([client] if client else []),
        "legacy_aliases": ["old-model-alias"],
    }
    custom = {"provider": "custom", "model": "vendor/custom", "aliases": ["mine"],
              "enabled": True, "available_endpoints": ["responses"]}
    store["apis"]["my-model"] = copy.deepcopy(custom)
    providers = copy.deepcopy(store["providers"])
    references = [name, alias.upper(), model_id, "old-model-alias"]
    if client:
        references.append(client)
    store["defaults"] = {"codex": references + ["glm-5.3", "mine"], "claude": references}
    store["tool_supported_apis"] = {
        "codex": references + ["glm-5.3", "my-model"], "claude": references}

    api_store.merge_curated_apis(store, refresh_tool_support=refresh_tool_support)

    assert name not in store["apis"]
    assert store["apis"]["my-model"] == custom
    assert store["providers"] == providers
    assert store["defaults"] == {"codex": ["glm-5.3", "mine"], "claude": []}
    assert api_store.resolve_tool_default_api(store, "claude") is None
    assert "my-model" in store["tool_supported_apis"]["codex"]
    for reference in references:
        assert all(reference not in values for values in store["tool_supported_apis"].values())
        with pytest.raises(ValueError, match="unknown API"):
            api_store.resolve_api_name(store, reference)
    first = copy.deepcopy(store)
    api_store.merge_curated_apis(store, refresh_tool_support=refresh_tool_support)
    assert store == first


def test_retirement_preserves_aliases_owned_by_surviving_custom_profiles(store):
    store["apis"]["deepseek-v4-flash"] = {
        "model": "vendor/shared-model", "aliases": ["shared-alias"]}
    store["apis"]["my-model"] = {
        "model": "vendor/shared-model", "aliases": ["shared-alias"]}
    store["defaults"] = {"codex": ["shared-alias"]}
    api_store.merge_curated_apis(store)
    assert api_store.resolve_api_name(store, "shared-alias") == "my-model"
    assert store["defaults"] == {"codex": ["shared-alias"]}


def test_saved_retired_profile_stays_removed_on_repeated_load(store):
    store["apis"]["kimi-k2.7"] = {"model": "provider/moonshotai/kimi-k2.7",
                                  "aliases": ["k2.7"], "enabled": True}
    api_store.save_api_models(store)
    for _ in range(2):
        current = api_store.ensure_ready()
        assert len(current["apis"]) == 21
        assert "kimi-k2.7" not in api_store.load_api_models()["apis"]
