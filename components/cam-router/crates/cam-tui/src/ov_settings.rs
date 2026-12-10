//! User-local OV credentials. Keys never enter provider argv or CAM RPC frames.
use crate::teams_provider::{Client, Config};
use cam_protocol::{error, Result};
use serde_json::{json, Value};
use std::path::PathBuf;

pub const DEFAULT_SERVER: &str = "http://example.com:1933";

fn environment<'a>(config: &'a Config, key: &str) -> Option<&'a str> {
    if std::path::Path::new(config.argv.first()?).file_name()?.to_str()? != "env" { return None; }
    config.argv.iter().skip(1).take_while(|a| a.contains('='))
        .filter_map(|a| a.split_once('=')).find_map(|(k,v)| if k==key {Some(v)} else {None})
}

pub fn server_override(config: &Config) -> String { environment(config,"OV_V1_URL").unwrap_or("").into() }

fn home(config: &Config) -> Result<PathBuf> {
    Ok(environment(config,"HOME").map(PathBuf::from).unwrap_or(cam_server::config::home()?))
}

/// Keep the existing two-field provider schema readable by older previews.
/// Only endpoint and key-file path travel in argv, never the API key itself.
fn configured(config: &Config, server: &str, key_file: &std::path::Path) -> Result<Config> {
    let args = if config.argv.is_empty() {default_argv()} else {config.argv.clone()};
    let wrapped = std::path::Path::new(&args[0]).file_name().and_then(|s|s.to_str())==Some("env");
    let mut argv = vec!["/usr/bin/env".into(),format!("OV_V1_URL={}",api_url(server)?),
        format!("OPENVIKING_CLI_CONFIG_FILE={}",key_file.display())];
    let mut env = wrapped;
    for arg in args.into_iter().skip(if wrapped {1} else {0}) {
        if !arg.contains('=') {env=false;}
        if env && (arg.starts_with("OV_V1_URL=") || arg.starts_with("OPENVIKING_CLI_CONFIG_FILE=")) {continue;}
        argv.push(arg);
    }
    let result=Config {enabled:true,argv};
    result.validate().map_err(|_|error("Invalid provider configuration"))?;
    Ok(result)
}

pub fn api_url(server: &str) -> Result<String> {
    let value = server.trim().trim_end_matches('/');
    let rest = value.strip_prefix("https://").or_else(|| value.strip_prefix("http://"))
        .ok_or_else(|| error("Server must be an http:// or https:// URL"))?;
    let authority = rest.split('/').next().unwrap_or("");
    if authority.is_empty() || authority.starts_with(':')
        || value.chars().any(|c| c.is_control() || c.is_whitespace() || "@?#\\\"".contains(c)) {
        return Err(error("Server URL must contain a host, without credentials, query or fragment"));
    }
    Ok(if value.ends_with("/ov/v1") { value.into() } else { format!("{value}/ov/v1") })
}

pub fn key_path(config: &Config) -> Result<PathBuf> {
    Ok(if let Some(path)=environment(config,"OPENVIKING_CLI_CONFIG_FILE") {PathBuf::from(path)}
        else {home(config)?.join(".openviking/ovcli.conf")})
}

fn credentials(config: &Config) -> Result<Value> {
    let path = key_path(config)?;
    if !path.exists() { return Ok(json!({})); }
    let bytes = cam_server::config::private_read(&path)
        .map_err(|_| error("OV key file must be a readable private file owned by this user"))?;
    if bytes.len() > 65536 { return Err(error("OV key file is too large")); }
    let value: Value = serde_json::from_slice(&bytes).map_err(|_| error("OV key file contains invalid JSON"))?;
    if !value.is_object() { return Err(error("OV key file must contain a JSON object")); }
    Ok(value)
}

pub fn inspect(config: &Config) -> Result<Value> {
    let data = credentials(config)?;
    let mut server = server_override(config);
    if server.is_empty() {
        let root = environment(config,"TEAM_MEM_HOME").map(PathBuf::from).unwrap_or(home(config)?.join(".ov-mem")).join("ov-mem.json");
        if let Ok(bytes) = std::fs::read(root) {
            if let Ok(settings) = serde_json::from_slice::<Value>(&bytes) {
                server = settings["v1_url"].as_str().unwrap_or("").into();
            }
        }
    }
    if server.is_empty() { server = data["url"].as_str().unwrap_or(DEFAULT_SERVER).into(); }
    api_url(&server)?;
    Ok(json!({"server":server,"key_present":data["api_key"].as_str().map(|s|!s.is_empty()).unwrap_or(false),
        "key_file":key_path(config)?}))
}

fn updated(config: &Config, server: &str, key: &str) -> Result<Value> {
    api_url(server)?;
    let mut data = credentials(config)?;
    if !key.is_empty() {
        if key.len() > 8192 || key.chars().any(char::is_control) { return Err(error("API key contains invalid characters")); }
        data["api_key"] = json!(key);
    }
    if data["api_key"].as_str().unwrap_or("").is_empty() {
        return Err(error("No OV key: run ov-join setup or enter your own API key"));
    }
    data["url"] = json!(server.trim().trim_end_matches('/').trim_end_matches("/ov/v1"));
    Ok(data)
}

pub fn save(config: &Config, server: &str, key: &str) -> Result<Config> {
    let result = configured(config,server,&key_path(config)?)?;
    let data = updated(config, server, key)?;
    if credentials(config)? != data {
        crate::config::save_json(&key_path(config)?, &data).map_err(|_| error("Cannot save private OV key file"))?;
    }
    Ok(result)
}

pub fn default_argv() -> Vec<String> {
    vec!["/opt/cam/shared/tools/node/latest/bin/node".into(),
        "/opt/cam/shared/tools/openviking/marketplace/ov-mem/bin/ov.mjs".into(), "provider".into(), "--stdio".into()]
}

struct TemporaryKey(PathBuf);
impl Drop for TemporaryKey {
    fn drop(&mut self) { let _ = std::fs::remove_file(self.0.join("ovcli.conf")); let _ = std::fs::remove_dir(&self.0); }
}

/// Check an unsaved draft with a separate provider and private temporary key
/// file. Neither the live provider nor the user's saved configuration changes.
pub async fn check(mut config: Config, server: String, key: String) -> Result<Value> {
    let prepare = tokio::task::spawn_blocking(move || -> Result<_> {
        let data = updated(&config, &server, &key)?;
        let dir = std::env::temp_dir().join(format!("cam-ov-check-{}", cam_protocol::id()));
        cam_server::config::private_dir(&dir, false)?;
        let temp = TemporaryKey(dir);
        crate::config::save_json(&temp.0.join("ovcli.conf"), &data).map_err(|_| error("Cannot prepare private connection check"))?;
        config = configured(&config,&server,&temp.0.join("ovcli.conf"))?;
        Ok((config, temp))
    }).await??;
    let (config, _temporary_key) = prepare;
    let client = Client::new(&tokio::runtime::Handle::current(), config);
    let result = async {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(8);
        while client.status().state != "ready" {
            if std::time::Instant::now() > deadline || !client.status().error.is_empty() {
                return Err(error("OV provider unavailable; check Advanced provider and Server"));
            }
            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        }
        let health = client.request("health.get", json!({})).await.map_err(|e|error(&format!("Connection test failed ({})", e.code)))?;
        if health["ok"] != true { return Err(error("OV service is not healthy; check Server and network")); }
        let who = client.request("identity.get", json!({})).await.map_err(|e|error(&format!("Account check failed ({})", e.code)))?;
        Ok(json!({"ok":true,"account":who["user"]}))
    }.await;
    let _ = client.configure(Config::default());
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn endpoints_and_private_key_updates_preserve_unrelated_settings() {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(api_url("https://host:1933/").unwrap(), "https://host:1933/ov/v1");
        assert_eq!(api_url("https://host/ov/v1").unwrap(), "https://host/ov/v1");
        for s in ["host", "http://", concat!("http://", "user:key", "@host"), "http://host?key=secret", "http://bad host"] { assert!(api_url(s).is_err()); }
        let dir = std::env::temp_dir().join(format!("cam-ov-settings-{}", cam_protocol::id()));
        let path = dir.join("ovcli.conf");
        let config = configured(&Config::default(),DEFAULT_SERVER,&path).unwrap();
        assert!(save(&config, DEFAULT_SERVER, "").is_err());
        crate::config::save_json(&path, &json!({"api_key":"old-key","url":DEFAULT_SERVER,"preserve":42})).unwrap();
        let saved = save(&config, "https://custom/ov/v1", "").unwrap();
        assert!(saved.enabled);
        let data = credentials(&saved).unwrap();
        assert_eq!(data["api_key"], "old-key"); assert_eq!(data["preserve"], 42); assert_eq!(data["url"], "https://custom");
        assert!(!inspect(&saved).unwrap().to_string().contains("old-key"));
        assert!(!serde_json::to_string(&saved).unwrap().contains("old-key"));
        save(&saved, "https://custom", "new-key").unwrap();
        assert_eq!(credentials(&saved).unwrap()["api_key"], "new-key");
        assert_eq!(std::fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        assert!(save(&saved, "bad-url", "not-written").is_err());
        assert_eq!(credentials(&saved).unwrap()["api_key"], "new-key");
        std::fs::remove_dir_all(dir).unwrap();
    }
}
