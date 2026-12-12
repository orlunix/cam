//! Portable connection export. Never export CAM credentials or remote commands.
use cam_protocol::{error, Result};
use serde_json::Value;
use std::{collections::HashSet, fs, io::Write, os::unix::fs::OpenOptionsExt, path::Path};

pub struct Export {
    pub text: String,
    pub count: usize,
    pub skipped: usize,
}

#[derive(Default)]
struct Host {
    host: String,
    user: String,
    port: u16,
    key: String,
    jump: String,
}

fn setting(host: &mut Host, key: &str, value: &str) -> Option<()> {
    match key.to_ascii_lowercase().as_str() {
        "hostname" => host.host = value.into(),
        "user" => host.user = value.into(),
        "port" => host.port = value.parse().ok()?,
        "identityfile" => host.key = value.into(),
        "proxyjump" => host.jump = value.into(),
        // These are runtime/authentication preferences, not portable Node fields.
        "batchmode" | "connecttimeout" | "connectionattempts" | "serveraliveinterval"
        | "serveralivecountmax" | "controlmaster" | "controlpath" | "controlpersist"
        | "identitiesonly" | "requesttty" | "loglevel" | "stricthostkeychecking"
        | "userknownhostsfile" | "globalknownhostsfile" => (),
        // In particular, do not silently lose a ProxyCommand or a custom -F file.
        _ => return None,
    }
    Some(())
}

fn parse(connection: &Value) -> Option<Host> {
    if !connection["socket"].is_null() { return None; }
    let args: Vec<&str> = connection["command"].as_array()?.iter()
        .map(Value::as_str).collect::<Option<_>>()?;
    if Path::new(args.first()?).file_name()?.to_str()? != "ssh" { return None; }
    let mut host = Host { port: 22, ..Host::default() };
    let mut destination = "";
    let mut i = 1;
    while i < args.len() {
        let arg = args[i];
        if arg == "--" { destination = *args.get(i + 1)?; break; }
        if !arg.starts_with('-') { destination = arg; break; }
        if ["-T", "-t", "-tt", "-n", "-q", "-4", "-6", "-C", "-a", "-A", "-x", "-X", "-Y", "-v", "-vv", "-vvv"].contains(&arg) {
            i += 1;
            continue;
        }
        let flag = arg.get(..2)?;
        if !["-p", "-l", "-i", "-J", "-o", "-S", "-E"].contains(&flag) { return None; }
        let value = if arg.len() > 2 { &arg[2..] } else { i += 1; *args.get(i)? };
        match flag {
            "-p" => host.port = value.parse().ok()?,
            "-l" => host.user = value.into(),
            "-i" => host.key = value.into(),
            "-J" => host.jump = value.into(),
            "-o" => {
                let (key, value) = value.split_once('=').or_else(|| value.split_once(' '))?;
                setting(&mut host, key.trim(), value.trim())?;
            }
            _ => (), // Local control socket/log path; deliberately not exported.
        }
        i += 1;
    }
    if destination.is_empty() { return None; }
    let destination = if let Some((user, target)) = destination.rsplit_once('@') {
        if host.user.is_empty() { host.user = user.into(); }
        target
    } else { destination };
    if host.host.is_empty() { host.host = destination.into(); }
    if host.port == 0 || host.host.starts_with('-') || host.host.is_empty()
        || !host.host.chars().all(|c| c.is_ascii_alphanumeric() || ".-_:".contains(c))
        || [&host.user, &host.jump].iter().any(|s| s.chars().any(|c| c.is_control() || c.is_whitespace() || "\"'#\\".contains(c)))
        || host.key.chars().any(|c| c.is_control() || "\"\\".contains(c)) {
        return None;
    }
    Some(host)
}

pub fn build(connections: &[Value]) -> Result<Export> {
    let mut text = format!("# CAM TUI nodes export\n# {} — import via Nodes → Import → Browse… in CAM Desktop\n# Passwords and private keys are not exported; IdentityFile is a path reference only.\n\n",
        chrono::DateTime::<chrono::Utc>::from_timestamp(cam_protocol::now(), 0).unwrap().format("%Y-%m-%d"));
    let (mut targets, mut aliases) = (HashSet::new(), HashSet::new());
    let (mut count, mut skipped) = (0, 0);
    for connection in connections {
        let Some(host) = parse(connection) else { skipped += 1; continue; };
        if !targets.insert((host.host.to_ascii_lowercase(), host.user.clone(), host.port)) { continue; }
        let name = connection["name"].as_str().filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| host.host.split('.').next().unwrap_or("node"));
        let base: String = name.chars().map(|c| if c.is_ascii_alphanumeric() || "_.-".contains(c) { c } else { '-' }).take(96).collect();
        let base = if base.is_empty() { "node" } else { &base };
        let mut alias = base.to_string();
        let mut suffix = 2;
        while !aliases.insert(alias.to_ascii_lowercase()) { alias = format!("{base}-{suffix}"); suffix += 1; }
        text.push_str(&format!("Host {alias}\n  HostName {}\n", host.host));
        if !host.user.is_empty() { text.push_str(&format!("  User {}\n", host.user)); }
        if host.port != 22 { text.push_str(&format!("  Port {}\n", host.port)); }
        if !host.key.is_empty() { text.push_str(&format!("  IdentityFile \"{}\"\n", host.key)); }
        if !host.jump.is_empty() { text.push_str(&format!("  ProxyJump {}\n", host.jump)); }
        text.push('\n');
        count += 1;
    }
    if count == 0 { return Err(error("No exportable SSH nodes; local/custom connections are skipped")); }
    Ok(Export { text, count, skipped })
}

/// Write in the chosen directory atomically. A concurrent new file must not be
/// overwritten unless the user explicitly confirmed replacement.
pub fn save(path: &Path, text: &str, replace: bool) -> Result<()> {
    if let Ok(meta) = fs::symlink_metadata(path) {
        if !meta.is_file() { return Err(error("Choose a regular output file, not a directory or symbolic link")); }
    }
    let parent = path.parent().filter(|p| !p.as_os_str().is_empty()).unwrap_or_else(|| Path::new("."));
    let temp = parent.join(format!(".cam-nodes-export-{}.tmp", cam_protocol::id()));
    let mut file = fs::OpenOptions::new().write(true).create_new(true).mode(0o600).open(&temp)?;
    let result = (|| {
        file.write_all(text.as_bytes())?;
        file.sync_all()?;
        if replace { fs::rename(&temp, path)?; }
        else { fs::hard_link(&temp, path)?; }
        Ok(())
    })();
    let _ = fs::remove_file(&temp);
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn export_matches_desktop_fields_without_cam_secrets_or_remote_command() {
        let value = build(&[json!({"name":"site-a-046", "token_file":"SECRET_TOKEN",
            "command":["/bin/ssh","-T","-S","/tmp/cam-ssh-private.sock","-o","BatchMode=yes","-p","2222","-l","user","-i","/keys/my key","-J","bastion","--","host.example","SECRET_REMOTE_COMMAND"]})]).unwrap();
        assert_eq!(value.count, 1);
        assert!(value.text.contains("Host site-a-046\n  HostName host.example\n  User user\n  Port 2222\n  IdentityFile \"/keys/my key\"\n  ProxyJump bastion\n"));
        assert!(!value.text.contains("SECRET") && !value.text.contains("cam-ssh-private"));
    }

    #[test]
    fn export_optional_user_legacy_options_dedup_aliases_and_skips() {
        let value = build(&[
            json!({"name":"same", "command":["ssh","-o","HostName=real.example","-o","Port=2222","-o","ProxyJump=jump","alice@alias","remote"]}),
            json!({"command":["ssh","-p2222","alice@real.example","remote"]}),
            json!({"name":"SAME", "command":["ssh","-i/key","plain.example","remote"]}),
            json!({"socket":"/private/server.sock"}),
            json!({"command":["ssh","-F","/private/custom.conf","opaque","remote"]}),
            json!({"command":["ssh","-o","ProxyCommand=secret-command","opaque","remote"]}),
        ]).unwrap();
        assert_eq!((value.count, value.skipped), (2, 3));
        assert!(value.text.contains("Host SAME-2\n  HostName plain.example\n  IdentityFile \"/key\"\n\n"));
        assert_eq!(value.text.matches("  User ").count(), 1);
        assert_eq!(value.text.matches("  Port ").count(), 1);
        assert!(build(&[]).is_err());
        assert!(build(&[json!({"command":["ssh","-i","key\nHost injected","host"]})]).is_err());
    }

    #[test]
    fn save_is_private_atomic_and_requires_explicit_replacement() {
        use std::os::unix::fs::{symlink, PermissionsExt};
        let dir = std::env::temp_dir().join(format!("cam-export-{}", cam_protocol::id()));
        fs::create_dir(&dir).unwrap();
        let path = dir.join("nodes.sshconfig");
        save(&path, "first", false).unwrap();
        assert_eq!(fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        assert!(save(&path, "second", false).is_err());
        assert_eq!(fs::read_to_string(&path).unwrap(), "first");
        save(&path, "second", true).unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), "second");
        let link = dir.join("link"); symlink(&path, &link).unwrap();
        assert!(save(&link, "third", true).is_err());
        assert!(save(&dir, "third", true).is_err());
        assert!(save(&dir.join("absent/file"), "third", false).is_err());
        assert_eq!(fs::read_dir(&dir).unwrap().count(), 2);
        fs::remove_dir_all(dir).unwrap();
    }
}
