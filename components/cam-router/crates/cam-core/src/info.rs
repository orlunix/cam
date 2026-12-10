//! Read-only agent snapshots shared by CLI and the future native Server backend.
use crate::paths::CamPaths;
use crate::record::{unix_truthy as json_truthy, AgentRecord};
use crate::terminal::Tmux;
use cam_json::{unix_json as json, UnixValue as Value};
use chrono::{Datelike, TimeZone, Utc};
use std::path::{Path, PathBuf};

pub fn same_host(agent: Option<&str>, local: &str) -> bool {
    if local.is_empty() {
        return true;
    }
    match agent.filter(|s| !s.is_empty()) {
        None => true,
        Some(host) => host == local || host.split('.').next() == local.split('.').next(),
    }
}

pub fn hostname() -> crate::Result<String> {
    let mut buffer = [0u8; 256];
    let status = unsafe { libc::gethostname(buffer.as_mut_ptr().cast(), buffer.len()) };
    if status != 0 {
        return Err(crate::io_error(
            Path::new("gethostname"),
            std::io::Error::last_os_error(),
        ));
    }
    let length = buffer.iter().position(|b| *b == 0).unwrap_or(buffer.len());
    Ok(String::from_utf8_lossy(&buffer[..length]).into_owned())
}

#[derive(Clone, Debug)]
pub struct Snapshot {
    pub record: AgentRecord,
    pub updated_at: Option<String>,
    pub socket: Option<PathBuf>,
}

impl Snapshot {
    pub async fn read(record: AgentRecord, paths: &CamPaths, fallback: &Path) -> Self {
        let mut updated_at = None;
        let mut socket = None;
        if let Some(session) = record
            .session_field("tmux_session")
            .and_then(|value| value.as_str())
            .filter(|s| !s.is_empty())
        {
            if let Ok(tmux) = Tmux::for_record(Some(&record), paths, session, fallback.into()) {
                socket = tmux.socket.clone();
                updated_at = tmux.activity().await.ok().flatten().and_then(epoch_iso);
            }
        }
        if updated_at.is_none() {
            updated_at = static_updated_at(&record);
        }
        Self {
            record,
            updated_at,
            socket,
        }
    }

    pub fn json(&self) -> Value {
        agent_json(
            &self.record,
            self.socket.as_deref(),
            self.updated_at.as_deref(),
        )
    }
}

pub fn static_updated_at(record: &AgentRecord) -> Option<String> {
    ["started_at", "completed_at"]
        .iter()
        .filter_map(|key| record.text(key))
        .filter(|v| !v.is_empty())
        .max()
        .map(str::to_owned)
}

pub fn epoch_iso(epoch: i64) -> Option<String> {
    if epoch <= 0 {
        return None;
    }
    let value = Utc.timestamp_opt(epoch, 0).single()?;
    if value.year() > 9999 {
        return None;
    }
    Some(value.format("%Y-%m-%dT%H:%M:%SZ").to_string())
}

/// Stable ordering: tagged groups first, case-insensitive first tag, then last
/// activity descending. Equal keys retain input order like Python's stable sort.
pub fn sort(snapshots: &mut [Snapshot]) {
    snapshots.sort_by(|a, b| b.updated_at.cmp(&a.updated_at));
    let group = |s: &Snapshot| {
        let tags = s
            .record
            .task_field("tags")
            .and_then(|value| value.as_array());
        let first = tags
            .and_then(|tags| tags.first())
            .and_then(|value| value.as_text());
        (
            first.is_none(),
            first.cloned().unwrap_or_default().to_lowercase(),
        )
    };
    snapshots.sort_by_key(group);
}

fn field(record: &AgentRecord, key: &str, default: Value) -> Value {
    record.get(key).cloned().unwrap_or((default).into())
}
fn present(value: Option<&Value>) -> Option<&Value> {
    value.filter(|v| json_truthy(v))
}

pub fn agent_json(record: &AgentRecord, socket: Option<&Path>, updated_at: Option<&str>) -> Value {
    let mut task = record
        .get("task")
        .and_then(|value| value.as_object())
        .cloned()
        .unwrap_or_else(|| {
            json!({"name":present(record.get("name")).cloned().unwrap_or(json!("")),
               "tool":field(record,"tool",json!("")), "prompt":field(record,"prompt",json!("")),
               "auto_confirm":true,"auto_exit":field(record,"auto_exit",json!(false))})
            .as_object()
            .unwrap()
            .clone()
        });
    task.entry("tags".into())
        .or_insert_with(|| (json!([])).into());
    let session = present(record.get("tmux_session"))
        .cloned()
        .unwrap_or_else(|| field(record, "session", json!("")));
    let socket = present(record.get("tmux_socket"))
        .cloned()
        .unwrap_or_else(|| {
            socket
                .map(|s| json!(cam_json::UnixText::from_os(s.as_os_str())))
                .unwrap_or(json!(""))
        });
    let context = record.get("context").and_then(|value| value.as_object());
    let transport = present(record.get("transport_type"))
        .cloned()
        .unwrap_or_else(|| {
            let host = context
                .and_then(|v| present(v.get(b"host".as_slice())))
                .and_then(|value| value.as_str());
            json!(if host
                .map(|v| !["localhost", "127.0.0.1"].contains(&v))
                .unwrap_or(false)
            {
                "ssh"
            } else {
                "local"
            })
        });
    let context_name = present(record.get("context_name"))
        .cloned()
        .unwrap_or_else(|| {
            context
                .and_then(|v| v.get(b"name".as_slice()))
                .cloned()
                .unwrap_or((json!("")).into())
        });
    json!({
        "id":field(record,"id",json!("")), "session_id":field(record,"session_id",json!("")),
        "task":task,"context_id":field(record,"context_id",json!("")),"context_name":context_name,
        "context_path":present(record.get("context_path")).cloned().unwrap_or_else(|| field(record,"path",json!(""))),
        "transport_type":transport,"status":field(record,"status",json!("")),"phase":field(record,"phase",Value::Null),
        "state":field(record,"state",json!("")),"tmux_session":session,"tmux_socket":socket,
        "pid":record.get("pid").filter(|v| !v.is_null()).cloned().unwrap_or_else(|| (field(record,"monitor_pid",Value::Null)).into()),
        "hostname":field(record,"hostname",json!("")),"started_at":field(record,"started_at",Value::Null),
        "completed_at":field(record,"completed_at",Value::Null),"updated_at":updated_at,
        "exit_reason":field(record,"exit_reason",Value::Null),"retry_count":field(record,"retry_count",json!(0)),
        "cost_estimate":field(record,"cost_estimate",Value::Null),"files_changed":field(record,"files_changed",json!([]))
    })
}
