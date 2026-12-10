use super::{bundle, files, version, Context, Error, Request, Result, Version};
use cam_core::process_identity::{Identity, Process};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, OpenOptions},
    os::unix::{
        fs::{MetadataExt, OpenOptionsExt, PermissionsExt},
        process::CommandExt,
    },
    path::{Path, PathBuf},
    process::Stdio,
    time::Duration,
};

fn text<'a>(v: &'a Value, key: &str) -> &'a str {
    v[key].as_str().unwrap_or("")
}
fn runtime(cfg: &Value) -> PathBuf {
    if let Some(path) = cfg["runtime_dir"].as_str().filter(|s| !s.is_empty()) {
        return path.into();
    }
    PathBuf::from(format!(
        "/tmp/cam-server-{}-{}/runtime",
        crate::config::uid(),
        &format!("{:x}", Sha256::digest(text(cfg, "node_id").as_bytes()))[..24]
    ))
}
pub async fn status(ctx: &Context, binary: &Path, socket: &Path) -> Option<Value> {
    let path = socket.to_str()?;
    let out = ctx
        .command(binary, &["status", "--socket", path], 3)
        .await
        .ok()?;
    out.success
        .then(|| serde_json::from_str(&out.stdout).ok())
        .flatten()
}
#[derive(Clone)]
struct OwnedProcess {
    identity: Identity,
    executable: PathBuf,
}
fn identity(pid: u32, config: &Path) -> Option<OwnedProcess> {
    let p = Process::read(pid)?;
    if !p.argv.iter().any(|a| a == "serve")
        || !p
            .argv
            .windows(2)
            .any(|a| a[0] == "--config" && Path::new(&a[1]) == config)
        || !p.argv.iter().take(2).any(|a| {
            matches!(
                Path::new(a).file_name().and_then(|s| s.to_str()),
                Some("cam-server" | "router_test_node")
            )
        })
    {
        return None;
    }
    Some(OwnedProcess {
        identity: p.identity,
        executable: fs::read_link(format!("/proc/{pid}/exe")).ok()?,
    })
}
fn managed(config: &Path) -> Result<Option<OwnedProcess>> {
    let mut found = Vec::new();
    for entry in fs::read_dir("/proc")? {
        if let Ok(entry) = entry {
            if let Some(p) = entry
                .file_name()
                .to_str()
                .and_then(|s| s.parse::<u32>().ok())
                .and_then(|pid| identity(pid, config))
            {
                found.push(p);
            }
        }
    }
    if found.len() > 1 {
        return Err(Error("multiple_servers"));
    }
    Ok(found.pop())
}
async fn stop(process: &OwnedProcess, config: &Path) -> Result<()> {
    let current = identity(process.identity.pid, config).ok_or(Error("server_identity_changed"))?;
    if current.identity != process.identity || current.executable != process.executable {
        return Err(Error("server_identity_changed"));
    }
    process
        .identity
        .signal(libc::SIGTERM)
        .map_err(|_| Error("setup_failed"))?;
    for _ in 0..80 {
        if identity(process.identity.pid, config)
            .map(|p| p.identity != process.identity || p.executable != process.executable)
            .unwrap_or(true)
        {
            return Ok(());
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    Err(Error("server_stop_timeout"))
}
fn spawn(ctx: &Context, binary: &Path, config: &Path, root: &Path) -> Result<std::process::Child> {
    let logs = root.join("logs");
    files::private_dir(&logs)?;
    let log = OpenOptions::new()
        .write(true)
        .create(true)
        .append(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(logs.join(format!("{}.log", ctx.hostname)))?;
    let info = log.metadata()?;
    if !info.is_file() || info.uid() != crate::config::uid() || info.mode() & 0o077 != 0 {
        return Err(Error("unsafe_log"));
    }
    let mut cmd = std::process::Command::new(binary);
    cmd.args(["serve", "--config"])
        .arg(config)
        .env_clear()
        .envs(&ctx.env)
        .env("HOME", &ctx.home)
        .current_dir(&ctx.cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::from(log.try_clone()?))
        .stderr(Stdio::from(log));
    unsafe {
        cmd.pre_exec(|| {
            if libc::setsid() < 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    Ok(cmd.spawn()?)
}
fn service_card(
    path: &Path,
    pid: u32,
    cfg: &Value,
    config: &Path,
    socket: &Path,
    release: &Path,
) -> Result<()> {
    files::write_json(
        path,
        &json!({"pid":pid,"node_id":cfg["node_id"],"config":config,"socket":socket,"release_dir":release}),
    )
}
fn valid_client(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 128
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
}
fn existing_pair(
    cfg: &Value,
    config: &Path,
    client: &str,
    binary: &Path,
    socket: &Path,
) -> Result<Option<Value>> {
    let grant = cfg["clients"]
        .as_array()
        .into_iter()
        .flatten()
        .find(|g| g["client_id"] == client);
    let path = if let Some(grant) = grant {
        if grant["management"] != true {
            return Ok(None);
        }
        let path = PathBuf::from(text(grant, "token_file"));
        if path.is_absolute() {
            path
        } else {
            config.parent().unwrap().join(path)
        }
    } else {
        if !valid_client(client) {
            return Ok(None);
        }
        let path = socket
            .parent()
            .unwrap()
            .join("paired")
            .join(format!("{client}.token"));
        if !files::exists(&path) {
            return Ok(None);
        }
        path
    };
    let token = crate::config::private_read(&path).map_err(|_| Error("unsafe_config"))?;
    let token = std::str::from_utf8(&token)
        .map_err(|_| Error("invalid_pairing_token"))?
        .trim();
    if !(32..=1024).contains(&token.len()) {
        return Err(Error("invalid_pairing_token"));
    }
    Ok(Some(
        json!({"node_id":cfg["node_id"],"token":token,"socket":socket,"binary":binary}),
    ))
}
async fn sync_camc(
    ctx: &Context,
    release: Option<&Path>,
    minimum: Version,
    native: bool,
    root: &Path,
    changes: &mut Vec<files::Change>,
) -> Result<Value> {
    let canonical = ctx.home.join(".cam/camc");
    let before = version::cli(ctx, &canonical).await?;
    let mut paths = Vec::new();
    let migrate = native && before == minimum && version::python_program(&canonical);
    if before < minimum || migrate {
        let source = release.ok_or(Error("missing_camc_release"))?.join("camc");
        if version::cli(ctx, &source).await? < minimum {
            return Err(Error("missing_camc_release"));
        }
        paths.push((canonical.clone(), source));
    }
    let selected = before.max(minimum);
    for directory in [".local/bin", "bin"] {
        let path = ctx.home.join(directory).join("camc");
        let current = version::cli(ctx, &path).await?;
        if current < selected || native && current == selected && version::python_program(&path) {
            paths.push((path, canonical.clone()));
        }
    }
    for (path, target) in paths {
        changes.push(files::Change::capture(&path, root)?);
        files::link(&target, &path)?;
    }
    let current = version::cli(ctx, &canonical).await?;
    if current < minimum {
        return Err(Error("camc_not_ready"));
    }
    Ok(
        json!({"version":current.to_string(),"deployment":if before.zero(){"installed"}else if before<minimum||migrate{"updated"}else{"current"}}),
    )
}

pub async fn ensure(
    ctx: &Context,
    req: &Request,
    root: &Path,
    upload: Option<&[u8]>,
) -> Result<Value> {
    let service_path = root.join(format!("service-{}.json", ctx.hostname));
    let explicit = req.config.as_ref().filter(|p| !p.as_os_str().is_empty());
    let mut config = explicit.cloned().unwrap_or_else(|| {
        ctx.env
            .get("XDG_CONFIG_HOME")
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| ctx.home.join(".config"))
            .join("cam-server")
            .join(format!("{}.json", ctx.hostname))
    });
    if explicit.is_none() && service_path.exists() {
        config = PathBuf::from(text(&files::read_json(&service_path)?, "config"));
    }
    if !config.is_absolute() {
        config = ctx.cwd.join(config);
    }
    let mut cfg = if files::exists(&config) {
        files::read_json(&config)?
    } else {
        Value::Null
    };
    if let Some(expected) = req.expected_node.as_ref().filter(|s| !s.is_empty()) {
        if cfg["node_id"] != *expected {
            return Err(Error("node_identity_mismatch"));
        }
    }
    let entry = ctx.home.join(".local/bin/cam-server");
    let binary = if cam_core::process::executable(&entry) {
        Some(entry.clone())
    } else {
        cam_core::process::executable_in_path(
            "cam-server".as_ref(),
            ctx.env
                .get("PATH")
                .map(|s| s.as_ref())
                .unwrap_or_else(|| "".as_ref()),
        )
    };
    let current = if let Some(binary) = &binary {
        version::checked_server(ctx, binary).await?
    } else {
        Version::default()
    };
    let minimum = Version::parse(&req.version)?;
    let mut socket = runtime(&cfg).join("server.sock");
    let mut ready = if !cfg.is_null() {
        if let Some(binary) = &binary {
            status(ctx, binary, &socket).await
        } else {
            None
        }
    } else {
        None
    };
    if ready
        .as_ref()
        .map(|v| v["node_id"] != cfg["node_id"])
        .unwrap_or(false)
    {
        return Err(Error("node_identity_mismatch"));
    }
    let required_sdk = req.minimum_sdk()?;
    let required_camc = req.minimum_cli()?;
    let installed_sdk = if let Some(binary) = &binary {
        version::sdk(ctx, &cfg["backend"], binary).await
    } else {
        Version::default()
    };
    let need_sdk =
        !cfg["backend"].is_object() || installed_sdk.zero() || installed_sdk < required_sdk;
    let native = req.camc_engine.as_deref() == Some("rust");
    let canonical = ctx.home.join(".cam/camc");
    let installed_cli = version::cli(ctx, &canonical).await?;
    let need_camc = !required_camc.zero()
        && (installed_cli < required_camc
            || native && installed_cli == required_camc && version::python_program(&canonical));
    let process = if cfg.is_null() {
        None
    } else {
        managed(&config)?
    };
    let running_version =
        if let Some(value) = ready.as_ref().and_then(|v| v["server_version"].as_str()) {
            Version::parse(value)?
        } else if let Some(process) = &process {
            version::checked_server(
                ctx,
                &PathBuf::from(format!("/proc/{}/exe", process.identity.pid)),
            )
            .await?
        } else if ready.is_some() {
            Version::default()
        } else {
            current
        };
    let need = current < minimum
        || ready.is_some() && running_version < minimum
        || need_sdk
        || need_camc
        || ready
            .as_ref()
            .map(|v| v["backend"] != true)
            .unwrap_or(false);
    if req.mode == "probe" && need {
        return Ok(json!({"need_bundle":true,"target":ctx.target()}));
    }
    if need && req.target.as_deref() != Some(&ctx.target()) {
        return Err(Error("unsupported_architecture"));
    }
    let release = if need {
        Some(bundle::install(ctx, req, root, upload).await?)
    } else {
        None
    };
    let selected = if current < minimum {
        release.as_ref().map(|p| p.join("cam-server"))
    } else {
        binary.clone()
    }
    .ok_or(Error("missing_binary"))?;
    let original = cfg.clone();
    if cfg.is_null() {
        let out = ctx
            .command(
                &selected,
                &[
                    "init",
                    "--config",
                    config.to_str().ok_or(Error("setup_failed"))?,
                ],
                5,
            )
            .await?;
        if !out.success {
            return Err(Error("setup_failed"));
        }
        cfg = files::read_json(&config)?;
        socket = runtime(&cfg).join("server.sock");
    }
    let changed_backend = release.is_some()
        && (need_sdk
            || ready
                .as_ref()
                .map(|v| v["backend"] != true)
                .unwrap_or(false));
    if changed_backend {
        cfg["backend"] = json!({"executable":release.as_ref().unwrap().join("camc")});
    }
    let restart =
        ready.is_some() && (req.restart || current < minimum || running_version < minimum || changed_backend);
    let mut old_binary = binary.clone();
    if restart {
        let process = process.as_ref().ok_or(Error("unmanaged_server_restart"))?;
        if !original.is_null() {
            files::backup_json(&config, &files::sibling(&config, ".before-update"))?;
        }
        let backup = root.join(format!("previous-{}", ctx.hostname));
        files::private_dir(&backup)?;
        // A previous rollback may still execute its saved file. A new update
        // must not unlink that inode and invalidate the process identity.
        let backup = backup.join(format!("generation-{}", uuid::Uuid::new_v4().simple()));
        files::private_dir(&backup)?;
        let path = backup.join("cam-server");
        let temporary = backup.join(format!(".copy-{}", uuid::Uuid::new_v4().simple()));
        let copied = (|| {
            fs::copy(format!("/proc/{}/exe", process.identity.pid), &temporary)?;
            fs::set_permissions(&temporary, fs::Permissions::from_mode(0o700))?;
            fs::rename(&temporary, &path)?;
            Ok::<_, Error>(())
        })();
        let _ = fs::remove_file(temporary);
        copied?;
        old_binary = Some(path);
    }
    let current_link = root.join(format!("current-{}", ctx.hostname));
    let previous_link = fs::read_link(&current_link).ok();
    let mut published = false;
    let mut stopped = false;
    let mut started: Option<std::process::Child> = None;
    let mut cli_changes = Vec::new();
    let mut entry_change = None;
    let result = async {
        if restart {
            stop(process.as_ref().unwrap(), &config).await?;
            stopped = true;
            ready = None;
        }
        if cfg != original {
            files::write_json(&config, &cfg)?;
        }
        if ready.is_none() {
            started = Some(spawn(ctx, &selected, &config, root)?);
            for _ in 0..80 {
                ready = status(ctx, &selected, &socket).await;
                if ready.is_some() {
                    break;
                }
                if started.as_mut().unwrap().try_wait()?.is_some() {
                    return Err(Error("server_start_failed"));
                }
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
            if ready
                .as_ref()
                .map(|v| v["backend"] != true || v["node_id"] != cfg["node_id"])
                .unwrap_or(true)
            {
                return Err(Error("server_not_ready"));
            }
            service_card(
                &service_path,
                started.as_ref().unwrap().id(),
                &cfg,
                &config,
                &socket,
                release.as_deref().unwrap_or(selected.parent().unwrap()),
            )?;
        }
        let mut info = None;
        if let Some(client) = req.client_id.as_ref().filter(|s| !s.is_empty()) {
            info = existing_pair(&cfg, &config, client, &selected, &socket)?;
            if info.is_none() {
                let out = ctx
                    .command(
                        &selected,
                        &[
                            "pair",
                            "--config",
                            config.to_str().ok_or(Error("setup_failed"))?,
                            "--client-id",
                            client,
                        ],
                        8,
                    )
                    .await?;
                if !out.success {
                    return Err(Error("setup_failed"));
                }
                info = Some(serde_json::from_str(&out.stdout)?);
            }
        }
        if let Some(release) = &release {
            if current <= minimum {
                if files::exists(&current_link)
                    && fs::symlink_metadata(&current_link)?
                        .file_type()
                        .is_symlink()
                        == false
                {
                    return Err(Error("unsafe_release_link"));
                }
                files::link(release, &current_link)?;
                published = true;
                if current < minimum {
                    entry_change = Some(files::Change::capture(&entry, root)?);
                    files::link(&selected, &entry)?;
                }
            }
        }
        let deployment = if release.is_some() {
            "updated"
        } else if started.is_some() {
            "started"
        } else {
            "current"
        };
        let sdk = version::sdk(ctx, &cfg["backend"], &selected)
            .await
            .to_string();
        let mut answer = info.unwrap_or_else(
            || json!({"ok":true,"node_id":cfg["node_id"],"version":current.max(minimum).to_string()}),
        );
        answer["deployment"] = json!(deployment);
        answer["sdk_version"] = json!(sdk);
        answer["server_changed"] = json!(started.is_some());
        if !required_camc.zero() {
            answer["camc"] = sync_camc(
                ctx,
                release.as_deref(),
                required_camc,
                native,
                root,
                &mut cli_changes,
            )
            .await?;
        }
        Ok(answer)
    }
    .await;
    if result.is_err() {
        if let Some(change) = entry_change {
            let _ = change.restore();
        }
        for change in cli_changes.iter().rev() {
            let _ = change.restore();
        }
        if published {
            if let Some(previous) = previous_link {
                let _ = files::link(&previous, &current_link);
            } else {
                let _ = fs::remove_file(&current_link);
            }
        }
        if let Some(child) = started.as_mut() {
            if child.try_wait()?.is_none() {
                unsafe {
                    libc::kill(child.id() as i32, libc::SIGTERM);
                };
                for _ in 0..100 {
                    if child.try_wait()?.is_some() {
                        break;
                    }
                    tokio::time::sleep(Duration::from_millis(50)).await;
                }
                if child.try_wait()?.is_none() {
                    return Err(Error("server_stop_timeout"));
                }
            }
        }
        if !original.is_null() && (restart || cfg != original) {
            files::write_json(&config, &original)?;
        }
        if stopped {
            if let Some(binary) = old_binary.as_ref().filter(|p| p.is_file()) {
                let child = spawn(ctx, binary, &config, root)?;
                service_card(
                    &service_path,
                    child.id(),
                    &original,
                    &config,
                    &socket,
                    binary.parent().unwrap(),
                )?;
            }
        }
    }
    result
}
