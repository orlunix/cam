//! Adapter-owned tool homes: private configuration, shared reusable assets.
//!
//! An inherited CODEX_HOME/PI_CODING_AGENT_DIR is never a donor. Only the
//! adapter's shared_home declaration selects the donor. All mutations stay
//! below a marked owner directory, except explicitly declared host-local paths.
use crate::{
    adapter::{self, Adapter},
    file, io_error,
    runtime::{self, Runtime},
    Error, Result,
};
use serde_json::{json, Value};
use std::{
    collections::BTreeSet,
    ffi::CString,
    fs,
    io::Write,
    os::unix::fs::{symlink, DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt},
    path::{Component, Path, PathBuf},
};

pub const MARKER: &str = ".camc-runtime-home.json";

fn invalid(message: &str) -> Error {
    Error::InvalidInput(message.into())
}
fn present(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok()
}
fn string<'a>(value: &'a Value, name: &str, default: &'a str) -> &'a str {
    value[name]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or(default)
}
fn expand(runtime: &Runtime, value: &str) -> Result<PathBuf> {
    runtime::absolute(&runtime.home_path(value))
}
fn directory(path: &Path) -> Result<()> {
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(path)
        .map_err(|e| io_error(path, e))
}
fn private_directory(path: &Path) -> Result<()> {
    directory(path)?;
    let metadata = fs::symlink_metadata(path).map_err(|e| io_error(path, e))?;
    if !metadata.is_dir() || metadata.file_type().is_symlink() {
        return Err(invalid(
            "Host-local runtime target must be a directory, not a symlink",
        ));
    }
    fs::set_permissions(path, fs::Permissions::from_mode(0o700)).map_err(|e| io_error(path, e))
}
fn owner_valid(owner: &str) -> bool {
    !owner.is_empty()
        && owner
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || c == b'_' || c == b'-')
}
fn relative_entry(value: &str) -> Result<&Path> {
    let path = Path::new(value);
    if value.is_empty()
        || path
            .components()
            .any(|p| !matches!(p, Component::Normal(_)))
    {
        return Err(invalid(
            "Runtime asset must be a relative path within its home",
        ));
    }
    Ok(path)
}
fn read_marker(path: &Path) -> Option<Value> {
    let marker = path.join(MARKER);
    if fs::symlink_metadata(&marker).ok()?.file_type().is_symlink() {
        return None;
    }
    serde_json::from_slice(&fs::read(marker).ok()?).ok()
}
// Refuse traversal through links in an owned home. Donor directories may be
// links; destination parents may not lead outside the private owner directory.
fn destination(home: &Path, relative: &str) -> Result<PathBuf> {
    let relative = relative_entry(relative)?;
    let mut parent = home.to_path_buf();
    for part in relative.parent().into_iter().flat_map(|p| p.components()) {
        parent.push(part);
        if fs::symlink_metadata(&parent)
            .map(|m| m.file_type().is_symlink() || !m.is_dir())
            .unwrap_or(false)
        {
            return Err(invalid(
                "Runtime destination parent is not a private directory",
            ));
        }
    }
    let target = home.join(relative);
    file::ensure_parent(&target)?;
    Ok(target)
}
fn same_target(left: &Path, right: &Path) -> bool {
    match (fs::canonicalize(left), fs::canonicalize(right)) {
        (Ok(a), Ok(b)) => a == b,
        _ => {
            fs::read_link(left)
                .ok()
                .map(|p| {
                    if p.is_absolute() {
                        p
                    } else {
                        file::parent(left).join(p)
                    }
                })
                .and_then(|p| runtime::absolute(&p).ok())
                == runtime::absolute(right).ok()
        }
    }
}
fn glob_matches(pattern: &str, name: &str) -> bool {
    match (CString::new(pattern), CString::new(name)) {
        (Ok(pattern), Ok(name)) => unsafe {
            libc::fnmatch(pattern.as_ptr(), name.as_ptr(), 0) == 0
        },
        _ => false,
    }
}

fn create_overlay(owner: &str, spec: &Value, runtime: &Runtime) -> Result<Value> {
    if !owner_valid(owner) {
        return Err(invalid("Invalid runtime home owner id"));
    }
    let overlay = &spec["overlay"];
    let donor = expand(runtime, string(spec, "shared_home", "~"))?;
    let root = expand(runtime, string(overlay, "root", "~/.camc/runtime"))?;
    let target = root.join(owner);
    directory(&root)?;
    if target == donor
        || fs::canonicalize(&target)
            .ok()
            .zip(fs::canonicalize(&donor).ok())
            .map(|(a, b)| a == b)
            .unwrap_or(false)
    {
        return Err(invalid("Runtime home target may not be its donor"));
    }
    let expected =
        json!({"schema":"camc-runtime-home/1","owner_id":owner,"donor":donor,"root":root});
    let created = if present(&target) {
        let meta = fs::symlink_metadata(&target).map_err(|e| io_error(&target, e))?;
        if !meta.is_dir()
            || meta.file_type().is_symlink()
            || read_marker(&target) != Some(expected.clone())
        {
            return Err(invalid("Runtime home target is not owned by camc"));
        }
        false
    } else {
        fs::DirBuilder::new()
            .mode(0o700)
            .create(&target)
            .map_err(|e| io_error(&target, e))?;
        if let Err(error) = file::atomic_write(
            &target.join(MARKER),
            &serde_json::to_vec(&expected).unwrap(),
        ) {
            let _ = fs::remove_dir(&target);
            return Err(error);
        }
        true
    };
    let result = (|| {
        let mut shared = serde_json::Map::new();
        let config = string(overlay, "config_file", "config.toml");
        let config_target = destination(&target, config)?;
        let config_source = donor.join(relative_entry(config)?);
        if config_source.is_file() {
            if present(&config_target)
                && (fs::symlink_metadata(&config_target)
                    .map_err(|e| io_error(&config_target, e))?
                    .file_type()
                    .is_symlink()
                    || !config_target.is_file())
            {
                return Err(invalid("Runtime config must be a private snapshot"));
            }
            let bytes = fs::read(&config_source).map_err(|e| io_error(&config_source, e))?;
            file::atomic_write(&config_target, &bytes)?;
            shared.insert(config.into(), json!("copied"));
        } else {
            shared.insert(config.into(), json!("missing_source"));
        }
        let excluded = adapter::strings(overlay.get("shared_exclude"))
            .into_iter()
            .collect::<BTreeSet<_>>();
        for name in &excluded {
            let previous = target.join(relative_entry(name)?);
            let source = donor.join(name);
            if fs::symlink_metadata(&previous)
                .map(|m| m.file_type().is_symlink())
                .unwrap_or(false)
                && same_target(&previous, &source)
            {
                fs::remove_file(&previous).map_err(|e| io_error(&previous, e))?;
            }
        }
        let mut names = adapter::strings(overlay.get("shared"));
        let mut donor_names = fs::read_dir(&donor)
            .into_iter()
            .flatten()
            .filter_map(|v| v.ok())
            .map(|v| v.file_name().to_string_lossy().into_owned())
            .collect::<Vec<_>>();
        donor_names.sort();
        for pattern in adapter::strings(overlay.get("shared_globs")) {
            for name in &donor_names {
                let source = donor.join(name);
                let owner_lock = name.starts_with('.') && name.ends_with(".runtime.lock");
                if !owner_lock
                    && glob_matches(&pattern, name)
                    && !names.contains(name)
                    && !read_marker(&source)
                        .map(|v| v["schema"] == "camc-runtime-home/1")
                        .unwrap_or(false)
                {
                    names.push(name.clone());
                }
            }
        }
        for name in names {
            if excluded.contains(&name) || name == config || name == MARKER {
                continue;
            }
            let relative = relative_entry(&name)?;
            let source = donor.join(relative);
            if !present(&source) {
                shared.insert(name, json!("missing_source"));
                continue;
            }
            let entry = destination(&target, &name)?;
            if present(&entry) {
                if !fs::symlink_metadata(&entry)
                    .map_err(|e| io_error(&entry, e))?
                    .file_type()
                    .is_symlink()
                    || !same_target(&entry, &source)
                {
                    return Err(invalid("Cannot replace existing runtime asset"));
                }
            } else {
                symlink(&source, &entry).map_err(|e| io_error(&entry, e))?;
            }
            shared.insert(name, json!("linked"));
        }
        Ok(
            json!({"path":target,"root":root,"donor":donor,"environment":string(spec,"environment",""),"owner_id":owner,"config_mode":"snapshot","shared":shared}),
        )
    })();
    if result.is_err() && created {
        let _ = fs::remove_dir_all(&target);
    }
    result
}

fn placeholders(runtime: &Runtime, value: &str) -> Result<PathBuf> {
    let user = runtime
        .env
        .get_str("USER")
        .or_else(|| runtime.env.get_str("LOGNAME"))
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .unwrap_or_else(|| unsafe { libc::getuid() }.to_string());
    if !user
        .bytes()
        .all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
    {
        return Err(invalid("Unsafe runtime user name"));
    }
    let home = expand(runtime, "~")?;
    let text = value
        .replace("{home}", &home.to_string_lossy())
        .replace("{user}", &user)
        .replace("{uid}", &unsafe { libc::getuid() }.to_string());
    if text.contains('{') || text.contains('}') {
        return Err(invalid("Unsupported runtime path placeholder"));
    }
    expand(runtime, &text)
}

fn boolean_overrides(home: &Path, overlay: &Value, launcher: bool) -> Result<()> {
    let mut overrides = overlay["config_boolean_overrides"]
        .as_object()
        .cloned()
        .unwrap_or_default();
    if launcher {
        overrides.extend(
            overlay["launcher_config_boolean_overrides"]
                .as_object()
                .cloned()
                .unwrap_or_default(),
        );
    }
    if overrides.is_empty() {
        return Ok(());
    }
    let path = destination(home, string(overlay, "config_file", "config.toml"))?;
    if fs::symlink_metadata(&path)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
    {
        return Err(invalid("Runtime config must be a private snapshot"));
    }
    let content = match fs::read_to_string(&path) {
        Ok(v) => v,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => String::new(),
        Err(e) => return Err(io_error(&path, e)),
    };
    let boundary = regex::Regex::new(r"(?m)^\s*\[")
        .unwrap()
        .find(&content)
        .map(|m| m.start())
        .unwrap_or(content.len());
    let mut top = content[..boundary].to_owned();
    for (name, value) in overrides {
        if !runtime::env_name(&name) || !value.is_boolean() {
            return Err(invalid("Runtime config overrides must be named booleans"));
        }
        let assignment = format!("{name} = {}\n", value.as_bool().unwrap());
        let pattern =
            regex::Regex::new(&format!(r"(?m)^\s*{}\s*=.*(?:\n|$)", regex::escape(&name))).unwrap();
        if pattern.is_match(&top) {
            top = pattern
                .replace_all(&top, regex::NoExpand(&assignment))
                .into_owned();
        } else {
            top = format!("{assignment}{top}");
        }
    }
    file::atomic_write(&path, format!("{top}{}", &content[boundary..]).as_bytes())
}

fn split(spec: &Value, runtime: &mut Runtime, home: &Path) -> Result<Value> {
    directory(home)?;
    let mut links = Vec::new();
    let mut config_dirs = Vec::new();
    let mut bootstrap = BTreeSet::new();
    let mut prune = Vec::<PathBuf>::new();
    let prune_names = adapter::strings(spec.get("prune_path_links"));
    for declaration in adapter::strings(spec.get("local_links")) {
        let (relative, value) = declaration
            .split_once('=')
            .ok_or_else(|| invalid("Invalid runtime local link"))?;
        let relative = relative.trim().trim_matches('/');
        relative_entry(relative)?;
        let target = placeholders(runtime, value.trim())?;
        private_directory(&target)?; // Must precede publishing even a correct link.
        let link = destination(home, relative)?;
        if present(&link) {
            if !fs::symlink_metadata(&link)
                .map_err(|e| io_error(&link, e))?
                .file_type()
                .is_symlink()
                || !same_target(&link, &target)
            {
                return Err(invalid(
                    "Runtime local link already exists or points elsewhere",
                ));
            }
        } else {
            symlink(&target, &link).map_err(|e| io_error(&link, e))?;
        }
        if !link.is_dir() {
            return Err(invalid("Runtime local link is dangling"));
        }
        if prune_names.iter().any(|s| s.trim_matches('/') == relative) {
            prune.extend([link.clone(), target.clone()]);
        }
        bootstrap.insert(target.clone());
        links.push(json!({"link":link,"target":target,"mode":"0700"}));
    }
    let config = fs::read_to_string(home.join("config.toml")).unwrap_or_default();
    for key in adapter::strings(spec.get("config_local_dirs")) {
        // Read a quoted value only; never evaluate configuration as a shell.
        let pattern = regex::Regex::new(&format!(
            r#"(?m)^\s*{}\s*=\s*(?:"([^"\r\n]*)"|'([^'\r\n]*)')\s*(?:#.*)?$"#,
            regex::escape(&key)
        ))
        .unwrap();
        if let Some(captures) = pattern.captures(&config) {
            let value = captures
                .get(1)
                .or_else(|| captures.get(2))
                .unwrap()
                .as_str();
            let target = placeholders(runtime, value)?;
            private_directory(&target)?;
            bootstrap.insert(target.clone());
            config_dirs.push(json!({"config_key":key,"target":target,"mode":"0700"}));
        }
    }
    if !prune.is_empty() {
        if let Some(path) = runtime.env.get("PATH").filter(|s| !s.is_empty()) {
            let entries = std::env::split_paths(path)
                .filter(|s| !s.as_os_str().is_empty())
                .filter(|entry| {
                    let path = runtime::absolute(entry).unwrap_or_else(|_| PathBuf::from(entry));
                    let real = fs::canonicalize(&path).unwrap_or_else(|_| path.clone());
                    !prune.iter().any(|root| {
                        path.starts_with(root)
                            || real.starts_with(
                                fs::canonicalize(root).unwrap_or_else(|_| root.clone()),
                            )
                    })
                })
                .collect::<Vec<_>>();
            let entries =
                std::env::join_paths(entries).map_err(|_| invalid("Invalid runtime PATH"))?;
            runtime.env.insert("PATH".into(), entries);
        }
    }
    Ok(
        json!({"shared_home":home,"environment":string(spec,"environment",""),"links":links,"config_dirs":config_dirs,"bootstrap_dirs":bootstrap}),
    )
}

/// Materialize and apply one adapter's runtime policy. API-specific edits are
/// applied separately by the API engine after it obtains this private overlay.
pub fn configure(
    owner: &str,
    adapter: &Adapter,
    runtime: &mut Runtime,
    isolate: Option<bool>,
    launcher: bool,
) -> Result<Option<Value>> {
    let spec = &adapter.data["runtime"];
    let isolate = isolate.unwrap_or_else(|| adapter.boolean("adapter", "isolate_tool_home", false));
    if !spec.is_object()
        || string(spec, "environment", "").is_empty()
        || string(spec, "shared_home", "").is_empty()
    {
        return if isolate {
            Err(invalid(
                "This adapter does not support an isolated tool home",
            ))
        } else {
            Ok(None)
        };
    }
    let donor = expand(runtime, string(spec, "shared_home", "~"))?;
    let root = expand(runtime, string(&spec["overlay"], "root", "~/.camc/runtime"))?;
    if !owner_valid(owner) {
        return Err(invalid("Invalid runtime home owner id"));
    }
    let _lock = if isolate {
        Some(file::lock(&root.join(format!(".{owner}.runtime.lock")))?)
    } else {
        None
    };
    let overlay = if isolate {
        Some(create_overlay(owner, spec, runtime)?)
    } else {
        None
    };
    let selected = overlay
        .as_ref()
        .and_then(|v| v["path"].as_str())
        .map(PathBuf::from)
        .unwrap_or_else(|| donor.clone());
    let result = (|| {
        if isolate {
            boolean_overrides(&selected, &spec["overlay"], launcher)?;
        }
        let mut info = split(spec, runtime, &selected)?;
        for key in adapter::strings(spec.get("clear_environment")) {
            runtime.env.remove(&key);
        }
        let name = string(spec, "environment", "");
        if !name.is_empty() {
            if !runtime::env_name(name) {
                return Err(invalid("Invalid runtime environment name"));
            }
            runtime
                .env
                .insert(name.into(), selected.as_os_str().to_owned());
        }
        info["donor_home"] = json!(donor);
        info["isolate_tool_home"] = json!(isolate);
        if let Some(overlay) = &overlay {
            info["overlay"] = overlay.clone();
        }
        Ok(Some(info))
    })();
    // Do not recursively reacquire the already-held owner lock on failure.
    if result.is_err() {
        if let Some(overlay) = &overlay {
            let _ = remove_owned(overlay, owner);
        }
    }
    result
}

/// Verify an owned private home before API configuration or cleanup. Registry
/// paths alone cannot authorize writes into the shared donor.
pub fn owned_path(info: &impl serde::Serialize, owner: &str) -> Result<Option<PathBuf>> {
    let info = cam_json::UnixValue::from_serialize(info)
        .map_err(|_| invalid("Invalid runtime home metadata"))?;
    if !owner_valid(owner) {
        return Ok(None);
    }
    let path = recorded_path(&info, "path")?;
    let root = recorded_path(&info, "root")?;
    if !path.is_absolute() || !root.is_absolute() || path != root.join(owner) {
        return Ok(None);
    }
    let meta = match fs::symlink_metadata(&path) {
        Ok(v) => v,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(io_error(&path, e)),
    };
    if !meta.is_dir() || meta.file_type().is_symlink() {
        return Ok(None);
    }
    let marker_path = path.join(MARKER);
    if fs::symlink_metadata(&marker_path)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(true)
    {
        return Ok(None);
    }
    let marker = fs::read(&marker_path)
        .ok()
        .and_then(|b| cam_json::UnixValue::parse(&b).ok())
        .unwrap_or_default();
    if marker["schema"] != "camc-runtime-home/1"
        || marker["owner_id"] != owner
        || marker["root"]
            != cam_json::UnixValue::String(cam_json::UnixText::from_os(root.as_os_str()))
    {
        return Ok(None);
    }
    Ok(Some(path))
}

fn remove_owned(info: &impl serde::Serialize, owner: &str) -> Result<bool> {
    remove_owned_with(info, owner, |path| fs::remove_dir_all(path))
}
fn remove_owned_with(
    info: &impl serde::Serialize,
    owner: &str,
    delete: impl FnOnce(&Path) -> std::io::Result<()>,
) -> Result<bool> {
    let path = match owned_path(info, owner)? {
        Some(path) => path,
        None => return Ok(false),
    };
    let original = fs::symlink_metadata(&path).map_err(|e| io_error(&path, e))?;
    let marker = fs::read(path.join(MARKER)).map_err(|e| io_error(&path, e))?;
    if let Err(error) = delete(&path) {
        // A partial NFS deletion can remove the marker before an open .nfs
        // entry prevents rmdir. Retain ownership evidence for a later retry or
        // reboot, but never write into a replaced directory or follow a link.
        if fs::symlink_metadata(&path)
            .map(|now| {
                now.is_dir()
                    && !now.file_type().is_symlink()
                    && now.dev() == original.dev()
                    && now.ino() == original.ino()
                    && now.uid() == original.uid()
            })
            .unwrap_or(false)
        {
            if let Ok(mut file) = fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(path.join(MARKER))
            {
                let _ = file.write_all(&marker);
            }
        }
        return Err(io_error(&path, error));
    }
    Ok(true)
}

/// A registry record alone is insufficient authority to remove an arbitrary
/// directory. Require the matching marker under the recorded owner root.
pub fn remove(info: &impl serde::Serialize, owner: &str) -> Result<bool> {
    if !owner_valid(owner) {
        return Ok(false);
    }
    let info = cam_json::UnixValue::from_serialize(info)
        .map_err(|_| invalid("Invalid runtime home metadata"))?;
    let root = recorded_path(&info, "root")?;
    if !root.is_absolute() {
        return Ok(false);
    }
    let _lock = file::lock(&root.join(format!(".{owner}.runtime.lock")))?;
    remove_owned(&info, owner)
}

fn recorded_path(info: &cam_json::UnixValue, key: &str) -> Result<PathBuf> {
    info[key]
        .as_text()
        .map(|s| {
            s.to_os_string()
                .map(PathBuf::from)
                .map_err(|_| invalid("Runtime home path is not a Unix path"))
        })
        .unwrap_or_else(|| Ok(PathBuf::new()))
}

#[cfg(test)]
mod cleanup_tests {
    use super::*;
    fn fixture() -> (PathBuf, Value) {
        let root = std::env::temp_dir().join(format!("cam-home-recovery-{}", uuid::Uuid::new_v4()));
        let path = root.join("owner001");
        fs::create_dir_all(&path).unwrap();
        let marker = json!({"schema":"camc-runtime-home/1","owner_id":"owner001","root":root});
        file::atomic_write(&path.join(MARKER), &serde_json::to_vec(&marker).unwrap()).unwrap();
        (
            root.clone(),
            json!({"root":root,"path":path,"owner_id":"owner001"}),
        )
    }
    #[test]
    fn partial_cleanup_retains_owned_marker_for_retry() {
        let (root, info) = fixture();
        let path = PathBuf::from(info["path"].as_str().unwrap());
        let marker = fs::read(path.join(MARKER)).unwrap();
        let result = remove_owned_with(&info, "owner001", |path| {
            fs::remove_file(path.join(MARKER))?;
            fs::write(path.join(".nfs-open-file"), "held")?;
            Err(std::io::Error::from_raw_os_error(libc::ENOTEMPTY))
        });
        assert!(result.is_err());
        assert_eq!(fs::read(path.join(MARKER)).unwrap(), marker);
        assert_eq!(owned_path(&info, "owner001").unwrap(), Some(path));
        assert!(remove(&info, "owner001").unwrap());
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn failed_cleanup_never_restores_marker_through_a_replaced_path() {
        let (root, info) = fixture();
        let outside = root.join("outside");
        fs::create_dir(&outside).unwrap();
        let result = remove_owned_with(&info, "owner001", |path| {
            fs::rename(path, root.join("original"))?;
            symlink(&outside, path)?;
            Err(std::io::Error::from_raw_os_error(libc::ENOTEMPTY))
        });
        assert!(result.is_err());
        assert!(!outside.join(MARKER).exists());
        assert!(owned_path(&info, "owner001").unwrap().is_none());
        fs::remove_dir_all(root).unwrap();
    }
}
