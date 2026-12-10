//! One owned, foreground SSH forward per machine with reconnect and mailbox
//! flushing. Authentication/environment is resolved once by the SSH adapter.
use super::{
    daemon::{self, Daemon},
    invalid, name, now, read_json, ssh, wire, write_json,
};
use crate::{file, io_error, process_identity::Process, Result};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{fs, os::unix::fs::OpenOptionsExt, process::Stdio, time::Duration};
use tokio::{
    net::TcpStream,
    time::{timeout, Instant},
};

impl Daemon {
    pub fn machine(&self, id: &str) -> Result<Value> {
        name(id)?;
        self.context
            .machines()?
            .into_iter()
            .find(|m| m["name"] == id)
            .ok_or_else(|| invalid(format!("no ssh machine '{id}'")))
    }
    pub fn keeper_identity(&self, id: &str) -> Option<crate::process_identity::Identity> {
        let card = self.context.tunnel_card(id).ok().flatten().or_else(|| {
            read_json(
                &self
                    .context
                    .paths
                    .cam_dir
                    .join("pids")
                    .join(format!("tunnel-{id}.pid")),
            )
        })?;
        self.identity(&card, "_tunnel_keep", id)
    }
    pub async fn up(&self, id: &str) -> Result<bool> {
        self.machine(id)?;
        let dir = self.context.ensure_node_dir()?;
        let _start = file::lock_cancellable(&dir.join(format!("keeper-{id}-start.lock"))).await?;
        if self.keeper_identity(id).is_some() {
            return Ok(false);
        }
        let lease = daemon::try_lock(&dir.join(format!("keeper-{id}.lock")))?
            .ok_or_else(|| invalid("tunnel keeper is already starting"))?;
        drop(lease);
        let mut child = self.spawn(
            &["_tunnel_keep".into(), id.into()],
            &self
                .context
                .paths
                .cam_dir
                .join("logs")
                .join(format!("tunnel-{id}.log")),
        )?;
        let pid = child.id().ok_or_else(|| invalid("keeper has no PID"))?;
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline {
            if let Some(identity) = self.keeper_identity(id) {
                if identity.pid == pid {
                    daemon::reaper(child);
                    return Ok(true);
                }
            }
            if child
                .try_wait()
                .map_err(|e| io_error(&self.executable, e))?
                .is_some()
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        let _ = child.kill().await;
        let _ = child.wait().await;
        Err(invalid("tunnel keeper failed to start; see its log"))
    }
    pub async fn down(&self, id: &str) -> Result<bool> {
        name(id)?;
        let dir = self.context.ensure_node_dir()?;
        let _start = file::lock_cancellable(&dir.join(format!("keeper-{id}-start.lock"))).await?;
        let identity = self.keeper_identity(id);
        if let Some(identity) = &identity {
            identity.terminate(Duration::from_secs(5)).await?;
        }
        let deadline = Instant::now() + Duration::from_secs(2);
        while identity.as_ref().map(|i| !i.exited()).unwrap_or(false) && Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        if identity.as_ref().map(|i| !i.exited()).unwrap_or(false) {
            return Err(invalid("keeper exit could not be verified"));
        }
        let card = self.context.tunnel_card(id)?.unwrap_or(json!({}));
        // A recorded child PID alone is not authority. Match birth, HOME and
        // the exact forwarding argv before cleaning an orphan after a crash.
        if let Some(pid) = card["ssh_pid"].as_u64().and_then(|n| u32::try_from(n).ok()) {
            if let Some(p) = Process::read(pid) {
                let expected =
                    card["ssh_identity"]["start_ticks"].as_u64() == Some(p.identity.start_ticks);
                let machine = self.machine(id).ok();
                let argv = machine.as_ref().and_then(|m| {
                    ssh::forward_args(
                        &self.context,
                        m,
                        u16::try_from(card["local_port"].as_u64()?).ok()?,
                        u16::try_from(card["remote_port"].as_u64()?).ok()?,
                    )
                    .ok()
                });
                if expected
                    && p.home_is(&self.context.paths.home)
                    && argv
                        .map(|a| {
                            p.is_tool("ssh")
                                && matches!(p.argv.len().checked_sub(a.len()), Some(1 | 2))
                                && p.argv[p.argv.len() - a.len()..]
                                    .iter()
                                    .zip(a.iter())
                                    .all(|(s, a)| s.as_str() == a.to_string_lossy())
                        })
                        .unwrap_or(false)
                {
                    p.identity.terminate(Duration::from_secs(2)).await?;
                }
            }
        }
        // For native masters the private, per-user/home control socket is the
        // final orphan sweep; it never addresses remote.py's shared master.
        if let Ok(machine) = self.machine(id) {
            let control = ssh::control_path(&self.context, &machine);
            if std::fs::symlink_metadata(&control)
                .map(|m| {
                    use std::os::unix::fs::{FileTypeExt, MetadataExt};
                    m.file_type().is_socket() && m.uid() == unsafe { libc::getuid() }
                })
                .unwrap_or(false)
            {
                let args = vec![
                    "-O".into(),
                    "exit".into(),
                    "-S".into(),
                    control.into_os_string(),
                    ssh::target(&machine)?.into(),
                ];
                let _ = crate::process::run_with(
                    &self.ssh_program()?,
                    &args,
                    Some(&self.context.env),
                    None,
                    Duration::from_secs(5),
                )
                .await;
            }
        }
        let mut stopped = card;
        stopped["state"] = json!("stopped");
        stopped["ts"] = json!(now());
        self.context.publish_keeper(id, &stopped)?;
        let public = self
            .context
            .paths
            .cam_dir
            .join("pids")
            .join(format!("tunnel-{id}.pid"));
        if read_json(&public).and_then(|c| c["pid"].as_u64())
            == identity.as_ref().map(|i| i.pid as u64)
        {
            let _ = fs::remove_file(public);
        }
        Ok(identity.is_some())
    }
    pub async fn keep(&self, id: &str) -> Result<()> {
        let signal = daemon::stop_signal()?;
        self.machine(id)?;
        let dir = self.context.ensure_node_dir()?;
        let _lease = match daemon::try_lock(&dir.join(format!("keeper-{id}.lock")))? {
            Some(lease) => lease,
            None => return Ok(()),
        };
        let card =
            self.card(json!({"machine":id,"state":"connecting","reconnects":0,"ts":now()}))?;
        self.context.publish_keeper(id, &card)?;
        let public = self
            .context
            .paths
            .cam_dir
            .join("pids")
            .join(format!("tunnel-{id}.pid"));
        write_json(&public, &card)?;
        let (cancel, receiver) = tokio::sync::watch::channel(false);
        let stop = tokio::spawn(async move {
            signal.await;
            let _ = cancel.send(true);
        });
        let result = crate::process::with_cancellation(receiver, self.keep_loop(id)).await;
        stop.abort();
        let _ = stop.await;
        let mut card = self.context.tunnel_card(id)?.unwrap_or(card);
        card["state"] = json!(if result.is_ok() { "stopped" } else { "down" });
        card["ts"] = json!(now());
        self.context.publish_keeper(id, &card)?;
        if read_json(&public).and_then(|c| c["pid"].as_u64()) == Some(std::process::id() as u64) {
            let _ = fs::remove_file(public);
        }
        result
    }
    async fn keep_loop(&self, id: &str) -> Result<()> {
        let mut backoff = 5u64;
        let mut reconnects = 0u64;
        let mut synced = false;
        loop {
            if crate::process::check_cancelled().is_err() {
                return Ok(());
            }
            let machine = match self.machine(id) {
                Ok(machine) => machine,
                Err(_) => return Ok(()),
            };
            self.keeper_state(id, "connecting", reconnects, None)?;
            let prepared = async {
                let result = self
                    .ssh_run(&machine, &ssh::serve_command(&machine), 90)
                    .await?;
                let remote = if result.success {
                    result
                        .stdout
                        .split_whitespace()
                        .collect::<Vec<_>>()
                        .windows(2)
                        .find_map(|a| (a[0] == "ok").then(|| a[1].parse::<u16>().ok()).flatten())
                        .filter(|p| *p > 0)
                } else {
                    None
                };
                let remote = remote.ok_or_else(|| invalid("remote serve ensure failed"))?;
                let script = format!(
                    "cat {}/.cam/tunnel/token",
                    ssh::remote_path(&ssh::remote_home(&machine))
                );
                let command = format!("/bin/sh -c {}", shell_words::quote(&script));
                let output = self.ssh_run(&machine, &command, 15).await?;
                if !output.success || output.stdout.trim().is_empty() {
                    return Err(invalid("remote token fetch failed"));
                }
                let token = output.stdout.trim().to_owned();
                file::atomic_write(
                    &self
                        .context
                        .paths
                        .cam_dir
                        .join("tunnels")
                        .join(format!("{id}.token")),
                    format!("{token}\n").as_bytes(),
                )?;
                let local = self.pick_local_port(&machine).await?;
                Ok((local, remote, token))
            }
            .await;
            let (local, remote, token) = match prepared {
                Ok(value) => value,
                Err(error) => {
                    if crate::process::check_cancelled().is_err() {
                        return Ok(());
                    }
                    if !synced {
                        let result = self.sync_remote(&machine).await;
                        synced = true;
                        match result {
                            Ok(()) => continue,
                            Err(sync) => {
                                self.keeper_state(
                                    id,
                                    "down",
                                    reconnects,
                                    Some(&format!("{error}; sync: {sync}")),
                                )?;
                                if !pause(backoff).await {
                                    return Ok(());
                                }
                                backoff = (backoff * 2).min(60);
                                continue;
                            }
                        }
                    }
                    self.keeper_state(id, "down", reconnects, Some(&error.to_string()))?;
                    if !pause(backoff).await {
                        return Ok(());
                    }
                    backoff = (backoff * 2).min(60);
                    continue;
                }
            };
            let args = ssh::forward_args(&self.context, &machine, local, remote)?;
            let log = self
                .context
                .paths
                .cam_dir
                .join("logs")
                .join(format!("tunnel-{id}.log"));
            file::ensure_parent(&log)?;
            let output = fs::OpenOptions::new()
                .create(true)
                .append(true)
                .mode(0o600)
                .open(&log)
                .map_err(|e| io_error(&log, e))?;
            let mut cmd = tokio::process::Command::new(self.ssh_program()?);
            cmd.args(&args)
                .env_clear()
                .envs(&self.context.env)
                .env("HOME", &self.context.paths.home)
                .stdin(Stdio::null())
                .stderr(output.try_clone().map_err(|e| io_error(&log, e))?)
                .stdout(output)
                .kill_on_drop(true);
            let mut child = cmd.spawn().map_err(|e| io_error(&log, e))?;
            self.context.publish_keeper(id,&self.card(json!({"machine":id,"state":"connecting","local_port":local,"remote_port":remote,"ssh_pid":child.id(),"ssh_identity":child.id().and_then(Process::read).map(|p|p.identity),"reconnects":reconnects,"ts":now()}))?)?;
            let deadline = Instant::now() + Duration::from_secs(10);
            let mut up = false;
            let request = json!({"id":uuid::Uuid::new_v4().simple().to_string(),"argv":[]});
            while Instant::now() < deadline
                && child.try_wait().map_err(|e| io_error(&log, e))?.is_none()
            {
                if crate::process::check_cancelled().is_err() {
                    break;
                }
                if matches!(wire::call(local,&token,&request,Instant::now()+Duration::from_millis(500)).await,Ok(wire::Delivery::Response(v)) if v["error"]=="missing argv")
                {
                    up = true;
                    break;
                }
                if !pause_fraction(Duration::from_millis(100)).await {
                    break;
                }
            }
            if up {
                backoff = 5;
                synced = false;
                let since = now();
                loop {
                    if crate::process::check_cancelled().is_err()
                        || self.machine(id).is_err()
                        || child.try_wait().map_err(|e| io_error(&log, e))?.is_some()
                    {
                        break;
                    }
                    let card=self.card(json!({"machine":id,"state":"up","local_port":local,"remote_port":remote,"ssh_pid":child.id(),"ssh_identity":child.id().and_then(Process::read).map(|p|p.identity),"since":since,"reconnects":reconnects,"last_error":null,"ts":now()}))?;
                    self.context.publish_keeper(id, &card)?;
                    let _ = self.context.tunnel_flush(&machine).await;
                    if !pause(2).await {
                        break;
                    }
                }
            }
            let _ = child.kill().await;
            let _ = child.wait().await;
            if crate::process::check_cancelled().is_err() || self.machine(id).is_err() {
                return Ok(());
            }
            reconnects += 1;
            self.keeper_state(
                id,
                "down",
                reconnects,
                Some(if up {
                    "SSH forward exited"
                } else {
                    "forward did not come up"
                }),
            )?;
            if !pause(backoff).await {
                return Ok(());
            }
            backoff = (backoff * 2).min(60);
        }
    }
    fn keeper_state(
        &self,
        id: &str,
        state: &str,
        reconnects: u64,
        error: Option<&str>,
    ) -> Result<()> {
        let card=self.card(json!({"machine":id,"state":state,"reconnects":reconnects,"last_error":error,"ts":now()}))?;
        self.context.publish_keeper(id, &card)
    }
    pub async fn pick_local_port(&self, machine: &Value) -> Result<u16> {
        if let Some(port) = machine
            .get("tunnel_port")
            .filter(|v| !v.is_null() && **v != 0)
        {
            return port
                .as_u64()
                .and_then(|p| u16::try_from(p).ok())
                .or_else(|| port.as_str()?.parse().ok())
                .filter(|p| *p > 0)
                .ok_or_else(|| invalid("invalid local tunnel port"));
        }
        let id = machine["name"].as_str().unwrap_or("");
        if let Some(port) = self
            .context
            .tunnel_card(id)?
            .and_then(|v| v["local_port"].as_u64())
            .and_then(|p| u16::try_from(p).ok())
            .filter(|p| *p > 0)
        {
            if !port_open(port).await {
                return Ok(port);
            }
        }
        let hash = Sha256::digest(id.as_bytes());
        let start = hash
            .iter()
            .fold(0usize, |n, b| (n * 256 + *b as usize) % 100);
        for i in 0..100 {
            let port = 42200 + ((start + i) % 100) as u16;
            if !port_open(port).await {
                return Ok(port);
            }
        }
        Err(invalid("no free local tunnel port"))
    }
}
async fn port_open(port: u16) -> bool {
    matches!(
        timeout(
            Duration::from_millis(250),
            TcpStream::connect((std::net::Ipv4Addr::LOCALHOST, port))
        )
        .await,
        Ok(Ok(_))
    )
}
async fn pause(seconds: u64) -> bool {
    pause_fraction(Duration::from_secs(seconds)).await
}
async fn pause_fraction(duration: Duration) -> bool {
    let mut cancel = crate::process::cancellation_receiver();
    tokio::select! {_=crate::process::wait_cancelled(&mut cancel)=>false,_=tokio::time::sleep(duration)=>true}
}
