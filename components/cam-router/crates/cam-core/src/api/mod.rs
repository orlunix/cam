//! API policy and credentials, shared by the CLI and native Server backend.
//! Provider tokens are separate from serializable profile/runtime metadata.
pub mod catalog;
pub mod http;
pub mod launch;
pub mod metadata;
pub mod process;
pub mod profiles;
pub mod proxy;
pub mod proxy_policy;
pub mod routing;
pub mod runtime;
mod tls;
pub mod token;
pub mod worker;

use crate::{Error, Result};
use serde_json::Value;
use std::sync::OnceLock;

pub const POLICY: &str = include_str!("../../assets/api-policy.json");
pub fn policy() -> &'static Value {
    static POLICY_VALUE: OnceLock<Value> = OnceLock::new();
    POLICY_VALUE.get_or_init(|| cam_json::parse(POLICY.as_bytes()).expect("embedded API policy"))
}
pub(crate) fn invalid(message: impl Into<String>) -> Error {
    Error::InvalidInput(message.into())
}
pub(crate) fn object(value: &mut Value) -> &mut serde_json::Map<String, Value> {
    if !value.is_object() {
        *value = serde_json::json!({});
    }
    value.as_object_mut().unwrap()
}
pub(crate) fn truth(value: &Value) -> bool {
    crate::record::json_truthy(value)
}
pub(crate) fn text(value: &Value) -> String {
    match value {
        Value::String(s) => s.clone(),
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(_) => crate::legacy_json::encode(value),
        _ => value.to_string(),
    }
}
pub(crate) fn string_or(value: &Value, fallback: &str) -> String {
    if truth(value) {
        text(value)
    } else {
        fallback.into()
    }
}
pub(crate) fn integer(value: &Value) -> Option<Value> {
    let raw = match value {
        Value::Bool(b) => return Some(serde_json::json!(i32::from(*b))),
        Value::String(s) => s.trim().strip_prefix('+').unwrap_or(s.trim()).to_owned(),
        Value::Number(n) if !n.to_string().contains(['.', 'e', 'E']) => {
            return Some(if n.as_i64() == Some(0) {
                serde_json::json!(0)
            } else {
                value.clone()
            })
        }
        Value::Number(n) => format!("{:.0}", n.as_f64()?.trunc()),
        _ => return None,
    };
    let unsigned = raw.strip_prefix('-').unwrap_or(&raw);
    if unsigned.is_empty() || !unsigned.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    // Python int discards redundant zeroes, including -0.
    let digits = raw.trim_start_matches('-').trim_start_matches('0');
    let canonical = if digits.is_empty() {
        "0".into()
    } else {
        format!("{}{}", if raw.starts_with('-') { "-" } else { "" }, digits)
    };
    canonical
        .parse::<serde_json::Number>()
        .ok()
        .map(Value::Number)
}
pub(crate) fn json_bytes(value: &Value) -> Result<Vec<u8>> {
    serde_json::to_vec_pretty(value).map_err(|_| invalid("Cannot encode API configuration"))
}

// Key order affects profile alias precedence and archive tool inputs.
pub(crate) use crate::legacy_json::ordered_keys;
