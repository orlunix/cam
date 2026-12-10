use crate::file::{atomic_write, ensure_parent, json_error, lock, sibling};
use crate::{io_error, Result};
use chrono::{DateTime, Utc};
use fs2::FileExt;
use serde_json::{json, Value};
use std::fs::{File, OpenOptions};
use std::io::{self, BufRead, BufReader, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::PathBuf;

#[derive(Clone, Debug)]
pub struct EventStore {
    path: PathBuf,
}

impl EventStore {
    pub fn new(path: impl Into<PathBuf>) -> Self {
        Self { path: path.into() }
    }

    pub fn append(&self, agent_id: &str, kind: &str, detail: Value) -> Result<()> {
        self.append_at(agent_id, kind, detail, Utc::now())
    }

    pub fn append_at(
        &self,
        agent_id: &str,
        kind: &str,
        detail: Value,
        now: DateTime<Utc>,
    ) -> Result<()> {
        let event = json!({"agent_id": agent_id, "type": kind,
            "ts": now.format("%Y-%m-%dT%H:%M:%SZ").to_string(),
            "detail": if !crate::record::json_truthy(&detail) { json!({}) } else { detail }});
        let mut bytes = serde_json::to_vec(&event).map_err(|e| json_error(&self.path, e))?;
        bytes.push(b'\n');
        ensure_parent(&self.path)?;
        // Native rotation shares this sidecar. The file flock also interoperates
        // with legacy Python appenders (which do not take a sidecar lock).
        let _lock = lock(&sibling(&self.path, ".lock"))?;
        let mut file = OpenOptions::new()
            .append(true)
            .create(true)
            .mode(0o600)
            .open(&self.path)
            .map_err(|e| io_error(&self.path, e))?;
        file.lock_exclusive().map_err(|e| io_error(&self.path, e))?;
        file.write_all(&bytes).map_err(|e| io_error(&self.path, e))
    }

    /// Prefix filtering and tail semantics match the legacy event store;
    /// limit=0 means all, and a negative limit drops that many oldest entries.
    pub fn read(
        &self,
        agent_id: Option<&str>,
        since: Option<&str>,
        limit: i64,
    ) -> Result<Vec<Value>> {
        let file = match File::open(&self.path) {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
            Err(e) => return Err(io_error(&self.path, e)),
        };
        let mut events = Vec::new();
        for line in BufReader::new(file).lines() {
            let line = line.map_err(|e| io_error(&self.path, e))?;
            let event: Value = match cam_json::parse(line.as_bytes()) {
                Ok(Value::Object(fields)) => Value::Object(fields),
                _ => continue,
            };
            let id = event.get("agent_id").and_then(Value::as_str).unwrap_or("");
            let ts = event.get("ts").and_then(Value::as_str).unwrap_or("");
            if agent_id
                .filter(|v| !v.is_empty())
                .map(|v| !id.starts_with(v))
                .unwrap_or(false)
                || since
                    .filter(|v| !v.is_empty())
                    .map(|v| ts < v)
                    .unwrap_or(false)
            {
                continue;
            }
            events.push(event);
        }
        let start = if limit > 0 {
            events.len().saturating_sub(limit as usize)
        } else {
            (limit.unsigned_abs() as usize).min(events.len())
        };
        Ok(events.split_off(start))
    }

    /// Cutoff is explicit so tests and scheduling share one clock. Native
    /// appenders cannot race rotation. Legacy Python rotation has the same
    /// inode-replacement limitation and must be quiescent during this operation.
    pub fn rotate_before(&self, cutoff: &str) -> Result<usize> {
        let _lock = lock(&sibling(&self.path, ".lock"))?;
        let events = self.read(None, None, 0)?;
        let mut removed = 0;
        let mut kept = Vec::new();
        for event in events {
            if event.get("ts").and_then(Value::as_str).unwrap_or("") < cutoff {
                removed += 1;
            } else {
                serde_json::to_writer(&mut kept, &event).map_err(|e| json_error(&self.path, e))?;
                kept.push(b'\n');
            }
        }
        if removed > 0 {
            atomic_write(&self.path, &kept)?;
        }
        Ok(removed)
    }
}
