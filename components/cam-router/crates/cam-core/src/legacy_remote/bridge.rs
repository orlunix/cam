use super::{
    files, fresh, invalid, json_files, name, now, read_json, request, timeout, wire, write_json,
    Context, Output,
};
use crate::{file, Result};
use serde_json::Value;
use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
};
use tokio::time::Instant;

pub fn cards(home: &Path) -> BTreeMap<String, Value> {
    json_files(&home.join("hubs"))
        .into_iter()
        .filter_map(|path| {
            let card = read_json(&path)?;
            if !fresh(&card, 90.0, now()) {
                return None;
            }
            let id = card["hub_id"]
                .as_str()
                .filter(|s| !s.is_empty())
                .map(str::to_owned)
                .or_else(|| path.file_stem()?.to_str().map(str::to_owned))?;
            name(&id).ok()?;
            Some((id, card))
        })
        .collect()
}
pub fn target(req: &Value) -> &str {
    let args = match req["argv"].as_array() {
        Some(args) => args,
        None => return "",
    };
    let pos = if super::TARGETED_VERBS.contains(&args.first().and_then(Value::as_str).unwrap_or(""))
    {
        1
    } else if args.first().and_then(Value::as_str) == Some("msg")
        && args.get(1).and_then(Value::as_str) == Some("send")
    {
        2
    } else {
        return "";
    };
    args.get(pos)
        .and_then(Value::as_str)
        .filter(|s| !s.starts_with('-'))
        .unwrap_or("")
}
pub fn covers(card: &Value, reference: &str) -> bool {
    card["covers"]
        .as_array()
        .into_iter()
        .flatten()
        .any(|entry| {
            let names = if entry.is_object() {
                vec![entry["name"].as_str(), entry["key"].as_str()]
            } else {
                vec![entry.as_str()]
            };
            names
                .into_iter()
                .flatten()
                .filter(|s| !s.is_empty())
                .any(|s| reference == s || reference.starts_with(&format!("{s}:")))
        })
}
pub fn should_claim(req: &Value, cards: &BTreeMap<String, Value>, mine: &str) -> bool {
    let reference = target(req);
    !reference.contains(':')
        || cards
            .get(mine)
            .map(|c| covers(c, reference))
            .unwrap_or(false)
        || !cards
            .iter()
            .any(|(id, card)| id != mine && covers(card, reference))
}
pub struct Drain {
    pub requests: Vec<Value>,
    paths: Vec<PathBuf>,
    _lock: fs::File,
}
impl Drain {
    /// Call only after stdout was written successfully. Interrupted drains leave
    /// claimed files for the same live hub, or adoption after its card expires.
    pub fn acknowledge(self) {
        for path in self.paths {
            let _ = fs::remove_file(path);
        }
    }
}
impl Context {
    pub fn hub_drain(&self, bridge_id: &str) -> Result<Drain> {
        if !bridge_id.is_empty() {
            name(bridge_id)?;
        }
        let home = self.mailbox();
        for sub in ["outbox", "inbox", "hubs"] {
            file::ensure_parent(&home.join(sub).join(".placeholder"))?;
        }
        let lock = file::lock(&home.join("drain.lock"))?;
        let cards = cards(&home);
        let mut requests = Vec::new();
        let mut paths = Vec::new();
        for mut path in files(&home.join("outbox")) {
            let base = match path.file_name().and_then(|s| s.to_str()) {
                Some(s) => s.to_owned(),
                None => continue,
            };
            let (original, owner) = if let Some((base, id)) = base.rsplit_once(".claimed-") {
                if !base.ends_with(".json") || name(id).is_err() {
                    continue;
                }
                (base.to_owned(), Some(id.to_owned()))
            } else if base.ends_with(".json") {
                (base.clone(), None)
            } else {
                continue;
            };
            if owner
                .as_deref()
                .map(|id| id != bridge_id && cards.contains_key(id))
                .unwrap_or(false)
            {
                continue;
            }
            let req = match read_json(&path).filter(|r| r.is_object()) {
                Some(req) => req,
                None => continue,
            };
            if owner.is_none() && !bridge_id.is_empty() && !should_claim(&req, &cards, bridge_id) {
                continue;
            }
            if !bridge_id.is_empty() && owner.as_deref() != Some(bridge_id) {
                let claimed = path.with_file_name(format!("{original}.claimed-{bridge_id}"));
                if claimed.exists() || fs::rename(&path, &claimed).is_err() {
                    continue;
                }
                path = claimed;
            }
            requests.push(req);
            paths.push(path);
        }
        Ok(Drain {
            requests,
            paths,
            _lock: lock,
        })
    }
    pub async fn bridge_submit(&self, args: &[String]) -> Result<Output> {
        let home = self.mailbox();
        if !home.join("outbox").is_dir() {
            return Ok(Output::error(
                2,
                "camc: bridge unavailable (no bridge host mailbox on this node)\n",
            ));
        }
        let req = request(args, &self.env);
        let deadline = Instant::now() + timeout(&self.env, "CAMB_TIMEOUT_MS", 30.0, 0.0);
        let reference = target(&req);
        let mut candidates = Vec::new();
        for (id, card) in cards(&home) {
            let port = match card["tunnel"]["port"]
                .as_u64()
                .filter(|n| *n > 0 && *n <= 65535)
            {
                Some(port) => port as u16,
                None => continue,
            };
            if reference.contains(':') && !covers(&card, reference) {
                continue;
            }
            let token = fs::read_to_string(home.join("hubs").join(format!("{id}.token")))
                .unwrap_or_default();
            if token.trim().is_empty() {
                continue;
            }
            let priority = card["tunnel"]["priority"]
                .as_i64()
                .or_else(|| card["tunnel"]["priority"].as_str()?.parse().ok())
                .unwrap_or(0);
            candidates.push((priority, id, port, token.trim().to_owned()));
        }
        candidates.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
        for (_, _, port, token) in candidates {
            match wire::call(port, &token, &req, deadline).await? {
                wire::Delivery::NotSent => (),
                wire::Delivery::Response(resp)
                    if resp["error"]
                        .as_str()
                        .unwrap_or("")
                        .starts_with("not_my_fleet") =>
                {
                    ()
                }
                wire::Delivery::Response(resp) => return Ok(super::emit(&resp)),
                wire::Delivery::Unknown => return self.uncertain(&home, &req),
            }
        }
        let id = req["id"]
            .as_str()
            .ok_or_else(|| invalid("request id is missing"))?;
        write_json(&home.join("outbox").join(format!("{id}.json")), &req)?;
        let wait = timeout(&self.env, "CAMB_TIMEOUT_MS", 30.0, 0.0);
        if let Some(response) = self
            .poll_inbox(&home.join("inbox").join(format!("{id}.json")), wait)
            .await?
        {
            return Ok(response);
        }
        Ok(Output::error(
            2,
            "camc: bridge unavailable (hub not connected or bridge disabled on this node)\n",
        ))
    }
}
