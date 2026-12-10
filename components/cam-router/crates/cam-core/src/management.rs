//! Adoption and explicit orphan cleanup. No shell alone revives a stopped tool,
//! and a failed/unknown tmux probe never authorizes deleting a record.
use crate::{
    file, info, io_error, launch, monitor, paths::CamPaths, record::AgentRecord, sessions,
    store::AgentStore, terminal::Tmux, Error, Result,
};
use cam_json::{unix_json as json, UnixText};
use std::{
    collections::BTreeSet,
    fs,
    os::unix::fs::MetadataExt,
    path::{Component, Path},
    time::Duration,
};

fn invalid(message: &str) -> Error {
    Error::InvalidInput(message.into())
}
fn stamp() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
}
fn session(record: &AgentRecord) -> &str {
    record
        .session_field("tmux_session")
        .and_then(|value| value.as_str())
        .unwrap_or("")
}
pub(crate) fn same_launch(current: &AgentRecord, observed: &AgentRecord) -> bool {
    current.id() == observed.id()
        && [
            "launch_id",
            "started_at",
            "tmux_session",
            "context_path",
            "hostname",
        ]
        .iter()
        .all(|key| current.session_field(key) == observed.session_field(key))
}
pub(crate) fn valid_id(id: &str) -> bool {
    !id.is_empty()
        && !id.contains('\0')
        && Path::new(id).components().count() == 1
        && matches!(
            Path::new(id).components().next(),
            Some(Component::Normal(_))
        )
}
pub struct Adopted {
    pub record: AgentRecord,
    pub existing: bool,
    pub monitor_pid: Option<u32>,
    pub warning: Option<String>,
}

pub async fn adopt(
    paths: &CamPaths,
    session_name: &str,
    tool: &UnixText,
    name: Option<&UnixText>,
    workdir: &Path,
    executable: &Path,
) -> Result<Adopted> {
    let store = AgentStore::new(paths.agents());
    // Different callers adopting one session must select one record/monitor.
    let key = format!("{:x}", md5::compute(session_name.as_bytes()));
    let _adoption = file::lock_cancellable(
        &paths
            .cam_dir
            .join("pids")
            .join(format!(".adopt-{key}.lock")),
    )
    .await?;
    let existing = store
        .list()?
        .into_iter()
        .find(|r| session(r) == session_name);
    let tmux = Tmux::for_record(existing.as_ref(), paths, session_name, "tmux".into())?;
    if !tmux.probe_session().await? {
        return Err(invalid(&format!("tmux session '{session_name}' not found")));
    }
    let hostname = info::hostname()?;
    if existing
        .as_ref()
        .map(|r| !info::same_host(r.text("hostname"), &hostname))
        .unwrap_or(false)
    {
        return Err(invalid("Adoption must run on the agent's owning Node"));
    }
    let id = existing
        .as_ref()
        .and_then(AgentRecord::id)
        .map(str::to_owned)
        .unwrap_or_else(|| uuid::Uuid::new_v4().simple().to_string()[..8].into());
    if !valid_id(&id) {
        return Err(invalid("Invalid agent id"));
    }
    let _operation = file::lock_cancellable(
        &paths
            .cam_dir
            .join("pids")
            .join(format!("{id}.operation.lock")),
    )
    .await?;
    if let Some(observed) = existing
        .as_ref()
        .filter(|r| r.text("status") == Some("dead"))
    {
        // A user may have manually restarted a tool in the retained pane.
        // Clear an old exit receipt only with the same live process evidence
        // used by heal, before the new monitor can consume that stale receipt.
        crate::recovery::reconcile(paths, &store, observed, &tmux).await?;
    }
    let record = if let Some(observed) = &existing {
        store.transaction(|records| {
            let current=records.iter_mut().find(|r|same_launch(r,observed)).ok_or_else(||invalid("Agent changed during adoption"))?;
            current.merge_unix(cam_json::unix_json!({"status":"alive","state":"idle","phase":"started","completed_at":null,"exit_reason":null,"hostname":hostname}).as_object().unwrap());
            if let Some(name)=name.filter(|n|!n.is_empty()) {
                let task = match current.get("task") {
                    None => Some(json!({})),
                    Some(task) if task.is_object() => Some(task.clone()),
                    _ => None,
                };
                if let Some(mut task)=task {task["name"]=json!(name);current.merge_unix(cam_json::unix_json!({"task":task}).as_object().unwrap());}
            }
            Ok(current.clone())
        })?
    } else {
        let mut record = AgentRecord::new(
            json!({"id":id,"task":{"name":name.cloned().unwrap_or_default(),"tool":tool,"prompt":"(adopted)","auto_confirm":true,"auto_exit":false},
            "context_id":"","context_name":null,"context_path":UnixText::from_os(workdir.as_os_str()),"transport_type":"local","status":"alive","state":null,
            "tmux_session":session_name,"tmux_socket":"","tmux_bin":UnixText::from_os(tmux.program.as_os_str()),"pid":null,"hostname":hostname,"started_at":stamp(),
            "completed_at":null,"exit_reason":null,"retry_count":0,"cost_estimate":null,"files_changed":[]}),
        )?;
        // Keep the legacy discovery order, including its synthetic fallback.
        let sid = sessions::claude_discover(paths, &record, Some(&tmux)).await;
        record.merge_unix(
            cam_json::unix_json!({"session_id":sid})
                .as_object()
                .unwrap(),
        );
        store.transaction(|records| {
            if records
                .iter()
                .any(|r| r.id() == Some(&id) || session(r) == session_name)
            {
                return Err(invalid("Session was adopted concurrently"));
            }
            records.push(record.clone());
            Ok(())
        })?;
        record
    };
    let candidates = monitor::identities(paths, &record);
    let recorded = record.session_field("pid").and_then(|value| value.as_u64());
    let monitor_pid = candidates
        .iter()
        .find(|p| Some(p.pid as u64) == recorded)
        .or_else(|| candidates.first())
        .map(|p| p.pid);
    if monitor_pid.is_some() {
        store.transaction(|records| {
            if let Some(current) = records.iter_mut().find(|r| same_launch(r, &record)) {
                current.merge_unix(
                    cam_json::unix_json!({"pid":monitor_pid})
                        .as_object()
                        .unwrap(),
                );
            }
            Ok(())
        })?;
        return Ok(Adopted {
            record,
            existing: existing.is_some(),
            monitor_pid,
            warning: None,
        });
    }
    let warning = match monitor::spawn(paths, &record, executable) {
        Ok(mut child) => {
            for _ in 0..50 {
                if child
                    .try_wait()
                    .map_err(|e| io_error(executable, e))?
                    .is_some()
                {
                    break;
                }
                if store
                    .get(&id)?
                    .and_then(|r| r.get("pid").and_then(|value| value.as_u64()))
                    == child.id().map(|pid| pid as u64)
                {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
            if child
                .try_wait()
                .map_err(|e| io_error(executable, e))?
                .is_some()
            {
                Some("Monitor exited during adoption; run heal to recover".into())
            } else {
                None
            }
        }
        Err(error) => Some(format!("Monitor could not start: {error}")),
    };
    Ok(Adopted {
        record,
        existing: existing.is_some(),
        monitor_pid: None,
        warning,
    })
}

#[derive(Default)]
pub struct Pruned {
    pub removed: usize,
    pub cleaned: usize,
    pub messages: Vec<String>,
}
fn stale_id(name: &str) -> Option<&str> {
    name.strip_prefix("monitor-")
        .and_then(|s| s.strip_suffix(".log").or_else(|| s.strip_suffix(".stderr")))
        .or_else(|| name.strip_suffix(".pid"))
        .filter(|s| !s.is_empty())
}
fn unchanged_file(before: &fs::Metadata, after: &fs::Metadata) -> bool {
    (
        before.dev(),
        before.ino(),
        before.ctime(),
        before.ctime_nsec(),
    ) == (after.dev(), after.ino(), after.ctime(), after.ctime_nsec())
}
pub async fn prune(paths: &CamPaths, orphans: bool, dry: bool) -> Result<Pruned> {
    let mut report = Pruned::default();
    if !orphans {
        return Ok(report);
    }
    let store = AgentStore::new(paths.agents());
    let records = store.list()?;
    let hostname = info::hostname()?;
    let known_ids = records
        .iter()
        .filter_map(AgentRecord::id)
        .map(str::to_owned)
        .collect::<BTreeSet<_>>();
    let known_sessions = records
        .iter()
        .map(session)
        .map(str::to_owned)
        .collect::<BTreeSet<_>>();
    for record in &records {
        if record.text("status") == Some("alive")
            || !info::same_host(record.text("hostname"), &hostname)
        {
            continue;
        }
        let dead = if session(record).is_empty() {
            true
        } else {
            match Tmux::for_record(Some(record), paths, session(record), "tmux".into()) {
                Ok(tmux) => {
                    matches!(tmux.probe_session().await, Ok(false)) && !tmux.server_process_alive()
                }
                Err(_) => false,
            }
        };
        if !dead {
            continue;
        }
        if dry {
            report.messages.push(format!(
                "would remove orphan record {} (tmux dead)",
                record.id().unwrap()
            ));
            report.removed += 1;
        } else {
            match launch::remove_orphan(paths, record).await {
                Ok(removed) => {
                    report.removed += 1;
                    report.messages.extend(removed.warnings);
                    report
                        .messages
                        .push(format!("Removed agent {}", removed.id));
                }
                Err(error) => report
                    .messages
                    .push(format!("Retained {}: {error}", record.id().unwrap())),
            }
        }
    }
    for base in [paths.cam_dir.join("logs"), paths.cam_dir.join("pids")] {
        let Ok(entries)=fs::read_dir(&base) else {continue;};
        let mut entries = entries.flatten().collect::<Vec<_>>();
        entries.sort_by_key(|e| e.file_name());
        for entry in entries {
            let name = entry.file_name();
            let Some(id)=name.to_str().and_then(stale_id).filter(|id|!known_ids.contains(*id)) else {continue;};
            let path = entry.path();
            let Ok(before)=fs::symlink_metadata(&path) else {continue;};
            if before.is_dir() || before.uid() != unsafe { libc::getuid() } {
                continue;
            }
            if dry {
                report
                    .messages
                    .push(format!("would remove stale {}", path.display()));
                report.cleaned += 1;
                continue;
            }
            let removed = store.transaction(|current| {
                if current.iter().any(|r| r.id() == Some(id)) {
                    return Ok(false);
                }
                let Ok(after)=fs::symlink_metadata(&path) else {return Ok(false);};
                if !unchanged_file(&before, &after) {
                    return Ok(false);
                }
                Ok(fs::remove_file(&path).is_ok())
            })?;
            report.cleaned += usize::from(removed);
        }
    }
    // Source sweeps its primary socket directory only. Never kill an unknown
    // server; live/ambiguous connections and other users' files are retained.
    if let Some(base) = paths.socket_dirs.first() {
        if let Ok(entries) = fs::read_dir(base) {
            let mut entries = entries.flatten().collect::<Vec<_>>();
            entries.sort_by_key(|e| e.file_name());
            for entry in entries {
                let name = entry.file_name();
                let Some(session)=name.to_str().and_then(|s|s.strip_suffix(".sock")).filter(|s|!known_sessions.contains(*s)) else {continue;};
                let path = entry.path();
                let Ok(before)=fs::symlink_metadata(&path) else {continue;};
                if before.uid() != unsafe { libc::getuid() }
                    || before.is_dir()
                    || before.file_type().is_symlink()
                {
                    continue;
                }
                let tmux = Tmux {
                    program: "tmux".into(),
                    socket: Some(path.clone()),
                    session: session.into(),
                };
                if tmux.server_process_alive() {
                    continue;
                }
                // A successful connection means a listener owns this path.
                let no_listener = match tokio::time::timeout(
                    Duration::from_secs(1),
                    tokio::net::UnixStream::connect(&path),
                )
                .await
                {
                    Ok(Err(error)) => error.kind() == std::io::ErrorKind::ConnectionRefused,
                    _ => false,
                };
                if !no_listener {
                    continue;
                }
                if dry {
                    report
                        .messages
                        .push(format!("would remove stale socket {}", path.display()));
                    report.cleaned += 1;
                    continue;
                }
                // Launches publish their record before binding a socket.
                let _lock = file::lock_cancellable(&file::sibling(store.path(), ".lock")).await?;
                if store.list()?.iter().any(|r| self::session(r) == session) {
                    continue;
                }
                if before.is_file() {
                    if fs::symlink_metadata(&path)
                        .map(|after| unchanged_file(&before, &after))
                        .unwrap_or(false)
                        && fs::remove_file(&path).is_ok()
                    {
                        report.cleaned += 1;
                    }
                } else if crate::terminal::unlink_stale_socket(&path)
                    .await
                    .unwrap_or(false)
                {
                    report.cleaned += 1;
                }
            }
        }
    }
    Ok(report)
}
