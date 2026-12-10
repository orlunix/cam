use super::model::{self, Action, Feedback, Model};
use crate::{
    adapter::Adapter,
    detection,
    events::EventStore,
    file, info, io_error,
    paths::CamPaths,
    process,
    process_identity::{self, Identity, Process},
    record::AgentRecord,
    store::AgentStore,
    terminal::Tmux,
    Error, Result,
};
use fs2::FileExt;
use serde_json::json;
use std::{
    collections::BTreeSet, fs, os::unix::fs::OpenOptionsExt, path::Path, process::Stdio,
    time::Duration,
};
fn invalid(s: &str) -> Error {
    Error::InvalidInput(s.into())
}
fn now() -> f64 {
    chrono::Utc::now().timestamp_millis() as f64 / 1000.0
}
fn stamp() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
}
fn valid_id(id: &str) -> bool {
    crate::management::valid_id(id)
}
fn same(record: &AgentRecord, generation: Option<&str>) -> bool {
    record.text("launch_id") == generation && record.text("status") == Some("alive")
}
pub fn guarded_update(
    store: &AgentStore,
    id: &str,
    generation: Option<&str>,
    fields: &impl serde::Serialize,
) -> Result<bool> {
    let fields = cam_json::UnixValue::from_serialize(fields)
        .map_err(|_| invalid("Monitor update must be JSON"))?;
    store.transaction(|records| {
        let record = match records
            .iter_mut()
            .find(|r| r.id() == Some(id) && same(r, generation))
        {
            Some(r) => r,
            None => return Ok(false),
        };
        record.merge_unix(
            fields
                .as_object()
                .ok_or_else(|| invalid("Monitor update must be an object"))?,
        );
        Ok(true)
    })
}
#[derive(Clone, Debug)]
pub enum ToolEvidence {
    Live { tool: String, identity: Identity },
    Empty { shell: String, identity: Identity },
    Unknown,
}
pub async fn tool_evidence(tmux: &Tmux, tool: &str) -> ToolEvidence {
    let pid = match tmux.pane_process().await {
        Ok(Some(pid)) => pid,
        _ => return ToolEvidence::Unknown,
    };
    let mut pending = vec![pid];
    let mut seen = BTreeSet::new();
    while let Some(child) = pending.pop() {
        if seen.len() >= 128 || !seen.insert(child) {
            continue;
        }
        if let Some(process) = Process::read(child) {
            if process.is_tool(tool) {
                return ToolEvidence::Live {
                    tool: tool.into(),
                    identity: process.identity,
                };
            }
            if let Some(children) = process.children() {
                pending.extend(children);
            }
        }
    }
    if let Some(root) = Process::read(pid) {
        for shell in ["sh", "bash", "csh", "tcsh", "zsh", "fish", "dash", "ksh"] {
            if root.is_tool(shell)
                && root
                    .children()
                    .map(|children| children.is_empty())
                    .unwrap_or(false)
            {
                return ToolEvidence::Empty {
                    shell: shell.into(),
                    identity: root.identity,
                };
            }
        }
    }
    ToolEvidence::Unknown
}
pub fn spawn(
    paths: &CamPaths,
    record: &AgentRecord,
    executable: &Path,
) -> Result<tokio::process::Child> {
    let id = record.id().ok_or_else(|| invalid("Agent id missing"))?;
    if !valid_id(id) {
        return Err(invalid("Invalid agent id"));
    }
    let log = paths
        .cam_dir
        .join("logs")
        .join(format!("monitor-{id}.stderr"));
    file::ensure_parent(&log)?;
    let stderr = fs::OpenOptions::new()
        .append(true)
        .create(true)
        .mode(0o600)
        .open(&log)
        .map_err(|e| io_error(&log, e))?;
    let mut command = tokio::process::Command::new(executable);
    command
        .args(["_monitor", id, record.text("launch_id").unwrap_or("")])
        .env("HOME", &paths.home)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(stderr);
    unsafe {
        command.pre_exec(|| {
            if libc::setsid() < 0 {
                Err(std::io::Error::last_os_error())
            } else {
                Ok(())
            }
        });
    }
    command.spawn().map_err(|e| io_error(executable, e))
}

/// A PID in agents.json or a pidfile is only a hint. Require a same-user
/// monitor command for this agent, the owning HOME, and (for native monitors)
/// the launch generation before sending any signal.
pub fn identities(paths: &CamPaths, record: &AgentRecord) -> Vec<Identity> {
    let id = match record.id() {
        Some(id) => id,
        None => return Vec::new(),
    };
    process_identity::daemons("_monitor", id)
        .into_iter()
        .filter(|identity| {
            let process = match Process::read(identity.pid) {
                Some(process) if process.identity == *identity => process,
                _ => return false,
            };
            let index = match process.argv.iter().position(|arg| arg == "_monitor") {
                Some(index) => index,
                None => return false,
            };
            if let Some(generation) = process.argv.get(index + 2) {
                if Some(generation.as_str()).filter(|s| !s.is_empty()) != record.text("launch_id") {
                    return false;
                }
            }
            let env = match fs::read(format!("/proc/{}/environ", identity.pid)) {
                Ok(env) => env,
                Err(_) => return false,
            };
            use std::os::unix::ffi::OsStrExt;
            env.split(|b| *b == 0).any(|entry| {
                entry.strip_prefix(b"HOME=") == Some(paths.home.as_os_str().as_bytes())
            })
        })
        .collect()
}
pub async fn stop(paths: &CamPaths, record: &AgentRecord) -> Result<()> {
    for identity in identities(paths, record) {
        identity.terminate(Duration::from_secs(3)).await?;
    }
    Ok(())
}

pub async fn run(paths: &CamPaths, id: &str, expected: Option<Option<String>>) -> Result<()> {
    if !valid_id(id) {
        return Err(invalid("Invalid agent id"));
    }
    let store = AgentStore::new(paths.agents());
    let initial = store.get(id)?.ok_or_else(|| invalid("Agent not found"))?;
    let generation = initial.text("launch_id").map(str::to_owned);
    if initial.text("status") != Some("alive") || expected.map(|e| e != generation).unwrap_or(false)
    {
        return Ok(());
    }
    if !info::same_host(initial.text("hostname"), &info::hostname()?) {
        return Err(invalid("Monitor must run on the owning node"));
    }
    let lock_path = paths
        .cam_dir
        .join("pids")
        .join(format!("{id}.monitor.lock"));
    file::ensure_parent(&lock_path)?;
    let lock = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(0o600)
        .open(&lock_path)
        .map_err(|e| io_error(&lock_path, e))?;
    match lock.try_lock_exclusive() {
        Ok(()) => (),
        Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => return Ok(()),
        Err(e) => return Err(io_error(&lock_path, e)),
    }
    let identity = process_identity::current()?;
    if identities(paths, &initial)
        .iter()
        .any(|p| p.pid != identity.pid)
    {
        return Ok(());
    }
    if !store.transaction(|records| {
        if let Some(record) = records
            .iter_mut()
            .find(|r| r.id() == Some(id) && same(r, generation.as_deref()))
        {
            let mut runtime = record
                .get("runtime")
                .cloned()
                .unwrap_or_else(|| (json!({})).into());
            runtime["monitor_identity"] = (json!(identity)).into();
            record.merge_unix(
                cam_json::unix_json!({"pid":identity.pid,"runtime":runtime,"monitor_error":null})
                    .as_object()
                    .unwrap(),
            );
            Ok(true)
        } else {
            Ok(false)
        }
    })? {
        return Ok(());
    }
    let pid_path = paths.cam_dir.join("pids").join(format!("{id}.pid"));
    file::atomic_write(&pid_path, identity.pid.to_string().as_bytes())?;
    let events = EventStore::new(paths.events());
    events.append(id, "monitor_start", json!({}))?;
    let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        .map_err(|e| io_error(&pid_path, e))?;
    let mut hup = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::hangup())
        .map_err(|e| io_error(&pid_path, e))?;
    let (sender, receiver) = tokio::sync::watch::channel(false);
    let signal_task = tokio::spawn(async move {
        tokio::select! {_=term.recv()=>{},_=hup.recv()=>{}};
        let _ = sender.send(true);
    });
    let result = process::with_cancellation(receiver, async {
        for attempt in 0..=5 {
            let result = monitor_loop(paths, &store, &events, id, generation.as_deref()).await;
            if process::check_cancelled().is_err() {
                return Ok(());
            }
            match result {
                Ok(()) => return Ok(()),
                Err(error) if attempt == 5 => {
                    guarded_update(
                        &store,
                        id,
                        generation.as_deref(),
                        &json!({"monitor_error":"Monitor exhausted restart attempts","pid":null}),
                    )?;
                    return Err(error);
                }
                Err(_) => {
                    events.append(id, "monitor_restart", json!({"attempt":attempt+1}))?;
                    tokio::time::sleep(Duration::from_secs(5 * (attempt + 1))).await;
                }
            }
        }
        Ok(())
    })
    .await;
    signal_task.abort();
    let _ = signal_task.await;
    if fs::read_to_string(&pid_path)
        .ok()
        .map(|s| s.trim() == identity.pid.to_string())
        .unwrap_or(false)
    {
        let _ = fs::remove_file(&pid_path);
    }
    if store.path().exists() {
        store.transaction(|records| {
            if let Some(record) = records.iter_mut().find(|r| {
                r.id() == Some(id)
                    && r.text("launch_id") == generation.as_deref()
                    && r.get("pid").and_then(|value| value.as_u64()) == Some(identity.pid as u64)
            }) {
                record.merge_unix(cam_json::unix_json!({"pid":null}).as_object().unwrap());
            }
            Ok(())
        })?;
    }
    result
}

async fn monitor_loop(
    paths: &CamPaths,
    store: &AgentStore,
    events: &EventStore,
    id: &str,
    generation: Option<&str>,
) -> Result<()> {
    let record = match store.get(id)? {
        Some(record) if same(&record, generation) => record,
        _ => return Ok(()),
    };
    let tool = record
        .task_field("tool")
        .and_then(|value| value.as_str())
        .unwrap_or("claude");
    let adapter = Adapter::load(tool, &paths.cam_dir.join("configs"), false)?
        .ok_or_else(|| invalid("Adapter missing"))?;
    let boot = Adapter::load(tool, &paths.cam_dir.join("configs"), true)?;
    let wait = boot
        .as_ref()
        .unwrap_or(&adapter)
        .number("launch", "startup_wait", 2.0);
    let mut state = Model::new(now(), record.text("phase") == Some("initializing"), wait);
    let tmux = Tmux::for_record(
        Some(&record),
        paths,
        record
            .session_field("tmux_session")
            .and_then(|value| value.as_str())
            .unwrap_or(""),
        "tmux".into(),
    )?;
    let mut last_health = now();
    let mut cancel = process::cancellation_receiver();
    let mut launcher_started = false;
    loop {
        process::check_cancelled()?;
        let record = match store.get(id)?.filter(|r| same(r, generation)) {
            Some(r) => r,
            None => return Ok(()),
        };
        if crate::operation::present(&record) {
            if crate::operation::active(&record) {
                tokio::select! {
                    _=process::wait_cancelled(&mut cancel)=>return Ok(()),
                    _=tokio::time::sleep(Duration::from_millis(100))=>(),
                }
            } else {
                crate::operation::clear_stale(store, &record)?;
            }
            continue;
        }
        let time = now();
        state.initializing = record.text("phase") == Some("initializing");
        if consume_receipt(paths, store, events, &record, generation)? {
            crate::api::process::revoke(store, &record)?;
            crate::api::process::stop_owned(paths, &record).await?;
            return Ok(());
        }
        if time - last_health >= adapter.number("monitor", "health_check_interval", 15.0) {
            last_health = time;
            if !tmux.exists().await {
                let mut dead = true;
                for _ in 0..3 {
                    tokio::time::sleep(Duration::from_secs(2)).await;
                    process::check_cancelled()?;
                    if tmux.exists().await {
                        dead = false;
                        break;
                    }
                }
                if dead && !tmux.server_process_alive() {
                    guarded_update(
                        store,
                        id,
                        generation,
                        &json!({"status":"dead","state":"failed","completed_at":stamp(),"exit_reason":"Tmux session disappeared without a tool exit receipt"}),
                    )?;
                    events.append(id, "tool_exit", json!({"status":"dead","state":"failed"}))?;
                    crate::api::process::revoke(store, &record)?;
                    crate::api::process::stop_owned(paths, &record).await?;
                    return Ok(());
                }
            }
        }
        let launcher = record
            .get("runtime")
            .and_then(|r| r.get("launcher"))
            .filter(|v| v.is_object());
        let receipt = launcher.and_then(|r| r["launch_status_file"].as_str());
        let pending = receipt
            .filter(|_| !launcher_started)
            .map(|path| {
                !fs::read_to_string(path)
                    .ok()
                    .map(|s| ["battach", "ssh", "qsub", "local", "custom"].contains(&s.trim()))
                    .unwrap_or(false)
            })
            .unwrap_or(false);
        if state.initializing && receipt.is_some() && !launcher_started {
            state.boot_deadline = time + wait;
            launcher_started = !pending;
        }
        let prompt = if record
            .task_field("prompt_in_command")
            .and_then(|value| value.as_bool())
            == Some(true)
            || record.task_field("requested_tool").is_some()
        {
            ""
        } else {
            record
                .task_field("prompt")
                .and_then(|value| value.as_str())
                .unwrap_or("")
        };
        let auto = launcher.is_none()
            && record
                .task_field("auto_confirm")
                .and_then(|value| value.as_bool())
                .unwrap_or(true);
        let output = tmux.capture(128, false).await?;
        let cursor = tmux.cursor_flag().await.unwrap_or(None);
        if state.feedback.is_none()
            && (!adapter.boolean("adapter", "cursor_flag_support", true) || cursor == Some(0))
            && time - state.last_change >= 60.0
            && time - state.feedback_store_check >= 30.0
        {
            state.feedback_store_check = time;
            state.feedback = record
                .get("screen_fallback")
                .filter(|v| v.is_object())
                .and_then(Feedback::from_value);
        }
        let actions = state.tick(
            &output,
            cursor,
            time,
            &adapter,
            boot.as_ref(),
            auto,
            prompt,
            pending,
        );
        let mut halt = None;
        for action in actions {
            if !store
                .get(id)?
                .map(|r| same(&r, generation))
                .unwrap_or(false)
            {
                return Ok(());
            }
            match action {
                Action::Update { mut fields } => {
                    if fields["status"] == "dead" {
                        fields["completed_at"] = cam_json::unix_json!(stamp());
                    }
                    guarded_update(store, id, generation, &fields)?;
                }
                Action::Event { name, detail } => events.append(id, &name, detail)?,
                Action::Send { text, enter } => tmux.send(&text, enter).await?,
                Action::Key { key } => tmux.key(&key).await?,
                Action::Submit { text, delay } => {
                    if let Some(phase) =
                        submit_prompt(&tmux, &text, delay, &adapter, boot.as_ref()).await?
                    {
                        for action in state.prompt_accepted(phase) {
                            match action {
                                Action::Update { fields } => {
                                    guarded_update(store, id, generation, &fields)?;
                                }
                                Action::Event { name, detail } => {
                                    events.append(id, &name, detail)?
                                }
                                _ => (),
                            }
                        }
                    }
                }
                Action::Halt { sleep } => {
                    halt = Some(sleep);
                    break;
                }
            }
        }
        if halt.is_none()
            && state.idle
            && record
                .task_field("auto_exit")
                .and_then(|value| value.as_bool())
                .unwrap_or_else(|| adapter.boolean("monitor", "auto_exit", false))
            && record
                .task_field("auto_exit_enable")
                .and_then(|value| value.as_bool())
                == Some(true)
            && !tmux.attached().await.unwrap_or(true)
        {
            // Serialize automatic teardown with stop/reboot and worker exit.
            // Publishing the terminal result after an unlocked kill lets the
            // worker's SIGHUP result win as failed, and can kill a replacement.
            let _operation = file::lock_cancellable(
                &paths
                    .cam_dir
                    .join("pids")
                    .join(format!("{id}.operation.lock")),
            )
            .await?;
            if !store
                .get(id)?
                .map(|r| same(&r, generation))
                .unwrap_or(false)
            {
                return Ok(());
            }
            if adapter.data["monitor"]["exit_action"] == "send_exit" {
                tmux.send(
                    adapter.data["monitor"]["exit_command"]
                        .as_str()
                        .unwrap_or("/exit"),
                    true,
                )
                .await?;
                for _ in 0..10 {
                    tokio::time::sleep(Duration::from_secs(1)).await;
                    if !tmux.exists().await {
                        break;
                    }
                }
            }
            tmux.kill().await?;
            guarded_update(
                store,
                id,
                generation,
                &json!({"status":"dead","state":"stopped","completed_at":stamp(),"exit_reason":"Task completed (auto-exit)"}),
            )?;
            crate::api::process::revoke(store, &record)?;
            crate::api::process::stop_owned(paths, &record).await?;
            events.append(
                id,
                "tool_exit",
                json!({"status":"dead","state":"stopped","reason":"auto-exit"}),
            )?;
            return Ok(());
        }
        tokio::select! {_=process::wait_cancelled(&mut cancel)=>return Ok(()),_=tokio::time::sleep(Duration::from_secs_f64(halt.unwrap_or(1.0).clamp(0.0,3600.0)))=>()}
    }
}
fn consume_receipt(
    paths: &CamPaths,
    store: &AgentStore,
    events: &EventStore,
    record: &AgentRecord,
    generation: Option<&str>,
) -> Result<bool> {
    let (path, code) = match crate::launch::read_exit_receipt(paths, record) {
        Some(receipt) => receipt,
        None => return Ok(false),
    };
    let failed = code != 0 || record.text("phase") == Some("initializing");
    let id = record.id().unwrap();
    if guarded_update(
        store,
        id,
        generation,
        &json!({"status":"dead","state":if failed {"failed"} else {"stopped"},"completed_at":stamp(),"exit_reason":format!("Tool exited with code {code} (tmux retained)")}),
    )? {
        let _ = fs::remove_file(path);
        events.append(id, "tool_exit", json!({"code":code,"failed":failed}))?;
    }
    Ok(true)
}
struct Observation {
    ready: bool,
    flag: Option<u8>,
    supported: bool,
    hashes: (String, String),
}
async fn observe(tmux: &Tmux, adapter: &Adapter, boot: Option<&Adapter>) -> Result<Observation> {
    let output = tmux.capture(128, false).await?;
    let flag = tmux.cursor_flag().await?;
    Ok(Observation {
        ready: if boot.is_some() {
            detection::ready_for_boot(&output, boot, adapter, None, flag)
        } else {
            detection::ready(&output, adapter, None, flag)
        },
        flag,
        supported: adapter.boolean("adapter", "cursor_flag_support", true)
            && boot
                .map(|b| b.boolean("adapter", "cursor_flag_support", true))
                .unwrap_or(true),
        hashes: model::hashes(&output),
    })
}
pub(crate) async fn submit_prompt(
    tmux: &Tmux,
    text: &str,
    delay: f64,
    adapter: &Adapter,
    boot: Option<&Adapter>,
) -> Result<Option<&'static str>> {
    let first = observe(tmux, adapter, boot).await?;
    if !first.ready || (first.supported && first.flag != Some(1)) {
        return Ok(None);
    }
    tmux.send(text, false).await?;
    let baseline = observe(tmux, adapter, boot).await?;
    let fast = delay.max(0.0).min(0.15);
    tokio::time::sleep(Duration::from_secs_f64(fast)).await;
    for attempt in 0..2 {
        if attempt == 1 {
            tokio::time::sleep(Duration::from_secs_f64((delay - fast).max(0.0))).await;
        }
        tmux.key("Enter").await?;
        let deadline = tokio::time::Instant::now() + Duration::from_millis(500);
        loop {
            let observed = observe(tmux, adapter, boot).await?;
            if observed.hashes != baseline.hashes
                || !observed.ready
                || (observed.supported && observed.flag == Some(0))
            {
                return Ok(Some(if attempt == 0 { "submit" } else { "fallback" }));
            }
            if tokio::time::Instant::now() >= deadline {
                break;
            }
            tokio::time::sleep(Duration::from_millis(250)).await;
        }
    }
    Ok(None)
}
