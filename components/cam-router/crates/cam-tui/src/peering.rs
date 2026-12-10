//! Synchronize default configured peers through authenticated management connections.
use cam_protocol::{id, Result};
use cam_server::{peering::{is_peering_hostname, Member}, relay::Relay};
use serde_json::{json, Value};
use std::{collections::{BTreeMap, HashMap}, sync::{Arc, Mutex}, time::Duration};

#[derive(Default)]
pub struct DefaultPeers {
    gate: tokio::sync::Mutex<()>,
    identities: Mutex<HashMap<String, (String, String)>>,
    applied: Mutex<HashMap<String, String>>,
    status: Mutex<Value>,
}
impl DefaultPeers {
    pub fn status(&self) -> Value { self.status.lock().unwrap().clone() }
    pub async fn sync(&self, relay: &Arc<Relay>) -> Result<Value> {
        let Ok(_guard) = self.gate.try_lock() else { return Ok(self.status()); };
        let ready: Vec<_> = relay.status().into_iter().filter(|n| n["ready"] == true && n["management"] == true
            && n["capabilities"].as_array().map(|c| c.iter().any(|v| v == "node.peers.sync")).unwrap_or(false)).collect();
        let mut failures = vec![];
        for node in &ready {
            let key = node["node_id"].as_str().unwrap_or("");
            let epoch = node["server_epoch"].as_str().unwrap_or("");
            if self.identities.lock().unwrap().get(key).map(|(seen, _)| seen == epoch).unwrap_or(false) { continue; }
            let answer = tokio::time::timeout(Duration::from_secs(3), relay.request(key, "node.identity", json!({}), &id())).await;
            match answer {
                Ok(Ok(info)) if info["node_id"] == key && info["hostname"].is_string() => {
                    self.identities.lock().unwrap().insert(key.into(), (epoch.into(), if info["default_peering"] == true { info["hostname"].as_str().unwrap().into() } else { String::new() }));
                }
                _ => failures.push(json!({"node_id":key,"error":"identity unavailable"})),
            }
        }
        let configured = relay.configured_nodes();
        let members: Vec<Member> = self.identities.lock().unwrap().iter()
            .filter(|(node, (_, host))| configured.contains(node) && is_peering_hostname(host))
            .map(|(node, (_, host))| (node.clone(), Member {node_id:node.clone(),hostname:host.clone()}))
            .collect::<BTreeMap<_, _>>().into_values().collect();
        let mut updated = vec![];
        if members.len() > 1 {
            let signature = serde_json::to_string(&members)?;
            for node in &ready {
                let key = node["node_id"].as_str().unwrap_or("");
                if !members.iter().any(|m| m.node_id == key) { continue; }
                let revision = format!("{}:{signature}", node["server_epoch"].as_str().unwrap_or(""));
                if self.applied.lock().unwrap().get(key) == Some(&revision) { continue; }
                let result = tokio::time::timeout(Duration::from_secs(3), relay.request(key, "node.peers.sync", json!({"nodes":members}), &id())).await;
                match result {
                    Ok(Ok(answer)) if answer["node_id"] == key => {
                        let targets = serde_json::from_value(answer["allowed_targets"].clone())?;
                        relay.update_route_grant(key, node["server_epoch"].as_str().unwrap_or(""), targets)?;
                        self.applied.lock().unwrap().insert(key.into(), revision);
                        if answer["changed"] == true {
                            updated.push(key.to_string());
                        }
                    }
                    _ => failures.push(json!({"node_id":key,"error":"peer synchronization failed"})),
                }
            }
        }
        let status = json!({"members":members.len(),"updated_nodes":updated,"errors":failures});
        *self.status.lock().unwrap() = status.clone();
        Ok(status)
    }
}
