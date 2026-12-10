use crate::file::{atomic_write, json_error, lock, sibling};
use crate::record::{resolve, AgentRecord};
use crate::{io_error, Result};
use fs2::FileExt;
use serde_json::{Map, Value};
use std::fs::File;
use std::io::{self, Read};
use std::path::{Path, PathBuf};

/// JSON registry compatible with Python's agents.json and agents.json.lock.
#[derive(Clone, Debug)]
pub struct AgentStore {
    path: PathBuf,
}

impl AgentStore {
    pub fn new(path: impl Into<PathBuf>) -> Self {
        Self { path: path.into() }
    }
    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn list(&self) -> Result<Vec<AgentRecord>> {
        self.read().map(|(_, records)| records)
    }

    fn read(&self) -> Result<(Vec<u8>, Vec<AgentRecord>)> {
        let mut file = match File::open(&self.path) {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                return Ok((b"[]".to_vec(), Vec::new()))
            }
            Err(e) => return Err(io_error(&self.path, e)),
        };
        file.lock_shared().map_err(|e| io_error(&self.path, e))?;
        let mut bytes = Vec::new();
        file.read_to_end(&mut bytes)
            .map_err(|e| io_error(&self.path, e))?;
        let values = cam_json::UnixValue::parse(&bytes).map_err(|e| json_error(&self.path, e))?;
        let values = values
            .as_array()
            .ok_or_else(|| crate::Error::InvalidRecord("registry must be an array".into()))?;
        let records = values
            .iter()
            .cloned()
            .map(AgentRecord::new)
            .collect::<Result<_>>()?;
        Ok((bytes, records))
    }

    /// Explicit maintenance may need a bounded async terminal RPC while holding
    /// the Python-compatible registry lock. Retain the exact pre-edit bytes for
    /// backup and failed-publication checks; writes require this live guard.
    pub(crate) async fn edit(&self) -> Result<Edit<'_>> {
        let lock = crate::file::lock_cancellable(&sibling(&self.path, ".lock")).await?;
        let (source, records) = self.read()?;
        Ok(Edit {
            store: self,
            _lock: lock,
            source,
            records,
        })
    }

    pub fn get(&self, reference: &str) -> Result<Option<AgentRecord>> {
        Ok(resolve(&self.list()?, reference).cloned())
    }

    pub fn get_text(&self, reference: &cam_json::UnixText) -> Result<Option<AgentRecord>> {
        Ok(crate::record::resolve_text(&self.list()?, reference).cloned())
    }

    pub fn save(&self, record: AgentRecord) -> Result<()> {
        self.modify(|records| {
            if let Some(index) = records.iter().position(|a| a.id() == record.id()) {
                records[index] = record;
            } else {
                records.push(record);
            }
        })
    }

    pub fn update(
        &self,
        id: &str,
        expected_launch_id: Option<&str>,
        fields: &Map<String, Value>,
    ) -> Result<Option<AgentRecord>> {
        self.modify(|records| {
            let record = records.iter_mut().find(|a| a.id() == Some(id))?;
            if let Some(launch_id) = expected_launch_id {
                if record.text("launch_id") != Some(launch_id) {
                    return None;
                }
                if record.text("status") == Some("dead")
                    && fields.get("status").and_then(Value::as_str) == Some("dead")
                {
                    return None; // First terminal result wins within this launch.
                }
            }
            if record.text("status") == Some("dead")
                && !fields.contains_key("status")
                && matches!(
                    fields.get("state").and_then(Value::as_str),
                    Some("idle" | "running")
                )
            {
                return None; // A late monitor screen must never revive a dead tool.
            }
            record.merge(fields);
            Some(record.clone())
        })
    }

    pub fn remove(&self, id: &str) -> Result<bool> {
        self.modify(|records| {
            let before = records.len();
            records.retain(|a| a.id() != Some(id));
            before != records.len()
        })
    }

    fn modify<T>(&self, change: impl FnOnce(&mut Vec<AgentRecord>) -> T) -> Result<T> {
        self.transaction(|records| Ok(change(records)))
    }

    /// Lifecycle operations must validate launch ownership and publish their
    /// update under the same lock. Failed transactions leave the file intact.
    pub(crate) fn transaction<T>(
        &self,
        change: impl FnOnce(&mut Vec<AgentRecord>) -> Result<T>,
    ) -> Result<T> {
        let _lock = lock(&sibling(&self.path, ".lock"))?;
        // A corrupted/unreadable registry aborts before invoking the change.
        // It must never be interpreted as an empty registry and overwritten.
        let mut records = self.list()?;
        let result = change(&mut records)?;
        for record in &mut records {
            record.normalize();
        }
        let bytes = serde_json::to_vec_pretty(&records).map_err(|e| json_error(&self.path, e))?;
        atomic_write(&self.path, &bytes)?;
        Ok(result)
    }
}

pub(crate) struct Edit<'a> {
    store: &'a AgentStore,
    _lock: File,
    pub source: Vec<u8>,
    pub records: Vec<AgentRecord>,
}
impl Edit<'_> {
    pub fn commit(&mut self) -> Result<()> {
        for record in &mut self.records {
            record.normalize();
        }
        let bytes = serde_json::to_vec_pretty(&self.records)
            .map_err(|error| json_error(&self.store.path, error))?;
        atomic_write(&self.store.path, &bytes)?;
        self.source = bytes;
        Ok(())
    }
}
