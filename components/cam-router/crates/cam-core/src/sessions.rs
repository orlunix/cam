//! Tool session evidence for archive, monitor and legacy adoption. Codex is
//! bound only through a live pane descendant's open rollout fd, never by cwd.
use crate::{
    info,
    paths::CamPaths,
    process_identity::{Identity, Process},
    record::AgentRecord,
    store::AgentStore,
    terminal::Tmux,
    Result,
};
use cam_json::{UnixText, UnixValue as Value};
use chrono::{DateTime, Timelike, Utc};
use regex::Regex;
use std::{
    collections::BTreeSet,
    ffi::{OsStr, OsString},
    fs,
    io::{BufRead, BufReader},
    os::unix::ffi::OsStrExt,
    path::{Path, PathBuf},
    sync::OnceLock,
};

pub fn valid_uuid(value: &str) -> bool {
    static PATTERN: OnceLock<Regex> = OnceLock::new();
    PATTERN
        .get_or_init(|| {
            Regex::new(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$").unwrap()
        })
        .is_match(value)
}
pub fn from_argv(argv: &[String]) -> Option<String> {
    for (index, arg) in argv.iter().enumerate() {
        let value = arg
            .strip_prefix("--session-id=")
            .or_else(|| arg.strip_prefix("--resume="))
            .or_else(|| {
                matches!(arg.as_str(), "--session-id" | "--resume")
                    .then(|| argv.get(index + 1).map(String::as_str))
                    .flatten()
            });
        if let Some(value) = value.filter(|s| valid_uuid(s)) {
            return Some(value.into());
        }
    }
    None
}
pub fn project_dirs(home: &Path, workdir: &Path) -> Vec<PathBuf> {
    let bytes = workdir.as_os_str().as_bytes();
    let first = bytes.iter().position(|b| *b != b'/').unwrap_or(bytes.len());
    let last = bytes
        .iter()
        .rposition(|b| *b != b'/')
        .map(|n| n + 1)
        .unwrap_or(first);
    let workdir = &bytes[first..last];
    let mut result = Vec::new();
    for separators in [b"/._".as_slice(), b"/.", b"/"] {
        let mut encoded = vec![b'-'];
        encoded.extend(
            workdir
                .iter()
                .map(|b| if separators.contains(b) { b'-' } else { *b }),
        );
        let path = home
            .join(".claude/projects")
            .join(OsStr::from_bytes(&encoded));
        if !result.contains(&path) {
            result.push(path);
        }
    }
    result
}
fn environment(pid: u32) -> std::collections::BTreeMap<OsString, OsString> {
    let bytes = fs::read(format!("/proc/{pid}/environ")).unwrap_or_default();
    bytes
        .split(|b| *b == 0)
        .filter_map(|entry| {
            let at = entry.iter().position(|b| *b == b'=')?;
            Some((
                OsStr::from_bytes(&entry[..at]).to_owned(),
                OsStr::from_bytes(&entry[at + 1..]).to_owned(),
            ))
        })
        .collect()
}
pub async fn processes(tmux: &Tmux, tool: &str) -> Vec<Process> {
    let mut result = Vec::new();
    let mut seen = BTreeSet::new();
    let mut pending = tmux
        .pane_process()
        .await
        .ok()
        .flatten()
        .into_iter()
        .map(|pid| (pid, 0))
        .collect::<Vec<_>>();
    while let Some((pid, depth)) = pending.pop() {
        if seen.len() >= 128 || !seen.insert(pid) {
            continue;
        }
        if let Some(process) = Process::read(pid) {
            if process.is_tool(tool) {
                result.push(process.clone());
            }
            if depth < 8 {
                if let Some(children) = process.children() {
                    pending.extend(children.into_iter().map(|child| (child, depth + 1)));
                }
            }
        }
    }
    result.sort_by_key(|process| process.identity.pid);
    result
}
fn fd_paths(process: &Process) -> Vec<PathBuf> {
    if !process.identity.alive() {
        return Vec::new();
    }
    fs::read_dir(format!("/proc/{}/fd", process.identity.pid))
        .ok()
        .into_iter()
        .flatten()
        .filter_map(|entry| fs::read_link(entry.ok()?.path()).ok())
        .collect()
}
pub fn claude_from_process(process: &Process) -> Option<String> {
    if !process.is_tool("claude") || !process.identity.alive() {
        return None;
    }
    if let Some(id) = from_argv(&process.argv) {
        return Some(id);
    }
    static TASK: OnceLock<Regex> = OnceLock::new();
    let pattern = TASK.get_or_init(|| {
        Regex::new(r"\.claude/tasks/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
            .unwrap()
    });
    for path in fd_paths(process) {
        if let Some(found) = pattern.captures(&path.to_string_lossy()) {
            return Some(found[1].into());
        }
    }
    None
}
fn newest(dirs: &[PathBuf], directory: bool) -> Option<String> {
    let mut best = None;
    for dir in dirs {
        if let Ok(entries) = fs::read_dir(dir) {
            for entry in entries.flatten() {
                let name = entry.file_name().to_string_lossy().into_owned();
                let id = if directory {
                    if !valid_uuid(&name) || !entry.path().is_dir() {
                        continue;
                    }
                    name
                } else {
                    match name.strip_suffix(".jsonl") {
                        Some(name) => name.into(),
                        None => continue,
                    }
                };
                if let Ok(time) = entry.metadata().and_then(|m| m.modified()) {
                    if best.as_ref().map(|(old, _)| time > *old).unwrap_or(true) {
                        best = Some((time, id));
                    }
                }
            }
        }
    }
    best.map(|(_, id)| id)
}
pub async fn claude_discover(
    paths: &CamPaths,
    record: &AgentRecord,
    tmux: Option<&Tmux>,
) -> String {
    if let Some(tmux) = tmux {
        for process in processes(tmux, "claude").await {
            if let Some(id) = claude_from_process(&process) {
                return id;
            }
        }
    }
    if let Some(id) = record
        .task_field("tool_session_id")
        .and_then(|value| value.as_str())
        .filter(|id| valid_uuid(id))
    {
        return id.into();
    }
    let mut workdirs = Vec::new();
    if let Some(tmux) = tmux {
        if let Ok(cwd) = tmux.pane_info(None, "#{pane_current_path}").await {
            if !cwd.is_empty() {
                workdirs.push(PathBuf::from(cwd));
            }
        }
    }
    if let Some(workdir) = record
        .session_field("context_path")
        .and_then(|value| value.as_text())
        .and_then(|value| value.to_os_string().ok())
    {
        let workdir = PathBuf::from(workdir);
        if !workdirs.contains(&workdir) {
            workdirs.push(workdir);
        }
    }
    for directories in [true, false] {
        for workdir in &workdirs {
            if let Some(id) = newest(&project_dirs(&paths.home, workdir), directories) {
                return id;
            }
        }
    }
    record
        .id()
        .map(|id| format!("{id}-0000-0000-0000-000000000000"))
        .unwrap_or_default()
}
pub fn timestamp(value: &str) -> Option<DateTime<Utc>> {
    let value = value.trim();
    DateTime::parse_from_rfc3339(value)
        .ok()
        .or_else(|| DateTime::parse_from_str(value, "%Y-%m-%dT%H:%M:%S%.f%z").ok())
        .and_then(|time| {
            time.with_timezone(&Utc)
                .with_nanosecond(time.nanosecond() / 1000 * 1000)
        })
}
fn real(path: &Path) -> PathBuf {
    if let Ok(path) = fs::canonicalize(path) {
        return path;
    }
    let absolute = if path.is_absolute() {
        path.to_owned()
    } else {
        std::env::current_dir().unwrap_or_default().join(path)
    };
    let mut normalized = PathBuf::new();
    for component in absolute.components() {
        match component {
            std::path::Component::CurDir => (),
            std::path::Component::ParentDir => {
                normalized.pop();
            }
            other => normalized.push(other.as_os_str()),
        }
    }
    normalized
}
pub fn codex_metadata(
    path: &Path,
    workdir: &Path,
    id: Option<&str>,
    started: Option<&str>,
) -> Option<String> {
    let name = path.file_name()?.as_bytes();
    let tail = name.strip_prefix(b"rollout-")?.strip_suffix(b".jsonl")?;
    if tail.len() < 38 {
        return None;
    }
    let candidate = std::str::from_utf8(tail.get(tail.len() - 36..)?).ok()?;
    if tail.get(tail.len() - 37) != Some(&b'-')
        || !valid_uuid(candidate)
        || id
            .filter(|s| !s.is_empty())
            .map(|id| id != candidate)
            .unwrap_or(false)
    {
        return None;
    }
    let mut line = Vec::new();
    BufReader::new(fs::File::open(path).ok()?)
        .read_until(b'\n', &mut line)
        .ok()?;
    let record = Value::parse(&line).ok()?;
    if record["type"] != "session_meta" || record["payload"]["session_id"] != candidate {
        return None;
    }
    let cwd = record["payload"]["cwd"].as_text()?.to_os_string().ok()?;
    if real(Path::new(&cwd)) != real(workdir) {
        return None;
    }
    if let Some(started) = started.filter(|s| !s.is_empty()) {
        let created = record["payload"]["timestamp"]
            .as_str()
            .filter(|s| !s.is_empty())
            .or_else(|| record["timestamp"].as_str())?;
        if timestamp(created)? < timestamp(started)? {
            return None;
        }
    }
    Some(candidate.into())
}
pub fn codex_open_rollout(
    process: &Process,
    paths: &CamPaths,
    workdir: &Path,
    started: &str,
) -> Option<(String, PathBuf)> {
    if !process.is_tool("codex") || !process.identity.alive() {
        return None;
    }
    let env = environment(process.identity.pid);
    let home = env
        .get(OsStr::new("CODEX_HOME"))
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| paths.home.join(".codex"));
    let root = real(&home.join("sessions"));
    let mut candidates = BTreeSet::new();
    for path in fd_paths(process) {
        if path.as_os_str().as_bytes().ends_with(b" (deleted)") {
            continue;
        }
        let path = real(&path);
        if !path.starts_with(&root) {
            continue;
        }
        if let Some(id) = codex_metadata(&path, workdir, None, Some(started)) {
            candidates.insert((id, path));
        }
    }
    (candidates.len() == 1)
        .then(|| candidates.into_iter().next())
        .flatten()
}
fn same(current: &AgentRecord, observed: &AgentRecord) -> bool {
    current.id() == observed.id()
        && ["launch_id", "tmux_session", "context_path", "started_at"]
            .iter()
            .all(|key| current.session_field(key) == observed.session_field(key))
        && current.task_field("tool") == observed.task_field("tool")
}
pub async fn bind_codex_once(
    paths: &CamPaths,
    observed: &AgentRecord,
    tmux: &Tmux,
) -> Result<bool> {
    if observed.task_field("tool").and_then(|value| value.as_str()) != Some("codex") {
        return Ok(false);
    }
    if !info::same_host(observed.text("hostname"), &info::hostname()?) {
        return Ok(false);
    }
    let workdir = match observed
        .session_field("context_path")
        .and_then(|value| value.as_text())
        .and_then(|value| value.to_os_string().ok())
    {
        Some(path) => PathBuf::from(path),
        None => return Ok(false),
    };
    let started = observed
        .session_field("started_at")
        .and_then(|value| value.as_str())
        .unwrap_or("");
    let mut candidates = BTreeSet::new();
    let mut identities = Vec::<Identity>::new();
    for process in processes(tmux, "codex").await {
        if let Some(candidate) = codex_open_rollout(&process, paths, &workdir, started) {
            candidates.insert(candidate);
            identities.push(process.identity);
        }
    }
    if candidates.len() != 1 {
        return Ok(false);
    }
    let (id, path) = candidates.into_iter().next().unwrap();
    AgentStore::new(paths.agents()).transaction(|records| {
        let Some(record)=records.iter_mut().find(|r|same(r,observed)) else {return Ok(false);};
        if !identities.iter().any(Identity::alive) {
            return Ok(false);
        }
        record.merge_unix(
            cam_json::unix_json!({"session_id":id,"session_path":UnixText::from_os(path.as_os_str()),"session_binding":"bound"})
                .as_object()
                .unwrap(),
        );
        Ok(true)
    })
}
pub fn unavailable(paths: &CamPaths, observed: &AgentRecord) -> Result<()> {
    AgentStore::new(paths.agents()).transaction(|records| {
        if let Some(record) = records
            .iter_mut()
            .find(|r| same(r, observed) && r.text("session_id").unwrap_or("").is_empty())
        {
            record.merge_unix(
                cam_json::unix_json!({"session_binding":"unavailable"})
                    .as_object()
                    .unwrap(),
            );
        }
        Ok(())
    })
}

pub async fn bind_until(
    paths: &CamPaths,
    id: &str,
    session: &str,
    workdir: &Path,
    started: &str,
) -> Result<bool> {
    let store = AgentStore::new(paths.agents());
    let Some(observed)=store.get(id)? else {return Ok(false);};
    if observed
        .session_field("tmux_session")
        .and_then(|value| value.as_str())
        != Some(session)
        || observed
            .session_field("context_path")
            .and_then(|value| value.as_text())
            != Some(&UnixText::from_os(workdir.as_os_str()))
        || observed
            .session_field("started_at")
            .and_then(|value| value.as_str())
            != Some(started)
    {
        return Ok(false);
    }
    let tmux = Tmux::for_record(Some(&observed), paths, session, "tmux".into())?;
    for _ in 0..120 {
        crate::process::check_cancelled()?;
        if bind_codex_once(paths, &observed, &tmux).await? {
            return Ok(true);
        }
        if !store
            .get(id)?
            .map(|record| same(&record, &observed))
            .unwrap_or(false)
        {
            return Ok(false);
        }
        tokio::time::sleep(std::time::Duration::from_millis(250)).await;
    }
    unavailable(paths, &observed)?;
    Ok(false)
}
