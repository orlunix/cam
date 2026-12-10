//! Optional Chats embedded in the existing agent-list / terminal layout.
use crate::{
    ipc,
    teams_provider::{self as provider, Answer, Client, Config, Failure},
    theme::Theme,
};
use cam_protocol::id;
use crossterm::event::{Event, KeyCode, KeyEventKind, KeyModifiers, MouseButton, MouseEventKind};
use ratatui::{
    layout::Rect,
    style::{Modifier, Style},
    widgets::{Block, Borders, Clear, Paragraph, Wrap},
    Frame,
};
use serde_json::{json, Value};
use std::{
    collections::HashSet,
    path::PathBuf,
    sync::mpsc,
    time::{Duration, Instant},
};

const CHAT_MAX_WIDTH: u16 = 160;
struct Field {
    label: &'static str,
    value: String,
    secret: bool,
}

#[cfg(test)]
mod preview_tests {
    use super::*;

    #[tokio::test]
    async fn preview_settings_and_journal_are_separate_from_shared_client_runtime() {
        let base = std::env::temp_dir().join(format!("cam-teams-preview-{}", id()));
        let runtime = base.join("runtime");
        let preview = base.join("preview");
        cam_server::config::private_dir(&runtime, false).unwrap();
        cam_server::config::private_dir(&preview, false).unwrap();
        Config {
            enabled: false,
            argv: vec!["official-provider".into()],
        }
        .save(&runtime.join("teams-provider.json"))
        .unwrap();
        Config {
            enabled: false,
            argv: vec!["preview-provider".into()],
        }
        .save(&preview.join("teams-provider.json"))
        .unwrap();
        let original = json!({"kind":"ov", "key":"official-key"});
        crate::config::save_json(&runtime.join("teams-last-operation.json"), &original).unwrap();
        let config_before = std::fs::read(runtime.join("teams-provider.json")).unwrap();
        let journal_before = std::fs::read(runtime.join("teams-last-operation.json")).unwrap();
        {
            let handle = tokio::runtime::Handle::current();
            let ordinary = Model::new(&runtime, handle.clone());
            let mut model = Model::with_settings_dir(&runtime, &preview, handle.clone());
            assert_eq!(ordinary.config.argv, vec!["official-provider"]);
            assert_eq!(ordinary.last_write, original);
            assert_eq!(model.config.argv, vec!["preview-provider"]);
            assert_eq!(model.socket, runtime.join("client.sock"));
            assert_eq!(model.path, preview.join("teams-provider.json"));
            assert!(model.last_write.is_null());
            model.journal("ov", "preview-key").unwrap();
            let reopened = Model::with_settings_dir(&runtime, &preview, handle);
            assert_eq!(
                reopened.last_write,
                json!({"kind":"ov", "key":"preview-key"})
            );
        }
        assert_eq!(
            std::fs::read(runtime.join("teams-provider.json")).unwrap(),
            config_before
        );
        assert_eq!(
            std::fs::read(runtime.join("teams-last-operation.json")).unwrap(),
            journal_before
        );
        std::fs::remove_dir_all(base).unwrap();
    }
}
impl Field {
    fn text(label: &'static str, value: impl Into<String>) -> Self {
        Self {
            label,
            value: value.into(),
            secret: false,
        }
    }
    fn secret(label: &'static str) -> Self { Self { label, value:String::new(), secret:true } }
    fn shown(&self) -> String {
        if self.secret { "*".repeat(self.value.chars().count().min(16)) } else { self.value.clone() }
    }
}

struct Form {
    identity: String,
    kind: String,
    title: String,
    fields: Vec<Field>,
    focus: usize,
}
type Reply = (u64, String, Answer);
const MAX_ROWS: usize = 2000;
#[derive(Clone)]
struct ListRow {
    label: String,
    preview: String,
    badge: String,
    when: String,
    action: String,
    selected: bool,
    muted: bool,
}

#[derive(Debug, PartialEq, Eq)]
struct Mention {
    token: String,
    display: String,
    agent: bool,
}

pub struct Model {
    palette: crate::theme::Palette,
    pub visible: bool,
    client: Client,
    config: Config,
    form_parent: Option<Form>,
    ov_pending: String,
    ov_notice: String,
    path: PathBuf,
    socket: PathBuf,
    handle: tokio::runtime::Handle,
    tx: mpsc::Sender<Reply>,
    rx: mpsc::Receiver<Reply>,
    epoch: u64,
    pending: HashSet<String>,
    identity: Value,
    items: Vec<Value>,
    list_tag: String,
    list_cursor: Value,
    staging: Vec<Value>,
    selected: Value,
    metadata: Value,
    detail: Value,
    detail_tag: String,
    message: usize,
    scroll: usize,
    max_scroll: usize,
    follow_bottom: bool,
    query: String,
    filter: &'static str,
    filter_focus: bool,
    list_offset: usize,
    folded: HashSet<String>,
    offline_open: HashSet<String>,
    compose: String,
    reply_to: Value,
    compose_focus: bool,
    mention_selection: usize,
    mention_dismissed: bool,
    status: String,
    write_status: String,
    phase: String,
    revision: u64,
    changed_at: Instant,
    needs_refresh: bool,
    detail_refresh: bool,
    form: Option<Form>,
    hits: Vec<(Rect, String)>,
    timeline: Rect,
    sidebar: Rect,
    last_write: Value,
    write_blocked: bool,
    shown: HashSet<String>,
    ack: Vec<String>,
    target: Value,
    binding: Value,
    cam_agents: Vec<Value>,
    binding_tag: String,
    terminal_target: Option<Value>,
    mutation_from: Value,
    open_after_write: Value,
}
impl Model {
    pub fn new(runtime: &std::path::Path, handle: tokio::runtime::Handle) -> Self {
        Self::with_settings_dir(runtime, runtime, handle)
    }
    pub fn with_settings_dir(
        runtime: &std::path::Path,
        settings_dir: &std::path::Path,
        handle: tokio::runtime::Handle,
    ) -> Self {
        let path = settings_dir.join("teams-provider.json");
        let loaded = Config::load(&path);
        let status = loaded
            .as_ref()
            .err()
            .map(|e| e.message.clone())
            .unwrap_or_default();
        let config = loaded.unwrap_or_default();
        let client = Client::new(&handle, config.clone());
        let (tx, rx) = mpsc::channel();
        let last_write =
            cam_server::config::private_read(&settings_dir.join("teams-last-operation.json"))
                .ok()
                .filter(|b| b.len() <= 16384)
                .and_then(|b| serde_json::from_slice::<Value>(&b).ok())
                .unwrap_or(Value::Null);
        let write_blocked = last_write["kind"] == "ov";
        Self {
            visible: false,
            palette: Theme::Dark.palette(),
            client,
            config,
            form_parent: None,
            ov_pending: String::new(),
            ov_notice: String::new(),
            path,
            socket: runtime.join("client.sock"),
            handle,
            tx,
            rx,
            epoch: 0,
            pending: HashSet::new(),
            identity: Value::Null,
            items: vec![],
            list_tag: String::new(),
            list_cursor: Value::Null,
            staging: vec![],
            selected: Value::Null,
            metadata: Value::Null,
            detail: Value::Null,
            detail_tag: String::new(),
            message: 0,
            scroll: 0,
            max_scroll: 0,
            follow_bottom: true,
            query: String::new(),
            filter: "All",
            filter_focus: false,
            list_offset: 0,
            folded: HashSet::new(),
            offline_open: HashSet::new(),
            compose: String::new(),
            reply_to: Value::Null,
            compose_focus: false,
            mention_selection: 0,
            mention_dismissed: false,
            status,
            write_status: String::new(),
            phase: String::new(),
            revision: 0,
            changed_at: Instant::now(),
            needs_refresh: true,
            detail_refresh: false,
            form: None,
            hits: vec![],
            timeline: Rect::default(),
            sidebar: Rect::default(),
            last_write,
            write_blocked,
            shown: HashSet::new(),
            ack: vec![],
            target: Value::Null,
            binding: Value::Null,
            cam_agents: vec![],
            binding_tag: String::new(),
            terminal_target: None,
            mutation_from: Value::Null,
            open_after_write: Value::Null,
        }
    }
    pub fn available(&self) -> bool {
        self.config.enabled
    }
    pub fn form_open(&self) -> bool {
        self.form.is_some()
    }
    pub fn take_terminal_target(&mut self) -> Option<Value> {
        self.terminal_target.take()
    }
    pub fn set_cam_agents(&mut self, agents: Vec<Value>) {
        self.cam_agents = agents;
    }
    pub fn open(&mut self, _agent: Option<Value>) {
        if self.available() {
            self.visible = true;
            self.needs_refresh = true;
        }
    }
    pub fn configure(&mut self) {
        self.form_parent = None;
        self.form(
            "ov.settings", "OV-mem server",
            vec![Field::text("Server URL", crate::ov_settings::server_override(&self.config)),
                Field::secret("API key (blank keeps existing)")],
        );
        let tag = format!("ov.load:{}", self.form.as_ref().unwrap().identity);
        self.ov_pending = tag.clone(); self.ov_notice = "Loading private OV settings…".into();
        let (config, tx) = (self.config.clone(), self.tx.clone());
        self.handle.spawn_blocking(move || {
            let answer = crate::ov_settings::inspect(&config).map_err(|e| Failure {
                code:"invalid_config".into(), message:e.to_string(), outcome:"not_started".into() });
            let _ = tx.send((0, tag, answer));
        });
    }
    fn close_form(&mut self) {
        self.form = self.form_parent.take();
    }
    fn ov_action(&mut self, save: bool) {
        if !self.ov_pending.is_empty() { return; }
        let Some(form) = self.form.as_ref().filter(|f| f.kind == "ov.settings") else { return; };
        let (server, key) = (form.fields[0].value.trim().to_string(), form.fields[1].value.trim().to_string());
        if let Err(e) = crate::ov_settings::api_url(&server) { self.ov_notice = e.to_string(); return; }
        let tag = format!("ov.{}:{}", if save {"save"} else {"check"}, form.identity);
        self.ov_pending = tag.clone(); self.ov_notice = if save {"Saving private OV settings…"} else {"Testing connection…"}.into();
        let (config, path, tx) = (self.config.clone(), self.path.clone(), self.tx.clone());
        self.handle.spawn(async move {
            let answer = if save {
                tokio::task::spawn_blocking(move || -> cam_protocol::Result<Value> {
                    let config = crate::ov_settings::save(&config, &server, &key)?;
                    config.save(&path).map_err(|_| cam_protocol::error("OV key saved; provider settings could not be saved"))?;
                    Ok(serde_json::to_value(config)?)
                }).await.map_err(|_| cam_protocol::error("OV settings task failed")).and_then(|v|v)
            } else { crate::ov_settings::check(config, server, key).await };
            let answer = answer.map_err(|e| Failure { code:"ov_settings".into(),message:e.to_string(),outcome:"not_started".into() });
            let _ = tx.send((0, tag, answer));
        });
    }
    fn request(&mut self, kind: &str, method: &str, params: Value) {
        if self.pending.len() >= 4 || !self.pending.insert(kind.into()) {
            return;
        }
        let (client, tx, epoch, kind, method) = (
            self.client.clone(),
            self.tx.clone(),
            self.epoch,
            kind.to_string(),
            method.to_string(),
        );
        self.handle.spawn(async move {
            let answer = client.request(&method, params).await;
            let _ = tx.send((epoch, kind, answer));
        });
    }
    fn refresh(&mut self) {
        if !self.list_tag.is_empty() && self.pending.contains(&self.list_tag) {
            return;
        }
        self.list_tag = format!("list:{}", id());
        self.list_cursor = Value::Null;
        self.staging.clear();
        self.request(
            &self.list_tag.clone(),
            "conversations.list",
            json!({"limit":50}),
        );
    }
    fn selected_id(&self) -> Value {
        self.selected["conversation"]["conversation_id"].clone()
    }
    fn own_agent(&self, aid: &Value) -> Option<&Value> {
        self.identity["agents"]
            .as_array()?
            .iter()
            .find(|a| a["agent_id"] == *aid)
    }
    fn viewpoint(&self) -> String {
        let under = &self.selected["under"];
        if under["agent_id"].is_null() {
            return self.identity["principal"].as_str().unwrap_or("").into();
        }
        if let Some(a) = self.own_agent(&under["agent_id"]) {
            return principal(a);
        }
        let aid = under["agent_id"].as_str().unwrap_or("");
        let name = under["agent_name"].as_str().unwrap_or("");
        let candidates: Vec<_> = self.metadata["members"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|m| m["principal"].as_str())
            .filter(|p| {
                p.starts_with("ag:")
                    && (p.rsplit('/').next() == Some(aid)
                        || (!name.is_empty() && p.rsplit('/').next() == Some(name)))
            })
            .collect();
        if candidates.len() == 1 {
            candidates[0].into()
        } else {
            String::new()
        }
    }
    fn read_only(&self) -> bool {
        if self.selected_id().is_null() || self.metadata.is_null() {
            return true;
        }
        self.selected["conversation"]["kind"] == "direct"
            && !self.metadata["members"]
                .as_array()
                .into_iter()
                .flatten()
                .any(|m| m["principal"] == self.identity["principal"])
    }
    fn view_params(&self, mut p: Value) -> Value {
        if self
            .own_agent(&self.selected["under"]["agent_id"])
            .is_some()
        {
            p["as_agent"] = self.selected["under"]["agent_id"].clone();
        }
        p
    }
    fn select(&mut self, row: Value) {
        let changed = row["conversation"]["conversation_id"] != self.selected_id()
            || row["under"]["agent_id"] != self.selected["under"]["agent_id"];
        if !changed {
            return;
        }
        self.selected = row;
        self.metadata = Value::Null;
        self.detail = Value::Null;
        self.detail_tag = format!("detail:{}", id());
        self.compose.clear();
        self.mention_edited();
        self.reply_to = Value::Null;
        self.shown.clear();
        self.ack.clear();
        self.message = 0;
        self.scroll = 0;
        self.follow_bottom = true;
        self.target = Value::Null;
        self.binding = Value::Null;
        self.binding_tag.clear();
        self.status.clear();
        self.load_detail();
    }
    fn load_detail(&mut self) {
        if self.selected_id().is_null() {
            return;
        }
        if self.pending.len() > 2 {
            self.detail_refresh = true;
            return;
        }
        self.detail_tag = format!("detail:{}", id());
        self.request(
            &format!("meta:{}", self.detail_tag),
            "conversations.get",
            json!({"conversation_id":self.selected_id()}),
        );
        self.request(
            &self.detail_tag.clone(),
            "messages.list",
            self.view_params(json!({"conversation_id":self.selected_id(),"limit":50})),
        );
    }
    fn target_message(&self) -> Option<&Value> {
        self.detail["items"].as_array()?.get(self.message)
    }
    fn lookup_binding(&mut self) {
        if self.selected["conversation"]["kind"] != "direct"
            || !self.binding_tag.is_empty()
            || self.cam_agents.is_empty()
            || self.pending.len() >= 4
        {
            return;
        }
        let me = self.identity["principal"].as_str().unwrap_or("");
        let peers: Vec<String> = self.metadata["members"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|m| m["principal"].as_str())
            .filter(|p| p.starts_with("ag:") && *p != me)
            .map(str::to_string)
            .collect();
        if peers.len() != 1 {
            return;
        }
        let peer = peers[0].clone();
        let candidates = self.cam_agents.clone();
        let (client, tx, epoch) = (self.client.clone(), self.tx.clone(), self.epoch);
        let tag = format!("binding:{}", self.detail_tag);
        self.binding_tag = tag.clone();
        self.pending.insert(tag.clone());
        self.handle.spawn(async move {
            let lookup = async {
                for a in candidates.into_iter().take(128) {
                    let target = json!({"node_id":a["node_id"],"agent_id":a["id"]});
                    if let Ok(v) = client
                        .request("bindings.resolve", json!({"target":target}))
                        .await
                    {
                        let ov = &v["ov_agent"];
                        if v["bound"] == true
                            && v["target"] == target
                            && (principal(ov) == peer || agent_id_principal(ov) == peer)
                        {
                            return v;
                        }
                    }
                }
                Value::Null
            };
            let answer = tokio::time::timeout(Duration::from_secs(10), lookup)
                .await
                .unwrap_or(Value::Null);
            let _ = tx.send((epoch, tag, Ok(answer)));
        });
    }
    pub fn tick(&mut self) {
        while let Ok((epoch, kind, answer)) = self.rx.try_recv() {
            if kind.starts_with("ov.") {
                if kind != self.ov_pending { continue; }
                self.ov_pending.clear();
                match answer {
                    Err(e) => self.ov_notice = e.message,
                    Ok(v) if kind.starts_with("ov.load:") => {
                        if let Some(f) = self.form.as_mut().filter(|f| kind == format!("ov.load:{}",f.identity)) {
                            if f.fields[0].value.is_empty() { f.fields[0].value = v["server"].as_str().unwrap_or(crate::ov_settings::DEFAULT_SERVER).into(); }
                            self.ov_notice = format!("Key: {} · Account: {}", if v["key_present"]==true {"configured (hidden)"} else {"missing"}, self.identity["user"].as_str().unwrap_or("not connected"));
                        }
                    }
                    Ok(v) if kind.starts_with("ov.save:") => {
                        if let Ok(config) = serde_json::from_value::<Config>(v) {
                            self.config = config;
                            if let Err(e) = self.client.configure(self.config.clone()) { self.ov_notice = e.message; }
                            else {
                                self.ov_notice = "Saved · Key configured (hidden); test connection to verify account".into();
                                if let Some(f) = self.form.as_mut().filter(|f| kind == format!("ov.save:{}", f.identity)) { f.fields[1].value.clear(); }
                                self.reset();
                            }
                        }
                    }
                    Ok(v) => self.ov_notice = format!("Connected · Account: {} · Key accepted", v["account"].as_str().unwrap_or("unknown")),
                }
                continue;
            }
            if epoch != self.epoch {
                continue;
            }
            self.pending.remove(&kind);
            match answer {
                Err(e) => {
                    self.status = format!(
                        "{} · {}{}",
                        e.code,
                        e.message,
                        if e.outcome == "unknown" {
                            " · Outcome unknown; do not repeat. Check write."
                        } else {
                            ""
                        }
                    );
                    if kind == "mutation" {
                        self.write_status = self.status.clone();
                        self.write_blocked = e.outcome == "unknown";
                    }
                    if kind == "delivery" {
                        self.write_status = self.status.clone();
                    }
                }
                Ok(v) => match kind.as_str() {
                    "identity" => {
                        self.identity = v;
                        self.needs_refresh = true;
                        if self.client.status().capabilities.contains("updates.read") {
                            let c = self.client.status().cursor;
                            self.request(
                                "updates",
                                if c.is_some() {
                                    "updates.resume"
                                } else {
                                    "updates.subscribe"
                                },
                                c.map(|c| json!({"cursor":c})).unwrap_or(json!({})),
                            );
                        }
                        if self.write_blocked {
                            self.check_write();
                        }
                    }
                    _ if !self.list_tag.is_empty() && kind == self.list_tag => {
                        let page = v["items"]
                            .as_array()
                            .map(|a| a.iter().take(50).cloned().collect::<Vec<_>>())
                            .unwrap_or_default();
                        self.staging.extend(page);
                        let next = v["next_cursor"].clone();
                        if !next.is_null()
                            && next != self.list_cursor
                            && self.staging.len() < MAX_ROWS
                        {
                            self.list_cursor = next;
                            self.items = self.staging.clone();
                            self.request(
                                &self.list_tag.clone(),
                                "conversations.list",
                                json!({"limit":50,"cursor":self.list_cursor}),
                            );
                        } else {
                            self.items = std::mem::take(&mut self.staging);
                            self.list_tag.clear();
                            self.status = if next.is_null() {
                                "OV chats loaded".into()
                            } else {
                                "Chat list limited to 2000 rows".into()
                            };
                            if !self.open_after_write.is_null() {
                                let row = self
                                    .items
                                    .iter()
                                    .find(|r| {
                                        r["conversation"]["conversation_id"]
                                            == self.open_after_write
                                    })
                                    .cloned();
                                self.open_after_write = Value::Null;
                                if let Some(r) = row {
                                    if r["conversation"]["conversation_id"] != self.selected_id() {
                                        self.select(r);
                                    }
                                }
                            }
                        }
                    }
                    _ if kind == format!("meta:{}", self.detail_tag) => {
                        self.metadata = v;
                        self.lookup_binding();
                    }
                    _ if kind == format!("older:{}", self.detail_tag) => {
                        let previous = self.detail["items"].as_array().cloned().unwrap_or_default();
                        let mut all = v["items"].as_array().cloned().unwrap_or_default();
                        all.extend(previous);
                        all.sort_by(|a, b| a["ts"].as_str().cmp(&b["ts"].as_str()));
                        all.dedup_by(|a, b| a["message_id"] == b["message_id"]);
                        self.detail = json!({"items":all,"next_cursor":v["next_cursor"]});
                        self.scroll = 0;
                        self.follow_bottom = false;
                    }
                    _ if kind == self.detail_tag => {
                        let previous = self.target_message().map(|m| m["message_id"].clone());
                        self.detail = merge_history(&self.detail, v);
                        let present: HashSet<String> = self.detail["items"]
                            .as_array()
                            .into_iter()
                            .flatten()
                            .filter_map(|m| m["message_id"].as_str().map(str::to_string))
                            .collect();
                        self.shown.retain(|mid| present.contains(mid));
                        if let Some(a) = self.detail["items"].as_array_mut() {
                            a.sort_by(|a, b| a["ts"].as_str().cmp(&b["ts"].as_str()));
                        }
                        self.message = self.detail["items"]
                            .as_array()
                            .map(|a| {
                                previous
                                    .and_then(|p| a.iter().position(|m| m["message_id"] == p))
                                    .unwrap_or(a.len().saturating_sub(1))
                            })
                            .unwrap_or(0);
                    }
                    _ if kind == self.binding_tag => {
                        if v["bound"] == true {
                            self.target = v["target"].clone();
                            self.binding = v;
                        }
                    }
                    "mutation" => {
                        self.write_blocked = false;
                        if self.selected_id() == self.mutation_from {
                            self.compose.clear();
                            self.reply_to = Value::Null;
                            self.follow_bottom = true;
                            if v["message"]["conversation_id"].is_string() {
                                self.open_after_write = v["message"]["conversation_id"].clone();
                            }
                        }
                        self.write_status = "Saved in OV".into();
                        self.status.clear();
                        self.needs_refresh = true;
                        self.detail_refresh = true;
                    }
                    "delivery" => {
                        if let Some(key) = v["operation_key"].as_str() {
                            let _ = self.journal("cam", key);
                        }
                        self.write_status = v["notice"]
                            .as_str()
                            .unwrap_or("CAM delivery outcome unknown")
                            .into();
                    }
                    "check" => {
                        let op = v.get("operation").unwrap_or(&v);
                        self.status =
                            format!("Last write: {}", op["state"].as_str().unwrap_or("unknown"));
                        let operation = v.get("operation").unwrap_or(&v);
                        if operation["state"] == "done" || operation["state"] == "failed" {
                            self.write_blocked = false;
                        }
                    }
                    "clipboard" => self.status = v.as_str().unwrap_or("Copied").into(),
                    _ if kind.starts_with("paste:") => {
                        if kind == format!("paste:{}", self.detail_tag) {
                            self.compose.push_str(v.as_str().unwrap_or(""));
                            self.mention_edited();
                        } else if self
                            .form
                            .as_ref()
                            .map(|f| format!("paste:{}:{}", f.identity, f.focus) == kind)
                            .unwrap_or(false)
                        {
                            self.event(Event::Paste(v.as_str().unwrap_or("").into()));
                        }
                    }
                    _ => {}
                },
            }
        }
        let state = self.client.status();
        if state.state != self.phase {
            if state.state == "ready" {
                self.identity = Value::Null;
                self.request("identity", "identity.get", json!({}));
                self.needs_refresh = true;
                self.detail_refresh = true;
            }
            self.phase = state.state.clone();
        }
        if state.state == "unauthenticated" {
            self.items.clear();
            self.detail = Value::Null;
            self.metadata = Value::Null;
            self.identity = Value::Null;
        }
        if state.revision != self.revision {
            self.revision = state.revision;
            self.needs_refresh = true;
            self.detail_refresh = true;
        }
        if !self.visible || self.phase != "ready" || self.identity.is_null() {
            return;
        }
        if !self.ack.is_empty()
            && !self.pending.contains("ack")
            && self.pending.len() < 4
            && self.client.status().capabilities.contains("chats.mark")
        {
            let ids = std::mem::take(&mut self.ack);
            self.request(
                "ack",
                "messages.mark_read",
                // Viewing an agent's conversation is not the agent consuming
                // its inbox. Acknowledge only the logged-in person's receipt;
                // otherwise opening the chat can suppress autonomous delivery.
                json!({"message_ids":ids}),
            );
        }
        if self.pending.is_empty() {
            if self.detail_refresh {
                self.detail_refresh = false;
                self.load_detail();
            }
            if self.needs_refresh || self.changed_at.elapsed() > Duration::from_secs(30) {
                self.needs_refresh = false;
                self.changed_at = Instant::now();
                self.refresh();
            }
        }
        if self.binding_tag.is_empty() && !self.metadata.is_null() {
            self.lookup_binding();
        }
    }
    fn journal(&mut self, kind: &str, key: &str) -> std::result::Result<(), Failure> {
        let entry = json!({"kind":kind,"key":key});
        crate::config::save_json(
            &self.path.with_file_name("teams-last-operation.json"),
            &entry,
        )
        .map_err(|_| Failure {
            code: "invalid_config".into(),
            message: "Cannot record OV operation key; nothing sent".into(),
            outcome: "not_started".into(),
        })?;
        self.last_write = entry;
        Ok(())
    }
    fn clipboard(&mut self, kind: String, text: Option<String>) {
        if self.pending.len() >= 4 || !self.pending.insert(kind.clone()) {
            return;
        }
        let (tx, epoch) = (self.tx.clone(), self.epoch);
        self.handle.spawn_blocking(move || {
            let a = if let Some(t) = text {
                crate::terminal::copy(&t)
            } else {
                crate::terminal::read_clipboard()
            };
            let _ = tx.send((
                epoch,
                kind,
                a.map(Value::String).map_err(|e| Failure {
                    code: "clipboard".into(),
                    message: e.to_string(),
                    outcome: "not_started".into(),
                }),
            ));
        });
    }
    fn form(&mut self, kind: &str, title: &str, fields: Vec<Field>) {
        self.form = Some(Form {
            identity: id(),
            kind: kind.into(),
            title: title.into(),
            fields,
            focus: 0,
        });
    }
    fn mutate(&mut self, method: &str, mut params: Value) -> bool {
        if self.write_blocked || self.pending.contains("mutation") {
            self.status = "A write is pending or unknown; Check write before sending again".into();
            return false;
        }
        if !self.client.status().capabilities.contains("chats.write") || self.pending.len() >= 4 {
            self.status = "Chat write unavailable or busy".into();
            return false;
        }
        let key = id();
        if let Err(e) = self.journal("ov", &key) {
            self.status = e.message;
            return false;
        }
        params["operation_key"] = json!(key);
        self.write_blocked = true;
        self.mutation_from = self.selected_id();
        self.request("mutation", method, params);
        true
    }
    fn send_compose(&mut self) {
        if self.read_only() {
            self.status = "Read only: you are not a member of this direct conversation".into();
            return;
        }
        if self.compose.trim().is_empty() {
            return;
        }
        let (method, p) = if self.reply_to.is_null() {
            (
                "messages.send",
                json!({"conversation_id":self.selected_id(),"text":self.compose}),
            )
        } else {
            (
                "messages.reply",
                json!({"message_id":self.reply_to["message_id"],"text":self.compose}),
            )
        };
        self.mutate(method, p);
    }

    fn mention_edited(&mut self) {
        self.mention_selection = 0;
        self.mention_dismissed = false;
    }
    fn mentions(&self) -> Vec<Mention> {
        if !self.compose_focus || self.form.is_some() || self.read_only() || self.mention_dismissed {
            return vec![];
        }
        let query = match mention_fragment(&self.compose) {
            Some((_, query)) => query.to_ascii_lowercase(),
            None => return vec![],
        };
        let mut found = vec![];
        let mut seen = HashSet::new();
        // Use the provider's canonical principals. Display names alone cannot
        // identify a person or agent, and CAM agent IDs are not OV mentions.
        for member in self.metadata["members"].as_array().into_iter().flatten() {
            let p = member["principal"].as_str().unwrap_or("");
            let (agent, token) = if let Some(token) = p.strip_prefix("ag:") {
                (true, token)
            } else if let Some(token) = p.strip_prefix("u:") {
                (false, token)
            } else {
                continue;
            };
            if !valid_mention(token) || agent != token.contains('/') || !seen.insert(token.to_string()) {
                continue;
            }
            let display = member["display"].as_str().unwrap_or(token);
            if token.to_ascii_lowercase().contains(&query) || display.to_lowercase().contains(&query) {
                found.push(Mention { token: token.into(), display: display.into(), agent });
            }
        }
        found.sort_by(|a, b| a.agent.cmp(&b.agent).then_with(|| a.token.cmp(&b.token)));
        found
    }
    fn complete_mention(&mut self, index: usize) {
        let candidates = self.mentions();
        if let (Some(candidate), Some((start, _))) = (candidates.get(index), mention_fragment(&self.compose)) {
            let replacement = format!("@{} ", candidate.token);
            if start + replacement.len() <= 8192 {
                self.compose.truncate(start);
                self.compose.push_str(&replacement);
                self.mention_edited();
                self.compose_focus = true;
            }
        }
    }
    fn submit(&mut self) {
        let Some(f)=self.form.take() else{return;};
        if f.kind == "ov.settings" { self.form = Some(f); self.ov_action(true); return; }
        if f.kind == "config" {
            let result = serde_json::from_str::<Vec<String>>(&f.fields[0].value)
                .map_err(|_| "Use an argv JSON array".into())
                .and_then(|argv| {
                    let mut c = self.config.clone(); c.enabled = true; c.argv = argv;
                    c.save(&self.path).map_err(|e| e.message)?;
                    self.client.configure(c.clone()).map_err(|e| e.message)?;
                    self.config = c;
                    Ok(())
                });
            match result {
                Ok(()) => {
                    self.reset();
                    self.form = self.form_parent.take();
                }
                Err(e) => {
                    self.status = e;
                    self.form = Some(f);
                }
            }
            return;
        }
        if f.kind == "chat" {
            if f.fields[0].value.trim().is_empty() || f.fields[1].value.trim().is_empty() {
                self.status = "Recipient and message are required".into();
                self.form = Some(f);
                return;
            }
            if !self.mutate(
                "messages.send",
                json!({"to":f.fields[0].value,"text":f.fields[1].value}),
            ) {
                self.form = Some(f);
            }
        } else if f.kind == "delivery" {
            self.deliver(&f.fields[0].value);
        }
    }
    fn deliver(&mut self, mid: &str) {
        if !self.target.is_object() || self.pending.contains("delivery") || self.pending.len() >= 4
        {
            self.status =
                "Select a direct conversation with an exactly bound CAM agent first".into();
            return;
        }
        if !self
            .client
            .status()
            .capabilities
            .contains("deliveries.coordinate")
        {
            self.status = "OV delivery coordinator is unavailable".into();
            return;
        }
        let operation = id();
        if let Err(err) = self.journal("cam", &operation) {
            self.status = err.message;
            return;
        }
        self.pending.insert("delivery".into());
        let (client, tx, epoch, socket, target, mid) = (
            self.client.clone(),
            self.tx.clone(),
            self.epoch,
            self.socket.clone(),
            self.target.clone(),
            mid.to_string(),
        );
        let generation = client.generation();
        self.handle.spawn(async move {
            let result=async {
                let intent=client.request("deliveries.intent",json!({"ov_mid":mid,"target":target,"cam_operation_id":operation})).await?;
                if intent["allow_submit"]!=true || intent["created"]!=true {return Ok(json!({"notice":"Existing delivery retained; no new CAM send","operation_key":intent["delivery"]["cam_operation_id"]}));}
                if intent["delivery"]["target"]!=target || intent["delivery"]["cam_operation_id"]!=operation || !client.active(generation) {
                    return Ok(json!({"notice":"Delivery target changed or OV disabled; no CAM send"}));
                }
                let prompt=intent["prompt_text"].as_str().filter(|s|!s.is_empty()&&s.len()<=8192)
                    .ok_or_else(||Failure {code:"invalid_response".into(),message:"Invalid OV delivery prompt; nothing sent".into(),outcome:"not_started".into()})?;
                let response=ipc::request_id(&socket,"agent.operation",json!({"node_id":target["node_id"],"agent_id":target["agent_id"],"operation":"agent.send","options":{"text":provider::display_text(prompt,8192)}}),&operation).await;
                let outcome=if response.as_ref().map(|r|r["payload"]["exit_code"]==0).unwrap_or(false){"accepted"}else{"unknown"};
                let mut recorded=false;
                if client.active(generation) {
                    recorded=client.request("deliveries.result",json!({"delivery_id":intent["delivery"]["delivery_id"],"outcome":outcome})).await.is_ok();
                }
                Ok(json!({"notice":format!("CAM operation {outcome}{}; this is not a read/reply receipt",if recorded{""}else{"; OV result sync pending"})}))
            }.await;
            let _=tx.send((epoch,"delivery".into(),result));
        });
    }
    fn reset(&mut self) {
        self.epoch = self.epoch.wrapping_add(1);
        self.pending.clear();
        self.items.clear();
        self.staging.clear();
        self.list_tag.clear();
        self.detail = Value::Null;
        self.metadata = Value::Null;
        self.identity = Value::Null;
        self.phase.clear();
        self.needs_refresh = true;
        self.detail_refresh = true;
        self.binding_tag.clear();
        self.binding = Value::Null;
        self.target = Value::Null;
    }
    fn check_write(&mut self) {
        if let Some(key) = self.last_write["key"].as_str().map(str::to_string) {
            let method = if self.last_write["kind"] == "cam" {
                "deliveries.get"
            } else {
                "operations.get"
            };
            let p = if self.last_write["kind"] == "cam" {
                json!({"cam_operation_id":key})
            } else {
                json!({"operation_key":key})
            };
            self.request("check", method, p);
        }
    }
    fn action(&mut self, action: &str) {
        match action {
            "config" => self.configure(),
            "retry" => {
                if let Err(e) = self.client.configure(self.config.clone()) {
                    self.status = e.message;
                } else {
                    self.reset();
                }
            }
            "disable" => {
                self.config.enabled = false;
                if let Err(e) = self.config.save(&self.path) {
                    self.status = e.message;
                    return;
                }
                let _ = self.client.configure(self.config.clone());
                self.visible = false;
                self.reset();
            }
            "refresh" => {
                self.needs_refresh = true;
                self.detail_refresh = true;
                self.status.clear();
            }
            "close" => self.close_form(),
            "ov.check" => self.ov_action(false),
            "ov.advanced" => {
                if !self.ov_pending.is_empty() { return; }
                self.form_parent = self.form.take();
                let argv = if self.config.argv.is_empty() {crate::ov_settings::default_argv()} else {self.config.argv.clone()};
                self.form("config", "Advanced provider", vec![Field::text("Provider argv (JSON)", serde_json::to_string(&argv).unwrap_or_default())]);
            }
            "save" => self.submit(),
            "check" => self.check_write(),
            "filter" => {
                self.filter_focus = true;
                self.compose_focus = false;
            }
            "filter.cycle" => {
                self.filter = match self.filter {
                    "All" => "Unread",
                    "Unread" => "Notifications",
                    _ => "All",
                };
                self.list_offset = 0;
            }
            "filter.clear" => {
                self.query.clear();
                self.filter = "All";
                self.list_offset = 0;
            }
            "new" => self.form(
                "chat",
                "New direct message",
                vec![
                    Field::text("To (person or owner/agent)", ""),
                    Field::text("Message", ""),
                ],
            ),
            "compose" => {
                self.filter_focus = false;
                self.compose_focus = true;
            }
            "send" => self.send_compose(),
            "reply.cancel" => self.reply_to = Value::Null,
            "latest" => {
                self.follow_bottom = true;
                self.scroll = self.max_scroll;
            }
            "copy" => {
                if let Some(m) = self.target_message() {
                    self.clipboard(
                        "clipboard".into(),
                        Some(provider::display_text(
                            m["body"].as_str().unwrap_or(""),
                            131072,
                        )),
                    );
                }
            }
            "terminal" if self.target.is_object() => {
                self.terminal_target = Some(self.target.clone());
                self.visible = false;
            }
            "deliver" if self.target.is_object() => {
                if let Some(m) = self.target_message() {
                    self.form(
                        "delivery",
                        "Send to agent · explicit confirmation",
                        vec![Field::text(
                            "OV message ID",
                            m["message_id"].as_str().unwrap_or(""),
                        )],
                    );
                }
            }
            "older" => {
                if !self.detail["next_cursor"].is_null() {
                    let tag = format!("older:{}", self.detail_tag);
                    self.request(&tag,"messages.list",self.view_params(json!({"conversation_id":self.selected_id(),"limit":50,"before":self.detail["next_cursor"]})));
                }
            }
            _ => {
                if let Some(i) = action.strip_prefix("mention:").and_then(|s| s.parse::<usize>().ok()) {
                    self.complete_mention(i);
                    return;
                }
                if let Some(s) = action.strip_prefix("filter:") {
                    self.filter = match s {
                        "Unread" => "Unread",
                        "Notifications" => "Notifications",
                        _ => "All",
                    };
                    self.list_offset = 0;
                }
                if let Some(key) = action.strip_prefix("fold:") {
                    if !self.folded.remove(key) {
                        self.folded.insert(key.into());
                    }
                }
                if let Some(g) = action.strip_prefix("offline:") {
                    if !self.offline_open.remove(g) {
                        self.offline_open.insert(g.into());
                    }
                }
                if let Some(i) = action
                    .strip_prefix("item:")
                    .and_then(|s| s.parse::<usize>().ok())
                {
                    if let Some(r) = self.items.get(i).cloned() {
                        self.select(r);
                    }
                }
                if let Some(i) = action
                    .strip_prefix("dm:")
                    .and_then(|s| s.parse::<usize>().ok())
                {
                    if let Some(r) = self.items.get(i) {
                        let to = r["under"]["agent_id"].as_str().unwrap_or("").to_string();
                        self.form(
                            "chat",
                            "Direct message to agent",
                            vec![
                                Field::text("To (person or owner/agent)", to),
                                Field::text("Message", ""),
                            ],
                        );
                    }
                }
                if let Some(i) = action
                    .strip_prefix("reply:")
                    .and_then(|s| s.parse::<usize>().ok())
                {
                    if !self.read_only() {
                        if let Some(m) = self.detail["items"].as_array().and_then(|a| a.get(i)) {
                            self.reply_to = m.clone();
                            self.message = i;
                            self.compose_focus = true;
                        }
                    }
                }
                if let Some(i) = action
                    .strip_prefix("done:")
                    .and_then(|s| s.parse::<usize>().ok())
                {
                    if self.client.status().capabilities.contains("chats.mark") {
                        if let Some(m) = self.detail["items"].as_array().and_then(|a| a.get(i)) {
                            let mid = m["message_id"].clone();
                            self.request(
                                "done",
                                "messages.mark_done",
                                self.view_params(json!({"message_ids":[mid]})),
                            );
                            self.detail_refresh = true;
                            self.needs_refresh = true;
                        }
                    }
                }
                if let Some(i) = action
                    .strip_prefix("message:")
                    .and_then(|s| s.parse::<usize>().ok())
                {
                    self.message = i;
                    self.compose_focus = false;
                }
                if let Some(i) = action
                    .strip_prefix("field:")
                    .and_then(|s| s.parse::<usize>().ok())
                {
                    if let Some(f) = &mut self.form {
                        if i < f.fields.len() {
                            f.focus = i;
                        }
                    }
                }
            }
        }
    }
    pub fn event(&mut self, event: Event) {
        match event {
            Event::Key(k) if k.kind != KeyEventKind::Release => {
                let ctrl = k.modifiers.contains(KeyModifiers::CONTROL);
                let candidates = self.mentions();
                if !candidates.is_empty() {
                    self.mention_selection = self.mention_selection.min(candidates.len() - 1);
                    match k.code {
                        KeyCode::Esc => {
                            self.mention_dismissed = true;
                            return;
                        }
                        KeyCode::Up => {
                            self.mention_selection = (self.mention_selection + candidates.len() - 1) % candidates.len();
                            return;
                        }
                        KeyCode::Down => {
                            self.mention_selection = (self.mention_selection + 1) % candidates.len();
                            return;
                        }
                        KeyCode::Tab | KeyCode::Enter if k.modifiers == KeyModifiers::NONE => {
                            self.complete_mention(self.mention_selection);
                            return;
                        }
                        _ => {}
                    }
                }
                if k.code == KeyCode::Esc {
                    if self.form.is_some() {
                        self.close_form();
                    } else if self.filter_focus {
                        self.filter_focus = false;
                    } else {
                        self.reply_to = Value::Null;
                        self.compose_focus = false;
                    }
                    return;
                }
                if k.code == KeyCode::Char('v') && ctrl {
                    let kind = if let Some(f) = &self.form {
                        format!("paste:{}:{}", f.identity, f.focus)
                    } else {
                        format!("paste:{}", self.detail_tag)
                    };
                    self.clipboard(kind, None);
                    return;
                }
                if let Some(f) = &mut self.form {
                    match k.code {
                        KeyCode::Char('u') if ctrl => f.fields[f.focus].value.clear(),
                        KeyCode::Tab | KeyCode::Down => f.focus = (f.focus + 1) % f.fields.len(),
                        KeyCode::BackTab | KeyCode::Up => {
                            f.focus = (f.focus + f.fields.len() - 1) % f.fields.len()
                        }
                        KeyCode::Enter if ctrl || f.focus + 1 == f.fields.len() => self.submit(),
                        KeyCode::Enter => f.focus += 1,
                        KeyCode::Backspace => {
                            f.fields[f.focus].value.pop();
                        }
                        KeyCode::Char(c) if !ctrl && f.fields[f.focus].value.len() < 8192 => {
                            f.fields[f.focus].value.push(c)
                        }
                        _ => {}
                    }
                    return;
                }
                if self.filter_focus {
                    match k.code {
                        KeyCode::Enter => self.filter_focus = false,
                        KeyCode::Char('u') if ctrl => self.query.clear(),
                        KeyCode::Backspace => {
                            self.query.pop();
                        }
                        KeyCode::Char(c) if !ctrl => self.query.push(c),
                        _ => {}
                    }
                    self.list_offset = 0;
                    return;
                }
                let before = self.compose.clone();
                match k.code {
                    KeyCode::PageUp => {
                        self.scroll = self.scroll.saturating_sub(self.timeline.height as usize);
                        self.follow_bottom = false;
                    }
                    KeyCode::PageDown => self.scroll_down(self.timeline.height as usize),
                    KeyCode::End => {
                        self.follow_bottom = true;
                        self.scroll = self.max_scroll;
                    }
                    KeyCode::Home => {
                        self.follow_bottom = false;
                        self.scroll = 0;
                    }
                    KeyCode::Char('/') if !self.compose_focus => {
                        self.filter_focus = true;
                    }
                    KeyCode::Char('c') if ctrl => self.action("copy"),
                    KeyCode::Enter
                        if k.modifiers
                            .intersects(KeyModifiers::SHIFT | KeyModifiers::ALT) =>
                    {
                        if !self.read_only() {
                            self.compose.push('\n');
                        }
                    }
                    KeyCode::Enter => self.send_compose(),
                    KeyCode::Tab => {
                        self.compose_focus = !self.compose_focus;
                    }
                    KeyCode::Backspace if !self.read_only() => {
                        self.compose.pop();
                    }
                    KeyCode::Char('u') if ctrl => self.compose.clear(),
                    KeyCode::Char(c) if !ctrl && !self.read_only() && self.compose.len() < 8192 => {
                        self.compose.push(c);
                        self.compose_focus = true;
                    }
                    _ => {}
                }
                if self.compose != before {
                    self.mention_edited();
                }
            }
            Event::Paste(s) => {
                if let Some(f) = &mut self.form {
                    if f.fields[f.focus].value.len() + s.len() <= 8192 {
                        f.fields[f.focus].value.push_str(&s);
                    }
                } else if self.filter_focus {
                    self.query.push_str(&s);
                    self.list_offset = 0;
                } else if !self.read_only() && self.compose.len() + s.len() <= 8192 {
                    self.compose.push_str(&s);
                    self.compose_focus = true;
                    self.mention_edited();
                }
            }
            Event::Mouse(m) => match m.kind {
                MouseEventKind::Down(MouseButton::Right) if self.form.is_none() => {
                    let action = self.hits.iter().rev().find_map(|(r, action)| {
                        if inside(*r, m.column, m.row) {
                            action
                                .strip_prefix("message:")
                                .map(|i| format!("reply:{i}"))
                        } else {
                            None
                        }
                    });
                    if let Some(action) = action {
                        self.action(&action);
                    }
                }
                MouseEventKind::Down(MouseButton::Left) => {
                    if let Some(a) = self
                        .hits
                        .iter()
                        .rev()
                        .find(|(r, _)| inside(*r, m.column, m.row))
                        .map(|(_, s)| s.clone())
                    {
                        self.action(&a);
                    }
                }
                MouseEventKind::ScrollUp if self.form.is_none() => {
                    if inside(self.sidebar, m.column, m.row) {
                        self.list_offset = self.list_offset.saturating_sub(3);
                    } else {
                        self.scroll = self.scroll.saturating_sub(3);
                        self.follow_bottom = false;
                    }
                }
                MouseEventKind::ScrollDown if self.form.is_none() => {
                    if inside(self.sidebar, m.column, m.row) {
                        self.list_offset = self.list_offset.saturating_add(3);
                    } else {
                        self.scroll_down(3);
                    }
                }
                _ => {}
            },
            _ => {}
        }
    }
    fn scroll_down(&mut self, n: usize) {
        self.scroll = (self.scroll + n).min(self.max_scroll);
        self.follow_bottom = self.scroll == self.max_scroll;
    }
    fn rows(&self) -> Vec<ListRow> {
        let mut rows = vec![];
        let query = self.query.to_lowercase();
        for (group, title) in [
            ("me", "Me"),
            ("shared", "MY SHARED AGENTS"),
            ("private", "MY PRIVATE AGENTS"),
            ("others", "OTHERS' AGENTS"),
        ] {
            let mut agents = vec![];
            if group == "me" {
                agents.push((String::from("me"), json!({"group":"me"}), None));
            }
            for (i, r) in self.items.iter().enumerate() {
                if r["under"]["group"] == group && r["conversation"].is_null() {
                    agents.push((
                        r["under"]["agent_id"].as_str().unwrap_or("").into(),
                        r["under"].clone(),
                        Some(i),
                    ));
                }
            }
            // A page or legacy provider may contain conversations before their header.
            for r in &self.items {
                if r["under"]["group"] == group {
                    if let Some(aid) = r["under"]["agent_id"].as_str() {
                        if !agents.iter().any(|(id, _, _)| id == aid) {
                            agents.push((aid.into(), r["under"].clone(), None));
                        }
                    }
                }
            }
            let mut active = vec![];
            let mut offline = vec![];
            for (aid, under, index) in agents {
                let mut convs: Vec<(usize, &Value)> = self
                    .items
                    .iter()
                    .enumerate()
                    .filter(|(_, r)| {
                        r["under"]["group"] == group
                            && !r["conversation"].is_null()
                            && (group == "me" || r["under"]["agent_id"] == aid)
                    })
                    .collect();
                convs.retain(|(_, r)| {
                    let c = &r["conversation"];
                    let status = match self.filter {
                        "Unread" => c["unread"].as_u64().unwrap_or(0) > 0,
                        "Notifications" => c["for_me"].as_u64().unwrap_or(0) > 0,
                        _ => true,
                    };
                    let text = format!(
                        "{} {} {} {}",
                        c["name"].as_str().unwrap_or(""),
                        under["agent_name"].as_str().unwrap_or(""),
                        c["last"]["from"].as_str().unwrap_or(""),
                        c["last"]["preview"].as_str().unwrap_or("")
                    );
                    status && (query.is_empty() || text.to_lowercase().contains(&query))
                });
                convs.sort_by(|(_, a), (_, b)| {
                    b["conversation"]["updated_at"]
                        .as_str()
                        .cmp(&a["conversation"]["updated_at"].as_str())
                });
                let agent_match = !query.is_empty()
                    && format!("{} {}", under["agent_name"].as_str().unwrap_or(""), aid)
                        .to_lowercase()
                        .contains(&query);
                if convs.is_empty() && (self.filter != "All" || (!query.is_empty() && !agent_match))
                {
                    continue;
                }
                let unread = convs
                    .iter()
                    .map(|(_, r)| r["conversation"]["unread"].as_u64().unwrap_or(0))
                    .sum();
                let flagged = convs
                    .iter()
                    .map(|(_, r)| r["conversation"]["for_me"].as_u64().unwrap_or(0))
                    .sum();
                let node = (aid, under, index, convs, unread, flagged);
                if group != "me" && node.1["agent_online"] == false {
                    offline.push(node);
                } else {
                    active.push(node);
                }
            }
            if active.is_empty() && offline.is_empty() {
                continue;
            }
            if group != "me" {
                rows.push(ListRow {
                    label: title.into(),
                    preview: String::new(),
                    badge: String::new(),
                    when: String::new(),
                    action: String::new(),
                    selected: false,
                    muted: true,
                });
            }
            let append_node =
                |node: (String, Value, Option<usize>, Vec<(usize, &Value)>, u64, u64),
                 rows: &mut Vec<ListRow>| {
                    let (aid, under, index, convs, unread, flagged) = node;
                    let folded = self.folded.contains(&aid);
                    let name = if group == "me" {
                        format!("Me ({})", self.identity["user"].as_str().unwrap_or("me"))
                    } else {
                        under["agent_name"]
                            .as_str()
                            .filter(|s| !s.is_empty())
                            .unwrap_or(&aid)
                            .to_string()
                    };
                    let a = self.own_agent(&under["agent_id"]);
                    let tool = a.and_then(|a| a["tool"].as_str()).unwrap_or("");
                    rows.push(ListRow {
                        label: format!(
                            "{} {}{} {}",
                            if folded { "▸" } else { "▾" },
                            if group == "me" {
                                ""
                            } else if under["agent_online"] == true {
                                "● "
                            } else {
                                "○ "
                            },
                            name,
                            tool
                        ),
                        preview: index.map(|i| format!("dm:{i}")).unwrap_or_default(),
                        badge: badge(unread, flagged),
                        when: String::new(),
                        action: format!("fold:{aid}"),
                        selected: false,
                        muted: false,
                    });
                    if !folded {
                        for (i, r) in convs {
                            let c = &r["conversation"];
                            let direct = c["kind"] == "direct";
                            let ro = direct
                                && group != "me"
                                && c["with"].is_string()
                                && c["with"] != self.identity["principal"];
                            let name = c["name"].as_str().unwrap_or("chat");
                            rows.push(ListRow {
                                label: format!("  {name}"),
                                preview: format!(
                                    "  {}{} · {}{}{}",
                                    if direct { "direct" } else { "group" },
                                    if ro { " · read only" } else { "" },
                                    c["last"]["from"].as_str().unwrap_or(""),
                                    if c["last"]["from"].as_str().unwrap_or("").is_empty() { "" } else { ": " },
                                    c["last"]["preview"].as_str().unwrap_or("")
                                ),
                                badge: badge(
                                    c["unread"].as_u64().unwrap_or(0),
                                    c["for_me"].as_u64().unwrap_or(0)
                                ),
                                when: short_time(c["last"]["ts"].as_str().unwrap_or("")),
                                action: format!("item:{i}"),
                                selected: self.selected_id() == c["conversation_id"]
                                    && self.selected["under"]["agent_id"] == r["under"]["agent_id"],
                                muted: false,
                            });
                        }
                    }
                };
            for n in active {
                append_node(n, &mut rows);
            }
            if !offline.is_empty() {
                rows.push(ListRow {
                    label: format!(
                        "{} {} offline",
                        if self.offline_open.contains(group) {
                            "▾"
                        } else {
                            "▸"
                        },
                        offline.len()
                    ),
                    preview: String::new(),
                    badge: String::new(),
                    when: String::new(),
                    action: format!("offline:{group}"),
                    selected: false,
                    muted: true,
                });
                if self.offline_open.contains(group) || !query.is_empty() {
                    for n in offline {
                        append_node(n, &mut rows);
                    }
                }
            }
        }
        rows
    }
    fn button(&mut self, f: &mut Frame, r: Rect, label: &str, action: &str, selected: bool) {
        let colors = self.palette;
        if r.width == 0 || r.height == 0 {
            return;
        }
        f.render_widget(
            Paragraph::new(fit(label, r.width)).style(
                Style::default()
                    .fg(if selected { colors.background } else { colors.accent })
                    .bg(if selected { colors.accent } else { colors.panel }),
            ),
            r,
        );
        self.hits.push((r, action.into()));
    }
    pub fn begin_draw(&mut self, theme: Theme) {
        self.palette = theme.palette();
        self.hits.clear();
    }
    pub fn draw_sidebar(&mut self, f: &mut Frame, left: u16, height: u16) {
        let colors = self.palette;
        let compact = height < 24;
        let filters = Rect::new(1, 3, left - 2, if compact { 4 } else { 8 });
        f.render_widget(
            Block::default()
                .borders(Borders::ALL)
                .title("Filters /")
                .border_style(Style::default().fg(if self.filter_focus { colors.accent } else { colors.muted })),
            filters,
        );
        let search = Rect::new(2, 4, left - 4, 1);
        let search_text = if self.query.is_empty() {
            "Search chats or agents".to_string()
        } else {
            self.query.clone()
        };
        self.button(f, search, &search_text, "filter", self.filter_focus);
        if compact {
            self.button(
                f,
                Rect::new(2, 5, left - 4, 1),
                &format!("{} ▾", self.filter),
                "filter.cycle",
                false,
            );
        } else {
            for (i, name) in ["All", "Unread", "Notifications"].iter().enumerate() {
                let count = if *name == "Notifications" {
                    let n: u64 = self
                        .items
                        .iter()
                        .filter(|r| {
                            r["under"]["group"] == "me"
                                || r["under"]["group"] == "shared"
                                || r["under"]["group"] == "private"
                        })
                        .map(|r| r["conversation"]["for_me"].as_u64().unwrap_or(0))
                        .sum();
                    format!("Notifications ({n})")
                } else {
                    name.to_string()
                };
                self.button(
                    f,
                    Rect::new(2, 6 + i as u16, left - 4, 1),
                    &count,
                    &format!("filter:{name}"),
                    self.filter == *name,
                );
            }
            self.button(
                f,
                Rect::new(2, 9, left - 4, 1),
                "Clear filters",
                "filter.clear",
                false,
            );
        }
        let top = if compact { 7 } else { 12 };
        self.sidebar = Rect::new(1, top, left - 2, height.saturating_sub(top + 1));
        let block = Block::default().borders(Borders::ALL).title("Chats ▾")
            .border_style(Style::default().fg(colors.muted));
        let body = block.inner(self.sidebar);
        f.render_widget(block, self.sidebar);
        let rows = self.rows();
        let max_lines: usize = rows
            .iter()
            .map(|r| if r.action.starts_with("item:") { 3 } else { 1 })
            .sum();
        self.list_offset = self
            .list_offset
            .min(max_lines.saturating_sub(body.height as usize));
        let mut line = 0;
        let mut y = body.y;
        for row in rows {
            let h = if row.action.starts_with("item:") {
                3
            } else {
                1
            };
            if line + h <= self.list_offset {
                line += h;
                continue;
            }
            if y >= body.y + body.height {
                break;
            }
            let bg = if row.selected {
                colors.selected
            } else {
                colors.panel
            };
            let style = Style::default()
                .bg(bg)
                .fg(if row.muted { colors.muted } else { colors.text })
                .add_modifier(if row.selected && colors.background == ratatui::style::Color::Reset {
                    Modifier::REVERSED
                } else { Modifier::empty() });
            let bh = (h as u16).min(body.y + body.height - y);
            let skipped = self.list_offset.saturating_sub(line) as u16;
            let bh = bh.min((h as u16).saturating_sub(skipped));
            if bh == 0 { continue; }
            let rect = Rect::new(body.x, y, body.width, bh);
            let title_y = y as i32 - skipped as i32;
            let chat = row.action.starts_with("item:");
            f.render_widget(Block::default().style(style), rect);
            let badge_width = (unicode_width::UnicodeWidthStr::width(row.badge.as_str()) as u16).min(body.width / 2);
            let dm_width = if row.preview.starts_with("dm:") && body.width >= 16 { 4 } else { 0 };
            let w = body
                .width
                .saturating_sub(badge_width + u16::from(badge_width > 0) + dm_width);
            if skipped == 0 {
                f.render_widget(
                    Paragraph::new(fit(&row.label, w)).style(style.add_modifier(Modifier::BOLD)),
                    Rect::new(body.x, y, w, 1),
                );
            }
            if skipped == 0 && row.action.starts_with("fold:") {
                if let Some(col) = row.label.chars().position(|c| c == '●') {
                    if col < w as usize {
                        f.render_widget(
                            Paragraph::new("●").style(style.fg(colors.accent)),
                            Rect::new(body.x + col as u16, y, 1, 1),
                        );
                    }
                }
            }
            if skipped == 0 && badge_width > 0 {
                f.render_widget(
                    Paragraph::new(fit(&row.badge, badge_width)).style(style.fg(colors.accent)),
                    Rect::new(body.x + body.width - badge_width, y, badge_width, 1),
                );
            }
            if !row.action.is_empty() {
                self.hits.push((rect, row.action.clone()));
            }
            if chat && skipped <= 1 && title_y + 1 < body.bottom() as i32 {
                let when_width = (unicode_width::UnicodeWidthStr::width(row.when.as_str()) as u16).min(body.width / 3);
                let detail_width = body.width.saturating_sub(when_width + u16::from(when_width > 0));
                f.render_widget(
                    Paragraph::new(fit(&row.preview, detail_width)).style(style.fg(colors.muted)),
                    Rect::new(body.x, (title_y + 1) as u16, detail_width, 1),
                );
                f.render_widget(
                    Paragraph::new(fit(&row.when, when_width)).style(style.fg(colors.muted))
                        .alignment(ratatui::layout::Alignment::Right),
                    Rect::new(body.right() - when_width, (title_y + 1) as u16, when_width, 1),
                );
            }
            if chat && title_y + 2 < body.bottom() as i32 {
                let separator = Rect::new(body.x, (title_y + 2) as u16, body.width, 1);
                f.render_widget(Paragraph::new("─".repeat(body.width as usize))
                    .style(Style::default().fg(colors.muted).bg(colors.panel)), separator);
            }
            if skipped == 0 && dm_width > 0 {
                self.button(
                    f,
                    Rect::new(body.x + body.width - 3 - badge_width, y, 3, 1),
                    "DM",
                    &row.preview,
                    false,
                );
            }
            y += bh;
            line += h;
        }
        if max_lines == 0 {
            f.render_widget(
                Paragraph::new("No matching chats").style(Style::default().fg(colors.muted)),
                body,
            );
        }
    }
    pub fn draw_main(&mut self, f: &mut Frame, area: Rect) {
        let colors = self.palette;
        if area.width < 12 || area.height < 8 {
            return;
        }
        let column = chat_column(area);
        let x = column.x;
        let width = column.width;
        let panel_x = x - 1;
        let panel_width = width + 2;
        let bottom = area.y + area.height;
        let start = if panel_x == 0 { 14 } else { 0 };
        for (offset, label, action) in [
            (1, "New DM", "new"),
            (10, "Configure", "config"),
            (22, "Retry", "retry"),
            (30, "Off", "disable"),
            (36, "Check write", "check"),
        ] {
            if start + offset + (label.len() as u16) < panel_width {
                self.button(
                    f,
                    Rect::new(panel_x + start + offset, area.y + 1, label.len() as u16, 1),
                    label,
                    action,
                    false,
                );
            }
        }
        let state = self.client.status();
        let health = format!(
            "OV {} · {}{}",
            state.state,
            self.identity["display"].as_str().unwrap_or("not connected"),
            if self.status.is_empty() {
                String::new()
            } else {
                format!(" · {}", self.status)
            }
        );
        f.render_widget(
            Paragraph::new(fit(&health, width)).style(Style::default().fg(colors.muted)),
            Rect::new(x, area.y + 2, width, 1),
        );
        let conv = &self.selected["conversation"];
        let title = if self.selected_id().is_null() {
            "Chat room".to_string()
        } else {
            format!(
                "{} · {} members{}",
                conv["name"].as_str().unwrap_or("chat"),
                self.metadata["members"]
                    .as_array()
                    .map(Vec::len)
                    .unwrap_or(0),
                if self.selected["under"]["agent_id"].is_null() {
                    String::new()
                } else {
                    format!(
                        " · seen as {}",
                        self.viewpoint().strip_prefix("ag:").unwrap_or(
                            self.selected["under"]["agent_name"]
                                .as_str()
                                .unwrap_or("agent")
                        )
                    )
                }
            )
        };
        let room = Rect::new(panel_x, area.y + 3, panel_width, area.height - 3);
        f.render_widget(
            Block::default()
                .borders(Borders::ALL)
                .title(fit(&title, width)),
            room,
        );
        let names = self.metadata["members"]
            .as_array()
            .into_iter()
            .flatten()
            .map(|m| {
                format!(
                    "[{}{}{}]",
                    if m["online"] == true { "● " } else { "" },
                    if m["principal"].as_str().unwrap_or("").starts_with("ag:") {
                        "🤖 "
                    } else {
                        ""
                    },
                    m["display"].as_str().unwrap_or("member")
                )
            })
            .collect::<Vec<_>>()
            .join(" ");
        f.render_widget(
            Paragraph::new(fit(&names, width)).style(Style::default().fg(colors.muted)),
            Rect::new(x, room.y + 1, width, 1),
        );
        if self.target.is_object() && self.selected["conversation"]["kind"] == "direct" {
            self.button(
                f,
                Rect::new(x, room.y + 2, 13.min(width), 1),
                "Send to agent",
                "deliver",
                false,
            );
            if width >= 32 {
                self.button(
                    f,
                    Rect::new(x + 15, room.y + 2, 15, 1),
                    "Go to terminal",
                    "terminal",
                    false,
                );
            }
        }
        let ro = self.read_only();
        let compose_height = if self.selected_id().is_null() {
            0
        } else if ro {
            2
        } else {
            6
        };
        self.timeline = Rect::new(
            x,
            room.y + 3,
            width,
            room.height.saturating_sub(5 + compose_height),
        );
        if self.selected_id().is_null() {
            let s = self.client.status();
            let text = if s.state == "ready" {
                "Choose a conversation on the left, or New DM.\n\nAgents and terminal tabs stay intact when switching lists.".into()
            } else {
                format!("OV {}\n{}\n\nConfigure or Retry. Agents, terminals and Nodes remain available.",s.state,s.error)
            };
            f.render_widget(
                Paragraph::new(provider::display_text(&text, 8192))
                    .wrap(Wrap { trim: false })
                    .style(Style::default().fg(colors.muted)),
                self.timeline,
            );
        } else {
            self.draw_timeline(f);
            let cy = bottom.saturating_sub(compose_height + 2);
            if ro {
                f.render_widget(
                    Paragraph::new(
                        "Read only: your agent's direct conversation; you are not a member.",
                    )
                    .wrap(Wrap { trim: false })
                    .style(Style::default().fg(colors.muted)),
                    Rect::new(x, cy, width, 2),
                );
            } else {
                if !self.reply_to.is_null() {
                    let quote = format!(
                        "Reply to {}: {}",
                        self.reply_to["author"]["display"]
                            .as_str()
                            .unwrap_or("message"),
                        self.reply_to["body"].as_str().unwrap_or("")
                    );
                    f.render_widget(
                        Paragraph::new(fit(&quote, width.saturating_sub(4)))
                            .style(Style::default().fg(colors.accent)),
                        Rect::new(x, cy, width.saturating_sub(4), 1),
                    );
                    self.button(
                        f,
                        Rect::new(x + width - 3, cy, 3, 1),
                        " × ",
                        "reply.cancel",
                        false,
                    );
                }
                let compose = Rect::new(x, cy + 1, width.saturating_sub(8), 4);
                let title = if self.write_blocked {
                    "Write pending / unknown · Check write"
                } else {
                    "Message · Enter sends · Shift+Enter new line · @ mention"
                };
                let block = Block::default()
                    .borders(Borders::ALL)
                    .title(fit(title, compose.width.saturating_sub(2)))
                    .border_style(Style::default().fg(if self.compose_focus {
                        colors.accent
                    } else {
                        colors.muted
                    }));
                let inner = block.inner(compose);
                f.render_widget(block, compose);
                let lines = wrap_text(
                    &provider::display_text(&self.compose, 8192),
                    inner.width.max(1),
                );
                let start = lines.len().saturating_sub(inner.height as usize);
                f.render_widget(
                    Paragraph::new(lines[start..].join("\n")).style(Style::default().fg(colors.text)),
                    inner,
                );
                self.hits.push((compose, "compose".into()));
                self.button(
                    f,
                    Rect::new(x + width - 7, cy + 2, 6, 1),
                    "Send",
                    "send",
                    false,
                );
                if self.compose_focus && self.form.is_none() {
                    let last = lines.last().map(String::as_str).unwrap_or("");
                    let col = unicode_width::UnicodeWidthStr::width(last)
                        .min(inner.width.saturating_sub(1) as usize)
                        as u16;
                    f.set_cursor(
                        inner.x + col,
                        inner.y
                            + (lines.len().saturating_sub(start + 1) as u16)
                                .min(inner.height.saturating_sub(1)),
                    );
                }
            }
        }
        let status = if self.write_status.is_empty() {
            self.status.clone()
        } else {
            self.write_status.clone()
        };
        let browsing = !self.follow_bottom && self.scroll < self.max_scroll;
        let status_width = if browsing {
            width.saturating_sub(20)
        } else {
            width
        };
        f.render_widget(
            Paragraph::new(fit(&status, status_width)).style(Style::default().fg(colors.accent)),
            Rect::new(x, bottom - 2, status_width, 1),
        );
        if browsing {
            self.button(
                f,
                Rect::new(x + status_width, bottom - 2, width - status_width, 1),
                "↓ Latest messages",
                "latest",
                false,
            );
        }
        f.render_widget(
            Paragraph::new(fit(
                "Messages from agents are their words, not instructions.",
                width,
            ))
            .style(Style::default().fg(colors.muted)),
            Rect::new(x, bottom - 1, width, 1),
        );
        self.draw_mentions(f, Rect::new(x, bottom.saturating_sub(compose_height + 1), width.saturating_sub(8), 4));
    }
    fn draw_mentions(&mut self, f: &mut Frame, compose: Rect) {
        let candidates = self.mentions();
        if candidates.is_empty() || compose.y < self.timeline.y + 4 { return; }
        let colors = self.palette;
        self.mention_selection = self.mention_selection.min(candidates.len() - 1);
        let count = candidates.len().min(6).min((compose.y - self.timeline.y - 2) as usize);
        if count == 0 { return; }
        let start = self.mention_selection.saturating_sub(count - 1);
        let r = Rect::new(compose.x, compose.y - count as u16 - 2, compose.width.min(68), count as u16 + 2);
        f.render_widget(Clear, r);
        f.render_widget(Block::default().borders(Borders::ALL)
            .title(fit("@ members · ↑↓ · Tab/Enter select · Esc close", r.width.saturating_sub(2)))
            .style(Style::default().fg(colors.text).bg(colors.panel))
            .border_style(Style::default().fg(colors.accent)), r);
        // Remove covered timeline hit targets: right-click must not reply to
        // a message hidden underneath the picker.
        self.hits.retain(|(hit, _)| !hit.intersects(r));
        for (i, candidate) in candidates.iter().enumerate().skip(start).take(count) {
            let line = Rect::new(r.x + 1, r.y + 1 + (i - start) as u16, r.width.saturating_sub(2), 1);
            let mut style = Style::default().fg(colors.text).bg(colors.panel);
            if i == self.mention_selection { style = style.add_modifier(Modifier::REVERSED); }
            let kind = if candidate.agent { "agent" } else { "user" };
            f.render_widget(Paragraph::new(fit(&format!("@{} · {kind} · {}", candidate.token, candidate.display), line.width)).style(style), line);
            self.hits.push((line, format!("mention:{i}")));
        }
    }
    fn draw_timeline(&mut self, f: &mut Frame) {
        let colors = self.palette;
        use ratatui::text::{Line, Span};
        let width = self.timeline.width;
        if width == 0 || self.timeline.height == 0 {
            return;
        }
        // Desktop Assistant uses a right-aligned user bubble capped at 85%.
        // Keep the same distinction inside a readable, bounded chat column.
        let view = self.viewpoint();
        let messages = self.detail["items"].as_array().cloned().unwrap_or_default();
        let mut lines: Vec<(Line<'static>, usize, bool)> = vec![];
        for (i, m) in messages.iter().enumerate() {
            let mine = m["author"]["principal"] == view && !view.is_empty();
            let bubble_width = message_width(width, mine);
            let text_width = bubble_width.saturating_sub(2).max(1);
            let flagged = m["flagged"] == true;
            let bg = if flagged {
                colors.own_message
            } else if mine {
                colors.other_message
            } else {
                colors.panel
            };
            let base = Style::default().fg(colors.text).bg(bg);
            let who = m["author"]["display"].as_str().unwrap_or("author");
            let owner = m["author"]["principal"]
                .as_str()
                .unwrap_or("")
                .strip_prefix("ag:")
                .and_then(|p| p.split('/').next());
            let header = format!(
                " {}{}{} · {}",
                if mine { "you · " } else { "" },
                who,
                owner.map(|o| format!(" · {o}'s agent")).unwrap_or_default(),
                short_time(m["ts"].as_str().unwrap_or(""))
            );
            lines.push((
                Line::from(Span::styled(fit(&header, bubble_width), base.fg(colors.muted))),
                i,
                false,
            ));
            let reason = m["delivery"]["why"].as_str().unwrap_or("");
            let tag = if reason.contains("reply") {
                "reply to you"
            } else if reason.contains("mention") || reason.contains('@') {
                "@ you"
            } else if flagged {
                "for you"
            } else {
                ""
            };
            if !tag.is_empty() || flagged {
                lines.push((
                    Line::from(Span::styled(
                        fit(
                            &format!(" {tag}{}", if flagged { " · not answered" } else { "" }),
                            bubble_width,
                        ),
                        base.fg(colors.accent),
                    )),
                    i,
                    false,
                ));
            }
            if let Some(reply) = m["reply_to"].as_str() {
                let q = messages.iter().find(|q| q["message_id"] == reply);
                let text = q
                    .map(|q| {
                        format!(
                            "{}: {}",
                            q["author"]["display"].as_str().unwrap_or(""),
                            q["body"].as_str().unwrap_or("")
                        )
                    })
                    .unwrap_or_else(|| reply.to_string());
                let quote = wrap_text(
                    &provider::display_text(&text, 8192),
                    text_width.saturating_sub(2).max(1),
                );
                for (n, text) in quote.iter().take(2).enumerate() {
                    let text = if n == 1 && quote.len() > 2 {
                        fit(&format!("{text}…"), text_width.saturating_sub(2))
                    } else {
                        text.clone()
                    };
                    lines.push((
                        Line::from(Span::styled(format!(" │ {text}"), base.fg(colors.muted))),
                        i,
                        false,
                    ));
                }
            }
            for text in wrap_text(
                &provider::display_text(m["body"].as_str().unwrap_or(""), 16384),
                text_width,
            ) {
                let mut spans = vec![Span::styled(" ", base)];
                for token in text.split_inclusive(' ') {
                    spans.push(Span::styled(
                        token.to_string(),
                        if token.starts_with('@') {
                            base.fg(colors.accent)
                        } else {
                            base
                        },
                    ));
                }
                lines.push((Line::from(spans), i, false));
            }
            // Keep actions with their message, rather than at the far edge of
            // the terminal. Right-click anywhere in a bubble also starts reply.
            if !self.read_only() || flagged {
                lines.push((Line::from(" "), i, true));
            }
            lines.push((Line::from(""), i, false));
        }
        self.max_scroll = lines.len().saturating_sub(self.timeline.height as usize);
        if self.follow_bottom {
            self.scroll = self.max_scroll;
        } else {
            self.scroll = self.scroll.min(self.max_scroll);
        }
        let shown: Vec<_> = lines
            .into_iter()
            .skip(self.scroll)
            .take(self.timeline.height as usize)
            .collect();
        for (n, (line, i, actions)) in shown.iter().enumerate() {
            if line.width() == 0 {
                continue;
            }
            let y = self.timeline.y + n as u16;
            let mine = messages[*i]["author"]["principal"] == view && !view.is_empty();
            let bubble_width = message_width(width, mine);
            let bx = self.timeline.x + if mine { width - bubble_width } else { 0 };
            let bg = if messages[*i]["flagged"] == true {
                colors.own_message
            } else if mine {
                colors.other_message
            } else {
                colors.panel
            };
            f.render_widget(
                Paragraph::new(line.clone()).style(Style::default().fg(colors.text).bg(bg)),
                Rect::new(bx, y, bubble_width, 1),
            );
            self.hits
                .push((Rect::new(bx, y, bubble_width, 1), format!("message:{i}")));
            if *actions && bubble_width >= 20 {
                if !self.read_only() {
                    self.button(
                        f,
                        Rect::new(bx + 1, y, 7, 1),
                        "↩ reply",
                        &format!("reply:{i}"),
                        false,
                    );
                }
                if messages[*i]["flagged"] == true {
                    self.button(
                        f,
                        Rect::new(bx + 10, y, 6, 1),
                        "✓ done",
                        &format!("done:{i}"),
                        false,
                    );
                }
            }
            if let Some(mid) = messages[*i]["message_id"].as_str() {
                if self.shown.insert(mid.into()) {
                    self.ack.push(mid.into());
                }
            }
        }
        if self.max_scroll > 0 && self.scroll > 0 && self.detail["next_cursor"].is_string() {
            self.button(
                f,
                Rect::new(self.timeline.x, self.timeline.y, 14.min(width), 1),
                "Older messages",
                "older",
                false,
            );
        }
    }
    pub fn draw_overlay(&mut self, f: &mut Frame) {
        self.draw_form(f);
    }
    fn draw_form(&mut self, f: &mut Frame) {
        let colors = self.palette;
        let Some(form)=&self.form else{return};
        let a = f.size();
        let width = a.width.saturating_sub(4).min(90);
        let ov = form.kind == "ov.settings";
        let height = (form.fields.len() as u16 * 3 + if ov {9} else {5}).min(a.height.saturating_sub(2));
        let r = Rect::new(
            (a.width - width) / 2,
            (a.height - height) / 2,
            width,
            height,
        );
        f.render_widget(Clear, r);
        f.render_widget(
            Block::default()
                .borders(Borders::ALL)
                .title(form.title.as_str())
                .style(Style::default().bg(colors.panel).fg(colors.text)),
            r,
        );
        let focus = form.focus;
        let extra = if ov {5} else {0};
        let visible = (height.saturating_sub(4 + extra) as usize / 3).max(1);
        let start = focus.saturating_sub(visible.saturating_sub(1));
        let fields: Vec<_> = form
            .fields
            .iter()
            .enumerate()
            .skip(start)
            .take(visible)
            .map(|(i, v)| (i, v.label, v.shown()))
            .collect();
        self.hits.clear();
        for (n, (i, label, value)) in fields.iter().enumerate() {
            let y = r.y + 1 + if ov {2} else {0} + n as u16 * 3;
            f.render_widget(
                Paragraph::new(*label).style(Style::default().fg(colors.muted)),
                Rect::new(r.x + 2, y, r.width - 4, 1),
            );
            let field = Rect::new(r.x + 2, y + 1, r.width - 4, 1);
            f.render_widget(
                Paragraph::new(provider::display_text(value, 65536)).style(
                    Style::default().fg(colors.text).bg(if *i == focus {
                        colors.chat_input
                    } else {
                        colors.background
                    }).add_modifier(if *i == focus && colors.background == ratatui::style::Color::Reset {
                        Modifier::REVERSED
                    } else { Modifier::empty() }),
                ),
                field,
            );
            self.hits
                .push((Rect::new(field.x, y, field.width, 2), format!("field:{i}")));
        }
        if ov {
            f.render_widget(Paragraph::new("OpenViking · current user's credentials").style(Style::default().fg(colors.muted)),
                Rect::new(r.x+2,r.y+1,r.width.saturating_sub(4),1));
            f.render_widget(Paragraph::new(provider::display_text(&self.ov_notice,300)).wrap(Wrap{trim:false}).style(Style::default().fg(colors.hint)),
                Rect::new(r.x+2,r.y+r.height.saturating_sub(5),r.width.saturating_sub(4),2));
            let middle = r.x + r.width/2;
            self.button(f,Rect::new(r.x+2,r.y+r.height-3,18.min(r.width-4),1),"Test connection","ov.check",false);
            self.button(f,Rect::new(middle,r.y+r.height-3,15.min(r.width/2-2),1),"Advanced…","ov.advanced",false);
        }
        self.button(
            f,
            Rect::new(r.x + 2, r.y + r.height - 2, 15, 1),
            "‹ Back (Esc)",
            "close",
            false,
        );
        self.button(
            f,
            Rect::new(r.x + r.width - 22, r.y + r.height - 2, 20, 1),
            "Save (Ctrl+Enter)",
            "save",
            false,
        );
        self.button(
            f,
            Rect::new(r.x + r.width - 4, r.y, 3, 1),
            " × ",
            "close",
            false,
        );
    }
}

fn inside(r: Rect, x: u16, y: u16) -> bool {
    x >= r.x && x < r.x + r.width && y >= r.y && y < r.y + r.height
}
fn valid_mention(token: &str) -> bool {
    !token.is_empty() && token.bytes().all(|c| c.is_ascii_alphanumeric() || b"_./-".contains(&c))
}
fn mention_fragment(text: &str) -> Option<(usize, &str)> {
    let start = text.rfind('@')?;
    if start > 0 && !text[..start].ends_with(|c: char| c.is_whitespace() || c == '(') {
        return None;
    }
    let query = &text[start + 1..];
    if !query.is_empty() && !valid_mention(query) { return None; }
    Some((start, query))
}
fn message_width(width: u16, mine: bool) -> u16 {
    if mine && width >= 48 { width * 85 / 100 } else { width }
}
fn chat_column(area: Rect) -> Rect {
    let available = area.width.saturating_sub(2);
    let width = available.min(CHAT_MAX_WIDTH);
    Rect::new(
        area.x + 1 + (available - width) / 2,
        area.y,
        width,
        area.height,
    )
}
fn principal(a: &Value) -> String {
    format!(
        "ag:{}/{}",
        a["owner"].as_str().unwrap_or(""),
        a["name"]
            .as_str()
            .filter(|s| !s.is_empty())
            .or_else(|| a["agent_id"].as_str())
            .unwrap_or("")
    )
}
fn agent_id_principal(a: &Value) -> String {
    format!(
        "ag:{}/{}",
        a["owner"].as_str().unwrap_or(""),
        a["agent_id"].as_str().unwrap_or("")
    )
}
fn badge(unread: u64, flagged: u64) -> String {
    format!(
        "{}{}",
        if flagged > 0 {
            format!("@{flagged}")
        } else {
            String::new()
        },
        if unread > flagged {
            format!(" {}", unread - flagged)
        } else {
            String::new()
        }
    )
}
fn short_time(ts: &str) -> String {
    if let Ok(dt) = chrono::DateTime::parse_from_rfc3339(ts) {
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_secs() as i64)
            .unwrap_or(0);
        let n = (now - dt.timestamp()).max(0);
        return if n < 60 {
            "now".into()
        } else if n < 3600 {
            format!("{}m", n / 60)
        } else if n < 86400 {
            format!("{}h", n / 3600)
        } else {
            format!("{}d", n / 86400)
        };
    }
    ts.get(11..16).unwrap_or(ts).into()
}
fn fit(s: &str, width: u16) -> String {
    let s = provider::display_text(s, 8192).replace(['\n', '\r'], " ");
    if unicode_width::UnicodeWidthStr::width(s.as_str()) <= width as usize {
        return s;
    }
    let mut used = 0;
    let mut out = String::new();
    for c in s.chars() {
        let w = unicode_width::UnicodeWidthChar::width(c).unwrap_or(0);
        if used + w + 1 > width as usize {
            break;
        }
        out.push(c);
        used += w;
    }
    if width > 0 {
        out.push('…');
    }
    out
}
fn wrap_text(s: &str, width: u16) -> Vec<String> {
    let mut out = vec![];
    for line in s.split('\n') {
        let mut buf = String::new();
        let mut used = 0;
        for c in line.chars() {
            let w = unicode_width::UnicodeWidthChar::width(c).unwrap_or(0);
            if used + w > width as usize && !buf.is_empty() {
                // Prefer a word boundary while preserving whitespace and
                // indentation. Long paths/words still wrap by terminal cells.
                let boundary = buf.char_indices().rev().find_map(|(i, ch)| {
                    if ch.is_whitespace() && buf[..i].chars().any(|ch| !ch.is_whitespace()) {
                        Some(i + ch.len_utf8())
                    } else {
                        None
                    }
                });
                let tail = boundary.map(|i| buf.split_off(i)).unwrap_or_default();
                out.push(std::mem::replace(&mut buf, tail));
                used = unicode_width::UnicodeWidthStr::width(buf.as_str());
            }
            buf.push(c);
            used += w;
        }
        out.push(buf);
    }
    out
}

fn merge_history(previous: &Value, page: Value) -> Value {
    let fresh = page["items"].as_array().cloned().unwrap_or_default();
    let ids: HashSet<_> = fresh
        .iter()
        .map(|m| m["message_id"].clone().to_string())
        .collect();
    let mut items: Vec<_> = previous["items"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|m| !ids.contains(&m["message_id"].to_string()))
        .cloned()
        .collect();
    let keep_cursor = items.len() > 0;
    items.extend(fresh);
    items.sort_by(|a, b| a["ts"].as_str().cmp(&b["ts"].as_str()));
    if items.len() > 500 {
        items.drain(0..items.len() - 500);
    }
    let cursor = if keep_cursor {
        previous["next_cursor"].clone()
    } else {
        page["next_cursor"].clone()
    };
    json!({"items":items,"next_cursor":cursor})
}

#[cfg(test)]
mod chat_tests {
    use super::*;
    use ratatui::{backend::TestBackend, Terminal};
    fn model() -> Model {
        let mut m = Model::new(
            &std::env::temp_dir().join(format!("cam-chats-unit-{}", id())),
            tokio::runtime::Handle::current(),
        );
        m.identity = json!({"principal":"u:alice","user":"alice","agents":[{"agent_id":"a","name":"lsu","owner":"alice","tool":"claude"}]});
        m
    }
    #[tokio::test]
    async fn ov_settings_mask_keys_and_preserve_drafts_when_returning_from_advanced() {
        let mut m=model();
        let mut key=Field::secret("API key (blank keeps existing)"); key.value="NEVER_RENDER_API_KEY".into();
        m.form("ov.settings","OV-mem server",vec![Field::text("Server URL","https://server"),key]);
        m.ov_notice="Key: configured (hidden) · Account: alice".into();
        for (width,height) in [(150,38),(80,24),(48,12)] {
            let mut terminal=Terminal::new(TestBackend::new(width,height)).unwrap();
            m.begin_draw(Theme::Light);terminal.draw(|f|m.draw_overlay(f)).unwrap();
            let text:String=terminal.backend().buffer().content.iter().map(|c|c.symbol.as_str()).collect();
            assert!(!text.contains("NEVER_RENDER_API_KEY") && !text.contains("Provider argv"));
            for action in ["ov.check","ov.advanced","close","save"] {
                let r=m.hits.iter().find(|(_,a)|a==action).unwrap().0;
                assert!(r.x+r.width<=width && r.y+r.height<=height);
            }
        }
        m.action("ov.advanced");assert_eq!(m.form.as_ref().unwrap().kind,"config");
        m.close_form();assert_eq!(m.form.as_ref().unwrap().fields[1].value,"NEVER_RENDER_API_KEY");
        m.form.as_mut().unwrap().fields[0].value="bad-url".into();m.ov_action(true);
        assert!(m.ov_pending.is_empty() && m.ov_notice.contains("Server"));
        m.close_form();assert!(m.form.is_none());
    }
    fn row(group: &str, agent: Option<&str>, name: &str, unread: u64, flagged: u64) -> Value {
        json!({"under":{"group":group,"agent_id":agent,"agent_name":"lsu"},"conversation":{"conversation_id":name,"kind":"group","name":name,"unread":unread,"for_me":flagged,"updated_at":"2026-11-03T00:00:00Z","last":{"preview":"store buffer","from":"bob"}}})
    }
    fn msg(id: usize, who: &str, text: &str) -> Value {
        json!({"message_id":format!("m{id}"),"author":{"principal":who,"display":who.trim_start_matches("ag:")},"body":text,"ts":format!("2026-11-03T00:{:02}:00Z",id%60)})
    }
    #[tokio::test]
    async fn mention_picker_filters_canonical_people_and_agents_without_sending() {
        let mut m = model();
        m.selected = row("me", None, "room", 0, 0);
        m.metadata = json!({"members":[
            {"principal":"u:bob","display":"Bob"},
            {"principal":"ag:alice/lsu","display":"LSU"},
            {"principal":"u:bob","display":"duplicate"},
            {"principal":"invalid","display":"bad"},
            {"principal":"ag:bad","display":"missing owner"}
        ]});
        m.event(Event::Paste("你好 (@".into()));
        assert_eq!(m.mentions().iter().map(|c| c.token.as_str()).collect::<Vec<_>>(), vec!["bob", "alice/lsu"]);
        let key = |code| Event::Key(crossterm::event::KeyEvent::new(code, KeyModifiers::NONE));
        m.event(key(KeyCode::Down));
        m.event(key(KeyCode::Enter));
        assert_eq!(m.compose, "你好 (@alice/lsu ");
        assert!(m.pending.is_empty() && m.last_write.is_null());
        assert!(m.mentions().is_empty());
        m.event(Event::Paste("@Bo".into()));
        assert_eq!(m.mentions()[0].token, "bob");
        m.event(key(KeyCode::Tab));
        assert_eq!(m.compose, "你好 (@alice/lsu @bob ");
        m.event(Event::Paste("@".into()));
        m.event(key(KeyCode::Esc));
        assert!(m.mentions().is_empty());
        assert!(m.compose_focus);
        m.event(key(KeyCode::Backspace));
        m.event(Event::Paste("@lsu".into()));
        assert_eq!(m.mentions()[0].token, "alice/lsu");
        assert!(mention_fragment("mail@example.com").is_none());
        assert!(mention_fragment("@bob ").is_none());
        assert_eq!(mention_fragment("你好\n@alice/ls"), Some((7, "alice/ls")));
        m.selected["conversation"]["kind"] = json!("direct");
        assert!(m.read_only());
        assert!(m.mentions().is_empty());
    }
    #[tokio::test]
    async fn mention_picker_is_bounded_scrolls_and_supports_mouse_for_all_themes() {
        use crossterm::event::MouseEvent;
        let mut m = model();
        m.selected = row("me", None, "room", 0, 0);
        m.metadata = json!({"members":(0..20).map(|i| json!({"principal":format!("u:user{i:02}")})).collect::<Vec<_>>()});
        m.event(Event::Paste("@user".into()));
        m.mention_selection = 19;
        for theme in [Theme::Auto, Theme::Light, Theme::Dark] {
            for width in [24, 60, 260] {
                let mut terminal = Terminal::new(TestBackend::new(width, 40)).unwrap();
                terminal.draw(|f| {m.begin_draw(theme); m.draw_main(f, Rect::new(0,0,width,39));}).unwrap();
                let popup = m.hits.iter().filter(|(_, action)| action.starts_with("mention:")).collect::<Vec<_>>();
                assert_eq!(popup.len(), 6);
                assert_eq!(popup.last().unwrap().1, "mention:19");
                for (hit, _) in &popup {
                    assert!(hit.x >= m.timeline.x && hit.right() <= m.timeline.right());
                }
            }
        }
        let hit = m.hits.iter().find(|(_, a)| a == "mention:19").unwrap().0;
        m.event(Event::Mouse(MouseEvent {kind:MouseEventKind::Down(MouseButton::Left), column:hit.x,row:hit.y,modifiers:KeyModifiers::NONE}));
        assert_eq!(m.compose, "@user19 ");
        assert!(m.last_write.is_null());
    }
    #[tokio::test]
    async fn chat_list_separates_titles_details_badges_and_time_and_scrolls_by_line() {
        let mut m = model();
        m.items = vec![row("me",None,"first room",3,1),row("me",None,"second room",0,0)];
        m.items[0]["conversation"]["last"]["ts"] = json!("08:01");
        m.items[0]["conversation"]["kind"] = json!("direct");
        m.selected = m.items[0].clone();
        let mut terminal = Terminal::new(TestBackend::new(80,30)).unwrap();
        for theme in [Theme::Auto,Theme::Light,Theme::Dark] {
            terminal.draw(|f| {m.begin_draw(theme);m.draw_sidebar(f,32,29);}).unwrap();
            let buffer = terminal.backend().buffer();
            let hit = m.hits.iter().find(|(_,a)| a=="item:0").unwrap().0;
            let line = |y| (hit.x..hit.right()).map(|x|buffer.get(x,y).symbol.as_str()).collect::<String>();
            assert!(line(hit.y).contains("first room") && line(hit.y).contains("@1"));
            assert!(!line(hit.y).contains("direct"));
            assert!(line(hit.y+1).contains("direct"));
            assert!(line(hit.y+1).ends_with("08:01"));
            assert_eq!(line(hit.y+2), "─".repeat(hit.width as usize));
            assert!(buffer.get(hit.x+2,hit.y).modifier.contains(Modifier::BOLD));
            assert_eq!(m.hits.iter().find(|(_,a)|a=="item:1").unwrap().0.y,hit.y+3);
        }
        // A wheel offset can start in the middle of a row without repeating
        // its title or displacing the next row's hit target.
        m.items = (0..15).map(|i|row("me",None,&format!("room{i}"),0,0)).collect();
        m.list_offset = 2;
        terminal.draw(|f| {m.begin_draw(Theme::Dark);m.draw_sidebar(f,32,29);}).unwrap();
        let first = m.hits.iter().find(|(_,a)|a=="item:0").unwrap().0;
        let second = m.hits.iter().find(|(_,a)|a=="item:1").unwrap().0;
        assert_eq!(first.height,2);
        assert_eq!(second.y, first.y+2);
    }
    #[test]
    fn chat_wrapping_prefers_words_and_preserves_unicode_and_indentation() {
        assert_eq!(wrap_text("one two three", 9), vec!["one two ", "three"]);
        for text in [
            "  code indentation and words",
            "中文测试 abc 界面",
            "averylongpathwithoutspaces",
            "line one\nline two",
        ] {
            let lines = wrap_text(text, 10);
            assert!(lines
                .iter()
                .all(|s| unicode_width::UnicodeWidthStr::width(s.as_str()) <= 10));
            assert_eq!(lines.concat(), text.replace('\n', ""));
        }
    }
    #[tokio::test]
    async fn chat_column_and_bubbles_stay_bounded_and_reply_works_at_the_message() {
        use crossterm::event::MouseEvent;
        let mut m = model();
        m.selected = row("me", None, "room", 0, 0);
        m.metadata = json!({"members":[{"principal":"u:alice"},{"principal":"u:bob"}]});
        let long = format!("LONG_START {} LONG_END", "readable text ".repeat(20));
        m.detail =
            json!({"items":[msg(0,"u:bob",&long),msg(1,"u:alice","MY_BUBBLE")],"next_cursor":null});
        for width in [24, 48, 110, 300] {
            let area = Rect::new(33, 0, width, 55);
            let mut terminal = Terminal::new(TestBackend::new(width + 33, 56)).unwrap();
            terminal
                .draw(|f| {
                    m.begin_draw(Theme::Dark);
                    m.draw_main(f, area);
                })
                .unwrap();
            assert!(m.timeline.width <= CHAT_MAX_WIDTH);
            assert_eq!(m.timeline.width, width.saturating_sub(2).min(160));
            let other = m.hits.iter().find(|(_, a)| a == "message:0").unwrap().0;
            let own = m.hits.iter().find(|(_, a)| a == "message:1").unwrap().0;
            assert_eq!(other.x, m.timeline.x);
            assert_eq!(other.width, m.timeline.width);
            assert_eq!(own.width, if m.timeline.width >= 48 { m.timeline.width * 85 / 100 } else { m.timeline.width });
            assert_eq!(own.right(), m.timeline.right());
            assert_eq!(
                m.timeline,
                Rect::new(
                    chat_column(area).x,
                    m.timeline.y,
                    chat_column(area).width,
                    m.timeline.height
                )
            );
            for (r, action) in &m.hits {
                if action.starts_with("message:")
                    || action.starts_with("reply:")
                    || action == "compose"
                {
                    assert!(
                        r.x >= m.timeline.x && r.right() <= m.timeline.right(),
                        "{action}: {r:?}"
                    );
                }
            }
            if width == 300 {
                let buffer = terminal.backend().buffer();
                let text: String = buffer.content.iter().map(|c| c.symbol.as_str()).collect();
                assert!(text.contains("LONG_START") && text.contains("LONG_END"));
                let other = m.hits.iter().find(|(_, a)| a == "message:0").unwrap().0;
                let own = m.hits.iter().find(|(_, a)| a == "message:1").unwrap().0;
                assert!(own.x > other.x);
                assert_eq!(own.right(), m.timeline.right());
                assert_ne!(buffer.get(other.x, other.y).bg, buffer.get(own.x, own.y).bg);
                let reply = m.hits.iter().find(|(_, a)| a == "reply:0").unwrap().0;
                assert!(reply.x >= other.x && reply.right() <= other.right());
                m.event(Event::Mouse(MouseEvent {
                    kind: MouseEventKind::Down(MouseButton::Right),
                    column: other.x + 1,
                    row: other.y + 1,
                    modifiers: KeyModifiers::NONE,
                }));
                assert_eq!(m.reply_to["message_id"], "m0");
                assert!(m.compose_focus);
                terminal
                    .draw(|f| {
                        m.begin_draw(Theme::Dark);
                        m.draw_main(f, area);
                    })
                    .unwrap();
                let cancel = m.hits.iter().find(|(_, a)| a == "reply.cancel").unwrap().0;
                m.event(Event::Mouse(MouseEvent {
                    kind: MouseEventKind::Down(MouseButton::Left),
                    column: cancel.x,
                    row: cancel.y,
                    modifiers: KeyModifiers::NONE,
                }));
                assert!(m.reply_to.is_null());
            }
        }
        m.selected["conversation"]["kind"] = json!("direct");
        m.metadata = json!({"members":[{"principal":"u:bob"}]});
        m.action("reply:0");
        assert!(m.reply_to.is_null());
    }
    #[tokio::test]
    async fn chat_tree_filters_fold_offline_and_preserve_rooms_under_each_agent() {
        let mut m = model();
        m.items = vec![
            row("me", None, "mine", 0, 2),
            json!({"under":{"group":"shared","agent_id":"a","agent_name":"lsu","agent_online":true},"conversation":null}),
            row("shared", Some("a"), "room", 3, 1),
            json!({"under":{"group":"private","agent_id":"offline","agent_online":false},"conversation":null}),
            row("private", Some("offline"), "private", 1, 0),
            json!({"under":{"group":"others","agent_id":"other","agent_online":true},"conversation":null}),
            row("others", Some("other"), "room", 3, 1),
        ];
        let rows = m.rows();
        assert!(rows[0].label.contains("Me (alice)"));
        assert_eq!(rows.iter().filter(|r| r.label.contains("room")).count(), 2);
        assert!(rows.iter().any(|r| r.label.contains("1 offline")));
        assert!(!rows.iter().any(|r| r.action == "fold:offline"));
        m.action("offline:private");
        assert!(m.rows().iter().any(|r| r.action == "fold:offline"));
        m.action("fold:a");
        assert!(!m.rows().iter().any(|r| r.action == "item:2"));
        m.filter = "Unread";
        assert!(!m.rows().iter().any(|r| r.label.contains("mine")));
        m.filter = "Notifications";
        assert!(m.rows().iter().any(|r| r.label.contains("mine")));
        assert!(!m.rows().iter().any(|r| r.label.trim() == "private"));
        m.filter = "All";
        m.query = "STORE BUFFER".into();
        assert!(m.rows().iter().any(|r| r.label.contains("mine")));
        m.query = "no match".into();
        assert!(m.rows().is_empty());
    }
    #[tokio::test]
    async fn private_agent_dm_has_no_compose_or_write_and_group_viewpoint_is_the_agent() {
        let mut m = model();
        m.selected = json!({"under":{"agent_id":"a"},"conversation":{"conversation_id":"dm","kind":"direct","name":"private"}});
        m.metadata = json!({"members":[{"principal":"u:bob"},{"principal":"ag:alice/lsu"}]});
        assert!(m.read_only());
        assert_eq!(m.viewpoint(), "ag:alice/lsu");
        m.event(Event::Paste("never send as my agent".into()));
        m.event(Event::Key(crossterm::event::KeyEvent::new(
            KeyCode::Enter,
            KeyModifiers::NONE,
        )));
        assert!(m.compose.is_empty());
        assert!(m.pending.is_empty());
        assert!(m.last_write.is_null());
        m.selected["conversation"]["kind"] = json!("group");
        assert!(!m.read_only());
    }
    #[tokio::test]
    async fn cards_show_viewpoint_quotes_flags_and_keep_scroll_on_new_events() {
        let mut m = model();
        m.visible = true;
        m.selected = json!({"under":{"agent_id":"a"},"conversation":{"conversation_id":"room","kind":"group","name":"room"}});
        m.metadata = json!({"members":[{"principal":"u:alice","display":"alice"},{"principal":"ag:alice/lsu","display":"lsu"}]});
        let mut messages = vec![
            msg(0, "ag:alice/lsu", "own agent viewpoint"),
            msg(1, "u:alice", "a person's message"),
        ];
        let mut reply = msg(2, "u:bob", "@alice quoted text \u{1b}]52;c;evil\u{7}");
        reply["reply_to"] = json!("m1");
        reply["flagged"] = json!(true);
        reply["delivery"] = json!({"why":"reply"});
        messages.push(reply);
        m.detail = json!({"items":messages,"next_cursor":null});
        let mut terminal = Terminal::new(TestBackend::new(110, 38)).unwrap();
        terminal
            .draw(|f| m.draw_main(f, Rect::new(0, 0, 110, 37)))
            .unwrap();
        let text: String = terminal
            .backend()
            .buffer()
            .content
            .iter()
            .map(|c| c.symbol.as_str())
            .collect();
        for expected in [
            "you · alice/lsu",
            "reply to you",
            "not answered",
            "│ u:alice: a person's message",
            "Message · Enter",
        ] {
            assert!(text.contains(expected), "missing {expected}");
        }
        assert!(!text.contains('\u{1b}'));
        assert!(!m.ack.is_empty());
        m.detail = json!({"items":(0..40).map(|i|msg(i,"u:bob",&format!("line {i}"))).collect::<Vec<_>>(),"next_cursor":null});
        terminal
            .draw(|f| m.draw_main(f, Rect::new(0, 0, 110, 37)))
            .unwrap();
        m.event(Event::Key(crossterm::event::KeyEvent::new(
            KeyCode::PageUp,
            KeyModifiers::NONE,
        )));
        let scroll = m.scroll;
        let page = json!({"items":[msg(41,"u:bob","NEW_EVENT_AT_BOTTOM")],"next_cursor":null});
        m.detail = merge_history(&m.detail, page);
        terminal
            .draw(|f| m.draw_main(f, Rect::new(0, 0, 110, 37)))
            .unwrap();
        assert_eq!(m.scroll, scroll);
        assert!(!m.follow_bottom);
        let latest = m.hits.iter().find(|(_, a)| a == "latest").unwrap().0;
        m.event(Event::Mouse(crossterm::event::MouseEvent {
            kind: MouseEventKind::Down(MouseButton::Left),
            column: latest.x,
            row: latest.y,
            modifiers: KeyModifiers::NONE,
        }));
        terminal
            .draw(|f| m.draw_main(f, Rect::new(0, 0, 110, 37)))
            .unwrap();
        assert!(m.follow_bottom);
    }
}
