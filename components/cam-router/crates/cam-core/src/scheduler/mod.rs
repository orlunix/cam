//! Host jobs and per-agent prompt loops. Storage, scheduling and execution are
//! independent so the CLI and Server can share the same native implementation.
pub mod daemon;
pub mod loops;
pub mod runner;
pub mod schedule;
pub mod store;

use crate::{paths::CamPaths, runtime::Environment, Error, Result};
use cam_json::{unix_json as json, UnixValue as Value};
use std::path::PathBuf;

#[derive(Clone)]
pub struct Context {
    pub paths: CamPaths,
    pub executable: PathBuf,
    pub env: Environment,
}
pub fn invalid(text: impl Into<String>) -> Error {
    Error::InvalidInput(text.into())
}
pub fn string<'a>(value: &'a Value, key: &str) -> &'a str {
    value.get(key).and_then(Value::as_str).unwrap_or("")
}
pub fn number(value: &Value, default: i64) -> i64 {
    value
        .as_i64()
        .or_else(|| value.as_str().and_then(|s| s.trim().parse().ok()))
        .or_else(|| value.as_bool().map(i64::from))
        .or_else(|| value.as_f64().map(|n| n as i64))
        .unwrap_or(default)
}
pub fn enabled(value: &Value) -> bool {
    value
        .get("enabled")
        .map(crate::record::unix_truthy)
        .unwrap_or(true)
}
pub fn number_or(value: &Value, default: i64) -> i64 {
    if crate::record::unix_truthy(value) {
        number(value, default)
    } else {
        default
    }
}
pub fn integer(value: &Value) -> Result<i64> {
    value
        .as_i64()
        .or_else(|| value.as_str().and_then(|s| s.trim().parse().ok()))
        .or_else(|| value.as_bool().map(i64::from))
        .or_else(|| value.as_f64().filter(|n| n.is_finite()).map(|n| n as i64))
        .ok_or_else(|| invalid("invalid scheduler integer"))
}
pub fn same_host(a: &str, b: &str) -> bool {
    a.split('.').next() == b.split('.').next()
}
pub fn id() -> String {
    uuid::Uuid::new_v4().simple().to_string()[..8].into()
}
pub fn safe_id(id: &str) -> Result<()> {
    if id.is_empty()
        || !matches!(
            std::path::Path::new(id)
                .components()
                .collect::<Vec<_>>()
                .as_slice(),
            [std::path::Component::Normal(_)]
        )
    {
        return Err(invalid("invalid scheduler record ID"));
    }
    Ok(())
}
impl Context {
    pub fn from_process(paths: &CamPaths) -> Result<Self> {
        let executable = match std::env::current_exe() {
            Ok(path) => path,
            Err(_) => {
                // Read-only commands also work without /proc/self/exe. Resolve
                // argv[0], never an unrelated installed Python fallback.
                let path = PathBuf::from(
                    std::env::args_os()
                        .next()
                        .ok_or_else(|| invalid("cannot locate native camc"))?,
                );
                crate::process::executable_in_path(
                    path.as_os_str(),
                    &std::env::var_os("PATH").unwrap_or_default(),
                )
                .unwrap_or(crate::runtime::absolute(&path)?)
            }
        };
        let mut env = crate::runtime::Runtime::inherited();
        env.insert("HOME".into(), paths.home.as_os_str().to_owned());
        Ok(Self {
            paths: paths.clone(),
            executable,
            env,
        })
    }
    pub fn creator(&self) -> Value {
        let session = self.env.get_str("CAMC_TMUX_SESSION").or_else(|| {
            self.env
                .get("TMUX")
                .filter(|s| !s.is_empty())
                .and_then(|_| self.env.get_str("CAMC_AGENT_ID"))
        });
        if let Some(session) = session.filter(|s| s.starts_with("cam-")) {
            return json!({"type":"agent","agent_id":session[4..].chars().take(8).collect::<String>(),"agent_name":self.env.get_str("CAMC_AGENT_NAME").unwrap_or(""),"tmux_session":session});
        }
        let mut buffer = [0i8; 4096];
        let tty = if unsafe { libc::isatty(0) } != 0
            && unsafe { libc::ttyname_r(0, buffer.as_mut_ptr(), buffer.len()) } == 0
        {
            unsafe { std::ffi::CStr::from_ptr(buffer.as_ptr()) }
                .to_string_lossy()
                .into_owned()
        } else {
            String::new()
        };
        json!({"type":"human","user":self.env.get_str("USER").filter(|s|!s.is_empty()).or_else(||self.env.get_str("LOGNAME")).unwrap_or(""),"tty":tty})
    }
    pub fn root(&self) -> PathBuf {
        self.paths.cam_dir.join("cron")
    }
    pub fn jobs(&self) -> store::JobStore {
        store::JobStore::new(&self.paths)
    }
    pub fn loops(&self, owner: &str) -> Result<store::LoopStore> {
        store::LoopStore::new(&self.paths, owner)
    }
    pub fn emit(&self, kind: &str, detail: Value) {
        // Mirrored events contain Unicode host/record IDs; complete command
        // payloads remain in the lossless scheduler records and run log.
        if let Ok(detail) = detail.into_unicode() {
            let _ =
                crate::events::EventStore::new(self.paths.events()).append("cron", kind, detail);
        }
    }
}
