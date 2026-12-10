//! Optional in-process mTLS entry. Reuses the legacy private credential/profile
//! format; it owns no routes, message queues, or agent operation implementation.
use crate::config::{self, Config};
use cam_protocol::{error, Result};
use rustls::{
    server::AllowAnyAuthenticatedClient, Certificate, PrivateKey, RootCertStore, ServerConfig,
};
use serde_json::{json, Value};
use std::{
    fs,
    io::Cursor,
    net::{IpAddr, SocketAddr},
    path::{Path, PathBuf},
    sync::Arc,
};
use tokio::net::TcpListener;
use tokio_rustls::TlsAcceptor;

fn field<'a>(v: &'a Value, name: &str) -> Result<&'a str> {
    v[name]
        .as_str()
        .ok_or_else(|| error("invalid private TCP configuration"))
}
fn certs(path: &Path) -> Result<Vec<Certificate>> {
    Ok(
        rustls_pemfile::certs(&mut Cursor::new(config::private_read(path)?))?
            .into_iter()
            .map(Certificate)
            .collect(),
    )
}
fn key(path: &Path) -> Result<PrivateKey> {
    let data = config::private_read(path)?;
    // Credential formats, not an enumerated TLS algorithm preference list.
    match rustls_pemfile::read_one(&mut Cursor::new(&data))? {
        Some(item) => match item {
            rustls_pemfile::Item::RSAKey(v)
            | rustls_pemfile::Item::PKCS8Key(v)
            | rustls_pemfile::Item::ECKey(v) => Ok(PrivateKey(v)),
            _ => Err(error("unsupported private key encoding")),
        },
        None => Err(error("missing TLS private key")),
    }
}
pub struct Endpoint {
    pub listener: TcpListener,
    pub acceptor: TlsAcceptor,
    path: PathBuf,
    cfg: Value,
    main_config: PathBuf,
    epoch: String,
}
impl Endpoint {
    pub async fn bind(main: &Config, epoch: &str) -> Result<Option<Self>> {
        let path = match &main.tcp_config {
            Some(p) => p,
            None => return Ok(None),
        };
        let cfg: Value = serde_json::from_slice(&config::private_read(path)?)?;
        if cfg["enabled"] == false {
            return Ok(None);
        }
        if cfg["node_id"] != main.node_id
            || Path::new(field(&cfg, "socket")?) != main.runtime_dir.join("server.sock")
        {
            return Err(error("TCP configuration Node/socket mismatch"));
        }
        let mut roots = RootCertStore::empty();
        for certificate in certs(Path::new(field(&cfg, "ca")?))? {
            roots.add(&certificate)?;
        }
        if roots.is_empty() {
            return Err(error("missing TLS client CA"));
        }
        let tls = ServerConfig::builder()
            .with_safe_defaults()
            .with_client_cert_verifier(Arc::new(AllowAnyAuthenticatedClient::new(roots)))
            .with_single_cert(
                certs(Path::new(field(&cfg, "cert")?))?,
                key(Path::new(field(&cfg, "key")?))?,
            )?;
        let port = cfg["port"]
            .as_u64()
            .filter(|p| *p == 0 || (1025..=65535).contains(p))
            .ok_or_else(|| error("invalid TCP port"))? as u16;
        let bind: IpAddr = field(&cfg, "bind")?.parse()?;
        let listener = TcpListener::bind(SocketAddr::new(bind, port))
            .await
            .map_err(|_| error("TCP bind failed; saved port was not changed"))?;
        Ok(Some(Self {
            listener,
            acceptor: TlsAcceptor::from(Arc::new(tls)),
            path: path.clone(),
            cfg,
            main_config: main.source_path.clone(),
            epoch: epoch.into(),
        }))
    }
    /// Publish only after the SDK and both listeners are ready. No credentials
    /// are returned through inspect; only private files contain key references.
    pub fn publish(&mut self) -> Result<Value> {
        let directory = self
            .path
            .parent()
            .ok_or_else(|| error("invalid TCP path"))?;
        let port = self.listener.local_addr()?.port();
        self.cfg["port"] = json!(port);
        config::private_write(&self.path, &serde_json::to_vec(&self.cfg)?)?;
        let mut client = self.cfg.clone();
        client["cert"] = json!(directory.join("client.crt"));
        client["key"] = json!(directory.join("client.key"));
        for name in ["enabled", "bind", "script"] {
            client.as_object_mut().unwrap().remove(name);
        }
        let connection = directory.join("client.json");
        config::private_write(&connection, &serde_json::to_vec(&client)?)?;
        let start = fs::read_to_string("/proc/self/stat")?
            .rsplit(')')
            .next()
            .and_then(|s| s.split_whitespace().nth(19))
            .ok_or_else(|| error("process identity unavailable"))?
            .to_owned();
        config::private_write(
            &directory.join("running.json"),
            &serde_json::to_vec(&json!({
            "pid":std::process::id(), "version":crate::VERSION, "mode":"integrated",
            "server_config":self.main_config,"server_epoch":self.epoch,"start_time":start}))?,
        )?;
        Ok(
            json!({"enabled":true,"running":true,"mode":"integrated","pid":std::process::id(),
            "port":port,"node_id":self.cfg["node_id"],"connection_file":connection}),
        )
    }
}
impl Drop for Endpoint {
    fn drop(&mut self) {
        if let Some(dir) = self.path.parent() {
            let path = dir.join("running.json");
            if let Ok(raw) = config::private_read(&path) {
                if let Ok(value) = serde_json::from_slice::<Value>(&raw) {
                    if value["server_epoch"] == self.epoch {
                        let _ = fs::remove_file(path);
                    }
                }
            }
        }
    }
}
