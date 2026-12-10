//! One generation-guarded transition for stop, kill and graceful exit.
use super::*;
use crate::{
    monitor::ToolEvidence,
    process_identity::{Identity, Process},
};

#[derive(Clone, Copy, PartialEq, Eq)]
enum Action {
    Stop,
    Kill,
    Exit,
}
impl Action {
    fn name(self) -> &'static str {
        match self {
            Self::Stop => "stop",
            Self::Kill => "kill",
            Self::Exit => "exit",
        }
    }
}
pub struct Exited {
    pub record: AgentRecord,
    pub clean: bool,
    pub stopped_preparation: bool,
}
pub async fn terminate(paths: &CamPaths, reference: &str, kill: bool) -> Result<AgentRecord> {
    Ok(change(
        paths,
        reference,
        if kill { Action::Kill } else { Action::Stop },
    )
    .await?
    .record)
}
/// Reboot replaces tmux and the tool session, retaining the same agent's
/// isolated home like Python cleanup_home=False. Tool sessions are not resumed.
pub async fn stop_for_reboot(paths: &CamPaths, reference: &str) -> Result<AgentRecord> {
    let (record, _lock) = select(paths, reference).await?;
    Ok(transition_with_cleanup(paths, &record, Action::Kill, false)
        .await?
        .record)
}
pub async fn graceful_exit(paths: &CamPaths, reference: &str) -> Result<Exited> {
    change(paths, reference, Action::Exit).await
}
fn child_identity(paths: &CamPaths, record: &AgentRecord) -> Option<Identity> {
    let runtime = record.get("runtime")?;
    let worker: Identity = runtime["worker_identity"].clone().into_typed().ok()?;
    let process = Process::read(worker.pid)?;
    if process.identity != worker || !process.is_daemon("_launch_worker", record.id()?) {
        return None;
    }
    use std::os::unix::ffi::OsStrExt;
    let environment = fs::read(format!("/proc/{}/environ", worker.pid)).ok()?;
    if !environment
        .split(|b| *b == 0)
        .any(|e| e.strip_prefix(b"HOME=") == Some(paths.home.as_os_str().as_bytes()))
    {
        return None;
    }
    let child: Identity = runtime["tool_identity"].clone().into_typed().ok()?;
    let process = Process::read(child.pid)?;
    (process.identity == child && process.parent == worker.pid).then_some(child)
}
async fn gone(tmux: &Tmux, tool: &str, child: Option<&Identity>) -> bool {
    if let Some(child) = child {
        return child.exited();
    }
    match monitor::tool_evidence(tmux, tool).await {
        ToolEvidence::Empty { identity, .. } => identity.alive(),
        _ => false,
    }
}
async fn graceful(paths: &CamPaths, record: &AgentRecord, tmux: &Tmux) -> Result<bool> {
    let tool = record
        .task_field("requested_tool")
        .or_else(|| record.task_field("tool"))
        .and_then(|value| value.as_str())
        .unwrap_or("claude");
    let child = match child_identity(paths, record) {
        Some(child) => Some(child),
        None => match monitor::tool_evidence(tmux, tool).await {
            ToolEvidence::Live { identity, .. } => Some(identity),
            ToolEvidence::Empty { .. } => return Ok(true),
            ToolEvidence::Unknown => None,
        },
    };
    let adapter = Adapter::load(tool, &paths.cam_dir.join("configs"), false)?;
    for _ in 0..3 {
        if gone(tmux, tool, child.as_ref()).await {
            return Ok(true);
        }
        process::check_cancelled()?;
        tmux.key("Escape").await?;
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    tmux.key("C-c").await?;
    tokio::time::sleep(Duration::from_secs(2)).await;
    if gone(tmux, tool, child.as_ref()).await {
        return Ok(true);
    }
    let output = tmux.capture(128, false).await?;
    let ready = if let Some(adapter) = &adapter {
        crate::detection::ready(
            &output,
            adapter,
            None,
            tmux.cursor_flag().await.unwrap_or(None),
        )
    } else {
        false
    };
    if !ready && !output.lines().rev().take(5).any(|line| line.contains('❯')) {
        tokio::time::sleep(Duration::from_secs(3)).await;
        if gone(tmux, tool, child.as_ref()).await {
            return Ok(true);
        }
    }
    process::check_cancelled()?;
    let command = adapter
        .as_ref()
        .and_then(|adapter| adapter.data["monitor"]["exit_command"].as_str())
        .unwrap_or("/exit");
    tmux.send(command, true).await?;
    for _ in 0..20 {
        tokio::time::sleep(Duration::from_millis(500)).await;
        process::check_cancelled()?;
        if gone(tmux, tool, child.as_ref()).await {
            return Ok(true);
        }
    }
    // Unknown or unresponsive processes are scoped to the explicitly selected
    // pane. Never authorize a host-wide kill from a stored PID hint.
    tmux.stop_pane(&runtime::login_shell(&Runtime::inherited()))
        .await?;
    Ok(false)
}

async fn select(paths: &CamPaths, reference: &str) -> Result<(AgentRecord, fs::File)> {
    let store = AgentStore::new(paths.agents());
    let observed = store
        .get(reference)?
        .ok_or_else(|| invalid("Agent not found"))?;
    let id = observed.id().unwrap();
    if id.contains('\0') || Path::new(id).file_name().and_then(|name| name.to_str()) != Some(id) {
        return Err(invalid("Invalid lifecycle agent id"));
    }
    let _lock = file::lock_cancellable(
        &paths
            .cam_dir
            .join("pids")
            .join(format!("{id}.operation.lock")),
    )
    .await?;
    let record = store
        .get(id)?
        .filter(|record| crate::management::same_launch(record, &observed))
        .ok_or_else(|| invalid("Agent launch changed"))?;
    if !info::same_host(record.text("hostname"), &info::hostname()?) {
        return Err(invalid(
            "Lifecycle operation must run on the agent's owning Node",
        ));
    }
    Ok((record, _lock))
}
async fn change(paths: &CamPaths, reference: &str, requested: Action) -> Result<Exited> {
    let (record, _lock) = select(paths, reference).await?;
    transition(paths, &record, requested).await
}
async fn transition(paths: &CamPaths, record: &AgentRecord, requested: Action) -> Result<Exited> {
    transition_with_cleanup(paths, record, requested, true).await
}
async fn transition_with_cleanup(
    paths: &CamPaths,
    record: &AgentRecord,
    requested: Action,
    cleanup_home: bool,
) -> Result<Exited> {
    let store = AgentStore::new(paths.agents());
    let id = record.id().unwrap();
    let preparing = record
        .get("runtime")
        .and_then(|runtime| runtime.get("preparing"))
        .map(crate::record::unix_truthy)
        .unwrap_or(false);
    let action = if requested == Action::Exit && preparing {
        Action::Stop
    } else {
        requested
    };
    let generation = record.text("launch_id");
    let launch = generation.unwrap_or("");
    let session = record
        .session_field("tmux_session")
        .and_then(|value| value.as_str())
        .unwrap_or("");
    let tmux = if session.is_empty() {
        None
    } else {
        Some(Tmux::for_record(
            Some(&record),
            paths,
            session,
            "tmux".into(),
        )?)
    };
    let exists = if let Some(tmux) = &tmux {
        tmux.probe_session().await?
    } else {
        false
    };
    if action == Action::Exit && !exists {
        return Err(invalid("tmux session not found for agent"));
    }
    let token = uuid::Uuid::new_v4().to_string();
    let intent = crate::operation::intent(&record, &token, action.name())?;
    store.transaction(|records| {
        let current = records
            .iter_mut()
            .find(|r| crate::management::same_launch(r, record))
            .ok_or_else(|| invalid("Agent launch changed"))?;
        let mut runtime = current
            .get("runtime")
            .cloned()
            .unwrap_or_else(|| (json!({})).into());
        runtime["operation"] = (intent).into();
        current.merge_unix(
            cam_json::unix_json!({"runtime":runtime})
                .as_object()
                .unwrap(),
        );
        Ok(())
    })?;
    let result = match action {
        Action::Kill => {
            if let Some(tmux) = &tmux {
                tmux.kill().await.map(|_| false)
            } else {
                Ok(false)
            }
        }
        Action::Stop if !exists => Ok(false),
        Action::Stop => tmux
            .as_ref()
            .unwrap()
            .stop_pane(&runtime::login_shell(&Runtime::inherited()))
            .await
            .map(|_| false),
        Action::Exit => graceful(paths, &record, tmux.as_ref().unwrap()).await,
    };
    let clean = result.as_ref().copied().unwrap_or(false);
    let updated = store.transaction(|records| {
        let current = records
            .iter_mut()
            .find(|r| crate::management::same_launch(r, record))
            .ok_or_else(|| invalid("Agent launch changed during lifecycle operation"))?;
        let mut runtime = current.get("runtime").cloned().unwrap_or_else(|| (json!({})).into());
        if runtime["operation"]["token"] != token {
            return Err(invalid("Agent operation was superseded"));
        }
        runtime.as_object_mut().unwrap().remove(b"operation".as_slice());
        if result.is_ok() {
            runtime["preparing"] = (json!(false)).into();
            runtime["worker_pid"] = (Value::Null).into();
            runtime["tool_identity"] = (Value::Null).into();
            if let Some(mut api) = current.get("api").cloned().filter(|value| value.is_object()) {
                api["revoked_generation"] = (json!(generation)).into();
                current.merge_unix(cam_json::unix_json!({"api":api}).as_object().unwrap());
            }
            let reason = match action {
                Action::Kill => "Killed by user",
                Action::Stop => "Stopped by user",
                Action::Exit if clean => "Exited cleanly",
                Action::Exit => "Exited (process killed)",
            };
            current.merge_unix(
                cam_json::unix_json!({"status":"dead","state":if action==Action::Kill {"killed"}else{"stopped"},
                "pid":null,"runtime":runtime,"exit_reason":reason,"completed_at":now()})
                .as_object()
                .unwrap(),
            );
        } else {
            current.merge_unix(cam_json::unix_json!({"runtime":runtime}).as_object().unwrap());
        }
        Ok(current.clone())
    })?;
    result?;
    crate::api::process::stop_owned(paths, &updated).await?;
    if action == Action::Kill && cleanup_home {
        if let Some(home) = updated.get("runtime").and_then(|r| {
            r["storage"]
                .get("overlay")
                .filter(|v| v.is_object())
                .or_else(|| r.get("home").filter(|v| v.is_object()))
        }) {
            // Python treats overlay deletion as best-effort. On NFS, an
            // exiting tool can leave open files after tmux has been killed.
            // Cleanup failure must not abort monitor/request finalization or
            // turn a successful kill into a failed lifecycle operation.
            if let Err(error) = runtime_home::remove(home, id) {
                eprintln!("Warning: runtime home cleanup deferred: {error}");
            }
        }
    }
    monitor::stop(paths, &record).await?;
    clear_request(paths, id, launch);
    Ok(Exited {
        record: updated,
        clean,
        stopped_preparation: requested == Action::Exit && preparing,
    })
}

pub struct Removed {
    pub id: String,
    pub archive: Option<crate::archive::Created>,
    pub prompt_removed: Option<PathBuf>,
    pub warnings: Vec<String>,
}
pub async fn remove(paths: &CamPaths, reference: &str, archive_before: bool) -> Result<Removed> {
    let (observed, _operation) = select(paths, reference).await?;
    remove_selected(paths, &observed, archive_before).await
}
pub(crate) async fn remove_orphan(paths: &CamPaths, expected: &AgentRecord) -> Result<Removed> {
    let (observed, _operation) = select(paths, expected.id().unwrap()).await?;
    if !crate::management::same_launch(&observed, expected)
        || observed.text("status") == Some("alive")
    {
        return Err(invalid("Agent changed during orphan cleanup"));
    }
    let session = observed
        .session_field("tmux_session")
        .and_then(|value| value.as_str())
        .unwrap_or("");
    if !session.is_empty() {
        let tmux = Tmux::for_record(Some(&observed), paths, session, "tmux".into())?;
        if tmux.probe_session().await? || tmux.server_process_alive() {
            return Err(invalid("tmux appeared during orphan cleanup"));
        }
    }
    remove_selected(paths, &observed, false).await
}
async fn remove_selected(
    paths: &CamPaths,
    observed: &AgentRecord,
    archive_before: bool,
) -> Result<Removed> {
    let mut removed = Removed {
        id: observed.id().unwrap().into(),
        archive: None,
        prompt_removed: None,
        warnings: Vec::new(),
    };
    if archive_before {
        match crate::archive::snapshot(
            paths,
            &observed,
            &crate::archive::Options::default(),
            chrono::Utc::now(),
        )
        .await
        {
            Ok(created) => removed.archive = Some(created),
            Err(error) => removed.warnings.push(format!(
                "Archive step failed: {error}; proceeding with rm anyway."
            )),
        }
    }
    let stopped = match transition(paths, &observed, Action::Kill).await {
        Ok(stopped) => stopped,
        Err(error) => {
            let message = if let Some(created) = &removed.archive {
                format!("{error}; archive saved at {}", created.path.display())
            } else {
                error.to_string()
            };
            return Err(invalid(&message));
        }
    };
    if let Some(path) = stopped
        .record
        .task_field("system_prompt_file")
        .and_then(|value| value.as_str())
        .filter(|s| !s.is_empty())
    {
        match crate::system_prompt::strip(Path::new(path), &removed.id).await {
            Ok(true) => removed.prompt_removed = Some(path.into()),
            Err(error) => removed
                .warnings
                .push(format!("Failed to strip system prompt block: {error}")),
            _ => (),
        }
    }
    let session = stopped
        .record
        .session_field("tmux_session")
        .and_then(|value| value.as_str())
        .unwrap_or("");
    if let Ok(tmux) = Tmux::for_record(Some(&stopped.record), paths, session, "tmux".into()) {
        if let Some(socket) = tmux.socket {
            match crate::terminal::unlink_stale_socket(&socket).await {
                Ok(false) if socket.exists() => removed.warnings.push(format!(
                    "Socket retained: {} may still have a server bound",
                    socket.display()
                )),
                Err(error) => removed
                    .warnings
                    .push(format!("Socket cleanup failed: {error}")),
                _ => (),
            }
        }
    }
    AgentStore::new(paths.agents()).transaction(|records| {
        let index = records
            .iter()
            .position(|record| {
                record.id() == Some(&removed.id)
                    && crate::management::same_launch(record, &observed)
                    && record.text("status") == Some("dead")
            })
            .ok_or_else(|| invalid("Agent changed during removal; record retained"))?;
        records.remove(index);
        Ok(())
    })?;
    Ok(removed)
}
