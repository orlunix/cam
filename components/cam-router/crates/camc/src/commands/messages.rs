use crate::output::{self, Failure};
use cam_core::{
    messages::{
        self,
        ledger::{string, Ledger, MessageIds},
        Engine,
    },
    paths::CamPaths,
    runtime::Runtime,
};
use clap::ArgMatches;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

fn fail(error: impl std::fmt::Display) -> Failure {
    Failure::new(1, format!("camc msg: {error}"))
}
fn text<'a>(args: &'a ArgMatches, key: &str) -> Option<&'a str> {
    output::string(args, key)
}
fn timeout(args: &ArgMatches) -> i64 {
    args.try_get_one::<i64>("timeout")
        .ok()
        .flatten()
        .copied()
        .filter(|n| *n != 0)
        .unwrap_or(600)
        .max(5)
}
fn short(value: &str, n: usize) -> String {
    value.chars().take(n).collect()
}
fn field(value: &Value, key: &str) -> Value {
    value.get(key).cloned().unwrap_or(json!(""))
}

pub async fn dispatch(
    args: &ArgMatches,
    paths: &CamPaths,
    reference: Option<&str>,
) -> Result<(), Failure> {
    let env = Runtime::inherited();
    let engine = Engine::new(paths, &env);
    let (command, args) = args
        .subcommand()
        .ok_or_else(|| Failure::new(1, messages::wait::policy()["usage"].as_str().unwrap()))?;
    let ids = engine.ledger.ids().map_err(fail)?;
    match command {
        "show" => show(args, &engine.ledger, &ids),
        "list" => list(args, &engine.ledger, &ids),
        "read" => read(args, &engine, &ids).await,
        "send" => {
            let label = reference.or_else(|| text(args, "to")).unwrap_or("");
            let body = text(args, "text").unwrap_or("");
            let timeout = timeout(args);
            let expected = args.get_flag("expect_reply");
            let sent = engine
                .send(label, body, timeout, expected)
                .await
                .map_err(fail)?;
            if args.get_flag("no_wait") {
                return output::write(&format!(
                    "MSG_ID={}\nSTATUS=sent\n{}",
                    ids.short(&sent.id),
                    if expected { "EXPECT_REPLY=yes\n" } else { "" }
                ));
            }
            let reply = engine
                .wait(&sent.id, Some(&sent.target), timeout, expected)
                .await;
            finish(&engine, label, &sent.id, timeout, reply).await
        }
        "wait" => {
            let resolved = ids.resolve(text(args, "msg_id").unwrap_or("")).map_err(fail)?;
            let id = resolved.as_str();
            let timeout = timeout(args);
            if let Some(response) = cam_core::server_client::wait_reply(paths, &env, id, timeout)
                .await
                .map_err(|e| {
                    Failure::new(
                        2,
                        format!("camc: CAM Server wait: {e}; original was not resubmitted"),
                    )
                })?
            {
                return crate::routing::print(response);
            }
            if let Some(reply) = engine.ledger.replied(id) {
                return output::write(&(reply + "\n"));
            }
            let sent = engine
                .ledger
                .sent(id)
                .ok_or_else(|| fail(format!("no sent record for '{id}' — nothing to wait on")))?;
            let label = sent["to"].as_str().filter(|s| !s.is_empty()).unwrap_or(id);
            let expected = sent["expect_reply"].as_bool().unwrap_or(false);
            let mut target = None;
            if !expected {
                let session = sent["tmux_session"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| fail(format!("no tmux session in sent record for '{id}'")))?;
                // Preserve the recorded session while refreshing the busy policy.
                let mut resolved = engine.target(session).map_err(fail)?;
                if let Ok(current) = engine.target(label) {
                    resolved.adapter = current.adapter;
                }
                target = Some(resolved);
            }
            let reply = engine.wait(id, target.as_ref(), timeout, expected).await;
            finish(&engine, label, id, timeout, reply).await
        }
        "reply" => {
            let resolved = ids.resolve(text(args, "msg_id").unwrap_or("")).map_err(fail)?;
            let id = resolved.as_str();
            let body = text(args, "text").unwrap_or("");
            if let Some(mut response) = cam_core::server_client::reply(paths, &env, id, body)
                .await
                .map_err(|e| Failure::new(2, format!("camc: CAM Server reply: {e}")))?
            {
                response.stdout = ids.result(&response.stdout);
                return crate::routing::print(response);
            }
            let (seq, mailbox, notified) = engine.reply(id, body).await.map_err(fail)?;
            if !notified {
                eprintln!("camc msg: reply saved to mailbox; terminal notification failed");
            }
            output::write(&format!("REPLIED_TO={}\nSEQ={seq}\nMAILBOX={mailbox}\n", ids.short(id)))
        }
        _ => Err(fail("unknown message operation")),
    }
}
async fn finish(
    engine: &Engine<'_>,
    label: &str,
    id: &str,
    timeout: i64,
    reply: messages::Reply,
) -> Result<(), Failure> {
    engine.finish(id, &reply, timeout).await.map_err(fail)?;
    if let Some(text) = reply.text {
        return output::write(&(text + "\n"));
    }
    let reason = match reply.status {
        "reply_not_stable" => "reply not stable",
        "reply_not_recorded" => "no reply recorded",
        _ => "no marker seen",
    };
    let id = engine.ledger.ids().map_err(fail)?.short(id);
    output::write(&format!("[camc msg#{id}] timed out after {timeout}s ({reason} on '{label}').\n  Check status later:  camc msg show {id}\n  Recent messages:     camc msg list\n  Peek target's pane:  camc capture {label}\n"))?;
    Err(Failure::new(1, ""))
}
fn show(args: &ArgMatches, ledger: &Ledger, ids: &MessageIds) -> Result<(), Failure> {
    let id = ids.resolve(text(args, "msg_id").unwrap_or("")).map_err(fail)?;
    let records = ledger.records(Some(&id));
    if records.is_empty() {
        return Err(fail(format!("no ledger entries for '{id}'")));
    }
    for record in records {
        output::write(&(serde_json::to_string(&record).map_err(fail)? + "\n"))?;
    }
    Ok(())
}
fn list(args: &ArgMatches, ledger: &Ledger, ids: &MessageIds) -> Result<(), Failure> {
    let limit = args
        .get_one::<i64>("limit")
        .copied()
        .filter(|n| *n != 0)
        .unwrap_or(50)
        .max(1) as usize;
    let filter = text(args, "to");
    let records = ledger.records(None);
    let matches = filter.map(|label| {
        records
            .iter()
            .filter(|r| r["to"] == label)
            .map(|r| string(r, "msg_id").to_owned())
            .collect::<BTreeSet<_>>()
    });
    let mut order = Vec::new();
    let mut rows: BTreeMap<String, Value> = BTreeMap::new();
    for record in records {
        let id = string(&record, "msg_id").to_owned();
        if id.is_empty() || matches.as_ref().map(|m| !m.contains(&id)).unwrap_or(false) {
            continue;
        }
        if !rows.contains_key(&id) {
            order.push(id.clone());
            rows.insert(id.clone(), json!({}));
        }
        rows.get_mut(&id)
            .unwrap()
            .as_object_mut()
            .unwrap()
            .extend(record.as_object().unwrap().clone());
    }
    if order.is_empty() {
        eprintln!("camc msg: ledger empty");
        return Ok(());
    }
    for id in &order[order.len().saturating_sub(limit)..] {
        let row = &rows[id];
        output::write(&format!(
            "{}  {}  to={}  status={}  text={}\n",
            short(string(row, "ts"), 19),
            ids.short(id),
            row["to"].as_str().unwrap_or("?"),
            row["status"].as_str().unwrap_or("?"),
            short(string(row, "text"), 60).replace('\n', " ")
        ))?;
    }
    Ok(())
}
async fn read(args: &ArgMatches, engine: &Engine<'_>, ids: &MessageIds) -> Result<(), Failure> {
    let json_out = args.get_flag("json_out");
    let mark = args.get_flag("mark");
    let next = args.get_flag("next_msg");
    let all = args.get_flag("all_msgs");
    let resolved = text(args, "msg_id").filter(|s| !s.is_empty())
        .map(|id| ids.resolve(id)).transpose().map_err(fail)?;
    let id = resolved.as_deref();
    let candidates = if let Some(label) = text(args, "for_label").filter(|s| !s.is_empty()) {
        engine.mailbox_for(label).map_err(fail)?
    } else {
        engine
            .sender()
            .await
            .map(|s| messages::mailboxes(&s))
            .unwrap_or_default()
    };
    if (id.is_none() || mark) && candidates.is_empty() {
        return Err(fail(
            "no mailbox identity for current process; specify --for <agent>",
        ));
    }
    if let Some(id) = id {
        let turns = engine.ledger.turns(id);
        if turns.is_empty() {
            return Err(fail(format!("no thread for '{id}'")));
        }
        if json_out {
            let rows=turns.iter().map(|turn|json!({"msg_id":turn.get("msg_id"),"seq":turn.get("seq"),"from_id":field(turn,"from_id"),"from_name":field(turn,"from_name"),"to_id":field(turn,"to_id"),"to_name":field(turn,"to_name"),"text":field(turn,"text"),"ts":field(turn,"ts")})).collect::<Vec<_>>();
            output::write(&(serde_json::to_string(&rows).map_err(fail)? + "\n"))?;
        } else {
            for turn in &turns {
                let from = if string(turn, "from_name").is_empty() {
                    turn["from_id"].as_str().unwrap_or("?")
                } else {
                    string(turn, "from_name")
                };
                let to = if string(turn, "to_name").is_empty() {
                    turn["to_id"].as_str().unwrap_or("?")
                } else {
                    string(turn, "to_name")
                };
                output::write(&format!(
                    "--- seq={} {} -> {} [{}] ---\n{}\n\n",
                    turn.get("seq")
                        .map(Value::to_string)
                        .unwrap_or_else(|| "?".into()),
                    if from.is_empty() { "?" } else { from },
                    if to.is_empty() { "?" } else { to },
                    short(string(turn, "ts"), 19),
                    string(turn, "text")
                ))?;
            }
        }
        if mark {
            let inbox = engine.ledger.inbox(&candidates, false);
            let mut seen = BTreeSet::new();
            for item in inbox
                .into_iter()
                .filter(|item| item.delivery["msg_id"] == id)
            {
                let key = serde_json::to_string(&item.delivery["seq"]).unwrap()
                    + string(&item.delivery, "mailbox_id");
                if seen.insert(key) {
                    engine
                        .ledger
                        .mark(
                            id,
                            item.delivery["seq"].clone(),
                            string(&item.delivery, "mailbox_id"),
                        )
                        .map_err(fail)?;
                }
            }
        }
        return Ok(());
    }
    let inbox = engine.ledger.inbox(&candidates, all);
    if next {
        let item = inbox
            .iter()
            .find(|item| !item.read)
            .ok_or_else(|| fail("no unread messages"))?;
        let turn = item.turn.as_ref().unwrap_or(&Value::Null);
        let delivery = &item.delivery;
        if json_out {
            output::write(&(serde_json::to_string(&json!({"msg_id":delivery.get("msg_id"),"seq":delivery.get("seq"),"from_id":field(turn,"from_id"),"from_name":field(turn,"from_name"),"text":field(turn,"text"),"ts":field(turn,"ts")})).map_err(fail)?+"\n"))?;
        } else {
            output::write(&format!(
                "MSG_ID={}\nSEQ={}\nFROM={}\nTS={}\nTEXT=\n{}\n",
                ids.short(string(delivery, "msg_id")),
                delivery["seq"],
                if string(turn, "from_name").is_empty() {
                    string(turn, "from_id")
                } else {
                    string(turn, "from_name")
                },
                string(turn, "ts"),
                string(turn, "text")
            ))?;
        }
        if mark {
            engine
                .ledger
                .mark(
                    string(delivery, "msg_id"),
                    delivery["seq"].clone(),
                    string(delivery, "mailbox_id"),
                )
                .map_err(fail)?;
        }
        return Ok(());
    }
    if json_out {
        let rows=inbox.iter().map(|item|{let turn=item.turn.as_ref().unwrap_or(&Value::Null);json!({"msg_id":item.delivery.get("msg_id"),"seq":item.delivery.get("seq"),"from_id":field(turn,"from_id"),"from_name":field(turn,"from_name"),"ts":string(turn,"ts"),"preview":short(&string(turn,"text").replace('\n'," "),80),"read":item.read})}).collect::<Vec<_>>();
        output::write(&(serde_json::to_string(&rows).map_err(fail)? + "\n"))?;
    } else if inbox.is_empty() {
        output::write("(inbox empty)\n")?;
    } else {
        let width = inbox.iter().map(|item| ids.short(string(&item.delivery, "msg_id")).len())
            .max().unwrap_or(9).max(9);
        output::write(&format!(
            "{:<1}  {:<width$}  {:<4}  {:<19}  {:<25}  {}\n",
            "R", "MSG_ID", "SEQ", "TS", "FROM", "PREVIEW"
        ))?;
        for item in &inbox {
            let turn = item.turn.as_ref().unwrap_or(&Value::Null);
            let from = if string(turn, "from_name").is_empty() {
                string(turn, "from_id")
            } else {
                string(turn, "from_name")
            };
            output::write(&format!(
                "{:<1}  {:<width$}  {:<4}  {:<19}  {:<25}  {}\n",
                if item.read { "*" } else { " " },
                ids.short(string(&item.delivery, "msg_id")),
                item.delivery["seq"].to_string(),
                short(string(turn, "ts"), 19),
                short(from, 25),
                short(string(turn, "text").lines().next().unwrap_or(""), 50)
            ))?;
        }
    }
    if mark {
        for item in inbox.iter().filter(|item| !item.read) {
            engine
                .ledger
                .mark(
                    string(&item.delivery, "msg_id"),
                    item.delivery["seq"].clone(),
                    string(&item.delivery, "mailbox_id"),
                )
                .map_err(fail)?;
        }
    }
    Ok(())
}
