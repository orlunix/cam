use super::{
    fresh, invalid, json_files, name, now, read_json, request, target_pos, timeout, wire,
    write_json, Context, Output,
};
use crate::{file, io_error, Result};
use serde_json::{json, Value};
use std::{fs, path::PathBuf};
use tokio::time::Instant;

pub fn prefixes(machine: &Value) -> Vec<String> {
    let mut out = Vec::new();
    if let Some(name) = machine["name"].as_str().filter(|s| !s.is_empty()) {
        out.push(name.into());
    }
    if let Some(host) = machine["host"].as_str().filter(|s| !s.is_empty()) {
        let port = machine
            .get("port")
            .filter(|p| !p.is_null() && **p != 0 && **p != "")
            .map(super::text)
            .unwrap_or_else(|| "22".into());
        out.extend([host.into(), format!("{host}:{port}")]);
        if let Some(user) = machine["user"].as_str().filter(|s| !s.is_empty()) {
            out.extend([format!("{user}@{host}"), format!("{user}@{host}:{port}")]);
        }
    }
    out.sort();
    out.dedup();
    out.sort_by_key(|s| std::cmp::Reverse(s.len()));
    out
}
pub fn resolve_machine(reference: &str, machines: &[Value]) -> Option<Value> {
    let mut best = None;
    let mut len = 0;
    for machine in machines {
        for prefix in prefixes(machine) {
            if reference.starts_with(&format!("{prefix}:")) && prefix.len() > len {
                len = prefix.len();
                best = Some(machine.clone());
            }
        }
    }
    best
}
pub fn strip(args: &[String], machine: &Value) -> Vec<String> {
    let mut args = args.to_vec();
    if let Some(pos) = target_pos(&args) {
        for prefix in prefixes(machine) {
            if let Some(rest) = args[pos].strip_prefix(&format!("{prefix}:")) {
                args[pos] = rest.to_owned();
                break;
            }
        }
    }
    args
}
impl Context {
    pub fn tunnel_status(&self) -> Result<Vec<Value>> {
        self.machines()?.iter().map(|machine| {
            let name=machine["name"].as_str().ok_or_else(||invalid("SSH machine has no name"))?;
            let home=self.machine_home(name)?;
            let card=self.tunnel_card(name)?.unwrap_or(Value::Null);
            let pid=card["pid"].as_u64().or_else(||read_json(&self.paths.cam_dir.join("pids").join(format!("tunnel-{name}.pid"))).and_then(|v|v["pid"].as_u64())).and_then(|n|u32::try_from(n).ok());
            let alive=pid.and_then(crate::process_identity::Process::read).map(|p|(p.is_daemon("_tunnel_keep",name) || card["native_executable"].as_str().map(|exe|p.is_daemon_executable("_tunnel_keep",name,std::path::Path::new(exe))).unwrap_or(false)) && p.home_is(&self.paths.home) && card["identity"]["start_ticks"].as_u64().map(|b|b==p.identity.start_ticks).unwrap_or(true)).unwrap_or(false);
            let mut state=card["state"].as_str().unwrap_or("down");
            if state=="up" && (!alive || !fresh(&card,60.0,now())) {state="down";}
            Ok(json!({"name":name,"host":machine["host"],"state":state,"keeper":if alive {"running"} else {"stopped"},"local_port":card["local_port"],"since":card["since"],"reconnects":card["reconnects"].as_u64().unwrap_or(0),"last_error":card["last_error"],"queued":json_files(&home.join("outbox")).len(),"inbox":json_files(&home.join("inbox")).len()}))
        }).collect()
    }
    pub fn machine_home(&self, machine: &str) -> Result<PathBuf> {
        Ok(self.paths.cam_dir.join("tunnels").join(name(machine)?))
    }
    pub fn tunnel_connection(&self, machine: &str) -> Result<Option<(u16, String)>> {
        name(machine)?;
        let home = self.paths.cam_dir.join("tunnels");
        let card = self.tunnel_card(machine)?.unwrap_or(Value::Null);
        if card["state"] != "up" || !fresh(&card, 60.0, now()) {
            return Ok(None);
        }
        let port = match card["local_port"]
            .as_u64()
            .filter(|n| *n > 0 && *n <= 65535)
        {
            Some(n) => n as u16,
            None => return Ok(None),
        };
        let token = fs::read_to_string(home.join(format!("{machine}.token"))).unwrap_or_default();
        Ok((!token.trim().is_empty()).then(|| (port, token.trim().to_owned())))
    }
    fn machine_request(&self, machine: &Value, args: &[String]) -> Value {
        let mut req = request(args, &self.env);
        req["machine"] = machine["name"].clone();
        req["proto"] = json!(1);
        req
    }
    pub async fn tunnel_submit(&self, machine: &Value, args: &[String]) -> Result<Output> {
        let name = machine["name"]
            .as_str()
            .ok_or_else(|| invalid("SSH machine has no name"))?;
        let home = self.machine_home(name)?;
        let req = self.machine_request(machine, args);
        if let Some((port, token)) = self.tunnel_connection(name)? {
            let mut sent = req.clone();
            sent["argv"] = json!(strip(args, machine));
            match wire::call(
                port,
                &token,
                &sent,
                Instant::now() + timeout(&self.env, "CAMC_TUNNEL_TIMEOUT_MS", 30.0, 0.5),
            )
            .await?
            {
                wire::Delivery::NotSent => (),
                wire::Delivery::Response(resp) => return Ok(super::emit(&resp)),
                wire::Delivery::Unknown => return self.uncertain(&home, &req),
            }
        }
        let id = req["id"].as_str().unwrap();
        write_json(&home.join("outbox").join(format!("{id}.json")), &req)?;
        file::ensure_parent(&home.join("inbox/.placeholder"))?;
        if let Some(response) = self
            .poll_inbox(
                &home.join("inbox").join(format!("{id}.json")),
                timeout(&self.env, "CAMC_TUNNEL_MAILBOX_MS", 5.0, 0.0),
            )
            .await?
        {
            return Ok(response);
        }
        Ok(Output::error(2,format!("camc: tunnel to '{name}' unavailable; request queued to mailbox (id {})\ncamc: the keeper flushes when the tunnel is back ('camc tunnel up {name}'); replies: 'camc tunnel inbox {name}'\n",&id[..8])))
    }
    pub async fn tunnel_flush(&self, machine: &Value) -> Result<(usize, usize)> {
        let name = machine["name"]
            .as_str()
            .ok_or_else(|| invalid("SSH machine has no name"))?;
        let home = self.machine_home(name)?;
        let _lock = file::lock_cancellable(&home.join("flush.lock")).await?;
        let paths = json_files(&home.join("outbox"));
        let total = paths.len();
        let mut sent = 0;
        for path in paths {
            let (port, token) = match self.tunnel_connection(name)? {
                Some(c) => c,
                None => break,
            };
            let req = match read_json(&path).filter(|r| r.is_object()) {
                Some(req) => req,
                None => continue,
            };
            let id = match req["id"].as_str().filter(|s| super::name(s).is_ok()) {
                Some(id) => id,
                None => continue,
            };
            let args = match req["argv"].as_array().and_then(|a| {
                a.iter()
                    .map(|s| s.as_str().map(str::to_owned))
                    .collect::<Option<Vec<_>>>()
            }) {
                Some(args) => args,
                None => continue,
            };
            let mut send_req = req.clone();
            send_req["argv"] = json!(strip(&args, machine));
            // Persist BEFORE attempting the write. A killed flusher must not
            // leave an apparently unsent request that the next tick can replay.
            let claim = home.join("inflight").join(path.file_name().unwrap());
            file::ensure_parent(&claim)?;
            fs::rename(&path, &claim).map_err(|e| io_error(&path, e))?;
            let delivery = wire::call(
                port,
                &token,
                &send_req,
                Instant::now() + timeout(&self.env, "CAMC_TUNNEL_TIMEOUT_MS", 30.0, 0.5),
            )
            .await;
            let mut resp = match delivery {
                Ok(wire::Delivery::NotSent) => {
                    fs::rename(&claim, &path).map_err(|e| io_error(&path, e))?;
                    break;
                }
                Ok(wire::Delivery::Response(resp)) => resp,
                Ok(wire::Delivery::Unknown) | Err(_) => {
                    json!({"id":id,"ok":false,"error":"delivery unknown; request was not retried"})
                }
            };
            resp.as_object_mut()
                .unwrap()
                .entry("argv")
                .or_insert(req["argv"].clone());
            resp.as_object_mut()
                .unwrap()
                .entry("machine")
                .or_insert(json!(name));
            resp["flushed_at"] = json!(now());
            write_json(&home.join("inbox").join(format!("{id}.json")), &resp)?;
            fs::remove_file(&claim).map_err(|e| io_error(&claim, e))?;
            sent += 1;
        }
        Ok((sent, total - sent))
    }
    /// Returns files without deleting them: CLI output must succeed before ack.
    pub fn tunnel_inbox(&self, machine: &str) -> Result<Vec<(PathBuf, Value)>> {
        Ok(json_files(&self.machine_home(machine)?.join("inbox"))
            .into_iter()
            .filter_map(|p| Some((p.clone(), read_json(&p)?)))
            .collect())
    }
    pub async fn tunnel_agents(&self, machine: &Value) -> Result<(bool, String)> {
        let name = machine["name"]
            .as_str()
            .ok_or_else(|| invalid("SSH machine has no name"))?;
        let (port, token) = match self.tunnel_connection(name)? {
            Some(c) => c,
            None => {
                return Ok((
                    false,
                    format!("tunnel down (start it: camc tunnel up {name})"),
                ))
            }
        };
        let req = self.machine_request(machine, &["list".into()]);
        match wire::call(
            port,
            &token,
            &req,
            Instant::now() + timeout(&self.env, "CAMC_TUNNEL_TIMEOUT_MS", 30.0, 0.5),
        )
        .await?
        {
            wire::Delivery::Response(resp) => Ok((
                resp["ok"] == true,
                resp[if resp["ok"] == true { "text" } else { "error" }]
                    .as_str()
                    .unwrap_or("")
                    .to_owned(),
            )),
            _ => Ok((false, "tunnel transport failure".into())),
        }
    }
}
