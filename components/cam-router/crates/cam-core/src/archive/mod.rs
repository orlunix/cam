//! Native camc-archive/1 bundles. Readers never extract files to the host.
mod storage;
pub mod transcript;
use crate::{
    events::EventStore, file, info, io_error, legacy_json, paths::CamPaths, record::AgentRecord,
    sessions, store::AgentStore, terminal::Tmux, Error, Result,
};
use cam_json::{unix_json as json, UnixText, UnixValue as Value};
use chrono::{DateTime, SecondsFormat, Utc};
use flate2::{write::GzEncoder, Compression};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::Write,
    os::unix::fs::OpenOptionsExt,
    path::{Component, Path, PathBuf},
};
pub use storage::{files, metadata, read_member, resolve, resolve_os};

#[derive(Default)]
pub struct Options {
    pub output: Option<PathBuf>,
    pub session_id: Option<String>,
}
pub struct Created {
    pub path: PathBuf,
    pub manifest: Value,
    pub member_count: usize,
    pub warnings: Vec<String>,
}
fn invalid(message: impl Into<String>) -> Error {
    Error::InvalidInput(message.into())
}
fn component(value: &str) -> bool {
    !value.is_empty()
        && !value.contains('\0')
        && Path::new(value).components().count() == 1
        && matches!(
            Path::new(value).components().next(),
            Some(Component::Normal(_))
        )
}
fn field<'a>(record: &'a AgentRecord, key: &str) -> &'a str {
    record
        .session_field(key)
        .and_then(|value| value.as_str())
        .unwrap_or("")
}
pub fn default_directory(paths: &CamPaths) -> PathBuf {
    paths.cam_dir.join("archives")
}

pub fn list(directory: &Path) -> Result<Vec<Value>> {
    let mut rows = Vec::new();
    for path in files(directory)? {
        let (manifest, summary) = metadata(&path)?;
        let Some(manifest)=manifest else {continue;};
        if !manifest.is_object() {
            return Err(invalid(format!(
                "Invalid MANIFEST.json in {}",
                path.display()
            )));
        }
        let totals = summary.as_ref().map(|summary| &summary["totals"]);
        rows.push(json!({"file":UnixText::from_os(path.file_name().unwrap()),
            "id":manifest.get("agent_id").cloned().unwrap_or(json!("")),
            "name":manifest.get("agent_name").cloned().unwrap_or(json!("")),
            "sid":transcript::truncate(manifest["session_id"].as_str().unwrap_or(""),8),
            "created":transcript::truncate(manifest["created_at"].as_str().unwrap_or(""),19).replace('T'," "),
            "turns":totals.and_then(|t|t.get("prompts")).cloned().unwrap_or(json!(0)),
            "tools":totals.and_then(|t|t.get("tool_uses")).cloned().unwrap_or(json!(0)),
            "size":path.metadata().map_err(|e|io_error(&path,e))?.len()}));
    }
    rows.sort_by(|a, b| b["created"].as_str().cmp(&a["created"].as_str()));
    Ok(rows)
}
pub fn filter_turns(
    summary: &Value,
    search: Option<&str>,
    tools: Option<&str>,
    limit: i64,
) -> Vec<Value> {
    filter_turns_text(
        summary,
        search.map(UnixText::from).as_ref(),
        tools.map(UnixText::from).as_ref(),
        limit,
    )
}
pub fn filter_turns_text(
    summary: &Value,
    search: Option<&UnixText>,
    tools: Option<&UnixText>,
    limit: i64,
) -> Vec<Value> {
    let needle = search.filter(|s| !s.is_empty()).map(|s| s.to_lowercase());
    let tools = tools.filter(|s| !s.is_empty()).map(|tools| {
        tools
            .split(",")
            .into_iter()
            .map(|s| transcript::trim_text(&s))
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
    });
    let mut turns = summary["turns"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|turn| {
            needle
                .as_ref()
                .map(|needle| {
                    turn["prompt"]
                        .as_text()
                        .cloned()
                        .unwrap_or_default()
                        .to_lowercase()
                        .contains(needle)
                })
                .unwrap_or(true)
                && tools
                    .as_ref()
                    .map(|tools| {
                        turn["tools"].as_array().into_iter().flatten().any(|tool| {
                            tool.as_text()
                                .map(|tool| tools.contains(&tool))
                                .unwrap_or(false)
                        })
                    })
                    .unwrap_or(true)
        })
        .cloned()
        .collect::<Vec<_>>();
    if limit > 0 {
        let keep = turns.len().saturating_sub(limit as usize);
        turns = turns.split_off(keep);
    }
    turns
}
pub async fn create(paths: &CamPaths, reference: &str, options: &Options) -> Result<Created> {
    create_text(paths, &reference.into(), options).await
}
pub async fn create_text(
    paths: &CamPaths,
    reference: &UnixText,
    options: &Options,
) -> Result<Created> {
    create_at_text(paths, reference, options, Utc::now()).await
}
pub async fn create_at(
    paths: &CamPaths,
    reference: &str,
    options: &Options,
    now: DateTime<Utc>,
) -> Result<Created> {
    create_at_text(paths, &reference.into(), options, now).await
}
async fn create_at_text(
    paths: &CamPaths,
    reference: &UnixText,
    options: &Options,
    now: DateTime<Utc>,
) -> Result<Created> {
    let store = AgentStore::new(paths.agents());
    let observed = store
        .get_text(reference)?
        .ok_or_else(|| invalid("Agent not found"))?;
    let id = observed.id().unwrap();
    if !component(id) {
        return Err(invalid("Invalid archive agent id"));
    }
    let _operation = file::lock_cancellable(
        &paths
            .cam_dir
            .join("pids")
            .join(format!("{id}.operation.lock")),
    )
    .await?;
    let record = store
        .get(id)?
        .filter(|record| record.text("launch_id") == observed.text("launch_id"))
        .ok_or_else(|| invalid("Agent launch changed while archiving"))?;
    snapshot(paths, &record, options, now).await
}

fn value_path(value: Option<&Value>) -> Result<Option<PathBuf>> {
    value
        .and_then(Value::as_text)
        .map(UnixText::to_os_string)
        .transpose()
        .map(|path| path.map(PathBuf::from))
        .map_err(|_| invalid("Invalid archive filesystem path"))
}
fn project_paths(paths: &CamPaths, record: &AgentRecord, workdir: &Path) -> Result<Vec<PathBuf>> {
    let names = sessions::project_dirs(&paths.home, workdir)
        .into_iter()
        .filter_map(|path| path.file_name().map(|s| s.to_owned()))
        .collect::<Vec<_>>();
    let mut homes = Vec::<PathBuf>::new();
    if let Some(runtime) = record.get("runtime") {
        if let Some(path) = value_path(runtime["storage"]["overlay"].get("path"))? {
            homes.push(path);
        }
        for entry in crate::adapter::os_strings(runtime["custom_launch"].get("tool_env"))? {
            use std::os::unix::ffi::OsStrExt;
            if let Some(path) = entry
                .as_os_str()
                .as_bytes()
                .strip_prefix(b"CLAUDE_CONFIG_DIR=")
                .filter(|s| !s.is_empty())
            {
                homes.push(std::ffi::OsStr::from_bytes(path).into());
            }
        }
    }
    if record
        .get("api")
        .and_then(|api| api["name"].as_str())
        .filter(|s| !s.is_empty())
        .is_some()
    {
        homes.push(paths.cam_dir.join("claude-api"));
    }
    if let Some(path) = value_path(
        record
            .get("runtime")
            .and_then(|runtime| runtime["storage"].get("shared_home")),
    )? {
        homes.push(path.into());
    }
    homes.push(paths.home.join(".claude"));
    let mut result = Vec::new();
    for home in homes {
        for name in &names {
            let path = home.join("projects").join(name);
            if !result.contains(&path) {
                result.push(path);
            }
        }
    }
    Ok(result)
}
fn add_tree(path: &Path, relative: &Path, members: &mut Vec<(PathBuf, Vec<u8>)>) {
    let Ok(entries)=fs::read_dir(path) else {return;};
    let mut entries = entries.flatten().collect::<Vec<_>>();
    entries.sort_by_key(|entry| entry.file_name());
    for entry in entries {
        let relative = relative.join(entry.file_name());
        let full = entry.path();
        if entry.file_type().map(|kind| kind.is_dir()).unwrap_or(false) {
            add_tree(&full, &relative, members);
        } else if full.is_file() {
            if let Ok(bytes) = fs::read(&full) {
                members.push((relative, bytes));
            }
        }
    }
}
/// Caller holds the same lifecycle operation lock used by run/reboot/remove.
pub(crate) async fn snapshot(
    paths: &CamPaths,
    record: &AgentRecord,
    options: &Options,
    now: DateTime<Utc>,
) -> Result<Created> {
    if !info::same_host(record.text("hostname"), &info::hostname()?) {
        return Err(invalid("Archive must run on the agent's owning Node"));
    }
    let id = record.id().unwrap();
    if !component(id) {
        return Err(invalid("Invalid archive agent id"));
    }
    let name = record
        .name_text()
        .filter(|s| !s.is_empty())
        .cloned()
        .unwrap_or_else(|| id.into());
    let tool = record
        .task_field("tool")
        .and_then(|value| value.as_str())
        .unwrap_or("");
    let workdir = value_path(record.session_field("context_path"))?.unwrap_or_default();
    let session = field(record, "tmux_session");
    let tmux = if session.is_empty() {
        None
    } else {
        Tmux::for_record(Some(record), paths, session, "tmux".into()).ok()
    };
    let live = if let Some(tmux) = &tmux {
        tmux.exists().await
    } else {
        false
    };
    let mut warnings = Vec::new();
    let mut sid = record.text("session_id").unwrap_or("").trim().to_owned();
    if let Some(override_id) = options.session_id.as_deref().filter(|s| !s.is_empty()) {
        sid = override_id.into();
    } else if tool == "claude"
        && (sid.is_empty() || sid == format!("{id}-0000-0000-0000-000000000000"))
    {
        sid = sessions::claude_discover(paths, record, tmux.as_ref().filter(|_| live)).await;
        if record.text("session_id").unwrap_or("").is_empty() && !sid.is_empty() {
            AgentStore::new(paths.agents()).transaction(|records| {
                if let Some(current) = records.iter_mut().find(|r| {
                    r.id() == Some(id)
                        && r.text("launch_id") == record.text("launch_id")
                        && r.text("started_at") == record.text("started_at")
                        && r.text("session_id").unwrap_or("").is_empty()
                }) {
                    current.merge_unix(
                        cam_json::unix_json!({"session_id":sid})
                            .as_object()
                            .unwrap(),
                    );
                }
                Ok(())
            })?;
        }
    }
    if !sid.is_empty() && !component(&sid) {
        return Err(invalid("Invalid archive session id"));
    }
    let mut members: Vec<(PathBuf, Vec<u8>)> = vec![(
        "agent.json".into(),
        legacy_json::pretty_sorted(record).into_bytes(),
    )];
    match EventStore::new(paths.events()).read(Some(id), None, 10_000_000) {
        Ok(events) if !events.is_empty() => {
            let mut bytes = Vec::new();
            for event in events {
                serde_json::to_writer(&mut bytes, &event)
                    .map_err(|_| invalid("Cannot encode archive events"))?;
                bytes.push(b'\n');
            }
            members.push(("events.jsonl".into(), bytes));
        }
        Err(error) => warnings.push(format!("events read failed: {error}")),
        _ => (),
    }
    for suffix in ["log", "stderr"] {
        let name = format!("monitor-{id}.{suffix}");
        if let Ok(bytes) = fs::read(paths.cam_dir.join("logs").join(&name)) {
            members.push((name.into(), bytes));
        }
    }
    if live {
        if let Some(tmux) = &tmux {
            match tmux.capture(10_000, false).await {
                Ok(capture) if !capture.is_empty() => {
                    members.push(("capture.txt".into(), capture.into_bytes()))
                }
                Err(error) => warnings.push(format!("capture failed: {error}")),
                _ => (),
            }
        }
    }
    if tool == "claude" && !sid.is_empty() && !workdir.as_os_str().is_empty() {
        let projects = project_paths(paths, record, &workdir)?;
        let directory = projects
            .iter()
            .find(|path| path.join(format!("{sid}.jsonl")).is_file())
            .or_else(|| projects.iter().find(|path| path.is_dir()));
        if let Some(directory) = directory {
            let transcript = directory.join(format!("{sid}.jsonl"));
            let mut pending_summary = None;
            if let Ok(bytes) = fs::read(&transcript) {
                if !bytes.is_empty() {
                    let mut summary = transcript::summarize(&bytes);
                    summary["source_jsonl"] = json!(UnixText::from_os(transcript.as_os_str()));
                    pending_summary = Some(
                        serde_json::to_vec_pretty(&summary)
                            .map_err(|_| invalid("Cannot encode archive summary"))?,
                    );
                }
                members.push(("claude/session.jsonl".into(), bytes));
            } else {
                warnings.push(format!(
                    "No transcript at {} — Claude may have never written one",
                    transcript.display()
                ));
            }
            let tree = directory.join(&sid);
            if tree.is_dir() {
                add_tree(&tree, Path::new("claude/session-dir"), &mut members);
            }
            if let Some(summary) = pending_summary {
                members.push(("summary.json".into(), summary));
            }
        } else {
            warnings.push(format!(
                "No Claude projects dir for {} — skipping Claude transcript",
                workdir.display()
            ));
        }
    } else if tool == "codex" {
        let path = value_path(record.session_field("session_path"))?.unwrap_or_default();
        if sid.is_empty() || path.as_os_str().is_empty() {
            warnings.push("Codex session is not bound; archive will omit Codex transcript".into());
        } else {
            if sessions::codex_metadata(&path, &workdir, Some(&sid), None).is_some() {
                if let Ok(bytes) = fs::read(&path) {
                    members.push(("codex/session.jsonl".into(), bytes));
                }
            } else {
                warnings.push("Codex rollout binding is invalid; skipping Codex transcript".into());
            }
        }
    }
    let manifest = json!({"schema":"camc-archive/1","agent_id":id,"agent_name":name,"session_id":if sid.is_empty(){Value::Null}else{json!(sid)},
        "hostname":info::hostname()?,"camc_version":crate::resources::source_version(),"created_at":now.to_rfc3339_opts(SecondsFormat::Secs,true),
        "files":members.iter().map(|(name,bytes)|json!({"path":UnixText::from_os(name.as_os_str()),"size":bytes.len(),"sha256":format!("{:x}",Sha256::digest(bytes))})).collect::<Vec<_>>()});
    let directory = options
        .output
        .clone()
        .filter(|path| !path.as_os_str().is_empty())
        .unwrap_or_else(|| default_directory(paths));
    ensure_directory(&directory, 0)?;
    let safe_name = name
        .codepoints()
        .map(|c| {
            if char::from_u32(c)
                .map(|c| c.is_ascii_alphanumeric() || "._-".contains(c))
                .unwrap_or(false)
            {
                char::from_u32(c).unwrap()
            } else {
                '-'
            }
        })
        .collect::<String>();
    let tag = if sid.is_empty() {
        "nosid".into()
    } else {
        transcript::truncate(&sid, 8)
    };
    let filename = format!("{id}-{tag}-{}-{safe_name}", now.format("%Y%m%dT%H%M%SZ"));
    let path = write_bundle(
        &directory,
        &filename,
        &manifest,
        &members,
        now.timestamp().max(0) as u64,
    )?;
    Ok(Created {
        path,
        manifest,
        member_count: members.len(),
        warnings,
    })
}
fn ensure_directory(path: &Path, depth: usize) -> Result<()> {
    if depth > 40 {
        return Err(invalid("Archive directory symlink loop"));
    }
    if path.is_dir() {
        return Ok(());
    }
    if let Ok(link) = fs::read_link(path) {
        let target = if link.is_absolute() {
            link
        } else {
            file::parent(path).join(link)
        };
        return ensure_directory(&target, depth + 1);
    }
    fs::create_dir_all(path).map_err(|error| io_error(path, error))
}
fn write_bundle(
    directory: &Path,
    name: &str,
    manifest: &Value,
    members: &[(PathBuf, Vec<u8>)],
    now: u64,
) -> Result<PathBuf> {
    let temporary = directory.join(format!(".camc-archive-{}.partial", uuid::Uuid::new_v4()));
    struct Pending(PathBuf);
    impl Drop for Pending {
        fn drop(&mut self) {
            let _ = fs::remove_file(&self.0);
        }
    }
    let _pending = Pending(temporary.clone());
    let file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&temporary)
        .map_err(|e| io_error(&temporary, e))?;
    let mut tar = tar::Builder::new(GzEncoder::new(file, Compression::new(6)));
    let manifest = serde_json::to_vec_pretty(manifest)
        .map_err(|_| invalid("Cannot encode archive manifest"))?;
    for (path, bytes) in std::iter::once((Path::new("MANIFEST.json"), manifest.as_slice())).chain(
        members
            .iter()
            .map(|(name, bytes)| (name.as_path(), bytes.as_slice())),
    ) {
        let mut header = tar::Header::new_gnu();
        header.set_size(bytes.len() as u64);
        header.set_mode(0o644);
        header.set_mtime(now);
        header.set_cksum();
        tar.append_data(&mut header, path, bytes)
            .map_err(|e| io_error(&temporary, e))?;
    }
    let gzip = tar.into_inner().map_err(|e| io_error(&temporary, e))?;
    let mut file = gzip.finish().map_err(|e| io_error(&temporary, e))?;
    file.flush()
        .and_then(|_| file.sync_all())
        .map_err(|e| io_error(&temporary, e))?;
    // Atomic no-replace publication: snapshots made in the same second must
    // never overwrite an existing archive or follow a pre-existing symlink.
    for index in 0u64.. {
        let suffix = if index == 0 {
            String::new()
        } else {
            format!("-{index}")
        };
        let target = directory.join(format!("{name}{suffix}.tar.gz"));
        match fs::hard_link(&temporary, &target) {
            Ok(()) => return Ok(target),
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(io_error(&target, error)),
        }
    }
    unreachable!()
}

pub fn created_text(result: &Created) -> Result<String> {
    Ok(created_text_impl(result, false)?
        .as_str()
        .expect("Unicode view is Unicode")
        .to_owned())
}
pub fn created_text_raw(result: &Created) -> Result<UnixText> {
    created_text_impl(result, true)
}
fn created_text_impl(result: &Created, raw: bool) -> Result<UnixText> {
    let mut out = UnixText::default();
    for warning in &result.warnings {
        out.push_str(&format!("[archive] {warning}\n"));
    }
    out.push_str(&format!(
        "Archived agent {} (",
        result.manifest["agent_id"].as_str().unwrap_or("")
    ));
    if raw {
        out.push_text(
            &result.manifest["agent_name"]
                .as_text()
                .cloned()
                .unwrap_or_default(),
        );
    } else {
        out.push_str(result.manifest["agent_name"].as_str().unwrap_or(""));
    }
    out.push_str(") → ");
    if raw {
        out.push_text(&UnixText::from_os(result.path.as_os_str()));
    } else {
        out.push_str(&result.path.display().to_string());
    }
    out.push_str(&format!(
        "\n  session_id: {}\n  files:      {}\n  size:       {}\n",
        result.manifest["session_id"]
            .as_str()
            .unwrap_or("(not found)"),
        result.member_count,
        crate::presentation::file_size(
            result
                .path
                .metadata()
                .map_err(|e| io_error(&result.path, e))?
                .len()
        )
    ));
    Ok(out)
}
