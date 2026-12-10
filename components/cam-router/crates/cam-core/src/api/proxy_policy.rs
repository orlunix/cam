//! Pure native-endpoint policy. No sockets, credentials, clocks or log files.
use super::{string_or, text, truth};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, VecDeque};

pub const MAX_RESPONSE_CAPTURE: usize = 4 * 1024 * 1024;
pub const MAX_ERROR_INSPECT: usize = 64 * 1024;

pub fn split_request(value: &str) -> (String, String) {
    let parsed = url::Url::parse(value).ok().or_else(|| {
        value
            .starts_with("//")
            .then(|| url::Url::parse(&format!("http:{value}")).ok())
            .flatten()
    });
    if let Some(parsed) = parsed {
        return (parsed.path().into(), parsed.query().unwrap_or("").into());
    }
    let value = value.split('#').next().unwrap_or("");
    let (path, query) = value.split_once('?').unwrap_or((value, ""));
    (path.into(), query.into())
}

pub fn upstream_path(base: &str, request: &str) -> String {
    let (base, _) = split_request(base);
    let base = base.trim_end_matches('/');
    let (path, query) = split_request(request);
    let path = if path.is_empty() { "/" } else { &path };
    let mut joined = if !base.is_empty() && (path == base || path.starts_with(&format!("{base}/")))
    {
        path.to_owned()
    } else {
        format!(
            "{base}{}{path}",
            if path.starts_with('/') { "" } else { "/" }
        )
    };
    if !query.is_empty() {
        joined.push('?');
        joined.push_str(&query);
    }
    if joined.is_empty() {
        "/".into()
    } else {
        joined
    }
}

pub fn endpoint(request: &str) -> Option<&'static str> {
    let (path, _) = split_request(request);
    let path = path.trim_end_matches('/');
    let path = path
        .strip_prefix("/v1/")
        .map(|p| format!("/{p}"))
        .unwrap_or_else(|| path.into());
    match path.as_str() {
        "/messages" | "/messages/count_tokens" => Some("messages"),
        "/responses" => Some("responses"),
        "/chat/completions" => Some("completions"),
        _ => None,
    }
}

pub fn hop_header(name: &str) -> bool {
    matches!(
        name.to_ascii_lowercase().as_str(),
        "connection"
            | "content-length"
            | "host"
            | "keep-alive"
            | "proxy-authenticate"
            | "proxy-authorization"
            | "te"
            | "trailer"
            | "transfer-encoding"
            | "upgrade"
            | "accept-encoding"
    )
}

/// FIFO eviction; replacing an entry moves it to the end, looking it up does not.
pub struct ResponseCache {
    capacity: usize,
    items: VecDeque<(String, Vec<Value>)>,
}
impl ResponseCache {
    pub fn new(capacity: usize) -> Self {
        Self {
            capacity: capacity.max(1),
            items: VecDeque::new(),
        }
    }
    pub fn get(&self, id: &str) -> Option<Vec<Value>> {
        self.items
            .iter()
            .find(|(key, _)| key == id)
            .map(|(_, value)| value.clone())
    }
    pub fn put(&mut self, id: &str, items: Vec<Value>) {
        let items: Vec<_> = items.into_iter().filter(Value::is_object).collect();
        if id.is_empty() || items.is_empty() {
            return;
        }
        self.items.retain(|(key, _)| key != id);
        self.items.push_back((id.into(), items));
        while self.items.len() > self.capacity {
            self.items.pop_front();
        }
    }
}

pub fn expand_continuation(payload: &mut Value, cache: &ResponseCache) -> bool {
    let previous = string_or(&payload["previous_response_id"], "");
    let inputs = match payload["input"].as_array() {
        Some(v) if !previous.is_empty() => v,
        _ => return false,
    };
    if !inputs
        .iter()
        .any(|item| item.is_object() && string_or(&item["type"], "").ends_with("_output"))
    {
        return false;
    }
    let mut calls = match cache.get(&previous) {
        Some(v) => v,
        None => return false,
    };
    calls.extend(inputs.iter().cloned());
    payload["input"] = json!(calls);
    payload
        .as_object_mut()
        .unwrap()
        .remove("previous_response_id");
    true
}

pub fn normalize_history(payload: &mut Value) -> bool {
    let inputs = match payload.get("input").and_then(Value::as_array) {
        Some(v) => v,
        None => return false,
    };
    if !inputs
        .iter()
        .any(|item| item.is_object() && string_or(&item["type"], "").ends_with("_output"))
    {
        return false;
    }
    let mut pending = BTreeSet::new();
    let mut normalized = Vec::new();
    for item in inputs {
        let kind = item
            .get("type")
            .map(|v| string_or(v, ""))
            .unwrap_or_default();
        let call = item
            .get("call_id")
            .map(|v| string_or(v, ""))
            .unwrap_or_default();
        if kind.ends_with("_call") && !call.is_empty() {
            pending.insert(call.clone());
        }
        if kind == "reasoning" || (kind == "message" && !pending.is_empty()) {
            continue;
        }
        normalized.push(item.clone());
        if kind.ends_with("_output") && !call.is_empty() {
            pending.remove(&call);
        }
    }
    if normalized.len() == inputs.len() {
        return false;
    }
    payload["input"] = json!(normalized);
    true
}

pub fn normalize_text(payload: &mut Value) -> bool {
    let config = match payload.get_mut("text").and_then(Value::as_object_mut) {
        Some(v) => v,
        None => return false,
    };
    if config.contains_key("format") {
        return false;
    }
    config.insert("format".into(), json!({"type":"text"}));
    true
}

pub fn normalize_reasoning(payload: &mut Value, mapping: &Value) -> bool {
    if !mapping.is_object() {
        return false;
    }
    let mut changed = false;
    for field in ["reasoning", "output_config"] {
        let config = match payload.get_mut(field).and_then(Value::as_object_mut) {
            Some(v) => v,
            None => continue,
        };
        let effort = config
            .get("effort")
            .map(|v| string_or(v, "").trim().to_lowercase())
            .unwrap_or_default();
        let mapped = string_or(&mapping[&effort], "").trim().to_lowercase();
        if !mapped.is_empty() && mapped != effort {
            config.insert("effort".into(), json!(mapped));
            changed = true;
        }
    }
    changed
}

fn response_objects(body: &[u8]) -> Vec<Value> {
    if let Ok(value) = cam_json::parse(body) {
        return vec![value];
    }
    body.split(|b| *b == b'\n')
        .filter_map(|line| {
            let data = std::str::from_utf8(line.strip_prefix(b"data:")?)
                .ok()?
                .trim();
            if data.is_empty() || data == "[DONE]" {
                return None;
            }
            cam_json::parse(data.as_bytes()).ok()
        })
        .collect()
}

pub fn response_output(body: &[u8]) -> (String, Vec<Value>) {
    let mut id = String::new();
    let mut calls = Vec::new();
    let mut seen = BTreeSet::new();
    for value in response_objects(body).into_iter().filter(Value::is_object) {
        let response = value
            .get("response")
            .filter(|v| v.is_object())
            .or_else(|| (value["object"] == "response").then_some(&value));
        let items = if let Some(response) = response.filter(|v| truth(v)) {
            if truth(&response["id"]) {
                id = text(&response["id"]);
            }
            response["output"].as_array().cloned().unwrap_or_default()
        } else if value["type"] == "response.output_item.done" {
            if truth(&value["response_id"]) {
                id = text(&value["response_id"]);
            }
            vec![value.get("item").cloned().unwrap_or(Value::Null)]
        } else {
            vec![]
        };
        for item in items.into_iter().filter(Value::is_object) {
            let key = if truth(&item["call_id"]) {
                text(&item["call_id"])
            } else if truth(&item["id"]) {
                text(&item["id"])
            } else {
                crate::legacy_json::encode(&item)
            };
            if seen.insert(key) {
                calls.push(item);
            }
        }
    }
    (id, calls)
}

pub fn usage(body: &[u8]) -> Value {
    let mut usage = json!({});
    for value in response_objects(body).into_iter().filter(Value::is_object) {
        let candidate = value.get("usage").filter(|v| v.is_object()).or_else(|| {
            value
                .get("response")
                .and_then(|r| r.get("usage"))
                .filter(|v| v.is_object())
        });
        if let Some(candidate) = candidate {
            usage = candidate.clone();
        }
    }
    usage
}

pub fn usage_shape(usage: &Value, complete: bool) -> String {
    let mut fields = BTreeMap::from([("complete", json!(i32::from(complete)))]);
    for (key, aliases) in [
        ("input_tokens", &["input_tokens", "prompt_tokens"][..]),
        ("output_tokens", &["output_tokens", "completion_tokens"][..]),
        ("total_tokens", &["total_tokens"][..]),
        ("cache_read_input_tokens", &["cache_read_input_tokens"][..]),
        (
            "cache_creation_input_tokens",
            &["cache_creation_input_tokens"][..],
        ),
    ] {
        if let Some(value) = aliases
            .iter()
            .filter_map(|name| usage.get(*name))
            .find(|v| v.is_number())
        {
            fields.insert(key, value.clone());
        }
    }
    let details = usage
        .get("input_tokens_details")
        .filter(|v| truth(v))
        .or_else(|| usage.get("prompt_tokens_details"));
    if let Some(value) = details
        .and_then(|v| v.get("cached_tokens"))
        .filter(|v| v.is_number())
    {
        fields.insert("cached_tokens", value.clone());
    }
    fields
        .iter()
        .map(|(k, v)| format!("{k}={}", text(v)))
        .collect::<Vec<_>>()
        .join(",")
}

#[derive(Clone, Copy, Debug)]
pub struct RetryPolicy {
    pub max_elapsed: f64,
    pub initial_delay: f64,
    pub max_delay: f64,
}
pub fn retry_policy(status: u16, inspected: &[u8]) -> Option<RetryPolicy> {
    if status == 400 {
        let message = String::from_utf8_lossy(inspected).to_lowercase();
        if !(message.contains("invalid_argument") && message.contains("internal error occurred")) {
            return None;
        }
    } else if ![408, 409, 429, 500, 502, 503, 504].contains(&status) {
        return None;
    }
    Some(if status == 429 {
        RetryPolicy {
            max_elapsed: 300.,
            initial_delay: 1.,
            max_delay: 30.,
        }
    } else {
        RetryPolicy {
            max_elapsed: 8.,
            initial_delay: if status == 400 { 1. } else { 0.5 },
            max_delay: 2.,
        }
    })
}

pub fn retry_after(value: &str, now: std::time::SystemTime) -> Option<f64> {
    if value.is_empty() {
        return None;
    }
    if let Ok(seconds) = value.parse::<f64>() {
        return Some(seconds.max(0.));
    }
    httpdate::parse_http_date(value).ok().map(|date| {
        date.duration_since(now)
            .map(|v| v.as_secs_f64())
            .unwrap_or(0.)
    })
}

pub fn retry_delay(
    policy: RetryPolicy,
    attempt: u32,
    elapsed: f64,
    retry_after: Option<f64>,
    jitter: f64,
) -> Option<f64> {
    let base = (policy.initial_delay * 2f64.powi(attempt.min(64) as i32)).min(policy.max_delay);
    let delay = retry_after
        .map(|v| v.min(policy.max_delay))
        .unwrap_or(base * jitter)
        .max(0.25);
    let remaining = policy.max_elapsed - elapsed;
    (remaining > 0. && delay <= remaining).then_some(delay)
}
