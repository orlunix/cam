//! Structured local SDK. There is no CLI parser, implicit remote routing, or
//! stdout transport in the business layer. Contexts are explicit and reusable.
pub mod management;
pub mod operation;
pub mod presentation;
pub mod receiver;
pub mod terminals;
pub mod worker;
use crate::{paths::CamPaths, runtime::Environment, Error, Result};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::path::PathBuf;

#[derive(Clone)]
pub struct Context {
    pub paths: CamPaths,
    pub env: Environment,
    pub executable: PathBuf,
    pub node: String,
    pub state: PathBuf,
}
#[derive(Default, Serialize, Deserialize)]
pub struct Output {
    pub stdout: String,
    pub stderr: String,
    pub code: i32,
}
impl Output {
    pub fn text(text: impl Into<String>) -> Self {
        Self {
            stdout: text.into(),
            ..Self::default()
        }
    }
    pub fn error(code: i32, message: impl Into<String>) -> Self {
        Self {
            code,
            stderr: message.into(),
            ..Self::default()
        }
    }
}
pub fn invalid(message: impl Into<String>) -> Error {
    Error::InvalidInput(message.into())
}
pub fn text<'a>(value: &'a Value, key: &str) -> &'a str {
    value
        .get(key)
        .and_then(|value| value.as_str())
        .unwrap_or("")
}
pub fn flag(value: &Value, key: &str) -> bool {
    value
        .get(key)
        .map(crate::record::json_truthy)
        .unwrap_or(false)
}
pub fn number(value: &Value, key: &str, default: i64) -> i64 {
    value
        .get(key)
        .and_then(|v| v.as_i64().or_else(|| v.as_str()?.parse().ok()))
        .unwrap_or(default)
}
pub fn pretty(value: &impl serde::Serialize) -> String {
    format!("{}\n", serde_json::to_string_pretty(value).unwrap())
}
impl Context {
    pub fn local_record(&self, id: &str) -> Result<crate::record::AgentRecord> {
        let record = crate::store::AgentStore::new(self.paths.agents())
            .list()?
            .into_iter()
            .find(|r| r.id() == Some(id))
            .ok_or_else(|| invalid("AGENT_NOT_FOUND"))?;
        if !crate::info::same_host(record.text("hostname"), &crate::info::hostname()?) {
            return Err(invalid("agent is owned by another machine"));
        }
        Ok(record)
    }
    pub fn tmux(&self, record: &crate::record::AgentRecord) -> Result<crate::terminal::Tmux> {
        let session = record
            .session_field("tmux_session")
            .and_then(|value| value.as_str())
            .filter(|s| !s.is_empty())
            .ok_or_else(|| invalid("agent has no tmux session"))?;
        let program = crate::runtime::Runtime::explicit(self.env.clone(), "/bin/sh".into())
            .resolve("tmux")
            .unwrap_or_else(|| "/bin/tmux".into());
        crate::terminal::Tmux::for_record(Some(record), &self.paths, session, program)
    }
}
