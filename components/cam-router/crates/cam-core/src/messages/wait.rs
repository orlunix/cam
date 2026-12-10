//! Source-compatible reply extraction/stability, independent of terminal I/O.
use crate::adapter::Pattern;
use serde_json::Value;
use std::sync::OnceLock;

pub fn policy() -> &'static Value {
    static POLICY: OnceLock<Value> = OnceLock::new();
    POLICY.get_or_init(|| {
        serde_json::from_str(include_str!("../../assets/message-policy.json"))
            .expect("embedded message policy")
    })
}
fn pattern(key: &str, ignore_case: bool) -> &'static regex::Regex {
    static BUSY: OnceLock<regex::Regex> = OnceLock::new();
    static RULE: OnceLock<regex::Regex> = OnceLock::new();
    static STATUS: OnceLock<regex::Regex> = OnceLock::new();
    let slot = match key {
        "_MSG_GENERIC_BUSY_RE" => &BUSY,
        "_MSG_HRULE_RE" => &RULE,
        _ => &STATUS,
    };
    slot.get_or_init(|| {
        regex::RegexBuilder::new(policy()[key].as_str().unwrap())
            .case_insensitive(ignore_case)
            .build()
            .unwrap()
    })
}
pub fn extract(screen: &str, anchor: &str) -> Option<String> {
    let lines = screen.lines().collect::<Vec<_>>();
    let index = lines.iter().position(|line| line.contains(anchor))?;
    let mut body = lines[index + 1..].to_vec();
    while let Some(raw) = body.last() {
        let text = raw.trim();
        let trim = text.is_empty()
            || ["❯", "›", ">"].contains(&text)
            || text.starts_with(['❯', '›'])
            || [
                "for shortcuts",
                "esc to interrupt",
                "context left",
                "Press enter to continue",
            ]
            .iter()
            .any(|s| text.contains(s))
            || pattern("_MSG_HRULE_RE", false).is_match(text)
            || pattern("_MSG_STATUS_BAR_RE", false).is_match(raw);
        if !trim {
            break;
        }
        body.pop();
    }
    Some(body.join("\n").trim_end().to_owned())
}
pub struct Stability {
    pub anchor: String,
    anchors: Vec<String>,
    pub saw_marker: bool,
    pub full: bool,
    pub initial_full_tried: bool,
    last_reply: Option<String>,
    reply_hash: Option<String>,
    reply_count: usize,
    screen_hash: Option<String>,
    screen_count: usize,
    stable_for: usize,
}
impl Stability {
    pub fn new(id: &str) -> Self {
        Self {
            anchor: format!("[camc msg#{id}]:"),
            anchors: vec![format!("[camc msg#{id}]:")],
            saw_marker: false,
            full: false,
            initial_full_tried: false,
            last_reply: None,
            reply_hash: None,
            reply_count: 0,
            screen_hash: None,
            screen_count: 0,
            stable_for: policy()["_msg_wait_loop.stable_for"].as_u64().unwrap() as usize,
        }
    }
    pub fn with_ids(id: &str, ids: &super::ledger::MessageIds) -> Self {
        let mut model = Self::new(id);
        model.anchors = ids.references(id).iter()
            .map(|reference| format!("[camc msg#{reference}]:")).collect();
        model
    }
    fn matching_anchor<'a>(&'a self, screen: &str) -> Option<&'a str> {
        self.anchors.iter().find(|anchor| screen.contains(anchor.as_str()))
            .map(String::as_str)
    }
    pub fn needs_full(&mut self, screen: &str) -> bool {
        if !screen.is_empty()
            && self.matching_anchor(screen).is_none()
            && !self.full
            && (self.saw_marker || !self.initial_full_tried)
        {
            self.initial_full_tried = true;
            true
        } else {
            false
        }
    }
    pub fn observe(
        &mut self,
        screen: &str,
        full: Option<&str>,
        busy: Option<&Pattern>,
    ) -> Option<String> {
        let mut screen = screen;
        if let Some(full) = full {
            if !full.is_empty() && self.matching_anchor(full).is_some() {
                self.full = true;
                screen = full;
            } else if !full.is_empty() {
                screen = full;
            }
        }
        if screen.is_empty() || self.matching_anchor(screen).is_none() {
            if self.saw_marker && self.last_reply.is_some() {
                let hash = format!("{:x}", md5::compute(screen.as_bytes()));
                if self.screen_hash.as_deref() == Some(&hash) {
                    self.screen_count += 1;
                } else {
                    self.screen_count = 0;
                    self.screen_hash = Some(hash);
                }
                if self.screen_count >= self.stable_for {
                    return self.last_reply.clone();
                }
            }
            if !screen.is_empty() {
                self.reply_count = 0;
                self.reply_hash = None;
            }
            return None;
        }
        self.saw_marker = true;
        self.screen_hash = None;
        self.screen_count = 0;
        let reply = extract(screen, self.matching_anchor(screen)?)?;
        if reply.is_empty() {
            return None;
        }
        self.last_reply = Some(reply.clone());
        let lines = screen.lines().collect::<Vec<_>>();
        let tail = lines[lines.len().saturating_sub(40)..].join("\n");
        if pattern("_MSG_GENERIC_BUSY_RE", true).is_match(&tail)
            || busy.map(|b| b.matches(&tail)).unwrap_or(false)
        {
            self.reply_count = 0;
            self.reply_hash = None;
            return None;
        }
        let hash = format!("{:x}", md5::compute(reply.as_bytes()));
        if self.reply_hash.as_deref() == Some(&hash) {
            self.reply_count += 1;
        } else {
            self.reply_count = 0;
            self.reply_hash = Some(hash);
        }
        (self.reply_count >= self.stable_for).then_some(reply)
    }
}
