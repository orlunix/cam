//! Read-only inspection and same-pane restart. All mutable selection is bound
//! to the observed launch generation and shares lifecycle's operation lock.
use super::*;
use crate::launcher::{self, Programs};
use std::os::unix::ffi::OsStrExt;

pub struct Context {
    pub record: AgentRecord,
    tmux: Tmux,
    pub inside_pane_zero: bool,
}
pub struct Restart {
    pub id: String,
    pub generation: String,
    pub inside_pane_zero: bool,
    pub fresh: bool,
    selection: Option<Selection>,
}
// Private in-memory rollback data can contain credentials. Never log or
// serialize it, and keep the original request bytes rather than re-encoding.
struct Selection {
    before: AgentRecord,
    published: AgentRecord,
    previous: Option<Vec<u8>>,
    request: Vec<u8>,
}

/// Undo our changed fields only when they still contain our published values.
/// Concurrent extension/tag updates are not part of the launcher transaction.
fn undo_fields(
    current: &mut std::collections::BTreeMap<cam_json::UnixText, cam_json::UnixValue>,
    before: &std::collections::BTreeMap<cam_json::UnixText, cam_json::UnixValue>,
    published: &std::collections::BTreeMap<cam_json::UnixText, cam_json::UnixValue>,
) {
    for key in before
        .keys()
        .chain(published.keys())
        .collect::<std::collections::BTreeSet<_>>()
    {
        let old = before.get(key);
        let new = published.get(key);
        if old == new {
            continue;
        }
        if current.get(key) == new {
            if let Some(value) = old {
                current.insert(key.clone(), value.clone());
            } else {
                current.remove(key);
            }
        } else if let (Some(now), Some(new)) = (
            current.get_mut(key).and_then(|value| value.as_object_mut()),
            new.and_then(|value| value.as_object()),
        ) {
            let empty = std::collections::BTreeMap::new();
            undo_fields(
                now,
                old.and_then(|value| value.as_object()).unwrap_or(&empty),
                new,
            );
        }
    }
}

fn same_home(paths: &CamPaths, pid: u32) -> bool {
    fs::read(format!("/proc/{pid}/environ"))
        .ok()
        .map(|env| {
            env.split(|b| *b == 0).any(|entry| {
                entry.strip_prefix(b"HOME=") == Some(paths.home.as_os_str().as_bytes())
            })
        })
        .unwrap_or(false)
}
fn worker_alive(paths: &CamPaths, record: &AgentRecord) -> bool {
    record
        .id()
        .map(|id| {
            process_identity::daemons("_launch_worker", id)
                .iter()
                .any(|p| same_home(paths, p.pid))
        })
        .unwrap_or(false)
}
pub fn manual_waiting(paths: &CamPaths, record: &AgentRecord) -> bool {
    if record.text("status") != Some("alive")
        || record.text("phase") != Some("initializing")
        || !record
            .get("runtime")
            .map(|r| r["manual_launcher"] == "waiting")
            .unwrap_or(false)
    {
        return false;
    }
    record
        .id()
        .and_then(|id| read_request_value(paths, id).ok())
        .map(|request| {
            let generation = json!(record.text("launch_id"));
            (request["options"]["tool_launcher"] == "manual" && request["launch_id"] == generation)
                || (request["tool_launcher"] == "manual" && request["_launch_id"] == generation)
        })
        .unwrap_or(false)
}
pub fn retryable(paths: &CamPaths, record: &AgentRecord) -> bool {
    record.text("status") == Some("dead")
        && matches!(record.text("state"), Some("failed" | "stopped"))
        && record
            .id()
            .map(|id| {
                fs::symlink_metadata(request_path(paths, id))
                    .is_err_and(|e| e.kind() == std::io::ErrorKind::NotFound)
            })
            .unwrap_or(false)
        && !worker_alive(paths, record)
}

/// A selected manual request is still pending when preparation fails before
/// any spawn attempt. Keep its original options (including resume/token), and
/// never revive a stopped/replaced generation or overwrite another request.
pub(super) async fn retry_preparation(
    paths: &CamPaths,
    id: &str,
    request: &Request,
    identity: &process_identity::Identity,
) -> Result<bool> {
    let _operation = file::lock_cancellable(
        &paths
            .cam_dir
            .join("pids")
            .join(format!("{id}.operation.lock")),
    )
    .await?;
    let store = AgentStore::new(paths.agents());
    store.transaction(|records| {
        let record = match records.iter_mut().find(|r|
            r.id() == Some(id) && own(r, &request.launch_id) && native(r)
                && r.get("runtime").map(|v| v["manual_launcher"] == "starting"
                    && v["worker_identity"] == json!(identity)).unwrap_or(false)
                && !crate::operation::active(r)) {
            Some(record) => record,
            None => return Ok(false),
        };
        if !fs::symlink_metadata(request_path(paths, id)).is_err_and(|e| e.kind() == std::io::ErrorKind::NotFound) {
            return Ok(false);
        }
        let mut pending = request.clone();
        pending.options.tool_launcher = "manual".into();
        file::atomic_write(&request_path(paths,id), &serde_json::to_vec(&pending).map_err(|_|invalid("Cannot serialize launch request"))?)?;
        let mut runtime = record.get("runtime").cloned().unwrap();
        runtime["manual_launcher"] = (json!("waiting")).into();
        runtime["launcher_mode"] = (json!("manual")).into();
        runtime["custom_launch"]["tool_launcher"] = (json!("manual")).into();
        runtime["preparing"] = (json!(true)).into();
        runtime["worker_pid"] = (Value::Null).into();
        runtime["worker_identity"] = (Value::Null).into();
        record.merge_unix(cam_json::unix_json!({"runtime":runtime,"status":"alive","state":"running","phase":"initializing","pid":null,"completed_at":null,"exit_reason":null}).as_object().unwrap());
        Ok(true)
    })
}

pub async fn context(
    paths: &CamPaths,
    reference: Option<&str>,
    env: &runtime::Environment,
) -> Result<Context> {
    let reference = reference.map(UnixText::from);
    context_text(paths, reference.as_ref(), env).await
}
pub async fn context_text(
    paths: &CamPaths,
    reference: Option<&UnixText>,
    env: &runtime::Environment,
) -> Result<Context> {
    let store = AgentStore::new(paths.agents());
    let pane = env.get_str("TMUX_PANE").filter(|s| !s.is_empty());
    let socket = env
        .get_str("TMUX")
        .and_then(|s| s.split(',').next())
        .filter(|s| !s.is_empty());
    let program = Runtime::explicit(env.clone(), "/bin/sh".into())
        .resolve("tmux")
        .unwrap_or_else(|| "tmux".into());
    let inferred = if socket.is_some() || pane.is_some() {
        let tmux = Tmux {
            program: program.clone(),
            socket: socket.map(PathBuf::from),
            session: String::new(),
        };
        match tmux.pane_info(pane, "#{session_name}").await {
            Ok(session) => store.get(&session)?,
            Err(_) => None,
        }
    } else {
        None
    };
    let record = match reference {
        Some(reference) => store.get_text(reference)?,
        None => inferred.clone(),
    }
    .ok_or_else(|| invalid("Run inside an agent pane or supply --agent ID"))?;
    if !info::same_host(record.text("hostname"), &info::hostname()?) {
        return Err(invalid("Run launcher commands on the agent's owning Node"));
    }
    let tmux = Tmux::for_record(
        Some(&record),
        paths,
        record
            .session_field("tmux_session")
            .and_then(|value| value.as_str())
            .unwrap_or(""),
        program,
    )?;
    let inside_pane_zero = if inferred.as_ref().and_then(AgentRecord::id) == record.id() {
        tmux.pane_info(pane, "#{window_index}.#{pane_index}")
            .await
            .map(|s| s == "0.0")
            .unwrap_or(false)
    } else {
        false
    };
    Ok(Context {
        record,
        tmux,
        inside_pane_zero,
    })
}

pub async fn inspection(
    paths: &CamPaths,
    context: &Context,
    env: runtime::Environment,
) -> Result<cam_json::UnixValue> {
    let record = &context.record;
    let tool = record
        .task_field("requested_tool")
        .and_then(|value| value.as_text())
        .filter(|s| !s.is_empty())
        .or_else(|| record.task_field("tool").and_then(|value| value.as_text()))
        .cloned()
        .unwrap_or_else(|| "codex".into());
    let mut runtime = Runtime::explicit(env, "/bin/sh".into());
    let saved = record
        .get("runtime")
        .cloned()
        .unwrap_or((Value::Null).into());
    runtime.apply_overrides_os(&crate::adapter::os_strings(
        saved["custom_launch"].get("tool_env"),
    )?)?;
    let path = saved_path(record.session_field("context_path"))?
        .ok_or_else(|| invalid("Agent workspace is missing"))?;
    // An opaque executable name cannot match a Unicode LSF AI-tool hint.
    let steps = launcher::inspect(
        &runtime,
        &Programs::discover(&runtime.env),
        &path,
        tool.as_str().unwrap_or(""),
    )
    .await?;
    Ok(
        cam_json::unix_json!({"agent":record.id(),"name":record.task_field("name"),"tool":tool,"path":UnixPath::from(path),
        "phase":record.get("phase"),"status":record.get("status"),"state":record.get("state"),
        "manual_waiting":manual_waiting(paths,record),"steps":steps}),
    )
}

/// Prove the root is a shell and every child edge belongs only to this CLI.
/// An external caller requires a childless root, even when status says dead.
async fn empty_shell(context: &Context) -> bool {
    let target = format!("{}:0.0", context.tmux.session);
    let output = match context
        .tmux
        .pane_info(Some(&target), "#{pane_pid} #{pane_dead}")
        .await
    {
        Ok(s) => s,
        Err(_) => return false,
    };
    let parts = output.split_whitespace().collect::<Vec<_>>();
    if parts.len() != 2 || parts[1] != "0" {
        return false;
    }
    let root = match parts[0]
        .parse::<u32>()
        .ok()
        .and_then(process_identity::Process::read)
    {
        Some(p) => p,
        None => return false,
    };
    if !["sh", "bash", "tcsh", "csh", "zsh", "fish", "dash", "ksh"]
        .iter()
        .any(|name| root.is_tool(name))
    {
        return false;
    }
    if !context.inside_pane_zero {
        return root.children() == Some(Vec::new());
    }
    let mut child = match process_identity::Process::read(std::process::id()) {
        Some(p) => p,
        None => return false,
    };
    if child.children() != Some(Vec::new()) {
        return false;
    }
    for _ in 0..16 {
        if child.identity.pid == root.identity.pid {
            return child.identity == root.identity;
        }
        let parent = match process_identity::Process::read(child.parent) {
            Some(p) => p,
            None => return false,
        };
        if parent.children() != Some(vec![child.identity.pid]) {
            return false;
        }
        child = parent;
    }
    false
}

/// Restore an unclaimed selection after failed dispatch/exec. A claimed request
/// or a changed generation is never recreated or overwritten.
pub fn rollback(paths: &CamPaths, restart: &Restart) -> Result<()> {
    let selection = match &restart.selection {
        Some(selection) => selection,
        None => return Ok(()),
    };
    let store = AgentStore::new(paths.agents());
    store.transaction(|records| {
        let record = match records.iter_mut().find(|r| r.id() == Some(&restart.id)) {
            Some(record) => record,
            None => return Ok(()),
        };
        match read_request_bytes(paths, &restart.id) {
            Ok(bytes) if bytes == selection.request => {}
            _ => return Ok(()),
        }
        let committed = crate::management::same_launch(record, &selection.published)
            && own(record, &restart.generation)
            && record
                .get("runtime")
                .map(|r| r["manual_launcher"] == "starting")
                .unwrap_or(false);
        let uncommitted = crate::management::same_launch(record, &selection.before)
            && record.get("runtime") == selection.before.get("runtime")
            && ["status", "state", "phase"]
                .iter()
                .all(|k| record.get(k) == selection.before.get(k));
        if !committed && !uncommitted {
            return Ok(());
        }
        if let Some(previous) = &selection.previous {
            file::atomic_write(&request_path(paths, &restart.id), previous)?;
            if committed {
                let mut fields = record.fields().clone();
                undo_fields(
                    &mut fields,
                    selection.before.fields(),
                    selection.published.fields(),
                );
                *record = AgentRecord::new(cam_json::UnixValue::Object(fields))?;
            }
        } else if uncommitted && !committed {
            clear_request(paths, &restart.id, &restart.generation);
        } else {
            let mut request = read_request(paths, &restart.id)?;
            request.options.tool_launcher = "manual".into();
            file::atomic_write(
                &request_path(paths, &restart.id),
                &serde_json::to_vec(&request)
                    .map_err(|_| invalid("Cannot serialize launch request"))?,
            )?;
            let mut runtime = record.get("runtime").cloned().unwrap();
            runtime["manual_launcher"] = (json!("waiting")).into();
            record.merge_unix(
                cam_json::unix_json!({"runtime":runtime})
                    .as_object()
                    .unwrap(),
            );
        }
        Ok(())
    })
}

pub async fn restore(
    paths: &CamPaths,
    context: &Context,
    explicit: bool,
    executable: &Path,
) -> Result<Restart> {
    if !context.inside_pane_zero && !explicit {
        return Err(invalid(
            "Run launcher in pane 0; otherwise supply --agent ID",
        ));
    }
    let id = context
        .record
        .id()
        .ok_or_else(|| invalid("Agent id missing"))?;
    let store = AgentStore::new(paths.agents());
    let _operation = file::lock_cancellable(
        &paths
            .cam_dir
            .join("pids")
            .join(format!("{id}.operation.lock")),
    )
    .await?;
    let current = store
        .get(id)?
        .filter(|r| {
            crate::management::same_launch(r, &context.record)
                && ["tmux_socket", "tmux_bin"]
                    .iter()
                    .all(|k| r.get(k) == context.record.get(k))
        })
        .ok_or_else(|| invalid("Agent launch changed; inspect it again before restoring"))?;
    if !context.tmux.exists().await {
        return Err(invalid("Agent tmux is unavailable"));
    }
    let waiting = manual_waiting(paths, &current);
    if !waiting && !retryable(paths, &current) {
        return Err(invalid(
            "Agent has an active or unresolved launch; inspect it before restoring",
        ));
    }
    if !empty_shell(context).await {
        return Err(invalid(
            "Pane 0 is not a verified empty shell; no tool started",
        ));
    }
    let previous = if waiting {
        Some(read_request_bytes(paths, id)?)
    } else {
        None
    };
    let mut request = match &previous {
        Some(bytes) => request::decode(
            cam_json::UnixValue::parse(bytes).map_err(|_| invalid("Invalid launch request"))?,
        )?,
        None => Request {
            options: RunOptions::from_record(&current)?,
            launch_id: uuid::Uuid::new_v4().simple().to_string(),
        },
    };
    request.options.tool_launcher = "auto".into();
    request.options.validate_replay(&current)?;
    if waiting && current.text("launch_id") != Some(&request.launch_id) {
        return Err(invalid(
            "Manual request generation changed; no tool started",
        ));
    }
    // A legacy monitor/proxy must still be verified against its old record.
    // Do not publish native ownership before this cleanup succeeds.
    if !waiting {
        monitor::stop(paths, &current).await?;
        crate::api::process::stop_owned(paths, &current).await?;
    }
    let bytes =
        serde_json::to_vec(&request).map_err(|_| invalid("Cannot serialize launch request"))?;
    let mut restart = Restart {
        id: id.into(),
        generation: request.launch_id.clone(),
        inside_pane_zero: context.inside_pane_zero,
        fresh: !waiting,
        selection: None,
    };
    let published = store.transaction(|records| {
        let record = records
            .iter_mut()
            .find(|r| **r == current)
            .ok_or_else(|| invalid("Agent changed while restoring; no tool started"))?;
        if waiting && !manual_waiting(paths, record) {
            return Err(invalid("Manual request changed; no tool started"));
        }
        if let Some(previous) = &previous {
            if read_request_bytes(paths, id)? != *previous {
                return Err(invalid("Manual request changed; no tool started"));
            }
        }
        if !waiting && !retryable(paths, record) {
            return Err(invalid("Agent launch is unresolved; no tool started"));
        }
        let before = record.clone();
        file::atomic_write(&request_path(paths, id), &bytes)?;
        let mut runtime = record
            .get("runtime")
            .cloned()
            .unwrap_or_else(|| (json!({})).into());
        runtime["engine"] = (json!(ENGINE)).into();
        runtime["preparing"] = (json!(true)).into();
        // The selected transport uses auto; the saved user selection stays
        // manual so reboot preserves the reference's explicit wait policy.
        runtime["launcher_mode"] = (json!("manual")).into();
        runtime["custom_launch"]["tool_launcher"] = (json!("manual")).into();
        runtime["manual_launcher"] = (json!("starting")).into();
        if !waiting {
            runtime["worker_pid"] = (Value::Null).into();
            runtime["worker_identity"] = (Value::Null).into();
            runtime["custom_launch"]["exit_status_path"] = cam_json::unix_json!(UnixPath::from(
                exit_status_path(paths, id, &request.launch_id)
            ));
            let mut task = record
                .get("task")
                .cloned()
                .unwrap_or_else(|| (json!({})).into());
            task["prompt"] = (json!("")).into();
            if let Some(task) = task.as_object_mut() {
                task.remove(b"tool_session_id".as_slice());
            }
            record.merge_unix(
                cam_json::unix_json!({"session_id":"","session_path":null,"session_binding":null})
                    .as_object()
                    .unwrap(),
            );
            record.merge_unix(
                cam_json::unix_json!({
                    "status":"alive", "state":"running", "phase":"initializing", "pid":null,
                    "launch_id":request.launch_id, "exit_reason":null, "completed_at":null,
                    "task":task, "screen_fallback":null
                })
                .as_object()
                .unwrap(),
            );
        }
        record.merge_unix(
            cam_json::unix_json!({"runtime":runtime, "started_at":now()})
                .as_object()
                .unwrap(),
        );
        restart.selection = Some(Selection {
            before,
            published: record.clone(),
            previous: previous.clone(),
            request: bytes.clone(),
        });
        Ok(())
    });
    if let Err(error) = published {
        let _ = rollback(paths, &restart);
        return Err(error);
    }
    if !context.inside_pane_zero {
        let command = vec![
            executable.to_string_lossy().into_owned(),
            "_launch_worker".into(),
            id.into(),
        ];
        // A failed Enter may have left our previous worker text on this
        // verified shell's input line. Clear it before pasting a fresh command.
        let dispatch = async {
            context.tmux.key("C-u").await?;
            context.tmux.start_command(&command).await
        }
        .await;
        if dispatch.is_err() {
            rollback(paths, &restart)?;
            return Err(invalid(
                "Could not dispatch launcher worker; inspect the pane before retrying",
            ));
        }
    }
    Ok(restart)
}

#[cfg(test)]
mod tests {
    use super::*;
    use cam_json::unix_json as json;
    #[test]
    fn rollback_preserves_raw_concurrent_metadata() {
        use cam_json::UnixValue;
        let before=UnixValue::parse(br#"{"runtime":{"manual_launcher":"waiting","opaque":{"\udcff":"\ud800"}},"task":{"tags":["\udcff"]}}"#).unwrap();
        let mut published = before.clone();
        published["runtime"]["manual_launcher"] = json!("starting");
        let mut current = published.clone();
        current["runtime"]["concurrent"] = UnixValue::parse(br#"{"\udc80":"\udcff"}"#).unwrap();
        let concurrent = current["runtime"]["concurrent"].clone();
        undo_fields(
            current.as_object_mut().unwrap(),
            before.as_object().unwrap(),
            published.as_object().unwrap(),
        );
        assert_eq!(current["runtime"]["manual_launcher"], "waiting");
        assert_eq!(current["runtime"]["opaque"], before["runtime"]["opaque"]);
        assert_eq!(current["task"], before["task"]);
        assert_eq!(current["runtime"]["concurrent"], concurrent);
    }
    #[test]
    fn rollback_keeps_concurrent_fields_and_removes_only_our_new_values() {
        let before = json!({"runtime":{"manual_launcher":"waiting","custom_launch":{"tool_launcher":"manual"}},"started_at":"before","task":{"tags":["old"]}});
        let published = json!({"runtime":{"manual_launcher":"starting","engine":ENGINE,"custom_launch":{"tool_launcher":"auto"}},"started_at":"after","task":{"tags":["old"]}});
        let mut current = published.clone();
        current["runtime"]["custom_launch"]["extension"] = json!(true);
        current["runtime"]["engine"] = json!("concurrent-value");
        current["task"]["tags"] = json!(["new"]);
        undo_fields(
            current.as_object_mut().unwrap(),
            before.as_object().unwrap(),
            published.as_object().unwrap(),
        );
        assert_eq!(current["runtime"]["manual_launcher"], "waiting");
        assert_eq!(
            current["runtime"]["custom_launch"]["tool_launcher"],
            "manual"
        );
        assert_eq!(current["runtime"]["custom_launch"]["extension"], true);
        assert_eq!(current["runtime"]["engine"], "concurrent-value");
        assert_eq!(current["task"]["tags"], json!(["new"]));
        assert_eq!(current["started_at"], "before");
        let mut exact = published.clone();
        undo_fields(
            exact.as_object_mut().unwrap(),
            before.as_object().unwrap(),
            published.as_object().unwrap(),
        );
        assert_eq!(exact, before);
    }
}

fn string(value: &cam_json::UnixValue) -> String {
    value.as_str().map(str::to_owned).unwrap_or_else(|| {
        if value.is_null() {
            "None".into()
        } else {
            value.to_string()
        }
    })
}

pub fn format_inspection(report: &cam_json::UnixValue, retryable: bool) -> UnixText {
    let phase = report["phase"]
        .as_str()
        .filter(|s| !s.is_empty())
        .map(|s| format!("/{s}"))
        .unwrap_or_default();
    let field = |key: &str| {
        report[key]
            .as_text()
            .cloned()
            .unwrap_or_else(|| string(&report[key]).into())
    };
    let mut out = UnixText::from("Agent: ");
    out.push_text(&field("name"));
    out.push_str(&format!(" ({})\nTool:  ", string(&report["agent"])));
    out.push_text(&field("tool"));
    out.push_str("\nPath:  ");
    out.push_text(&field("path"));
    out.push_str(&format!(
        "\nStatus: {}/{}{}\n",
        string(&report["status"]),
        string(&report["state"]),
        phase
    ));
    for name in ["self", "battach", "ssh", "qsub", "local"] {
        let step = &report["steps"][name];
        let jobs = step["jobs"]
            .as_array()
            .map(|jobs| {
                jobs.iter()
                    .map(|j| format!("job {} on {}", string(&j["job_id"]), string(&j["host"])))
                    .collect::<Vec<_>>()
                    .join("; ")
            })
            .unwrap_or_default();
        let hosts = step["hosts"]
            .as_array()
            .map(|hosts| hosts.iter().map(string).collect::<Vec<_>>().join(", "))
            .unwrap_or_default();
        let detail = if !jobs.is_empty() {
            jobs
        } else if !hosts.is_empty() {
            hosts
        } else {
            step["allocation"]["job_id"]
                .as_str()
                .or_else(|| step["queue"].as_str())
                .unwrap_or("")
                .into()
        };
        out.push_str(&format!(
            "{name:<8} {:<12} {detail}\n",
            string(&step["status"])
        ));
    }
    out.push_str(&format!(
        "battach tool probe and SSH connection: not checked\nqsub project: {}\n",
        string(&report["steps"]["qsub"]["project_status"])
    ));
    for skipped in report["steps"]["battach"]["skipped_jobs"]
        .as_array()
        .into_iter()
        .flatten()
    {
        out.push_str(&format!(
            "battach skipped job {}: {}; requires Rocky Linux 8.9 / glibc 2.28\n",
            string(&skipped["job_id"]),
            string(&skipped["application"])
        ));
    }
    out.push_str(if report["manual_waiting"]==true || retryable {
        "\nRestore this tool in pane 0: camc launcher\nSaved settings are reused through the auto launcher chain.\n"
    } else {"\nInspection only while the tool is active. Stop the tool before restoring pane 0.\n"});
    out
}
