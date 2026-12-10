//! Transactional task edits shared by CLI and future native Server dispatch.
use crate::{info, record::AgentRecord, store::AgentStore, Error, Result};
use cam_json::{unix_json as json, UnixText};

#[derive(Default)]
pub struct Update {
    pub name: Option<UnixText>,
    pub auto_confirm: Option<bool>,
    pub tags: Vec<UnixText>,
    pub untag: Vec<UnixText>,
}
pub struct Changed {
    pub id: String,
    pub messages: Vec<UnixText>,
    pub auto_confirm_blocked: bool,
}
pub fn uses_launcher(record: &AgentRecord) -> bool {
    record
        .get("runtime")
        .and_then(|value| value.as_object())
        .map(|runtime| runtime.contains_key(b"launcher".as_slice()))
        .unwrap_or(false)
}
fn message(prefix: &str, value: &UnixText) -> UnixText {
    let mut message = UnixText::from(prefix);
    message.push_text(value);
    message
}
pub fn update(store: &AgentStore, reference: &str, update: &Update) -> Result<Changed> {
    let observed = store
        .get(reference)?
        .ok_or_else(|| Error::InvalidInput("Agent not found".into()))?;
    let hostname = info::hostname()?;
    store.transaction(|records| {
        let record = records
            .iter_mut()
            .find(|record| record.id() == observed.id())
            .ok_or_else(|| Error::InvalidInput("Agent not found".into()))?;
        if !info::same_host(record.text("hostname"), &hostname) {
            return Err(Error::InvalidInput(
                "Update must run on the agent's owning Node".into(),
            ));
        }
        let mut task = record
            .get("task")
            .cloned()
            .filter(|value| value.is_object())
            .unwrap_or_else(|| {
                json!({
                    "name": record.get("name").cloned().unwrap_or(json!("")),
                    "tool": record.get("tool").cloned().unwrap_or(json!("claude")),
                    "prompt": record.get("prompt").cloned().unwrap_or(json!("")),
                    "auto_confirm": record.get("auto_confirm").cloned().unwrap_or(json!(true)),
                    "auto_exit": record.get("auto_exit").cloned().unwrap_or(json!(false))
                })
            });
        let mut result = Changed {
            id: record.id().unwrap().into(),
            messages: Vec::new(),
            auto_confirm_blocked: false,
        };
        if let Some(name) = &update.name {
            task["name"] = json!(name);
            result.messages.push(message("Updated name to: ", name));
        }
        if let Some(enabled) = update.auto_confirm {
            result.auto_confirm_blocked = enabled && uses_launcher(record);
            task["auto_confirm"] = json!(enabled && !result.auto_confirm_blocked);
            result.messages.push(if result.auto_confirm_blocked {
                "auto_confirm remains disabled for tool-launcher agents".into()
            } else {
                format!(
                    "Updated auto_confirm to: {}",
                    if enabled { "True" } else { "False" }
                )
                .into()
            });
        }
        let mut tags = task["tags"].as_array().cloned().unwrap_or_default();
        for tag in &update.tags {
            let value = json!(tag);
            if !tags.contains(&value) {
                tags.push(value);
                result.messages.push(message("Added tag: ", tag));
            }
        }
        for tag in &update.untag {
            if let Some(index) = tags.iter().position(|value| value.as_text() == Some(tag)) {
                tags.remove(index);
                result.messages.push(message("Removed tag: ", tag));
            }
        }
        if result.messages.is_empty() {
            return Err(Error::InvalidInput(
                "Nothing to update. Use --name, --auto-confirm, --tag, or --untag.".into(),
            ));
        }
        task["tags"] = json!(tags);
        record.merge_unix(json!({"task":task}).as_object().unwrap());
        Ok(result)
    })
}
