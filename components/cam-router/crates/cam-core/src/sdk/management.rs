use super::{invalid, receiver::sql, text, Context};
use crate::{file, record::AgentRecord, store::AgentStore, Result};
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Value};
pub fn metadata(record: &AgentRecord, node: &str) -> Result<Value> {
    use cam_json::{unix_json as json, UnixValue as Value};
    let fallback = |name: &str, default: Value| {
        record
            .task_field(name)
            .filter(|v| crate::record::unix_truthy(v))
            .or_else(|| record.get(name))
            .filter(|v| crate::record::unix_truthy(v))
            .cloned()
            .unwrap_or(default)
    };
    let name = fallback("name", json!(record.id().unwrap_or("")));
    let tool = fallback("tool", record.get("tool").cloned().unwrap_or(json!("")));
    let path = record
        .get("context_path")
        .filter(|v| crate::record::unix_truthy(v))
        .or_else(|| record.get("path"))
        .cloned()
        .unwrap_or(json!(""));
    let tags = record
        .task_field("tags")
        .and_then(|value| value.as_array())
        .map(|a| {
            a.iter()
                .filter(|v| v.is_string())
                .cloned()
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    json!({"node_id":node,"id":record.id(),"name":name,"tags":tags,"tool":tool,"path":path,"status":record.get("status"),"state":record.get("state"),"phase":record.get("phase"),"hostname":record.get("hostname"),"backend":"legacy","launch_id":record.get("launch_id"),"exit_reason":record.get("exit_reason")}).into_unicode().map_err(|_| invalid("Agent metadata cannot be represented by wire protocol v1"))
}
impl Context {
    pub async fn control(&self, action: &str, args: &Value) -> Result<Value> {
        let store = AgentStore::new(self.paths.agents());
        match action {
            "agents.snapshot" => {
                let host = crate::info::hostname()?;
                return Ok(
                    json!({"agents":store.list()?.iter().filter(|r|crate::info::same_host(r.text("hostname"),&host)).map(|r|metadata(r,&self.node)).collect::<Result<Vec<_>>>()?}),
                );
            }
            "agent.update" => return self.update_attributes(args),
            "agent.operation" => return self.management_operation(&args["message"]).await,
            _ => (),
        }
        let agent = self
            .local_record(text(args, "agent_id"))
            .map_err(|_| invalid("AGENT_NOT_FOUND on this Node"))?;
        if matches!(
            action,
            "terminal.resolve" | "terminal.list" | "terminal.create" | "terminal.close"
        ) {
            return self.terminal_request(action, &agent, args).await;
        }
        if action == "loop.deliver" {
            let _lock = file::lock_cancellable(&file::sibling(&self.state, ".loop.lock")).await?;
            let loop_id = args["loop_id"]
                .as_str()
                .ok_or_else(|| invalid("loop_id required"))?;
            let owner = args["owner"]
                .as_str()
                .ok_or_else(|| invalid("loop owner required"))?;
            let agent_id = agent.id().unwrap();
            {
                let db = self.connection()?;
                db.execute_batch("CREATE TABLE IF NOT EXISTS loop_owners(id TEXT PRIMARY KEY,agent TEXT,owner TEXT);CREATE TABLE IF NOT EXISTS loop_activity(agent TEXT PRIMARY KEY,sent_at REAL);").map_err(sql)?;
                db.execute(
                    "INSERT OR IGNORE INTO loop_owners VALUES (?,?,?)",
                    params![loop_id, agent_id, owner],
                )
                .map_err(sql)?;
                let binding: (String, String) = db
                    .query_row(
                        "SELECT agent,owner FROM loop_owners WHERE id=?",
                        params![loop_id],
                        |r| Ok((r.get(0)?, r.get(1)?)),
                    )
                    .map_err(sql)?;
                if binding != (agent_id.into(), owner.into()) {
                    return Err(invalid("loop has another scheduling owner"));
                }
                let prior: Option<f64> = db
                    .query_row(
                        "SELECT sent_at FROM loop_activity WHERE agent=?",
                        params![agent_id],
                        |r| r.get(0),
                    )
                    .optional()
                    .map_err(sql)?;
                if prior
                    .map(|v| crate::legacy_remote::now() - v < 60.0)
                    .unwrap_or(false)
                {
                    return Ok(
                        json!({"deferred":true,"reason":"prior continuation is still in its activity window"}),
                    );
                }
            }
            let current = self.local_record(agent_id)?;
            if current.text("status") != Some("alive")
                || current.text("state") != Some("idle")
                || current.text("phase") != Some("started")
            {
                return Ok(json!({"deferred":true,"reason":"target is not alive/idle/started"}));
            }
            let result = self.management_operation(&args["message"]).await?;
            if result["payload"]["exit_code"] == 0 {
                self.connection()?
                    .execute(
                        "INSERT OR REPLACE INTO loop_activity VALUES (?,?)",
                        params![agent_id, crate::legacy_remote::now()],
                    )
                    .map_err(sql)?;
            }
            return Ok(json!({"result":result}));
        }
        Err(invalid("UNSUPPORTED_MANAGEMENT_ACTION"))
    }
    fn update_attributes(&self, args: &Value) -> Result<Value> {
        let args = args
            .as_object()
            .ok_or_else(|| invalid("structured attributes required"))?;
        if args
            .keys()
            .any(|k| !["node_id", "agent_id", "name", "tags"].contains(&k.as_str()))
            || !(args.contains_key("name") || args.contains_key("tags"))
        {
            return Err(invalid("only name and tags may be updated"));
        }
        if args
            .get("node_id")
            .map(|v| v.as_str() != Some(&self.node))
            .unwrap_or(false)
        {
            return Err(invalid("Node mismatch"));
        }
        let id = args
            .get("agent_id")
            .and_then(|value| value.as_str())
            .filter(|id| cam_protocol::agent_id(id))
            .ok_or_else(|| invalid("specific agent ID required"))?;
        let mut fields = serde_json::Map::new();
        if let Some(value) = args.get("name") {
            let value = value
                .as_str()
                .filter(|s| {
                    !s.trim().is_empty()
                        && s.chars().count() <= 128
                        && !s
                            .chars()
                            .any(|c| (c as u32) < 32 || (127..=159).contains(&(c as u32)))
                })
                .ok_or_else(|| invalid("name must contain 1-128 printable characters"))?;
            fields.insert("name".into(), json!(value.trim()));
        }
        if let Some(value) = args.get("tags") {
            let values = value.as_array().filter(|a| a.len() <= 32).ok_or_else(|| {
                invalid("use up to 32 tags: letters, digits, dot, colon, underscore or dash (1-64 characters)")
            })?;
            let mut tags = Vec::new();
            for value in values {
                let tag=value.as_str().filter(|s|!s.is_empty() && s.len()<=64 && s.bytes().all(|b|b.is_ascii_alphanumeric()||b"_.:-".contains(&b))).ok_or_else(||invalid("use up to 32 tags: letters, digits, dot, colon, underscore or dash (1-64 characters)"))?;
                if !tags.contains(&tag) {
                    tags.push(tag);
                }
            }
            fields.insert("tags".into(), json!(tags));
        }
        let record = AgentStore::new(self.paths.agents()).transaction(|records| {
            let record = records
                .iter_mut()
                .find(|r| {
                    r.id() == Some(id)
                        && crate::info::same_host(
                            r.text("hostname"),
                            &crate::info::hostname().unwrap_or_default(),
                        )
                })
                .ok_or_else(|| invalid("AGENT_NOT_FOUND on this Node"))?;
            let mut object = cam_json::UnixValue::Object(record.fields().clone());
            let target = if object["task"].is_object() {
                object["task"].as_object_mut().unwrap()
            } else {
                object.as_object_mut().unwrap()
            };
            target.extend(fields.iter().map(|(k, v)| (k.into(), v.clone().into())));
            *record = AgentRecord::new(object)?;
            Ok(record.clone())
        })?;
        Ok(json!({"agent":metadata(&record,&self.node)?}))
    }
}
