//! Explicit legacy migration and local upgrade helpers. Registry backups precede
//! terminal changes; PID hints alone never authorize stopping a process.
use crate::{
    file, info, io_error, management,
    paths::CamPaths,
    process_identity::Process,
    record::{unix_truthy as json_truthy, AgentRecord},
    store::AgentStore,
    terminal::Tmux,
    Result,
};
use cam_json::{unix_json as json, UnixValue as Value};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    io::Write,
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    time::Duration,
};

#[derive(Default)]
pub struct Migration {
    pub migrated: usize,
    pub skipped: usize,
    pub backup: Option<PathBuf>,
}
fn legacy(record: &AgentRecord) -> bool {
    record.get("session").map(json_truthy).unwrap_or(false)
        && !record.get("tmux_session").map(json_truthy).unwrap_or(false)
}
fn local(record: &AgentRecord, host: &str) -> bool {
    info::same_host(record.text("hostname"), host)
        && info::agent_json(record, None, None)["transport_type"].as_str() == Some("local")
}
fn preparing(record: &AgentRecord, paths: &CamPaths) -> bool {
    record
        .get("runtime")
        .map(|runtime| runtime.get("preparing").map(json_truthy).unwrap_or(false))
        .unwrap_or(false)
        || crate::operation::active(record)
        || match fs::symlink_metadata(
            paths
                .cam_dir
                .join("pids")
                .join(format!("{}.launch.json", record.id().unwrap_or(""))),
        ) {
            Ok(_) => true,
            Err(error) => error.kind() != std::io::ErrorKind::NotFound,
        }
}
fn tmux(record: &AgentRecord, paths: &CamPaths) -> Result<Tmux> {
    Tmux::for_record(
        Some(record),
        paths,
        record.text("session").unwrap_or("").trim(),
        "tmux".into(),
    )
}

fn converted(
    record: &AgentRecord,
    projection: Value,
    id: &str,
    session: &str,
    socket: Option<&Path>,
) -> Result<AgentRecord> {
    let mut fields = record.fields().clone();
    for key in [
        "session",
        "path",
        "monitor_pid",
        "name",
        "tool",
        "prompt",
        "auto_confirm",
        "auto_exit",
    ] {
        fields.remove(key.as_bytes());
    }
    fields.extend(projection.as_object().unwrap().clone());
    // Retain explicit flat task policies when introducing the nested task.
    // Otherwise task_field would stop seeing replay options still at root.
    if !record
        .get("task")
        .map(|value| value.is_object())
        .unwrap_or(false)
    {
        let task = fields
            .get_mut(b"task".as_slice())
            .unwrap()
            .as_object_mut()
            .unwrap();
        for key in [
            "auto_confirm",
            "auto_exit_enable",
            "tags",
            "requested_tool",
            "system_prompt",
            "system_prompt_source",
            "system_prompt_file",
        ] {
            if let Some(value) = record.get(key) {
                task.insert(key.into(), value.clone());
            }
        }
    }
    fields.insert("id".into(), (json!(id)).into());
    fields.insert("tmux_session".into(), (json!(session)).into());
    fields.insert(
        "tmux_socket".into(),
        (json!(socket
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_default()))
        .into(),
    );
    AgentRecord::new(Value::Object(fields))
}

/// Create a unique, private, byte-exact backup while the caller holds the
/// registry lock. create_new also handles collisions with other processes.
fn backup(store: &AgentStore, bytes: &[u8], stamp: &str) -> Result<PathBuf> {
    let metadata = fs::metadata(store.path()).map_err(|e| io_error(store.path(), e))?;
    let base = file::sibling(store.path(), &format!(".legacy-{stamp}"));
    for number in 1..10000 {
        let path = if number == 1 {
            base.clone()
        } else {
            file::sibling(&base, &format!("-{number}"))
        };
        let mut output = match fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)
        {
            Ok(file) => file,
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(io_error(&path, error)),
        };
        let result = (|| {
            output.write_all(bytes)?;
            output.sync_all()?;
            filetime::set_file_times(
                &path,
                filetime::FileTime::from_last_access_time(&metadata),
                filetime::FileTime::from_last_modification_time(&metadata),
            )?;
            fs::File::open(file::parent(&path))?.sync_all()
        })();
        if let Err(error) = result {
            let _ = fs::remove_file(&path);
            return Err(io_error(&path, error));
        }
        return Ok(path);
    }
    Err(crate::Error::InvalidInput(
        "Cannot allocate a unique legacy backup".into(),
    ))
}

pub async fn migrate_legacy(paths: &CamPaths) -> Result<Migration> {
    let store = AgentStore::new(paths.agents());
    let host = info::hostname()?;
    let initial = store.list()?.into_iter().filter(legacy).collect::<Vec<_>>();
    let mut report = Migration::default();
    if initial.is_empty() {
        return Ok(report);
    }
    // Retain old IDs for the entire batch: a later migration must not reuse an
    // ID whose old monitor or pending external state may still be winding down.
    let mut reserved = initial
        .iter()
        .filter_map(AgentRecord::id)
        .map(str::to_owned)
        .collect::<BTreeSet<_>>();
    // Missing/dead/foreign sessions stay completely read-only, as in Source.
    let mut found = false;
    for record in &initial {
        if local(record, &host)
            && management::valid_id(record.id().unwrap_or(""))
            && !preparing(record, paths)
        {
            if let Ok(tmux) = tmux(record, paths) {
                found |= tmux.probe_exact().await.unwrap_or(false);
            }
        }
    }
    if !found {
        report.skipped = initial.len();
        return Ok(report);
    }
    let _migration =
        file::lock_cancellable(&paths.cam_dir.join("pids/.legacy-migration.lock")).await?;
    for observed in initial {
        let id = observed.id().unwrap();
        if !local(&observed, &host) || !management::valid_id(id) || preparing(&observed, paths) {
            report.skipped += 1;
            continue;
        }
        // Always acquire operation before registry, matching stop/reboot's order.
        let _operation = file::lock_cancellable(
            &paths
                .cam_dir
                .join("pids")
                .join(format!("{id}.operation.lock")),
        )
        .await?;
        let mut edit = store.edit().await?;
        let index = match edit.records.iter().position(|r| {
            legacy(r)
                && management::same_launch(r, &observed)
                && r.get("session") == observed.get("session")
        }) {
            Some(index) => index,
            None => {
                report.skipped += 1;
                continue;
            }
        };
        let record = edit.records[index].clone();
        if preparing(&record, paths) {
            report.skipped += 1;
            continue;
        }
        let previous = match tmux(&record, paths) {
            Ok(tmux) => tmux,
            Err(_) => {
                report.skipped += 1;
                continue;
            }
        };
        if !previous.probe_exact().await.unwrap_or(false) {
            report.skipped += 1;
            continue;
        }
        if report.backup.is_none() {
            report.backup = Some(backup(
                &store,
                &edit.source,
                &chrono::Utc::now().format("%Y%m%d-%H%M%S").to_string(),
            )?);
        }
        let known = edit
            .records
            .iter()
            .filter_map(AgentRecord::id)
            .collect::<BTreeSet<_>>();
        let mut selected = None;
        for _ in 0..32 {
            let id = uuid::Uuid::new_v4().simple().to_string()[..8].to_owned();
            if known.contains(id.as_str()) || !reserved.insert(id.clone()) {
                continue;
            }
            let name = format!("cam-{id}-m");
            // rename fails closed if either the session or alias is occupied.
            let candidate = Tmux {
                session: name.clone(),
                ..previous.clone()
            };
            if candidate.probe_exact().await.unwrap_or(true) {
                continue;
            }
            selected = Some((id, name));
            break;
        }
        let (new_id, new_session) = match selected {
            Some(value) => value,
            None => {
                report.skipped += 1;
                continue;
            }
        };
        let snapshot = info::Snapshot::read(record.clone(), paths, &previous.program).await;
        let renamed = match previous.rename(&new_session).await {
            Ok(renamed) => renamed,
            Err(error) => {
                eprintln!("Legacy migration skipped {id}: {error}");
                report.skipped += 1;
                continue;
            }
        };
        edit.records[index] = converted(
            &record,
            snapshot.json(),
            &new_id,
            &new_session,
            renamed.socket(),
        )?;
        if let Err(error) = edit.commit() {
            // atomic_write may report a directory fsync error after publication.
            // Undo the terminal rename only with positive proof of old bytes.
            if fs::read(store.path()).ok().as_deref() == Some(edit.source.as_slice()) {
                renamed.rollback().await?;
            }
            return Err(error);
        }
        report.migrated += 1;
    }
    Ok(report)
}

#[cfg(test)]
mod tests;

/// Rename only missing names, inside one fresh registry transaction. Existing
/// names and arbitrary extension fields survive concurrent maintenance.
pub fn name_unnamed(paths: &CamPaths) -> Result<usize> {
    let store = AgentStore::new(paths.agents());
    let unnamed =
        |record: &AgentRecord| !record.task_field("name").map(json_truthy).unwrap_or(false);
    if !store.list()?.iter().any(unnamed) {
        return Ok(0);
    }
    store.transaction(|records| {
        let base = |record: &AgentRecord| {
            record
                .text("context_path")
                .and_then(|p| p.trim_end_matches('/').rsplit('/').next())
                .filter(|s| !s.is_empty())
                .unwrap_or("agent")
                .to_owned()
        };
        let mut counts = BTreeMap::new();
        for record in records.iter().filter(|r| unnamed(r)) {
            *counts.entry(base(record)).or_insert(0usize) += 1;
        }
        let mut fixed = 0;
        for record in records.iter_mut().filter(|r| unnamed(r)) {
            let base = base(record);
            let name = if counts[&base] > 1 {
                format!(
                    "{base}-{}",
                    record
                        .id()
                        .unwrap_or("")
                        .chars()
                        .take(4)
                        .collect::<String>()
                )
            } else {
                base
            };
            if let Some(mut task) = record.get("task").filter(|v| v.is_object()).cloned() {
                task["name"] = (json!(name)).into();
                record.merge_unix(json!({"task":task}).as_object().unwrap());
            } else {
                record.merge_unix(json!({"name":name}).as_object().unwrap());
            }
            fixed += 1;
        }
        Ok(fixed)
    })
}

/// Upgrade may retire orphan monitors as well as those in the registry. Limit
/// authority to a recognized monitor entrypoint, same UID/HOME and PID birth.
pub async fn stop_monitors(paths: &CamPaths) -> Result<usize> {
    let mut targets = BTreeSet::new();
    for entry in fs::read_dir("/proc").map_err(|e| io_error(Path::new("/proc"), e))? {
        let pid = match entry
            .ok()
            .and_then(|e| e.file_name().to_str()?.parse::<u32>().ok())
        {
            Some(pid) if pid != std::process::id() => pid,
            _ => continue,
        };
        let process = match Process::read(pid) {
            Some(p) if p.home_is(&paths.home) => p,
            _ => continue,
        };
        let index = match process.entrypoint("_monitor") {
            Some(index) => index,
            None => continue,
        };
        if let Some(id) = process
            .argv
            .get(index + 1)
            .filter(|id| management::valid_id(id))
        {
            targets.insert((id.clone(), pid, process.identity.start_ticks));
        }
    }
    let mut killed = 0;
    for (id, pid, birth) in targets {
        let _operation = file::lock_cancellable(
            &paths
                .cam_dir
                .join("pids")
                .join(format!("{id}.operation.lock")),
        )
        .await?;
        let process = match Process::read(pid) {
            Some(p)
                if p.identity.start_ticks == birth
                    && p.home_is(&paths.home)
                    && p.is_daemon("_monitor", &id) =>
            {
                p
            }
            _ => continue,
        };
        process.identity.terminate(Duration::from_secs(3)).await?;
        for _ in 0..40 {
            if process.identity.exited() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        if process.identity.exited() {
            killed += 1;
        }
    }
    Ok(killed)
}
