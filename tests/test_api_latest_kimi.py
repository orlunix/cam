"""Only the latest managed Kimi is listed; old selections migrate safely."""

import copy

import pytest

from camc_pkg import api_metadata, api_store


LATEST = "kimi-k3.1-pro"
MODEL = "provider/moonshotai/kimi-k3.1-pro"


@pytest.mark.parametrize("name", api_store.LEGACY_KIMI_K3_PROFILES)
def test_older_managed_kimi_migrates_options_without_old_model_facts(name):
    data = api_store._default_seed()
    data["apis"].pop(LATEST)
    data["apis"][name] = {
        "provider": api_store.DEFAULT_PROVIDER,
        "model": "models/moonshotai/dep-" + name,
        "enabled": True,
        "enabled_reason": "old-probe",
        "metadata": {"context_window": 1048576},
        "available_endpoints": ["responses"],
        "reasoning": {"verified": True, "mapping": {"codex": {"low": "max"}}},
        "parameters": {"context_window": 400000},
        "tool_parameters": {"pi": {"max_output_tokens": 4096}},
        "tool_overrides": {"claude": {"tool_env": {"MY_SETTING": "yes"}}},
        "aliases": ["my-kimi"],
        "legacy_aliases": ["older-kimi"],
    }
    data["defaults"] = {"codex": [name]}
    data["tool_supported_apis"]["codex"] = [name, name]
    api_store.merge_curated_apis(data)

    assert not set(api_store.LEGACY_KIMI_K3_PROFILES).intersection(data["apis"])
    entry = data["apis"][LATEST]
    assert entry["model"] == MODEL
    assert entry["enabled"] is False  # Recheck the new version, not old status.
    assert "metadata" not in entry
    assert "enabled_reason" not in entry
    assert "messages" in entry["available_endpoints"]
    assert "codex" not in entry["reasoning"]["mapping"]
    assert entry["reasoning"]["verified"] is False
    assert entry["parameters"] == {"context_window": 400000}
    assert entry["tool_parameters"]["pi"]["max_output_tokens"] == 4096
    assert entry["tool_overrides"]["claude"]["tool_env"]["MY_SETTING"] == "yes"
    assert data["defaults"] == {"codex": [LATEST]}
    assert data["tool_supported_apis"]["codex"] == [LATEST]
    for alias in (name, "my-kimi", "older-kimi", "opus-k31p", "k3"):
        assert api_store.resolve_api_name(data, alias) == LATEST
    assert [row["name"] for row in api_store.list_apis(data, show_all=True)
            if row["name"].startswith("kimi-")] == [LATEST]


def test_new_kimi_settings_win_and_repeated_merge_is_idempotent():
    data = api_store._default_seed()
    entry = data["apis"][LATEST]
    entry.update({"enabled": True, "metadata": {"context_window": 1000000},
                  "parameters": {"context_window": 500000}})
    data["apis"]["kimi-k3"] = {
        "provider": api_store.DEFAULT_PROVIDER,
        "parameters": {"context_window": 400000},
        "tool_overrides": {"pi": {"tool_env": {"KEEP": "yes"}}},
    }
    api_store.merge_curated_apis(data)
    assert data["apis"][LATEST]["parameters"] == {"context_window": 500000}
    assert data["apis"][LATEST]["metadata"] == {"context_window": 1000000}
    assert data["apis"][LATEST]["enabled"] is True
    before = copy.deepcopy(data)
    api_store.merge_curated_apis(data)
    assert data == before


@pytest.mark.parametrize("with_managed_phase", [False, True])
def test_independently_configured_older_kimi_provider_is_preserved(with_managed_phase):
    data = api_store._default_seed()
    custom = {"provider": "private", "model": "private/kimi",
              "aliases": ["private-kimi"], "enabled": True}
    data["apis"]["kimi-k3"] = copy.deepcopy(custom)
    if with_managed_phase:
        data["apis"]["kimi-k3-high"] = {"provider": api_store.DEFAULT_PROVIDER}
    data["defaults"] = {"codex": ["kimi-k3"]}
    data["tool_supported_apis"]["codex"] = ["kimi-k3"]
    api_store.merge_curated_apis(data)
    assert data["apis"]["kimi-k3"] == custom
    assert data["defaults"]["codex"] == ["kimi-k3"]
    assert data["tool_supported_apis"]["codex"] == ["kimi-k3"]
    assert api_store.resolve_api_name(data, "kimi-k3") == "kimi-k3"
    assert api_store.resolve_api_name(data, "private-kimi") == "kimi-k3"


def test_old_model_metadata_is_not_advertised_as_current():
    assert "kimi-k3" not in api_metadata.DISPLAY_NAMES
    assert "kimi-k3" not in api_metadata.CURATED_METADATA_FALLBACKS
    metadata = api_metadata.merge_api_metadata(LATEST, MODEL, {})
    assert metadata["context_window"] == 1000000
    assert metadata["field_sources"]["context_window"] == "verified_ihub_20261123"
