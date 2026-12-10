//! Compatibility with the existing machine-tunnel and Desktop fleet mailboxes.
//! The current Server IPC protocol takes precedence at the CLI boundary. This
//! module never calls installed Python, discovers real nodes, or starts services
//! implicitly. Once any request bytes might have reached a peer, transport
//! failure is terminal: silently queuing/retrying could execute a command twice.
pub mod bridge;
pub mod daemon;
pub mod keeper;
pub mod service;
pub mod ssh;
pub mod tunnel;
pub mod wire;

use crate::{file, io_error, paths::CamPaths, runtime::Environment, Error, Result};
use serde_json::{json, Value};
use std::{
    fs,
    io::Read,
    path::{Path, PathBuf},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

pub const FRAME_CAP: usize = 4 * 1024 * 1024;
pub const GLOBAL_FLAGS: &[&str] = &["--json", "-v", "--verbose"];
pub const TARGETED_VERBS: &[&str] = &["status", "capture", "send", "key"];

#[derive(Clone)]
pub struct Context {
    pub paths: CamPaths,
    pub env: Environment,
}
#[derive(Debug)]
pub enum Route {
    Machine(Value, Vec<String>),
    Bridge(Vec<String>),
}
enum Destination {
    Machine(Value),
    Bridge,
}
#[derive(Debug, PartialEq)]
pub struct Output {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}
impl Output {
    pub fn error(code: i32, text: impl Into<String>) -> Self {
        Self {
            code,
            stdout: String::new(),
            stderr: text.into(),
        }
    }
}
pub fn invalid(text: impl Into<String>) -> Error {
    Error::InvalidInput(text.into())
}
pub fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}
pub fn name(value: &str) -> Result<&str> {
    if value.is_empty()
        || matches!(value, "." | "..")
        || !value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
    {
        return Err(invalid(format!("bad machine/bridge name {value:?}")));
    }
    Ok(value)
}
pub fn read_json(path: &Path) -> Option<Value> {
    let mut bytes = Vec::new();
    fs::File::open(path)
        .ok()?
        .take((FRAME_CAP + 1) as u64)
        .read_to_end(&mut bytes)
        .ok()?;
    if bytes.len() > FRAME_CAP {
        return None;
    }
    cam_json::parse(&bytes).ok()
}
pub fn write_json(path: &Path, value: &Value) -> Result<()> {
    let mut bytes = serde_json::to_vec(value).map_err(|e| file::json_error(path, e))?;
    bytes.push(b'\n');
    file::atomic_write(path, &bytes)
}
pub fn files(path: &Path) -> Vec<PathBuf> {
    let mut files = fs::read_dir(path)
        .ok()
        .into_iter()
        .flatten()
        .filter_map(|e| e.ok().map(|e| e.path()))
        .collect::<Vec<_>>();
    files.sort();
    files
}
pub fn json_files(path: &Path) -> Vec<PathBuf> {
    files(path)
        .into_iter()
        .filter(|p| p.extension().and_then(|p| p.to_str()) == Some("json"))
        .collect()
}
pub fn fresh(card: &Value, seconds: f64, at: f64) -> bool {
    if !card.is_object() {
        return false;
    }
    let timestamp = match card.get("ts") {
        None | Some(Value::Null) => 0.0,
        Some(value) => match value
            .as_f64()
            .or_else(|| value.as_str()?.parse().ok())
            .or_else(|| value.as_bool().map(|b| if b { 1.0 } else { 0.0 }))
        {
            Some(n) if n.is_finite() => n,
            _ => return false,
        },
    };
    at - timestamp <= seconds
}
pub fn timeout(env: &Environment, key: &str, default: f64, minimum: f64) -> Duration {
    let n = env
        .get_str(key)
        .and_then(|s| s.parse::<f64>().ok())
        .map(|n| n / 1000.0)
        .filter(|n| n.is_finite())
        .unwrap_or(default)
        .max(minimum);
    Duration::from_secs_f64(n.min(365.0 * 24.0 * 3600.0))
}
pub fn target_pos<S: AsRef<std::ffi::OsStr>>(argv: &[S]) -> Option<usize> {
    use std::os::unix::ffi::OsStrExt;
    let i = argv
        .iter()
        .position(|a| !GLOBAL_FLAGS.contains(&a.as_ref().to_str().unwrap_or("")))?;
    let pos = if TARGETED_VERBS.contains(&argv[i].as_ref().to_str().unwrap_or("")) {
        i + 1
    } else if argv[i].as_ref() == "msg"
        && argv.get(i + 1).and_then(|s| s.as_ref().to_str()) == Some("send")
    {
        i + 2
    } else {
        return None;
    };
    argv.get(pos)
        .filter(|v| !v.as_ref().as_bytes().starts_with(b"-"))
        .map(|_| pos)
}
pub fn ferry<S: AsRef<std::ffi::OsStr> + Clone + From<&'static str>>(argv: &[S]) -> Vec<S> {
    let i = argv
        .iter()
        .position(|a| !GLOBAL_FLAGS.contains(&a.as_ref().to_str().unwrap_or("")))
        .unwrap_or(argv.len());
    let mut out = argv[i..].to_vec();
    if argv[..i].iter().any(|s| s.as_ref() == "--json")
        && !out.iter().any(|s| s.as_ref() == "--json")
    {
        out.push("--json".into());
    }
    out
}
pub fn from_agent(env: &Environment) -> Option<String> {
    let socket = env.get_str("TMUX")?.split(',').next()?;
    let base = Path::new(socket).file_name()?.to_str()?;
    let id = base.strip_prefix("cam-")?.strip_suffix(".sock")?;
    (!id.is_empty()).then(|| id.to_owned())
}
pub fn request(argv: &[String], env: &Environment) -> Value {
    json!({"id":uuid::Uuid::new_v4().simple().to_string(),"argv":argv,"from":{"agent":from_agent(env)},"ts":now()})
}
pub fn emit(value: &Value) -> Output {
    if value["ok"].as_bool() == Some(true) {
        Output {
            code: 0,
            stdout: value
                .get("text")
                .filter(|v| !v.is_null())
                .map(|v| format!("{}\n", text(v)))
                .unwrap_or_default(),
            stderr: String::new(),
        }
    } else {
        let mut err = format!(
            "camc: {}\n",
            value
                .get("error")
                .filter(|v| !v.is_null() && **v != "")
                .map(text)
                .unwrap_or_else(|| "unknown error".into())
        );
        for candidate in value["candidates"].as_array().into_iter().flatten() {
            err.push_str(&format!("{}\n", text(candidate)));
        }
        Output::error(1, err)
    }
}
pub fn text(value: &Value) -> String {
    value
        .as_str()
        .map(str::to_owned)
        .unwrap_or_else(|| value.to_string())
}

impl Context {
    pub fn new(paths: &CamPaths, env: &Environment) -> Self {
        Self {
            paths: paths.clone(),
            env: env.clone(),
        }
    }
    pub fn mailbox(&self) -> PathBuf {
        self.paths.cam_dir.join("camb")
    }
    pub fn machines(&self) -> Result<Vec<Value>> {
        let path = self.paths.cam_dir.join("machines.json");
        if !path.exists() {
            return Ok(Vec::new());
        }
        let value = read_json(&path).ok_or_else(|| invalid("cannot read legacy machines.json"))?;
        Ok(value
            .as_array()
            .ok_or_else(|| invalid("legacy machines.json must be an array"))?
            .iter()
            .filter(|v| v["type"] == "ssh")
            .cloned()
            .collect())
    }
    pub fn route(&self, argv: &[String]) -> Result<Option<Route>> {
        let args = ferry(argv);
        Ok(match self.destination(&args)? {
            Some(Destination::Machine(machine)) => Some(Route::Machine(machine, args)),
            Some(Destination::Bridge) => Some(Route::Bridge(
                if args.first().map(String::as_str) == Some("list") {
                    args.into_iter()
                        .filter(|s| !matches!(s.as_str(), "-a" | "--all"))
                        .collect()
                } else {
                    args
                },
            )),
            None => None,
        })
    }
    /// Select a destination before encoding argv for the legacy wire. Raw
    /// local arguments need no remote envelope and keep their OS spelling.
    pub fn needs_remote<S: AsRef<std::ffi::OsStr>>(&self, argv: &[S]) -> Result<bool> {
        let argv = argv
            .iter()
            .map(|s| s.as_ref().to_owned())
            .collect::<Vec<_>>();
        Ok(self.destination(&ferry(&argv))?.is_some())
    }
    fn destination<S: AsRef<std::ffi::OsStr>>(&self, args: &[S]) -> Result<Option<Destination>> {
        use std::os::unix::ffi::OsStrExt;
        if args.first().and_then(|s| s.as_ref().to_str()) == Some("list") {
            if args
                .iter()
                .any(|s| matches!(s.as_ref().to_str(), Some("-a" | "--all")))
            {
                return Ok(Some(Destination::Bridge));
            }
            return Ok(None);
        }
        let pos = match target_pos(&args) {
            Some(pos) => pos,
            None => return Ok(None),
        };
        let reference = args[pos].as_ref();
        let text = cam_json::UnixText::from_os(reference);
        if reference.as_bytes().contains(&b':') {
            // Registered prefixes are Unicode. A prefix ending before the
            // first escaped byte still takes priority over a local alias.
            let prefix = match std::str::from_utf8(reference.as_bytes()) {
                Ok(s) => s,
                Err(e) => std::str::from_utf8(&reference.as_bytes()[..e.valid_up_to()]).unwrap(),
            };
            if let Some(machine) = tunnel::resolve_machine(prefix, &self.machines()?) {
                return Ok(Some(Destination::Machine(machine)));
            }
            // Keep existing local-colon-name behavior. A registered machine
            // prefix wins; a known local agent otherwise stays local.
            if let Some(record) =
                crate::store::AgentStore::new(self.paths.agents()).get_text(&text)?
            {
                if crate::info::same_host(record.text("hostname"), &crate::info::hostname()?) {
                    return Ok(None);
                }
            }
            return Ok(Some(Destination::Bridge));
        }
        if self.mailbox().join("outbox").is_dir()
            && crate::store::AgentStore::new(self.paths.agents())
                .get_text(&text)?
                .is_none()
        {
            return Ok(Some(Destination::Bridge));
        }
        Ok(None)
    }
    /// Materialize client-only files/stdin exactly once before a request exists.
    pub fn resolve_send_io(&self, argv: &[String], stdin: &mut impl Read) -> Result<Vec<String>> {
        if argv.first().map(String::as_str) != Some("send") {
            return Ok(argv.to_vec());
        }
        let mut out = Vec::new();
        let mut i = 0;
        while i < argv.len() {
            let content = if matches!(argv[i].as_str(), "--file" | "-f") && i + 1 < argv.len() {
                let p = Path::new(&argv[i + 1]);
                i += 2;
                Some(fs::read_to_string(p).map_err(|e| io_error(p, e))?)
            } else if argv[i] == "--stdin" {
                i += 1;
                let mut s = String::new();
                stdin
                    .read_to_string(&mut s)
                    .map_err(|e| io_error(Path::new("stdin"), e))?;
                Some(s)
            } else {
                None
            };
            if let Some(content) = content {
                out.extend(["--text".into(), content]);
            } else {
                out.push(argv[i].clone());
                i += 1;
            }
        }
        Ok(out)
    }
    pub async fn submit(&self, route: Route, stdin: &mut impl Read) -> Result<Output> {
        match route {
            Route::Machine(machine, args) => {
                self.tunnel_submit(&machine, &self.resolve_send_io(&args, stdin)?)
                    .await
            }
            Route::Bridge(args) => {
                if !self.mailbox().join("outbox").is_dir() {
                    return self.bridge_submit(&args).await;
                }
                self.bridge_submit(&self.resolve_send_io(&args, stdin)?)
                    .await
            }
        }
    }
    pub(crate) async fn poll_inbox(&self, path: &Path, wait: Duration) -> Result<Option<Output>> {
        let deadline = tokio::time::Instant::now() + wait;
        while tokio::time::Instant::now() < deadline {
            if let Some(value) = read_json(path).filter(|v| v.is_object()) {
                let output = emit(&value);
                fs::remove_file(path).map_err(|e| io_error(path, e))?;
                return Ok(Some(output));
            }
            tokio::time::sleep(
                Duration::from_millis(200)
                    .min(deadline.saturating_duration_since(tokio::time::Instant::now())),
            )
            .await;
        }
        Ok(None)
    }
    pub(crate) fn uncertain(&self, home: &Path, req: &Value) -> Result<Output> {
        let id = req["id"].as_str().unwrap();
        write_json(&home.join("uncertain").join(format!("{id}.json")), req)?;
        Ok(Output::error(
            2,
            format!("camc: remote delivery unknown (id {id}); request was not queued or retried\n"),
        ))
    }
}
