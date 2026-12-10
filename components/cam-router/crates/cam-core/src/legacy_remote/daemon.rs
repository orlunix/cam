//! Native tunnel processes. Leases and authoritative PID cards live on the
//! node; legacy HOME cards are projections, never authority for a foreign PID.
use super::{invalid, name, read_json, write_json, Context};
use crate::{
    file, io_error,
    paths::CamPaths,
    process_identity::{Identity, Process},
    Result,
};
use fs2::FileExt;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs,
    os::unix::{
        ffi::OsStrExt,
        fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt},
        process::CommandExt,
    },
    path::{Path, PathBuf},
    process::Stdio,
};

#[derive(Clone)]
pub struct Daemon {
    pub context: Context,
    pub executable: PathBuf,
}
impl Daemon {
    pub fn from_process(paths: &CamPaths) -> Result<Self> {
        let executable = std::env::current_exe()
            .or_else(|_| {
                let path = PathBuf::from(std::env::args_os().next().unwrap_or_default());
                crate::process::executable_in_path(
                    path.as_os_str(),
                    &std::env::var_os("PATH").unwrap_or_default(),
                )
                .or_else(|| crate::runtime::absolute(&path).ok())
                .ok_or_else(|| {
                    std::io::Error::new(std::io::ErrorKind::NotFound, "cannot locate native camc")
                })
            })
            .map_err(|_| invalid("cannot locate native camc"))?;
        let mut env = crate::runtime::Runtime::inherited();
        env.insert("HOME".into(), paths.home.as_os_str().to_owned());
        Ok(Self {
            context: Context::new(paths, &env),
            executable,
        })
    }
    pub fn identity(&self, card: &Value, kind: &str, id: &str) -> Option<Identity> {
        if let Some(host) = card["hostname"].as_str() {
            if !crate::info::same_host(Some(host), &crate::info::hostname().ok()?) {
                return None;
            }
        }
        let pid = u32::try_from(card["pid"].as_u64()?).ok()?;
        let p = Process::read(pid)?;
        let executable = card["native_executable"]
            .as_str()
            .map(PathBuf::from)
            .unwrap_or_else(|| self.executable.clone());
        if !p.is_daemon_executable(kind, id, &executable) || !p.home_is(&self.context.paths.home) {
            return None;
        }
        if let Some(birth) = card["identity"]["start_ticks"].as_u64() {
            if birth != p.identity.start_ticks {
                return None;
            }
        }
        Some(p.identity)
    }
    pub fn card(&self, mut value: Value) -> Result<Value> {
        value["pid"] = json!(std::process::id());
        value["identity"] = json!(crate::process_identity::current()?);
        value["hostname"] = json!(crate::info::hostname()?);
        value["native_executable"] = json!(self.executable);
        Ok(value)
    }
    pub fn spawn(&self, args: &[String], log: &Path) -> Result<tokio::process::Child> {
        file::ensure_parent(log)?;
        let out = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .mode(0o600)
            .open(log)
            .map_err(|e| io_error(log, e))?;
        let err = out.try_clone().map_err(|e| io_error(log, e))?;
        let mut command = std::process::Command::new(&self.executable);
        command
            .args(args)
            .env_clear()
            .envs(&self.context.env)
            .env("HOME", &self.context.paths.home)
            .stdin(Stdio::null())
            .stdout(out)
            .stderr(err);
        unsafe {
            command.pre_exec(|| {
                if libc::setsid() < 0 {
                    Err(std::io::Error::last_os_error())
                } else {
                    Ok(())
                }
            });
        }
        tokio::process::Command::from(command)
            .spawn()
            .map_err(|e| io_error(&self.executable, e))
    }
}
impl Context {
    pub fn node_dir(&self) -> PathBuf {
        // Fixed node-local root keeps OpenSSH ControlPath below sockaddr_un's
        // length limit and does not change when another shell changes TMPDIR.
        let temp = PathBuf::from("/tmp");
        let hash = format!(
            "{:x}",
            Sha256::digest(self.paths.home.as_os_str().as_bytes())
        );
        temp.join(format!("camc-{}", unsafe { libc::getuid() }))
            .join("tunnels")
            .join(&hash[..16])
    }
    pub fn ensure_node_dir(&self) -> Result<PathBuf> {
        let path = self.node_dir();
        let base = path.parent().unwrap().parent().unwrap();
        for p in [base, path.parent().unwrap(), &path] {
            match fs::DirBuilder::new().mode(0o700).create(p) {
                Ok(()) => (),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => (),
                Err(e) => return Err(io_error(p, e)),
            }
            let meta = fs::symlink_metadata(p).map_err(|e| io_error(p, e))?;
            if !meta.is_dir() || meta.uid() != unsafe { libc::getuid() } || meta.mode() & 0o077 != 0
            {
                return Err(invalid(
                    "tunnel runtime directory must be private and owned by this user",
                ));
            }
        }
        Ok(path)
    }
    pub fn tunnel_card(&self, machine: &str) -> Result<Option<Value>> {
        name(machine)?;
        let local = read_json(&self.node_dir().join(format!("keeper-{machine}.json")));
        if local.is_some() {
            return Ok(local);
        }
        let card = read_json(
            &self
                .paths
                .cam_dir
                .join("tunnels")
                .join(format!("{machine}.json")),
        );
        if let Some(host) = card.as_ref().and_then(|c| c["hostname"].as_str()) {
            if !crate::info::same_host(Some(host), &crate::info::hostname()?) {
                return Ok(None);
            }
        }
        Ok(card)
    }
    pub fn publish_keeper(&self, machine: &str, card: &Value) -> Result<()> {
        name(machine)?;
        write_json(
            &self
                .ensure_node_dir()?
                .join(format!("keeper-{machine}.json")),
            card,
        )?;
        write_json(
            &self
                .paths
                .cam_dir
                .join("tunnels")
                .join(format!("{machine}.json")),
            card,
        )
    }
}
pub fn try_lock(path: &Path) -> Result<Option<fs::File>> {
    file::ensure_parent(path)?;
    let f = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(0o600)
        .open(path)
        .map_err(|e| io_error(path, e))?;
    match f.try_lock_exclusive() {
        Ok(()) => Ok(Some(f)),
        Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => Ok(None),
        Err(e) => Err(io_error(path, e)),
    }
}
pub fn reaper(mut child: tokio::process::Child) {
    tokio::spawn(async move {
        let _ = child.wait().await;
    });
}
pub fn stop_signal() -> Result<impl std::future::Future<Output = ()> + Send> {
    use tokio::signal::unix::{signal, SignalKind};
    let mut term =
        signal(SignalKind::terminate()).map_err(|e| io_error(Path::new("SIGTERM"), e))?;
    let mut interrupt =
        signal(SignalKind::interrupt()).map_err(|e| io_error(Path::new("SIGINT"), e))?;
    Ok(async move {
        tokio::select! {_=term.recv()=>(),_=interrupt.recv()=>()}
    })
}
pub fn private_token(path: &Path) -> Result<String> {
    file::ensure_parent(path)?;
    let _lock = file::lock(&file::sibling(path, ".lock"))?;
    match fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(path)
    {
        Ok(mut f) => {
            use std::io::Write;
            let token = uuid::Uuid::new_v4().simple().to_string();
            writeln!(f, "{token}")
                .and_then(|_| f.sync_all())
                .map_err(|e| io_error(path, e))?;
            Ok(token)
        }
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
            let meta = fs::symlink_metadata(path).map_err(|e| io_error(path, e))?;
            if !meta.is_file() || meta.uid() != unsafe { libc::getuid() } {
                return Err(invalid("tunnel token must be an owned regular file"));
            }
            fs::set_permissions(path, fs::Permissions::from_mode(0o600))
                .map_err(|e| io_error(path, e))?;
            let token = fs::read_to_string(path).map_err(|e| io_error(path, e))?;
            if token.trim().is_empty() {
                return Err(invalid("tunnel token file is empty"));
            }
            Ok(token.trim().to_owned())
        }
        Err(e) => Err(io_error(path, e)),
    }
}
