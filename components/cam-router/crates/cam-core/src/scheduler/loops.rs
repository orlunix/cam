//! Per-owner prompt loops; busy/missing/foreign owners do not spend attempts.
use super::{number, same_host, schedule, store, string, Context};
use crate::{info, process, store::AgentStore, Result};
use cam_json::{unix_json as json, UnixValue as Value};
use std::time::Duration;

impl Context {
    pub async fn dispatch_loop(&self, record: &Value) -> (bool, String) {
        let owner = string(&record["owner"], "agent_id");
        let text = string(&record["action"], "text");
        if owner.is_empty() {
            return (false, "no owner agent_id".into());
        }
        if text.is_empty() {
            return (false, "empty prompt".into());
        }
        let mut argv = vec![
            "msg".into(),
            "send".into(),
            owner.into(),
            "--text".into(),
            text.into(),
        ];
        let delivery = &record["action"]["delivery"];
        if delivery
            .get("no_wait")
            .map(crate::record::unix_truthy)
            .unwrap_or(true)
        {
            argv.push("--no-wait".into());
        }
        if delivery
            .get("expect_reply")
            .map(crate::record::unix_truthy)
            .unwrap_or(false)
        {
            argv.push("--expect-reply".into());
        }
        match process::run_with(
            &self.executable,
            &argv,
            Some(&self.env),
            None,
            Duration::from_secs(20),
        )
        .await
        {
            Ok(out) if out.success => (
                true,
                out.stdout
                    .lines()
                    .find_map(|line| {
                        line.trim()
                            .strip_prefix("MSG_ID=")
                            .map(|s| s.trim().to_owned())
                    })
                    .unwrap_or_default(),
            ),
            Ok(out) => {
                let text = if out.stderr.is_empty() {
                    &out.stdout
                } else {
                    &out.stderr
                };
                (
                    false,
                    text.trim()
                        .lines()
                        .last()
                        .map(str::to_owned)
                        .unwrap_or_else(|| format!("exit {}", out.code.unwrap_or(1))),
                )
            }
            Err(error) => (false, error.to_string()),
        }
    }
    pub async fn tick_loops(&self, time: schedule::Clock) -> Result<usize> {
        self.tick_loops_with(
            time,
            |record| async move { self.dispatch_loop(&record).await },
        )
        .await
    }
    pub async fn tick_loops_with<F, Fut>(
        &self,
        time: schedule::Clock,
        mut dispatch: F,
    ) -> Result<usize>
    where
        F: FnMut(Value) -> Fut,
        Fut: std::future::Future<Output = (bool, String)>,
    {
        let agents = AgentStore::new(self.paths.agents());
        let host = info::hostname()?;
        let mut dispatched = 0;
        for owner in store::LoopStore::owners(&self.paths)? {
            let storage = self.loops(&owner)?;
            let _lock = match store::try_lock(&storage.lock_path())? {
                Some(lock) => lock,
                None => continue,
            };
            let mut envelope = match storage.load() {
                Ok(envelope) => envelope,
                Err(error) => {
                    let _ = store::append(
                        &storage.log(),
                        json!({"event":"loop_tick_aborted","reason":"corrupt_loop_file","error":error.to_string()}),
                    );
                    continue;
                }
            };
            let mut changed = false;
            for record in envelope["loops"].as_array_mut().unwrap() {
                let due = match schedule::due(record, time) {
                    Some(due) => due,
                    None => continue,
                };
                let agent = agents.get(&owner)?;
                let reason = match &agent {
                    None => Some("owner_not_found".into()),
                    Some(agent) if agent.text("status") != Some("alive") => Some(format!(
                        "owner_status_{}",
                        agent.text("status").unwrap_or("unknown")
                    )),
                    Some(agent) if agent.text("state") != Some("idle") => Some(format!(
                        "owner_state_{}",
                        agent.text("state").unwrap_or("unknown")
                    )),
                    Some(agent) => {
                        let owner_host = record["owner"]["hostname"]
                            .as_str()
                            .filter(|s| !s.trim().is_empty())
                            .unwrap_or_else(|| agent.text("hostname").unwrap_or(""));
                        (owner_host.is_empty() || !same_host(owner_host, &host))
                            .then(|| "owner_other_host".into())
                    }
                };
                if let Some(reason) = reason {
                    store::append(
                        &storage.log(),
                        json!({"event":"loop_deferred","loop_id":record["id"],"loop_name":record["name"],"due_at":due,"owner":owner,"reason":reason}),
                    )?;
                    continue;
                }
                // While this owner lock is held, concurrent ticks cannot send
                // twice and CLI removal cannot be overwritten by a stale scan.
                store::append(
                    &storage.log(),
                    json!({"event":"loop_queued","loop_id":record["id"],"loop_name":record["name"],"due_at":due,"owner":owner}),
                )?;
                let (ok, payload) = dispatch(record.clone()).await;
                record["state"]["last_due_at"] = json!(due);
                record["state"]["last_dispatched_at"] = json!(schedule::iso(schedule::now()));
                if ok {
                    record["state"]["attempts"] = json!(0);
                    record["state"]["last_msg_id"] = json!(payload);
                    record["state"]["last_status"] = json!("sent");
                    record["state"]["last_error"] = Value::Null;
                    store::append(
                        &storage.log(),
                        json!({"event":"loop_dispatched","loop_id":record["id"],"loop_name":record["name"],"msg_id":payload}),
                    )?;
                } else {
                    record["state"]["attempts"] =
                        json!(number(&record["state"]["attempts"], 0) + 1);
                    record["state"]["last_status"] = json!("failed");
                    record["state"]["last_error"] = json!(if payload.is_empty() {
                        "dispatch failed"
                    } else {
                        &payload
                    });
                    store::append(
                        &storage.log(),
                        json!({"event":"loop_failed","loop_id":record["id"],"loop_name":record["name"],"attempts":record["state"]["attempts"],"error":payload}),
                    )?;
                }
                record["schedule"] = schedule::advance(&record["schedule"], time)?;
                record["state"]["updated_at"] = json!(schedule::iso(schedule::now()));
                if !ok
                    && number(&record["state"]["attempts"], 0)
                        >= super::number_or(&record["policy"]["max_attempts"], 3)
                {
                    record["enabled"] = json!(false);
                    record["state"]["last_status"] = json!("recycled_too_many_failures");
                    store::append(
                        &storage.log(),
                        json!({"event":"loop_recycled","loop_id":record["id"],"loop_name":record["name"],"reason":"too_many_failures"}),
                    )?;
                }
                changed = true;
                dispatched += 1;
            }
            if changed {
                storage.save(&envelope)?;
            }
        }
        Ok(dispatched)
    }
}
