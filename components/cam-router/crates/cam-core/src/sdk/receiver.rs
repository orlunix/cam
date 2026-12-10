//! Durable Source-compatible SDK claims. Transport acceptance is never a reason
//! to replay an operation after a crash, timeout or disconnected worker.
use super::{invalid, operation, text, Context, Output};
use crate::{file, io_error, legacy_json, Result};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs,
    os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt},
    process::Stdio,
    time::Duration,
};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

pub const LIMIT: usize = 4 * 1024 * 1024;
pub fn validate_envelope(message: &Value, node: &str) -> Result<()> {
    if message["version"].as_u64() != Some(1) {
        return Err(invalid("unsupported message version"));
    }
    if message["type"] != "message" {
        return Err(invalid("expected message"));
    }
    if !cam_protocol::valid_id(text(message, "message_id")) {
        return Err(invalid("invalid message ID"));
    }
    for field in ["reply_to", "thread_id"] {
        if message
            .get(field)
            .filter(|v| !v.is_null())
            .map(|v| !v.as_str().map(cam_protocol::valid_id).unwrap_or(false))
            .unwrap_or(false)
        {
            return Err(invalid(format!("invalid {field}")));
        }
    }
    for side in ["source", "target"] {
        let address = &message[side];
        if !address.is_object() {
            return Err(invalid("missing source or target"));
        }
        let name = text(address, "node_id");
        if name.is_empty() || name.chars().count() > 128 || name.chars().any(|c| (c as u32) < 33) {
            return Err(invalid("missing or invalid Node"));
        }
        if address
            .get("agent_id")
            .filter(|v| !v.is_null())
            .map(|v| !v.as_str().map(cam_protocol::agent_id).unwrap_or(false))
            .unwrap_or(false)
        {
            return Err(invalid("invalid agent ID"));
        }
    }
    if message["target"]["node_id"] != node {
        return Err(invalid("wrong target Node"));
    }
    if !message["payload"].is_object() {
        return Err(invalid("invalid payload"));
    }
    let end = cam_protocol::expiry(message).map_err(|_| invalid("invalid message expiry"))?;
    if end as f64 <= crate::legacy_remote::now() {
        return Err(invalid("message expired"));
    }
    if legacy_json::encode_unicode(message).len() + 1 > LIMIT {
        return Err(invalid("message exceeds frame limit"));
    }
    Ok(())
}
pub fn validate_operation(message: &Value, node: &str) -> Result<()> {
    validate_envelope(message, node)?;
    if operation::options(text(message, "operation")).is_none() {
        return Err(invalid("UNSUPPORTED_OPERATION"));
    }
    if !message["target"]["agent_id"]
        .as_str()
        .map(cam_protocol::agent_id)
        .unwrap_or(false)
    {
        return Err(invalid("a specific agent ID is required"));
    }
    Ok(())
}
pub fn result(message: &Value, output: &Output, status: Option<&str>) -> Value {
    let mut v = cam_protocol::result(
        message,
        &output.stdout,
        &output.stderr,
        (output.code.rem_euclid(256)) as u8,
        status.unwrap_or(if output.code == 0 { "ok" } else { "error" }),
    );
    if message["operation"] == "message.send" {
        v["payload"]["kind"] = json!("delivery");
    }
    v
}
pub fn sql(error: rusqlite::Error) -> crate::Error {
    invalid(format!("SDK state: {error}"))
}
impl Context {
    pub fn connection(&self) -> Result<Connection> {
        file::ensure_parent(&self.state)?;
        let handle = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&self.state)
            .map_err(|e| io_error(&self.state, e))?;
        let meta = handle.metadata().map_err(|e| io_error(&self.state, e))?;
        if !meta.is_file() || meta.uid() != unsafe { libc::getuid() } {
            return Err(invalid("SDK state must be owned by this user"));
        }
        handle
            .set_permissions(fs::Permissions::from_mode(0o600))
            .map_err(|e| io_error(&self.state, e))?;
        let db = Connection::open(&self.state).map_err(sql)?;
        db.busy_timeout(Duration::from_secs(10)).map_err(sql)?;
        db.execute_batch("CREATE TABLE IF NOT EXISTS operations(source TEXT,id TEXT,digest TEXT,result TEXT,PRIMARY KEY(source,id));").map_err(sql)?;
        Ok(db)
    }
    pub async fn execute(&self, message: &Value) -> Result<Value> {
        validate_envelope(message, &self.node)?;
        if let Err(error) = validate_operation(message, &self.node)
            .and_then(|_| operation::validate_options(message))
        {
            return Ok(result(
                message,
                &Output::error(2, format!("{error}\n")),
                None,
            ));
        }
        let source = text(&message["source"], "node_id");
        let id = text(message, "message_id");
        let digest = format!(
            "{:x}",
            Sha256::digest(legacy_json::encode_unicode(message).as_bytes())
        );
        {
            let mut db = self.connection()?;
            let tx = db
                .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
                .map_err(sql)?;
            let row: Option<(String, Option<String>)> = tx
                .query_row(
                    "SELECT digest,result FROM operations WHERE source=? AND id=?",
                    params![source, id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()
                .map_err(sql)?;
            if let Some((prior, output)) = row {
                if prior != digest {
                    return Ok(result(
                        message,
                        &Output::error(2, "MESSAGE_CONFLICT\n"),
                        None,
                    ));
                }
                return match output {
                    Some(raw) => cam_json::parse(raw.as_bytes())
                        .map_err(|_| invalid("damaged SDK result; operation was not replayed")),
                    None => Ok(result(
                        message,
                        &Output::error(2, "operation outcome unknown; not replayed\n"),
                        Some("unknown"),
                    )),
                };
            }
            tx.execute(
                "INSERT INTO operations VALUES (?,?,?,NULL)",
                params![source, id, digest],
            )
            .map_err(sql)?;
            tx.commit().map_err(sql)?;
        }
        let response = match self.operation_child(message).await {
            Ok(output) => result(message, &output, None),
            Err(error) => result(
                message,
                &Output::error(2, format!("{error}; outcome unknown\n")),
                Some("unknown"),
            ),
        };
        let response = if cam_protocol::encode(&response).is_ok() {
            response
        } else {
            result(
                message,
                &Output::error(1, "operation output exceeds frame limit\n"),
                None,
            )
        };
        self.connection()?
            .execute(
                "UPDATE operations SET result=? WHERE source=? AND id=?",
                params![serde_json::to_string(&response).unwrap(), source, id],
            )
            .map_err(sql)?;
        Ok(response)
    }
    async fn operation_child(&self, message: &Value) -> Result<Output> {
        let mut command = tokio::process::Command::new(&self.executable);
        command
            .arg("_sdk_operation")
            .env_clear()
            .envs(&self.env)
            .env("HOME", &self.paths.home)
            .env("CAM_SERVER_WORKER_NODE", &self.node)
            .env("CAM_SERVER_WORKER_STATE", &self.state)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        let mut child = command.spawn().map_err(|e| io_error(&self.executable, e))?;
        let mut input = child.stdin.take().unwrap();
        let output = child.stdout.take().unwrap();
        let errors = child.stderr.take().unwrap();
        let mut out = Vec::new();
        let mut err = Vec::new();
        let bytes = cam_protocol::encode(message).map_err(|e| invalid(e.to_string()))?;
        let work = async {
            let write = async move {
                input.write_all(&bytes).await?;
                drop(input);
                Ok::<(), std::io::Error>(())
            };
            let outread = async {
                output
                    .take((LIMIT + 1) as u64)
                    .read_to_end(&mut out)
                    .await?;
                if out.len() > LIMIT {
                    return Err(std::io::Error::new(
                        std::io::ErrorKind::InvalidData,
                        "SDK output exceeds frame limit",
                    ));
                }
                Ok(())
            };
            let errread = async {
                errors
                    .take((LIMIT + 1) as u64)
                    .read_to_end(&mut err)
                    .await?;
                if err.len() > LIMIT {
                    return Err(std::io::Error::new(
                        std::io::ErrorKind::InvalidData,
                        "SDK stderr exceeds frame limit",
                    ));
                }
                Ok(())
            };
            let (_, status, _, _) = tokio::try_join!(write, child.wait(), outread, errread)?;
            Ok::<_, std::io::Error>(status)
        };
        let status = match tokio::time::timeout(Duration::from_secs(60), work).await {
            Ok(Ok(status)) => status,
            _ => {
                let _ = child.kill().await;
                let _ = child.wait().await;
                return Err(invalid("operation worker failed or timed out"));
            }
        };
        if !status.success() {
            return Err(invalid("operation worker failed"));
        }
        let mut output: Output = serde_json::from_slice(&out)
            .map_err(|_| invalid("operation worker returned invalid output"))?;
        output.stderr.push_str(&String::from_utf8_lossy(&err));
        Ok(output)
    }
    pub async fn management_operation(&self, message: &Value) -> Result<Value> {
        validate_operation(message, &self.node)?;
        let source = text(&message["source"], "node_id");
        let id = text(message, "message_id");
        let semantic = json!({"source":message["source"],"target":message["target"],"operation":message["operation"],"payload":message["payload"]});
        let digest = format!(
            "{:x}",
            Sha256::digest(legacy_json::encode(&semantic).as_bytes())
        );
        let saved = {
            let db = self.connection()?;
            db.execute_batch("CREATE TABLE IF NOT EXISTS management_requests(source TEXT,id TEXT,digest TEXT,message TEXT,PRIMARY KEY(source,id));").map_err(sql)?;
            db.execute(
                "INSERT OR IGNORE INTO management_requests VALUES (?,?,?,?)",
                params![source, id, digest, serde_json::to_string(message).unwrap()],
            )
            .map_err(sql)?;
            let (prior, raw): (String, String) = db
                .query_row(
                    "SELECT digest,message FROM management_requests WHERE source=? AND id=?",
                    params![source, id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .map_err(sql)?;
            if prior != digest {
                return Err(invalid("MESSAGE_CONFLICT"));
            }
            let previous: Option<Option<String>> = db
                .query_row(
                    "SELECT result FROM operations WHERE source=? AND id=?",
                    params![source, id],
                    |r| r.get(0),
                )
                .optional()
                .map_err(sql)?;
            if let Some(result0) = previous {
                return match result0 {
                    Some(raw) => {
                        cam_json::parse(raw.as_bytes()).map_err(|_| invalid("damaged SDK result"))
                    }
                    None => Ok(result(
                        message,
                        &Output::error(2, "operation outcome unknown; not replayed\n"),
                        Some("unknown"),
                    )),
                };
            }
            cam_json::parse(raw.as_bytes()).map_err(|_| invalid("damaged management request"))?
        };
        self.execute(&saved).await
    }
}
