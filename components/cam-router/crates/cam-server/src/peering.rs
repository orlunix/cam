//! Owner-authorized default peering for the user's site-specific Linux fleet.
use crate::config::{hostname, private_dir, private_read, private_write, Config, Peer};
use cam_protocol::{error, Result, AGENT_OPERATIONS};
use fs2::FileExt;
use serde::{Deserialize, Serialize};
use std::{collections::BTreeMap, fs::OpenOptions, os::unix::fs::{MetadataExt, OpenOptionsExt}};

pub fn peering_enabled() -> bool { std::env::var("CAM_DEFAULT_PEERING").as_deref() == Ok("1") }

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Member {
    pub node_id: String,
    pub hostname: String,
}

pub fn is_peering_hostname(host: &str) -> bool {
    let name = host.to_ascii_lowercase();
    if name.is_empty() || name.len() > 253 || name.starts_with('-')
        || !name.bytes().all(|c| c.is_ascii_alphanumeric() || b".-".contains(&c)) { return false; }
    let name = name.trim_end_matches('.');
    !name.split('.').any(|label| label.is_empty() || label.starts_with('-') || label.ends_with('-'))
}

fn merge(host: &str, own: &str, previous: Vec<Member>, incoming: Vec<Member>) -> Result<Vec<Member>> {
    if !is_peering_hostname(host) { return Err(error("configured default peering is unavailable on this hostname")); }
    if incoming.len() > 128 || previous.len() > 128
        || !incoming.iter().any(|m| m.node_id == own && m.hostname.eq_ignore_ascii_case(host)) {
        return Err(error("configured peer snapshot must include this authenticated Server identity"));
    }
    let mut members = BTreeMap::new();
    for mut member in previous.into_iter().chain(incoming) {
        if !cam_protocol::valid_id(&member.node_id) || !is_peering_hostname(&member.hostname) {
            return Err(error("invalid or other peer identity"));
        }
        member.hostname = member.hostname.to_ascii_lowercase();
        if let Some(old) = members.insert(member.node_id.clone(), member.clone()) {
            if old != member { return Err(error("configured peer Node changed hostname")); }
        }
    }
    if members.len() > 128 { return Err(error("configured peer capacity reached")); }
    Ok(members.into_values().collect())
}

impl Config {
    pub fn default_members(&self) -> Vec<Member> {
        if !peering_enabled() { return vec![]; }
        if !hostname().map(|h| is_peering_hostname(&h)).unwrap_or(false) { return vec![]; }
        let read = || -> Result<Vec<Member>> {
            let data = private_read(&self.runtime_dir.join("default-peers.json"))?;
            let members: Vec<Member> = serde_json::from_slice(&data)?;
            merge(&hostname()?, &self.node_id, vec![], members)
        };
        // A corrupt/unowned/missing registry never creates permissions.
        read().unwrap_or_default()
    }
    pub fn default_source(&self, source: &str) -> bool {
        source != self.node_id && self.default_members().iter().any(|m| m.node_id == source)
    }
    pub fn routing_peers(&self) -> Vec<Peer> {
        let mut peers = self.peers.clone();
        for member in self.default_members() {
            if member.node_id == self.node_id || peers.iter().any(|p| p.node_id == member.node_id) { continue; }
            let mut aliases = vec![member.hostname.clone()];
            let short = member.hostname.split('.').next().unwrap_or("").to_string();
            if short != member.hostname { aliases.push(short); }
            peers.push(Peer { node_id:member.node_id, aliases, operations:AGENT_OPERATIONS.iter().map(|s| s.to_string()).collect() });
        }
        peers
    }
    pub fn sync_default_peers(&self, members: Vec<Member>) -> Result<bool> {
        if !peering_enabled() { return Err(error("Default peering requires CAM_DEFAULT_PEERING=1")); }
        private_dir(&self.runtime_dir, true)?;
        let lock = OpenOptions::new().read(true).write(true).create(true).mode(0o600)
            .custom_flags(libc::O_NOFOLLOW).open(self.runtime_dir.join("default-peers.lock"))?;
        if !lock.metadata()?.is_file() || lock.metadata()?.uid() != crate::config::uid() || lock.metadata()?.mode() & 0o077 != 0 {
            return Err(error("invalid configured peer lock"));
        }
        lock.lock_exclusive()?;
        let path = self.runtime_dir.join("default-peers.json");
        let previous = match private_read(&path) {
            Ok(data) => serde_json::from_slice(&data)?,
            Err(err) if !path.try_exists()? => { let _ = err; vec![] },
            Err(err) => return Err(err),
        };
        let updated = merge(&hostname()?, &self.node_id, previous, members)?;
        let data = serde_json::to_vec(&updated)?;
        if private_read(&path).ok().as_deref() == Some(data.as_slice()) { return Ok(false); }
        private_write(&path, &data)?;
        Ok(true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn member(id: &str, host: &str) -> Member { Member {node_id:id.into(),hostname:host.into()} }
    #[test]
    fn hostname_families_are_checked_on_the_authenticated_hostname() {
        for host in ["example.com", "site-a3-sim-e14-027", "site-b01-container-001", "example.com", "hub7-container-26", "HUB7-26"] { assert!(is_peering_hostname(host), "{host}"); }
        for host in ["", "-site-a", "site-a/../../bad", "site-a\n", "bad..host"] { assert!(!is_peering_hostname(host), "{host}"); }
    }
    #[test]
    fn merging_preserves_offline_members_and_rejects_identity_changes() {
        let own = member("a", "site-a046");
        let peer = member("b", "site-a3-027");
        let first = merge("site-a046", "a", vec![], vec![own.clone(), peer.clone()]).unwrap();
        assert_eq!(merge("site-a046", "a", first.clone(), vec![own.clone()]).unwrap(), first);
        assert!(merge("site-a046", "a", first, vec![own.clone(),member("b", "hub7")]).is_err());
        assert!(merge("site-a046", "a", vec![], vec![own.clone(),member("outside", "bad/host")]).is_err());
        assert!(merge("site-a046", "a", vec![], vec![peer]).is_err());
        assert!(merge("bad/host", "a", vec![], vec![own]).is_err());
    }
}
