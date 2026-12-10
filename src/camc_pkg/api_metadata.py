"""Model metadata sync (LiteLLM cost map) and agent-facing projections."""

import json
import os
import socket
import time

from camc_pkg.api_tool_adapter import model_parameters, model_policy, positive_tokens, tool_model_parameters

DEFAULT_EFFECTIVE_CONTEXT_PERCENT = 95
CODEX_CATALOG_TEMPLATE_SLUG = "gpt-5.5"
CODEX_MODELS_CACHE_FILE = os.path.expanduser("~/.codex/models_cache.json")

# Claude Code's accepted session effort values. Keep this independent from
# the upstream model metadata: the latter is often absent from IHUB's public
# cost map. A model profile may later narrow/verify the set, but normalization
# must never silently drop Claude's highest supported value.
CLAUDE_EFFORT_OPTIONS = ("low", "medium", "high", "xhigh", "max")
AGENT_EFFORT_OPTIONS = {"claude": CLAUDE_EFFORT_OPTIONS}

# Protocol names persisted in each API profile.  These are deliberately
# short, user-facing names; api_routing maps them to wire protocol ids.
AVAILABLE_ENDPOINTS = ("completions", "messages", "responses")


def normalize_available_endpoints(value):
    """Keep only known endpoint names while preserving configured order."""
    if not isinstance(value, (list, tuple)):
        return []
    result = []
    for endpoint in value:
        endpoint = str(endpoint or "").strip().lower()
        if endpoint in AVAILABLE_ENDPOINTS and endpoint not in result:
            result.append(endpoint)
    return result

# Curated fallbacks when IHUB cost map omits fields (see docs/api-model-metadata.md).
CURATED_METADATA_FALLBACKS = {
    "glm-5.2": {
        "supports_tools": True,
        "supports_reasoning": True,
    },
    "glm-5.3": {
        "supports_tools": True,
        "supports_reasoning": True,
    },
    "deepseek-v4-pro": {
        "supports_tools": True,
        "supports_reasoning": True,
    },
    "qwen3.8-27b": {
        "supports_tools": True,
        "supports_reasoning": True,
    },
    "kimi-k3.1-pro": {
        "supports_tools": True,
        "supports_reasoning": True,
        "supports_vision": True,
    },
    "minimax-m3": {
        "supports_tools": True,
        "supports_reasoning": True,
    },
    "nemotron-3-ultra": {
        "supports_tools": True,
        "supports_reasoning": False,
    },
}

# Exact managed-profile input limits checked against IHUB /model/info on
# 2026-11-23. Offline seed fallback only; live exact-route facts take priority.
# Output budgets remain independent and are not raised to match these limits.
_VERIFIED_INPUT_WINDOWS = {
    "glm-5.2": 1048576, "glm-5.3": 1048576, "deepseek-v4-pro": 1048576,
    "kimi-k3.1-pro": 1000000,
    "minimax-m3": 1048576, "qwen3.8-27b": 229376,
    "nemotron-3-ultra": 1048576,
    "gpt-6.1-sol": 1050000, "gpt-6.1-terra": 922000,
    "gpt-6-astra": 1050000, "gpt-6-sol": 1050000, "gpt-6-luna": 1050000,
    "claude-opus-5.5": 1000000, "claude-sonnet-5.5": 1000000,
    "claude-haiku-5.5": 1000000, "gemini-4-argon": 1048576,
    "grok-4.7": 500000, "deepseek-v4.1-flash": 1048576,
    "glm-5.3-flash": 1048576, "qwen3.8-flash-next": 1000000,
    "nemotron-3.5-super": 1048576,
}
for _api_name, _window in _VERIFIED_INPUT_WINDOWS.items():
    CURATED_METADATA_FALLBACKS.setdefault(_api_name, {})["context_window"] = _window

# Exact IHUB routes rechecked 2026-11-23. These are model capability facts,
# not default generation budgets. Conflicting deployments use the minimum.
_VERIFIED_OUTPUT_LIMITS = {
    "glm-5.2": 32768, "glm-5.3": 128000, "deepseek-v4-pro": 384000,
    "kimi-k3.1-pro": 1048576, "minimax-m3": 131072, "qwen3.8-27b": 32768,
    "nemotron-3-ultra": 32768,
    "gpt-6.1-sol": 128000, "gpt-6.1-terra": 128000,
    "gpt-6-astra": 128000, "gpt-6-sol": 128000, "gpt-6-luna": 128000,
    "claude-opus-5.5": 128000, "claude-sonnet-5.5": 128000,
    "claude-haiku-5.5": 128000, "gemini-4-argon": 1048576,
    "grok-4.7": 500000, "deepseek-v4.1-flash": 1048576,
    "glm-5.3-flash": 128000, "qwen3.8-flash-next": 32768,
    "nemotron-3.5-super": 131072,
}
for _api_name, _limit in _VERIFIED_OUTPUT_LIMITS.items():
    _facts = CURATED_METADATA_FALLBACKS[_api_name]
    _facts["max_output_tokens"] = _limit
    _facts["max_input_tokens"] = _facts["context_window"]

DISPLAY_NAMES = {
    "glm-5.2": "GLM 5.2",
    "glm-5.3": "GLM 5.3",
    "deepseek-v4-pro": "DeepSeek V4 Pro",
    "qwen3.8-27b": "Qwen3.8 27B",
    "kimi-k3.1-pro": "Kimi K3.1 Pro",
    "minimax-m3": "MiniMax M3",
    "nemotron-3-ultra": "Nemotron 3 Ultra",
    "gpt-6.1-sol": "GPT 6.1 Sol",
    "gpt-6.1-terra": "GPT 6.1 Terra",
    "gpt-6-astra": "GPT 6 Astra",
    "gpt-6-sol": "GPT 6 Sol",
    "gpt-6-luna": "GPT 6 Luna",
    "claude-opus-5.5": "Claude Opus 5.5",
    "claude-sonnet-5.5": "Claude Sonnet 5.5",
    "claude-haiku-5.5": "Claude Haiku 5.5",
    "gemini-4-argon": "Gemini 4 Argon",
    "grok-4.7": "Grok 4.7",
    "deepseek-v4.1-flash": "DeepSeek V4.1 Flash",
    "glm-5.3-flash": "GLM 5.3 Flash",
    "qwen3.8-flash-next": "Qwen3.8 Flash Next",
    "nemotron-3.5-super": "Nemotron 3.5 Super (preview)",
}


def _default_reasoning_profile():
    """Return an independent, unverified Claude effort candidate profile."""
    return {
        "supported": list(CLAUDE_EFFORT_OPTIONS),
        "mapping": {
            "claude": {level: level for level in CLAUDE_EFFORT_OPTIONS},
        },
        "verified": False,
        "source": "claude_cli_capability_unverified",
    }


def normalize_reasoning_profile(value):
    """Normalize the durable Claude reasoning profile stored in JSON.

    ``None`` means a new profile and gets the full Claude candidate range.
    Explicit profiles are not widened: a missing mapping remains missing so
    callers can report an unsafe request instead of silently downgrading it.
    """
    if value is None:
        return _default_reasoning_profile()
    raw = value if isinstance(value, dict) else {}
    supported = []
    for level in raw.get("supported") or []:
        level = str(level).strip().lower()
        if level in CLAUDE_EFFORT_OPTIONS and level not in supported:
            supported.append(level)
    mapping = {}
    raw_mapping = raw.get("mapping")
    if isinstance(raw_mapping, dict):
        raw_claude = raw_mapping.get("claude")
        if isinstance(raw_claude, dict):
            for requested, mapped in raw_claude.items():
                requested = str(requested).strip().lower()
                mapped = str(mapped).strip().lower()
                if (requested in CLAUDE_EFFORT_OPTIONS
                        and mapped in CLAUDE_EFFORT_OPTIONS):
                    mapping[requested] = mapped
    codex_mapping = {}
    raw_codex = raw_mapping.get("codex") if isinstance(raw_mapping, dict) else None
    if isinstance(raw_codex, dict):
        for requested, mapped in raw_codex.items():
            requested = str(requested).strip().lower()
            mapped = str(mapped).strip().lower()
            if requested and mapped:
                codex_mapping[requested] = mapped
    result = {
        "supported": supported,
        "mapping": {"claude": mapping},
        "verified": bool(raw.get("verified", False)),
    }
    if codex_mapping:
        result["mapping"]["codex"] = codex_mapping
    raw_default = raw.get("default")
    if isinstance(raw_default, dict) and raw_default.get("codex"):
        result["default"] = {"codex": str(raw_default["codex"]).strip().lower()}
    source = raw.get("source")
    if source:
        result["source"] = str(source)
    return result


def resolve_claude_effort(profile, requested):
    """Resolve a requested Claude effort without lossy implicit fallback."""
    requested = str(requested or "").strip().lower()
    if requested not in CLAUDE_EFFORT_OPTIONS:
        raise ValueError(
            "unknown Claude effort %r (choose: %s)"
            % (requested, ", ".join(CLAUDE_EFFORT_OPTIONS))
        )
    normalized = normalize_reasoning_profile(profile)
    mapped = normalized.get("mapping", {}).get("claude", {}).get(requested)
    if not mapped:
        raise ValueError("no Claude effort mapping for %r" % requested)
    supported = normalized.get("supported") or []
    if requested not in supported:
        raise ValueError("Claude effort %r is not supported by this model" % requested)
    return mapped


def litellm_cost_map_url(provider):
    """LiteLLM cost map lives at host root, not under provider base_url /v1."""
    base = str(provider.get("base_url") if provider else "" or "").rstrip("/")
    if not base:
        return ""
    if base.endswith("/v1"):
        base = base[:-3]
    return base + "/public/litellm_model_cost_map"


def fetch_litellm_cost_map(provider, timeout=30.0):
    """Fetch LiteLLM public cost map (no auth). Returns dict or {}."""
    import urllib.request
    url = litellm_cost_map_url(provider)
    if not url:
        return {}
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return body if isinstance(body, dict) else {}


def model_info_url(provider):
    base = str((provider or {}).get("base_url") or "").rstrip("/")
    path = (provider or {}).get("model_info_path", "/model/info")
    if not base or not path:
        return ""
    if base.endswith("/v1"):
        base = base[:-3]
    return base + "/" + str(path).lstrip("/")


def metadata_from_model_info(body):
    """Exact public model_name -> secret-free, conservative route facts.

    A model may have several deployments. Advertise a field only if every
    deployment supplies it; numeric limits use the minimum, never the max.
    Native supported_endpoints are not IHUB's outward compatibility API.
    """
    rows = body.get("data") if isinstance(body, dict) else body
    if not isinstance(rows, list):
        raise ValueError("model/info did not return a model list")
    grouped = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("model_name"), str):
            continue
        info = row.get("model_info")
        if not isinstance(info, dict):
            info = {}
        # max_tokens can mean combined context in a model/info row.
        public = {key: value for key, value in info.items()
                  if key in ("max_input_tokens", "max_output_tokens", "mode",
                             "supports_function_calling", "supports_reasoning",
                             "supports_vision")}
        grouped.setdefault(row["model_name"], []).append(metadata_from_cost_entry(public))
    result = {}
    for name, deployments in grouped.items():
        merged = {"source": "model_info", "route_count": len(deployments)}
        conflicts = {}
        for field in ("context_window", "max_input_tokens", "max_output_tokens", "mode",
                      "supports_tools", "supports_reasoning", "supports_vision"):
            values = [row.get(field) for row in deployments]
            if any(value is None for value in values):
                continue
            distinct = sorted(set(values), key=str)
            if field in ("context_window", "max_input_tokens", "max_output_tokens"):
                merged[field] = min(values)
            elif field.startswith("supports_"):
                merged[field] = all(values)
            elif len(distinct) == 1:
                merged[field] = values[0]
            if len(distinct) > 1:
                conflicts[field] = distinct
        if conflicts:
            merged["route_conflicts"] = conflicts
        result[name] = merged
    return result


def fetch_model_info(provider, token, timeout=5.0):
    """Read the authenticated route metadata; never store credentials/params."""
    import urllib.request
    url = model_info_url(provider)
    if not url:
        return {}
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = json.loads(response.read().decode("utf-8"))
    return metadata_from_model_info(body)


def metadata_from_cost_entry(entry):
    """Map one LiteLLM cost-map row to camc metadata fields."""
    if not isinstance(entry, dict):
        return {}
    out = {}
    for src, dst in (
        ("max_input_tokens", "context_window"),
        ("max_input_tokens", "max_input_tokens"),
        ("max_output_tokens", "max_output_tokens"),
    ):
        val = entry.get(src)
        if positive_tokens(val) is not None:
            out[dst] = positive_tokens(val)
    # max_tokens is ambiguous (often a combined window), not an output cap.
    if isinstance(entry.get("supports_function_calling"), bool):
        out["supports_tools"] = entry["supports_function_calling"]
    if isinstance(entry.get("supports_reasoning"), bool):
        out["supports_reasoning"] = entry["supports_reasoning"]
    if isinstance(entry.get("supports_vision"), bool):
        out["supports_vision"] = entry["supports_vision"]
    if entry.get("mode"):
        out["mode"] = str(entry.get("mode"))
    if out:
        out["source"] = "litellm_cost_map"
    return out


def apply_metadata_fallbacks(api_key, metadata):
    """Fill gaps from curated seed defaults."""
    merged = dict(metadata or {})
    if isinstance(merged.get("field_sources"), dict):
        merged["field_sources"] = dict(merged["field_sources"])
    fb = CURATED_METADATA_FALLBACKS.get(api_key) or {}
    for key, val in fb.items():
        if merged.get(key) is None:
            merged[key] = val
            merged.setdefault("field_sources", {})[key] = (
                "verified_ihub_20261123" if key in
                ("context_window", "max_input_tokens", "max_output_tokens") or
                api_key == "kimi-k3.1-pro" else "curated_fallback")
    if merged.get("supports_tools") is None:
        merged["supports_tools"] = True
    if merged.get("supports_reasoning") is None:
        merged["supports_reasoning"] = bool(fb.get("supports_reasoning", True))
    # Codex: IHUB GLM/DeepSeek paths use reasoning_content, not OpenAI thinking params.
    if "reasoning_levels" not in merged:
        merged["reasoning_levels"] = []
    if "supports_reasoning_summaries" not in merged:
        merged["supports_reasoning_summaries"] = False
    return merged


def migrate_legacy_output_budget(entry):
    """Move the explicitly tagged old Pi budget out of capability metadata."""
    metadata = entry.get("metadata") or {}
    sources = metadata.get("field_sources") or {}
    if sources.get("max_output_tokens") != "legacy_pi_budget_preserved_20261121":
        return
    budget = positive_tokens(metadata.get("max_output_tokens"))
    if budget and "max_output_tokens" not in model_policy(entry, "pi"):
        entry.setdefault("tool_parameters", {}).setdefault("pi", {})["max_output_tokens"] = budget
    metadata = dict(metadata)
    metadata.pop("max_output_tokens", None)
    metadata["field_sources"] = dict(sources)
    metadata["field_sources"].pop("max_output_tokens", None)
    entry["metadata"] = metadata


def merge_api_metadata(api_key, model_id, cost_map, synced_at=None):
    """Build metadata dict for one API profile."""
    entry = (cost_map or {}).get(model_id) if model_id else None
    meta = metadata_from_cost_entry(entry)
    if not meta.get("source"):
        meta["source"] = "curated_fallback"
    meta = apply_metadata_fallbacks(api_key, meta)
    meta["synced_at"] = synced_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return meta


def sync_metadata_in_data(data, provider, cost_map=None, synced_at=None, model_info=None):
    """Merge metadata into apis.*; return count updated."""
    import urllib.error
    if cost_map is None:
        try:
            cost_map = fetch_litellm_cost_map(provider)
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError, socket.timeout):
            cost_map = {}
    synced_at = synced_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    updated = 0
    provider_ids = [key for key, value in (data.get("providers") or {}).items()
                    if value == provider]
    if model_info is None:
        cached = data.get("_model_info") or {}
        model_info = (cached.get("models") or {} if
                      cached.get("provider") in provider_ids and
                      cached.get("source_url") == model_info_url(provider) else {})
    apis = data.get("apis") or {}
    for key, entry in apis.items():
        if not isinstance(entry, dict):
            continue
        if provider_ids and entry.get("provider") not in provider_ids:
            continue
        model = entry.get("model")
        if not isinstance(model, str) or not model.strip():
            continue
        migrate_legacy_output_budget(entry)
        metadata = merge_api_metadata(key, model.strip(), cost_map, synced_at=synced_at)
        catalog = data.get("_catalog") or {}
        if catalog.get("provider") == entry.get("provider"):
            limits = metadata_from_cost_entry(
                (catalog.get("models") or {}).get(model.strip()))
            if limits:
                limits.pop("source", None)
                metadata.update(limits)
                metadata.setdefault("field_sources", {}).update(
                    {field: "model_catalog" for field in limits})
                metadata["source"] = "model_catalog+" + metadata["source"]
        route = (model_info or {}).get(model.strip()) or {}
        if route:
            # Refresh facts, never infer a generation budget from an old cap.
            metadata.update(route)
            sources = metadata.setdefault("field_sources", {})
            for field in ("context_window", "max_input_tokens", "max_output_tokens", "supports_tools",
                          "supports_reasoning", "supports_vision"):
                if field in route:
                    sources[field] = "model_info"
        entry["metadata"] = metadata
        updated += 1
    if cost_map:
        data["_metadata_catalog"] = {
            "synced_at": synced_at,
            "source_url": litellm_cost_map_url(provider),
            "entry_count": len(cost_map),
        }
    return updated


def resolve_api_metadata(api_name, data=None):
    """Return metadata dict for an API key (loads api-models.json if needed)."""
    from camc_pkg.api_store import get_api_entry, load_api_models

    if data is None:
        data = load_api_models()
    _key, entry = get_api_entry(data, api_name)
    meta = entry.get("metadata")
    # Cost maps can publish useful partial rows (for example output limits or
    # price data without a context window). Preserve every known field and
    # fill only the gaps from curated defaults.
    if isinstance(meta, dict):
        return apply_metadata_fallbacks(_key, meta)
    model = entry.get("model")
    return merge_api_metadata(_key, str(model or ""), {})


def claude_context_env_overrides(api_name, metadata=None, parameters=None):
    """Declare the custom model window and compaction target to Claude Code."""
    if metadata is None:
        meta = resolve_api_metadata(api_name)
    else:
        meta = apply_metadata_fallbacks(api_name, metadata)
    resolved = model_parameters(api_name, meta, parameters)
    return tool_model_parameters("claude", resolved)["env"]


def load_codex_catalog_template(cache_path=None):
    """Clone a known-good Codex model row from ~/.codex/models_cache.json."""
    path = cache_path or CODEX_MODELS_CACHE_FILE
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r") as handle:
            data = json.load(handle)
    except (IOError, ValueError):
        return None
    models = data.get("models") or []
    for model in models:
        if isinstance(model, dict) and model.get("slug") == CODEX_CATALOG_TEMPLATE_SLUG:
            return json.loads(json.dumps(model))
    # Current managed Codex installations may expose only a model alias such
    # as gpt-reserve. Reuse a complete visible coding-model row from that same
    # CLI's cache, rather than requiring a retired public model name. The
    # managed alias may be hidden in the picker; that is not an API denial.
    for model in models:
        if (isinstance(model, dict)
                and model.get("supported_in_api") is True
                and (model.get("visibility") == "list"
                     or model.get("slug") == "gpt-reserve")
                and model.get("shell_type") in ("shell_command", "unified_exec", "default")
                and (isinstance(model.get("base_instructions"), str)
                     or (isinstance(model.get("model_messages"), dict)
                         and isinstance(model["model_messages"].get("instructions_template"), str)))
                and isinstance(model.get("context_window"), int)
                and model["context_window"] > 0):
            return json.loads(json.dumps(model))
    return None


def codex_catalog_model(api_name, metadata=None, template=None, model_id=None,
                        tool_capabilities=None, reasoning=None, parameters=None):
    """One Codex model_catalog.json entry (clone official template + overlay)."""
    meta = apply_metadata_fallbacks(api_name, metadata or {})
    slug = str(model_id or api_name)
    resolved = model_parameters(api_name, meta, parameters)
    entry = template if template is not None else load_codex_catalog_template()
    if not isinstance(entry, dict):
        raise ValueError(
            "No compatible Codex model catalog template found in %s; run `codex` once "
            "to populate models_cache.json"
            % CODEX_MODELS_CACHE_FILE
        )
    entry = json.loads(json.dumps(entry))
    entry["slug"] = slug
    entry["display_name"] = DISPLAY_NAMES.get(str(api_name), slug)
    entry["description"] = "CAM Inference Hub API (%s)" % api_name
    entry.update(tool_model_parameters("codex", resolved)["catalog"])
    entry["effective_context_window_percent"] = DEFAULT_EFFECTIVE_CONTEXT_PERCENT
    entry["supported_reasoning_levels"] = list(meta.get("reasoning_levels") or [])
    entry["supports_reasoning_summaries"] = bool(meta.get("supports_reasoning_summaries"))
    entry["supports_parallel_tool_calls"] = bool(meta.get("supports_tools", True))
    capabilities = tool_capabilities if isinstance(tool_capabilities, dict) else {}
    if "supports_search_tool" in capabilities:
        entry["supports_search_tool"] = bool(capabilities["supports_search_tool"])
    entry["supported_in_api"] = True
    entry["visibility"] = "list"
    entry["priority"] = 1000
    codex_mapping = ((reasoning or {}).get("mapping") or {}).get("codex") or {}
    if codex_mapping:
        descriptions = {
            str(row.get("effort")): str(row.get("description") or "")
            for row in (entry.get("supported_reasoning_levels") or [])
            if isinstance(row, dict) and row.get("effort")
        }
        entry["supported_reasoning_levels"] = [
            {"effort": effort,
             "description": descriptions.get(effort) or
                            ("Mapped by CAMC to %s" % mapped)}
            for effort, mapped in codex_mapping.items()
        ]
        entry["default_reasoning_level"] = str(
            ((reasoning or {}).get("default") or {}).get("codex") or
            next(iter(codex_mapping)))
        entry["default_reasoning_summary"] = "none"
    elif not entry.get("supported_reasoning_levels"):
        entry["default_reasoning_level"] = "low"
        entry["default_reasoning_summary"] = "none"
    return entry


def codex_catalog_models(default_api_name, data=None, template=None,
                         require_endpoint=None):
    """Build a Codex catalog for every enabled, compatible API profile.

    The selected profile is always included first, even when its enabled flag
    is stale or absent. Direct Responses runs include only profiles that
    advertise the native ``responses`` endpoint.
    """
    if data is None:
        from camc_pkg.api_store import load_api_models
        data = load_api_models()
    apis = data.get("apis") if isinstance(data, dict) else {}
    apis = apis if isinstance(apis, dict) else {}
    default_name = str(default_api_name or "").strip()
    selected_entry = apis.get(default_name)
    selected_entry = selected_entry if isinstance(selected_entry, dict) else {}
    selected_provider = (selected_entry.get("provider") or
                         (data.get("default_provider") if isinstance(data, dict)
                          else None))
    names = []
    for name in sorted(apis):
        entry = apis.get(name)
        if not isinstance(entry, dict) or entry.get("enabled") is not True:
            continue
        entry_provider = entry.get("provider") or (
            data.get("default_provider") if isinstance(data, dict) else None)
        if selected_provider and entry_provider != selected_provider:
            continue
        if (require_endpoint
                and require_endpoint not in normalize_available_endpoints(
                    entry.get("available_endpoints"))):
            continue
        names.append(str(name))
    if default_name in names:
        names.remove(default_name)
    if default_name:
        names.insert(0, default_name)

    rows = []
    seen_slugs = set()
    for name in names:
        from camc_pkg.api_store import tool_supports_api
        if not tool_supports_api(data, "codex", name):
            continue
        metadata = resolve_api_metadata(name, data=data)
        entry = apis.get(name) or {}
        slug = str(entry.get("model") or name)
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        rows.append(codex_catalog_model(
            name, metadata, template=template, model_id=entry.get("model"),
            tool_capabilities=(entry.get("tool_capabilities") or {}).get("codex"),
            reasoning=entry.get("reasoning"), parameters=model_policy(entry, "codex")))
    return rows


def write_codex_model_catalog(catalog_path, api_name, metadata=None, data=None,
                              require_endpoint=None, model_id=None,
                              resolved_parameters=None):
    """Write an agent-owned Codex model catalog for ``--api``."""
    if data is None:
        from camc_pkg.api_store import load_api_models
        data = load_api_models()
    rows = codex_catalog_models(
        api_name, data=data, require_endpoint=require_endpoint)
    if metadata and rows:
        # Keep the caller's freshly resolved metadata for the selected row;
        # the remaining rows come from the durable api-models.json matrix.
        selected = ((data or {}).get("apis") or {}).get(api_name) or {}
        capabilities = (selected.get("tool_capabilities") or {}).get("codex")
        if capabilities is None and "supports_search_tool" in rows[0]:
            capabilities = {"supports_search_tool": rows[0]["supports_search_tool"]}
        rows[0] = codex_catalog_model(
            api_name, metadata, model_id=model_id,
            tool_capabilities=capabilities,
            reasoning=selected.get("reasoning"), parameters=model_policy(selected, "codex"))
    if resolved_parameters and rows:
        rows[0].update(tool_model_parameters("codex", resolved_parameters)["catalog"])
    payload = {"models": rows}
    os.makedirs(os.path.dirname(catalog_path), exist_ok=True)
    tmp = catalog_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, catalog_path)
    return catalog_path


def curated_api_keys():
    from camc_pkg.api_store import CURATED_APIS
    return [key for key, _model, _aliases in CURATED_APIS]
