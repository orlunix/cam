//! Bundled maintenance data. Inventory is read-only; installers receive paths
//! explicitly and never read a different installed copy or execute Python.
use crate::{
    adapter::{Adapter, ADAPTER_ASSETS},
    file, info,
    paths::CamPaths,
    record::AgentRecord,
    Result,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs::{self, OpenOptions},
    io::Write,
    os::unix::{ffi::OsStrExt, fs::OpenOptionsExt},
    path::{Component, Path, PathBuf},
    sync::OnceLock,
};

include!(concat!(env!("OUT_DIR"), "/skill_assets.rs"));

fn policy() -> &'static Value {
    static POLICY: OnceLock<Value> = OnceLock::new();
    POLICY.get_or_init(|| {
        serde_json::from_str(include_str!("../assets/maintenance-policy.json"))
            .expect("embedded maintenance policy")
    })
}
pub fn source_version() -> &'static str {
    policy()["source_version"].as_str().unwrap()
}
pub fn source_build() -> &'static str {
    policy()["source_build"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or("dev")
}
pub fn tmux_config(paths: &CamPaths) -> Result<PathBuf> {
    let path = paths.cam_dir.join("configs/tmux.conf");
    file::atomic_write(&path, policy()["tmux_config"].as_str().unwrap().as_bytes())?;
    Ok(path)
}
#[derive(Default)]
pub struct TmuxRefresh {
    pub reloaded: usize,
    pub failed: usize,
    pub skipped: usize,
}
pub async fn refresh_tmux(
    paths: &CamPaths,
    records: &[AgentRecord],
) -> Result<(PathBuf, TmuxRefresh)> {
    let config = tmux_config(paths)?;
    let host = info::hostname()?;
    let mut report = TmuxRefresh::default();
    for record in records {
        let socket = record.text("tmux_socket").filter(|s| !s.is_empty());
        if !info::same_host(record.text("hostname"), &host) || socket.is_none() {
            report.skipped += 1;
            continue;
        }
        let program = record
            .text("tmux_bin")
            .filter(|s| !s.is_empty())
            .unwrap_or("tmux");
        let args = vec![
            "-S".into(),
            socket.unwrap().into(),
            "source-file".into(),
            config.as_os_str().to_owned(),
        ];
        match crate::process::run(Path::new(program), &args, std::time::Duration::from_secs(3))
            .await
        {
            Ok(output) if output.success => report.reloaded += 1,
            _ => report.failed += 1,
        }
    }
    Ok((config, report))
}

/// Match the bundled skill inventory's small frontmatter parser, including
/// folded/literal descriptions. Do not interpret arbitrary YAML or execute it.
fn description(text: &str) -> String {
    let body = match text.strip_prefix("---").and_then(|s| s.split_once("---")) {
        Some((body, _)) => body,
        None => return "(no description)".into(),
    };
    let lines = body.lines().collect::<Vec<_>>();
    let mut result = None;
    let mut i = 0;
    while i < lines.len() {
        let line = lines[i];
        i += 1;
        if line.trim().is_empty() || line.trim().starts_with('#') {
            continue;
        }
        if let Some((key, value)) = line.split_once(": ") {
            let key = key.trim();
            let value = value.trim();
            if value == ">" || value == "|" {
                let mut parts = Vec::new();
                while i < lines.len()
                    && (lines[i].trim().is_empty() || lines[i].starts_with([' ', '\t']))
                {
                    if !lines[i].trim().is_empty() {
                        parts.push(lines[i].trim());
                    }
                    i += 1;
                }
                if key == "description" && value == ">" {
                    result = Some(parts.join(" "));
                }
            } else if key == "description" {
                result = Some(value.to_owned());
            }
        }
    }
    result.unwrap_or_else(|| "(no description)".into())
}
pub fn skills() -> Vec<Value> {
    SKILL_ASSETS
        .iter()
        .map(|(name, files)| {
            let text = files
                .iter()
                .find(|(name, _)| *name == "SKILL.md")
                .map(|(_, text)| *text)
                .unwrap_or("");
            json!({"name":name,"description":description(text),"in_manifest":true})
        })
        .collect()
}

// Source resources are public text, not credential files. Preserve ordinary
// umask-based file/directory permissions and publish complete files atomically.
fn publish(path: &Path, bytes: &[u8], replace: bool) -> std::io::Result<bool> {
    let parent = path.parent().unwrap();
    fs::create_dir_all(parent)?;
    let temporary = file::sibling(path, &format!(".tmp.{}", uuid::Uuid::new_v4()));
    let result = (|| {
        let mut out = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o666)
            .open(&temporary)?;
        out.write_all(bytes)?;
        out.sync_all()?;
        if replace {
            fs::rename(&temporary, path)?;
        } else {
            match fs::hard_link(&temporary, path) {
                Ok(()) => (),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => return Ok(false),
                Err(e) => return Err(e),
            }
        }
        if let Ok(directory) = fs::File::open(parent) {
            let _ = directory.sync_all();
        }
        Ok(true)
    })();
    let _ = fs::remove_file(&temporary);
    result
}

pub fn install_configs(directory: &Path, force: bool, boot: bool) -> BTreeMap<String, String> {
    let mut results = BTreeMap::new();
    for (name, text) in ADAPTER_ASSETS
        .iter()
        .filter(|(name, _)| name.ends_with(".boot.toml") == boot)
    {
        let path = directory.join(name);
        let existed = path.exists();
        let result = if existed && !force {
            "skipped_exists".into()
        } else {
            match publish(&path, text.as_bytes(), force) {
                Ok(false) => "skipped_exists".into(),
                Ok(true) => {
                    if existed {
                        "overwritten".into()
                    } else {
                        "created".into()
                    }
                }
                Err(e) => format!("error:{e}"),
            }
        };
        results.insert((*name).into(), result);
    }
    results
}

fn install_one(name: &str, files: &[(&str, &str)], directory: &Path, force: bool) -> String {
    let root = directory.join(name);
    let existed = root.exists();
    if existed && !force {
        return "skipped_exists".into();
    }
    let result = (|| -> std::io::Result<()> {
        if force
            && fs::symlink_metadata(&root)
                .map(|m| m.file_type().is_symlink())
                .unwrap_or(false)
        {
            fs::remove_file(&root)?;
        }
        fs::create_dir_all(&root)?;
        for (relative, text) in files {
            let relative = Path::new(relative);
            if relative.is_absolute()
                || relative
                    .components()
                    .any(|c| !matches!(c, Component::Normal(_)))
            {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::InvalidInput,
                    "Invalid embedded skill path",
                ));
            }
            publish(&root.join(relative), text.as_bytes(), true)?;
        }
        Ok(())
    })();
    match result {
        Ok(()) => {
            if existed {
                "overwritten".into()
            } else {
                "created".into()
            }
        }
        Err(e) => format!("error:{e}"),
    }
}

/// Serialize native installers for the same public directory using a private
/// per-user sidecar. Contention remains cancellable in a foreground worker.
pub struct SkillInstaller {
    directory: PathBuf,
    _lock: fs::File,
}
impl SkillInstaller {
    pub fn install(self, force: bool) -> BTreeMap<String, String> {
        SKILL_ASSETS
            .iter()
            .map(|(name, files)| {
                (
                    (*name).into(),
                    install_one(name, files, &self.directory, force),
                )
            })
            .collect()
    }
}
pub async fn prepare_skills(
    paths: &CamPaths,
    workdir: &Path,
    config_dir: &str,
) -> Result<SkillInstaller> {
    let directory = workdir.join(config_dir).join("skills");
    let canonical = fs::canonicalize(&directory).unwrap_or_else(|_| {
        fs::canonicalize(workdir)
            .unwrap_or_else(|_| workdir.into())
            .join(config_dir)
            .join("skills")
    });
    let lock = paths.cam_dir.join("pids").join(format!(
        "skills-{:x}.lock",
        Sha256::digest(canonical.as_os_str().as_bytes())
    ));
    Ok(SkillInstaller {
        directory,
        _lock: file::lock_cancellable(&lock).await?,
    })
}
pub async fn install_skills(
    paths: &CamPaths,
    workdir: &Path,
    config_dir: &str,
    force: bool,
) -> BTreeMap<String, String> {
    match prepare_skills(paths, workdir, config_dir).await {
        Ok(installer) => installer.install(force),
        Err(e) => SKILL_ASSETS
            .iter()
            .map(|(name, _)| ((*name).into(), format!("error:{e}")))
            .collect(),
    }
}

pub async fn refresh_local_skills(paths: &CamPaths, records: &[AgentRecord]) -> Result<usize> {
    let host = info::hostname()?;
    let mut refreshed = 0;
    for record in records {
        if !info::same_host(record.text("hostname"), &host) {
            continue;
        }
        let workdir = match record
            .session_field("context_path")
            .and_then(|value| value.as_str())
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
        {
            Some(path) if path.is_dir() => path,
            _ => continue,
        };
        let tool = record
            .task_field("tool")
            .and_then(|value| value.as_str())
            .unwrap_or("claude");
        match Adapter::load(tool, &paths.cam_dir.join("configs"), false) {
            Ok(Some(adapter)) => {
                let _ = install_skills(paths, &workdir, adapter.config_dir(), true).await;
                refreshed += 1;
            }
            Ok(None) => (),
            Err(error) => eprintln!(
                "heal: skills refresh failed for {}: {error}",
                record.id().unwrap_or("")
            ),
        }
    }
    Ok(refreshed)
}
