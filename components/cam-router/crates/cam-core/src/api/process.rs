//! Agent-owned proxy processes. PID hints never authorize a signal by
//! themselves: require birth, UID, executable/option slots, HOME and generation.
use super::invalid;
use crate::{
    file, io_error,
    paths::CamPaths,
    process as subprocess,
    process_identity::{Identity, Process},
    record::AgentRecord,
    runtime::Environment,
    store::AgentStore,
    Result,
};
use serde_json::{json, Value};
use std::{
    fs,
    os::unix::{ffi::OsStrExt, fs::OpenOptionsExt},
    path::Path,
    process::Stdio,
    time::{Duration, Instant},
};
use tokio::{
    io::{AsyncBufReadExt, BufReader},
    process::Child,
};

fn option<'a>(args: &'a [String], name: &str) -> Option<&'a str> {
    args.iter()
        .position(|v| v == name)
        .and_then(|i| args.get(i + 1))
        .map(String::as_str)
}
fn belongs(paths: &CamPaths, process: &Process, id: &str, generation: &str) -> bool {
    if generation.is_empty()
        || process.argv.get(1).map(String::as_str) != Some("_api_proxy")
        || ![Some("camc"), Some("camc-rs")].contains(
            &Path::new(&process.argv[0])
                .file_name()
                .and_then(|s| s.to_str()),
        )
        || option(&process.argv, "--owner") != Some(id)
        || option(&process.argv, "--generation") != Some(generation)
    {
        return false;
    }
    fs::read(format!("/proc/{}/environ", process.identity.pid))
        .ok()
        .map(|env| {
            env.split(|b| *b == 0).any(|entry| {
                entry.strip_prefix(b"HOME=") == Some(paths.home.as_os_str().as_bytes())
            })
        })
        .unwrap_or(false)
}
pub fn identities(paths: &CamPaths, record: &AgentRecord) -> Vec<Identity> {
    if !record
        .get("api")
        .map(|value| value.is_object())
        .unwrap_or(false)
    {
        return Vec::new();
    }
    let Some(id)=record.id() else {return Vec::new();};
    let generation = record.text("launch_id").unwrap_or("");
    let mut owned = fs::read_dir("/proc")
        .into_iter()
        .flatten()
        .filter_map(|e| e.ok())
        .filter_map(|e| e.file_name().to_str()?.parse::<u32>().ok())
        .filter_map(Process::read)
        .filter(|p| belongs(paths, p, id, generation))
        .map(|p| p.identity)
        .collect::<Vec<_>>();
    // Python proxies predate launch generations. Use their recorded PID only
    // as a hint and require exact command/owner slots plus UID, birth and HOME.
    // Never downgrade a candidate-owned or generation-tagged process.
    if !record
        .get("runtime")
        .map(|r| r["engine"] == "cam-core/1")
        .unwrap_or(false)
    {
        if let Some(process) = record
            .get("api")
            .and_then(|a| a["proxy_pid"].as_u64())
            .and_then(|pid| u32::try_from(pid).ok())
            .and_then(Process::read)
        {
            if let Some(index) = process.entrypoint("_api_proxy") {
                let args = &process.argv[index + 1..];
                if option(args, "--owner") == Some(id)
                    && option(args, "--generation").is_none()
                    && option(args, "--upstream-url").is_some()
                    && option(args, "--upstream-model").is_some()
                    && option(args, "--alias").is_some()
                    && process.home_is(&paths.home)
                {
                    owned.push(process.identity);
                }
            }
        }
    }
    owned
}
pub fn revoked(record: &AgentRecord, generation: &str) -> bool {
    record.text("launch_id") != Some(generation)
        || record
            .get("api")
            .map(|a| a["revoked_generation"] == generation)
            .unwrap_or(false)
}
/// Managed proxies observe only explicit revocation/removal/generation change.
/// A stale dead status must never disconnect a healthy tool.
pub async fn wait_revoked(paths: &CamPaths, id: &str, generation: &str) {
    let store = AgentStore::new(paths.agents());
    let started = Instant::now();
    loop {
        match store.get(id) {
            Ok(Some(record)) if revoked(&record, generation) => return,
            Ok(None) => return,
            _ => (), // Unknown/unreadable registry evidence cannot revoke an owner.
        }
        tokio::time::sleep(if started.elapsed() < Duration::from_secs(10) {
            Duration::from_millis(250)
        } else {
            Duration::from_secs(5)
        })
        .await;
    }
}
pub fn revoke(store: &AgentStore, record: &AgentRecord) -> Result<()> {
    let generation = record.text("launch_id");
    store.transaction(|records| {
        if let Some(current) = records
            .iter_mut()
            .find(|r| r.id() == record.id() && r.text("launch_id") == generation)
        {
            if let Some(mut api) = current.get("api").filter(|v| v.is_object()).cloned() {
                api["revoked_generation"] = (json!(generation)).into();
                current.merge_unix(cam_json::unix_json!({"api":api}).as_object().unwrap());
            }
        }
        Ok(())
    })
}
pub async fn stop_owned(paths: &CamPaths, record: &AgentRecord) -> Result<()> {
    for identity in identities(paths, record) {
        identity.terminate(Duration::from_secs(2)).await?;
    }
    Ok(())
}
pub struct ManagedProxy {
    child: Child,
    pub identity: Identity,
    pub port: u16,
}
impl ManagedProxy {
    pub async fn start(
        paths: &CamPaths,
        executable: &Path,
        id: &str,
        generation: &str,
        plan: &Value,
        env: &Environment,
        timeout: Duration,
    ) -> Result<Self> {
        let log = paths
            .cam_dir
            .join("logs")
            .join(format!("api-proxy-{id}.stderr"));
        file::ensure_parent(&log)?;
        let stderr = fs::OpenOptions::new()
            .append(true)
            .create(true)
            .mode(0o600)
            .open(&log)
            .map_err(|e| io_error(&log, e))?;
        let mut command = tokio::process::Command::new(executable);
        command
            .args([
                "_api_proxy",
                "--port",
                "0",
                "--upstream-url",
                plan["upstream_base_url"].as_str().unwrap_or(""),
                "--upstream-model",
                plan["model"].as_str().unwrap_or(""),
                "--alias",
                plan["client_model"].as_str().unwrap_or(""),
                "--owner",
                id,
                "--generation",
                generation,
                "--available-endpoints",
                &plan["available_endpoints"].to_string(),
                "--reasoning-map",
                &plan["reasoning_mapping"].to_string(),
            ])
            .env_clear()
            .envs(env)
            .env("HOME", &paths.home)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(stderr)
            .kill_on_drop(true);
        unsafe {
            command.pre_exec(|| {
                if libc::setsid() < 0 {
                    Err(std::io::Error::last_os_error())
                } else {
                    Ok(())
                }
            });
        }
        let mut child = command.spawn().map_err(|e| io_error(executable, e))?;
        let mut reader = BufReader::new(child.stdout.take().unwrap());
        let mut line = String::new();
        let mut cancel = subprocess::cancellation_receiver();
        let ready = tokio::select! {
            value=tokio::time::timeout(timeout,reader.read_line(&mut line))=>match value {
                Ok(Ok(_))=>line.trim().parse::<u16>().ok().filter(|p|*p>0).ok_or_else(||invalid("API proxy failed to report a valid port")),
                Ok(Err(_))=>Err(invalid("Cannot read API proxy startup")),
                Err(_)=>Err(invalid("API proxy startup timed out")),
            },
            _=subprocess::wait_cancelled(&mut cancel)=>Err(invalid("Launch cancelled")),
        };
        drop(reader);
        let identity = child
            .id()
            .and_then(Process::read)
            .filter(|p| belongs(paths, p, id, generation))
            .map(|p| p.identity);
        match (ready, identity) {
            (Ok(port), Some(identity)) => Ok(Self {
                child,
                identity,
                port,
            }),
            (ready, _) => {
                let _ = child.kill().await;
                let _ = child.wait().await;
                Err(ready
                    .err()
                    .unwrap_or_else(|| invalid("Cannot verify API proxy owner")))
            }
        }
    }
    pub fn base_url(&self) -> String {
        format!("http://127.0.0.1:{}", self.port)
    }
    pub fn metadata(&self) -> Value {
        json!({"proxy_pid":self.identity.pid,"proxy_identity":self.identity,"proxy_port":self.port,"proxy_base_url":self.base_url()})
    }
    pub async fn wait(&mut self) {
        let _ = self.child.wait().await;
    }
    pub async fn stop(&mut self) {
        let _ = self.identity.signal(libc::SIGTERM);
        if tokio::time::timeout(Duration::from_secs(2), self.child.wait())
            .await
            .is_err()
        {
            let _ = self.child.kill().await;
            let _ = self.child.wait().await;
        }
    }
    pub fn clear_metadata(
        &self,
        store: &AgentStore,
        id: &str,
        generation: &str,
        error: Option<&str>,
    ) -> Result<()> {
        store.transaction(|records| {
            if let Some(record) = records
                .iter_mut()
                .find(|r| r.id() == Some(id) && r.text("launch_id") == Some(generation))
            {
                if let Some(mut api) = record
                    .get("api")
                    .cloned()
                    .filter(|a| a["proxy_identity"] == json!(self.identity))
                {
                    api["proxy_pid"] = (Value::Null).into();
                    api["proxy_identity"] = (Value::Null).into();
                    api["proxy_error"] = (json!(error)).into();
                    record.merge_unix(cam_json::unix_json!({"api":api}).as_object().unwrap());
                }
            }
            Ok(())
        })
    }
}
pub async fn wait_child(proxy: &mut Option<ManagedProxy>) {
    match proxy {
        Some(proxy) => proxy.wait().await,
        None => std::future::pending().await,
    }
}
