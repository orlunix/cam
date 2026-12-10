//! Optional OV process transport. Nothing in the daemon, router or agent SDK
//! depends on this module. The UI never awaits provider I/O on its render thread.
use cam_protocol::id;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::{BTreeSet, VecDeque},
    path::Path,
    process::Stdio,
    sync::Arc,
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
    process::{Child, ChildStdin, ChildStdout, Command},
    sync::{mpsc, oneshot, watch, Semaphore},
    time::{timeout, Instant},
};

pub const PROTOCOL: &str = "ov-provider/1";
pub const MAX_FRAME: usize = 256 * 1024;
const BACKOFF: Duration = Duration::from_secs(30);

#[derive(Clone, Default, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Config {
    pub enabled: bool,
    pub argv: Vec<String>,
}
impl Config {
    pub fn validate(&self) -> std::result::Result<(), Failure> {
        if self.enabled && (self.argv.is_empty() || self.argv[0].trim().is_empty()) {
            return Err(Failure::before(
                "not_installed",
                "Configure the OV provider argv first",
            ));
        }
        if self.argv.len() > 64
            || self
                .argv
                .iter()
                .any(|s| s.len() > 16384 || s.contains('\0'))
        {
            return Err(Failure::before(
                "invalid_config",
                "Invalid OV provider argv",
            ));
        }
        if serde_json::to_vec(self)
            .map(|b| b.len() > 16384)
            .unwrap_or(true)
        {
            return Err(Failure::before(
                "invalid_config",
                "Teams configuration exceeds 16 KiB",
            ));
        }
        Ok(())
    }
    pub fn load(path: &Path) -> std::result::Result<Self, Failure> {
        if !path.exists() {
            return Ok(Self::default());
        }
        if std::fs::metadata(path)
            .map(|m| m.len() > 16384)
            .unwrap_or(true)
        {
            return Err(Failure::before(
                "invalid_config",
                "Teams configuration is too large or unreadable",
            ));
        }
        let bytes = cam_server::config::private_read(path).map_err(|_| {
            Failure::before("invalid_config", "Cannot read private Teams configuration")
        })?;
        if bytes.len() > 16384 {
            return Err(Failure::before(
                "invalid_config",
                "Teams configuration is too large",
            ));
        }
        let config: Self = serde_json::from_slice(&bytes)
            .map_err(|_| Failure::before("invalid_config", "Invalid Teams configuration JSON"))?;
        config.validate()?;
        Ok(config)
    }
    pub fn save(&self, path: &Path) -> std::result::Result<(), Failure> {
        self.validate()?;
        crate::config::save_json(path, self).map_err(|_| {
            Failure::before("invalid_config", "Cannot save private Teams configuration")
        })
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Failure {
    pub code: String,
    pub message: String,
    pub outcome: String,
}
impl Failure {
    fn before(code: &str, message: &str) -> Self {
        Self {
            code: code.into(),
            message: display_text(message, 300),
            outcome: "not_started".into(),
        }
    }
    fn transport(message: &str, mutation: bool) -> Self {
        let mut value = Self::before("unavailable", message);
        if mutation {
            value.outcome = "unknown".into();
        }
        value
    }
}
pub type Answer = std::result::Result<Value, Failure>;

#[derive(Clone, Debug)]
pub struct Status {
    pub state: String,
    pub capabilities: BTreeSet<String>,
    pub revision: u64,
    pub error: String,
    pub cursor: Option<String>,
    seen: VecDeque<String>,
}
impl Default for Status {
    fn default() -> Self {
        Self {
            state: "disabled".into(),
            capabilities: BTreeSet::new(),
            revision: 0,
            error: String::new(),
            cursor: None,
            seen: VecDeque::new(),
        }
    }
}
#[derive(Clone)]
struct Settings {
    generation: u64,
    config: Config,
    shutdown: bool,
}
struct Call {
    generation: u64,
    identity: String,
    method: String,
    params: Value,
    reply: oneshot::Sender<Answer>,
    queued: Instant,
}
struct Inner {
    requests: mpsc::Sender<Call>,
    settings: watch::Sender<Settings>,
    status: watch::Receiver<Status>,
    permits: Arc<Semaphore>,
}
impl Drop for Inner {
    fn drop(&mut self) {
        let mut settings = self.settings.borrow().clone();
        settings.shutdown = true;
        let _ = self.settings.send(settings);
    }
}
#[derive(Clone)]
pub struct Client(Arc<Inner>);
impl Client {
    pub fn new(handle: &tokio::runtime::Handle, config: Config) -> Self {
        let (requests, receiver) = mpsc::channel(4);
        let (settings, changes) = watch::channel(Settings {
            generation: 0,
            config,
            shutdown: false,
        });
        let (state, status) = watch::channel(Status::default());
        handle.spawn(supervise(receiver, changes, state));
        Self(Arc::new(Inner {
            requests,
            settings,
            status,
            permits: Arc::new(Semaphore::new(4)),
        }))
    }
    pub fn status(&self) -> Status {
        self.0.status.borrow().clone()
    }
    pub fn generation(&self) -> u64 {
        self.0.settings.borrow().generation
    }
    pub fn active(&self, generation: u64) -> bool {
        let settings = self.0.settings.borrow();
        settings.generation == generation && settings.config.enabled && !settings.shutdown
    }
    pub fn configure(&self, config: Config) -> std::result::Result<(), Failure> {
        config.validate()?;
        let generation = self.0.settings.borrow().generation.wrapping_add(1);
        self.0
            .settings
            .send(Settings {
                generation,
                config,
                shutdown: false,
            })
            .map_err(|_| Failure::before("unavailable", "OV worker is closed"))
    }
    pub async fn request(&self, method: &str, params: Value) -> Answer {
        if !allowed_method(method) {
            return Err(Failure::before(
                "unsupported",
                "Unsupported provider method",
            ));
        }
        if self.status().state != "ready" {
            return Err(Failure::before("unavailable", "OV provider is not ready"));
        }
        let _permit = self
            .0
            .permits
            .clone()
            .try_acquire_owned()
            .map_err(|_| Failure::before("rate_limited", "OV request queue is full"))?;
        if serde_json::to_vec(&params)
            .map(|b| b.len())
            .unwrap_or(MAX_FRAME)
            > MAX_FRAME - 1024
        {
            return Err(Failure::before(
                "invalid_request",
                "OV request is too large",
            ));
        }
        let (reply, result) = oneshot::channel();
        self.0
            .requests
            .try_send(Call {
                generation: self.0.settings.borrow().generation,
                identity: id(),
                method: method.into(),
                params,
                reply,
                queued: Instant::now(),
            })
            .map_err(|_| Failure::before("rate_limited", "OV request queue is full"))?;
        result
            .await
            .unwrap_or_else(|_| Err(Failure::transport("OV worker closed", mutation(method))))
    }
}

fn allowed_method(method: &str) -> bool {
    matches!(
        method,
        "identity.get"
            | "health.get"
            | "cancel"
            | "updates.subscribe"
            | "updates.resume"
            | "updates.unsubscribe"
            | "conversations.list"
            | "conversations.get"
            | "messages.list"
            | "messages.send"
            | "messages.reply"
            | "messages.mark_read"
            | "messages.mark_done"
            | "operations.get"
            | "memory.search"
            | "memory.read"
            | "memory.create"
            | "memory.update"
            | "notes.list"
            | "notes.read"
            | "notes.create"
            | "notes.reply"
            | "notes.update"
            | "bindings.resolve"
            | "bindings.bind"
            | "deliveries.intent"
            | "deliveries.result"
            | "deliveries.get"
    )
}
fn mutation(method: &str) -> bool {
    matches!(
        method.rsplit('.').next(),
        Some(
            "send"
                | "reply"
                | "mark_read"
                | "mark_done"
                | "create"
                | "update"
                | "intent"
                | "result"
                | "bind"
        )
    )
}
/// Provider strings never become terminal escape sequences or control commands.
pub fn display_text(text: &str, limit: usize) -> String {
    text.chars()
        .filter(|c| !c.is_control() || *c == '\n' || *c == '\t')
        .take(limit)
        .collect()
}

struct Session {
    child: Child,
    group: i32,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
    partial: Vec<u8>,
}
impl Drop for Session {
    fn drop(&mut self) {
        // The child has not been reaped, so its PID/group cannot have been reused.
        if self.group > 0 {
            unsafe {
                libc::kill(-self.group, libc::SIGKILL);
            }
        }
        let _ = self.child.start_kill();
    }
}
impl Session {
    fn spawn(config: &Config) -> std::result::Result<Self, Failure> {
        config.validate()?;
        let mut command = Command::new(&config.argv[0]);
        command.args(&config.argv[1..]).env_clear();
        for key in [
            "HOME",
            "PATH",
            "USER",
            "LOGNAME",
            "LANG",
            "LC_ALL",
            "TZ",
            "TMPDIR",
            "XDG_CONFIG_HOME",
        ] {
            if let Some(value) = std::env::var_os(key) {
                command.env(key, value);
            }
        }
        command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true);
        unsafe {
            command.pre_exec(|| {
                if libc::setpgid(0, 0) == -1 {
                    Err(std::io::Error::last_os_error())
                } else {
                    Ok(())
                }
            });
        }
        let mut child = command.spawn().map_err(|_| {
            Failure::before(
                "not_installed",
                "Cannot start OV provider; check its executable/runtime",
            )
        })?;
        Ok(Self {
            group: child.id().unwrap() as i32,
            input: child.stdin.take().unwrap(),
            output: BufReader::new(child.stdout.take().unwrap()),
            child,
            partial: Vec::new(),
        })
    }
    async fn frame(&mut self) -> std::result::Result<Value, Failure> {
        loop {
            let bytes = self
                .output
                .fill_buf()
                .await
                .map_err(|_| Failure::transport("OV output failed", false))?;
            if bytes.is_empty() {
                return Err(Failure::transport("OV provider exited", false));
            }
            let count = bytes
                .iter()
                .position(|b| *b == b'\n')
                .map(|p| p + 1)
                .unwrap_or(bytes.len());
            if self.partial.len() + count > MAX_FRAME {
                return Err(Failure::before(
                    "invalid_response",
                    "OV frame exceeds 256 KiB",
                ));
            }
            let complete = bytes[count - 1] == b'\n';
            self.partial.extend_from_slice(&bytes[..count]);
            self.output.consume(count);
            if complete {
                let data = std::mem::take(&mut self.partial);
                let value: Value = serde_json::from_slice(&data)
                    .map_err(|_| Failure::before("invalid_response", "OV returned invalid JSON"))?;
                if value["v"] != 1 {
                    return Err(Failure::before(
                        "invalid_response",
                        "Unsupported OV protocol version",
                    ));
                }
                return Ok(value);
            }
        }
    }
    async fn call(
        &mut self,
        identity: &str,
        method: &str,
        params: Value,
        state: &watch::Sender<Status>,
    ) -> std::result::Result<Answer, Failure> {
        let mut frame =
            serde_json::to_vec(&json!({"v":1,"id":identity,"method":method,"params":params}))
                .map_err(|_| Failure::before("invalid_request", "Cannot encode OV request"))?;
        frame.push(b'\n');
        if frame.len() > MAX_FRAME {
            return Ok(Err(Failure::before(
                "invalid_request",
                "OV request is too large",
            )));
        }
        self.input
            .write_all(&frame)
            .await
            .map_err(|_| Failure::transport("OV input failed", mutation(method)))?;
        self.input
            .flush()
            .await
            .map_err(|_| Failure::transport("OV input failed", mutation(method)))?;
        for _ in 0..128 {
            let value = self.frame().await?;
            if event(&value, state)? {
                continue;
            }
            if value["id"] != identity
                || value.get("result").is_some() == value.get("error").is_some()
            {
                return Err(Failure::before(
                    "invalid_response",
                    "OV response correlation/envelope mismatch",
                ));
            }
            if let Some(err) = value.get("error") {
                let code = err["code"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .ok_or_else(|| {
                        Failure::before("invalid_response", "Invalid OV error envelope")
                    })?;
                let mut failure = Failure::transport(
                    err["message"].as_str().unwrap_or("OV request failed"),
                    mutation(method),
                );
                failure.code = display_text(code, 64);
                if err["outcome"] == "not_started" {
                    failure.outcome = "not_started".into();
                }
                return Ok(Err(failure));
            }
            if matches!(method, "updates.subscribe" | "updates.resume") {
                let result = &value["result"];
                state.send_modify(|s| {
                    if result["resync_required"] == true {
                        s.seen.clear();
                        s.revision = s.revision.wrapping_add(1);
                    }
                    s.cursor = result["cursor"]
                        .as_str()
                        .filter(|c| c.len() <= 1024)
                        .map(String::from);
                });
            }
            return Ok(Ok(value["result"].clone()));
        }
        Err(Failure::before(
            "invalid_response",
            "OV event flood; resynchronization required",
        ))
    }
    async fn close(mut self) {
        unsafe {
            libc::kill(-self.group, libc::SIGTERM);
        }
        // Keep the leader unreaped until group cleanup, preventing PID reuse.
        tokio::time::sleep(Duration::from_millis(500)).await;
        unsafe {
            libc::kill(-self.group, libc::SIGKILL);
        }
        let _ = timeout(Duration::from_millis(500), self.child.wait()).await;
        // Drop must not signal a reaped/reused process group.
        self.group = 0;
    }
}
fn event(value: &Value, state: &watch::Sender<Status>) -> std::result::Result<bool, Failure> {
    if value.get("event").is_none() {
        return Ok(false);
    }
    if !value["event"].is_string()
        || value["event_id"]
            .as_str()
            .map(|s| s.is_empty() || s.len() > 128)
            .unwrap_or(true)
        || value.get("id").is_some()
    {
        return Err(Failure::before(
            "invalid_response",
            "Invalid OV event envelope",
        ));
    }
    state.send_modify(|s| {
        let identity = value["event_id"].as_str().unwrap();
        if value["event"] == "resync" {
            s.seen.clear();
            s.cursor = None;
        }
        if s.seen.iter().any(|v| v == identity) {
            return;
        }
        if s.seen.len() == 256 {
            s.seen.pop_front();
        }
        s.seen.push_back(identity.to_string());
        if let Some(cursor) = value["data"]["cursor"].as_str().filter(|s| s.len() <= 1024) {
            s.cursor = Some(cursor.into());
        }
        s.revision = s.revision.wrapping_add(1);
    });
    Ok(true)
}
fn publish(state: &watch::Sender<Status>, phase: &str, failure: Option<&Failure>) {
    state.send_modify(|s| {
        s.state = phase.into();
        s.error = failure.map(|e| e.message.clone()).unwrap_or_default();
        if phase != "ready" {
            s.capabilities.clear();
        }
    });
}

async fn supervise(
    mut calls: mpsc::Receiver<Call>,
    mut settings: watch::Receiver<Settings>,
    state: watch::Sender<Status>,
) {
    let mut session: Option<Session> = None;
    let mut generation = u64::MAX;
    let mut retry = Instant::now();
    let mut failures = 0;
    let mut event_window = Instant::now();
    let mut event_count = 0;
    loop {
        let current = settings.borrow_and_update().clone();
        if current.shutdown {
            break;
        }
        if generation != current.generation {
            generation = current.generation;
            state.send_modify(|s| {
                s.cursor = None;
                s.seen.clear();
            });
            if let Some(old) = session.take() {
                tokio::spawn(old.close());
            }
            failures = 0;
            retry = Instant::now();
        }
        if !current.config.enabled || retry > Instant::now() {
            if !current.config.enabled {
                publish(&state, "disabled", None);
            }
            tokio::select! {
                change = settings.changed() => if change.is_err() { break; },
                call = calls.recv() => match call {
                    Some(call) => { let _ = call.reply.send(Err(Failure::before("unavailable", "OV is disabled or waiting before retry"))); },
                    None => break,
                },
                _ = tokio::time::sleep_until(retry), if current.config.enabled => {},
            }
            continue;
        }
        if session.is_none() {
            publish(&state, "starting", None);
            let opened = match Session::spawn(&current.config) {
                Ok(mut child) => {
                    let hello_id = id();
                    let hello = tokio::select! {
                        answer = timeout(Duration::from_secs(2), child.call(&hello_id, "hello", json!({"protocol":PROTOCOL}), &state)) => Some(answer),
                        _ = settings.changed() => None,
                    };
                    match hello {
                        None => {
                            tokio::spawn(child.close());
                            continue;
                        }
                        Some(Ok(Ok(Ok(value))))
                            if value["protocol"] == PROTOCOL
                                && value["capabilities"].is_array() =>
                        {
                            let caps: BTreeSet<_> = value["capabilities"]
                                .as_array()
                                .unwrap()
                                .iter()
                                .filter_map(Value::as_str)
                                .filter(|s| s.len() <= 64)
                                .take(64)
                                .map(String::from)
                                .collect();
                            state.send_modify(|s| {
                                s.state = "ready".into();
                                s.capabilities = caps;
                                s.error.clear();
                            });
                            session = Some(child);
                            Ok(())
                        }
                        _ => {
                            tokio::spawn(child.close());
                            Err(Failure::before(
                                "invalid_response",
                                "OV handshake failed or timed out",
                            ))
                        }
                    }
                }
                Err(err) => Err(err),
            };
            if let Err(err) = opened {
                publish(&state, "unavailable", Some(&err));
                retry = Instant::now() + BACKOFF;
                continue;
            }
        }
        let child = session.as_mut().unwrap();
        tokio::select! {
            change = settings.changed() => if change.is_err() { break; },
            frame = child.frame() => {
                if event_window.elapsed() >= Duration::from_secs(1) { event_window = Instant::now(); event_count = 0; }
                event_count += 1;
                let valid = if event_count > 128 { Err(Failure::before("invalid_response", "OV event flood; resynchronization required")) }
                else { frame.and_then(|v| event(&v, &state).and_then(|yes|
                    if yes { Ok(()) } else { Err(Failure::before("invalid_response", "Unsolicited OV response")) })) };
                if let Err(err) = valid {
                    publish(&state, "unavailable", Some(&err));
                    if let Some(old) = session.take() { tokio::spawn(old.close()); }
                    retry = Instant::now() + BACKOFF;
                }
            },
            call = calls.recv() => {
                let Some(call) = call else { break };
                if call.reply.is_closed() || call.generation != generation || call.queued.elapsed() > Duration::from_secs(5) {
                    let _ = call.reply.send(Err(Failure::before("cancelled", "OV request expired before submission")));
                    continue;
                }
                let result = tokio::select! {
                    result = timeout(Duration::from_secs(5).saturating_sub(call.queued.elapsed()), child.call(&call.identity, &call.method, call.params, &state)) => match result {
                        Ok(value) => value,
                        Err(_) => Err(Failure::transport("OV request timed out", mutation(&call.method))),
                    },
                    _ = settings.changed() => Err(Failure::transport("OV request cancelled", mutation(&call.method))),
                };
                match result {
                    Ok(answer) => {
                        let authentication_failed = answer.as_ref().err().map(|e| e.code == "unauthenticated").unwrap_or(false);
                        if !mutation(&call.method) {
                            if answer.as_ref().err().map(|e| matches!(e.code.as_str(), "unavailable" | "timeout" | "invalid_response")).unwrap_or(false) {
                                failures += 1;
                            } else if answer.is_ok() { failures = 0; }
                        }
                        let _ = call.reply.send(answer);
                        if authentication_failed {
                            publish(&state, "unauthenticated", Some(&Failure::before("unauthenticated", "OV authentication failed; fix the account and choose Retry")));
                            if let Some(old) = session.take() { tokio::spawn(old.close()); }
                            retry = Instant::now() + Duration::from_secs(365 * 86400);
                        } else if failures >= 3 {
                            publish(&state, "unavailable", Some(&Failure::before("unavailable", "OV read circuit open; retry in 30 seconds")));
                            if let Some(old) = session.take() { tokio::spawn(old.close()); }
                            retry = Instant::now() + BACKOFF;
                        }
                    }
                    Err(mut err) => {
                        if mutation(&call.method) { err.outcome = "unknown".into(); }
                        let _ = call.reply.send(Err(err.clone()));
                        publish(&state, "unavailable", Some(&err));
                        if let Some(old) = session.take() { tokio::spawn(old.close()); }
                        retry = Instant::now() + BACKOFF;
                    }
                }
            }
        }
    }
    if let Some(old) = session.take() {
        old.close().await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, os::unix::fs::PermissionsExt, path::PathBuf};

    struct Fixture {
        path: PathBuf,
        config: Config,
    }
    impl Fixture {
        fn new(mode: &str) -> Self {
            let path = std::env::temp_dir().join(format!("cam-teams-provider-{}", id()));
            fs::create_dir(&path).unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
            Self {
                config: Config {
                    enabled: true,
                    argv: vec![
                        "/bin/python3".into(),
                        "-u".into(),
                        Path::new(env!("CARGO_MANIFEST_DIR"))
                            .join("../../tests/fixtures/teams_provider.py")
                            .display()
                            .to_string(),
                        mode.into(),
                        path.join("events.jsonl").display().to_string(),
                    ],
                },
                path,
            }
        }
        fn rows(&self) -> Vec<Value> {
            fs::read_to_string(self.path.join("events.jsonl"))
                .unwrap_or_default()
                .lines()
                .filter_map(|line| serde_json::from_str(line).ok())
                .collect()
        }
        fn start(&self) -> Client {
            Client::new(&tokio::runtime::Handle::current(), self.config.clone())
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.path);
        }
    }
    async fn phase(client: &Client, expected: &str) {
        timeout(Duration::from_secs(4), async {
            while client.status().state != expected {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap_or_else(|_| panic!("expected {expected}, got {:?}", client.status()));
    }
    async fn exited(fixture: &Fixture) {
        timeout(Duration::from_secs(3), async {
            loop {
                let live = fixture
                    .rows()
                    .iter()
                    .filter_map(|r| r["pid"].as_u64().or_else(|| r["child"].as_u64()))
                    .any(|pid| Path::new(&format!("/proc/{pid}")).exists());
                if !live {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .expect("test provider/child was not reaped");
    }
    #[tokio::test]
    async fn disabled_has_no_process_and_rejects_before_submission() {
        let mut f = Fixture::new("normal");
        f.config.enabled = false;
        let c = f.start();
        assert_eq!(
            c.request("health.get", json!({}))
                .await
                .unwrap_err()
                .outcome,
            "not_started"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
        assert!(f.rows().is_empty());
        c.configure(f.config.clone()).unwrap();
        assert_eq!(c.status().state, "disabled");
    }
    #[tokio::test]
    async fn healthy_peer_roundtrip_does_not_inherit_cam_secrets_or_execute_methods() {
        let f = Fixture::new("normal");
        let c = f.start();
        phase(&c, "ready").await;
        let v = c
            .request(
                "health.get",
                json!({"text":"$(touch /tmp/must-not-execute)"}),
            )
            .await
            .unwrap();
        assert_eq!(v["inherited_cam_env"], false);
        assert_eq!(v["params"]["text"], "$(touch /tmp/must-not-execute)");
        assert_eq!(
            c.request("agent.kill", json!({})).await.unwrap_err().code,
            "unsupported"
        );
        drop(c);
        exited(&f).await;
        assert_eq!(
            f.rows()
                .iter()
                .filter(|r| r["method"] == "health.get")
                .count(),
            1
        );
    }
    #[tokio::test]
    async fn malformed_oversized_and_foreign_responses_only_close_the_provider() {
        for mode in ["malformed", "oversize", "foreign_id"] {
            let f = Fixture::new(mode);
            let c = f.start();
            phase(&c, "ready").await;
            assert!(c.request("health.get", json!({})).await.is_err(), "{mode}");
            phase(&c, "unavailable").await;
            drop(c);
            exited(&f).await;
        }
    }
    #[tokio::test]
    async fn handshake_deadline_and_protocol_version_are_enforced() {
        for mode in ["hang_hello", "bad_hello"] {
            let f = Fixture::new(mode);
            let c = f.start();
            phase(&c, "unavailable").await;
            assert!(c.status().capabilities.is_empty());
            drop(c);
            exited(&f).await;
        }
    }
    #[tokio::test]
    async fn output_flood_is_disconnected_instead_of_building_a_backlog() {
        let f = Fixture::new("flood");
        let c = f.start();
        phase(&c, "unavailable").await;
        assert!(c.status().error.contains("flood"));
        drop(c);
        exited(&f).await;
    }
    #[tokio::test]
    async fn lost_mutation_result_is_unknown_and_never_replayed() {
        let f = Fixture::new("commit_exit");
        let c = f.start();
        phase(&c, "ready").await;
        assert_eq!(
            c.request("notes.create", json!({"operation_key":"one"}))
                .await
                .unwrap_err()
                .outcome,
            "unknown"
        );
        tokio::time::sleep(Duration::from_millis(100)).await;
        assert_eq!(
            f.rows().iter().filter(|r| r["committed"] == true).count(),
            1
        );
        drop(c);
        exited(&f).await;
    }
    #[tokio::test]
    async fn request_deadline_does_not_turn_timeout_into_safe_retry() {
        let f = Fixture::new("hang");
        let c = f.start();
        phase(&c, "ready").await;
        let since = Instant::now();
        let failure = c
            .request("memory.create", json!({"operation_key":"slow"}))
            .await
            .unwrap_err();
        assert_eq!(failure.outcome, "unknown");
        assert!(
            since.elapsed() >= Duration::from_secs(5) && since.elapsed() < Duration::from_secs(7)
        );
        assert_eq!(
            f.rows()
                .iter()
                .filter(|r| r["method"] == "memory.create")
                .count(),
            1
        );
        drop(c);
        exited(&f).await;
    }
    #[tokio::test]
    async fn disable_cancels_blocked_pipe_and_keeps_unknown_write_outcome() {
        let f = Fixture::new("no_read");
        let c = f.start();
        phase(&c, "ready").await;
        let another = c.clone();
        let request = tokio::spawn(async move {
            another
                .request("messages.send", json!({"text":"x".repeat(200000)}))
                .await
        });
        tokio::time::sleep(Duration::from_millis(80)).await;
        c.configure(Config::default()).unwrap();
        let err = timeout(Duration::from_secs(1), request)
            .await
            .unwrap()
            .unwrap()
            .unwrap_err();
        assert_eq!(err.outcome, "unknown");
        phase(&c, "disabled").await;
        drop(c);
        exited(&f).await;
    }
    #[tokio::test]
    async fn queue_is_bounded_and_shutdown_reaps_owned_process_group() {
        let f = Fixture::new("tree");
        let c = f.start();
        phase(&c, "ready").await;
        assert!(c.request("health.get", json!({})).await.is_ok());
        assert!(f.rows().iter().any(|r| r["child"].is_u64()));
        let _permit = c.0.permits.clone().try_acquire_many_owned(4).unwrap();
        assert_eq!(
            c.request("health.get", json!({})).await.unwrap_err().code,
            "rate_limited"
        );
        drop(c);
        exited(&f).await;
    }
    #[tokio::test]
    async fn repeated_read_errors_open_a_circuit_without_replaying_writes() {
        let f = Fixture::new("error");
        let c = f.start();
        phase(&c, "ready").await;
        for _ in 0..3 {
            assert!(c.request("health.get", json!({})).await.is_err());
        }
        phase(&c, "unavailable").await;
        assert!(c.status().error.contains("circuit"));
        assert_eq!(
            f.rows()
                .iter()
                .filter(|r| r["method"] == "health.get")
                .count(),
            3
        );
        drop(c);
        exited(&f).await;
    }
    #[tokio::test]
    async fn refused_credentials_stop_probing_until_explicit_retry() {
        let f = Fixture::new("unauth");
        let c = f.start();
        phase(&c, "ready").await;
        assert_eq!(
            c.request("identity.get", json!({})).await.unwrap_err().code,
            "unauthenticated"
        );
        phase(&c, "unauthenticated").await;
        assert_eq!(
            c.request("identity.get", json!({}))
                .await
                .unwrap_err()
                .outcome,
            "not_started"
        );
        assert_eq!(
            f.rows()
                .iter()
                .filter(|r| r["method"] == "identity.get")
                .count(),
            1
        );
        drop(c);
        exited(&f).await;
    }
    #[test]
    fn replayed_events_are_bounded_deduplicated_and_reset_on_resync() {
        let (state, read) = watch::channel(Status::default());
        let frame = json!({"v":1,"event_id":"m:1","event":"message.new","data":{"cursor":"c:1"}});
        event(&frame, &state).unwrap();
        event(&frame, &state).unwrap();
        assert_eq!(read.borrow().revision, 1);
        assert_eq!(read.borrow().cursor.as_deref(), Some("c:1"));
        event(
            &json!({"v":1,"event_id":"reset","event":"resync","data":{}}),
            &state,
        )
        .unwrap();
        assert_eq!(read.borrow().cursor, None);
        for i in 0..400 {
            event(
                &json!({"v":1,"event_id":format!("m:{i}"),"event":"message.new","data":{}}),
                &state,
            )
            .unwrap();
        }
        assert_eq!(read.borrow().seen.len(), 256);
        assert!(event(
            &json!({"v":1,"event_id":"x".repeat(129),"event":"message.new"}),
            &state
        )
        .is_err());
    }
    #[test]
    fn content_is_plain_text_and_private_configuration_does_not_change_core_config() {
        assert_eq!(
            display_text("a\x1b]52;c;SECRET\x07\rb\nnext", 80),
            "a]52;c;SECRETb\nnext"
        );
        let f = Fixture::new("normal");
        let path = f.path.join("teams-provider.json");
        f.config.save(&path).unwrap();
        assert!(Config::load(&path).unwrap().enabled);
        assert_eq!(
            fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600
        );
        assert!(!f.path.join("client.json").exists());
    }
}
