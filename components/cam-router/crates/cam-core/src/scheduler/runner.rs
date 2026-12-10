//! Tick claims durable work; detached workers own opaque command execution.
use super::{enabled, invalid, number, same_host, schedule, store, string, Context};
use crate::{info, io_error, process_identity::Process, Result};
use cam_json::{unix_json as json, UnixPath, UnixValue as Value};
use std::{
    fs::OpenOptions,
    os::unix::{fs::OpenOptionsExt, process::CommandExt},
    process::{Command, Stdio},
    time::{Duration, Instant},
};

impl Context {
    pub fn runs(&self) -> std::path::PathBuf {
        self.root().join("runs.jsonl")
    }
    fn run_event(&self, record: Value) -> Result<()> {
        store::append(&self.runs(), record)
    }
    fn heartbeat(&self, status: &str, started: &str, error: Option<&str>) -> Result<()> {
        store::write(
            &self.root().join("state.json"),
            &json!({"version":1,"last_tick_started_at":started,"last_tick_completed_at":schedule::iso(schedule::now()),"last_tick_status":status,"last_tick_host":info::hostname()?,"last_tick_pid":std::process::id(),"last_error":error}),
        )
    }
    pub fn recycle_job(&self, job: &Value, reason: &str) -> Result<()> {
        // Keep the active record if archiving fails; never delete its evidence.
        let path = store::archive(&self.root().join("archive"), job, reason, false)?;
        self.jobs().delete(string(job, "id"))?;
        self.run_event(json!({"event":"job_recycled","job_id":job["id"],"job_name":job["name"],"reason":reason,"archive_path":UnixPath::from(path)}))?;
        self.emit(
            "cron_job_recycled",
            json!({"job_id":job["id"],"reason":reason}),
        );
        Ok(())
    }
    pub fn spawn_run(&self, run_id: &str) -> Result<u32> {
        super::safe_id(run_id)?;
        let path = self.root().join("logs").join(format!("{run_id}.log"));
        crate::file::ensure_parent(&path)?;
        let output = OpenOptions::new()
            .append(true)
            .create(true)
            .mode(0o600)
            .open(&path)
            .map_err(|e| io_error(&path, e))?;
        let mut command = Command::new(&self.executable);
        command
            .args(["cron", "run", run_id])
            .env_clear()
            .envs(&self.env)
            .env("HOME", &self.paths.home)
            .stdin(Stdio::null())
            .stderr(output.try_clone().map_err(|e| io_error(&path, e))?)
            .stdout(output);
        unsafe {
            command.pre_exec(|| {
                if libc::setsid() < 0 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
        Ok(command
            .spawn()
            .map_err(|e| io_error(&self.executable, e))?
            .id())
    }
    pub async fn tick(&self, time: schedule::Clock) -> Result<Value> {
        self.tick_with(time, |id| self.spawn_run(id)).await
    }
    pub async fn tick_with<F>(&self, time: schedule::Clock, mut spawn: F) -> Result<Value>
    where
        F: FnMut(&str) -> Result<u32>,
    {
        let runtime = self.ensure_runtime()?;
        let started = schedule::iso(schedule::now());
        let host = info::hostname()?;
        let _lock = match store::try_lock(&runtime.join("tick.lock"))? {
            Some(lock) => lock,
            None => {
                self.run_event(
                    json!({"event":"tick_skipped_locked","host":host,"pid":std::process::id()}),
                )?;
                return Ok(json!({"status":"skipped_locked","queued":0}));
            }
        };
        let human = self.root().join("cron.log");
        crate::file::ensure_parent(&human)?;
        OpenOptions::new()
            .create(true)
            .append(true)
            .mode(0o600)
            .open(&human)
            .map_err(|e| io_error(&human, e))?;
        self.run_event(json!({"event":"tick_started","source":"system-cron","host":host,"pid":std::process::id()}))?;
        self.emit("cron_tick", json!({"host":host}));
        let config = match store::config(&self.paths) {
            Ok(config) => config,
            Err(error) => {
                let text = error.to_string();
                self.run_event(
                    json!({"event":"tick_aborted","reason":"corrupt_config","error":text}),
                )?;
                self.heartbeat("error", &started, Some(&text))?;
                return Ok(
                    json!({"status":"error","error":format!("corrupt config: {text}"),"queued":0}),
                );
            }
        };
        if !enabled(&config) {
            self.run_event(json!({"event":"tick_disabled","reason":"config_enabled_false"}))?;
            self.heartbeat("disabled", &started, None)?;
            return Ok(json!({"status":"disabled","queued":0}));
        }
        let mut queued = 0;
        {
            let jobs = self.jobs();
            let _jobs = jobs.lock()?;
            jobs.migrate(&host, time)?;
            let bad = jobs.corrupt_files()?;
            if !bad.is_empty() {
                let error = format!(
                    "corrupt job files: {}",
                    bad.iter()
                        .map(|p| p.display().to_string())
                        .collect::<Vec<_>>()
                        .join(", ")
                );
                self.run_event(
                    json!({"event":"tick_aborted","reason":"corrupt_job_files","files":bad.iter().map(|p|UnixPath::from(p.as_path())).collect::<Vec<_>>()}),
                )?;
                self.heartbeat("error", &started, Some(&error))?;
                return Ok(json!({"status":"error","error":error,"queued":0}));
            }
            for job in jobs.jobs()? {
                // Shared HOME does not authorize a node to recycle another
                // host's records, including expired records.
                if !string(&job, "host").is_empty()
                    && same_host(string(&job, "host"), &host)
                    && schedule::parse_iso(string(&job["policy"], "expires_at"))
                        .map(|date| date <= time)
                        .unwrap_or(false)
                {
                    self.recycle_job(&job, "expired")?;
                }
            }
            let max = number(&config["tick"]["max_jobs_per_tick"], 20);
            for mut job in jobs.jobs()? {
                if queued >= max {
                    break;
                }
                if !enabled(&job) {
                    continue;
                }
                let job_host = string(&job, "host");
                if job_host.is_empty() || !same_host(job_host, &host) {
                    let mut event = json!({"event":"job_skipped_host","job_id":job["id"],"job_name":job["name"],"current_host":host});
                    if job_host.is_empty() {
                        event["reason"] = json!("missing_host");
                    } else {
                        event["job_host"] = json!(job_host);
                    }
                    self.run_event(event)?;
                    continue;
                }
                let due = match schedule::due(&job, time) {
                    Some(due) => due,
                    None => continue,
                };
                if store::records(&self.runs()).iter().any(|row| {
                    row["event"] == "run_queued"
                        && row["job_id"] == job["id"]
                        && row["due_at"] == due
                }) {
                    continue;
                }
                let run_id = format!("r{}", &uuid::Uuid::new_v4().simple().to_string()[..9]);
                self.run_event(json!({"event":"run_queued","run_id":run_id,"job_id":job["id"],"job_name":job["name"],"due_at":due,"host":host}))?;
                job["schedule"] = schedule::advance(&job["schedule"], time)?;
                job["state"]["last_due_at"] = json!(due);
                job["state"]["last_run_id"] = json!(run_id);
                job["state"]["updated_at"] = json!(schedule::iso(schedule::now()));
                jobs.save(&job)?;
                if let Err(error) = spawn(&run_id) {
                    self.run_event(json!({"event":"run_spawn_failed","run_id":run_id,"error":error.to_string()}))?;
                }
                queued += 1;
            }
        }
        let loops = match self.tick_loops(time).await {
            Ok(n) => n,
            Err(error) => {
                self.run_event(json!({"event":"loop_tick_failed","error":error.to_string()}))?;
                0
            }
        };
        self.heartbeat("ok", &started, None)?;
        Ok(json!({"status":"ok","queued":queued,"loops_dispatched":loops}))
    }
    pub async fn run(&self, run_id: &str) -> Result<Value> {
        super::safe_id(run_id)?;
        let _claim =
            match store::try_lock(&self.root().join("run-locks").join(format!("{run_id}.lock")))? {
                Some(lock) => lock,
                None => return Ok(json!({"status":"started"})),
            };
        let (mut queued, mut started, mut terminal) = (None, false, false);
        for event in store::records(&self.runs())
            .into_iter()
            .filter(|r| r["run_id"] == run_id)
        {
            match string(&event, "event") {
                "run_queued" => queued = Some(event),
                "run_started" => started = true,
                "run_succeeded" | "run_failed" | "run_timed_out" => terminal = true,
                _ => (),
            }
        }
        let queued = match queued {
            Some(queued) => queued,
            None => {
                return Ok(
                    json!({"status":"missing","error":format!("no run_queued record for {run_id}")}),
                )
            }
        };
        if terminal || started {
            return Ok(json!({"status":if terminal{"terminal"}else{"started"}}));
        }
        let host = info::hostname()?;
        let job_id = string(&queued, "job_id");
        let due = &queued["due_at"];
        if !string(&queued, "host").is_empty() && !same_host(string(&queued, "host"), &host) {
            self.run_event(json!({"event":"run_skipped_host","run_id":run_id,"job_id":job_id,"job_host":queued["host"],"current_host":host}))?;
            return Ok(json!({"status":"skipped_host"}));
        }
        let job = match self.jobs().find(job_id)? {
            Some(job) => job,
            None => {
                self.run_event(json!({"event":"run_failed","run_id":run_id,"job_id":job_id,"due_at":due,"error":"job file missing","exit_code":127,"attempts":0}))?;
                return Ok(json!({"status":"no_job"}));
            }
        };
        if string(&job, "host").is_empty() || !same_host(string(&job, "host"), &host) {
            self.run_event(json!({"event":"run_skipped_host","run_id":run_id,"job_id":job_id,"job_host":job["host"],"current_host":host}))?;
            return Ok(json!({"status":"skipped_host"}));
        }
        let command = &job["command"];
        let argv = command["argv"].as_array().filter(|a| !a.is_empty());
        let shell = command["shell"].as_text().filter(|s| !s.is_empty());
        if argv.is_none() && shell.is_none() {
            self.run_event(json!({"event":"run_failed","run_id":run_id,"job_id":job_id,"due_at":due,"error":"job has no command","exit_code":127,"attempts":0}))?;
            return Ok(json!({"status":"no_command"}));
        }
        let log_path = self.root().join("logs").join(format!("{run_id}.log"));
        crate::file::ensure_parent(&log_path)?;
        self.run_event(json!({"event":"run_started","run_id":run_id,"job_id":job_id,"due_at":due,"pid":std::process::id(),"log_path":UnixPath::from(log_path.as_path())}))?;
        self.emit("cron_run_started", json!({"job_id":job_id,"run_id":run_id}));
        let start = Instant::now();
        let outcome = async {
            let output = OpenOptions::new()
                .create(true)
                .append(true)
                .mode(0o600)
                .open(&log_path)
                .map_err(|e| io_error(&log_path, e))?;
            let mut child = if let Some(argv) = argv {
                let words = argv
                    .iter()
                    .map(|s| {
                        s.as_text()
                            .ok_or_else(|| invalid("cron argv entries must be strings"))?
                            .to_os_string()
                            .map_err(|e| invalid(e.to_string()))
                    })
                    .collect::<Result<Vec<_>>>()?;
                let mut child = tokio::process::Command::new(&words[0]);
                child.args(&words[1..]);
                child
            } else {
                let mut child = tokio::process::Command::new("/bin/sh");
                child.arg("-c").arg(
                    shell
                        .unwrap()
                        .to_os_string()
                        .map_err(|e| invalid(e.to_string()))?,
                );
                child
            };
            child
                .env_clear()
                .envs(&self.env)
                .stdin(Stdio::inherit())
                .stdout(output.try_clone().map_err(|e| io_error(&log_path, e))?)
                .stderr(output)
                .kill_on_drop(true);
            if let Some(cwd) = command["cwd"].as_text().filter(|s| !s.is_empty()) {
                child.current_dir(cwd.to_os_string().map_err(|e| invalid(e.to_string()))?);
            }
            unsafe {
                child.pre_exec(|| {
                    if libc::setsid() < 0 {
                        return Err(std::io::Error::last_os_error());
                    }
                    Ok(())
                });
            }
            let mut child = child.spawn().map_err(|e| invalid(e.to_string()))?;
            let identity = child.id().and_then(Process::read).map(|p| p.identity);
            let seconds = super::number_or(&command["timeout_seconds"], 60);
            match tokio::time::timeout(Duration::from_secs(seconds.max(0) as u64), child.wait())
                .await
            {
                Ok(result) => {
                    let status = result.map_err(|e| invalid(e.to_string()))?;
                    use std::os::unix::process::ExitStatusExt;
                    Ok((
                        status
                            .code()
                            .unwrap_or_else(|| -status.signal().unwrap_or(1)),
                        false,
                        None,
                    ))
                }
                Err(_) => {
                    if let Some(identity) = identity.filter(|i| i.alive()) {
                        unsafe {
                            libc::kill(-(identity.pid as i32), libc::SIGKILL);
                        }
                    }
                    let _ = child.kill().await;
                    let _ = child.wait().await;
                    Ok((124, true, Some(format!("timeout after {seconds}s"))))
                }
            }
        }
        .await;
        let (exit, timed_out, error) =
            outcome.unwrap_or_else(|e: crate::Error| (127, false, Some(e.to_string())));
        let duration = start.elapsed().as_secs_f64();
        let success = exit == 0;
        let jobs = self.jobs();
        let _jobs = jobs.lock()?;
        let fresh = jobs.find(job_id)?;
        let active = fresh.is_some();
        let mut target = fresh.unwrap_or(job.clone());
        target["state"]["attempts"] = json!(if success {
            0
        } else {
            number(&target["state"]["attempts"], 0) + 1
        });
        target["state"]["last_status"] = json!(if success {
            "exit_0"
        } else if timed_out {
            "timeout"
        } else {
            "failed"
        });
        target["state"]["last_run_id"] = json!(run_id);
        target["state"]["last_due_at"] = due.clone();
        target["state"]["updated_at"] = json!(schedule::iso(schedule::now()));
        // A running job removed by the user must never reappear on completion.
        if active {
            jobs.save(&target)?;
        }
        let event = if success {
            "run_succeeded"
        } else if timed_out {
            "run_timed_out"
        } else {
            "run_failed"
        };
        let mut record = json!({"event":event,"run_id":run_id,"job_id":job_id,"due_at":due,"exit_code":exit,"duration_seconds":(duration*1000.0).round()/1000.0});
        if !success {
            record["attempts"] = target["state"]["attempts"].clone();
            record["error"] = json!(error
                .clone()
                .unwrap_or_else(|| format!("command exited {exit}")));
        }
        self.run_event(record)?;
        self.emit(
            &format!("cron_{event}"),
            if success {
                json!({"job_id":job_id,"run_id":run_id})
            } else {
                json!({"job_id":job_id,"run_id":run_id,"exit_code":exit})
            },
        );
        if active
            && (success && target["schedule"]["type"] == "once"
                || !success
                    && number(&target["state"]["attempts"], 0)
                        >= super::number_or(&target["policy"]["max_attempts"], 3))
        {
            self.recycle_job(
                &target,
                if success {
                    "once_completed"
                } else {
                    "too_many_failures"
                },
            )?;
        }
        Ok(if success {
            json!({"status":"succeeded","exit_code":0,"duration_seconds":duration})
        } else {
            json!({"status":event,"exit_code":exit,"duration_seconds":duration,"error":error})
        })
    }
}
