"""Focused contracts for proxy-backed API routing."""

import json

import pytest

from camc_pkg.api_metadata import codex_catalog_models
from camc_pkg.api_resolver import resolve_run_plan
from camc_pkg.api_store import ensure_ready, resolve_api_name


@pytest.fixture
def api_models_file(monkeypatch, tmp_path):
    path = tmp_path / "api-models.json"
    monkeypatch.setattr("camc_pkg.api_store.API_MODELS_FILE", str(path))
    monkeypatch.setattr("camc_pkg.api_store.CAM_DIR", str(tmp_path))
    return path


def test_seed_declares_versioned_tool_api_routing(api_models_file):
    data = ensure_ready()

    assert data["version"] == "1.0.5"
    assert data["tool_supported_endpoints"] == {
        "claude": ["messages"],
        "codex": ["responses"],
        "pi": ["completions", "responses", "messages"],
    }
    assert data["tool_base_url_suf"] == {"claude": "", "codex": "/v1", "pi": "/v1"}
    assert "claude-opus-5-k3" not in data["tool_supported_apis"]["claude"]
    assert "opus-k31p" in data["tool_supported_apis"]["claude"]
    assert "kimi-k3.1-pro" in data["tool_supported_apis"]["codex"]
    assert data["apis"]["kimi-k3.1-pro"]["tool_capabilities"]["codex"] == {
        "supports_search_tool": False,
    }
    assert data["apis"]["glm-5.2"]["reasoning"]["mapping"]["codex"] == {
        "none": "none", "low": "high", "medium": "high",
        "high": "high", "xhigh": "max", "max": "max",
    }
    assert data["apis"]["glm-5.2"]["reasoning"]["default"]["codex"] == "high"


def test_latest_kimi_does_not_inherit_unverified_k3_effort_mapping(api_models_file):
    data = ensure_ready()
    assert data["version"] == "1.0.5"
    reasoning = data["apis"]["kimi-k3.1-pro"]["reasoning"]
    assert "codex" not in reasoning["mapping"]
    assert "codex" not in reasoning.get("default", {})
    assert reasoning["verified"] is False


def test_latest_kimi_claude_alias_resolves_to_verified_messages_model(api_models_file):
    data = ensure_ready()
    data["apis"]["kimi-k3.1-pro"]["enabled"] = True
    with open(api_models_file, "w") as handle:
        json.dump(data, handle)

    plan = resolve_run_plan("claude", "opus-k31p", proxy=True)
    assert plan["model"] == "provider/moonshotai/kimi-k3.1-pro"
    assert plan["env"]["ANTHROPIC_MODEL"] == "opus-k31p"
    assert plan["model_parameters"]["context_window"] == 1000000


def test_codex_catalog_uses_upstream_slug_and_disables_search(api_models_file):
    data = ensure_ready()
    data["apis"]["kimi-k3.1-pro"]["enabled"] = True

    rows = codex_catalog_models("kimi-k3.1-pro", data=data,
                                template={"shell_type": "default"},
                                require_endpoint="responses")

    assert rows[0]["slug"] == "provider/moonshotai/kimi-k3.1-pro"
    assert rows[0]["supports_search_tool"] is False


def test_legacy_k3_phase_profiles_migrate_to_one_canonical_profile(api_models_file):
    """Retired low/high/max profiles must not survive an API refresh."""
    data = ensure_ready()
    data["version"] = "1.0.4"
    canonical = data["apis"].pop("kimi-k3.1-pro")
    for phase in ("low", "high", "max"):
        data["apis"]["kimi-k3-" + phase] = dict(canonical)
    data["apis"]["kimi-k3-max"]["enabled"] = True
    with open(api_models_file, "w") as handle:
        json.dump(data, handle)

    refreshed = ensure_ready()

    assert refreshed["version"] == "1.0.5"
    assert "kimi-k3.1-pro" in refreshed["apis"]
    assert not {"kimi-k3-low", "kimi-k3-high", "kimi-k3-max"}.intersection(
        refreshed["apis"]
    )
    assert refreshed["apis"]["kimi-k3.1-pro"]["model"] == (
        "provider/moonshotai/kimi-k3.1-pro"
    )
    assert "kimi-k3.1-pro" in refreshed["tool_supported_apis"]["codex"]
    assert resolve_api_name(refreshed, "kimi-k3-max") == "kimi-k3.1-pro"
