//! One node-local scheduler. Stored PIDs are hints, not signal authority.
use super::{enabled, invalid, same_host, schedule, store, string, Context};
use crate::{
    info, io_error, process,
    process_identity::{Identity, Process},
    Result,
};
use cam_json::{unix_json as json, UnixValue as Value};
use std::{
    fs,
    os::unix::{
        fs::{DirBuilderExt, MetadataExt, PermissionsExt},
        process::CommandExt,
    },
    path::PathBuf,
    process::{Command, Stdio},
    time::Duration,
};

impl Context {
    pub fn runtime(&self) -> PathBuf {
        let temp = ["TMPDIR", "TMP", "TEMP"]
            .iter()
            .filter_map(|key| self.env.get(*key))
            .map(PathBuf::from)
            .find(|p| p.is_dir())
            .unwrap_or_else(|| PathBuf::from("/tmp"));
        temp.join(format!("camc-{}", unsafe { libc::getuid() }))
            .join("cron")
    }
    pub fn ensure_runtime(&self) -> Result<PathBuf> {
        let path = self.runtime();
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&path)
            .map_err(|e| io_error(&path, e))?;
        let meta = fs::metadata(&path).map_err(|e| io_error(&path, e))?;
        if meta.uid() != unsafe { libc::getuid() } {
            return Err(invalid("cron runtime directory is not owned by this user"));
        }
        if meta.mode() & 0o077 != 0 {
            fs::set_permissions(&path, fs::Permissions::from_mode(0o700))
                .map_err(|e| io_error(&path, e))?;
        }
        Ok(path)
    }
    pub fn scheduler_state(&self) -> Value {
        store::read(&self.runtime().join("state.json"))
            .ok()
            .filter(Value::is_object)
            .unwrap_or(json!({}))
    }
    fn scheduler_process(&self, state: &Value) -> Option<Identity> {
        let pid = state["pid"].as_u64().filter(|n| *n <= u32::MAX as u64)? as u32;
        let generation = string(state, "generation");
        if generation.is_empty() {
            return None;
        }
        let process = Process::read(pid)?;
        if !process.is_daemon("_cron_scheduler", generation) || !process.home_is(&self.paths.home) {
            return None;
        }
        if let Some(birth) = state["identity"]["start_ticks"].as_u64() {
            if process.identity.start_ticks != birth {
                return None;
            }
        }
        Some(process.identity)
    }
    pub fn scheduler_present(&self) -> bool {
        self.scheduler_process(&self.scheduler_state()).is_some()
    }
    pub fn has_work(&self) -> Result<bool> {
        let host = info::hostname()?;
        if self.jobs().jobs()?.iter().any(|job| {
            enabled(job) && !string(job, "host").is_empty() && same_host(string(job, "host"), &host)
        }) {
            return Ok(true);
        }
        let agents = crate::store::AgentStore::new(self.paths.agents());
        for owner in store::LoopStore::owners(&self.paths)? {
            if let Ok(envelope) = self.loops(&owner)?.load() {
                for record in envelope["loops"].as_array().unwrap() {
                    let host = record["owner"]["hostname"]
                        .as_str()
                        .filter(|s| !s.trim().is_empty())
                        .map(str::to_owned)
                        .or_else(|| {
                            agents
                                .get(&owner)
                                .ok()
                                .flatten()
                                .and_then(|r| r.text("hostname").map(str::to_owned))
                        })
                        .unwrap_or_default();
                    if enabled(record) && !host.is_empty() && same_host(&host, &info::hostname()?) {
                        return Ok(true);
                    }
                }
            }
        }
        Ok(false)
    }
    pub async fn ensure_scheduler(&self, restart: bool) -> Result<Value> {
        let runtime = self.ensure_runtime()?;
        let _start = match store::try_lock(&runtime.join("start.lock"))? {
            Some(lock) => lock,
            None => return Ok(json!({"status":"starting"})),
        };
        let state = self.scheduler_state();
        if let Some(identity) = self.scheduler_process(&state) {
            if !restart {
                return Ok(
                    json!({"status":"running","pid":identity.pid,"generation":state["generation"]}),
                );
            }
            identity.terminate(Duration::from_secs(2)).await?;
            let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
            while !identity.exited() && tokio::time::Instant::now() < deadline {
                tokio::time::sleep(Duration::from_millis(25)).await;
            }
            if !identity.exited() {
                return Ok(json!({"status":"restart_unverified"}));
            }
        } else if restart
            && state["pid"]
                .as_u64()
                .and_then(|p| u32::try_from(p).ok())
                .and_then(Process::read)
                .is_some()
        {
            return Ok(json!({"status":"restart_unverified"}));
        }
        // An unrecorded native daemon holding its lease must not be duplicated.
        let probe = match store::try_lock(&runtime.join("daemon.lock"))? {
            Some(lock) => lock,
            None => return Ok(json!({"status":"starting"})),
        };
        let generation = uuid::Uuid::new_v4().simple().to_string();
        let started = schedule::iso(schedule::now());
        store::write(
            &runtime.join("state.json"),
            &json!({"pid":null,"generation":generation,"started_at":started}),
        )?;
        drop(probe);
        let mut command = Command::new(&self.executable);
        command
            .args(["_cron_scheduler", &generation])
            .env_clear()
            .envs(&self.env)
            .env("HOME", &self.paths.home)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        unsafe {
            command.pre_exec(|| {
                if libc::setsid() < 0 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
        let child = command.spawn().map_err(|e| io_error(&self.executable, e))?;
        let identity = Process::read(child.id()).map(|p| p.identity);
        let state = json!({"pid":child.id(),"generation":generation,"started_at":started,"identity":identity});
        store::write(&runtime.join("state.json"), &state)?;
        Ok(json!({"status":"starting","pid":child.id(),"generation":generation}))
    }
    pub async fn repair_scheduler(&self, restart: bool) -> Result<Option<Value>> {
        self.jobs().validate()?;
        if self.has_work()? || (restart && self.scheduler_present()) {
            self.ensure_scheduler(restart).await.map(Some)
        } else {
            Ok(None)
        }
    }
    pub async fn run_scheduler(&self, generation: &str) -> Result<()> {
        if generation.is_empty() {
            return Err(invalid("scheduler generation is required"));
        }
        let runtime = self.ensure_runtime()?;
        let _lease = match store::try_lock(&runtime.join("daemon.lock"))? {
            Some(lock) => lock,
            None => return Ok(()),
        };
        let state = self.scheduler_state();
        if state["generation"] != generation {
            return Ok(());
        }
        let identity = crate::process_identity::current()?;
        store::write(
            &runtime.join("state.json"),
            &json!({"pid":identity.pid,"generation":generation,"started_at":state.get("started_at"),"identity":identity}),
        )?;
        loop {
            if self.scheduler_state()["generation"] != generation {
                return Ok(());
            }
            // Keep this launch path, so replacing a deployed native binary
            // makes subsequent ticks use the replacement. Never switch to an
            // unrelated installed Python CLI while testing a native candidate.
            let _ = process::run_with(
                &self.executable,
                &["cron".into(), "tick".into()],
                Some(&self.env),
                None,
                Duration::from_secs(55),
            )
            .await;
            let delay = 60 - chrono::Utc::now().timestamp().rem_euclid(60);
            tokio::time::sleep(Duration::from_secs(delay as u64)).await;
        }
    }
}
