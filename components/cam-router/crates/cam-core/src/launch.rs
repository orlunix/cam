//! Shell-first local lifecycle. Launch ownership is checked on every publish;
//! no stale worker may revive a stopped, removed or rebooted agent.
use crate::{
    adapter::Adapter,
    file, info, io_error, monitor,
    paths::CamPaths,
    process, process_identity,
    record::AgentRecord,
    runtime::{self, Runtime},
    runtime_home,
    store::AgentStore,
    terminal::Tmux,
    Error, Result,
};
use cam_json::{UnixPath, UnixText, UnixValue};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::ffi::OsString;
use std::{
    fs::{self, OpenOptions},
    io::{Read, Write},
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    process::Stdio,
    time::{Duration, Instant},
};

const ENGINE: &str = "cam-core/1";
pub mod control;
mod lifecycle;
mod request;
mod resume;
pub(crate) use lifecycle::remove_orphan;
pub use lifecycle::{graceful_exit, remove, stop_for_reboot, terminate, Exited, Removed};
#[derive(Clone, Serialize, Deserialize)]
pub struct RunOptions {
    pub tool: UnixText,
    pub path: UnixPath,
    pub name: Option<UnixText>,
    pub prompt: UnixText,
    #[serde(default)]
    pub resume_session: Option<String>,
    #[serde(default)]
    pub system_prompt: Option<String>,
    #[serde(default)]
    pub system_file: Option<UnixPath>,
    pub tool_dir: Option<UnixPath>,
    pub tool_env: Vec<UnixText>,
    pub tool_args: Vec<UnixText>,
    pub tool_launcher: UnixText,
    pub use_env_tool: bool,
    pub isolate_tool_home: Option<bool>,
    pub tags: Vec<UnixText>,
    #[serde(default)]
    pub auto_exit: bool,
    #[serde(default)]
    pub auto_exit_enable: bool,
    pub reboot: bool,
    #[serde(default)]
    pub api: Option<String>,
    #[serde(default)]
    pub api_token: Option<String>,
    #[serde(default)]
    pub no_default_api: bool,
}
#[derive(Clone, Serialize, Deserialize)]
struct Request {
    options: RunOptions,
    launch_id: String,
}
fn system_source(path: &UnixPath) -> UnixText {
    let mut source = UnixText::from("file:");
    source.push_text(&UnixText::from_os(path.as_os_str()));
    source
}
fn saved_system_file(record: &AgentRecord) -> Result<Option<UnixPath>> {
    use std::os::unix::ffi::OsStrExt;
    let Some(source) = record.task_field("system_prompt_source").and_then(UnixValue::as_text)
        else { return Ok(None); };
    let source = source
        .to_os_string()
        .map_err(|_| invalid("Invalid saved system-prompt source path"))?;
    Ok(source
        .as_bytes()
        .strip_prefix(b"file:")
        .map(|bytes| UnixPath::from(Path::new(std::ffi::OsStr::from_bytes(bytes)))))
}
fn invalid(message: &str) -> Error {
    Error::InvalidInput(message.into())
}
fn now() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
}
fn id_valid(id: &str) -> bool {
    crate::management::valid_id(id)
}
fn request_path(paths: &CamPaths, id: &str) -> PathBuf {
    paths.cam_dir.join("pids").join(format!("{id}.launch.json"))
}
fn read_request_bytes(paths: &CamPaths, id: &str) -> Result<Vec<u8>> {
    if !id_valid(id) {
        return Err(invalid("Invalid agent id"));
    }
    let path = request_path(paths, id);
    let mut file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(&path)
        .map_err(|e| io_error(&path, e))?;
    let meta = file.metadata().map_err(|e| io_error(&path, e))?;
    if !meta.is_file() || meta.uid() != unsafe { libc::getuid() } || meta.mode() & 0o077 != 0 {
        return Err(invalid("Unsafe launch request permissions"));
    }
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes)
        .map_err(|e| io_error(&path, e))?;
    Ok(bytes)
}
fn read_request_value(paths: &CamPaths, id: &str) -> Result<UnixValue> {
    UnixValue::parse(&read_request_bytes(paths, id)?).map_err(|_| invalid("Invalid launch request"))
}
fn read_request(paths: &CamPaths, id: &str) -> Result<Request> {
    request::decode(read_request_value(paths, id)?)
}
fn clear_request(paths: &CamPaths, id: &str, launch_id: &str) {
    if read_request_value(paths, id)
        .map(|r| {
            r.get("launch_id")
                .or_else(|| r.get("_launch_id"))
                .and_then(|value| value.as_str())
                == Some(launch_id)
        })
        .unwrap_or(false)
    {
        let _ = fs::remove_file(request_path(paths, id));
    }
}
fn own(record: &AgentRecord, launch_id: &str) -> bool {
    record.text("launch_id") == Some(launch_id) && record.text("status") == Some("alive")
}
fn record_target_started(record: &mut AgentRecord, transport: &str, known: bool) {
    let mut runtime = record
        .get("runtime")
        .cloned()
        .unwrap_or_else(|| (json!({})).into());
    runtime["launcher"]["transport"] = (json!(transport)).into();
    let mut fields = cam_json::unix_json!({"runtime":runtime});
    // A ready monitor may win this transaction before the worker observes the
    // receipt. Known tools keep the monitor's phase; only custom tools become
    // started from process dispatch alone.
    if !known {
        fields["phase"] = cam_json::unix_json!("started");
    }
    record.merge_unix(fields.as_object().unwrap());
}
fn native(record: &AgentRecord) -> bool {
    record
        .get("runtime")
        .map(|v| v["engine"] == ENGINE)
        .unwrap_or(false)
}

pub fn default_launcher(env: &runtime::Environment) -> &'static str {
    if [
        "/opt/cluster/bin/project-wrapper",
        "/opt/cluster/utils/project-wrapper/bin/project-wrapper",
    ]
    .iter()
    .any(|p| process::executable(Path::new(p)))
        || process::executable_in_path(
            "project-wrapper".as_ref(),
            env.get("PATH")
                .map(|s| s.as_ref())
                .unwrap_or_else(|| "".as_ref()),
        )
        .is_some()
    {
        "auto"
    } else {
        "none"
    }
}

impl RunOptions {
    /// Adapter/API identifiers are Unicode. An opaque custom executable uses
    /// generic policy; its actual OS identity is retained separately in `tool`.
    pub fn adapter_key(&self) -> &str {
        self.tool.as_str().unwrap_or("others")
    }
    pub fn tool_env_keys(&self) -> Result<Vec<String>> {
        Runtime::explicit(Default::default(), "/bin/sh".into()).apply_overrides_text(&self.tool_env)
    }
    pub fn merge_tool_env(&mut self, overrides: Vec<UnixText>) -> Result<()> {
        let keys = Runtime::explicit(Default::default(), "/bin/sh".into())
            .apply_overrides_text(&overrides)?;
        let mut merged = Vec::new();
        for entry in &self.tool_env {
            let names = Runtime::explicit(Default::default(), "/bin/sh".into())
                .apply_overrides_text(std::slice::from_ref(entry))?;
            if !keys.contains(&names[0]) {
                merged.push(entry.clone());
            }
        }
        merged.extend(overrides);
        self.tool_env = merged;
        Ok(())
    }
    fn parsed_tool_args(&self) -> Result<Vec<UnixText>> {
        Ok(runtime::tool_args_text(&self.tool_args)?
            .iter()
            .map(|s| UnixText::from_os(s))
            .collect())
    }
    pub fn from_record(record: &AgentRecord) -> Result<Self> {
        let runtime = record
            .get("runtime")
            .cloned()
            .unwrap_or((Value::Null).into());
        let custom = &runtime["custom_launch"];
        Ok(Self {
            tool: record
                .task_field("requested_tool")
                .or_else(|| record.task_field("tool"))
                .and_then(|value| value.as_text())
                .cloned()
                .unwrap_or_else(|| "codex".into()),
            path: record
                .session_field("context_path")
                .filter(|v| !v.is_null())
                .ok_or_else(|| invalid("Agent workspace is missing"))?
                .clone()
                .into_typed::<UnixPath>()
                .map_err(|_| invalid("Invalid saved workspace path"))?,
            name: Some(
                record
                    .task_field("name")
                    .and_then(|v| v.as_text())
                    .filter(|s| !s.is_empty())
                    .cloned()
                    .unwrap_or_else(|| record.id().unwrap_or("").into()),
            ),
            prompt: UnixText::default(),
            resume_session: None, // Reboot/restore always starts a new conversation.
            system_prompt: record
                .task_field("system_prompt")
                .and_then(|value| value.as_str())
                .filter(|s| !s.is_empty())
                .map(str::to_owned),
            system_file: if record
                .task_field("system_prompt")
                .and_then(|value| value.as_str())
                .unwrap_or("")
                .is_empty()
            {
                saved_system_file(record)?
            } else {
                None
            },
            tool_dir: saved_path(custom.get("tool_dir"))?,
            tool_env: saved_texts(custom.get("tool_env"))?,
            tool_args: crate::adapter::os_strings(custom.get("tool_args"))?
                .iter()
                .map(|s| UnixText::from_os(&runtime::quote_os(s)))
                .collect(),
            tool_launcher: custom["tool_launcher"]
                .as_text()
                .cloned()
                .unwrap_or_else(|| {
                    if runtime["launcher_mode"] == "custom" {
                        "".into()
                    } else {
                        default_launcher(&Runtime::inherited()).into()
                    }
                }),
            use_env_tool: custom["use_env_tool"].as_bool().unwrap_or(false),
            isolate_tool_home: runtime["storage"]["isolate_tool_home"]
                .as_bool()
                .or_else(|| {
                    runtime["storage"]["isolate_tool_home"]
                        .as_i64()
                        .map(|n| n != 0)
                }),
            tags: saved_texts(record.task_field("tags"))?,
            auto_exit: record
                .task_field("auto_exit")
                .and_then(|value| value.as_bool())
                .unwrap_or(false),
            auto_exit_enable: record
                .task_field("auto_exit_enable")
                .and_then(|value| value.as_bool())
                .unwrap_or(false),
            reboot: true,
            api: record
                .get("api")
                .and_then(|api| api["name"].as_str())
                .map(str::to_owned),
            api_token: None, // A one-shot CLI token is never persisted for reboot.
            no_default_api: record
                .get("api")
                .and_then(|api| api["name"].as_str())
                .filter(|s| !s.is_empty())
                .is_none(),
        })
    }

    pub fn validate(&self) -> Result<()> {
        if self.tool == "claude"
            && self
                .resume_session
                .as_deref()
                .map(|s| s.contains('\0'))
                .unwrap_or(false)
        {
            return Err(invalid("Invalid Claude resume session"));
        }
        use std::os::unix::ffi::OsStrExt;
        let tool = self
            .tool
            .to_os_string()
            .map_err(|_| invalid("Tool name is not representable by Unix surrogateescape"))?;
        if tool.is_empty() || tool.as_bytes().contains(&0) {
            return Err(invalid("Tool name must not be empty or contain NUL"));
        }
        crate::launcher::parse_text(&self.tool_launcher)?;
        if !self.path.is_absolute() {
            return Err(invalid("Workspace must be an absolute path"));
        }
        if let Some(dir) = &self.tool_dir {
            if !dir.is_absolute() || !dir.is_dir() {
                return Err(invalid("--tool-dir must be an absolute directory"));
            }
        }
        runtime::tool_args_text(&self.tool_args)?;
        Runtime::explicit(Default::default(), "/bin/sh".into())
            .apply_overrides_text(&self.tool_env)?;
        Ok(())
    }

    /// Old records can contain only override names. Never silently omit their
    /// values when restoring/rebooting; explicit caller values may supply them.
    pub fn validate_replay(&self, record: &AgentRecord) -> Result<()> {
        if record
            .get("runtime")
            .map(|value| !value.is_null() && !value.is_object())
            .unwrap_or(false)
        {
            return Err(invalid("Saved runtime metadata is malformed"));
        }
        if self.tool_launcher.is_empty()
            && record
                .get("runtime")
                .map(|r| r["launcher_mode"] == "custom")
                .unwrap_or(false)
        {
            return Err(invalid(
                "reboot requires the custom --tool-launcher prefix again",
            ));
        }
        self.validate()?;
        if record
            .get("task")
            .map(|v| !v.is_null() && !v.is_object())
            .unwrap_or(false)
        {
            return Err(invalid("Saved task metadata is malformed"));
        }
        let supplied = self
            .tool_env_keys()?
            .into_iter()
            .collect::<std::collections::BTreeSet<_>>();
        let runtime = record
            .get("runtime")
            .cloned()
            .unwrap_or((Value::Null).into());
        if runtime["custom_launch"].is_string()
            || (!runtime["custom_launch"].is_null() && !runtime["custom_launch"].is_object())
        {
            return Err(invalid("Saved custom launch metadata is malformed"));
        }
        for key in ["tool_env", "tool_env_keys"] {
            if let Some(value) = runtime["custom_launch"]
                .get(key)
                .filter(|value| !value.is_null())
            {
                if !value
                    .as_array()
                    .map(|values| values.iter().all(|value| value.is_string()))
                    .unwrap_or(false)
                {
                    return Err(invalid("Saved environment metadata is malformed; original overrides cannot be replayed safely"));
                }
            }
        }
        if crate::adapter::saved_strings(runtime["custom_launch"].get("tool_env_keys"))?
            .iter()
            .any(|key| !supplied.contains(key.as_str()))
        {
            return Err(invalid(
                "reboot requires the original --tool-env overrides again (values are not stored)",
            ));
        }
        Ok(())
    }
}

/// Returns once the shell exists. All slow environment/tool work runs in it.
pub async fn begin(
    paths: &CamPaths,
    options: RunOptions,
    executable: &Path,
    reuse: Option<&AgentRecord>,
) -> Result<AgentRecord> {
    begin_with_id(paths, options, executable, reuse, None).await
}

/// The execution Node must use the ID in an already-authorized run request.
pub async fn begin_with_id(
    paths: &CamPaths,
    mut options: RunOptions,
    executable: &Path,
    reuse: Option<&AgentRecord>,
    requested: Option<&str>,
) -> Result<AgentRecord> {
    options.validate()?;
    // Match Python's shell-first publication: relative files belong to the
    // caller, before the worker changes to the agent workspace.
    if let Some(source) = options.system_file.as_ref().filter(|s| !s.is_empty()) {
        let caller = std::env::current_dir().map_err(|e| io_error(Path::new("."), e))?;
        let resolved = crate::system_prompt::resolve_file(source, &caller, &paths.home);
        options.system_file = Some(runtime::absolute(&resolved)?.into());
    }
    let id = requested
        .map(str::to_owned)
        .or_else(|| reuse.and_then(AgentRecord::id).map(str::to_owned))
        .unwrap_or_else(|| uuid::Uuid::new_v4().simple().to_string()[..8].to_owned());
    if !id_valid(&id) {
        return Err(invalid("Invalid agent id"));
    }
    let request = Request {
        options: options.clone(),
        launch_id: uuid::Uuid::new_v4().simple().to_string(),
    };
    fs::create_dir_all(&options.path).map_err(|e| io_error(&options.path, e))?;
    let mut env = Runtime::explicit(
        Runtime::inherited(),
        runtime::login_shell(&Runtime::inherited()),
    );
    env.clean();
    env.env.remove("FORCE_COLOR");
    let tmux_bin = env
        .resolve("tmux")
        .or_else(|| process::executable(Path::new("/bin/tmux")).then(|| PathBuf::from("/bin/tmux")))
        .ok_or_else(|| invalid("tmux not found"))?;
    let session = format!("cam-{id}");
    // Respect an injected path set by an embedding engine/test; normal CLI
    // CamPaths retains the legacy per-agent socket directory first.
    let socket = paths
        .socket_dirs
        .first()
        .ok_or_else(|| invalid("No tmux socket directory configured"))?
        .join(format!("{session}.sock"));
    file::ensure_parent(&socket)?;
    let config = crate::resources::tmux_config(paths)?;
    let hostname = info::hostname()?;
    let path = request_path(paths, &id);
    file::ensure_parent(&path)?;
    let mut handle = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&path)
        .map_err(|e| io_error(&path, e))?;
    let bytes =
        serde_json::to_vec(&request).map_err(|_| invalid("Cannot serialize launch request"))?;
    handle
        .write_all(&bytes)
        .and_then(|_| handle.sync_all())
        .map_err(|e| io_error(&path, e))?;
    drop(handle);
    let mut record = AgentRecord::new(
        cam_json::unix_json!({"id":id,"launch_id":request.launch_id,"context_path":options.path,"hostname":hostname,"tmux_session":session,"tmux_bin":UnixPath::from(tmux_bin.clone()),"tmux_socket":UnixPath::from(socket.clone()),"status":"alive","state":"running","phase":"initializing","started_at":now(),"pid":null,"task":{"name":options.name.clone().map(UnixText::from).unwrap_or_else(|| UnixText::from_os(options.path.file_name().unwrap_or_default())),"tool":options.tool,"prompt":options.prompt,"auto_confirm":false,"tags":options.tags,"auto_exit":false,"auto_exit_enable":false},"runtime":{"engine":ENGINE,"preparing":true,"launcher_mode":"none","storage":{"isolate_tool_home":options.isolate_tool_home},"custom_launch":{"tool_dir":options.tool_dir,"tool_env_keys":options.tool_env_keys()?,"tool_env":options.tool_env,"tool_args":options.parsed_tool_args()?,"tool_launcher":options.tool_launcher,"use_env_tool":options.use_env_tool}}}),
    )?;
    let mut initial_runtime = record.get("runtime").cloned().unwrap();
    record.merge_unix(
        cam_json::unix_json!({"session_id":"","session_path":null,"session_binding":null})
            .as_object()
            .unwrap(),
    );
    if let Some(name) = options.api.as_deref().filter(|s| !s.trim().is_empty()) {
        record.merge_unix(
            cam_json::unix_json!({"api":{"name":name,"selection_source":"cli"}})
                .as_object()
                .unwrap(),
        );
    }
    let exit_status = exit_status_path(paths, &id, &request.launch_id);
    initial_runtime["custom_launch"]["exit_status_path"] =
        cam_json::unix_json!(UnixPath::from(exit_status));
    initial_runtime["launcher_mode"] =
        (json!(match crate::launcher::parse_text(&options.tool_launcher)? {
            crate::launcher::Selection::Local => "none",
            crate::launcher::Selection::Auto => "auto",
            crate::launcher::Selection::Manual => "manual",
            _ => "custom",
        }))
        .into();
    if matches!(
        crate::launcher::parse_text(&options.tool_launcher),
        Ok(crate::launcher::Selection::Manual)
    ) {
        initial_runtime["manual_launcher"] = (json!("waiting")).into();
    }
    let mut initial_task = record.get("task").cloned().unwrap();
    initial_task["system_prompt"] = (json!(if options
        .system_file
        .as_ref()
        .filter(|s| !s.is_empty())
        .is_some()
    {
        ""
    } else {
        options.system_prompt.as_deref().unwrap_or("")
    }))
    .into();
    initial_task["system_prompt_source"] =
        if let Some(source) = options.system_file.as_ref().filter(|s| !s.is_empty()) {
            system_source(source).into()
        } else if options
            .system_prompt
            .as_deref()
            .filter(|s| !s.is_empty())
            .is_some()
        {
            "inline".into()
        } else {
            "".into()
        };
    initial_task["auto_exit"] = (json!(options.auto_exit)).into();
    initial_task["auto_exit_enable"] = (json!(options.auto_exit_enable)).into();
    record.merge_unix(
        cam_json::unix_json!({"runtime":initial_runtime,"task":initial_task})
            .as_object()
            .unwrap(),
    );
    let store = AgentStore::new(paths.agents());
    let saved = store.transaction(|records| {
        match (records.iter().position(|r| r.id() == Some(&id)), reuse) {
            (Some(index), Some(old))
                if records[index].text("launch_id") == old.text("launch_id")
                    && records[index].text("status") == Some("dead") =>
            {
                records[index] = record.clone()
            }
            (None, None) => records.push(record.clone()),
            _ => return Err(invalid("Agent changed while creating its launch")),
        }
        Ok(())
    });
    if let Err(error) = saved {
        clear_request(paths, &id, &request.launch_id);
        return Err(error);
    }
    let tmux = Tmux {
        program: tmux_bin,
        socket: Some(socket),
        session,
    };
    let command = if matches!(
        crate::launcher::parse_text(&options.tool_launcher),
        Ok(crate::launcher::Selection::Manual)
    ) {
        vec![
            executable.to_string_lossy().into_owned(),
            "_launch_manual".into(),
            id.clone(),
        ]
    } else {
        vec![
            executable.to_string_lossy().into_owned(),
            "_launch_worker".into(),
            id.clone(),
        ]
    };
    if let Err(error) = tmux
        .create_shell(&options.path, &env.env, &config, &command)
        .await
    {
        clear_request(paths, &id, &request.launch_id);
        let _ = finish(
            &store,
            &id,
            &request.launch_id,
            1,
            "Failed to create tmux shell",
        );
        return Err(error);
    }
    Ok(record)
}

fn finish(store: &AgentStore, id: &str, launch_id: &str, code: i32, reason: &str) -> Result<()> {
    store.transaction(|records| {
        if let Some(record)=records.iter_mut().find(|r| r.id()==Some(id) && own(r,launch_id)) {
            let mut runtime=record.get("runtime").cloned().unwrap_or_else(|| (json!({})).into());
            if crate::operation::active(record) { return Ok(()); }
            if let Some(runtime) = runtime.as_object_mut() {runtime.remove(b"operation".as_slice());}
            runtime["preparing"]=(json!(false)).into();runtime["worker_pid"]=(Value::Null).into();
            record.merge_unix(cam_json::unix_json!({"status":"dead","state":if code==0 {"stopped"} else {"failed"},"pid":null,"completed_at":now(),"exit_reason":reason,"runtime":runtime}).as_object().unwrap());
        }
        Ok(())
    })
}

fn exit_status_path(paths: &CamPaths, id: &str, launch_id: &str) -> PathBuf {
    paths
        .cam_dir
        .join("pids")
        .join(format!("{id}.{launch_id}.tool-exit"))
}

/// Registry metadata cannot authorize reading/deleting an arbitrary file.
/// Both the old per-ID and current per-generation receipt names are supported.
pub(crate) fn recorded_exit_receipt(paths: &CamPaths, record: &AgentRecord) -> Option<PathBuf> {
    let id = record.id().filter(|id| id_valid(id))?;
    let declared = Path::new(record.get("runtime")?["custom_launch"]["exit_status_path"].as_str()?);
    let legacy = paths.cam_dir.join("pids").join(format!("{id}.tool-exit"));
    let generation = record
        .text("launch_id")
        .filter(|generation| id_valid(generation));
    if declared == legacy
        || generation
            .map(|generation| declared == exit_status_path(paths, id, generation))
            .unwrap_or(false)
    {
        Some(declared.into())
    } else {
        None
    }
}

pub(crate) fn read_exit_receipt(paths: &CamPaths, record: &AgentRecord) -> Option<(PathBuf, i32)> {
    let path = recorded_exit_receipt(paths, record)?;
    let mut file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(&path)
        .ok()?;
    let metadata = file.metadata().ok()?;
    if !metadata.is_file() || metadata.uid() != unsafe { libc::getuid() } || metadata.len() > 128 {
        return None;
    }
    let mut text = String::new();
    file.read_to_string(&mut text).ok()?;
    Some((path, text.trim().parse().ok()?))
}

/// Claim once under the registry lock. An extra worker invocation cannot steal
/// another worker's tool or publish an exit for it.
pub async fn worker(paths: &CamPaths, id: &str, executable: &Path) -> Result<i32> {
    let store = AgentStore::new(paths.agents());
    let bytes = read_request_bytes(paths, id)?;
    let request =
        request::decode(UnixValue::parse(&bytes).map_err(|_| invalid("Invalid launch request"))?)?;
    let identity = process_identity::current()?;
    let manual_selection = store.transaction(|records| {
        let record = records
            .iter_mut()
            .find(|r| r.id() == Some(id) && own(r, &request.launch_id) && native(r))
            .ok_or_else(|| invalid("Launch is no longer pending"))?;
        if matches!(
            crate::launcher::parse_text(&request.options.tool_launcher),
            Ok(crate::launcher::Selection::Manual)
        ) || record
            .get("runtime")
            .map(|r| r["manual_launcher"] == "waiting")
            .unwrap_or(false)
        {
            return Err(invalid("Waiting for camc launcher; no tool started"));
        }
        if read_request_bytes(paths, id)? != bytes {
            return Err(invalid("Launch request changed"));
        }
        fs::remove_file(request_path(paths, id))
            .map_err(|e| io_error(&request_path(paths, id), e))?;
        let mut runtime = record
            .get("runtime")
            .cloned()
            .unwrap_or_else(|| (json!({})).into());
        let manual_selection = runtime["manual_launcher"] == "starting";
        runtime["worker_pid"] = (json!(std::process::id())).into();
        runtime["worker_identity"] = (json!(identity)).into();
        record.merge_unix(
            cam_json::unix_json!({"runtime":runtime})
                .as_object()
                .unwrap(),
        );
        Ok(manual_selection)
    })?;
    println!("[launch] shell ready; preparing environment and tool");
    use tokio::signal::unix::{signal, SignalKind};
    let mut interrupt = signal(SignalKind::interrupt()).map_err(|e| io_error(executable, e))?;
    let mut terminate = signal(SignalKind::terminate()).map_err(|e| io_error(executable, e))?;
    let mut hangup = signal(SignalKind::hangup()).map_err(|e| io_error(executable, e))?;
    let (cancel_sender, cancel_receiver) = tokio::sync::watch::channel(false);
    let signals = tokio::spawn(async move {
        tokio::select! {_=terminate.recv()=>{},_=hangup.recv()=>{}};
        let _ = cancel_sender.send(true);
    });
    let mut proxy = None;
    let mut spawn_attempted = false;
    let result = process::with_cancellation(
        cancel_receiver,
        prepare_and_run(
            paths,
            &store,
            id,
            &request,
            executable,
            &mut interrupt,
            &mut proxy,
            &mut spawn_attempted,
        ),
    )
    .await;
    if let Some(proxy) = &mut proxy {
        proxy.stop().await;
        let _ = proxy.clear_metadata(&store, id, &request.launch_id, None);
    }
    signals.abort();
    let _ = signals.await;
    let (code, reason) = match &result {
        Ok(code) => (*code, format!("Tool exited with code {code}")),
        Err(_) => (1, "Launch preparation or supervision failed".into()),
    };
    let retry = code != 0
        && manual_selection
        && !spawn_attempted
        && control::retry_preparation(paths, id, &request, &identity).await?;
    if retry {
        println!("[launcher] preparation failed; retry with camc launcher");
    } else {
        finish(&store, id, &request.launch_id, code, &reason)?;
        println!("[launch] exited with code {code}; tmux shell retained");
    }
    if let Err(error) = result {
        eprintln!("[launch] {error}");
    }
    Ok(code)
}

struct PendingHome {
    owner: String,
    overlay: Option<Value>,
}
impl PendingHome {
    fn new(owner: &str, storage: Option<&Value>) -> Self {
        Self {
            owner: owner.into(),
            overlay: storage.and_then(|s| s.get("overlay")).cloned(),
        }
    }
    fn commit(&mut self) {
        self.overlay = None;
    }
}
impl Drop for PendingHome {
    fn drop(&mut self) {
        if let Some(info) = &self.overlay {
            let _ = runtime_home::remove(info, &self.owner);
        }
    }
}

async fn prepare_and_run(
    paths: &CamPaths,
    store: &AgentStore,
    id: &str,
    request: &Request,
    executable: &Path,
    interrupt: &mut tokio::signal::unix::Signal,
    proxy: &mut Option<crate::api::process::ManagedProxy>,
    spawn_attempted: &mut bool,
) -> Result<i32> {
    let options = &request.options;
    let tool = options
        .tool
        .to_os_string()
        .map_err(|_| invalid("Tool name is not representable by Unix surrogateescape"))?;
    let tool_key = options.adapter_key();
    let parent_env = Runtime::inherited();
    // Selection, catalog/network work and proxy startup stay in pane 0.
    let requested = if !options.no_default_api || options.api.is_some() {
        let doc = crate::api::profiles::Store::new(paths).ensure()?;
        crate::api::launch::requested(
            &doc,
            tool_key,
            options.api.as_deref(),
            options.no_default_api,
        )
    } else {
        None
    };
    if let Some(selection) = &requested {
        store.transaction(|records| {
            let record = records
                .iter_mut()
                .find(|r| r.id() == Some(id) && own(r, &request.launch_id))
                .ok_or_else(|| invalid("Launch stopped before API preparation"))?;
            record.merge_unix(
                cam_json::unix_json!({"api":{"name":selection.name,"selection_source":selection.source}})
                    .as_object()
                    .unwrap(),
            );
            Ok(())
        })?;
    }
    let adapter = Adapter::load(tool_key, &paths.cam_dir.join("configs"), false)?
        .ok_or_else(|| invalid("Cannot load tool adapter"))?;
    let mut runtime = Runtime::capture(
        Runtime::inherited(),
        None,
        None,
        executable,
        Duration::from_secs(5),
    )
    .await;
    let mut allocation_env = runtime.env.clone();
    if !allocation_env.contains_key("LSB_JOBID") {
        if let Ok(id) = std::env::var("LSB_JOBID") {
            allocation_env.insert("LSB_JOBID".into(), id.into());
        }
    }
    let api_launcher = if requested.is_some() {
        Some(
            crate::launcher::Plan::for_api(
                &runtime,
                &allocation_env,
                crate::launcher::Programs::discover(&runtime.env),
                &options.path,
                crate::launcher::parse_text(&options.tool_launcher)?,
                &mut |m| println!("[launcher] {m}"),
            )
            .await?,
        )
    } else {
        None
    };
    let api = if let Some(selection) = &requested {
        let api = crate::api::launch::Resolved::resolve(
            paths,
            tool_key,
            selection,
            &parent_env,
            options.api_token.as_deref(),
        )
        .await?;
        api.validate_home(&adapter, options.isolate_tool_home)?;
        api.apply_environment(tool_key, &mut runtime);
        println!(
            "[launch] API {} via proxy (token: {})",
            api.plan["name"].as_str().unwrap_or(""),
            api.metadata()["token_source"].as_str().unwrap_or("none")
        );
        Some(api)
    } else {
        None
    };
    let explicit_keys = runtime.apply_overrides_text(&options.tool_env)?;
    for name in ["NO_COLOR", "NODE_DISABLE_COLORS"] {
        runtime.env.remove(name);
    }
    println!("[launch] environment ready; running preflight");
    use crate::launcher::{Artifact, Plan, Programs, Selection, Stage, TargetCommand, Transport};
    let base_command = crate::adapter::strings(adapter.data["launch"].get("command"));
    let configured_name = base_command
        .get(Adapter::binary_index(&base_command).ok_or_else(|| invalid("Empty tool command"))?)
        .unwrap()
        .clone();
    let target_name = if options.tool.as_str().is_some() {
        OsString::from(configured_name)
    } else {
        tool.clone()
    };
    let hint = runtime::resolve_tool_os(
        &runtime,
        &tool,
        Some(&target_name),
        options.use_env_tool,
        options.tool_dir.as_deref(),
    )?;
    let preferred = hint
        .bin
        .as_ref()
        .map(|p| p.to_path_buf())
        .unwrap_or_default();
    let versions = adapter.data["readiness"]
        .get("version_args")
        .map(|v| crate::adapter::strings(Some(v)))
        .unwrap_or_else(|| vec!["--version".into()]);
    let programs = Programs::discover(&runtime.env);
    let plan = if let Some(plan) = api_launcher {
        plan
    } else {
        match crate::launcher::parse_text(&options.tool_launcher)? {
            Selection::Local => Plan {
                current: None,
                stages: Vec::new(),
                programs,
                require_rocky89: false,
            },
            Selection::Auto => {
                Plan::auto(
                    &runtime,
                    &allocation_env,
                    programs,
                    &options.path,
                    tool_key,
                    &target_name,
                    &preferred,
                    &versions,
                    &mut |message| println!("[launcher] {message}"),
                )
                .await?
            }
            Selection::Custom(argv) => Plan {
                current: None,
                stages: vec![Stage {
                    transport: Transport::Custom,
                    argv: argv.into_iter().map(OsString::from).collect(),
                    project: String::new(),
                    tool_path: "".into(),
                    job: None,
                }],
                programs,
                require_rocky89: false,
            },
            Selection::Manual => return Err(invalid("Native manual launcher is not ready")),
        }
    };
    let mut readiness = if plan.is_remote() {
        runtime::terminal_readiness(&runtime).await?
    } else {
        let configured = if Path::new(&target_name).is_absolute() {
            target_name.as_os_str()
        } else {
            adapter.data["readiness"]["binary"]
                .as_str()
                .map(std::ffi::OsStr::new)
                .unwrap_or(target_name.as_os_str())
        };
        runtime::readiness_for(
            &runtime,
            &adapter,
            &tool,
            Some(configured),
            options.use_env_tool,
            options.tool_dir.as_deref(),
        )
        .await?
    };
    if plan.is_remote() {
        let remote = plan
            .stages
            .first()
            .map(|s| s.tool_path.as_path())
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(&preferred);
        readiness.resolved["tool"] = if remote.as_os_str().is_empty() {
            UnixValue::Null
        } else {
            cam_json::unix_json!(UnixPath::from(remote))
        };
        readiness.resolved["tool_resolution"] = cam_json::unix_json!(hint);
    }
    for (level, message) in &readiness.issues {
        println!("[launch] {level}: {message}");
    }
    if readiness.failed() {
        return Err(invalid("Tool readiness failed"));
    }
    let system_prompt = crate::system_prompt::load(
        options.system_prompt.as_deref(),
        options.system_file.as_deref(),
        &options.path,
        &paths.home,
    )?;
    let extra = runtime::tool_args_text(&options.tool_args)?;
    let prompt = options
        .prompt
        .to_os_string()
        .map_err(|_| invalid("Prompt is not representable by Unix surrogateescape"))?;
    let mut command = adapter.command_os(&prompt, &options.path, true, &extra)?;
    command.truncate(command.len() - extra.len());
    let index = Adapter::binary_index(&command).ok_or_else(|| invalid("Empty adapter command"))?;
    command[index] = readiness.resolved["tool"]
        .as_text()
        .map(|s| {
            s.to_os_string()
                .map_err(|_| invalid("Resolved executable is not a Unix path"))
        })
        .transpose()?
        .unwrap_or_else(|| target_name.clone());
    let mut native_session = None;
    let mut _session_lease = None;
    if options.tool == "codex" {
        if let Some(api) = &api {
            let model = crate::api::string_or(&api.plan["model"], "");
            if !model.trim().is_empty() {
                command.extend(["-c".into(), format!("model={}", json!(model.trim())).into()]);
            }
        }
    }
    if options.tool == "claude" {
        let resumed = options.resume_session.as_deref().filter(|s| !s.is_empty());
        let session = if let Some(session) = resumed {
            session.to_owned()
        } else if options.reboot {
            uuid::Uuid::new_v4().to_string()
        } else {
            format!("{id}-0000-0000-0000-000000000000")
        };
        _session_lease = Some(resume::Lease::acquire(paths, &session)?);
        command.extend([
            if resumed.is_some() {
                "--resume"
            } else {
                "--session-id"
            }
            .into(),
            session.clone().into(),
        ]);
        native_session = Some(session);
    }
    command.extend(extra);
    let prompt_in_command = !options.prompt.is_empty()
        && ["claude", "codex", "cursor"].contains(&tool_key)
        && adapter.boolean("launch", "prompt_after_launch", false);
    if prompt_in_command {
        command.push(prompt.clone());
    }
    let proxy_url = if let Some(api) = &api {
        *proxy = Some(
            crate::api::process::ManagedProxy::start(
                paths,
                executable,
                id,
                &request.launch_id,
                &api.plan,
                &parent_env,
                Duration::from_secs(10),
            )
            .await?,
        );
        let url = format!(
            "{}{}",
            proxy.as_ref().unwrap().base_url(),
            api.plan["base_url_suffix"].as_str().unwrap_or("")
        );
        if options.tool == "claude" {
            runtime
                .env
                .insert("ANTHROPIC_BASE_URL".into(), url.clone().into());
        }
        println!(
            "[launch] API proxy listening on {}",
            proxy.as_ref().unwrap().port
        );
        url
    } else {
        String::new()
    };
    // Wait for a shared workspace installer before taking the per-agent lock,
    // so another installer cannot block this agent's stop operation.
    let skills =
        match crate::resources::prepare_skills(paths, &options.path, adapter.config_dir()).await {
            Ok(installer) => Some(installer),
            Err(error) => {
                println!("[launch] warn: skill install skipped: {error}");
                None
            }
        };
    // Serialize the final filesystem/publication/spawn section with stop and
    // reboot. Slow discovery happens before this lock, so queue preparation
    // never blocks a user's stop. An old launch cannot configure a new home.
    let operation = file::lock_cancellable(
        &paths
            .cam_dir
            .join("pids")
            .join(format!("{id}.operation.lock")),
    )
    .await?;
    process::check_cancelled()?;
    if store
        .get(id)?
        .filter(|r| own(r, &request.launch_id))
        .is_none()
    {
        return Err(invalid("Launch was stopped while preparing"));
    }
    let mut system_prompt_file = cam_json::unix_json!("");
    let mut system_prompt_source = UnixText::default();
    if !system_prompt.is_empty() {
        if let Some(path) = crate::system_prompt::target(tool_key, &options.path) {
            match crate::system_prompt::write(&path, id, &system_prompt).await {
                Ok(()) => {
                    println!("[launch] system prompt written to {}", path.display());
                    system_prompt_file = cam_json::unix_json!(UnixPath::from(path));
                    system_prompt_source = options
                        .system_file
                        .as_ref()
                        .filter(|s| !s.is_empty())
                        .map(system_source)
                        .unwrap_or_else(|| "inline".into());
                }
                Err(error) => {
                    process::check_cancelled()?;
                    println!("[launch] warn: failed to write system prompt: {error}");
                }
            }
        } else {
            system_prompt_file = UnixValue::Null;
            println!(
                "[launch] warn: no system-prompt file mapping for tool {}; skipping injection",
                options.adapter_key()
            );
        }
    }
    if let Some(installer) = skills {
        for (name, status) in installer.install(false) {
            if status.starts_with("error:") {
                println!("[launch] warn: skill install {name}: {status}");
            }
        }
    }
    let mut storage = runtime_home::configure(
        id,
        &adapter,
        &mut runtime,
        options.isolate_tool_home,
        plan.autorun(),
    )?;
    let mut pending_home = PendingHome::new(id, storage.as_ref());
    if let Some(api) = &api {
        api.configure_home(paths, id, &adapter, &mut storage, &proxy_url)?;
    }
    let artifact = if plan.is_remote() {
        let bootstrap = storage
            .as_ref()
            .map(|s| {
                crate::adapter::strings(s.get("bootstrap_dirs"))
                    .into_iter()
                    .map(PathBuf::from)
                    .collect::<Vec<_>>()
            })
            .unwrap_or_default();
        let target_env =
            crate::launcher::target_environment(&runtime.env, storage.as_ref(), &explicit_keys);
        let mut unset = crate::adapter::strings(adapter.data["runtime"].get("clear_environment"));
        unset.extend(["NO_COLOR".into(), "NODE_DISABLE_COLORS".into()]);
        let target = TargetCommand {
            argv: &command,
            name: &target_name,
            preferred: &preferred,
            version_args: &versions,
            workdir: &options.path,
            bootstrap_dirs: &bootstrap,
            env: &target_env,
            unset: &unset,
        };
        Some(Artifact::build(
            &plan,
            &target,
            exit_status_path(paths, id, &request.launch_id),
        )?)
    } else {
        None
    };
    if let Some(artifact) = &artifact {
        command = artifact.command.clone();
    }
    let record = store
        .get(id)?
        .filter(|r| own(r, &request.launch_id))
        .ok_or_else(|| invalid("Launch was stopped while preparing"))?;
    let tmux = Tmux::for_record(
        Some(&record),
        paths,
        record.text("tmux_session").unwrap_or(""),
        readiness.resolved["tmux"].as_str().unwrap_or("tmux").into(),
    )?;
    let mut run = record
        .get("runtime")
        .cloned()
        .unwrap_or_else(|| (json!({})).into());
    run["preparing"] = (json!(false)).into();
    run["environment_source"] = (json!(runtime.source)).into();
    run["resolved"] = (readiness.resolved).into();
    if let Some(current) = &plan.current {
        run["launch_mode"] = (json!("current_autorun_allocation")).into();
        run["allocation"] = (json!(current)).into();
    } else if let Some(metadata) = plan.metadata() {
        let mut metadata = UnixValue::from(metadata);
        if let Some(artifact) = &artifact {
            metadata["launch_status_file"] =
                cam_json::unix_json!(UnixPath::from(artifact.receipt.clone()));
        }
        run["launcher"] = metadata;
    }
    if let Some(storage) = storage {
        run["storage"] = (storage).into();
    }
    let mut task = record
        .get("task")
        .cloned()
        .unwrap_or_else(|| (json!({})).into());
    task["prompt"] = cam_json::unix_json!(options.prompt);
    task["system_prompt"] = (json!(system_prompt)).into();
    task["system_prompt_file"] = (system_prompt_file).into();
    task["system_prompt_source"] = system_prompt_source.into();
    if !adapter.known() {
        task["tool"] = (json!("others")).into();
        task["requested_tool"] = cam_json::unix_json!(options.tool);
    }
    let runtime_confirm = adapter.known() && !plan.autorun();
    task["auto_confirm"] = (json!(runtime_confirm)).into();
    task["auto_exit"] = (json!(adapter.known() && options.auto_exit)).into();
    task["auto_exit_enable"] = (json!(adapter.known() && options.auto_exit_enable)).into();
    task["prompt_in_command"] = (json!(prompt_in_command)).into();
    if let Some(session) = native_session {
        task["tool_session_id"] = (json!(session)).into();
    }
    let known = adapter.known();
    let published = store.transaction(|records| {
        let record = records
            .iter_mut()
            .find(|r| r.id() == Some(id) && own(r, &request.launch_id))
            .ok_or_else(|| invalid("Launch was superseded while preparing"))?;
        record.merge_unix(
            cam_json::unix_json!({"runtime":run,"task":task,"phase":"initializing"})
                .as_object()
                .unwrap(),
        );
        if options.tool == "claude" {
            let session = record
                .task_field("tool_session_id")
                .cloned()
                .unwrap_or((json!("")).into());
            record.merge_unix(
                cam_json::unix_json!({"session_id":session})
                    .as_object()
                    .unwrap(),
            );
        }
        if let (Some(api), Some(proxy)) = (&api, proxy.as_ref()) {
            let mut metadata = api.metadata();
            metadata
                .as_object_mut()
                .unwrap()
                .extend(proxy.metadata().as_object().unwrap().clone());
            record.merge_unix(cam_json::unix_json!({"api":metadata}).as_object().unwrap());
        }
        Ok(())
    });
    if let Err(error) = published {
        return Err(error);
    }
    // Catch the worker's terminal signals while leaving exec'd tools their
    // normal dispositions. Ctrl-C still goes to the tool's foreground group.
    process::check_cancelled()?;
    let mut cancel = process::cancellation_receiver();
    println!("[launch] starting tool");
    let monitor_record = store
        .get(id)?
        .filter(|r| own(r, &request.launch_id))
        .ok_or_else(|| invalid("Launch was stopped before monitor startup"))?;
    *spawn_attempted = true;
    let mut child = tokio::process::Command::new(&command[0])
        .args(&command[1..])
        .env_clear()
        .envs(&runtime.env)
        .current_dir(&options.path)
        .stdin(Stdio::inherit())
        .stdout(Stdio::inherit())
        .stderr(Stdio::inherit())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| invalid("Failed to execute resolved tool"))?;
    let tool_identity = child
        .id()
        .and_then(process_identity::Process::read)
        .map(|p| p.identity);
    let identity_published = store.transaction(|records| {
        let record = records
            .iter_mut()
            .find(|r| r.id() == Some(id) && own(r, &request.launch_id))
            .ok_or_else(|| invalid("Launch stopped before tool identity publication"))?;
        let mut runtime = record
            .get("runtime")
            .cloned()
            .unwrap_or_else(|| (json!({})).into());
        runtime["tool_identity"] = (json!(tool_identity)).into();
        record.merge_unix(
            cam_json::unix_json!({"runtime":runtime})
                .as_object()
                .unwrap(),
        );
        Ok(())
    });
    if let Err(error) = identity_published {
        let _ = child.kill().await;
        let _ = child.wait().await;
        return Err(error);
    }
    if !known && artifact.is_none() {
        store.update(
            id,
            Some(&request.launch_id),
            json!({"phase":"started"}).as_object().unwrap(),
        )?;
    }
    let mut monitor_child = match monitor::spawn(paths, &monitor_record, executable) {
        Ok(child) => child,
        Err(error) => {
            let _ = child.kill().await;
            let _ = child.wait().await;
            return Err(error);
        }
    };
    pending_home.commit();
    let monitor_identity = monitor_child
        .id()
        .and_then(process_identity::Process::read)
        .map(|p| p.identity);
    drop(operation);
    let mut interval = tokio::time::interval(Duration::from_millis(500));
    let mut target_started = artifact.is_none();
    let mut started = !known && target_started;
    let mut began = Instant::now();
    let mut prompt_sent = prompt_in_command || options.prompt.is_empty();
    let mut monitor_reaped = false;
    let has_proxy = proxy.is_some();
    let mut proxy_reaped = false;
    let mut binding_since: Option<Instant> = None;
    let mut binding_done = options.tool != "codex";
    let result=async { loop {
        tokio::select! {
            _=crate::api::process::wait_child(proxy), if has_proxy && !proxy_reaped=>{
                proxy_reaped=true;
                if let Some(proxy)=proxy.as_ref() { let _=proxy.clear_metadata(store,id,&request.launch_id,Some("API proxy exited; reboot the agent to recover")); }
            },
            // A crashed monitor must be reaped while the tool keeps running;
            // waiting until tool exit would retain a zombie for the session.
            _=monitor_child.wait(), if !monitor_reaped=>{monitor_reaped=true;},
            status=child.wait()=>{
                let status=status.map_err(|_| invalid("Cannot wait for tool process"))?;
                let code=status.code().unwrap_or(1);
                if !target_started && artifact.as_ref().and_then(|a| a.started_transport()).is_none() {return Ok(if code==0 {125} else {code});}
                let ready = started || store.get(id)?.filter(|r| r.text("launch_id")==Some(&request.launch_id)).map(|r| r.text("phase")==Some("started")).unwrap_or(false);
                if !known && !started {
                    monitor::guarded_update(store,id,Some(&request.launch_id),&json!({"phase":"started"}))?;
                }
                return Ok(if known && !ready && code==0 {1} else {code});
            },
            _=interrupt.recv()=>{},
            _=process::wait_cancelled(&mut cancel)=>{ let _=child.kill().await;return Ok(129); },
            _=interval.tick()=>{
                // Bind through this pane's live rollout fd after target startup.
                // Metadata errors must never kill an already-running tool.
                if target_started && !binding_done {
                    let since=binding_since.get_or_insert_with(Instant::now);
                    if let Ok(Some(observed))=store.get(id) {
                        if observed.text("launch_id")!=Some(&request.launch_id) {
                            binding_done=true;
                        } else if crate::sessions::bind_codex_once(paths,&observed,&tmux).await.unwrap_or(false) {
                            binding_done=true;
                        } else if since.elapsed()>=Duration::from_secs(30) {
                            let _=crate::sessions::unavailable(paths,&observed);binding_done=true;
                        }
                    } else if since.elapsed()>=Duration::from_secs(30) {binding_done=true;}
                }
                // After spawn, registry status is not process authority. The
                // monitor can publish started before this worker observes it;
                // a stale dead write in that gap must not kill a healthy tool.
                // Explicit stop replaces the pane and revokes the API owner.
                if started && (known || prompt_sent) {continue;}
                if target_started && began.elapsed()>Duration::from_secs(600) && !started { let _=child.kill().await;return Err(invalid("Tool did not become ready within 600 seconds")); }
                // A transient read error is not evidence that this launch was
                // revoked. Keep the owned child while readiness can be retried.
                let observed=match store.get(id) {Ok(value)=>value,Err(_)=>continue};
                let record=observed.filter(|r| r.text("launch_id")==Some(&request.launch_id) && !crate::api::process::revoked(r,&request.launch_id));
                let record=match record { Some(r)=>r,None=>{let _=child.kill().await;return Ok(0);} };
                if record.text("status")==Some("dead") {continue;}
                if !target_started {
                    if let Some(transport)=artifact.as_ref().and_then(|a| a.started_transport()) {
                        target_started=true;began=Instant::now();
                        if !known {started=true;}
                        store.transaction(|records| {
                            if let Some(record)=records.iter_mut().find(|r| r.id()==Some(id) && own(r,&request.launch_id)) {
                                record_target_started(record,&transport,known);
                            }Ok(())
                        })?;
                    } else {continue;}
                }
                if !known {
                    if !prompt_sent && began.elapsed().as_secs_f64()>=adapter.number("launch","startup_wait",3.0) { tmux.send_os(&prompt,true).await?;prompt_sent=true; }
                    continue;
                }
                if record.text("phase")==Some("started") {
                    started=true;
                    println!("[launch] tool ready");
                }
            }
        }
    } }.await;
    if result.is_err() {
        let _ = child.kill().await;
        let _ = child.wait().await;
    }
    let code = result.as_ref().copied().unwrap_or(1);
    // The pane may have delivered SIGHUP while stop/auto-exit owns this lock.
    // Finish that operation before publishing a competing worker result. This
    // cleanup lock must still wait after launch cancellation has been signalled.
    let operation_path = paths
        .cam_dir
        .join("pids")
        .join(format!("{id}.operation.lock"));
    let (_cleanup_sender, cleanup_receiver) = tokio::sync::watch::channel(false);
    let _cleanup_operation =
        process::with_cancellation(cleanup_receiver, file::lock_cancellable(&operation_path))
            .await?;
    let receipt = exit_status_path(paths, id, &request.launch_id);
    // The launch generation makes an old worker's receipt harmless after reboot.
    let _ = file::atomic_write(&receipt, code.to_string().as_bytes());
    let _ = finish(
        store,
        id,
        &request.launch_id,
        code,
        &format!("Tool exited with code {code}"),
    );
    if let Some(identity) = monitor_identity {
        let _ = identity.terminate(Duration::from_millis(250)).await;
    }
    if tokio::time::timeout(Duration::from_secs(1), monitor_child.wait())
        .await
        .is_err()
    {
        let _ = monitor_child.kill().await;
        let _ = monitor_child.wait().await;
    }
    result
}

#[cfg(test)]
mod receipt_tests {
    use super::*;

    #[test]
    fn launcher_receipt_and_monitor_readiness_can_arrive_in_either_order() {
        for monitor_first in [false, true] {
            let mut record = AgentRecord::new(json!({
                "id":"fixture", "status":"alive", "phase":"initializing",
                "runtime":{"extension":{"keep":true},"launcher":{"preset":"auto"}}
            }))
            .unwrap();
            let ready = json!({"phase":"started","state":"idle"});
            if monitor_first {
                record.merge(ready.as_object().unwrap());
            }
            record_target_started(&mut record, "ssh", true);
            if !monitor_first {
                assert_eq!(record.text("phase"), Some("initializing"));
                record.merge(ready.as_object().unwrap());
            }
            assert_eq!(record.text("phase"), Some("started"));
            assert_eq!(record.text("state"), Some("idle"));
            assert_eq!(record.get("runtime").unwrap()["extension"]["keep"], true);
            assert_eq!(
                record.get("runtime").unwrap()["launcher"]["transport"],
                "ssh"
            );
        }
    }

    #[test]
    fn custom_tool_dispatch_still_establishes_started() {
        let mut record = AgentRecord::new(json!({"id":"fixture","phase":"initializing"})).unwrap();
        record_target_started(&mut record, "custom", false);
        assert_eq!(record.text("phase"), Some("started"));
    }
}

fn saved_texts(value: Option<&UnixValue>) -> Result<Vec<UnixText>> {
    value
        .and_then(|v| v.as_array())
        .into_iter()
        .flatten()
        .filter_map(|v| v.as_text())
        .cloned()
        .map(|s| {
            s.to_os_string()
                .map(|_| s)
                .map_err(|_| invalid("Saved launch value is not a Unix string"))
        })
        .collect()
}
fn saved_path(value: Option<&UnixValue>) -> Result<Option<UnixPath>> {
    value
        .filter(|v| !v.is_null() && v.as_str() != Some(""))
        .cloned()
        .map(|v| {
            v.into_typed::<UnixPath>()
                .map_err(|_| invalid("Invalid saved tool path"))
        })
        .transpose()
}
