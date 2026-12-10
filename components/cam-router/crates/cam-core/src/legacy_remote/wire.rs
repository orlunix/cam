//! Legacy token/request JSON-line wire protocol, bounded before sending. A
//! failed connection is retryable; any failure after a write attempt is not.
use super::{invalid, FRAME_CAP};
use crate::Result;
use serde_json::{json, Value};
use std::time::Duration;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpStream,
    time::{timeout_at, Instant},
};

#[derive(Debug)]
pub enum Delivery {
    NotSent,
    Response(Value),
    Unknown,
}
pub async fn call(port: u16, token: &str, request: &Value, deadline: Instant) -> Result<Delivery> {
    let mut bytes = serde_json::to_vec(&json!({"token":token,"request":request}))
        .map_err(|e| invalid(e.to_string()))?;
    bytes.push(b'\n');
    if bytes.len() > FRAME_CAP {
        return Err(invalid("legacy tunnel request exceeds 4 MiB"));
    }
    if Instant::now() >= deadline {
        return Ok(Delivery::NotSent);
    }
    let mut stream = match timeout_at(
        deadline.min(Instant::now() + Duration::from_millis(250)),
        TcpStream::connect((std::net::Ipv4Addr::LOCALHOST, port)),
    )
    .await
    {
        Ok(Ok(stream)) => stream,
        _ => return Ok(Delivery::NotSent),
    };
    let result = timeout_at(deadline, async {
        stream.write_all(&bytes).await.ok()?;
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
                let value: Value = cam_json::parse(&bytes[..pos]).ok()?;
                if !value.is_object() || !value["ok"].is_boolean() {
                    return None;
                }
                // Some historical Desktop peers omit id; when present it must
                // correlate, never print another operation's response.
                if let Some(id) = value.get("id") {
                    if id != &request["id"] {
                        return None;
                    }
                }
                return Some(value);
            }
        }
    })
    .await;
    Ok(match result {
        Ok(Some(response)) => Delivery::Response(response),
        _ => Delivery::Unknown,
    })
}
