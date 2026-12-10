"""Common model parameters projected onto supported, native tool settings.

Model limits are facts. ``parameters`` are optional user budgets below those
limits. Do not invent a context window or an undocumented tool setting.
"""

import os
import re

DEFAULT_PI_OUTPUT_BUDGET = 16384
DEFAULT_COMPACTION_PERCENT = 90
# Claude Code 2.1.330 caps custom-model output overrides at 128000.
CLAUDE_OUTPUT_BUDGET_CAP = 128000


def api_tool_overrides(profile, tool):
    """Validate the optional, local-profile launch settings for one tool."""
    overrides = profile.get("tool_overrides", {})
    if not isinstance(overrides, dict):
        raise ValueError("tool_overrides must be an object")
    if set(overrides) - {"claude", "codex", "cursor", "pi"}:
        raise ValueError("tool_overrides contains an unknown tool")
    options = overrides.get(tool, {})
    if not isinstance(options, dict):
        raise ValueError("tool_overrides.%s must be an object" % tool)
    if set(options) - {"tool_env", "tool_args", "tool_dir", "tool_launcher"}:
        raise ValueError("tool_overrides.%s contains an unknown option" % tool)
    env = options.get("tool_env", {})
    if not isinstance(env, dict):
        raise ValueError("tool_overrides tool_env must be an object")
    for key, value in env.items():
        if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                or not isinstance(value, str) or "\x00" in value):
            raise ValueError("tool_overrides tool_env needs valid names and string values")
    extra = options.get("tool_args", [])
    if isinstance(extra, dict):
        if (set(extra) - {"mode", "value"}
                or extra.get("mode", "append") not in ("append", "replace")):
            raise ValueError("tool_overrides tool_args mode must be append or replace")
        extra = extra.get("value", [])
    if (not isinstance(extra, list)
            or any(not isinstance(arg, str) or "\x00" in arg for arg in extra)):
        raise ValueError("tool_overrides tool_args must be an argv array")
    for key in ("tool_dir", "tool_launcher"):
        if key in options and (not isinstance(options[key], str) or "\x00" in options[key]):
            raise ValueError("tool_overrides %s must be a string" % key)
    if "tool_dir" in options and not os.path.isabs(options["tool_dir"]):
        raise ValueError("tool_overrides tool_dir must be absolute")
    return dict(options)


def merge_api_tool_options(overrides, explicit):
    """Merge launch defaults without modifying the saved caller options.

    Environment/scalars prefer the caller. Extra argv normally concatenates
    profile then caller; replace mode lets an explicit caller list replace the
    profile list altogether. Neither mode rewrites the adapter's base command.
    """
    result = dict(explicit)
    cli_env = list(explicit.get("tool_env") or [])
    result["tool_env"] = [key + "=" + value
                          for key, value in overrides.get("tool_env", {}).items()] + cli_env
    extra = overrides.get("tool_args", [])
    mode = extra.get("mode", "append") if isinstance(extra, dict) else "append"
    extra = extra.get("value", []) if isinstance(extra, dict) else extra
    cli_args = list(explicit.get("tool_args") or [])
    result["tool_args"] = (cli_args if mode == "replace" and
                           explicit.get("tool_args_explicit") else list(extra) + cli_args)
    for key in ("tool_dir", "tool_launcher"):
        if explicit.get(key) is None and key in overrides:
            result[key] = overrides[key]
    return result


def positive_tokens(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    return value if isinstance(value, int) and value > 0 else None


def model_policy(profile, tool):
    policy = dict(profile.get("parameters") or {})
    policy.update(((profile.get("tool_parameters") or {}).get(tool) or {}))
    return policy


def model_parameters(api_name, metadata, parameters=None):
    metadata, parameters = metadata or {}, parameters or {}
    context = positive_tokens(metadata.get("context_window"))
    if context is None:
        raise ValueError("API %r has no known context_window; run camc api check "
                         "or configure its model metadata" % api_name)
    input_cap = positive_tokens(metadata.get("max_input_tokens"))
    if input_cap:
        context = min(context, input_cap)
    cap = positive_tokens(metadata.get("max_output_tokens"))
    for key in ("context_window", "max_output_tokens"):
        if key in parameters and positive_tokens(parameters[key]) is None:
            raise ValueError("API %r parameter %s must be a positive integer" %
                             (api_name, key))
    context_budget = positive_tokens(parameters.get("context_window"))
    if context_budget:
        context = min(context, context_budget)
    output = positive_tokens(parameters.get("max_output_tokens"))
    if output is not None:
        output = min(output, context, cap or output)
    return {"context_window": context, "max_input_tokens": input_cap,
            "max_output_tokens": cap,
            "output_budget_tokens": output,
            "output_budget_explicit": "max_output_tokens" in parameters,
            "supports_vision": metadata.get("supports_vision"),
            "supports_reasoning": metadata.get("supports_reasoning"),
            "source": metadata.get("source", "configured")}


def tool_model_parameters(tool, parameters):
    """Render only settings actually supported by each tool.

    Codex has no verified per-model output-budget setting in this adapter.
    Reject an explicit budget instead of adding an ignored key or mutating the
    proxy. Claude has an output env override; Pi supports both in models.json.
"""
    context = parameters["context_window"]
    if tool == "claude":
        env = {"CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(context),
               "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(context),
               "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": str(DEFAULT_COMPACTION_PERCENT)}
        if parameters.get("output_budget_explicit"):
            env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(min(
                parameters["output_budget_tokens"], CLAUDE_OUTPUT_BUDGET_CAP))
        return {"env": env, "unsupported": ["supports_vision"]}
    if tool == "codex":
        if parameters.get("output_budget_explicit"):
            raise ValueError("Codex cannot apply an explicit max_output_tokens "
                             "budget: no verified native setting is available")
        catalog = {"context_window": context, "max_context_window": context,
                   "auto_compact_token_limit": context * DEFAULT_COMPACTION_PERCENT // 100}
        if isinstance(parameters.get("supports_vision"), bool):
            catalog["input_modalities"] = (["text", "image"]
                                            if parameters["supports_vision"] else ["text"])
        return {"catalog": catalog, "unsupported": ["output_budget_tokens"]}
    if tool == "pi":
        budget = parameters.get("output_budget_tokens") or DEFAULT_PI_OUTPUT_BUDGET
        budget = min(budget, context, parameters.get("max_output_tokens") or budget)
        return {"model": {"contextWindow": context,
                          "maxTokens": budget,
                          "input": (["text", "image"] if parameters.get("supports_vision") else ["text"]),
                          "reasoning": parameters.get("supports_reasoning") is not False},
                "compaction": {"enabled": True,
                    "reserveTokens": max(context - context * DEFAULT_COMPACTION_PERCENT // 100, budget)},
                "unsupported": []}
    raise ValueError("No API model parameter adapter for tool %r" % tool)
