//! Append-only legacy status and camc-msg/1 mailbox records. Unknown fields stay
//! data; damaged/incomplete JSONL rows do not hide later valid records.
use crate::{file, io_error, paths::CamPaths, Result};
use serde_json::{json, Value};
use std::{collections::BTreeSet, fs, io::Write, os::unix::fs::OpenOptionsExt, path::PathBuf};

#[derive(Clone)]
pub struct Ledger {
    pub path: PathBuf,
    paths: CamPaths,
}
pub struct Inbox {
    pub delivery: Value,
    pub turn: Option<Value>,
    pub read: bool,
}

/// Human references only. Durable records and Server envelopes retain full IDs.
#[derive(Clone)]
pub struct MessageIds(BTreeSet<String>);
impl MessageIds {
    pub fn new(ids: impl IntoIterator<Item = String>) -> Self {
        Self(ids.into_iter().collect())
    }
    pub fn insert(&mut self, id: &str) {
        self.0.insert(id.to_owned());
    }
    pub fn short(&self, id: &str) -> String {
        if !(9..=128).contains(&id.len()) || !id.bytes().all(|b| b.is_ascii_hexdigit()) {
            return id.to_owned();
        }
        for length in (8..id.len()).step_by(4) {
            let prefix = &id[..length];
            if !self.0.iter().any(|other| other != id && other.starts_with(prefix)) {
                return prefix.to_owned();
            }
        }
        id.to_owned()
    }
    pub fn resolve(&self, reference: &str) -> Result<String> {
        if self.0.contains(reference) || !(8..=128).contains(&reference.len())
            || !reference.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Ok(reference.to_owned());
        }
        let matches = self.0.iter().filter(|id| id.starts_with(reference)).collect::<Vec<_>>();
        if matches.len() > 1 {
            return Err(crate::Error::InvalidInput(format!(
                "ambiguous message ID '{reference}'; use a longer ID: {}",
                matches.iter().map(|s| s.as_str()).collect::<Vec<_>>().join(", ")
            )));
        }
        Ok(matches.first().map(|s| (*s).clone()).unwrap_or_else(|| reference.to_owned()))
    }
    /// Accept historical full markers and only unambiguous short markers.
    pub fn references(&self, id: &str) -> Vec<String> {
        let mut references = vec![id.to_owned()];
        if (9..=128).contains(&id.len()) && id.bytes().all(|b| b.is_ascii_hexdigit()) {
            let mut ids = self.clone();
            ids.insert(id);
            for length in (8..id.len()).step_by(4) {
                let prefix = &id[..length];
                if ids.resolve(prefix).map(|value| value == id).unwrap_or(false) {
                    references.push(prefix.to_owned());
                }
            }
        }
        references
    }
    pub fn result(&self, output: &str) -> String {
        let mut ids = self.clone();
        for line in output.lines() {
            if let Some((key, id)) = line.split_once('=') {
                if matches!(key, "MSG_ID" | "MESSAGE_ID" | "THREAD_ID" | "REPLIED_TO") {
                    ids.insert(id);
                }
            }
        }
        output.split_inclusive('\n').map(|line| {
            let text = line.strip_suffix('\n').unwrap_or(line);
            if let Some((key, id)) = text.split_once('=') {
                if matches!(key, "MSG_ID" | "MESSAGE_ID" | "THREAD_ID" | "REPLIED_TO") {
                    return format!("{key}={}{}", ids.short(id), if line.ends_with('\n') { "\n" } else { "" });
                }
            }
            line.to_owned()
        }).collect()
    }
}
pub fn string<'a>(value: &'a Value, key: &str) -> &'a str {
    value.get(key).and_then(Value::as_str).unwrap_or("")
}
pub fn sequence(value: &Value) -> i64 {
    value
        .as_i64()
        .or_else(|| value.as_str().and_then(|s| s.parse().ok()))
        .or_else(|| value.as_bool().map(i64::from))
        .or_else(|| value.as_f64().map(|n| n as i64))
        .unwrap_or(0)
}
fn key(value: &Value) -> String {
    serde_json::to_string(&json!([value.get("msg_id"), value.get("seq")])).unwrap()
}
impl Ledger {
    pub fn new(paths: &CamPaths) -> Self {
        Self {
            path: paths.cam_dir.join("messages.jsonl"),
            paths: paths.clone(),
        }
    }
    pub fn records(&self, id: Option<&str>) -> Vec<Value> {
        fs::read_to_string(&self.path)
            .ok()
            .into_iter()
            .flat_map(|s| {
                s.lines()
                    .filter_map(|s| cam_json::parse(s.as_bytes()).ok())
                    .collect::<Vec<_>>()
            })
            .filter(|v| v.is_object() && id.map(|id| v["msg_id"] == id).unwrap_or(true))
            .collect()
    }
    pub fn ids(&self) -> Result<MessageIds> {
        let mut ids = MessageIds::new(self.records(None).iter()
            .flat_map(|r| ["msg_id", "message_id", "reply_to"].into_iter()
                .filter_map(move |key| r[key].as_str().filter(|s| !s.is_empty()).map(str::to_owned))));
        let directory = self.paths.cam_dir.join("server/messages");
        let nodes = match fs::read_dir(&directory) {
            Ok(nodes) => nodes,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(ids),
            Err(e) => return Err(io_error(&directory, e)),
        };
        for node in nodes {
            let node = node.map_err(|e| io_error(&directory, e))?.path();
            if !node.is_dir() { continue; }
            let names = match fs::read_dir(&node) {
                Ok(names) => names,
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
                Err(e) => return Err(io_error(&node, e)),
            };
            for name in names {
                let name = name.map_err(|e| io_error(&node, e))?.file_name();
                if let Some(id) = name.to_str().and_then(|s| s.strip_suffix(".json")) {
                    ids.insert(id);
                }
            }
        }
        Ok(ids)
    }
    pub fn append(&self, records: impl IntoIterator<Item = Value>) -> Result<()> {
        let _lock = file::lock(&file::sibling(&self.path, ".lock"))?;
        let mut bytes = Vec::new();
        for mut record in records {
            record
                .as_object_mut()
                .unwrap()
                .entry("ts")
                .or_insert_with(|| {
                    json!(chrono::Utc::now().format("%Y-%m-%dT%H:%M:%SZ").to_string())
                });
            serde_json::to_writer(&mut bytes, &record)
                .map_err(|e| file::json_error(&self.path, e))?;
            bytes.push(b'\n');
        }
        let mut out = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .mode(0o600)
            .open(&self.path)
            .map_err(|e| io_error(&self.path, e))?;
        out.write_all(&bytes)
            .and_then(|_| out.sync_all())
            .map_err(|e| io_error(&self.path, e))
    }
    pub async fn thread_lock(&self, id: &str) -> Result<fs::File> {
        // Match Server's lock on normal transport IDs. Historical free-form
        // local IDs use a hashed private name instead of becoming a path.
        let valid = !id.is_empty()
            && id.len() <= 128
            && id.as_bytes()[0].is_ascii_alphanumeric()
            && id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b));
        let name = if valid {
            format!("{id}.lock")
        } else {
            format!("legacy-{:x}.lock", md5::compute(id.as_bytes()))
        };
        file::lock_cancellable(&self.paths.cam_dir.join("server/thread-locks").join(name)).await
    }
    pub fn sent(&self, id: &str) -> Option<Value> {
        self.records(Some(id))
            .into_iter()
            .find(|r| r["status"] == "sent")
    }
    pub fn replied(&self, id: &str) -> Option<String> {
        self.records(Some(id))
            .iter()
            .find(|r| r["status"] == "replied")
            .and_then(|r| match r.get("reply") {
                None => Some(String::new()),
                Some(Value::String(text)) => Some(text.clone()),
                _ => None,
            })
    }
    pub fn turns(&self, id: &str) -> Vec<Value> {
        let mut rows = self
            .records(Some(id))
            .into_iter()
            .filter(|v| v["record"] == "turn")
            .collect::<Vec<_>>();
        rows.sort_by_key(|r| sequence(&r["seq"]));
        rows
    }
    pub fn next_seq(&self, id: &str) -> i64 {
        self.turns(id)
            .iter()
            .map(|r| sequence(&r["seq"]))
            .max()
            .unwrap_or(0)
            .max(0)
            .saturating_add(1)
    }
    pub fn inbox(&self, candidates: &[String], all: bool) -> Vec<Inbox> {
        let records = self.records(None);
        let mut read = BTreeSet::new();
        let mut turns = std::collections::BTreeMap::new();
        for record in &records {
            if record["record"] == "read"
                && candidates
                    .iter()
                    .any(|s| record["mailbox_id"] == s.as_str())
            {
                read.insert((key(record), string(record, "mailbox_id").to_owned()));
            }
            if record["record"] == "turn" {
                turns.insert(key(record), record.clone());
            }
        }
        let mut inbox = records
            .into_iter()
            .filter(|r| {
                r["record"] == "delivery"
                    && candidates.iter().any(|s| r["mailbox_id"] == s.as_str())
            })
            .filter_map(|delivery| {
                let key = key(&delivery);
                let seen =
                    read.contains(&(key.clone(), string(&delivery, "mailbox_id").to_owned()));
                (all || !seen).then(|| Inbox {
                    delivery,
                    turn: turns.get(&key).cloned(),
                    read: seen,
                })
            })
            .collect::<Vec<_>>();
        inbox.sort_by(|a, b| string(&a.delivery, "ts").cmp(string(&b.delivery, "ts")));
        inbox
    }
    pub fn mark(&self, id: &str, seq: Value, mailbox: &str) -> Result<()> {
        self.append([json!({"record":"read","schema":"camc-msg/1","msg_id":id,"seq":seq,"mailbox_id":mailbox})])
    }
}
