//! Source-compatible per-job and per-owner files, with private atomic writes.
use super::{invalid, number, safe_id, same_host, schedule, string};
use crate::{file, io_error, paths::CamPaths, Result};
use cam_json::{unix_json as json, UnixPath, UnixText, UnixValue as Value};
use fs2::FileExt;
use std::{
    fs::{self, File, OpenOptions},
    io::Write,
    os::unix::{ffi::OsStrExt, fs::OpenOptionsExt},
    path::{Path, PathBuf},
};

pub fn read(path: &Path) -> Result<Value> {
    Value::parse(&fs::read(path).map_err(|e| io_error(path, e))?)
        .map_err(|e| file::json_error(path, e))
}
fn valid_containers(record: &Value) -> bool {
    record.is_object()
        && ["schedule", "state", "policy", "command", "owner", "action"]
            .iter()
            .all(|key| {
                record
                    .get(key)
                    .map(|value| value.is_null() || value.is_object())
                    .unwrap_or(true)
            })
}
pub fn write(path: &Path, value: &Value) -> Result<()> {
    file::atomic_write(
        path,
        &serde_json::to_vec_pretty(value).map_err(|e| file::json_error(path, e))?,
    )
}
pub fn append(path: &Path, mut record: Value) -> Result<()> {
    record
        .as_object_mut()
        .ok_or_else(|| invalid("expected scheduler event object"))?
        .entry("ts".into())
        .or_insert_with(|| json!(schedule::iso(schedule::now())));
    let mut bytes = serde_json::to_vec(&record).map_err(|e| file::json_error(path, e))?;
    bytes.push(b'\n');
    file::ensure_parent(path)?;
    let mut out = OpenOptions::new()
        .create(true)
        .append(true)
        .mode(0o600)
        .open(path)
        .map_err(|e| io_error(path, e))?;
    // Interoperate with Python appenders by flocking the actual log inode.
    out.lock_exclusive().map_err(|e| io_error(path, e))?;
    out.write_all(&bytes)
        .and_then(|_| out.sync_data())
        .map_err(|e| io_error(path, e))
}
pub fn records(path: &Path) -> Vec<Value> {
    fs::read_to_string(path)
        .ok()
        .into_iter()
        .flat_map(|text| {
            text.lines()
                .filter_map(|line| Value::parse(line.as_bytes()).ok())
                .filter(Value::is_object)
                .collect::<Vec<_>>()
        })
        .collect()
}
pub fn try_lock(path: &Path) -> Result<Option<File>> {
    file::ensure_parent(path)?;
    let mut file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(0o600)
        .open(path)
        .map_err(|e| io_error(path, e))?;
    match file.try_lock_exclusive() {
        Ok(()) => {
            file.set_len(0).map_err(|e| io_error(path, e))?;
            write!(file, "{}", std::process::id()).map_err(|e| io_error(path, e))?;
            Ok(Some(file))
        }
        Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => Ok(None),
        Err(error) => Err(io_error(path, error)),
    }
}
fn scan(root: &Path, suffix: &str) -> Result<Vec<PathBuf>> {
    let entries = match fs::read_dir(root) {
        Ok(entries) => entries,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => return Err(io_error(root, e)),
    };
    let mut paths = entries
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| {
            p.file_name()
                .map(|s| s.as_bytes().ends_with(suffix.as_bytes()))
                .unwrap_or(false)
        })
        .collect::<Vec<_>>();
    paths.sort_by_key(|path| UnixText::from_os(path.as_os_str()));
    Ok(paths)
}
pub fn config(paths: &CamPaths) -> Result<Value> {
    let path = paths.cam_dir.join("cron/config.json");
    let mut value = if path.exists() {
        read(&path)?
    } else {
        json!({})
    };
    let fields = value
        .as_object_mut()
        .ok_or_else(|| invalid(format!("{}: not a JSON object", path.display())))?;
    for (key, value) in schedule::policy()["DEFAULT_CONFIG"].as_object().unwrap() {
        fields.entry(key.clone()).or_insert_with(|| value.clone());
    }
    if let Some(tick) = fields
        .get("tick".as_bytes())
        .filter(|value| crate::record::unix_truthy(value))
    {
        if !tick.is_object() {
            return Err(invalid("cron tick config must be an object"));
        }
        if let Some(max) = tick.get("max_jobs_per_tick") {
            super::integer(max)?;
        }
    }
    Ok(value)
}
pub fn ensure_config(paths: &CamPaths) -> Result<()> {
    let path = paths.cam_dir.join("cron/config.json");
    let _lock = file::lock(&file::sibling(&path, ".lock"))?;
    if !path.exists() {
        write(&path, &schedule::policy()["DEFAULT_CONFIG"])?;
    }
    Ok(())
}
pub fn find(records: &[Value], key: &str) -> Result<Option<Value>> {
    find_text(records, &key.into())
}
pub fn find_text(records: &[Value], key: &UnixText) -> Result<Option<Value>> {
    if key.is_empty() {
        return Ok(None);
    }
    if let Some(value) = records
        .iter()
        .find(|r| r["id"].as_text() == Some(key) || r["name"].as_text() == Some(key))
    {
        return Ok(Some(value.clone()));
    }
    let matching = records
        .iter()
        .filter(|r| {
            r["id"]
                .as_text()
                .map(|id| id.starts_with(key))
                .unwrap_or(false)
        })
        .collect::<Vec<_>>();
    match matching.len() {
        0 => Ok(None),
        1 => Ok(Some(matching[0].clone())),
        _ => Err(invalid(format!(
            "ambiguous prefix {key:?} — {}",
            matching
                .iter()
                .map(|r| string(r, "id"))
                .collect::<Vec<_>>()
                .join(", ")
        ))),
    }
}
pub fn archive(root: &Path, record: &Value, reason: &str, is_loop: bool) -> Result<PathBuf> {
    let stamp = schedule::now().format("%Y%m%d-%H%M%S").to_string();
    let text = |key: &str, fallback: &str| {
        record[key]
            .as_text()
            .filter(|s| !s.is_empty())
            .cloned()
            .unwrap_or_else(|| fallback.into())
            .replace("/", "_")
            .replace("\0", "_")
    };
    let name = text("name", "anon");
    let id = text("id", "noid");
    let mut filename = UnixText::from(format!("{stamp}-"));
    filename.push_text(&name);
    filename.push_str("-");
    filename.push_text(&id);
    let mut complete = filename.clone();
    complete.push_str(".json");
    let mut path = root.join(
        complete
            .to_os_string()
            .map_err(|e| invalid(e.to_string()))?,
    );
    if path.exists() {
        filename.push_str(&format!("-{}.json", super::id()));
        path = root.join(
            filename
                .to_os_string()
                .map_err(|e| invalid(e.to_string()))?,
        );
    }
    let mut record = record.clone();
    record[if is_loop {
        "archived_at"
    } else {
        "recycled_at"
    }] = json!(schedule::iso(schedule::now()));
    record[if is_loop {
        "archive_reason"
    } else {
        "recycle_reason"
    }] = json!(reason);
    write(&path, &record)?;
    Ok(path)
}

#[derive(Clone)]
pub struct JobStore {
    pub root: PathBuf,
    pub directory: PathBuf,
}
impl JobStore {
    pub fn new(paths: &CamPaths) -> Self {
        let root = paths.cam_dir.join("cron");
        Self {
            directory: root.join("jobs.d"),
            root,
        }
    }
    pub fn path(&self, id: &str) -> Result<PathBuf> {
        safe_id(id)?;
        Ok(self.directory.join(format!("{id}.json")))
    }
    pub fn lock(&self) -> Result<File> {
        file::lock(&self.root.join("jobs.lock"))
    }
    fn load_one(&self, path: &Path) -> Result<Value> {
        let value = read(path)?;
        if !valid_containers(&value) || value["id"].as_str().map(str::is_empty).unwrap_or(true) {
            return Err(invalid(format!(
                "{}: missing required fields",
                path.display()
            )));
        }
        Ok(value)
    }
    pub fn jobs(&self) -> Result<Vec<Value>> {
        Ok(scan(&self.directory, ".json")?
            .iter()
            .filter_map(|p| self.load_one(p).ok())
            .collect())
    }
    pub fn corrupt_files(&self) -> Result<Vec<PathBuf>> {
        Ok(scan(&self.directory, ".json")?
            .into_iter()
            .filter(|p| self.load_one(p).is_err())
            .collect())
    }
    pub fn validate(&self) -> Result<()> {
        let bad = self.corrupt_files()?;
        if !bad.is_empty() {
            return Err(invalid(format!(
                "corrupt job file(s): {}",
                bad.iter()
                    .map(|p| p.display().to_string())
                    .collect::<Vec<_>>()
                    .join(", ")
            )));
        }
        Ok(())
    }
    pub fn find(&self, key: &str) -> Result<Option<Value>> {
        self.find_text(&key.into())
    }
    pub fn find_text(&self, key: &UnixText) -> Result<Option<Value>> {
        if let Some(key) = key.as_str() {
            if let Ok(path) = self.path(key) {
                if let Ok(record) = self.load_one(&path) {
                    return Ok(Some(record));
                }
            }
        }
        find_text(&self.jobs()?, key)
    }
    pub fn save(&self, record: &Value) -> Result<()> {
        write(&self.path(string(record, "id"))?, record)
    }
    /// Caller holds jobs.lock across scan/duplicate check/publication.
    pub fn add(&self, record: &Value) -> Result<()> {
        self.validate()?;
        for other in self.jobs()? {
            if other["name"] == record["name"]
                && same_host(string(&other, "host"), string(record, "host"))
            {
                return Err(invalid(format!(
                    "a job named '{}' already exists",
                    string(record, "name")
                )));
            }
        }
        if self.path(string(record, "id"))?.exists() {
            return Err(invalid("job ID already exists"));
        }
        self.save(record)
    }
    pub fn delete(&self, id: &str) -> Result<()> {
        let path = self.path(id)?;
        match fs::remove_file(&path) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(io_error(&path, e)),
        }
    }
    pub fn migrate(&self, host: &str, time: schedule::Clock) -> Result<usize> {
        let legacy = self.root.join("jobs.json");
        if !legacy.exists() || !scan(&self.directory, ".json")?.is_empty() {
            return Ok(0);
        }
        let data = read(&legacy)?;
        let jobs = data["jobs"]
            .as_array()
            .ok_or_else(|| invalid("corrupt legacy cron registry"))?;
        let mut migrated = 0;
        for old in jobs {
            let mut schedule = old
                .get("schedule")
                .filter(|v| v.is_object())
                .cloned()
                .unwrap_or(json!({}));
            if schedule.get("next_due_at").is_none() {
                schedule["next_due_at"] = schedule::initial(&schedule, time)?;
            }
            let created = old["created_at"]
                .as_str()
                .filter(|s| !s.is_empty())
                .map(str::to_owned)
                .unwrap_or_else(|| schedule::iso(time));
            let id = old["id"]
                .as_str()
                .filter(|s| !s.is_empty())
                .map(str::to_owned)
                .unwrap_or_else(super::id);
            let normalized = json!({
                "version":1,"id":id,"name":old["name"].as_str().unwrap_or(""),
                "enabled":super::enabled(old),
                "kind":old.get("kind").filter(|v|crate::record::unix_truthy(v)).unwrap_or(&schedule["type"]),
                "host":old["host"].as_str().filter(|s|!s.is_empty()).unwrap_or(host),
                "created_by":old.get("created_by").filter(|v|crate::record::unix_truthy(v)).cloned().unwrap_or(json!({"type":"human","user":"","tty":""})),
                "schedule":schedule,"command":old.get("command").filter(|v|crate::record::unix_truthy(v)).cloned().unwrap_or(json!({})),
                "policy":{"ttl_days":old.get("ttl_days"),"expires_at":old.get("expires_at"),"max_attempts":super::number_or(&old["max_attempts"],3)},
                "state":{
                    "attempts":number(&old["attempts"],0),"created_at":created,
                    "updated_at":old["updated_at"].as_str().filter(|s|!s.is_empty()).unwrap_or(&created),
                    "last_due_at":old.get("last_due_at"),"last_run_id":old.get("last_run_id"),"last_status":old.get("last_status")
                }
            });
            self.save(&normalized)?;
            migrated += 1;
        }
        if migrated > 0 {
            fs::rename(&legacy, self.root.join("jobs.json.migrated"))
                .map_err(|e| io_error(&legacy, e))?;
        }
        Ok(migrated)
    }
}

#[derive(Clone)]
pub struct LoopStore {
    pub root: PathBuf,
    pub owner: String,
    pub owner_name: UnixText,
    pub session: UnixText,
}
impl LoopStore {
    pub fn new(paths: &CamPaths, owner: &str) -> Result<Self> {
        safe_id(owner)?;
        Ok(Self {
            root: paths.cam_dir.join("loops"),
            owner: owner.into(),
            owner_name: UnixText::default(),
            session: UnixText::default(),
        })
    }
    pub fn directory(&self) -> PathBuf {
        self.root.join(&self.owner)
    }
    pub fn path(&self) -> PathBuf {
        self.directory().join("agent.loop.json")
    }
    pub fn log(&self) -> PathBuf {
        self.directory().join("runs.jsonl")
    }
    pub fn lock_path(&self) -> PathBuf {
        file::sibling(&self.path(), ".lock")
    }
    pub fn load(&self) -> Result<Value> {
        let path = self.path();
        if !path.exists() {
            return Ok(
                json!({"schema":schedule::policy()["LOOP_SCHEMA_NAME"],"version":1,"agent_id":self.owner,"agent_name":self.owner_name,"tmux_session":self.session,"updated_at":schedule::iso(schedule::now()),"loops":[]}),
            );
        }
        let envelope = read(&path)?;
        if envelope["schema"] != schedule::policy()["LOOP_SCHEMA_NAME"]
            || !envelope["loops"]
                .as_array()
                .map(|records| records.iter().all(valid_containers))
                .unwrap_or(false)
        {
            return Err(invalid(format!("{}: schema mismatch", path.display())));
        }
        Ok(envelope)
    }
    pub fn save(&self, envelope: &Value) -> Result<()> {
        let mut envelope = envelope.clone();
        envelope["updated_at"] = json!(schedule::iso(schedule::now()));
        envelope["schema"] = schedule::policy()["LOOP_SCHEMA_NAME"].clone();
        envelope["version"] = json!(1);
        if envelope.get("agent_id").is_none() {
            envelope["agent_id"] = json!(self.owner);
        }
        if !self.owner_name.is_empty() {
            envelope["agent_name"] = json!(self.owner_name);
        }
        if !self.session.is_empty() {
            envelope["tmux_session"] = json!(self.session);
        }
        write(&self.path(), &envelope)
    }
    pub async fn add(&self, record: Value) -> Result<()> {
        let _lock = file::lock_cancellable(&self.lock_path()).await?;
        let mut envelope = self.load()?;
        if envelope["loops"]
            .as_array()
            .unwrap()
            .iter()
            .any(|r| r["name"] == record["name"])
        {
            return Err(invalid(format!(
                "a loop named '{}' already exists for owner '{}'",
                string(&record, "name"),
                self.owner
            )));
        }
        envelope["loops"].as_array_mut().unwrap().push(record);
        self.save(&envelope)
    }
    pub async fn remove(&self, key: &str) -> Result<Option<Value>> {
        self.remove_text(&key.into()).await
    }
    pub async fn remove_text(&self, key: &UnixText) -> Result<Option<Value>> {
        let _lock = file::lock_cancellable(&self.lock_path()).await?;
        let mut envelope = self.load()?;
        let record = match find_text(envelope["loops"].as_array().unwrap(), key)? {
            Some(record) => record,
            None => return Ok(None),
        };
        let path = archive(
            &self.directory().join("archive"),
            &record,
            "manual_remove",
            true,
        )?;
        envelope["loops"]
            .as_array_mut()
            .unwrap()
            .retain(|r| r["id"] != record["id"]);
        self.save(&envelope)?;
        append(
            &self.log(),
            json!({"event":"loop_removed","loop_id":record["id"],"loop_name":record["name"],"archive_path":UnixPath::from(path)}),
        )?;
        Ok(Some(record))
    }
    pub fn owners(paths: &CamPaths) -> Result<Vec<String>> {
        let root = paths.cam_dir.join("loops");
        let mut ids = Vec::new();
        for path in scan(&root, "")? {
            if path.is_dir() && path.join("agent.loop.json").exists() {
                if let Some(id) = path.file_name().and_then(|s| s.to_str()) {
                    if safe_id(id).is_ok() {
                        ids.push(id.into());
                    }
                }
            }
        }
        Ok(ids)
    }
}
