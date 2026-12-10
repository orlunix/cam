//! Private tmux control clients. Raw pane output, never a nested attach TUI.
use crate::{backend::Backend, server::Channel};
use base64::{engine::general_purpose::STANDARD, Engine};
use cam_protocol::{error, id, Result};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
    process::Command,
    sync::{mpsc, oneshot},
};

enum Input {
    Data(Vec<u8>),
    Resize(u16, u16),
    Refresh(u16, u16, oneshot::Sender<std::result::Result<(), String>>),
    Stop,
}

const CLIENT_GEOMETRY_PREFIX: &[u8] = b"CAM_SERVER_CLIENT_GEOMETRY;";
type Geometry = (u64, u64);

// A control client has no TTY. Real SSH/console clients take precedence over
// the proxy's cached viewport, including on tmux 2.7 (no ignore-size flag).
fn external_geometry(line: &[u8], session: &str) -> Option<Geometry> {
    let text = std::str::from_utf8(line.strip_prefix(CLIENT_GEOMETRY_PREFIX)?).ok()?;
    let mut fields = text.trim_end_matches(&['\r', '\n'][..]).split(';');
    if fields.next()? != session || !fields.next()?.starts_with("/dev/") {
        return None;
    }
    let cols = fields.next()?.parse().ok()?;
    let rows = fields.next()?.parse().ok()?;
    if fields.next().is_some() || !(2..=2000).contains(&cols) || !(2..=2000).contains(&rows) {
        return None;
    }
    Some((cols, rows))
}
struct Attached {
    owner: String,
    agent: String,
    pane: String,
    primary: bool,
    input: mpsc::Sender<Input>,
}
#[derive(Default)]
pub struct Terminals {
    sessions: Mutex<HashMap<String, Attached>>,
}
impl Terminals {
    pub async fn open(
        self: &Arc<Self>,
        backend: &Arc<Backend>,
        owner: &str,
        args: &Value,
        channel: Channel,
    ) -> Result<Value> {
        let agent = args["agent_id"]
            .as_str()
            .ok_or_else(|| error("agent ID required"))?;
        {
            let sessions = self.sessions.lock().unwrap();
            if sessions.len() >= 32 {
                return Err(error("terminal capacity reached"));
            }
        }
        let info = backend
            .control("terminal.resolve", json!({"agent_id":agent,"pane_id":args["pane_id"],"launch_id":args["launch_id"]}))
            .await?;
        let argv: Vec<String> = serde_json::from_value(info["argv"].clone())?;
        let pane = info["pane"]
            .as_str()
            .ok_or_else(|| error("missing pane"))?
            .to_string();
        let session = info["session"]
            .as_str()
            .ok_or_else(|| error("missing session"))?
            .to_string();
        let window = info["window"].as_str().unwrap_or("").to_string();
        let rows = info["rows"].as_u64().unwrap_or(24);
        let cols = info["cols"].as_u64().unwrap_or(80);
        let mut child = Command::new(&argv[0])
            .args(&argv[1..])
            .args(["-C", "attach-session", "-t", &session])
            .env_remove("TMUX")
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::null())
            .kill_on_drop(true)
            .spawn()?;
        let mut write = child
            .stdin
            .take()
            .ok_or_else(|| error("control stdin missing"))?;
        let mut read = BufReader::new(
            child
                .stdout
                .take()
                .ok_or_else(|| error("control stdout missing"))?,
        );
        let control_pid = child.id().unwrap_or(0);
        // A fresh control client otherwise defaults to 80x24 and constrains
        // every window in this session, including the agent's existing pane.
        write.write_all(format!("refresh-client -C {cols},{rows}\ncapture-pane -p -e -t {pane} -S -2000\ndisplay-message -p -t {pane} '#{{cursor_y}};#{{cursor_x}};#{{bracketed_paste_flag}}'\n").as_bytes()).await?;
        let tid = id();
        let (sender, mut input) = mpsc::channel(32);
        {
            let mut sessions = self.sessions.lock().unwrap();
            if sessions.values().any(|t| t.agent == agent && t.pane == pane) {
                return Err(error("terminal was concurrently attached"));
            }
            sessions.insert(
                tid.clone(),
                Attached {
                    owner: owner.into(),
                    agent: agent.into(),
                    pane: pane.clone(),
                    primary: info["primary"] == true,
                    input: sender,
                },
            );
        }
        let broker = self.clone();
        let identity = tid.clone();
        let backend = backend.clone();
        let probe_agent = agent.to_string();
        tokio::spawn(async move {
            let mut block = 0;
            let mut capture = Vec::new();
            let mut after = Vec::new();
            let mut cursor = String::new();
            let mut ready = false;
            let mut seq = 0u64;
            let mut line = Vec::new();
            let mut in_block = false;
            let mut block_end = Vec::new();
            let mut block_error = Vec::new();
            let mut requested_size = (cols, rows);
            let mut applied_size = requested_size;
            let mut stream_size = requested_size;
            let mut external_size: Option<Geometry> = None;
            let mut geometry_pending = false;
            let mut geometry_reply = false;
            let mut queried_size: Option<Geometry> = None;
            let mut refresh_done: Option<oneshot::Sender<std::result::Result<(), String>>> = None;
            let mut refresh_ready = false;
            let mut refresh_clients = false;
            let mut refresh_size = (cols, rows);
            let mut geometry_tick = tokio::time::interval(Duration::from_millis(500));
            geometry_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            let outcome:Result<()>=async {loop {
                tokio::select! {
                    result=read.read_until(b'\n',&mut line)=>{
                        if result?==0 {
                            // tmux 2.7 can detach a control client with EOF
                            // alone. Its successful process exit distinguishes
                            // that from a killed/broken control client.
                            match tokio::time::timeout(Duration::from_secs(1),child.wait()).await {
                                Ok(Ok(status)) if status.success()=>break,
                                _=>return Err(error("tmux control client closed without a successful exit status")),
                            }
                        }
                        if line.len()>4*1024*1024 {return Err(error("terminal frame exceeded limit"));}
                        if in_block&&ready&&geometry_pending&&line.starts_with(CLIENT_GEOMETRY_PREFIX) {
                            geometry_reply=true;
                            if let Some((cols,rows))=external_geometry(&line,&session) {
                                queried_size=Some(queried_size.map(|(c,r)|(c.max(cols),r.max(rows))).unwrap_or((cols,rows)));
                            }
                        } else if in_block&&!ready&&(block==3||block==4)&&line!=block_end&&line!=block_error {
                            // Command-result blocks are opaque. A tool may print
                            // literal %begin/%output text inside capture-pane.
                            if block==3{capture.extend(&line);if capture.len()>2*1024*1024{return Err(error("terminal history exceeded limit"));}}
                            else{cursor.push_str(&String::from_utf8_lossy(&line));}
                        } else if line.starts_with(b"%output ") {
                            let mut parts=line.splitn(3,|b|*b==b' ');parts.next();
                            if parts.next()==Some(pane.as_bytes()) {
                                let bytes=decode_output(parts.next().unwrap_or_default().strip_suffix(b"\n").unwrap_or_default())?;
                                if ready {channel.stream_frame(&json!({"type":"terminal.output","terminal_id":identity,"seq":seq,"data":STANDARD.encode(&bytes)})).await?;seq+=bytes.len()as u64;}
                                else if block>=3 {after.extend(bytes);if after.len()>1024*1024{return Err(error("terminal bootstrap overflow"));}}
                            }
                        } else if ready && in_block && refresh_done.is_some() && line.starts_with(b"CAM_SERVER_REFRESH_CLIENT;") {
                            refresh_clients = true;
                            let text = std::str::from_utf8(&line)?.trim_end_matches(&['\r','\n'][..]);
                            let mut fields = text.strip_prefix("CAM_SERVER_REFRESH_CLIENT;").unwrap().rsplitn(3,';');
                            let pid = fields.next().and_then(|s| s.parse::<u32>().ok());
                            let name = fields.next().unwrap_or("");
                            if fields.next() == Some(session.as_str()) && pid != Some(control_pid) {
                                if name.is_empty() || !name.bytes().all(|b| b.is_ascii_alphanumeric() || b"/._-".contains(&b)) {
                                    return Err(error("unsupported tmux client name for flush"));
                                }
                                // Scope detach-client -a semantics to this
                                // agent's session when it uses a shared socket.
                                write.write_all(format!("detach-client -t {name}\n").as_bytes()).await?;
                            }
                        } else if ready && in_block && refresh_done.is_some() && line == b"CAM_SERVER_REFRESH_READY\n" {
                            refresh_ready = true;
                        } else if ready && !in_block && line.strip_prefix(b"%layout-change ").and_then(|s| s.split(|b| *b == b' ').next()) == Some(window.as_bytes()) {
                            // Report the pane's actual size in stream order. A
                            // real Desktop/mobile client can override a resize
                            // requested by TUI; requested dimensions are not the
                            // dimensions used by the tool's cursor commands.
                            let info = backend.control("terminal.resolve", json!({"agent_id":probe_agent,"pane_id":pane})).await?;
                            let size = (info["cols"].as_u64().unwrap_or(stream_size.0), info["rows"].as_u64().unwrap_or(stream_size.1));
                            if size != stream_size {
                                channel.stream_frame(&json!({"type":"terminal.geometry","terminal_id":identity,"seq":seq,"cols":size.0,"rows":size.1})).await?;
                                stream_size = size;
                            }
                        } else if line.starts_with(b"%begin ") {block+=1;in_block=true;block_end=[b"%end ".as_slice(),&line[7..]].concat();block_error=[b"%error ".as_slice(),&line[7..]].concat();}
                        else if in_block&&line==block_error {return Err(error("tmux control command failed"));}
                        else if line.starts_with(b"%exit") || line.strip_prefix(b"%window-close ").map(|s|s.strip_suffix(b"\n").unwrap_or(s))==Some(window.as_bytes()) {break;}
                        else if in_block&&line==block_end {
                            in_block=false;
                            if refresh_ready { break; }
                            if refresh_clients {
                                refresh_clients = false;
                                write.write_all(format!("refresh-client -C {},{}\ndisplay-message -p CAM_SERVER_REFRESH_READY\n", refresh_size.0, refresh_size.1).as_bytes()).await?;
                            }
                            if ready&&geometry_reply {
                                geometry_pending=false;
                                geometry_reply=false;
                                external_size=queried_size.take();
                                let size=external_size.unwrap_or(requested_size);
                                if size!=applied_size {
                                    write.write_all(format!("refresh-client -C {},{}\n",size.0,size.1).as_bytes()).await?;
                                    applied_size=size;
                                }
                            }
                            if block==4&&!ready {
                            let pos:Vec<_>=cursor.trim().split(';').collect();
                            let row=pos.first().and_then(|v|v.parse::<u16>().ok()).unwrap_or(0);
                            let col=pos.get(1).and_then(|v|v.parse::<u16>().ok()).unwrap_or(0);
                            let mut bracketed=pos.get(2)==Some(&"1");
                            if pos.get(2).map(|v|v.is_empty()).unwrap_or(true) {
                                // Older tmux cannot expose this mode as a format.
                                // Probe after the control client is listening, so
                                // subsequent mode changes remain in its output.
                                if let Ok(modes)=backend.control("terminal.resolve",json!({"agent_id":probe_agent,"pane_id":pane,"probe_modes":true})).await {
                                    bracketed=modes["bracketed_paste"]==true;
                                }
                            }
                            // Drop only capture-pane's framing newline. Blank
                            // screen rows keep history and the cursor aligned.
                            let captured=String::from_utf8_lossy(&capture);
                            let mut initial=captured.strip_suffix('\n').unwrap_or(&captured).replace('\n',"\r\n").into_bytes();
                            initial.extend(format!("\x1b[{};{}H{}",row+1,col+1,if bracketed{"\x1b[?2004h"}else{""}).as_bytes());
                            channel.stream_frame(&json!({"type":"terminal.snapshot","terminal_id":identity,"seq":0,"rows":rows,"cols":cols,"geometry_events":true,"data":STANDARD.encode(initial)})).await?;
                            ready=true;
                            if !after.is_empty(){channel.stream_frame(&json!({"type":"terminal.output","terminal_id":identity,"seq":seq,"data":STANDARD.encode(&after)})).await?;seq+=after.len()as u64;after.clear();}
                            }
                        }
                        line.clear();
                    },
                    command=input.recv()=>{match command {
                        Some(Input::Data(bytes))=>{write.write_all(&input_commands(&pane,&bytes)).await?;},
                        // Control clients have no status line. Adding the
                        // normal client's status height gives the tool an
                        // extra row outside the visible CAM terminal.
                        Some(Input::Resize(cols,rows))=>{
                            requested_size=(cols.into(),rows.into());
                            let size=external_size.unwrap_or(requested_size);
                            if size!=applied_size {
                                write.write_all(format!("refresh-client -C {},{}\n",size.0,size.1).as_bytes()).await?;
                                applied_size=size;
                            }
                        },
                        Some(Input::Refresh(cols,rows,done))=>{
                            if refresh_done.is_some() { let _ = done.send(Err("terminal refresh already pending".into())); }
                            else {
                                refresh_done = Some(done);
                                geometry_pending = false;
                                geometry_reply = false;
                                refresh_size = (cols.into(), rows.into());
                                // Keep this control client, detach the session's
                                // other clients, then wait for the fitted size.
                                write.write_all(b"list-clients -F 'CAM_SERVER_REFRESH_CLIENT;#{client_session};#{client_name};#{client_pid}'\n").await?;
                            }
                        },
                        _=>break,
                    }},
                    // Query on the existing control stream: no polling subprocess,
                    // SSH connection, agent input or registry write. Only one query
                    // may be outstanding. Its tagged result block cannot be confused
                    // with output from a tool or an interleaved send-keys command.
                    _=geometry_tick.tick(),if ready&&!geometry_pending&&refresh_done.is_none()=>{
                        queried_size=None;
                        write.write_all(b"list-clients -F 'CAM_SERVER_CLIENT_GEOMETRY;#{client_session};#{client_tty};#{client_width};#{client_height}'\n").await?;
                        geometry_pending=true;
                    },
                    _=tokio::time::sleep(Duration::from_secs(5)),if !ready=>{return Err(error("terminal bootstrap timed out"));}
                }
            }Ok(())}.await;
            let refresh_error = outcome.as_ref().err().map(|e| e.to_string());
            let closed = json!({"type":"terminal.closed","terminal_id":identity,"error":outcome.err().map(|e|e.to_string())});
            let deadline = std::time::Instant::now() + Duration::from_secs(2);
            while channel.frame(&closed).is_err() {
                if channel.closed() || std::time::Instant::now() >= deadline {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
            broker.sessions.lock().unwrap().remove(&identity);
            let _ = child.kill().await;
            let _ = child.wait().await;
            if let Some(done) = refresh_done {
                let _ = done.send(if refresh_ready && refresh_error.is_none() { Ok(()) }
                    else { Err(refresh_error.unwrap_or_else(|| "terminal refresh did not complete".into())) });
            }
        });
        Ok(json!({"terminal_id":tid,"rows":rows,"cols":cols,"pane_id":info["pane"],"primary":info["primary"]}))
    }
    pub async fn refresh(&self, owner: &str, args: &Value) -> Result<Value> {
        let cols = args["cols"].as_u64().unwrap_or(0);
        let rows = args["rows"].as_u64().unwrap_or(0);
        if !(2..=500).contains(&cols) || !(2..=200).contains(&rows) {
            return Err(error("invalid terminal geometry"));
        }
        let (done, completed) = oneshot::channel();
        {
            let sessions = self.sessions.lock().unwrap();
            let terminal = sessions.get(args["terminal_id"].as_str().unwrap_or(""))
                .filter(|t| t.owner == owner)
                .ok_or_else(|| error("terminal unavailable or owned by another Client"))?;
            terminal.input.try_send(Input::Refresh(cols as u16, rows as u16, done))
                .map_err(|_| error("terminal refresh backpressure"))?;
        }
        tokio::time::timeout(Duration::from_secs(10), completed).await??.map_err(|e| error(&e))?;
        Ok(json!({"ok":true}))
    }
    pub fn close_pane(&self, agent: &str, pane: &str) {
        self.sessions.lock().unwrap().retain(|_, t| {
            if t.agent == agent && t.pane == pane { let _ = t.input.try_send(Input::Stop); false } else { true }
        });
    }
    pub fn command(&self, owner: &str, action: &str, args: &Value) -> Result<Value> {
        let mut sessions = self.sessions.lock().unwrap();
        let tid = args["terminal_id"]
            .as_str()
            .ok_or_else(|| error("terminal ID required"))?;
        let terminal = sessions
            .get(tid)
            .filter(|t| t.owner == owner)
            .ok_or_else(|| error("terminal unavailable or owned by another Client"))?;
        let command = match action {
            "terminal.input" => {
                let data = STANDARD.decode(args["data"].as_str().unwrap_or(""))?;
                if data.is_empty() || data.len() > 65536 {
                    return Err(error("invalid terminal input size"));
                }
                Input::Data(data)
            }
            "terminal.resize" => {
                let cols = args["cols"].as_u64().unwrap_or(0);
                let rows = args["rows"].as_u64().unwrap_or(0);
                if !(2..=500).contains(&cols) || !(2..=200).contains(&rows) {
                    return Err(error("invalid terminal geometry"));
                }
                if sessions.values().any(|t| t.agent == terminal.agent && t.primary && t.owner != owner) {
                    return Err(error("terminal geometry is controlled by the agent view's Client"));
                }
                // tmux 2.7 uses the smallest attached client. All of this
                // Client's pane streams must agree on the session geometry.
                for sibling in sessions.values().filter(|t| t.agent == terminal.agent && t.owner == owner) {
                    sibling.input.try_send(Input::Resize(cols as u16, rows as u16))
                        .map_err(|_| error("terminal resize backpressure"))?;
                }
                return Ok(json!({"ok":true}));
            }
            "terminal.detach" => Input::Stop,
            _ => return Err(error("unsupported terminal action")),
        };
        terminal
            .input
            .try_send(command)
            .map_err(|_| error("terminal input backpressure"))?;
        if action == "terminal.detach" {
            sessions.remove(tid);
        }
        Ok(json!({"ok":true}))
    }
    pub fn disconnect(&self, owner: &str) {
        self.sessions
            .lock()
            .unwrap()
            .retain(|_, t| t.owner != owner);
    }
}

pub fn decode_output(raw: &[u8]) -> Result<Vec<u8>> {
    let mut output = Vec::with_capacity(raw.len());
    let mut i = 0;
    while i < raw.len() {
        if raw[i] == b'\\' {
            if i + 3 >= raw.len() || !raw[i + 1..i + 4].iter().all(|b| (b'0'..=b'7').contains(b)) {
                return Err(error("invalid tmux output escape"));
            }
            let value = ((raw[i + 1] - b'0') as u16) * 64
                + ((raw[i + 2] - b'0') as u16) * 8
                + (raw[i + 3] - b'0') as u16;
            if value > 255 {
                return Err(error("invalid tmux output byte"));
            }
            output.push(value as u8);
            i += 4;
        } else {
            output.push(raw[i]);
            i += 1;
        }
    }
    Ok(output)
}

/// tmux 2.7 has no send-keys -H. Quote one literal argument for its command
/// parser, including its second-stage trailing-semicolon handling. No shell.
pub fn input_commands(pane: &str, bytes: &[u8]) -> Vec<u8> {
    let mut commands = Vec::new();
    for (i, part) in bytes.split(|b| *b == 0).enumerate() {
        if i > 0 {
            commands.extend(format!("send-keys -t {pane} C-Space\n").as_bytes());
        }
        if part.is_empty() {
            continue;
        }
        commands.extend(format!("send-keys -t {pane} -l -- \"").as_bytes());
        for (index, b) in part.iter().enumerate() {
            if *b == b';' && index + 1 == part.len() {
                commands.extend(b"\\\\");
            }
            match b {
                b'\\' => commands.extend(b"\\\\"),
                b'"' => commands.extend(b"\\\""),
                b'$' => commands.extend(b"\\$"),
                b'\n' => commands.extend(b"\\n"),
                b'\r' => commands.extend(b"\\r"),
                b'\t' => commands.extend(b"\\t"),
                27 => commands.extend(b"\\e"),
                _ => commands.push(*b),
            }
        }
        commands.extend(b"\"\n");
    }
    commands
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn geometry_follows_only_real_clients_in_this_session() {
        assert_eq!(external_geometry(b"CAM_SERVER_CLIENT_GEOMETRY;cam-a;/dev/pts/3;120;50\n", "cam-a"), Some((120,50)));
        assert_eq!(external_geometry(b"CAM_SERVER_CLIENT_GEOMETRY;cam-a;;43;39\n", "cam-a"), None);
        assert_eq!(external_geometry(b"CAM_SERVER_CLIENT_GEOMETRY;other;/dev/pts/3;20;10\n", "cam-a"), None);
        assert_eq!(external_geometry(b"CAM_SERVER_CLIENT_GEOMETRY;cam-a;/dev/pts/3;0;50\n", "cam-a"), None);
        assert_eq!(external_geometry(b"CAM_SERVER_CLIENT_GEOMETRY;cam-a;/dev/pts/3;120;bad\n", "cam-a"), None);
        assert_eq!(external_geometry(b"%output %0 CAM_SERVER_CLIENT_GEOMETRY;cam-a;/dev/pts/3;3;3\n", "cam-a"), None);
    }
    #[test]
    fn escaped_pane_bytes_are_not_shell_text() {
        assert_eq!(
            decode_output(b"hi\\015\\012\\033[31m\\134").unwrap(),
            b"hi\r\n\x1b[31m\\"
        );
        assert!(decode_output(b"\\999").is_err());
    }
    #[test]
    fn option_like_input_is_literal_on_old_tmux() {
        // Input batching may start a command with an option-looking fragment.
        // Quote protection is insufficient once tmux parses send-keys argv.
        for bytes in [b"-e".as_slice(), b"--", b"--qsub", b"-", b"-n 16"] {
            let command = String::from_utf8(input_commands("%0", bytes)).unwrap();
            assert!(command.starts_with("send-keys -t %0 -l -- "));
        }
    }
    #[test]
    fn input_is_literal_on_old_tmux() {
        let commands = input_commands("%0", b"$HOME;\"\r\n\0;");
        assert_eq!(commands.iter().filter(|b| **b == b'\n').count(), 3);
        assert!(!commands.contains(&0));
        assert!(String::from_utf8(commands).unwrap().contains("\\$HOME"));
    }
}
