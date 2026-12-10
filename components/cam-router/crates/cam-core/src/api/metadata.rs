//! Model capabilities and tool-facing catalog projections. Transport/network
//! synchronization is separate so policy can be compared with the reference.
use super::{integer, invalid, object, policy, profiles::Document, string_or, text, truth};
use crate::{file, paths::CamPaths, Result};
use serde_json::{json, Value};
use std::{collections::BTreeSet, fs, path::Path};

const LEVELS: [&str; 5] = ["low", "medium", "high", "xhigh", "max"];
pub fn endpoints(value: &Value) -> Vec<String> {
    let mut result = Vec::new();
    if let Some(rows) = value.as_array() {
        for value in rows {
            let value = string_or(value, "").trim().to_lowercase();
            if ["completions", "messages", "responses"].contains(&value.as_str())
                && !result.contains(&value)
            {
                result.push(value);
            }
        }
    }
    result
}
pub fn reasoning(value: Option<&Value>) -> Value {
    let raw = match value.filter(|v| !v.is_null()) {
        Some(raw) => raw,
        None => return policy()["default_reasoning"].clone(),
    };
    let mut supported = Vec::new();
    if let Some(rows) = raw["supported"].as_array() {
        for value in rows {
            let level = text(value).trim().to_lowercase();
            if LEVELS.contains(&level.as_str()) && !supported.contains(&level) {
                supported.push(level);
            }
        }
    }
    let mut mapping = json!({"claude":{}});
    for tool in ["claude", "codex"] {
        if let Some(rows) = raw["mapping"][tool].as_object() {
            let mut normalized = serde_json::Map::new();
            for (requested, mapped) in rows {
                let requested = requested.trim().to_lowercase();
                let mapped = text(mapped).trim().to_lowercase();
                if (tool == "claude"
                    && LEVELS.contains(&requested.as_str())
                    && LEVELS.contains(&mapped.as_str()))
                    || (tool == "codex" && !requested.is_empty() && !mapped.is_empty())
                {
                    normalized.insert(requested, json!(mapped));
                }
            }
            if tool == "claude" || !normalized.is_empty() {
                mapping[tool] = Value::Object(normalized);
            }
        }
    }
    let mut result =
        json!({"supported":supported,"mapping":mapping,"verified":truth(&raw["verified"])});
    if raw["default"].is_object() && truth(&raw["default"]["codex"]) {
        result["default"] = json!({"codex":text(&raw["default"]["codex"]).trim().to_lowercase()});
    }
    if truth(&raw["source"]) {
        result["source"] = json!(text(&raw["source"]));
    }
    result
}
pub fn claude_effort(profile: Option<&Value>, requested: &str) -> Result<String> {
    let requested = requested.trim().to_lowercase();
    if !LEVELS.contains(&requested.as_str()) {
        return Err(invalid(format!(
            "unknown Claude effort {requested:?} (choose: {})",
            LEVELS.join(", ")
        )));
    }
    let normalized = reasoning(profile);
    let mapped = normalized["mapping"]["claude"][&requested]
        .as_str()
        .ok_or_else(|| invalid(format!("no Claude effort mapping for {requested:?}")))?;
    if !crate::adapter::strings(normalized.get("supported")).contains(&requested) {
        return Err(invalid(format!(
            "Claude effort {requested:?} is not supported by this model"
        )));
    }
    Ok(mapped.into())
}
pub fn from_cost_entry(entry: &Value) -> Value {
    let mut result = json!({});
    if !entry.is_object() {
        return result;
    }
    for (source, target) in [
        ("max_input_tokens", "context_window"),
        ("max_output_tokens", "max_output_tokens"),
    ] {
        if let Some(value) = integer(&entry[source]) {
            result[target] = value;
        }
    }
    if result["max_output_tokens"].is_null() {
        if let Some(value) = integer(&entry["max_tokens"]) {
            result["max_output_tokens"] = value;
        }
    }
    for (source, target) in [
        ("supports_function_calling", "supports_tools"),
        ("supports_reasoning", "supports_reasoning"),
    ] {
        if !entry[source].is_null() {
            result[target] = json!(truth(&entry[source]));
        }
    }
    if truth(&entry["mode"]) {
        result["mode"] = json!(text(&entry["mode"]));
    }
    if !result.as_object().unwrap().is_empty() {
        result["source"] = json!("litellm_cost_map");
    }
    result
}
pub fn fallbacks(name: &str, metadata: &Value) -> Value {
    let mut result = metadata
        .as_object()
        .cloned()
        .map(Value::Object)
        .unwrap_or_else(|| json!({}));
    let fallback = &policy()["metadata_fallbacks"][name];
    if let Some(rows) = fallback.as_object() {
        for (key, value) in rows {
            if result[key].is_null() {
                result[key] = value.clone();
            }
        }
    }
    if result["max_output_tokens"].is_null() && truth(&result["context_window"]) {
        if let Some(context) = integer(&result["context_window"]) {
            let negative = context.to_string().starts_with('-');
            result["max_output_tokens"] =
                if negative || context.as_u64().map(|n| n < 131072).unwrap_or(false) {
                    context
                } else {
                    json!(131072)
                };
        }
    }
    if result["supports_tools"].is_null() {
        result["supports_tools"] = json!(true);
    }
    if result["supports_reasoning"].is_null() {
        result["supports_reasoning"] = json!(fallback
            .get("supports_reasoning")
            .map(truth)
            .unwrap_or(true));
    }
    object(&mut result)
        .entry("reasoning_levels")
        .or_insert(json!([]));
    object(&mut result)
        .entry("supports_reasoning_summaries")
        .or_insert(json!(false));
    result
}
pub fn merge(name: &str, model: &str, cost_map: &Value, synced_at: &str) -> Value {
    let mut metadata = from_cost_entry(&cost_map[model]);
    if !truth(&metadata["source"]) {
        metadata["source"] = json!("curated_fallback");
    }
    metadata = fallbacks(name, &metadata);
    metadata["synced_at"] = json!(synced_at);
    metadata
}
pub fn resolve(doc: &Document, name: &str, now: &str) -> Result<Value> {
    let key = doc.resolve(name)?;
    let entry = &doc.data["apis"][&key];
    Ok(if entry["metadata"].is_object() {
        fallbacks(&key, &entry["metadata"])
    } else {
        merge(&key, &string_or(&entry["model"], ""), &json!({}), now)
    })
}
pub fn claude_context(name: &str, metadata: &Value) -> Result<Value> {
    let metadata = fallbacks(name, metadata);
    if metadata["context_window"].is_null() {
        return Ok(json!({}));
    }
    let value = integer(&metadata["context_window"])
        .ok_or_else(|| invalid("Invalid model context_window"))?;
    Ok(json!({"CLAUDE_CODE_AUTO_COMPACT_WINDOW":value.to_string()}))
}
pub fn cost_map_url(provider: &Value) -> String {
    let base = string_or(&provider["base_url"], "")
        .trim_end_matches('/')
        .to_owned();
    if base.is_empty() {
        return String::new();
    }
    format!(
        "{}/public/litellm_model_cost_map",
        base.strip_suffix("/v1").unwrap_or(&base)
    )
}
pub fn sync(doc: &mut Document, provider: &Value, cost_map: &Value, now: &str) -> usize {
    let mut count = 0;
    for name in doc.api_keys() {
        let entry = &mut doc.data["apis"][&name];
        if !entry.is_object() {
            continue;
        }
        if let Some(model) = entry["model"]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .map(|s| s.trim().to_owned())
        {
            entry["metadata"] = merge(&name, &model, cost_map, now);
            count += 1;
        }
    }
    if truth(cost_map) {
        doc.data["_metadata_catalog"] = json!({"synced_at":now,"source_url":cost_map_url(provider),"entry_count":cost_map.as_object().map(|m| m.len()).unwrap_or(0)});
    }
    count
}
pub fn load_template(paths: &CamPaths) -> Option<Value> {
    let bytes = fs::read(paths.home.join(".codex/models_cache.json")).ok()?;
    let data = cam_json::parse(&bytes).ok()?;
    data["models"]
        .as_array()?
        .iter()
        .find(|model| model.is_object() && model["slug"] == "gpt-5.5")
        .cloned()
}
pub fn catalog_model(
    name: &str,
    metadata: &Value,
    template: &Value,
    model_id: Option<&str>,
    capabilities: &Value,
    reasoning: &Value,
    effort_order: &[String],
) -> Result<Value> {
    if !template.is_object() {
        return Err(invalid("Codex model catalog template 'gpt-5.5' not found; run `codex` once to populate models_cache.json"));
    }
    let metadata = fallbacks(name, metadata);
    let slug = model_id.filter(|s| !s.is_empty()).unwrap_or(name);
    let context = if truth(&metadata["context_window"]) {
        integer(&metadata["context_window"])
            .ok_or_else(|| invalid("Invalid model context_window"))?
    } else {
        json!(131072)
    };
    let mut row = template.clone();
    for (key, value) in [
        ("slug", json!(slug)),
        (
            "display_name",
            policy()["display_names"]
                .get(name)
                .cloned()
                .unwrap_or(json!(slug)),
        ),
        (
            "description",
            json!(format!("CAM Inference Hub API ({name})")),
        ),
        ("context_window", context.clone()),
        ("max_context_window", context),
        ("effective_context_window_percent", json!(95)),
        (
            "supported_reasoning_levels",
            if truth(&metadata["reasoning_levels"]) {
                metadata["reasoning_levels"].clone()
            } else {
                json!([])
            },
        ),
        (
            "supports_reasoning_summaries",
            json!(truth(&metadata["supports_reasoning_summaries"])),
        ),
        (
            "supports_parallel_tool_calls",
            json!(metadata.get("supports_tools").map(truth).unwrap_or(true)),
        ),
        ("supported_in_api", json!(true)),
        ("visibility", json!("list")),
        ("priority", json!(1000)),
    ] {
        row[key] = value;
    }
    if let Some(value) = capabilities.get("supports_search_tool") {
        row["supports_search_tool"] = json!(truth(value));
    }
    let mapping = &reasoning["mapping"]["codex"];
    if let Some(mapping) = mapping.as_object().filter(|m| !m.is_empty()) {
        let descriptions = row["supported_reasoning_levels"]
            .as_array()
            .cloned()
            .unwrap_or_default();
        let mut levels = Vec::new();
        let mut keys = effort_order
            .iter()
            .filter(|key| mapping.contains_key(*key))
            .cloned()
            .collect::<Vec<_>>();
        for key in mapping.keys() {
            if !keys.contains(key) {
                keys.push(key.clone());
            }
        }
        for effort in &keys {
            let description = descriptions
                .iter()
                .find(|entry| entry["effort"].as_str() == Some(effort))
                .map(|v| string_or(&v["description"], ""))
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| format!("Mapped by CAMC to {}", text(&mapping[effort])));
            levels.push(json!({"effort":effort,"description":description}));
        }
        row["supported_reasoning_levels"] = json!(levels);
        row["default_reasoning_level"] = json!(string_or(&reasoning["default"]["codex"], &keys[0]));
        row["default_reasoning_summary"] = json!("none");
    } else if !truth(&row["supported_reasoning_levels"]) {
        row["default_reasoning_level"] = json!("low");
        row["default_reasoning_summary"] = json!("none");
    }
    Ok(row)
}
pub fn catalog(
    doc: &Document,
    selected: &str,
    template: &Value,
    required: Option<&str>,
    now: &str,
) -> Result<Value> {
    let selected = selected.trim();
    let provider = string_or(
        &doc.data["apis"][selected]["provider"],
        &string_or(&doc.data["default_provider"], ""),
    );
    let mut names = Vec::new();
    if !selected.is_empty() {
        names.push(selected.to_owned());
    }
    if let Some(apis) = doc.data["apis"].as_object() {
        for (name, entry) in apis {
            if name == selected || !entry.is_object() || entry["enabled"] != true {
                continue;
            }
            if !provider.is_empty()
                && string_or(
                    &entry["provider"],
                    &string_or(&doc.data["default_provider"], ""),
                ) != provider
            {
                continue;
            }
            if required
                .map(|endpoint| {
                    !endpoints(&entry["available_endpoints"])
                        .iter()
                        .any(|s| s == endpoint)
                })
                .unwrap_or(false)
            {
                continue;
            }
            names.push(name.clone());
        }
    }
    let mut models = Vec::new();
    let mut seen = BTreeSet::new();
    for name in names {
        if !doc.supports("codex", &name)? {
            continue;
        }
        let entry = &doc.data["apis"][&name];
        let model = string_or(&entry["model"], &name);
        if !seen.insert(model.clone()) {
            continue;
        }
        models.push(catalog_model(
            &name,
            &resolve(doc, &name, now)?,
            template,
            Some(&model),
            &entry["tool_capabilities"]["codex"],
            &entry["reasoning"],
            &doc.effort_keys(&name),
        )?);
    }
    Ok(json!(models))
}
pub fn write_catalog(path: &Path, models: &Value) -> Result<()> {
    let mut bytes = super::json_bytes(&json!({"models":models}))?;
    bytes.push(b'\n');
    file::atomic_write(path, &bytes)
}
