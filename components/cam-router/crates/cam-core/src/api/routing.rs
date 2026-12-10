use super::{invalid, metadata::endpoints, string_or};
use crate::Result;
use serde_json::{json, Value};

pub fn suffix(base: &str, suffix: &str) -> String {
    let base = base.trim_end_matches('/');
    let suffix = suffix.trim();
    if suffix.is_empty() {
        return base.into();
    }
    let suffix = if suffix.starts_with('/') {
        suffix.to_owned()
    } else {
        format!("/{suffix}")
    };
    if base.ends_with(&suffix) {
        base.into()
    } else {
        format!("{base}{suffix}")
    }
}
pub fn plan(
    tool: &str,
    provider: &Value,
    entry: &Value,
    configured: Option<&Value>,
    url_suffix: &str,
) -> Result<Value> {
    let defaults = json!({"claude":["messages"],"codex":["responses"]});
    let declared = configured.unwrap_or(&defaults[tool]);
    let selected = endpoints(declared)
        .into_iter()
        .next()
        .ok_or_else(|| invalid(format!("API tool {tool:?} has no supported endpoint")))?;
    let protocol = match selected.as_str() {
        "messages" => "anthropic_messages",
        "responses" => "openai_responses",
        _ => "openai_chat_completions",
    };
    if !endpoints(&entry["available_endpoints"]).contains(&selected) {
        return Err(invalid(format!(
            "API profile does not advertise native {selected} endpoint"
        )));
    }
    let base = string_or(&provider["base_url"], "")
        .trim()
        .trim_end_matches('/')
        .to_owned();
    if base.is_empty() {
        return Err(invalid("provider missing base_url"));
    }
    let url_suffix = if configured.is_none() && tool == "codex" {
        "/v1"
    } else {
        url_suffix
    };
    let normalized = if url_suffix.trim().is_empty() {
        String::new()
    } else if url_suffix.trim().starts_with('/') {
        url_suffix.trim().to_owned()
    } else {
        format!("/{}", url_suffix.trim())
    };
    Ok(
        json!({"tool_protocol":protocol,"api_endpoint":protocol,"base_url_suffix":normalized,"mode":"proxy","local_base_url":suffix(&base,&normalized)}),
    )
}
