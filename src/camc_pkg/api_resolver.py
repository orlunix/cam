"""RunResolver: tool + API profile -> direct native endpoint plan."""

import hashlib
import json
import os
import re
import shutil
import stat
import time
from urllib.parse import urlparse

from camc_pkg import CAM_DIR
from camc_pkg.api_routing import build_routing_plan
from camc_pkg.api_tool_adapter import (
    api_tool_overrides, model_parameters, model_policy, tool_model_parameters,
)
from camc_pkg.api_store import (
    CURATED_APIS,
    LEGACY_CLAUDE_CLIENT_MODELS,
    check_provider,
    ensure_ready,
    get_api_entry,
    get_provider,
    resolve_api_name,
    tool_api_config,
    tool_supports_api,
)

# Cursor remains login-only.
API_SUPPORTED_TOOLS = frozenset(["claude", "codex", "pi"])
CURATED_API_KEYS = frozenset(key for key, _model, _aliases in CURATED_APIS)

# One shared Claude Code config for all --api runs (onboarding once).
CLAUDE_API_CONFIG_DIR = os.path.join(CAM_DIR, "claude-api")
# Retained only to clean up homes created by releases predating unified
# adapter-owned overlays. No current launch path writes here.
LEGACY_CODEX_API_CONFIG_DIR = os.path.expanduser("~/.codex-api")
CODEX_API_PROVIDER = "camc-ihub"
CODEX_API_ENV_KEY = "CAMC_CODEX_API_KEY"
PI_API_PROVIDER = "camc-ihub"
PI_API_ENV_KEY = "CAMC_PI_API_KEY"


def supported_api_models_text():
    """Comma-separated curated API keys for error messages."""
    return ", ".join(sorted(CURATED_API_KEYS))


def is_api_runnable(api_key, api_entry):
    """Whether camc run --api may use this API profile today."""
    if api_entry.get("allow_run") is True:
        return True
    return api_key in CURATED_API_KEYS


def validate_api_run(tool, api_key, api_entry=None):
    """Raise ValueError if tool/model is not supported for --api today."""
    if tool not in API_SUPPORTED_TOOLS:
        raise ValueError(
            "--api is currently only supported for Claude, Codex and Pi; tool %r is not "
            "supported for API profiles. "
            "Supported models: %s."
            % (tool, supported_api_models_text())
        )
    entry = api_entry or {}
    if not is_api_runnable(api_key, entry):
        raise ValueError(
            "API %r is not supported for --api. "
            "Only curated Inference Hub models are supported: %s. "
            "Custom providers: set allow_run=true in api-models.json (see docs/api-routing.md). "
            "Run: camc api check"
            % (api_key, supported_api_models_text())
        )


def ensure_claude_api_config_dir():
    """Seed ~/.cam/claude-api/ so first-run dialogs only happen once."""
    os.makedirs(CLAUDE_API_CONFIG_DIR, exist_ok=True)
    settings_path = os.path.join(CLAUDE_API_CONFIG_DIR, "settings.json")
    claude_path = os.path.join(CLAUDE_API_CONFIG_DIR, ".claude.json")
    if os.path.isfile(settings_path) and os.path.isfile(claude_path):
        return CLAUDE_API_CONFIG_DIR

    settings = {"theme": "dark"}
    claude_json = {
        "numStartups": 1,
        "customApiKeyResponses": {
            "approved": ["sk-camc-local"],
            "rejected": [],
        },
        "tipsHistory": {"new-user-warmup": 1},
    }
    # Reuse any existing onboarded claude-* profile as donor.
    try:
        for name in sorted(os.listdir(CAM_DIR)):
            if not name.startswith("claude-"):
                continue
            donor = os.path.join(CAM_DIR, name)
            try:
                with open(os.path.join(donor, "settings.json"), "r") as f:
                    settings = json.load(f)
            except (IOError, ValueError):
                pass
            try:
                with open(os.path.join(donor, ".claude.json"), "r") as f:
                    raw = json.load(f)
                claude_json["numStartups"] = max(int(raw.get("numStartups") or 1), 1)
                if isinstance(raw.get("customApiKeyResponses"), dict):
                    approved = list(raw["customApiKeyResponses"].get("approved") or [])
                    if "sk-camc-local" not in approved:
                        approved.append("sk-camc-local")
                    claude_json["customApiKeyResponses"] = {
                        "approved": approved,
                        "rejected": list(raw["customApiKeyResponses"].get("rejected") or []),
                    }
                if isinstance(raw.get("tipsHistory"), dict):
                    claude_json["tipsHistory"] = dict(raw["tipsHistory"])
            except (IOError, ValueError):
                pass
            break
    except OSError:
        pass

    with open(settings_path, "w") as f:
        json.dump(settings, f, indent=2)
        f.write("\n")
    with open(claude_path, "w") as f:
        json.dump(claude_json, f, indent=2)
        f.write("\n")
    return CLAUDE_API_CONFIG_DIR


def _without_codex_api_overrides(content, provider):
    """Remove only CamC-owned top-level keys and provider table."""
    kept = []
    current = ""
    provider_table = "model_providers.%s" % provider
    for line in str(content or "").splitlines(True):
        stripped = line.strip()
        match = re.match(r"^\[([^\]]+)\]\s*(?:#.*)?$", stripped)
        if match:
            current = match.group(1).strip()
            if current == provider_table or current.startswith(provider_table + "."):
                continue
        if current == provider_table or current.startswith(provider_table + "."):
            continue
        if not current and re.match(
                r"^(model|model_provider|model_catalog_json)\s*=", stripped):
            continue
        kept.append(line)
    return "".join(kept)


def _write_codex_api_config(config_dir, base_url, api_name,
                            require_endpoint="responses", model_id=None,
                            config_file="config.toml",
                            catalog_file="camc-model-catalog.json",
                            wire_api="responses", resolved_parameters=None):
    """Overlay API routing onto one already isolated Codex home."""
    from camc_pkg.api_metadata import resolve_api_metadata, write_codex_model_catalog

    base_url = str(base_url or "").rstrip("/")
    if not base_url:
        raise ValueError("Codex API runtime requires an API base URL")
    os.makedirs(config_dir, exist_ok=True)
    api_name = str(api_name or "api")
    model_id = str(model_id or api_name)
    catalog_path = os.path.join(config_dir, catalog_file)
    metadata = resolve_api_metadata(api_name)
    write_codex_model_catalog(
        catalog_path, api_name, metadata, require_endpoint=require_endpoint,
        model_id=model_id, resolved_parameters=resolved_parameters)
    config_path = os.path.join(config_dir, config_file)
    try:
        with open(config_path, "r") as handle:
            existing = handle.read()
    except IOError:
        existing = ""
    marker = ""
    if existing.startswith("# camc-runtime-home:"):
        marker, _separator, existing = existing.partition("\n")
        marker += "\n"
    existing = _without_codex_api_overrides(existing, CODEX_API_PROVIDER)
    content = marker + (
        'model = %s\n'
        'model_provider = %s\n'
        'model_catalog_json = %s\n'
        '\n'
    ) % (json.dumps(model_id), json.dumps(CODEX_API_PROVIDER),
         json.dumps(catalog_path))
    if existing.strip():
        content += existing.rstrip() + "\n\n"
    content += (
        '[model_providers.%s]\n'
        'name = %s\n'
        'base_url = %s\n'
        'env_key = %s\n'
        'wire_api = %s\n'
    ) % (
        CODEX_API_PROVIDER,
        json.dumps("CAM Inference Hub"),
        json.dumps(base_url),
        json.dumps(CODEX_API_ENV_KEY),
        json.dumps(wire_api),
    )
    tmp = config_path + ".tmp.%d" % os.getpid()
    try:
        with open(tmp, "w") as handle:
            handle.write(content)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp, config_path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return config_dir


def _pi_compat_overrides(provider, profile):
    """Keep native Pi compatibility settings; profile values take precedence."""
    result = {}
    for source in (provider, profile):
        options = source.get("compat", {})
        if not isinstance(options, dict):
            raise ValueError("Pi compat must be an object")
        for key in ("allowEmptySignature", "sendSessionAffinityHeaders"):
            if key in options and not isinstance(options[key], bool):
                raise ValueError("Pi compat.%s must be a boolean" % key)
        if ("sessionAffinityFormat" in options and options["sessionAffinityFormat"]
                not in ("openai", "openai-nosession", "openrouter")):
            raise ValueError("Pi compat.sessionAffinityFormat is invalid")
        result.update(options)
    return result


def _write_pi_api_config(config_dir, base_url, plan):
    """Write the selected provider's supported model catalog into an owned Pi home."""
    from camc_pkg.runtime_env import _read_managed_marker, _RUNTIME_HOME_MARKER
    marker = _read_managed_marker(config_dir, _RUNTIME_HOME_MARKER) or {}
    if (os.path.islink(config_dir) or
            marker.get("schema") != "camc-runtime-home/1" or
            marker.get("owner_id") != os.path.basename(config_dir) or
            os.stat(config_dir).st_uid != os.getuid()):
        raise ValueError("Pi API configuration requires a camc-owned home")
    paths = {name: os.path.join(config_dir, name)
             for name in ("models.json", "settings.json")}
    for path in paths.values():
        if os.path.islink(path):
            raise ValueError("Pi API configuration must not replace shared files")
    try:
        with open(paths["settings.json"]) as handle:
            settings = json.load(handle)
    except FileNotFoundError:
        settings = {}
    model = dict(plan["pi_model"])
    if plan["pi_api"] == "openai-responses":
        # Pi's Responses adapter ignores sendSessionAffinityHeaders. Write an
        # explicit, opaque per-agent key; native session/cache keys stay intact.
        headers = dict(model.get("headers") or {})
        if not any(key.lower() == "x-session-affinity" for key in headers):
            headers["x-session-affinity"] = hashlib.sha256(
                os.path.abspath(config_dir).encode("utf-8")).hexdigest()[:32]
        model["headers"] = headers
    models = [dict(model, api=plan["pi_api"])] + [dict(item)
        for item in (plan.get("pi_models") or []) if item["id"] != model["id"]]
    # The original upstream survives a local/target-side proxy URL rewrite.
    host = (urlparse(plan.get("upstream_base_url") or base_url).hostname or "").lower()
    for item in models:
        compat = dict(item.get("compat") or {})
        compat.setdefault("sendSessionAffinityHeaders", True)
        if host == "openrouter.ai" or host.endswith(".openrouter.ai"):
            compat.setdefault("sessionAffinityFormat", "openrouter")
        if (item.get("api", plan["pi_api"]) == "anthropic-messages"
                and "claude" not in item["id"].lower()
                and host != "api.anthropic.com"):
            # Pi otherwise replays an unsigned thinking block as ordinary text.
            # This applies to non-Claude Messages routes only; explicit false wins.
            compat.setdefault("allowEmptySignature", True)
        item["compat"] = compat
        if item.get("api", plan["pi_api"]) == "openai-responses":
            headers = dict(item.get("headers") or {})
            if not any(key.lower() == "x-session-affinity" for key in headers):
                headers["x-session-affinity"] = hashlib.sha256(
                    os.path.abspath(config_dir).encode("utf-8")).hexdigest()[:32]
            item["headers"] = headers
    provider = {"baseUrl": base_url, "api": plan["pi_api"],
                "apiKey": "$" + PI_API_ENV_KEY, "authHeader": True,
                "compat": {"sendSessionAffinityHeaders": True},
                "models": models}
    # Preserve unrelated settings and earlier user compaction thresholds.
    from camc_pkg.api_tool_adapter import tool_model_parameters
    resolved = plan.get("model_parameters") or {
        "context_window": model["contextWindow"],
        "output_budget_tokens": model["maxTokens"]}
    policy = tool_model_parameters("pi", resolved)["compaction"]
    compaction = dict(settings.get("compaction") or {})
    previous = compaction.get("reserveTokens", 0)
    if isinstance(previous, bool) or not isinstance(previous, int) or previous < 0:
        raise ValueError("Pi compaction.reserveTokens must be a non-negative integer")
    compaction.update(enabled=True, reserveTokens=max(previous, policy["reserveTokens"]))
    # A per-model override wins over the ordinary setting in Pi.
    overrides = dict(compaction.get("modelOverrides") or {})
    key = PI_API_PROVIDER + "/" + model["id"]
    entry = dict(overrides.get(key) or {})
    previous = entry.get("reserveTokens", 0)
    if isinstance(previous, bool) or not isinstance(previous, int) or previous < 0:
        raise ValueError("Pi model compaction.reserveTokens must be a non-negative integer")
    entry["reserveTokens"] = max(previous, compaction["reserveTokens"])
    overrides[key] = entry
    for item in models:
        item_key = PI_API_PROVIDER + "/" + item["id"]
        item_policy = dict(overrides.get(item_key) or {})
        reserve = item_policy.get("reserveTokens", 0)
        if isinstance(reserve, bool) or not isinstance(reserve, int) or reserve < 0:
            raise ValueError("Pi model compaction.reserveTokens must be a non-negative integer")
        item_policy["reserveTokens"] = max(reserve, previous if item_key == key else 0,
            item["contextWindow"] - item["contextWindow"] * 90 // 100,
            item["maxTokens"])
        overrides[item_key] = item_policy
    compaction["modelOverrides"] = overrides
    settings["compaction"] = compaction
    settings.update(defaultProvider=PI_API_PROVIDER, defaultModel=model["id"],
                    enabledModels=[PI_API_PROVIDER + "/" + item["id"] for item in models])
    for name, value in (("models.json", {"providers": {PI_API_PROVIDER: provider}}),
                        ("settings.json", settings)):
        path = paths[name]
        temporary = path + ".tmp.%d" % os.getpid()
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(value, handle, indent=2)
                handle.write("\n")
            os.replace(temporary, path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
    return config_dir


def configure_runtime_home_api(home_info, spec, api_plan, api_base_url=""):
    """Apply an adapter-declared API config format to one runtime home."""
    format_name = str((spec or {}).get("api_config_format") or "")
    if not format_name:
        return None
    if format_name == "pi":
        result = _write_pi_api_config(home_info["path"], api_base_url, api_plan)
        home_info["api_config"] = {"format": "pi", "config_file": "settings.json",
                                   "catalog_file": "models.json"}
        return result
    if format_name != "codex":
        raise ValueError("unsupported runtime-home API format: %s" % format_name)
    config_dir = str((home_info or {}).get("path") or "")
    if not config_dir:
        raise ValueError("runtime-home API config requires an owned home")
    result = _write_codex_api_config(
        config_dir,
        api_base_url,
        (api_plan or {}).get("name") or "api",
        require_endpoint=str((spec or {}).get("api_wire_api") or "responses"),
        model_id=(api_plan or {}).get("model"),
        config_file=str((spec or {}).get("config_file") or "config.toml"),
        catalog_file=str((spec or {}).get("api_catalog_file") or
                         "camc-model-catalog.json"),
        wire_api=str((spec or {}).get("api_wire_api") or "responses"),
        resolved_parameters=(api_plan or {}).get("model_parameters"),
    )
    home_info["api_config"] = {
        "format": format_name,
        "config_file": str((spec or {}).get("config_file") or "config.toml"),
        "catalog_file": str((spec or {}).get("api_catalog_file") or
                            "camc-model-catalog.json"),
    }
    return result


def remove_codex_api_config_dir(owner_id):
    """Remove one obsolete pre-unification ``~/.codex-api`` owner home."""
    owner = str(owner_id or "")
    if not re.match(r"^[A-Za-z0-9_-]+$", owner):
        return False
    path = os.path.join(LEGACY_CODEX_API_CONFIG_DIR, owner)
    root = os.path.realpath(LEGACY_CODEX_API_CONFIG_DIR)
    target = os.path.realpath(path)
    if not target.startswith(root + os.sep):
        return False
    if not os.path.isdir(target):
        return False
    for attempt in range(10):
        try:
            shutil.rmtree(target)
            return True
        except OSError:
            if attempt == 9:
                raise
            time.sleep(0.05 * (attempt + 1))
    return False


def resolve_run_plan(tool, api_name, _catalog=True, _data=None, proxy=False):
    """Return a direct native plan for ``camc run --api``."""
    data = ensure_ready() if _data is None else _data
    key = resolve_api_name(data, api_name)
    api_entry = dict((data.get("apis") or {}).get(key) or {})
    if tool != "claude" and api_name == LEGACY_CLAUDE_CLIENT_MODELS.get(key):
        raise ValueError("API %r is not supported for tool %r" % (api_name, tool))
    for alias_tool, alias in (api_entry.get("client_models") or {}).items():
        if (api_name == alias and alias_tool != tool
                and api_name not in (key, api_entry.get("model"))):
            raise ValueError("API %r is not supported for tool %r" %
                             (api_name, tool))
    validate_api_run(tool, key, api_entry)
    if api_entry.get("enabled") is False:
        try:
            check_provider(data, provider_id=api_entry.get("provider"))
        except Exception:
            pass
        api_entry = dict((data.get("apis") or {}).get(key) or {})
        if api_entry.get("enabled") is False:
            reason = api_entry.get("enabled_reason") or "disabled"
            raise ValueError("API %r is disabled (%s)" % (key, reason))

    provider_id = api_entry.get("provider")
    if not provider_id:
        raise ValueError("API %r has no provider" % key)
    provider = get_provider(data, provider_id)
    if not tool_supports_api(data, tool, key):
        raise ValueError("API %r is not supported for tool %r" % (key, tool))
    tool_endpoints, base_url_suffix = tool_api_config(data, tool)
    routing = build_routing_plan(
        tool, provider, api_entry, tool_endpoints=tool_endpoints,
        base_url_suffix=base_url_suffix)
    upstream_model = str(api_entry.get("model") or key)
    client_model = str((api_entry.get("client_models") or {}).get(tool)
                       or upstream_model)
    from camc_pkg.api_metadata import resolve_api_metadata, DISPLAY_NAMES
    metadata = resolve_api_metadata(key, data=data)
    parameters = model_parameters(key, metadata, model_policy(api_entry, tool))

    plan = {
        "name": key,
        "tool": tool,
        "provider": provider_id,
        "model": api_entry.get("model"),
        "client_model": client_model,
        "proxy_required": bool(proxy),
        "mode": "proxy" if proxy else "direct",
        "local_base_url": routing["local_base_url"],
        "tool_protocol": routing["tool_protocol"],
        "api_endpoint": routing.get("api_endpoint"),
        "available_endpoints": list(api_entry.get("available_endpoints") or []),
        "base_url_suffix": routing.get("base_url_suffix") or "",
        "upstream_base_url": str(provider.get("base_url") or "").rstrip("/"),
        "auth_key": provider.get("auth_key") or "inference_hub",
        "env_names": provider.get("env_names") or [],
        "token_file": provider.get("token_file"),
        "token_key": provider.get("token_key"),
        "reasoning_mapping": ((api_entry.get("reasoning") or {}).get(
            "mapping") or {}).get("codex") or {},
        "env": {},
        "model_parameters": parameters,
        "model_parameter_adapter": tool_model_parameters(tool, parameters),
        "tool_overrides": api_tool_overrides(api_entry, tool),
    }

    if tool == "pi":
        mappings = (api_entry.get("reasoning") or {}).get("mapping") or {}
        plan["reasoning_mapping"] = mappings.get("pi", plan["reasoning_mapping"])
        plan["pi_api"] = {"openai_chat_completions": "openai-completions",
                          "openai_responses": "openai-responses",
                          "anthropic_messages": "anthropic-messages"}[routing["tool_protocol"]]
        plan["pi_model"] = {
            "id": upstream_model, "name": DISPLAY_NAMES.get(key, key),
        }
        plan["pi_model"].update(plan["model_parameter_adapter"]["model"])
        if plan["pi_api"] == "openai-completions":
            plan["pi_model"]["compat"] = {"supportsStore": False,
                "supportsDeveloperRole": False, "maxTokensField": "max_tokens",
                "supportsReasoningEffort": True}
        compat = dict(plan["pi_model"].get("compat") or {})
        compat.update(_pi_compat_overrides(provider, api_entry))
        if compat:
            plan["pi_model"]["compat"] = compat
    plan["env"] = _build_env_overrides(tool, plan, provider, api_entry, client_model)
    if _catalog and tool in ("claude", "pi"):
        _add_model_catalog(plan, data)
    return plan


def _claude_slot(alias):
    # Custom providers need no Claude-shaped model ID.
    return next((slot for slot in ("haiku", "sonnet", "opus") if slot in alias), "sonnet")


def _add_model_catalog(plan, data):
    tool = plan["tool"]
    if tool == "claude":
        slots = {"haiku": "deepseek-v4.1-flash", "sonnet": "gemini-4-argon",
                 "opus": "kimi-k3.1-pro"}
        slots[_claude_slot(plan["client_model"])] = plan["name"]
        keys = list(slots.values())
    else:
        slots = {}
        keys = [key for key, entry in data.get("apis", {}).items()
                if entry.get("enabled") is True
                and entry.get("provider") == plan["provider"]
                and tool_supports_api(data, tool, key)]
    models = {plan["name"]: plan}
    for key in keys:
        if key in models:
            continue
        entry = data.get("apis", {}).get(key) or {}
        if entry.get("enabled") is False:
            # Do not silently send an unavailable slot to a different model.
            continue
        if entry.get("provider") != plan["provider"]:
            continue
        models[key] = resolve_run_plan(tool, key, _catalog=False, _data=data,
                                       proxy=plan["proxy_required"])
    routes = {}
    for key, model in models.items():
        route = {field: model.get(field) for field in
                 ("name", "model", "available_endpoints", "reasoning_mapping")}
        routes[model["model"]] = route
        routes[model["client_model"]] = route
        if tool == "claude":
            routes[model["client_model"] + "[1m]"] = route
    for slot, key in slots.items():
        alias = ((models[key]["client_model"] if plan["proxy_required"] else
                  models[key]["model"]) if key in models else slot + "-unavailable")
        plan["env"]["ANTHROPIC_DEFAULT_" + slot.upper() + "_MODEL"] = alias
        if key in models:
            routes[slot] = routes[alias]
            routes[slot + "[1m]"] = routes[alias]
    if tool == "claude":
        # Claude's context overrides are process-wide: use the smallest window
        # of selectable models, never advertise the startup model's larger limit.
        context = min(model["model_parameters"]["context_window"] for model in models.values())
        for name in ("CLAUDE_CODE_MAX_CONTEXT_TOKENS", "CLAUDE_CODE_AUTO_COMPACT_WINDOW"):
            plan["env"][name] = str(context)
    plan["model_routes"] = routes
    if tool == "pi":
        plan["pi_models"] = [dict(model["pi_model"], api=model["pi_api"])
                             for model in models.values()]



def _build_env_overrides(tool, plan, provider, api_entry, client_model):
    env = {}
    base = plan["local_base_url"].rstrip("/")

    if tool == "claude":
        env["ANTHROPIC_BASE_URL"] = base
        env["ANTHROPIC_MODEL"] = (client_model if plan["proxy_required"] else plan["model"])
        env["CLAUDE_CONFIG_DIR"] = ensure_claude_api_config_dir()
        env["ANTHROPIC_AUTH_TOKEN"] = ""
        env["_API_USE_RESOLVED_TOKEN"] = "1"
        from camc_pkg.api_metadata import claude_context_env_overrides
        adapter = plan.get("model_parameter_adapter")
        env.update(adapter["env"] if adapter else claude_context_env_overrides(
            plan.get("name") or client_model, api_entry.get("metadata"),
            api_entry.get("parameters")))
        return env

    if tool == "codex":
        env["_API_USE_RESOLVED_TOKEN"] = "1"
        env[CODEX_API_ENV_KEY] = ""
        return env

    if tool == "pi":
        env["_API_USE_RESOLVED_TOKEN"] = "1"
        env[PI_API_ENV_KEY] = ""
        return env

    return env


def apply_resolved_token(tool, env, token):
    """Apply a resolved provider token using the adapter's auth variable."""
    overrides = dict(env or {})
    overrides.pop("_API_USE_RESOLVED_TOKEN", None)
    if tool == "claude":
        # ACME Inference Hub expects the bearer token header used by
        # ANTHROPIC_AUTH_TOKEN; ANTHROPIC_API_KEY selects x-api-key instead.
        overrides.pop("ANTHROPIC_API_KEY", None)
        overrides["ANTHROPIC_AUTH_TOKEN"] = token
    elif tool == "codex":
        overrides[CODEX_API_ENV_KEY] = token
    elif tool == "pi":
        overrides[PI_API_ENV_KEY] = token
    return overrides


def prepare_target_api_config(plan, env, owner, runtime_file):
    """Transfer only API settings through a private, generation-owned file.

    Launchers already require shared launch storage. Credentials never enter
    launcher argv, progress logs or the secret-free runtime receipt.
    """
    path = str(runtime_file) + ".config"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    values = {key: env[key] for key in (plan.get("env") or {})
              if not key.startswith("_") and key in env}
    payload = {
        "owner": owner, "runtime_file": runtime_file,
        "api": {key: plan.get(key) for key in (
            "name", "tool", "provider", "model", "client_model", "proxy_required",
            "upstream_base_url", "base_url_suffix", "available_endpoints",
            "reasoning_mapping", "pi_api", "pi_model", "model_parameters",
            "model_parameter_adapter", "model_routes", "pi_models")},
        "env": values, "codex_provider": CODEX_API_PROVIDER,
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(payload, handle)
    return path


def remove_target_api_config(api, owner):
    path = str((api or {}).get("launch_config") or "")
    parent = os.path.join(CAM_DIR, "pids")
    if (not owner or os.path.dirname(os.path.abspath(path)) != os.path.abspath(parent)
            or not os.path.basename(path).startswith(str(owner) + ".")
            or not path.endswith(".api.json.config")):
        return
    try:
        info = os.lstat(path)
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
            os.unlink(path)
    except OSError:
        pass


def request_target_api_stop(api, owner):
    """Cancel this launch generation through its existing shared storage."""
    path = str((api or {}).get("runtime_file") or "")
    if (not owner or os.path.dirname(os.path.abspath(path)) != os.path.abspath(os.path.join(CAM_DIR, "pids"))
            or not os.path.basename(path).startswith(str(owner) + ".")
            or not path.endswith(".api.json")):
        return
    try:
        fd = os.open(path + ".stop", os.O_WRONLY | os.O_CREAT |
                     getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
    except OSError:
        return
    # Reboot/rm must let the remote tool finish before its owned runtime home
    # is removed. No receipt means a queued/not-yet-started target; the stop
    # marker and removed configuration already prevent it from starting.
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        try:
            with open(path) as handle:
                receipt = json.load(handle)
            if receipt.get("state") in ("stopped", "failed"):
                return
        except (OSError, ValueError, AttributeError):
            return
        time.sleep(.1)
