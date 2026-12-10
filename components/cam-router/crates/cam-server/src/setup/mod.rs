//! Owner-only native installation. Requests and results retain the Client's
//! existing protocol; setup errors contain controlled codes, never tool output.
mod bundle;
mod files;
mod service;
mod version;

use cam_core::{process, runtime::Environment};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    path::{Path, PathBuf},
    time::Duration,
};
pub use version::Version;

#[derive(Debug)]
pub struct Error(pub &'static str);
impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for Error {}
impl From<std::io::Error> for Error {
    fn from(_: std::io::Error) -> Self {
        Self("setup_failed")
    }
}
impl From<serde_json::Error> for Error {
    fn from(_: serde_json::Error) -> Self {
        Self("setup_failed")
    }
}
pub type Result<T> = std::result::Result<T, Error>;

#[derive(Clone, Debug, Default, Deserialize, Serialize)]
#[serde(default)]
pub struct Request {
    pub mode: String,
    pub version: String,
    pub target: Option<String>,
    pub size: Option<u64>,
    pub sha256: Option<String>,
    pub server_sha256: Option<String>,
    pub camc_version: Option<String>,
    pub sdk_version: Option<String>,
    pub camc_sha256: Option<String>,
    pub camc_engine: Option<String>,
    pub bundle: Option<PathBuf>,
    pub config: Option<PathBuf>,
    pub expected_node: Option<String>,
    pub client_id: Option<String>,
    pub restart: bool,
}
impl Request {
    pub fn validate(&self) -> Result<()> {
        Version::parse(&self.version)?;
        for value in [&self.camc_version, &self.sdk_version]
            .into_iter()
            .flatten()
        {
            Version::parse(value)?;
        }
        if !matches!(self.mode.as_str(), "probe" | "install") {
            return Err(Error("invalid_mode"));
        }
        Ok(())
    }
    pub fn minimum_cli(&self) -> Result<Version> {
        Version::parse(self.camc_version.as_deref().unwrap_or("0.0.0"))
    }
    pub fn minimum_sdk(&self) -> Result<Version> {
        Version::parse(self.sdk_version.as_deref().unwrap_or("0.0.0"))
    }
    pub fn with_manifest(mut self) -> Result<Self> {
        if let Some(bundle) = &self.bundle {
            let manifest: Value =
                serde_json::from_slice(&std::fs::read(files::sibling(bundle, ".json"))?)?;
            macro_rules! text {
                ($field:ident) => {
                    if let Some(value) = manifest.get(stringify!($field)) {
                        self.$field = Some(value.as_str().ok_or(Error("invalid_bundle"))?.into());
                    }
                };
            }
            if let Some(value) = manifest.get("version") {
                self.version = value.as_str().ok_or(Error("invalid_version"))?.into();
            }
            text!(target);
            text!(sha256);
            text!(server_sha256);
            text!(camc_version);
            text!(sdk_version);
            text!(camc_sha256);
            text!(camc_engine);
            if let Some(value) = manifest.get("size") {
                self.size = Some(value.as_u64().ok_or(Error("invalid_bundle"))?);
            }
            self.mode = "install".into();
        }
        self.validate()?;
        Ok(self)
    }
}

#[derive(Clone)]
pub struct Context {
    pub home: PathBuf,
    pub hostname: String,
    pub architecture: String,
    pub env: Environment,
    pub cwd: PathBuf,
}
impl Context {
    pub fn from_process() -> Result<Self> {
        let paths = cam_core::paths::CamPaths::from_env().map_err(|_| Error("setup_failed"))?;
        Ok(Self {
            home: paths.home,
            hostname: crate::config::hostname().map_err(|_| Error("setup_failed"))?,
            architecture: std::env::consts::ARCH.into(),
            env: cam_core::runtime::Runtime::inherited(),
            cwd: std::env::current_dir()?,
        })
    }
    pub fn target(&self) -> String {
        format!("{}-unknown-linux-musl", self.architecture)
    }
    pub async fn command(
        &self,
        program: &Path,
        args: &[&str],
        seconds: u64,
    ) -> Result<process::Output> {
        let args = args
            .iter()
            .map(std::ffi::OsString::from)
            .collect::<Vec<_>>();
        let mut env = self.env.clone();
        env.insert("HOME".into(), self.home.as_os_str().to_owned());
        process::run_with(
            program,
            &args,
            Some(&env),
            Some(&self.cwd),
            Duration::from_secs(seconds),
        )
        .await
        .map_err(|_| Error("setup_failed"))
    }
    pub async fn run(&self, request: Request, upload: Option<&[u8]>) -> Result<Value> {
        #[cfg(not(target_os = "linux"))]
        return Err(Error("requires_linux"));
        request.validate()?;
        let root = self.home.join(".cam/server");
        files::private_dir(&root)?;
        // The canonical CLI and user-bin entries belong to the shared Home,
        // not a hostname. Python setup and Desktop/Mobile use this lock too.
        let lock = files::lock(&root.join("setup.lock"))?;
        let result = service::ensure(self, &request, &root, upload).await;
        drop(lock);
        result
    }
}

pub async fn cli(request: Request, upload: Option<&[u8]>) -> Result<Value> {
    Context::from_process()?
        .run(request.with_manifest()?, upload)
        .await
}

/// Private bootstrap entrypoint: one JSON argument plus bounded release stdin.
pub async fn stdio(args: &[String]) -> i32 {
    let result = async {
        if args.len() != 1 {
            return Err(Error("setup_failed"));
        }
        let request: Request = serde_json::from_str(&args[0])?;
        let request = request.with_manifest()?;
        let mut data = Vec::new();
        if request.mode == "install" && request.bundle.is_none() {
            use tokio::io::AsyncReadExt;
            let mut input = tokio::io::stdin().take(32 * 1024 * 1024 + 1);
            tokio::time::timeout(Duration::from_secs(120), input.read_to_end(&mut data))
                .await
                .map_err(|_| Error("setup_failed"))??;
        }
        Context::from_process()?.run(request, Some(&data)).await
    }
    .await;
    match result {
        Ok(value) => {
            println!("{value}");
            0
        }
        Err(error) => {
            println!("{}", serde_json::json!({"setup_error":error.0}));
            2
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn shared_home_setup_lock_is_not_per_hostname() {
        let home = std::env::temp_dir().join(format!("cam-shared-lock-{}", uuid::Uuid::new_v4().simple()));
        let root = home.join(".cam/server");
        files::private_dir(&root).unwrap();
        let guard = files::lock(&root.join("setup.lock")).unwrap();
        let ctx = Context { home: home.clone(), hostname: "another-host".into(), architecture: "x86_64".into(),
            env: cam_core::runtime::Environment::new(), cwd: home.clone() };
        let result = ctx.run(Request { mode: "probe".into(), version: "99.0.0".into(), ..Default::default() }, None).await;
        assert_eq!(result.unwrap_err().0, "setup_busy");
        drop(guard);
        std::fs::remove_dir_all(home).unwrap();
    }
}
