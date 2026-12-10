use super::{flag, invalid, number, receiver::sql, text, Context};
use crate::{file, io_error, process, record::AgentRecord, Result};
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};
use std::{
    ffi::OsString,
    fs,
    io::Read,
    os::unix::{fs::OpenOptionsExt, io::FromRawFd, process::CommandExt},
    path::Path,
    process::Stdio,
    time::Duration,
};

fn pane_id(id: &str) -> bool {
    id.strip_prefix('%')
        .map(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
        .unwrap_or(false)
}
fn window_id(id: &str) -> bool {
    id.strip_prefix('@')
        .map(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
        .unwrap_or(false)
}
impl Context {
    fn terminal_argv(&self, agent: &AgentRecord) -> Result<Vec<String>> {
        let tmux = self.tmux(agent)?;
        let mut argv = vec![tmux.program.to_string_lossy().into_owned(), "-u".into()];
        if let Some(socket) = tmux.socket {
            argv.extend(["-S".into(), socket.to_string_lossy().into_owned()]);
        }
        Ok(argv)
    }
    async fn terminal_command(&self, base: &[String], rest: &[String]) -> Result<String> {
        let argv = base[1..]
            .iter()
            .chain(rest.iter())
            .map(OsString::from)
            .collect::<Vec<_>>();
        let result = process::run(Path::new(&base[0]), &argv, Duration::from_secs(5)).await?;
        if !result.success {
            return Err(invalid("tmux terminal operation failed"));
        }
        Ok(result.stdout)
    }
    async fn panes(&self, base: &[String], session: &str) -> Result<Vec<Value>> {
        let rest=vec!["list-panes".into(),"-s".into(),"-t".into(),session.into(),"-F".into(),"#{pane_id} #{window_id} #{window_index} #{pane_index} #{pane_width} #{pane_height} #{status}".into()];
        let out = match self.terminal_command(base, &rest).await {
            Ok(out) => out,
            Err(error) => {
                if self
                    .terminal_command(base, &["has-session".into(), "-t".into(), session.into()])
                    .await
                    .is_err()
                {
                    return Ok(Vec::new());
                }
                return Err(error);
            }
        };
        let mut rows = Vec::new();
        for line in out.lines() {
            let fields = line.split_whitespace().collect::<Vec<_>>();
            if fields.len() != 7 || !pane_id(fields[0]) || !window_id(fields[1]) {
                return Err(invalid("invalid terminal identity"));
            }
            let nums = fields[2..6]
                .iter()
                .map(|s| {
                    s.parse::<i64>()
                        .map_err(|_| invalid("invalid terminal geometry"))
                })
                .collect::<Result<Vec<_>>>()?;
            let (window, pane) = (nums[0], nums[1]);
            let primary = window == 0 && pane == 0;
            rows.push(json!({"pane_id":fields[0],"window":fields[1],"window_index":window,"pane_index":pane,"title":if primary{"Agent".into()}else{format!("Terminal {window}{}",if pane>0{format!(".{pane}")}else{String::new()})},"primary":primary,"cols":nums[2],"rows":nums[3],"status_lines":if fields[6]=="off"{0}else{1}}));
        }
        rows.sort_by_key(|p| {
            (
                p["primary"] != true,
                number(p, "window_index", 0),
                number(p, "pane_index", 0),
            )
        });
        Ok(rows)
    }
    pub async fn terminal_request(
        &self,
        action: &str,
        agent: &AgentRecord,
        args: &Value,
    ) -> Result<Value> {
        if args
            .get("launch_id")
            .filter(|v| !v.is_null())
            .map(|v| agent.get("launch_id").map(|a| a != v).unwrap_or(true))
            .unwrap_or(false)
        {
            return Err(invalid("agent launch changed; refresh terminals"));
        }
        let session = agent
            .session_field("tmux_session")
            .and_then(|value| value.as_str())
            .filter(|s| !s.is_empty())
            .ok_or_else(|| invalid("agent has no terminal"))?;
        let base = self.terminal_argv(agent)?;
        let mut current = self.panes(&base, session).await?;
        if action == "terminal.list" {
            return Ok(json!({"panes":current}));
        }
        if action == "terminal.create" {
            let request = text(args, "request_id");
            if !cam_protocol::agent_id(request) {
                return Err(invalid("terminal creation request ID required"));
            }
            let lock_path = file::sibling(&self.state, ".terminals.lock");
            file::ensure_parent(&lock_path)?;
            let lock = fs::OpenOptions::new()
                .create(true)
                .read(true)
                .write(true)
                .mode(0o600)
                .custom_flags(libc::O_NOFOLLOW)
                .open(&lock_path)
                .map_err(|e| io_error(&lock_path, e))?;
            let _lock = file::lock_open_cancellable(lock, &lock_path).await?;
            let previous = {
                let db = self.connection()?;
                db.execute_batch("CREATE TABLE IF NOT EXISTS terminal_creates(agent TEXT,request TEXT,pane TEXT,PRIMARY KEY(agent,request));").map_err(sql)?;
                let row: Option<Option<String>> = db
                    .query_row(
                        "SELECT pane FROM terminal_creates WHERE agent=? AND request=?",
                        params![agent.id(), request],
                        |r| r.get(0),
                    )
                    .optional()
                    .map_err(sql)?;
                row
            };
            if let Some(prior) = previous {
                return match prior {
                    Some(pane) => {
                        Ok(json!({"pane_id":pane,"panes":self.panes(&base,session).await?}))
                    }
                    None => Err(invalid(
                        "terminal creation outcome unknown; refresh terminals before retrying",
                    )),
                };
            }
            current = self.panes(&base, session).await?;
            if current.is_empty() {
                return Err(invalid("agent tmux session is not running"));
            }
            if current.len() >= 8 {
                return Err(invalid(
                    "close a terminal before creating another (8-terminal limit)",
                ));
            }
            let index = current
                .iter()
                .map(|p| number(p, "window_index", 0))
                .max()
                .unwrap_or(0)
                + 1;
            let path = agent
                .text("context_path")
                .or_else(|| agent.text("path"))
                .unwrap_or(self.paths.home.to_str().unwrap_or(""));
            if !Path::new(path).is_absolute() || !Path::new(path).is_dir() {
                return Err(invalid("agent workspace is unavailable"));
            }
            self.connection()?
                .execute(
                    "INSERT INTO terminal_creates VALUES (?,?,NULL)",
                    params![agent.id(), request],
                )
                .map_err(sql)?;
            let pane = self
                .terminal_command(
                    &base,
                    &[
                        "new-window".into(),
                        "-d".into(),
                        "-t".into(),
                        format!("{session}:{index}"),
                        "-n".into(),
                        format!("terminal-{index}"),
                        "-c".into(),
                        path.into(),
                        "-P".into(),
                        "-F".into(),
                        "#{pane_id}".into(),
                    ],
                )
                .await?
                .trim()
                .to_owned();
            if !pane_id(&pane) {
                return Err(invalid("invalid new terminal identity"));
            }
            self.connection()?
                .execute(
                    "UPDATE terminal_creates SET pane=? WHERE agent=? AND request=?",
                    params![pane, agent.id(), request],
                )
                .map_err(sql)?;
            return Ok(json!({"pane_id":pane,"panes":self.panes(&base,session).await?}));
        }
        let wanted = args.get("pane_id").filter(|v| !v.is_null());
        if wanted
            .map(|v| !v.as_str().map(pane_id).unwrap_or(false))
            .unwrap_or(false)
        {
            return Err(invalid("invalid pane ID"));
        }
        let selected = if let Some(wanted) = wanted {
            current.iter().find(|p| p["pane_id"] == *wanted)
        } else {
            current.iter().find(|p| p["primary"] == true)
        }
        .cloned();
        if action == "terminal.close" {
            let wanted = wanted
                .and_then(|value| value.as_str())
                .ok_or_else(|| invalid("auxiliary pane ID required"))?;
            if selected
                .as_ref()
                .map(|p| p["primary"] == true)
                .unwrap_or(false)
            {
                return Err(invalid(
                    "the agent terminal cannot be closed; use Stop or Kill",
                ));
            }
            if selected.is_some() {
                self.terminal_command(&base, &["kill-pane".into(), "-t".into(), wanted.into()])
                    .await?;
            }
            return Ok(
                json!({"ok":true,"pane_id":wanted,"panes":self.panes(&base,session).await?}),
            );
        }
        if action != "terminal.resolve" {
            return Err(invalid("unsupported terminal action"));
        }
        let mut result = selected.ok_or_else(|| invalid("agent pane is unavailable"))?;
        result["argv"] = json!(base);
        result["session"] = json!(session);
        result["pane"] = result["pane_id"].clone();
        if flag(args, "probe_modes") {
            let modes=self.terminal_command(&base,&["display-message".into(),"-p".into(),"-t".into(),text(&result,"pane_id").into(),"#{window_width};#{window_height};#{pane_active};#{window_active};#{bracketed_paste_flag}".into()]).await?;
            let modes = modes.trim().split(';').collect::<Vec<_>>();
            result["bracketed_paste"] = Value::Null;
            if modes.len() == 5 {
                if matches!(modes[4], "0" | "1") {
                    result["bracketed_paste"] = json!(modes[4] == "1");
                } else if modes[2..4] == ["1", "1"] {
                    if let (Ok(cols), Ok(rows)) = (modes[0].parse::<u16>(), modes[1].parse::<u16>())
                    {
                        result["bracketed_paste"] = json!(
                            self.legacy_paste_mode(
                                &base,
                                session,
                                cols,
                                rows.saturating_add(number(&result, "status_lines", 0) as u16)
                            )
                            .await
                        );
                    }
                }
            }
        }
        Ok(result)
    }
    async fn legacy_paste_mode(
        &self,
        base: &[String],
        session: &str,
        cols: u16,
        rows: u16,
    ) -> Option<bool> {
        if !(2..=500).contains(&cols) || !(2..=201).contains(&rows) {
            return None;
        }
        let mut master = -1;
        let mut slave = -1;
        let size = libc::winsize {
            ws_row: rows,
            ws_col: cols,
            ws_xpixel: 0,
            ws_ypixel: 0,
        };
        if unsafe {
            libc::openpty(
                &mut master,
                &mut slave,
                std::ptr::null_mut(),
                std::ptr::null(),
                &size,
            )
        } != 0
        {
            return None;
        }
        let mut master = unsafe { fs::File::from_raw_fd(master) };
        let slave = unsafe { fs::File::from_raw_fd(slave) };
        let mut command = std::process::Command::new(&base[0]);
        command
            .args(&base[1..])
            .args(["attach-session", "-r", "-t", session])
            .env_clear()
            .envs(&self.env)
            .env("TERM", "xterm-256color")
            .env_remove("TMUX")
            .env_remove("TMUX_PANE");
        command
            .stdin(Stdio::from(slave.try_clone().ok()?))
            .stdout(Stdio::from(slave.try_clone().ok()?))
            .stderr(Stdio::from(slave));
        unsafe {
            command.pre_exec(|| {
                if libc::setsid() < 0 {
                    Err(std::io::Error::last_os_error())
                } else {
                    Ok(())
                }
            });
        }
        let mut child = tokio::process::Command::from(command)
            .kill_on_drop(true)
            .spawn()
            .ok()?;
        use std::os::unix::io::AsRawFd;
        unsafe {
            libc::fcntl(master.as_raw_fd(), libc::F_SETFL, libc::O_NONBLOCK);
        }
        let mut data = Vec::new();
        let deadline = tokio::time::Instant::now() + Duration::from_millis(350);
        while tokio::time::Instant::now() < deadline && child.try_wait().ok().flatten().is_none() {
            let mut chunk = [0u8; 65536];
            match master.read(&mut chunk) {
                Ok(0) => break,
                Ok(n) => data.extend_from_slice(&chunk[..n]),
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => (),
                Err(_) => break,
            };
            if data.len() > 1024 * 1024 {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        let _ = child.kill().await;
        let _ = child.wait().await;
        if data.len() > 1024 * 1024 {
            return None;
        }
        let text = String::from_utf8_lossy(&data);
        let re = regex::Regex::new("\u{1b}\\[\\?([0-9;]+)([hl])").unwrap();
        let mut mode = None;
        for cap in re.captures_iter(&text) {
            if cap[1].split(';').any(|p| p == "2004") {
                mode = Some(&cap[2] == "h");
            }
        }
        mode
    }
}
