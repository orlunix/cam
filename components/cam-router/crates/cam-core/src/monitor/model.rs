use crate::{
    adapter::{Adapter, ConfirmRule},
    detection,
};
use serde::Serialize;
use serde_json::{json, Value};
use std::sync::OnceLock;

pub fn normalize_screen(text: &str) -> String {
    static ANSI: OnceLock<regex::Regex> = OnceLock::new();
    let body = text.rsplit_once('\n').map(|(body, _)| body).unwrap_or(text);
    let clean = ANSI
        .get_or_init(|| regex::Regex::new(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07").unwrap())
        .replace_all(body, "");
    clean.chars().filter(|ch| matches!(*ch,'\n'|'\t'|' '..='~'|'\u{4e00}'..='\u{9fff}'|'\u{3400}'..='\u{4dbf}'|'\u{3000}'..='\u{303f}'|'\u{ff00}'..='\u{ffef}')).collect()
}
pub fn hashes(text: &str) -> (String, String) {
    let normalized = normalize_screen(text);
    let digits = normalized
        .chars()
        .filter(|c| !c.is_ascii_digit())
        .collect::<String>();
    (
        format!("{:x}", md5::compute(normalized.as_bytes()))[..8].into(),
        format!("{:x}", md5::compute(digits.as_bytes()))[..8].into(),
    )
}
fn tail(output: &str, n: usize) -> String {
    let rows = output
        .lines()
        .filter(|s| !s.trim().is_empty())
        .collect::<Vec<_>>();
    rows[rows.len().saturating_sub(n)..].join("\n")
}
fn active_cursor(output: &str) -> Option<&str> {
    output
        .lines()
        .rev()
        .filter(|s| !s.trim().is_empty())
        .take(4)
        .find(|s| {
            let mut c = s.trim_start().chars();
            matches!(c.next(), Some('❯' | '›' | '→' | '>'))
                && c.next().map(char::is_whitespace).unwrap_or(true)
        })
}
#[derive(Clone, Debug, Serialize)]
pub struct Feedback {
    pub kind: cam_json::UnixText,
    pub text: cam_json::UnixText,
    pub baseline_hash0: Option<String>,
    pub baseline_hash1: Option<String>,
    pub baseline_at: Option<f64>,
    pub attempts: usize,
    pub next_at: f64,
    #[serde(flatten)]
    pub extra: std::collections::BTreeMap<cam_json::UnixText, cam_json::UnixValue>,
}
impl Feedback {
    /// Read known keys without feeding extension values back through a generic
    /// serde visitor: literal reserved keys and large numbers must stay data.
    pub fn from_value(value: &impl Serialize) -> Option<Self> {
        let value = cam_json::UnixValue::from_serialize(value).ok()?;
        let mut extra = value.as_object()?.clone();
        let string = |value: Option<cam_json::UnixValue>| match value {
            Some(cam_json::UnixValue::String(s)) => s.as_str().map(str::to_owned),
            _ => None,
        };
        let text = |value: Option<cam_json::UnixValue>| match value {
            Some(cam_json::UnixValue::String(value)) => value,
            _ => cam_json::UnixText::from(""),
        };
        Some(Self {
            kind: text(extra.remove(b"kind".as_slice())),
            text: text(extra.remove(b"text".as_slice())),
            baseline_hash0: string(extra.remove(b"baseline_hash0".as_slice())),
            baseline_hash1: string(extra.remove(b"baseline_hash1".as_slice())),
            baseline_at: extra
                .remove(b"baseline_at".as_slice())
                .and_then(|v| v.as_f64()),
            attempts: extra
                .remove(b"attempts".as_slice())
                .and_then(|v| v.as_u64())
                .and_then(|n| usize::try_from(n).ok())
                .unwrap_or(0),
            next_at: extra
                .remove(b"next_at".as_slice())
                .and_then(|v| v.as_f64())
                .unwrap_or(0.0),
            extra,
        })
    }
}
#[derive(Clone, Debug, Serialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Action {
    Update { fields: cam_json::UnixValue },
    Event { name: String, detail: Value },
    Send { text: String, enter: bool },
    Key { key: String },
    Submit { text: String, delay: f64 },
    Halt { sleep: f64 },
}
pub struct Model {
    pub last_change: f64,
    pub last_change_hash1: f64,
    pub prev_hash: String,
    pub prev_hash1: String,
    pub last_confirm: f64,
    pub last_confirm_hash: String,
    pub current_state: Option<String>,
    pub idle: bool,
    pub initializing: bool,
    pub boot_deadline: f64,
    pub prompt_sent: bool,
    pub feedback: Option<Feedback>,
    pub feedback_store_check: f64,
}
impl Model {
    pub fn new(now: f64, initializing: bool, boot_wait: f64) -> Self {
        Self {
            last_change: now,
            last_change_hash1: now,
            prev_hash: String::new(),
            prev_hash1: String::new(),
            last_confirm: 0.0,
            last_confirm_hash: String::new(),
            current_state: None,
            idle: false,
            initializing,
            boot_deadline: now + boot_wait,
            prompt_sent: false,
            feedback: None,
            feedback_store_check: 0.0,
        }
    }
    pub fn prompt_accepted(&mut self, phase: &str) -> Vec<Action> {
        self.prompt_sent = true;
        self.initializing = false;
        vec![
            Action::Update {
                fields: cam_json::unix_json!({"state":"running","phase":"started"}),
            },
            Action::Event {
                name: "boot_ready".into(),
                detail: json!({"prompt_sent":true,"phase":phase}),
            },
        ]
    }
    pub fn tick(
        &mut self,
        output: &str,
        flag: Option<u8>,
        now: f64,
        adapter: &Adapter,
        boot: Option<&Adapter>,
        auto_confirm: bool,
        prompt: &str,
        waiting_for_launcher: bool,
    ) -> Vec<Action> {
        let (h0, h1) = hashes(output);
        let changed = h0 != self.prev_hash;
        self.prev_hash = h0.clone();
        if h1 != self.prev_hash1 {
            self.last_change_hash1 = now;
            self.prev_hash1 = h1.clone();
        }
        if output.trim().is_empty() {
            return Vec::new();
        }
        let tail = tail(output, 5);
        let busy = adapter
            .busy
            .as_ref()
            .map(|p| p.matches(&tail))
            .unwrap_or(false);
        let done = adapter
            .done
            .as_ref()
            .map(|p| p.matches(&tail))
            .unwrap_or(false);
        let bare = tail.lines().any(|s| ["❯", ">", "›"].contains(&s.trim()));
        let visible = if self.initializing {
            detection::ready_for_boot(output, boot, adapter, None, flag)
        } else {
            detection::ready(output, adapter, None, flag)
        };
        // Snapshot stability precedes phase A/B/C, matching the original
        // pipeline; actions share a single observation for this cycle.
        let idle_for = now - self.last_change;
        let idle_h1 = now - self.last_change_hash1;
        if busy {
            self.last_change = now;
            self.idle = false;
        }
        if auto_confirm
            && now - self.last_confirm >= adapter.number("monitor", "confirm_cooldown", 5.0)
        {
            let flag_supported = adapter.boolean("adapter", "cursor_flag_support", true)
                && (!self.initializing
                    || boot
                        .map(|b| b.boolean("adapter", "cursor_flag_support", true))
                        .unwrap_or(true));
            let boot_rule = |text: &str| {
                boot.and_then(|b| detection::confirm(text, b, true, None).map(|rule| (rule, b)))
                    .or_else(|| {
                        detection::confirm(text, adapter, true, None).map(|rule| (rule, adapter))
                    })
            };
            let rule = if flag_supported && flag != Some(0) {
                if self.initializing {
                    active_cursor(output).and_then(boot_rule)
                } else {
                    None
                }
            } else if self.initializing {
                boot_rule(output)
            } else {
                detection::confirm(output, adapter, false, flag).map(|rule| (rule, adapter))
            };
            if let Some((rule, cfg)) =
                rule.filter(|_| h1.is_empty() || h1 != self.last_confirm_hash)
            {
                return self.confirmed(rule, now, &h1, adapter, boot, cfg);
            }
        }
        let mut actions = Vec::new();
        if !self.initializing {
            if changed || busy {
                self.last_change = now;
                self.idle = false;
                if self.current_state.as_deref() != Some("running") {
                    actions.push(Action::Event {
                        name: "state_change".into(),
                        detail: json!({"from":self.current_state,"to":"running"}),
                    });
                    self.current_state = Some("running".into());
                    actions.push(Action::Update {
                        fields: cam_json::unix_json!({"state":"running","phase":"started"}),
                    });
                }
            }
            let threshold = if done && bare {
                5.0
            } else {
                adapter.number("monitor", "idle_stable_seconds", 60.0)
            };
            if !self.idle && idle_for >= threshold && visible {
                self.idle = true;
                self.current_state = Some("idle".into());
                actions.push(Action::Event {
                    name: "idle_confirmed".into(),
                    detail: json!({"idle_for":idle_for}),
                });
                actions.push(Action::Update {
                    fields: cam_json::unix_json!({"state":"idle","phase":"started"}),
                });
            }
        }
        if self.initializing && !self.prompt_sent && !waiting_for_launcher {
            if now > self.boot_deadline {
                self.initializing = false;
                self.prompt_sent = true;
                actions.push(Action::Update {fields:cam_json::unix_json!({"status":"dead","state":"failed","exit_reason":format!("Tool startup timed out before readiness ({:.0}s)",boot.unwrap_or(adapter).number("launch","startup_wait",2.0))})});
            } else if busy || detection::ready_for_boot(output, boot, adapter, Some(idle_for), flag)
            {
                if !prompt.trim().is_empty()
                    && adapter.boolean("launch", "prompt_after_launch", false)
                {
                    let cfg = boot.unwrap_or(adapter);
                    let delay = cfg.number("launch", "prompt_submit_delay", 0.0);
                    actions.push(Action::Submit {
                        text: prompt.trim().into(),
                        delay: if delay == 0.0 { 0.5 } else { delay },
                    });
                } else {
                    self.prompt_sent = true;
                    self.initializing = false;
                    let state = if busy { "running" } else { "idle" };
                    actions.push(Action::Update {
                        fields: cam_json::unix_json!({"state":state,"phase":"started"}),
                    });
                    actions.push(Action::Event {
                        name: "boot_ready".into(),
                        detail: json!({"prompt_sent":false}),
                    });
                }
            }
        }
        actions.extend(self.fallback(&h0, &h1, visible, flag, idle_for, idle_h1, now, adapter));
        actions
    }
    fn confirmed(
        &mut self,
        rule: &ConfirmRule,
        now: f64,
        hash1: &str,
        adapter: &Adapter,
        boot: Option<&Adapter>,
        cfg: &Adapter,
    ) -> Vec<Action> {
        let mut actions = Vec::new();
        if rule.response == "BTab" {
            actions.push(Action::Key { key: "BTab".into() });
        } else if !rule.response.is_empty() {
            actions.push(Action::Send {
                text: rule.response.clone(),
                enter: rule.enter,
            });
        } else if rule.enter {
            actions.push(Action::Key {
                key: "Enter".into(),
            });
        }
        self.last_confirm = now;
        self.last_confirm_hash = hash1.into();
        self.idle = false;
        if self.initializing {
            self.boot_deadline = self.boot_deadline.max(
                now + boot
                    .unwrap_or(adapter)
                    .number("launch", "startup_wait", 2.0)
                    .max(60.0),
            );
        }
        self.feedback = Some(Feedback {
            kind: "confirm".into(),
            text: rule.response.clone().into(),
            baseline_hash0: None,
            baseline_hash1: None,
            baseline_at: None,
            attempts: 0,
            next_at: now + 60.0,
            extra: Default::default(),
        });
        actions.push(Action::Event {name:"auto_confirm".into(),detail:json!({"pattern":rule.pattern.source,"response":rule.response,"initializing":self.initializing})});
        actions.push(Action::Halt {
            sleep: cfg.number("monitor", "confirm_sleep", 0.5),
        });
        actions
    }
    fn fallback(
        &mut self,
        h0: &str,
        h1: &str,
        visible: bool,
        flag: Option<u8>,
        stable: f64,
        stable_h1: f64,
        now: f64,
        adapter: &Adapter,
    ) -> Vec<Action> {
        if adapter.boolean("adapter", "cursor_flag_support", true) && flag != Some(0) {
            return Vec::new();
        }
        let state = match self.feedback.as_mut() {
            Some(v) => v,
            None => return Vec::new(),
        };
        if state.baseline_hash0.is_none() && state.baseline_hash1.is_none() {
            state.baseline_hash0 = Some(h0.into());
            state.baseline_hash1 = Some(h1.into());
            state.baseline_at = Some(now);
            state.attempts = 0;
            state.next_at = now + 60.0;
            return Vec::new();
        }
        if state.baseline_hash0.as_deref() != Some(h0)
            || state.baseline_hash1.as_deref() != Some(h1)
            || (state.kind.as_str() == Some("message") && !visible)
            || (state.kind.as_str() == Some("confirm") && visible)
        {
            let clear = state.kind.as_str() == Some("message");
            self.feedback = None;
            return if clear {
                vec![Action::Update {
                    fields: cam_json::unix_json!({"screen_fallback":null}),
                }]
            } else {
                Vec::new()
            };
        }
        let waits = [60.0, 120.0, 300.0];
        let attempt = state.attempts;
        let wait = waits[attempt.min(2)];
        if attempt >= 3 || now < state.next_at || stable < wait || stable_h1 < wait {
            return Vec::new();
        }
        let key = if state.text.as_str() == Some("BTab") {
            "BTab"
        } else {
            "Enter"
        };
        let mut actions = vec![Action::Key { key: key.into() }];
        state.attempts += 1;
        let persisted = state.kind.as_str() == Some("message");
        if state.attempts >= 3 {
            self.feedback = None;
        } else {
            state.next_at = now + waits[state.attempts];
            state.baseline_at = Some(now);
        }
        if persisted {
            actions.push(Action::Update {
                fields: cam_json::unix_json!({"screen_fallback":self.feedback}),
            });
        }
        actions.push(Action::Halt {
            sleep: adapter.number("monitor", "confirm_sleep", 0.5),
        });
        actions
    }
}
