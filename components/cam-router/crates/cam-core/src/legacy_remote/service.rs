//! Loopback, token-authenticated legacy endpoint. Commands execute through the
//! native local-only entrypoint, never through another routing layer.
use super::{
    daemon::{self, Daemon},
    invalid, now, read_json, target_pos, wire, write_json, FRAME_CAP,
};
use crate::{file, io_error, process, Result};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{fs, io::Write, os::unix::fs::OpenOptionsExt, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    sync::watch,
    task::JoinSet,
    time::{timeout, Instant},
};

pub const ALLOWED_VERBS: &[&str] = &["list", "status", "capture", "send", "key", "msg"];
pub fn validate(argv: &[String]) -> Option<String> {
    let verb = argv.first().map(String::as_str).unwrap_or("");
    if !ALLOWED_VERBS.contains(&verb) {
        return Some(format!(
            "unsupported verb '{verb}' via tunnel (list, status, capture, send, key, msg)"
        ));
    }
    if verb == "msg" && argv.get(1).map(String::as_str) != Some("send") {
        return Some("unsupported msg form via tunnel (only 'msg send')".into());
    }
    if let Some(pos) = target_pos(argv) {
        if argv[pos].contains(':') {
            return Some(format!(
                "machine prefix not stripped by client: '{}'",
                argv[pos]
            ));
        }
    }
    if verb == "list" && argv.iter().any(|s| matches!(s.as_str(), "-a" | "--all")) {
        return Some("fleet list is not a local tunnel operation".into());
    }
    None
}
fn authenticated(supplied: &str, token: &str) -> bool {
    let a = Sha256::digest(supplied.as_bytes());
    let b = Sha256::digest(token.as_bytes());
    a.iter().zip(b.iter()).fold(0u8, |d, (a, b)| d | (a ^ b)) == 0
}
impl Daemon {
    pub fn service_port(&self, port: Option<u16>) -> Result<u16> {
        match port {
            Some(port) => Ok(port),
            None => self
                .context
                .env
                .get("CAMC_TUNNEL_PORT")
                .map(|s| {
                    s.to_str()
                        .ok_or_else(|| invalid("invalid CAMC_TUNNEL_PORT"))?
                        .parse::<u16>()
                        .map_err(|_| invalid("invalid CAMC_TUNNEL_PORT"))
                })
                .unwrap_or(Ok(42177)),
        }
    }
    pub fn service_card(&self) -> Option<Value> {
        read_json(&self.context.node_dir().join("serve.json"))
            .filter(|card| self.identity(card, "tunnel", "serve").is_some())
            .or_else(|| read_json(&self.context.paths.cam_dir.join("tunnel/serve.json")))
    }
    async fn service_ready(&self) -> Option<u16> {
        let card = self.service_card()?;
        self.identity(&card, "tunnel", "serve")?;
        let port = u16::try_from(card["port"].as_u64()?).ok()?;
        let token = fs::read_to_string(self.context.paths.cam_dir.join("tunnel/token")).ok()?;
        let request = json!({"id":uuid::Uuid::new_v4().simple().to_string(),"argv":[]});
        match wire::call(
            port,
            token.trim(),
            &request,
            Instant::now() + Duration::from_millis(500),
        )
        .await
        .ok()?
        {
            wire::Delivery::Response(response) if response["error"] == "missing argv" => Some(port),
            _ => None,
        }
    }
    pub async fn ensure_service(&self, port: Option<u16>) -> Result<u16> {
        let dir = self.context.ensure_node_dir()?;
        let _start = file::lock_cancellable(&dir.join("serve-start.lock")).await?;
        if let Some(port) = self.service_ready().await {
            return Ok(port);
        }
        let port = self.service_port(port)?;
        let probe = daemon::try_lock(&dir.join("serve.lock"))?.ok_or_else(|| {
            invalid("tunnel service is starting or unhealthy; no duplicate was started")
        })?;
        drop(probe);
        let mut child = self.spawn(
            &[
                "tunnel".into(),
                "serve".into(),
                "--port".into(),
                port.to_string(),
            ],
            &self.context.paths.cam_dir.join("logs/tunnel-serve.log"),
        )?;
        let deadline = Instant::now() + Duration::from_secs(10);
        while Instant::now() < deadline {
            if child
                .try_wait()
                .map_err(|e| io_error(&self.executable, e))?
                .is_some()
            {
                break;
            }
            if let Some(port) = self.service_ready().await {
                daemon::reaper(child);
                return Ok(port);
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        let _ = child.kill().await;
        let _ = child.wait().await;
        Err(invalid(format!(
            "tunnel serve failed to start; see {}",
            self.context
                .paths
                .cam_dir
                .join("logs/tunnel-serve.log")
                .display()
        )))
    }
    pub async fn serve(&self, port: Option<u16>) -> Result<()> {
        let shutdown = daemon::stop_signal()?;
        let dir = self.context.ensure_node_dir()?;
        let _lease = daemon::try_lock(&dir.join("serve.lock"))?
            .ok_or_else(|| invalid("tunnel service is already running on this node"))?;
        let token = daemon::private_token(&self.context.paths.cam_dir.join("tunnel/token"))?;
        let listener = TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, self.service_port(port)?))
            .await
            .map_err(|e| io_error(&dir, e))?;
        let port = listener.local_addr().map_err(|e| io_error(&dir, e))?.port();
        let card = self.card(json!({"port":port,"ts":now()}))?;
        write_json(&dir.join("serve.json"), &card)?;
        write_json(&self.context.paths.cam_dir.join("tunnel/serve.json"), &card)?;
        eprintln!("camc: tunnel serve listening on 127.0.0.1:{port}");
        let mut tasks = JoinSet::new();
        tokio::pin!(shutdown);
        let (cancel, receiver) = watch::channel(false);
        let result = loop {
            tokio::select! {
                _=&mut shutdown=>break Ok(()),
                accepted=listener.accept()=>{
                    let (stream,_)=match accepted {Ok(value)=>value,Err(e)=>break Err(io_error(&dir,e))};
                    let this=self.clone();let token=token.clone();let receiver=receiver.clone();
                    if tasks.len()>=64 {drop(stream);continue;}
                    tasks.spawn(process::with_cancellation(receiver,async move{this.connection(stream,&token).await}));
                },
                _=tasks.join_next(),if !tasks.is_empty()=>(),
            }
        };
        let _ = cancel.send(true);
        let drain = async { while tasks.join_next().await.is_some() {} };
        if timeout(Duration::from_secs(1), drain).await.is_err() {
            tasks.abort_all();
            while tasks.join_next().await.is_some() {}
        }
        let _ = fs::remove_file(dir.join("serve.json"));
        let public = self.context.paths.cam_dir.join("tunnel/serve.json");
        if read_json(&public).as_ref() == Some(&card) {
            let _ = fs::remove_file(public);
        }
        result
    }
    async fn connection(&self, mut stream: TcpStream, token: &str) {
        let frame = timeout(Duration::from_secs(30), async {
            let mut bytes = Vec::new();
            let mut chunk = [0u8; 65536];
            loop {
                let n = stream.read(&mut chunk).await.ok()?;
                if n == 0 {
                    return None;
                }
                bytes.extend_from_slice(&chunk[..n]);
                if bytes.len() > FRAME_CAP {
                    return None;
                }
                if let Some(pos) = bytes.iter().position(|b| *b == b'\n') {
                    return cam_json::parse(&bytes[..pos]).ok();
                }
            }
        })
        .await
        .ok()
        .flatten()
        .unwrap_or(Value::Null);
        let mut response = self.service_dispatch(&frame, token).await;
        let mut bytes = serde_json::to_vec(&response).unwrap_or_default();
        if bytes.len() >= FRAME_CAP {
            response = json!({"id":frame["request"]["id"],"ok":false,"proto":1,"error":"tunnel response exceeds 4 MiB"});
            bytes = serde_json::to_vec(&response).unwrap();
        }
        bytes.push(b'\n');
        let _ = timeout(Duration::from_secs(5), stream.write_all(&bytes)).await;
    }
    pub async fn service_dispatch(&self, frame: &Value, token: &str) -> Value {
        if !frame.is_object() {
            return json!({"id":null,"ok":false,"error":"bad frame"});
        }
        let req = &frame["request"];
        let id = &req["id"];
        if !authenticated(frame["token"].as_str().unwrap_or(""), token) {
            return json!({"id":id,"ok":false,"error":"unauthorized"});
        }
        if !req.is_object() {
            return json!({"id":null,"ok":false,"error":"missing request"});
        }
        let mut entry = json!({"ts":now(),"id":id,"argv":req["argv"],"from":req["from"]["agent"],"machine":req["machine"],"ok":false,"error":null});
        let response = self
            .service_request(req)
            .await
            .unwrap_or_else(|e| json!({"id":id,"ok":false,"proto":1,"error":e.to_string()}));
        entry["ok"] = response["ok"].clone();
        entry["error"] = response.get("error").cloned().unwrap_or(Value::Null);
        let path = self
            .context
            .paths
            .cam_dir
            .join("logs/tunnel-serve-audit.jsonl");
        let _ = (|| -> Result<()> {
            let _lock = file::lock(&file::sibling(&path, ".lock"))?;
            let mut out = fs::OpenOptions::new()
                .create(true)
                .append(true)
                .mode(0o600)
                .open(&path)
                .map_err(|e| io_error(&path, e))?;
            writeln!(out, "{entry}").map_err(|e| io_error(&path, e))
        })();
        response
    }
    async fn service_request(&self, req: &Value) -> Result<Value> {
        let error = |error: String| json!({"id":req["id"],"ok":false,"proto":1,"error":error});
        if req
            .get("proto")
            .map(|v| v.as_i64().map(|n| n > 1).unwrap_or(true))
            .unwrap_or(false)
        {
            return Ok(error(format!("unsupported proto {}", req["proto"])));
        }
        let argv = match req["argv"]
            .as_array()
            .and_then(|a| {
                a.iter()
                    .map(|v| v.as_str().map(str::to_owned))
                    .collect::<Option<Vec<_>>>()
            })
            .filter(|a| !a.is_empty())
        {
            Some(argv) => argv,
            None => return Ok(error("missing argv".into())),
        };
        if let Some(message) = validate(&argv) {
            return Ok(error(message));
        }
        // IDs are opaque data. Hash them for paths; keep a request fingerprint
        // to reject accidental/malicious reuse with a different operation.
        let journal = if !req["id"].is_null() {
            let host = crate::info::hostname()?;
            let key = format!(
                "{:x}",
                Sha256::digest(serde_json::to_vec(&json!([host, req["id"]])).unwrap())
            );
            Some(
                self.context
                    .paths
                    .cam_dir
                    .join("tunnel/requests")
                    .join(format!("{key}.json")),
            )
        } else {
            None
        };
        let fingerprint = format!(
            "{:x}",
            Sha256::digest(serde_json::to_vec(&json!([req["argv"], req["machine"]])).unwrap())
        );
        let _claim = if let Some(path) = &journal {
            let lock = file::lock_cancellable(&file::sibling(path, ".lock")).await?;
            if path.exists() {
                let saved = read_json(path).ok_or_else(|| {
                    invalid("damaged tunnel request journal; execution was not retried")
                })?;
                if saved["fingerprint"] != fingerprint {
                    return Ok(error("request ID reused with different arguments".into()));
                }
                return Ok(saved.get("response").cloned().unwrap_or_else(|| {
                    error("delivery unknown; previous accepted request was not retried".into())
                }));
            }
            write_json(
                path,
                &json!({"id":req["id"],"fingerprint":fingerprint,"accepted_at":now()}),
            )?;
            Some(lock)
        } else {
            None
        };
        let seconds = if argv[0] == "msg" { 120 } else { 30 };
        let args = std::iter::once("_tunnel_exec".into())
            .chain(argv.into_iter().map(Into::into))
            .collect::<Vec<std::ffi::OsString>>();
        let mut env = self.context.env.clone();
        env.insert(
            "HOME".into(),
            self.context.paths.home.as_os_str().to_owned(),
        );
        let result = process::run_with(
            &self.executable,
            &args,
            Some(&env),
            None,
            Duration::from_secs(seconds),
        )
        .await;
        let response = match result {
            Ok(output) if output.success => {
                json!({"id":req["id"],"ok":true,"proto":1,"text":output.stdout.trim_end_matches('\n')})
            }
            Ok(output) => error(if !output.stderr.trim().is_empty() {
                output.stderr.trim().into()
            } else if !output.stdout.trim().is_empty() {
                output.stdout.trim().into()
            } else {
                format!("exit {}", output.code.unwrap_or(1))
            }),
            Err(crate::Error::Timeout { .. }) => error(format!("timeout after {seconds}s")),
            Err(e) => error(e.to_string()),
        };
        if let Some(path) = journal {
            write_json(
                &path,
                &json!({"id":req["id"],"fingerprint":fingerprint,"response":response,"completed_at":now()}),
            )?;
        }
        Ok(response)
    }
}
