use crate::{Error, Result};
use cam_json::{UnixText, UnixValue as Value};
use serde::Serialize;
use std::collections::BTreeMap;

/// A lossless registry record. Extensions and newer clients may add fields;
/// lifecycle updates must not discard them or reshape existing nested data.
#[derive(Clone, Debug, PartialEq, Serialize)]
#[serde(transparent)]
pub struct AgentRecord(BTreeMap<UnixText, Value>);

impl AgentRecord {
    pub fn new(value: impl Into<Value>) -> Result<Self> {
        match value.into() {
            Value::Object(fields) => {
                let mut record = Self(fields);
                if record.id().is_none() {
                    return Err(Error::InvalidRecord("id must be a string".into()));
                }
                record.normalize();
                Ok(record)
            }
            _ => Err(Error::InvalidRecord("expected a JSON object".into())),
        }
    }

    pub fn fields(&self) -> &BTreeMap<UnixText, Value> {
        &self.0
    }
    pub fn get(&self, key: &str) -> Option<&Value> {
        self.0.get(key.as_bytes())
    }
    pub fn text(&self, key: &str) -> Option<&str> {
        self.get(key).and_then(|value| value.as_str())
    }
    pub fn id(&self) -> Option<&str> {
        self.text("id")
    }

    /// Python's task-field helper: a nested task owns its defaults, when present.
    pub fn task_field(&self, key: &str) -> Option<&Value> {
        match self.get("task").and_then(|value| value.as_object()) {
            Some(task) => task.get(key.as_bytes()),
            None => self.get(key),
        }
    }

    pub fn name(&self) -> &str {
        self.task_field("name")
            .and_then(|value| value.as_str())
            .unwrap_or("")
    }

    pub fn name_text(&self) -> Option<&UnixText> {
        self.task_field("name").and_then(Value::as_text)
    }

    pub fn session_field(&self, key: &str) -> Option<&Value> {
        if let Some(value) = self.get(key) {
            return Some(value);
        }
        match key {
            "tmux_session" => self.get("session"),
            "context_path" => self.get("path"),
            "pid" => self.get("monitor_pid"),
            _ => None,
        }
    }

    pub fn merge(&mut self, fields: &serde_json::Map<String, serde_json::Value>) {
        self.0.extend(
            fields
                .iter()
                .map(|(key, value)| (key.into(), Value::from(value.clone()))),
        );
        self.normalize();
    }

    pub fn merge_unix(&mut self, fields: &BTreeMap<UnixText, Value>) {
        self.0.extend(fields.clone());
        self.normalize();
    }

    /// Port of storage.normalize_agent, including legacy completed -> stopped.
    /// This changes only lifecycle keys and keeps all other fields untouched.
    pub fn normalize(&mut self) {
        let original_status = self.text("status").unwrap_or("").to_owned();
        let original_state = self.text("state").unwrap_or("").to_owned();
        if !matches!(original_status.as_str(), "alive" | "dead") {
            if matches!(
                original_status.as_str(),
                "stopped" | "failed" | "killed" | "complete" | "completed"
            ) {
                self.set_text("status", "dead");
                self.set_text(
                    "state",
                    match original_status.as_str() {
                        "complete" | "completed" => "stopped",
                        other => other,
                    },
                );
            } else {
                self.set_text("status", "alive");
                self.set_text(
                    "state",
                    if original_state == "idle" {
                        "idle"
                    } else {
                        "running"
                    },
                );
                let preparing = self
                    .get("runtime")
                    .and_then(|r| r.get("preparing"))
                    .map(unix_truthy)
                    .unwrap_or(false);
                let initializing = matches!(original_status.as_str(), "pending" | "starting")
                    || original_state == "initializing"
                    || preparing;
                self.set_text(
                    "phase",
                    if initializing {
                        "initializing"
                    } else {
                        "started"
                    },
                );
            }
        }
        if self.text("status") == Some("alive") && original_state == "initializing" {
            self.set_text("phase", "initializing");
        }
        if self.text("status") == Some("dead") {
            if !matches!(self.text("state"), Some("stopped" | "failed" | "killed")) {
                self.set_text("state", "failed");
            }
            self.0.insert("phase".into(), Value::Null);
        } else {
            if !matches!(self.text("state"), Some("idle" | "running")) {
                self.set_text("state", "running");
            }
            if !matches!(self.text("phase"), Some("initializing" | "started")) {
                self.set_text("phase", "started");
            }
            if self.text("phase") == Some("initializing") {
                self.set_text("state", "running");
            }
        }
    }

    fn set_text(&mut self, key: &str, value: &str) {
        self.0.insert(key.into(), Value::String(value.into()));
    }
}

pub fn unix_truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(v) => *v,
        Value::Number(v) => v.as_f64() != Some(0.0),
        Value::String(v) => !v.is_empty(),
        Value::Array(v) => !v.is_empty(),
        Value::Object(v) => !v.is_empty(),
    }
}

pub fn json_truthy(value: &serde_json::Value) -> bool {
    use serde_json::Value;
    match value {
        Value::Null => false,
        Value::Bool(value) => *value,
        Value::Number(value) => value.as_f64() != Some(0.0),
        Value::String(value) => !value.is_empty(),
        Value::Array(value) => !value.is_empty(),
        Value::Object(value) => !value.is_empty(),
    }
}

/// Match the existing local AgentStore lookup precedence. Remote operation
/// routing must additionally reject ambiguous references before dispatch.
pub fn resolve<'a>(agents: &'a [AgentRecord], reference: &str) -> Option<&'a AgentRecord> {
    resolve_text(agents, &reference.into())
}

pub fn resolve_text<'a>(
    agents: &'a [AgentRecord],
    reference: &UnixText,
) -> Option<&'a AgentRecord> {
    let unicode = reference.as_str();
    if let Some(a) = agents
        .iter()
        .find(|a| unicode.is_some() && a.id() == unicode)
    {
        return Some(a);
    }
    if let Some(a) = agents.iter().find(|a| {
        ["tmux_session", "session"]
            .iter()
            .any(|key| a.get(key).and_then(Value::as_text) == Some(reference))
    }) {
        return Some(a);
    }
    let unique = |candidates: Vec<&'a AgentRecord>| {
        if candidates.len() == 1 {
            Some(candidates[0])
        } else {
            None
        }
    };
    if let Some(a) = unique(
        agents
            .iter()
            .filter(|a| {
                unicode
                    .map(|value| a.id().unwrap_or("").starts_with(value))
                    .unwrap_or(false)
            })
            .collect(),
    ) {
        return Some(a);
    }
    let lower = reference.to_lowercase();
    if let Some(a) = agents
        .iter()
        .find(|a| a.name_text().cloned().unwrap_or_default().to_lowercase() == lower)
    {
        return Some(a);
    }
    if let Some(a) = unique(
        agents
            .iter()
            .filter(|a| {
                a.name_text()
                    .cloned()
                    .unwrap_or_default()
                    .to_lowercase()
                    .starts_with(&lower)
            })
            .collect(),
    ) {
        return Some(a);
    }
    // Python int accepts surrounding whitespace and a leading '+'.
    let index = unicode?.trim().parse::<usize>().ok()?.checked_sub(1)?;
    agents.get(index)
}
