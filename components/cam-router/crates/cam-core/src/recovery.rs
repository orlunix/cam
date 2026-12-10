//! Local process evidence and restartable monitors. Unknown process/transport
//! observations preserve the record; a shell alone cannot revive a dead agent.
use crate::{
    adapter::Adapter,
    detection,
    events::EventStore,
    file, info,
    monitor::{self, ToolEvidence},
    paths::CamPaths,
    process_identity::{self, Process},
    record::AgentRecord,
    store::AgentStore,
    terminal::Tmux,
    Result,
};
use serde::Serialize;
use serde_json::json;
use std::{fs, path::Path, time::Duration};

#[derive(Default, Debug, Serialize)]
pub struct Report {
    pub repaired: Vec<String>,
    pub restarted: Vec<String>,
    pub healthy: Vec<String>,
    pub skipped: Vec<String>,
    pub duplicates_removed: usize,
    pub legacy_pending: usize,
}
fn stamp() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
}
fn unchanged(current: &AgentRecord, observed: &AgentRecord) -> bool {
    [
        "launch_id",
        "status",
        "state",
        "phase",
        "completed_at",
        "exit_reason",
        "tmux_session",
        "started_at",
    ]
    .iter()
    .all(|key| current.get(key) == observed.get(key))
        && !current
            .get("runtime")
            .map(|v| v["operation"].is_object())
            .unwrap_or(false)
}
fn tool(record: &AgentRecord) -> &str {
    record
        .task_field("requested_tool")
        .or_else(|| record.task_field("tool"))
        .and_then(|value| value.as_str())
        .unwrap_or("")
}

/// Revalidate both the launch snapshot and PID birth inside the transaction.
pub(crate) async fn reconcile(
    paths: &CamPaths,
    store: &AgentStore,
    observed: &AgentRecord,
    tmux: &Tmux,
) -> Result<bool> {
    if observed.text("phase") == Some("initializing") {
        return Ok(false);
    }
    let evidence = monitor::tool_evidence(tmux, tool(observed)).await;
    let (identity, empty, verified_tool) = match &evidence {
        ToolEvidence::Live { identity, tool } => (identity, false, tool.as_str()),
        ToolEvidence::Empty { identity, shell } if observed.text("status") != Some("dead") => {
            (identity, true, shell.as_str())
        }
        _ => return Ok(false),
    };
    let mut state = if empty { "failed" } else { "running" };
    if !empty && ["claude", "codex", "cursor", "pi"].contains(&verified_tool) {
        let adapter = Adapter::load(verified_tool, &paths.cam_dir.join("configs"), false)?.unwrap();
        let output = tmux.capture(128, false).await?;
        let rows = output.lines().collect::<Vec<_>>();
        let tail = rows[rows.len().saturating_sub(5)..].join("\n");
        if !adapter
            .busy
            .as_ref()
            .map(|p| p.matches(&tail))
            .unwrap_or(false)
            && detection::ready(
                &output,
                &adapter,
                None,
                tmux.cursor_flag().await.unwrap_or(None),
            )
        {
            state = "idle";
        }
    }
    if !empty
        && observed.text("status") == Some("alive")
        && observed.text("state") == Some(state)
        && observed.text("phase") == Some("started")
        && observed
            .get("completed_at")
            .map(|value| value.is_null())
            .unwrap_or(true)
        && observed
            .get("exit_reason")
            .map(|value| value.is_null())
            .unwrap_or(true)
    {
        return Ok(false);
    }
    store.transaction(|records| {
        let current=match records.iter_mut().find(|r| r.id()==observed.id() && unchanged(r,observed)) {Some(r)=>r,None=>return Ok(false)};
        let process=match Process::read(identity.pid) {Some(p) if p.identity==*identity && p.is_tool(verified_tool)=>p,_=>return Ok(false)};
        if empty && !process.children().map(|v| v.is_empty()).unwrap_or(false) {return Ok(false);}
        let mut runtime=current.get("runtime").cloned().unwrap_or_else(|| (json!({})).into());runtime["preparing"]=(json!(false)).into();
        if current.text("status")==Some("dead") {
            if let Some(path)=crate::launch::recorded_exit_receipt(paths,current) {
                match fs::remove_file(path) {Ok(())=>(),Err(error) if error.kind()==std::io::ErrorKind::NotFound=>(),Err(_)=>return Ok(false)}
            } else if let Some(custom)=runtime.get_mut("custom_launch").and_then(|value| value.as_object_mut()) {
                custom.remove(b"exit_status_path".as_slice());
            }
        }
        current.merge_unix(cam_json::unix_json!({"status":if empty {"dead"} else {"alive"},"state":state,"phase":if empty {None} else {Some("started")},"completed_at":if empty {Some(stamp())} else {None},"exit_reason":if empty {Some("No tool process remains in pane 0 (heal)")} else {None},"monitor_error":null,"runtime":runtime}).as_object().unwrap());
        Ok(true)
    })
}

/// Repair local records from verified process evidence, retaining legacy data.
pub async fn heal(paths: &CamPaths, executable: &Path, restart: bool) -> Result<Report> {
    let store = AgentStore::new(paths.agents());
    let hostname = info::hostname()?;
    let mut report = Report::default();
    let events = EventStore::new(paths.events());
    for observed in store.list()? {
        let id = observed.id().unwrap().to_owned();
        if !crate::management::valid_id(&id) {
            report.skipped.push(id);
            continue;
        }
        if !info::same_host(observed.text("hostname"), &hostname) {
            report.skipped.push(id);
            continue;
        }
        let _operation = file::lock_cancellable(
            &paths
                .cam_dir
                .join("pids")
                .join(format!("{id}.operation.lock")),
        )
        .await?;
        let current = match store
            .get(&id)?
            .filter(|r| r.text("launch_id") == observed.text("launch_id"))
        {
            Some(record) => record,
            None => {
                report.skipped.push(id);
                continue;
            }
        };
        let session = match current
            .session_field("tmux_session")
            .and_then(|value| value.as_str())
            .filter(|s| !s.is_empty())
        {
            Some(session) => session,
            None => {
                report.skipped.push(id);
                continue;
            }
        };
        let tmux = Tmux::for_record(Some(&current), paths, session, "tmux".into())?;
        if reconcile(paths, &store, &current, &tmux).await? {
            report.repaired.push(id.clone());
            events.append(&id, "state_repaired", json!({"source":"local_process"}))?;
        }
        let record = match store
            .get(&id)?
            .filter(|r| r.text("launch_id") == current.text("launch_id"))
        {
            Some(record) => record,
            None => continue,
        };
        if record.text("status") != Some("alive") {
            if record
                .get("api")
                .map(|value| value.is_object())
                .unwrap_or(false)
            {
                let generation = record.text("launch_id").unwrap_or("");
                let worker = record
                    .get("runtime")
                    .and_then(|r| r.get("worker_identity"))
                    .and_then(|v| v.clone().into_typed::<process_identity::Identity>().ok());
                let no_worker = worker.map(|p| !p.alive()).unwrap_or(true);
                let empty = no_worker
                    && matches!(
                        monitor::tool_evidence(&tmux, tool(&record)).await,
                        ToolEvidence::Empty { .. }
                    );
                if crate::api::process::revoked(&record, generation) || empty {
                    crate::api::process::revoke(&store, &record)?;
                    crate::api::process::stop_owned(paths, &record).await?;
                }
            }
            continue;
        }
        let runtime = record
            .get("runtime")
            .cloned()
            .unwrap_or_else(|| (json!({})).into());
        if crate::launch::control::manual_waiting(paths, &record) {
            report.skipped.push(id);
            continue;
        }
        if runtime["preparing"] == true {
            let worker = runtime["worker_pid"]
                .as_u64()
                .and_then(|pid| u32::try_from(pid).ok())
                .and_then(|pid| process_identity::verified_daemon(pid, "_launch_worker", &id));
            let live = worker
                .map(|identity| {
                    runtime
                        .get("worker_identity")
                        .map(|v| *v == json!(identity))
                        .unwrap_or(true)
                })
                .unwrap_or(false);
            let age = record
                .text("started_at")
                .and_then(|s| chrono::DateTime::parse_from_rfc3339(s).ok())
                .map(|t| (chrono::Utc::now() - t.with_timezone(&chrono::Utc)).num_seconds())
                .unwrap_or(31);
            if live || age < 30 {
                report.skipped.push(id);
                continue;
            }
            mark_failed(
                &store,
                &record,
                "Launch worker disappeared before tool startup",
            )?;
            crate::api::process::revoke(&store, &record)?;
            crate::api::process::stop_owned(paths, &record).await?;
            report.repaired.push(id);
            continue;
        }
        let mut exists = tmux.exists().await;
        if !exists {
            tokio::time::sleep(Duration::from_millis(500)).await;
            exists = tmux.exists().await;
        }
        if !exists {
            if record.text("transport_type").unwrap_or("local") != "local"
                || tmux.server_process_alive()
            {
                report.skipped.push(id);
                continue;
            }
            mark_failed(&store, &record, "Tmux session disappeared (heal)")?;
            crate::api::process::revoke(&store, &record)?;
            crate::api::process::stop_owned(paths, &record).await?;
            report.repaired.push(id);
            continue;
        }
        let candidates = monitor::identities(paths, &record);
        let pidfile = fs::read_to_string(paths.cam_dir.join("pids").join(format!("{id}.pid")))
            .ok()
            .and_then(|s| s.trim().parse::<u32>().ok());
        let recorded = record
            .get("pid")
            .and_then(|value| value.as_u64())
            .and_then(|p| u32::try_from(p).ok());
        let kept = if restart {
            None
        } else {
            candidates
                .iter()
                .find(|p| Some(p.pid) == recorded)
                .or_else(|| candidates.iter().find(|p| Some(p.pid) == pidfile))
                .or_else(|| candidates.first())
                .cloned()
        };
        for identity in &candidates {
            if Some(identity) != kept.as_ref() {
                identity.terminate(Duration::from_secs(3)).await?;
                report.duplicates_removed += usize::from(!restart);
            }
        }
        if let Some(identity) = kept {
            store.transaction(|records| {
                if let Some(current) = records.iter_mut().find(|r| {
                    r.id() == Some(&id)
                        && r.text("launch_id") == record.text("launch_id")
                        && r.text("status") == Some("alive")
                }) {
                    let mut runtime = current.get("runtime").cloned().unwrap_or_else(|| (json!({})).into());
                    runtime["monitor_identity"] = (json!(identity)).into();
                    current.merge_unix(
                        cam_json::unix_json!({"pid":identity.pid,"runtime":runtime,"monitor_error":null})
                            .as_object()
                            .unwrap(),
                    );
                }
                Ok(())
            })?;
            report.healthy.push(id);
        } else {
            let mut child = monitor::spawn(paths, &record, executable)?;
            // Give the child a chance to publish its identity while this
            // per-agent lock prevents concurrent heal/reboot launches.
            for _ in 0..50 {
                if child
                    .try_wait()
                    .map_err(|e| crate::io_error(executable, e))?
                    .is_some()
                {
                    break;
                }
                if store
                    .get(&id)?
                    .and_then(|r| r.get("pid").and_then(|value| value.as_u64()))
                    .map(|pid| Some(pid as u32) == child.id())
                    .unwrap_or(false)
                {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
            report.restarted.push(id);
        }
    }
    Ok(report)
}
fn mark_failed(store: &AgentStore, observed: &AgentRecord, reason: &str) -> Result<()> {
    store.transaction(|records| {if let Some(record)=records.iter_mut().find(|r| r.id()==observed.id() && unchanged(r,observed)) {let mut runtime=record.get("runtime").cloned().unwrap_or_else(|| (json!({})).into());runtime["preparing"]=(json!(false)).into();record.merge_unix(cam_json::unix_json!({"status":"dead","state":"failed","completed_at":stamp(),"exit_reason":reason,"runtime":runtime}).as_object().unwrap());}Ok(())})
}
