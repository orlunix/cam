//! Per-command local Server connection. Once submission begins, callers must
//! report its correlation/error, never retry through a different transport.
use crate::{io_error, paths::CamPaths, runtime::Environment, Error, Result};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs,
    os::unix::fs::{FileTypeExt, MetadataExt},
    path::{Path, PathBuf},
    time::Duration,
};
use tokio::{io::BufReader, net::UnixStream};

fn invalid(text: impl Into<String>) -> Error {
    Error::InvalidInput(text.into())
}
fn protocol(error: impl std::fmt::Display) -> Error {
    invalid(error.to_string())
}
pub fn new_id() -> String {
    cam_protocol::id()
}
pub fn request(node: &str, target: Value, operation: &str, args: Value, seconds: f64) -> Value {
    let end = chrono::Utc::now() + chrono::Duration::milliseconds((seconds * 1000.0) as i64);
    json!({"version":1,"type":"message","message_id":new_id(),"source":{"node_id":node},"target":target,"operation":operation,"payload":{"args":args},"expires_at":end.format("%Y-%m-%dT%H:%M:%SZ").to_string()})
}
pub fn local_agent(
    store: &crate::store::AgentStore,
    reference: &str,
    hostname: &str,
) -> Result<Option<crate::record::AgentRecord>> {
    local_agent_text(store, &reference.into(), hostname)
}
pub fn local_agent_text(
    store: &crate::store::AgentStore,
    reference: &cam_json::UnixText,
    hostname: &str,
) -> Result<Option<crate::record::AgentRecord>> {
    let records = store
        .list()?
        .into_iter()
        .filter(|r| crate::info::same_host(r.text("hostname"), hostname))
        .collect::<Vec<_>>();
    if let Some(record) = records.iter().find(|r| {
        ["id", "tmux_session", "session"]
            .iter()
            .any(|key| r.get(key).and_then(cam_json::UnixValue::as_text) == Some(reference))
    }) {
        return Ok(Some(record.clone()));
    }
    let name = |r: &crate::record::AgentRecord| {
        r.task_field("name")
            .and_then(|value| value.as_text())
            .filter(|s| !s.is_empty())
            .or_else(|| r.get("name").and_then(cam_json::UnixValue::as_text))
            .cloned()
            .unwrap_or_default()
            .to_lowercase()
    };
    for group in [
        records
            .iter()
            .filter(|r| {
                reference
                    .as_str()
                    .map(|s| r.id().unwrap_or("").starts_with(s))
                    .unwrap_or(false)
            })
            .collect::<Vec<_>>(),
        records
            .iter()
            .filter(|r| name(r) == reference.to_lowercase())
            .collect(),
        records
            .iter()
            .filter(|r| name(r).starts_with(&reference.to_lowercase()))
            .collect(),
    ] {
        if group.len() > 1 {
            return Err(invalid("ambiguous local agent; use its full ID"));
        }
        if let Some(record) = group.first() {
            return Ok(Some((*record).clone()));
        }
    }
    Ok(store
        .get_text(reference)?
        .filter(|r| crate::info::same_host(r.text("hostname"), hostname)))
}
pub fn message_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value.as_bytes()[0].is_ascii_alphanumeric()
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
}
pub fn expand(path: &str, paths: &CamPaths) -> PathBuf {
    expand_os(path.as_ref(), paths)
}
pub fn expand_os(path: &std::ffi::OsStr, paths: &CamPaths) -> PathBuf {
    use std::os::unix::ffi::OsStrExt;
    if path == "~" {
        paths.home.clone()
    } else if let Some(path) = path.as_bytes().strip_prefix(b"~/") {
        paths.home.join(std::ffi::OsStr::from_bytes(path))
    } else {
        path.into()
    }
}
pub fn endpoint(paths: &CamPaths, env: &Environment) -> Result<Option<PathBuf>> {
    if let Some(path) = env.get("CAM_SERVER_SOCKET").filter(|s| !s.is_empty()) {
        return Ok(Some(expand_os(path, paths)));
    }
    let card = paths
        .cam_dir
        .join("server")
        .join(format!("endpoint-{}.json", crate::info::hostname()?));
    let metadata = match fs::metadata(&card) {
        Ok(metadata)
            if metadata.is_file()
                && metadata.uid() == unsafe { libc::getuid() }
                && metadata.mode() & 0o022 == 0 =>
        {
            metadata
        }
        _ => return Ok(None),
    };
    let _ = metadata;
    let value = fs::read(&card)
        .ok()
        .and_then(|bytes| cam_json::parse(&bytes).ok());
    match value.and_then(|v| {
        v.get("socket")
            .filter(|v| crate::record::json_truthy(v))
            .cloned()
    }) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(path)) if path.is_empty() => Ok(None),
        Some(Value::String(path)) => Ok(Some(expand(&path, paths))),
        _ => Err(invalid("local Server endpoint socket must be a path")),
    }
}
/// Source's common envelope contract is intentionally separate from Server's
/// operation allowlist. Receivers may see either results or message replies.
pub fn validate_envelope(value: &Value, node: Option<&str>) -> Result<()> {
    if value["version"].as_u64() != Some(1) || value["type"] != "message" {
        return Err(invalid("unsupported message version/type"));
    }
    for name in ["message_id", "reply_to", "thread_id"] {
        if name != "message_id" && value.get(name).map(|value| value.is_null()).unwrap_or(true) {
            continue;
        }
        if !value[name].as_str().map(message_id).unwrap_or(false) {
            return Err(invalid(format!("invalid {name}")));
        }
    }
    for side in ["source", "target"] {
        let address = &value[side];
        if !address.is_object() {
            return Err(invalid("missing source or target"));
        }
        let name = address["node_id"]
            .as_str()
            .ok_or_else(|| invalid("missing or invalid Node"))?;
        if name.is_empty() || name.chars().count() > 128 || name.chars().any(|c| (c as u32) < 33) {
            return Err(invalid("missing or invalid Node"));
        }
        if let Some(agent) = address.get("agent_id").filter(|v| !v.is_null()) {
            if !agent
                .as_str()
                .map(|s| {
                    !s.is_empty()
                        && s.len() <= 128
                        && s.bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b))
                })
                .unwrap_or(false)
            {
                return Err(invalid("invalid agent ID"));
            }
        }
    }
    if node
        .map(|node| value["target"]["node_id"] != node)
        .unwrap_or(false)
    {
        return Err(invalid("wrong target Node"));
    }
    if !value["payload"].is_object() {
        return Err(invalid("invalid payload"));
    }
    let raw = value["expires_at"]
        .as_str()
        .ok_or_else(|| invalid("invalid message expiry"))?;
    let expires = chrono::NaiveDateTime::parse_from_str(raw, "%Y-%m-%dT%H:%M:%SZ")
        .map_err(|_| invalid("invalid message expiry"))?;
    if expires.and_utc().timestamp() <= chrono::Utc::now().timestamp() {
        return Err(invalid("message expired"));
    }
    cam_protocol::encode(value).map_err(protocol)?;
    Ok(())
}
pub struct Response {
    pub stdout: String,
    pub stderr: String,
    pub code: u8,
}

pub fn context_dir(paths: &CamPaths, node: Option<&str>) -> PathBuf {
    let root = paths.cam_dir.join("server/messages");
    node.map(|node| root.join(format!("{:x}", Sha256::digest(node.as_bytes()))))
        .unwrap_or(root)
}
pub fn has_context(paths: &CamPaths, id: &str) -> Result<bool> {
    if !message_id(id) {
        return Ok(false);
    }
    let entries = match fs::read_dir(context_dir(paths, None)) {
        Ok(entries) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(io_error(&context_dir(paths, None), error)),
    };
    Ok(entries
        .filter_map(|e| e.ok())
        .any(|e| e.path().join(format!("{id}.json")).is_file()))
}
pub fn save_context(paths: &CamPaths, message: &Value, direction: &str) -> Result<()> {
    let id = message["message_id"]
        .as_str()
        .filter(|s| message_id(s))
        .ok_or_else(|| invalid("invalid message context ID"))?;
    let thread = match message.get("thread_id") {
        None => id,
        Some(value) => value
            .as_str()
            .ok_or_else(|| invalid("invalid message context ID"))?,
    };
    if !message_id(thread) {
        return Err(invalid("invalid message context ID"));
    }
    let local = &message[if direction == "incoming" {
        "target"
    } else {
        "source"
    }];
    let node = local["node_id"]
        .as_str()
        .ok_or_else(|| invalid("invalid context Node"))?;
    let bytes = serde_json::to_vec(&json!({"direction":direction,"message":message}))
        .map_err(|_| invalid("invalid message context"))?;
    for context in std::collections::BTreeSet::from([id, thread]) {
        crate::file::atomic_write(
            &context_dir(paths, Some(node)).join(format!("{context}.json")),
            &bytes,
        )?;
    }
    Ok(())
}
fn load_context(paths: &CamPaths, node: &str, id: &str) -> Result<Value> {
    let path = context_dir(paths, Some(node)).join(format!("{id}.json"));
    let metadata = fs::metadata(&path).map_err(|e| io_error(&path, e))?;
    if metadata.uid() != unsafe { libc::getuid() } || metadata.mode() & 0o077 != 0 {
        return Err(invalid("message context must be private"));
    }
    let value = cam_json::parse(&fs::read(&path).map_err(|e| io_error(&path, e))?)
        .map_err(|e| crate::file::json_error(&path, e))?;
    let message = &value["message"];
    if !message["message_id"]
        .as_str()
        .map(message_id)
        .unwrap_or(false)
        || ["source", "target"].iter().any(|side| {
            !message[*side]["node_id"]
                .as_str()
                .map(|node| !node.is_empty())
                .unwrap_or(false)
        })
        || message
            .get("thread_id")
            .map(|thread| !thread.as_str().map(message_id).unwrap_or(false))
            .unwrap_or(false)
    {
        return Err(invalid("invalid saved message context"));
    }
    // Stored messages can have expired: reply/wait creates a fresh envelope.
    Ok(value)
}
pub async fn record_turn(paths: &CamPaths, message: &Value) -> Result<()> {
    let id = message["message_id"]
        .as_str()
        .ok_or_else(|| invalid("invalid message ID"))?;
    let thread = match message.get("thread_id") {
        None => id,
        Some(value) => value.as_str().ok_or_else(|| invalid("invalid thread ID"))?,
    };
    if !message_id(id) || !message_id(thread) {
        return Err(invalid("invalid thread ID"));
    }
    let ledger = crate::messages::ledger::Ledger::new(paths);
    let _lock = ledger.thread_lock(thread).await?;
    if ledger
        .turns(thread)
        .iter()
        .any(|turn| turn["message_id"] == id)
    {
        return Ok(());
    }
    let text = message["payload"]["args"]["text"]
        .as_str()
        .map(str::to_owned)
        .unwrap_or_else(|| {
            message["payload"]["stdout"]
                .as_str()
                .unwrap_or("")
                .trim_end_matches('\n')
                .to_owned()
        });
    let source = &message["source"];
    let target = &message["target"];
    ledger.append([json!({"record":"turn","schema":"camc-msg/1","msg_id":thread,"seq":ledger.next_seq(thread),"message_id":id,"reply_to":message.get("reply_to"),"kind":"message","text":text,"from_id":source["agent_id"].as_str().unwrap_or(""),"from_name":source["name"].as_str().unwrap_or(""),"to_id":target["agent_id"].as_str().unwrap_or(""),"to_name":target["name"].as_str().unwrap_or(""),"from_node":source["node_id"],"to_node":target["node_id"]})])
}
pub async fn reply(
    paths: &CamPaths,
    env: &Environment,
    id: &str,
    text: &str,
) -> Result<Option<Response>> {
    if !has_context(paths, id)? {
        return Ok(None);
    }
    let path = endpoint(paths, env)?
        .ok_or_else(|| invalid("local CAM Server endpoint is required for this reply"))?;
    let mut connection = Connection::connect(&path, 30.0).await?;
    let context = load_context(paths, &connection.node_id, id)?;
    let original = &context["message"];
    let incoming = context["direction"] == "incoming";
    let local = &original[if incoming { "target" } else { "source" }];
    let remote = &original[if incoming { "source" } else { "target" }];
    if local["node_id"] != connection.node_id {
        return Err(invalid("reply context belongs to another Node"));
    }
    let mut message = json!({"version":1,"type":"message","message_id":cam_protocol::id(),"reply_to":original["message_id"],"source":local,"thread_id":original.get("thread_id").unwrap_or(&original["message_id"]),"expires_at":cam_protocol::stamp(cam_protocol::now()+86400)});
    if remote["agent_id"]
        .as_str()
        .map(|s| !s.is_empty())
        .unwrap_or(false)
    {
        message["target"] = remote.clone();
        message["operation"] = json!("message.send");
        message["payload"] =
            json!({"args":{"text":text,"to":remote["agent_id"],"msg_cmd":"send","no_wait":true}});
    } else {
        message["target"] = json!({"node_id":remote["node_id"],"receiver_id":"operation.results"});
        message["operation"] = json!("operation.result");
        message["payload"] = json!({"status":"ok","kind":"reply","stdout":format!("{text}\n"),"stderr":"","exit_code":0});
    }
    connection.publish(&message).await?;
    save_context(paths, &message, "outgoing")?;
    record_turn(paths, &message).await?;
    Ok(Some(Response {
        stdout: format!(
            "REPLIED_TO={}\nMESSAGE_ID={}\nTHREAD_ID={}\n",
            message["reply_to"].as_str().unwrap(),
            message["message_id"].as_str().unwrap(),
            message["thread_id"].as_str().unwrap()
        ),
        stderr: String::new(),
        code: 0,
    }))
}
pub async fn wait_reply(
    paths: &CamPaths,
    env: &Environment,
    id: &str,
    seconds: i64,
) -> Result<Option<Response>> {
    if !has_context(paths, id)? {
        return Ok(None);
    }
    let path = endpoint(paths, env)?
        .ok_or_else(|| invalid("local CAM Server is required to wait on this message"))?;
    let timeout = if seconds == 0 { 600 } else { seconds }.clamp(5, 86400);
    let mut connection = Connection::connect(&path, timeout as f64).await?;
    let context = load_context(paths, &connection.node_id, id)?;
    let saved = &context["message"];
    let incoming = context["direction"] == "incoming";
    let local = &saved[if incoming { "target" } else { "source" }];
    let remote = &saved[if incoming { "source" } else { "target" }];
    if local["node_id"] != connection.node_id {
        return Err(invalid("wait context belongs to another Node"));
    }
    let original = json!({"message_id":id,"source":local,"target":remote});
    connection
        .send(&json!({"type":"wait","message_id":id,"timeout":timeout}))
        .await?;
    let result = connection.await_result(&original, true).await?;
    if result.code == 0 {
        crate::messages::ledger::Ledger::new(paths).append([
            json!({"msg_id":id,"status":"replied","reply":result.stdout.trim_end_matches('\n')}),
        ])?;
    }
    Ok(Some(result))
}
pub struct Connection {
    stream: BufReader<UnixStream>,
    pub node_id: String,
    timeout: Duration,
}
impl Connection {
    pub async fn connect(path: &Path, seconds: f64) -> Result<Self> {
        if !seconds.is_finite() || seconds <= 0.0 || seconds > 86400.0 {
            return Err(invalid("CAM_SERVER_TIMEOUT must be between 0 and 86400"));
        }
        let metadata = fs::metadata(path).map_err(|e| io_error(path, e))?;
        if !metadata.file_type().is_socket() || metadata.uid() != unsafe { libc::getuid() } {
            return Err(invalid("local Server socket is not owned by this user"));
        }
        let timeout = Duration::from_secs_f64(seconds);
        let stream = tokio::time::timeout(timeout, UnixStream::connect(path))
            .await
            .map_err(|_| invalid("local Server connection timed out"))?
            .map_err(|e| io_error(path, e))?;
        let mut connection = Self {
            stream: BufReader::new(stream),
            node_id: String::new(),
            timeout,
        };
        connection
            .send(&json!({"type":"hello","version":1,"role":"camc"}))
            .await?;
        let hello = connection.read().await?;
        if hello["type"] != "hello"
            || hello["version"].as_u64() != Some(1)
            || !hello["node_id"]
                .as_str()
                .map(|s| !s.is_empty())
                .unwrap_or(false)
        {
            return Err(invalid("incompatible local CAM Server"));
        }
        connection.node_id = hello["node_id"].as_str().unwrap().into();
        Ok(connection)
    }
    pub async fn send(&mut self, value: &Value) -> Result<()> {
        tokio::time::timeout(
            self.timeout,
            cam_protocol::write_frame(self.stream.get_mut(), value),
        )
        .await
        .map_err(|_| invalid("local Server write timed out"))?
        .map_err(protocol)
    }
    async fn read_with(&mut self, timeout: Duration) -> Result<Value> {
        tokio::time::timeout(timeout, cam_protocol::read_frame(&mut self.stream))
            .await
            .map_err(|_| invalid("result timed out; delivery may be unknown"))?
            .map(|(value, _)| value)
            .map_err(protocol)
    }
    pub async fn read(&mut self) -> Result<Value> {
        self.read_with(self.timeout).await
    }
    pub async fn resolve(&mut self, node: Option<&str>, agent: Option<&str>) -> Result<Value> {
        self.send(&json!({"type":"resolve","node":node,"agent":agent}))
            .await?;
        let answer = self.read().await?;
        if answer["type"] != "resolved" {
            return Err(invalid(
                answer["error"].as_str().unwrap_or("TARGET_UNRESOLVED"),
            ));
        }
        if !answer["node_id"]
            .as_str()
            .map(|s| !s.is_empty())
            .unwrap_or(false)
            || (agent.is_some()
                && !answer["agent_id"]
                    .as_str()
                    .map(|s| !s.is_empty())
                    .unwrap_or(false))
        {
            return Err(invalid("TARGET_UNRESOLVED"));
        }
        Ok(json!({"node_id":answer["node_id"],"agent_id":answer.get("agent_id")}))
    }
    pub async fn publish(&mut self, message: &Value) -> Result<()> {
        self.send(&json!({"type":"publish","message":message}))
            .await?;
        let answer = self.read().await?;
        if answer["type"] != "accepted" || answer["message_id"] != message["message_id"] {
            return Err(invalid(
                answer["error"].as_str().unwrap_or("reply was not accepted"),
            ));
        }
        Ok(())
    }
    pub async fn submit(&mut self, message: &Value, wait_reply: bool) -> Result<Response> {
        validate_envelope(message, None)?;
        if !cam_protocol::AGENT_OPERATIONS.contains(&message["operation"].as_str().unwrap_or(""))
            || !message["target"]["agent_id"].is_string()
        {
            return Err(invalid("UNSUPPORTED_OPERATION"));
        }
        self.send(message).await?;
        self.await_result(message, wait_reply).await
    }
    pub async fn await_result(&mut self, request: &Value, wait_reply: bool) -> Result<Response> {
        let deadline = tokio::time::Instant::now() + self.timeout;
        loop {
            let remaining = deadline
                .checked_duration_since(tokio::time::Instant::now())
                .filter(|d| !d.is_zero())
                .ok_or_else(|| invalid("result timed out; delivery may be unknown"))?;
            let result = self.read_with(remaining).await?;
            if result["type"] == "error" {
                return Err(invalid(
                    result["error"]
                        .as_str()
                        .unwrap_or("Server rejected request"),
                ));
            }
            validate_envelope(&result, Some(&self.node_id))?;
            if wait_reply && result["operation"] == "message.send" {
                if result["reply_to"] != request["message_id"]
                    || result["source"]["node_id"] != request["target"]["node_id"]
                    || result["source"]["agent_id"] != request["target"]["agent_id"]
                    || result["target"]["agent_id"] != request["source"]["agent_id"]
                {
                    return Err(invalid("reply source/target mismatch"));
                }
                let text = result["payload"]["args"]["text"]
                    .as_str()
                    .ok_or_else(|| invalid("invalid reply text"))?;
                return Ok(Response {
                    stdout: format!("{text}\n"),
                    stderr: String::new(),
                    code: 0,
                });
            }
            if result["operation"] != "operation.result"
                || result["message_id"] == request["message_id"]
                || result["reply_to"] != request["message_id"]
            {
                return Err(invalid("unrelated or invalid result"));
            }
            if result["source"]["node_id"] != request["target"]["node_id"]
                || result["source"]["agent_id"] != request["target"]["agent_id"]
                || result["target"]["receiver_id"] != "operation.results"
            {
                return Err(invalid("result source/target mismatch"));
            }
            let payload = &result["payload"];
            if payload["status"] == "pending" {
                continue;
            }
            if wait_reply
                && payload["kind"] == "delivery"
                && payload["exit_code"].as_u64() == Some(0)
            {
                continue;
            }
            let stdout = payload["stdout"]
                .as_str()
                .ok_or_else(|| invalid("invalid stdout/stderr/exit_code result"))?;
            let stderr = payload["stderr"]
                .as_str()
                .ok_or_else(|| invalid("invalid stdout/stderr/exit_code result"))?;
            let code = payload["exit_code"]
                .as_u64()
                .filter(|n| *n <= 255)
                .ok_or_else(|| invalid("invalid stdout/stderr/exit_code result"))?
                as u8;
            let status = payload["status"].as_str().unwrap_or("");
            if !["ok", "error", "unknown"].contains(&status) {
                return Err(invalid("invalid result status"));
            }
            if status != "ok" && code == 0 {
                return Err(invalid("failed or unknown result cannot succeed"));
            }
            return Ok(Response {
                stdout: stdout.into(),
                stderr: stderr.into(),
                code,
            });
        }
    }
}
