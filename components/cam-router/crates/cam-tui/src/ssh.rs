//! SSH onboarding: public connection fields, native OpenSSH authentication,
//! and an owner-authenticated Server pairing exchange.
use crate::config::Config;
use cam_protocol::{error, Result};
use cam_server::{config::{private_dir, private_read, private_write}, relay::Endpoint};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{path::{Path, PathBuf}, process::{Command, Stdio}, time::Duration};

#[derive(Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Connection {
    pub name: String,
    pub host: String,
    #[serde(default = "default_port")]
    pub port: u16,
    pub user: String,
    pub key: String,
    pub expected_node: String,
}
fn default_port() -> u16 { 22 }
impl Default for Connection {
    fn default() -> Self {
        Self { name:String::new(), host:String::new(), port:22, user:String::new(), key:String::new(), expected_node:String::new() }
    }
}
impl Connection {
    pub fn validate(&mut self) -> Result<()> {
        self.host = self.host.trim().to_string();
        self.user = self.user.trim().to_string();
        self.key = self.key.trim().to_string();
        self.name = self.name.trim().to_string();
        if self.host.is_empty() || self.host.starts_with('-') || self.host.len() > 253
            || !self.host.chars().all(|c| c.is_ascii_alphanumeric() || ".-_:".contains(c)) {
            return Err(error("Host must be a hostname, SSH alias or IP address"));
        }
        if self.port == 0 || self.user.len() > 128 || self.user.chars().any(|c| c.is_control() || c.is_whitespace()) {
            return Err(error("Port must be 1-65535; Username may be blank"));
        }
        if self.name.chars().count() > 96 || self.name.chars().any(char::is_control)
            || self.key.chars().any(char::is_control)
            || (!self.expected_node.is_empty() && !cam_protocol::valid_id(&self.expected_node)) {
            return Err(error("invalid connection name, key path or Node identity"));
        }
        if let Some(rest) = self.key.strip_prefix("~/") {
            self.key = cam_server::config::home()?.join(rest).to_string_lossy().into_owned();
        }
        if !self.key.is_empty() && !Path::new(&self.key).is_file() {
            return Err(error("SSH key file does not exist on this Client"));
        }
        if !self.key.is_empty() {
            self.key = std::fs::canonicalize(&self.key)?.to_string_lossy().into_owned();
        }
        Ok(())
    }
    pub fn control(&self, runtime: &Path) -> Result<PathBuf> {
        let identity = serde_json::to_vec(&(&self.host, self.port, &self.user, &self.key))?;
        let key = format!("{:x}", Sha256::digest(identity));
        let path = runtime.join(format!("cam-ssh-{}.sock", &key[..24]));
        if path.as_os_str().len() > 100 { return Err(error("Client runtime path is too long for an SSH socket")); }
        Ok(path)
    }
    fn args(&self) -> Vec<String> {
        let mut args = vec!["-p".into(), self.port.to_string()];
        if !self.user.is_empty() { args.extend(["-l".into(), self.user.clone()]); }
        if !self.key.is_empty() { args.extend(["-i".into(), self.key.clone(), "-o".into(), "IdentitiesOnly=yes".into()]); }
        args
    }
    pub fn transport(&self, runtime: &Path) -> Result<Vec<String>> {
        let mut args = vec!["ssh".into(), "-T".into(), "-S".into(), self.control(runtime)?.to_string_lossy().into_owned(),
            "-o".into(), "ControlMaster=no".into(), "-o".into(), "BatchMode=yes".into(),
            "-o".into(), "ConnectTimeout=10".into(), "-o".into(), "ServerAliveInterval=15".into(),
            "-o".into(), "ServerAliveCountMax=3".into()];
        args.extend(self.args());
        args.extend(["--".into(), self.host.clone()]);
        Ok(args)
    }
}

pub fn profile(endpoint: &Endpoint) -> Option<Connection> {
    let args = &endpoint.command;
    if args.first().and_then(|s| Path::new(s).file_name())?.to_str()? != "ssh"
        || !args.windows(2).any(|p| p[0] == "-S" && Path::new(&p[1]).file_name()
            .map(|s| s.to_string_lossy().starts_with("cam-ssh-")).unwrap_or(false)) { return None; }
    let mut result = Connection { name: endpoint.name.clone(), port: 22,
        expected_node: endpoint.node_id.clone(), ..Connection::default() };
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "-p" => { result.port = args.get(i+1)?.parse().ok()?; i += 2; }
            "-l" => { result.user = args.get(i+1)?.clone(); i += 2; }
            "-i" => { result.key = args.get(i+1)?.clone(); i += 2; }
            "-o" | "-S" => i += 2,
            "--" => { result.host = args.get(i+1)?.clone(); break; }
            "-T" => i += 1,
            _ => return None,
        }
    }
    if result.host.is_empty() { None } else { Some(result) }
}

/// Temporarily run in the user's real terminal. OpenSSH handles passwords,
/// encrypted keys, SSH agent and known_hosts confirmation; no secret enters
/// a config, IPC frame, process argument or CAM log.
pub fn authenticate(connection: &Connection, runtime: &Path) -> Result<()> {
    private_dir(runtime, true)?;
    let control = connection.control(runtime)?;
    let mut check = Command::new("ssh");
    check.args(["-S"]).arg(&control).args(["-O", "check"])
        .args(connection.args()).arg("--").arg(&connection.host)
        .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
    if check.status()?.success() { return Ok(()); }
    println!("\r\nConnecting to {}. OpenSSH may ask for a host-key confirmation, password or key passphrase.\r", connection.host);
    let mut command = Command::new("ssh");
    command.args(["-M", "-N", "-f", "-S"]).arg(&control)
        .arg("-E").arg(control.with_extension("log"))
        .args(["-o", "BatchMode=no", "-o", "ControlPersist=600", "-o", "ConnectTimeout=10"])
        .args(connection.args()).arg("--").arg(&connection.host);
    use std::os::unix::process::CommandExt;
    // Ctrl+C cancels SSH authentication without terminating the surrounding UI.
    let previous = unsafe { libc::signal(libc::SIGINT, libc::SIG_IGN) };
    unsafe { command.pre_exec(|| { libc::signal(libc::SIGINT, libc::SIG_DFL); Ok(()) }); }
    let outcome = command.status();
    unsafe { libc::signal(libc::SIGINT, previous); }
    if !outcome?.success() { return Err(error("SSH login failed or was cancelled; check Host, Port, Username and authentication")); }
    Ok(())
}

fn quote(value: &str) -> String { format!("'{}'", value.replace('\'', "'\\''")) }

/// The bootstrap travels as a single shell word even under csh/tcsh. Only
/// release bytes use stdin; OpenSSH credentials never enter CAM's protocol.
async fn setup_exchange(transport: Option<&[String]>, request: &Value, bundle: Option<Vec<u8>>) -> Result<Value> {
    use tokio::io::AsyncWriteExt;
    if transport.is_none() && request["camc_engine"] == "rust" {
        let parsed=serde_json::from_value::<cam_server::setup::Request>(request.clone())?;
        return cam_server::setup::cli(parsed,bundle.as_deref()).await
            .map_err(|reason|error(&format!("CAM Server setup failed ({}); inspect ~/.cam/server/logs on the Node",reason.0)));
    }
    let argv = if request["camc_engine"] != "rust" {
        use base64::{engine::general_purpose::STANDARD, Engine};
        // A Python release retains its SDK and managed TCP transport. Embed
        // both modules so remote setup never depends on inherited PYTHONPATH.
        let code = format!(
            "import base64;_CAM_SERVER_TCP_SOURCE=base64.b64decode({:?}).decode();exec(base64.b64decode({:?}))",
            STANDARD.encode(cam_server::SETUP_TCP_SCRIPT),
            STANDARD.encode(cam_server::SETUP_SCRIPT),
        );
        if let Some(transport) = transport {
            let mut argv = transport.to_vec();
            argv.push(format!("exec python3 -c {} {}", quote(&code), quote(&request.to_string())));
            argv
        } else {
            vec!["python3".into(), "-c".into(), code, request.to_string()]
        }
    } else {
        let script=cam_server::SETUP_BOOTSTRAP.lines().map(str::trim)
            .filter(|s|!s.is_empty()&&!s.starts_with('#')).collect::<Vec<_>>().join("; ");
        let mode=if bundle.is_some(){"install"}else{"probe"};
        let mut argv=transport.unwrap().to_vec();
        argv.push(format!("exec /bin/sh -c {} cam-setup {} {} {} {} {}",quote(&script),quote(mode),
            quote(&request.to_string()),quote(&request["size"].as_u64().unwrap_or(0).to_string()),
            quote(request["sha256"].as_str().unwrap_or("")),quote(request["server_sha256"].as_str().unwrap_or(""))));
        argv
    };
    let mut child = tokio::process::Command::new(&argv[0]).args(&argv[1..])
        .kill_on_drop(true).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn()?;
    let mut input = child.stdin.take().ok_or_else(|| error("SSH input unavailable"))?;
    let timeout = if bundle.is_some() { 150 } else { 30 };
    let output = tokio::time::timeout(Duration::from_secs(timeout), async {
        let upload = async {
            if let Some(data) = bundle { input.write_all(&data).await?; }
            input.shutdown().await?;
            drop(input);
            Ok::<_, std::io::Error>(())
        };
        let (_, output) = tokio::try_join!(upload, child.wait_with_output())?;
        Ok::<_, std::io::Error>(output)
    }).await.map_err(|_| error("CAM Server setup timed out; inspect the remote Server log before retrying"))??;
    if output.stdout.len() > 65536 { return Err(error("invalid Server setup response")); }
    let info: Value = String::from_utf8(output.stdout)?.lines().rev()
        .find_map(|line| serde_json::from_str::<Value>(line).ok())
        .ok_or_else(|| error("SSH Server setup failed; requires Linux, POSIX shell bootstrap tools and a writable private Home"))?;
    if let Some(code) = info["setup_error"].as_str() {
        let safe = code.len() < 80 && code.chars().all(|c| c.is_ascii_lowercase() || c == '_');
        return Err(error(&format!("CAM Server setup failed ({}); inspect ~/.cam/server/logs on the Node", if safe { code } else { "setup_failed" })));
    }
    if !output.status.success() { return Err(error("SSH Server setup failed")); }
    Ok(info)
}

// Test-only access to the exact onboarding exchange; no shipped CLI command.
#[cfg(feature = "test-harness")]
pub async fn test_setup_exchange(request: &Value) -> Result<Value> {
    setup_exchange(None, request, None).await
}

pub struct Setup {
    pub endpoint: Endpoint,
    pub summary: Value,
}

/// Reuse legacy SSH options (keys, config, jump hosts), never its remote command.
fn ssh_transport(endpoint: &Endpoint) -> Result<Vec<String>> {
    let args = &endpoint.command;
    if args.first().and_then(|s| Path::new(s).file_name()).and_then(|s| s.to_str()) != Some("ssh") {
        return Err(error("Sync Node needs a local Node or SSH connection; use Nodes → Edit to configure Host and SSH settings"));
    }
    let mut i = 1;
    while i < args.len() {
        let arg = &args[i];
        if arg == "--" {
            i += 1;
            break;
        }
        if ["-B", "-b", "-c", "-E", "-F", "-I", "-i", "-J", "-l", "-m", "-o", "-p", "-S"].contains(&arg.as_str()) {
            i += 2;
        } else if arg.starts_with('-') {
            if !["-T", "-t", "-tt", "-n", "-q", "-4", "-6", "-C", "-a", "-A", "-x", "-X", "-Y", "-v", "-vv", "-vvv"].contains(&arg.as_str()) {
                return Err(error("Sync Node cannot interpret this SSH connection; use Nodes → Edit"));
            }
            i += 1;
        } else {
            break;
        }
    }
    if i >= args.len() || args[i].starts_with('-') {
        return Err(error("Sync Node needs an SSH host"));
    }
    let mut prefix = args[..=i].to_vec();
    for setting in ["ConnectTimeout=10", "BatchMode=yes"] {
        if !prefix.windows(2).any(|p| p[0] == "-o" && p[1] == setting) {
            prefix.splice(1..1, ["-o".into(), setting.into()]);
        }
    }
    Ok(prefix)
}

pub async fn onboard(config: &Config, mut connection: Connection) -> Result<Setup> {
    connection.validate()?;
    let transport = connection.transport(&config.runtime_dir)?;
    setup_node(config, Some(transport), connection.name, connection.expected_node).await
}

pub async fn sync_node(config: &Config, endpoint: &Endpoint) -> Result<Setup> {
    let mut setup = if let Some(connection) = profile(endpoint) {
        onboard(config, connection).await?
    } else {
        let transport = if endpoint.socket.is_some() { None } else { Some(ssh_transport(endpoint)?) };
        setup_node(config, transport, endpoint.name.clone(), endpoint.node_id.clone()).await?
    };
    if setup.summary["server_changed"] == false {
        let same_token = match (private_read(&endpoint.token_file), private_read(&setup.endpoint.token_file)) {
            (Ok(a), Ok(b)) => String::from_utf8_lossy(&a).trim() == String::from_utf8_lossy(&b).trim(),
            _ => false,
        };
        if same_token { setup.endpoint = endpoint.clone(); }
    }
    Ok(setup)
}

async fn setup_node(config: &Config, transport: Option<Vec<String>>, name: String, expected_node: String) -> Result<Setup> {
    let path = std::env::current_exe()?.with_file_name("cam-server.bundle");
    let manifest: Value = serde_json::from_slice(&std::fs::read(path.with_extension("bundle.json"))
        .map_err(|_| error("Node sync needs cam-server.bundle.json beside cam-clientd from the matching release"))?)?;
    if manifest["version"] != cam_server::VERSION || !manifest["camc_version"].is_string() || !manifest["sdk_version"].is_string() {
        return Err(error("Node release must include matching CAM Server, camc and SDK versions; install the complete Client release"));
    }
    let mut request = serde_json::json!({"mode":"probe", "version":cam_server::VERSION,
        "client_id":config.client_id,"expected_node":expected_node,
        "camc_version":manifest["camc_version"],"sdk_version":manifest["sdk_version"],"camc_sha256":manifest["camc_sha256"],"camc_engine":manifest["camc_engine"]});
    let mut info = setup_exchange(transport.as_deref(), &request, None).await?;
    if info["need_bundle"] == true {
        let metadata = std::fs::metadata(&path).map_err(|_| error("CAM Server needs an update; install cam-server.bundle and cam-server.bundle.json beside cam-clientd from the matching release"))?;
        if metadata.len() > 32 * 1024 * 1024 { return Err(error("Server release bundle is too large")); }
        if manifest["version"] != cam_server::VERSION || manifest["target"] != info["target"] {
            return Err(error("Server release bundle does not match the required version or remote CPU; install the matching Linux release"));
        }
        let bundle = std::fs::read(&path)?;
        if manifest["size"].as_u64() != Some(bundle.len() as u64)
            || manifest["sha256"].as_str() != Some(format!("{:x}", Sha256::digest(&bundle)).as_str()) {
            return Err(error("Server release bundle checksum mismatch"));
        }
        for key in ["target", "size", "sha256", "server_sha256", "camc_engine"] { request[key] = manifest[key].clone(); }
        request["mode"] = "install".into();
        info = setup_exchange(transport.as_deref(), &request, Some(bundle)).await?;
    }
    let node = info["node_id"].as_str().filter(|n| cam_protocol::valid_id(n))
        .ok_or_else(|| error("invalid Server identity"))?;
    if !expected_node.is_empty() && expected_node != node {
        return Err(error("Host belongs to a different Node; use Add instead of editing this connection"));
    }
    let token = info["token"].as_str().filter(|t| (32..=1024).contains(&t.len()))
        .ok_or_else(|| error("invalid pairing credential"))?;
    let absolute = |key: &str| -> Result<&str> {
        info[key].as_str().filter(|s| s.starts_with('/') && !s.chars().any(char::is_control))
            .ok_or_else(|| error("invalid Server executable/socket path"))
    };
    let mut command = transport.unwrap_or_default();
    let local = command.is_empty();
    let socket = absolute("socket")?;
    if !local {
        command.push(format!("exec {} connect --socket {}", quote(absolute("binary")?), quote(socket)));
    }
    let directory = config.runtime_dir.join("credentials");
    private_dir(&directory, false)?;
    let token_file = directory.join(format!("{node}.token"));
    // The token is returned only on the authenticated SSH stream and stored
    // privately. User passwords and key passphrases stay within OpenSSH.
    private_write(&token_file, token.as_bytes())?;
    Ok(Setup { endpoint: Endpoint { node_id: node.into(), name, token_file,
        socket: if local { Some(socket.into()) } else { None }, command },
        summary: serde_json::json!({"deployment":info["deployment"],"camc":info["camc"],"sdk_version":info["sdk_version"],"server_changed":info["server_changed"]}) })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn sync_reuses_legacy_ssh_options_and_discards_only_the_remote_command() {
        let endpoint = Endpoint { node_id:"node".into(), name:"short".into(), token_file:"/private/token".into(), socket:None,
            command:["/usr/bin/ssh", "-T", "-F", "/private/config", "-i", "/private/key", "-p", "2222", "host", "exec old-server connect --socket /old/socket"].iter().map(|s|s.to_string()).collect() };
        let command = ssh_transport(&endpoint).unwrap();
        assert_eq!(command.last().unwrap(), "host");
        assert!(command.windows(2).any(|p| p[0]=="-i" && p[1]=="/private/key"));
        assert!(command.windows(2).any(|p| p[0]=="-F" && p[1]=="/private/config"));
        assert!(!command.iter().any(|s| s.contains("old-server")));
        let mut repeated = endpoint.clone();
        repeated.command = command.clone();
        repeated.command.push("exec server connect".into());
        assert_eq!(ssh_transport(&repeated).unwrap(), command);
        let mut opaque = endpoint.clone();
        opaque.command = vec!["sh".into(), "-c".into(), "custom transport".into()];
        assert!(ssh_transport(&opaque).is_err());
    }
    #[test]
    fn optional_user_and_key_use_openssh_defaults_and_public_fields_round_trip() {
        let mut connection: Connection = serde_json::from_value(serde_json::json!({"host":"server.example"})).unwrap();
        connection.validate().unwrap();
        assert_eq!(connection.port, 22);
        let command = connection.transport(Path::new("/tmp/private")).unwrap();
        assert!(!command.iter().any(|s| s == "-l" || s == "-i"));
        let endpoint = Endpoint { node_id:"node".into(), name:"My server".into(), token_file:"/private/token".into(), socket:None, command };
        let parsed = profile(&endpoint).unwrap();
        assert_eq!(parsed.host, connection.host);
        assert_eq!(parsed.user, "");
        assert_eq!(parsed.expected_node, "node");
        for host in ["-oProxyCommand=bad", "a;touch /tmp/no", "u@host", "a\nb"] {
            connection.host = host.into();
            assert!(connection.validate().is_err());
        }
    }
}
