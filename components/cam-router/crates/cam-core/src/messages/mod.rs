//! Local message delivery, durable threads/mailboxes and reply observation.
//! Transport routing is separate; these methods never choose a remote Node.
pub mod ledger;
pub mod wait;
use crate::{
    adapter::Adapter,
    info, management, monitor,
    paths::CamPaths,
    process,
    record::AgentRecord,
    runtime::{Environment, Runtime},
    store::AgentStore,
    terminal::Tmux,
    Error, Result,
};
use ledger::{sequence, string, Ledger};
use serde_json::{json, Value};
use std::{path::PathBuf, time::Duration};

fn invalid(text: impl Into<String>) -> Error {
    Error::InvalidInput(text.into())
}
pub fn clean(text: &str) -> String {
    text.replace(['\r', '\n'], " ")
        .replace(']', ")")
        .trim()
        .to_owned()
}
fn prefix(identity: Option<&Value>, side: &str) -> String {
    let identity = match identity {
        Some(value) => value,
        None => return String::new(),
    };
    let name = clean(string(identity, &format!("{side}_name")));
    let id = clean(string(identity, &format!("{side}_id")));
    let role = if side == "sender" { "from" } else { "to" };
    if !name.is_empty() && !id.is_empty() {
        format!("[{role}:{name}#{id}]")
    } else if !name.is_empty() {
        format!("[{role}:{name}]")
    } else if !id.is_empty() {
        format!("[{role}:#{id}]")
    } else {
        String::new()
    }
}
pub fn identity(record: &AgentRecord, side: &str) -> Value {
    let id = clean(record.id().unwrap_or(""));
    let name = clean(if record.name().is_empty() {
        &id
    } else {
        record.name()
    });
    let mut result = json!({});
    result[format!("{side}_id")] = json!(id);
    result[format!("{side}_name")] = json!(name);
    result[format!("{side}_tmux_session")] = json!(clean(
        record
            .session_field("tmux_session")
            .and_then(|value| value.as_str())
            .unwrap_or("")
    ));
    result
}
pub struct Target {
    pub record: Option<AgentRecord>,
    pub tmux: Tmux,
    pub adapter: Option<Adapter>,
}
impl Target {
    pub fn address(&self) -> Option<Value> {
        self.record.as_ref().map(|r| identity(r, "target"))
    }
    fn submit_delay(&self) -> f64 {
        self.adapter
            .as_ref()
            .map(|a| a.number("launch", "prompt_submit_delay", 0.0))
            .filter(|v| v.is_finite() && *v > 0.0)
            .unwrap_or_else(|| {
                wait::policy()["_MSG_SUBMIT_DELAY_DEFAULT"]
                    .as_f64()
                    .unwrap()
            })
    }
}
pub struct Engine<'a> {
    pub paths: &'a CamPaths,
    pub env: &'a Environment,
    pub ledger: Ledger,
}
pub struct Receipt {
    pub id: String,
    pub target: Target,
    pub sender: Option<Value>,
}
pub struct Reply {
    pub text: Option<String>,
    pub status: &'static str,
}
impl<'a> Engine<'a> {
    /// Deliver an authenticated Server envelope under the caller's thread lock.
    /// Its wire ID/sender are authoritative; never invent a second local ID.
    pub async fn inject_addressed(&self, target: &Target, message: &Value) -> Result<()> {
        let id = string(message, "message_id");
        let thread = message["thread_id"].as_str().unwrap_or(id);
        let args = &message["payload"]["args"];
        let text = string(args, "text");
        let sender = json!({"sender_id":message["source"]["agent_id"].as_str().unwrap_or(""),"sender_name":message["source"]["name"].as_str().unwrap_or("")});
        let address = target.address();
        let prior = self
            .ledger
            .turns(thread)
            .into_iter()
            .find(|turn| turn["message_id"] == id);
        let seq = prior
            .as_ref()
            .and_then(|turn| turn["seq"].as_i64())
            .unwrap_or_else(|| self.ledger.next_seq(thread));
        let to_id = address
            .as_ref()
            .map(|a| string(a, "target_id"))
            .unwrap_or("");
        let to_name = address
            .as_ref()
            .map(|a| string(a, "target_name"))
            .unwrap_or("");
        let mailbox = if to_id.is_empty() {
            format!("session:{}", target.tmux.session)
        } else {
            format!("agent:{to_id}")
        };
        let mut sent = json!({"msg_id":thread,"message_id":id,"text":text,"to":message["target"]["agent_id"],"tmux_session":target.tmux.session,"status":"sent","expect_reply":true,"timeout_s":args.get("timeout").cloned().unwrap_or(json!(600))});
        for value in [Some(&sender), address.as_ref()].into_iter().flatten() {
            sent.as_object_mut()
                .unwrap()
                .extend(value.as_object().unwrap().clone());
        }
        let mut ids = self.ledger.ids()?;
        ids.insert(id);
        ids.insert(thread);
        if let Some(reply) = message["reply_to"].as_str() {
            ids.insert(reply);
        }
        let display = ids.short(thread);
        let mut prefixes = prefix(Some(&sender), "sender") + &prefix(address.as_ref(), "target");
        if let Some(reply) = message["reply_to"].as_str().filter(|s| !s.is_empty()) {
            sent["reply_to"] = json!(reply);
            prefixes.push_str(&format!("[reply_to:{}]", clean(&ids.short(reply))));
        }
        let mut rows = vec![sent];
        if prior.is_none() {
            rows.push(json!({"record":"turn","schema":"camc-msg/1","msg_id":thread,"seq":seq,"message_id":id,"reply_to":message.get("reply_to"),"kind":"message","from_id":sender["sender_id"],"from_name":sender["sender_name"],"to_id":to_id,"to_name":to_name,"text":text}));
        }
        rows.push(json!({"record":"delivery","schema":"camc-msg/1","msg_id":thread,"seq":seq,"mailbox_id":mailbox,"to_id":to_id,"to_name":to_name}));
        self.ledger.append(rows)?;
        let body = format!(
            "{}{}",
            text,
            wait::policy()["_MSG_REPLY_INSTRUCTION"]
                .as_str()
                .unwrap()
                .replace("%s", &ids.short(id))
        );
        let wire = if prefixes.is_empty() {
            body
        } else {
            format!("{prefixes} {body}")
        };
        let delivered = self
            .notify(target, &format!("[camc msg#{display}]: {wire}"), thread)
            .await
            .is_ok();
        self.ledger.append([
            json!({"msg_id":thread,"status":if delivered{"delivered"}else{"deliver_failed"}}),
        ])?;
        if !delivered {
            return Err(invalid(
                "terminal notification failed; mailbox record may exist",
            ));
        }
        Ok(())
    }
    pub fn new(paths: &'a CamPaths, env: &'a Environment) -> Self {
        Self {
            paths,
            env,
            ledger: Ledger::new(paths),
        }
    }
    pub fn target(&self, label: &str) -> Result<Target> {
        let record = AgentStore::new(self.paths.agents()).get(label)?;
        if record.is_none() && label.contains(':') {
            return Err(invalid("Remote target requires message routing"));
        }
        if let Some(record) = &record {
            if !info::same_host(record.text("hostname"), &info::hostname()?) {
                return Err(invalid(
                    "Target belongs to another Node; use CAM Server routing",
                ));
            }
        }
        let session = record
            .as_ref()
            .map(|r| {
                r.session_field("tmux_session")
                    .and_then(|value| value.as_str())
                    .unwrap_or("")
            })
            .unwrap_or(label);
        if session.is_empty() {
            return Err(invalid(format!("target '{label}' has no tmux session")));
        }
        let binary = Runtime::explicit(self.env.clone(), "/bin/sh".into())
            .resolve("tmux")
            .unwrap_or_else(|| PathBuf::from("/bin/tmux"));
        let tmux = Tmux::for_record(record.as_ref(), self.paths, session, binary)?;
        let adapter = record
            .as_ref()
            .and_then(|r| r.task_field("tool"))
            .and_then(|value| value.as_str())
            .and_then(|tool| {
                Adapter::load(tool, &self.paths.cam_dir.join("configs"), false)
                    .ok()
                    .flatten()
            });
        Ok(Target {
            record,
            tmux,
            adapter,
        })
    }
    pub async fn sender(&self) -> Option<Value> {
        let tmux = self.env.get_str("TMUX").unwrap_or("");
        let pane = self.env.get_str("TMUX_PANE").unwrap_or("");
        if tmux.is_empty() && pane.is_empty() {
            return None;
        }
        let program = Runtime::explicit(self.env.clone(), "/bin/sh".into())
            .resolve("tmux")
            .unwrap_or_else(|| "/bin/tmux".into());
        let mut args = vec!["-u".into()];
        if !tmux.is_empty() {
            args.extend(["-S".into(), tmux.split(',').next()?.into()]);
        }
        args.extend(["display-message".into(), "-p".into()]);
        if !pane.is_empty() {
            args.extend(["-t".into(), pane.into()]);
        }
        args.push("#{session_name}".into());
        let out = process::run(&program, &args, Duration::from_secs(2))
            .await
            .ok()
            .filter(|o| o.success)?;
        let session = out.stdout.trim().lines().last()?.trim();
        let record = AgentStore::new(self.paths.agents()).get(session).ok()??;
        Some(identity(&record, "sender"))
    }
    pub fn mailbox_for(&self, label: &str) -> Result<Vec<String>> {
        match AgentStore::new(self.paths.agents()).get(label)? {
            Some(record) => Ok(mailboxes(&identity(&record, "sender"))),
            None => Ok(vec![
                format!("agent:{label}"),
                format!("session:{label}"),
                format!("label:{label}"),
            ]),
        }
    }
    pub async fn notify(&self, target: &Target, payload: &str, id: &str) -> Result<()> {
        target.tmux.send(payload, false).await?;
        let delay = target.submit_delay();
        let fast = delay.min(wait::policy()["fast_submit_delay"].as_f64().unwrap());
        if fast > 0.0 {
            tokio::time::sleep(Duration::from_secs_f64(fast)).await;
        }
        target.tmux.key("Enter").await?;
        if delay > fast {
            tokio::time::sleep(Duration::from_secs_f64(delay - fast)).await;
            target.tmux.key("Enter").await?;
        }
        if let Some(record) = &target.record {
            let output = target.tmux.capture(0, false).await.unwrap_or_default();
            let (hash0, hash1) = monitor::model::hashes(&output);
            let now = chrono::Utc::now().timestamp_millis() as f64 / 1000.0;
            let store = AgentStore::new(self.paths.agents());
            let _=store.transaction(|records| {
                if let Some(current)=records.iter_mut().find(|r|management::same_launch(r,record) && r.text("status")==Some("alive")) {
                    current.merge_unix(cam_json::unix_json!({"screen_fallback":{"kind":"message","msg_id":id,"session":target.tmux.session,"created_at":now,"baseline_at":now,"baseline_hash0":hash0,"baseline_hash1":hash1,"attempts":0}}).as_object().unwrap());
                }Ok(())
            });
        }
        Ok(())
    }
    pub async fn send(
        &self,
        label: &str,
        text: &str,
        timeout: i64,
        expect_reply: bool,
    ) -> Result<Receipt> {
        let target = self.target(label)?;
        let sender = self.sender().await;
        let address = target.address();
        let id = uuid::Uuid::new_v4().simple().to_string();
        let _thread = self.ledger.thread_lock(&id).await?;
        let mut ids = self.ledger.ids()?;
        ids.insert(&id);
        let display = ids.short(&id);
        let mut sent = json!({"msg_id":id,"to":label,"tmux_session":target.tmux.session,"text":text,"status":"sent","timeout_s":timeout});
        if expect_reply {
            sent["expect_reply"] = json!(true);
        }
        for value in [sender.as_ref(), address.as_ref()].into_iter().flatten() {
            sent.as_object_mut()
                .unwrap()
                .extend(value.as_object().unwrap().clone());
        }
        let mailbox = address
            .as_ref()
            .map(|a| string(a, "target_id"))
            .filter(|s| !s.is_empty())
            .map(|id| format!("agent:{id}"))
            .unwrap_or_else(|| format!("session:{}", target.tmux.session));
        self.ledger.append([sent,json!({"record":"turn","schema":"camc-msg/1","msg_id":id,"seq":1,"kind":"message","from_id":sender.as_ref().map(|s|string(s,"sender_id")).unwrap_or(""),"from_name":sender.as_ref().map(|s|string(s,"sender_name")).unwrap_or(""),"to_id":address.as_ref().map(|s|string(s,"target_id")).unwrap_or(""),"to_name":address.as_ref().map(|s|string(s,"target_name")).unwrap_or(""),"text":text}),json!({"record":"delivery","schema":"camc-msg/1","msg_id":id,"seq":1,"mailbox_id":mailbox,"to_id":address.as_ref().map(|s|string(s,"target_id")).unwrap_or(""),"to_name":address.as_ref().map(|s|string(s,"target_name")).unwrap_or("")})])?;
        let prefixes = prefix(sender.as_ref(), "sender") + &prefix(address.as_ref(), "target");
        let mut body = text.to_owned();
        if expect_reply {
            body.push_str(
                &wait::policy()["_MSG_REPLY_INSTRUCTION"]
                    .as_str()
                    .unwrap()
                    .replace("%s", &display),
            );
        }
        let wire = if prefixes.is_empty() {
            body
        } else {
            format!("{prefixes} {body}")
        };
        let delivered = self
            .notify(&target, &format!("[camc msg#{display}]: {wire}"), &id)
            .await
            .is_ok();
        let _ = self.ledger.append([
            json!({"msg_id":id,"status":if delivered {"delivered"}else{"deliver_failed"}}),
        ]);
        if !delivered {
            return Err(invalid(format!("failed to deliver to '{label}'")));
        }
        Ok(Receipt { id, target, sender })
    }
    pub async fn wait(
        &self,
        id: &str,
        target: Option<&Target>,
        timeout: i64,
        expect_reply: bool,
    ) -> Reply {
        let deadline = tokio::time::Instant::now() + Duration::from_secs(timeout as u64);
        let mut model = wait::Stability::new(id);
        if let Ok(ids) = self.ledger.ids() {
            model = wait::Stability::with_ids(id, &ids);
        }
        while tokio::time::Instant::now() < deadline {
            if process::check_cancelled().is_err() {
                break;
            }
            if expect_reply {
                if let Some(text) = self.ledger.replied(id) {
                    return Reply {
                        text: Some(text),
                        status: "replied",
                    };
                }
            } else if let Some(target) = target {
                let screen = target
                    .tmux
                    .capture(if model.full { 0 } else { 500 }, false)
                    .await
                    .unwrap_or_default();
                let full = if model.needs_full(&screen) {
                    Some(target.tmux.capture(0, false).await.unwrap_or_default())
                } else {
                    None
                };
                if let Some(text) = model.observe(
                    &screen,
                    full.as_deref(),
                    target.adapter.as_ref().and_then(|a| a.busy.as_ref()),
                ) {
                    return Reply {
                        text: Some(text),
                        status: "replied",
                    };
                }
            }
            let delay = wait::policy()[if expect_reply {
                "_msg_wait_ledger.poll"
            } else {
                "_msg_wait_loop.poll"
            }]
            .as_f64()
            .unwrap();
            tokio::time::sleep(Duration::from_secs_f64(delay)).await;
        }
        Reply {
            text: None,
            status: if expect_reply {
                "reply_not_recorded"
            } else if model.saw_marker {
                "reply_not_stable"
            } else {
                "no_marker"
            },
        }
    }
    pub async fn finish(&self, id: &str, reply: &Reply, timeout: i64) -> Result<()> {
        let _lock = self.ledger.thread_lock(id).await?;
        if reply.status != "replied" {
            return self.ledger.append([json!({"msg_id":id,"status":"timeout","reason":match reply.status {"reply_not_stable"=>"reply not stable","reply_not_recorded"=>"no reply recorded",_=>"no marker seen"},"elapsed_s":timeout})]);
        }
        let text = reply.text.as_deref().unwrap_or("");
        if self.ledger.replied(id).is_none() {
            self.ledger
                .append([json!({"msg_id":id,"status":"replied","reply":text})])?;
        }
        if let Some(sent) = self.ledger.sent(id) {
            let turns = self.ledger.turns(id);
            if turns.is_empty() || turns.iter().all(|r| sequence(&r["seq"]) == 1) {
                let seq = if turns.is_empty() {
                    2
                } else {
                    self.ledger.next_seq(id)
                };
                let sender = json!({"sender_id":sent.get("sender_id"),"sender_name":sent.get("sender_name"),"sender_tmux_session":sent.get("sender_tmux_session")});
                let mailbox = mailboxes(&sender)
                    .into_iter()
                    .next()
                    .unwrap_or_else(|| "label:unknown".into());
                self.ledger.append([json!({"record":"turn","schema":"camc-msg/1","msg_id":id,"seq":seq,"kind":"message","from_id":string(&sent,"target_id"),"from_name":string(&sent,"target_name"),"to_id":string(&sent,"sender_id"),"to_name":string(&sent,"sender_name"),"text":text}),json!({"record":"delivery","schema":"camc-msg/1","msg_id":id,"seq":seq,"mailbox_id":mailbox,"to_id":string(&sent,"sender_id"),"to_name":string(&sent,"sender_name")})])?;
            }
        }
        Ok(())
    }
    pub async fn reply(&self, id: &str, text: &str) -> Result<(i64, String, bool)> {
        let sender = self.sender().await;
        let _lock = self.ledger.thread_lock(id).await?;
        let display = self.ledger.ids()?.short(id);
        let sent = self.ledger.sent(id);
        let turns = self.ledger.turns(id);
        if sent.is_none() && turns.is_empty() {
            return Err(invalid(format!(
                "no sent record for '{id}' — nothing to reply to"
            )));
        }
        let recipient = if let Some(last) = turns.last() {
            let current = sender.as_ref().unwrap_or(&Value::Null);
            // IDs identify the party even when both agents have the same
            // display name. Names are a fallback for legacy turns without IDs.
            let from = if !string(current, "sender_id").is_empty()
                && !string(last, "from_id").is_empty()
            {
                current["sender_id"] == last["from_id"]
            } else {
                !string(current, "sender_name").is_empty()
                    && current["sender_name"] == last["from_name"]
            };
            json!({"id":last[if from{"to_id"}else{"from_id"}],"name":last[if from{"to_name"}else{"from_name"}],"session":""})
        } else {
            let sent = sent.as_ref().unwrap();
            json!({"id":sent.get("sender_id"),"name":sent.get("sender_name"),"session":sent.get("sender_tmux_session")})
        };
        let mut target = None;
        for key in ["id", "session", "name"] {
            let label = string(&recipient, key);
            if !label.is_empty() {
                if let Ok(found) = self.target(label) {
                    target = Some(found);
                    break;
                }
            }
        }
        let mailbox = if !string(&recipient, "id").is_empty() {
            format!("agent:{}", string(&recipient, "id"))
        } else if let Some(target) = &target {
            format!("session:{}", target.tmux.session)
        } else if !string(&recipient, "name").is_empty() {
            format!("label:{}", string(&recipient, "name"))
        } else {
            "label:unknown".into()
        };
        let seq = self.ledger.next_seq(id);
        let mut records = vec![
            json!({"record":"turn","schema":"camc-msg/1","msg_id":id,"seq":seq,"kind":"message","from_id":sender.as_ref().map(|s|string(s,"sender_id")).unwrap_or(""),"from_name":sender.as_ref().map(|s|string(s,"sender_name")).unwrap_or(""),"to_id":string(&recipient,"id"),"to_name":string(&recipient,"name"),"text":text}),
            json!({"record":"delivery","schema":"camc-msg/1","msg_id":id,"seq":seq,"mailbox_id":mailbox,"to_id":string(&recipient,"id"),"to_name":string(&recipient,"name")}),
        ];
        if self.ledger.replied(id).is_none() {
            records.push(json!({"msg_id":id,"status":"replied","reply":text}));
        }
        self.ledger.append(records)?;
        drop(_lock);
        let notified = if let Some(target) = &target {
            let prefixes =
                prefix(sender.as_ref(), "sender") + &prefix(target.address().as_ref(), "target");
            let body = if prefixes.is_empty() {
                text.to_owned()
            } else {
                format!("{prefixes} {text}")
            };
            self.notify(target, &format!("[camc msg#{display}]: {body}"), id)
                .await
                .is_ok()
        } else {
            true
        };
        Ok((seq, mailbox, notified))
    }
}
pub fn mailboxes(sender: &Value) -> Vec<String> {
    [
        ("sender_id", "agent"),
        ("sender_tmux_session", "session"),
        ("sender_name", "label"),
    ]
    .into_iter()
    .filter_map(|(key, prefix)| {
        let value = string(sender, key);
        (!value.is_empty()).then(|| format!("{prefix}:{value}"))
    })
    .collect()
}
