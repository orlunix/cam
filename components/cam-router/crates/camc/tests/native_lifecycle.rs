//! Real CLI + private registry + real tmux + deterministic stand-in tools.
//! These verify transport/lifecycle; they do not claim live Claude/LSF parity.
use cam_core::{process::executable_in_path, store::AgentStore};
use serde_json::{json, Value};
use std::{
    fs,
    os::unix::fs::PermissionsExt,
    path::PathBuf,
    process::{Command, Output},
    time::{Duration, Instant},
};

struct Fixture {
    home: PathBuf,
    tmux: PathBuf,
}
struct DisposableProcess(std::process::Child);
impl Drop for DisposableProcess {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}
impl Fixture {
    fn new() -> Self {
        let home = std::env::temp_dir().join(format!("camc-life-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(home.join("bin")).unwrap();
        fs::create_dir_all(home.join(".cam/configs")).unwrap();
        let tmux = executable_in_path(
            "tmux".as_ref(),
            &std::env::var_os("PATH").unwrap_or_default(),
        )
        .expect("real tmux required");
        Self { home, tmux }
    }
    fn binary() -> PathBuf {
        std::env::var_os("CAMC_NATIVE_TEST_BIN")
            .unwrap_or_else(|| env!("CARGO_BIN_EXE_camc-rs").into())
            .into()
    }
    fn run(&self, args: &[&str]) -> Output {
        Command::new(Self::binary())
            .args(args)
            .env("HOME", &self.home)
            .env(
                "PATH",
                format!("{}:/bin:/usr/bin", self.home.join("bin").display()),
            )
            .env_remove("TMUX")
            .env_remove("TMUX_PANE")
            .output()
            .unwrap()
    }
    fn checked(&self, args: &[&str]) -> Output {
        let output = self.run(args);
        assert!(
            output.status.success(),
            "{args:?}\n{}\n{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        output
    }
    fn tool(&self, name: &str, body: &str) {
        let path = self.home.join("bin").join(name);
        fs::write(&path, format!("#!/bin/sh\n{body}\n")).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
    }
    fn start(&self, tool: &str, extra: &[&str]) -> String {
        let home = self.home.to_str().unwrap();
        let dir = self.home.join("bin");
        let env = format!("HOME={home}");
        let mut args = vec![
            "run",
            "--tool",
            tool,
            "--tool-dir",
            dir.to_str().unwrap(),
            "--path",
            home,
            "--tool-launcher",
            "none",
            "--tool-env",
            &env,
        ];
        args.extend(extra);
        self.checked(&args);
        self.records().last().unwrap()["id"]
            .as_str()
            .unwrap()
            .to_owned()
    }
    fn records(&self) -> Vec<Value> {
        AgentStore::new(self.home.join(".cam/agents.json"))
            .list()
            .unwrap()
            .iter()
            .map(|r| serde_json::to_value(r).unwrap())
            .collect()
    }
    fn wait(&self, id: &str, predicate: impl Fn(&Value) -> bool) -> Value {
        let begin = Instant::now();
        loop {
            let record = self.records().into_iter().find(|r| r["id"] == id).unwrap();
            if predicate(&record) {
                return record;
            }
            assert!(
                begin.elapsed() < Duration::from_secs(20),
                "timed out: {record}\n{}",
                String::from_utf8_lossy(&self.run(&["capture", id]).stdout)
            );
            std::thread::sleep(Duration::from_millis(100));
        }
    }
    fn tmux(&self, id: &str, args: &[&str]) -> Output {
        let socket = format!("/tmp/cam-sockets/cam-{id}.sock");
        Command::new(&self.tmux)
            .args(["-u", "-S", &socket])
            .args(args)
            .output()
            .unwrap()
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        // Restrict cleanup to records created inside this disposable workspace.
        if let Ok(records) = AgentStore::new(self.home.join(".cam/agents.json")).list() {
            for record in records {
                if record.text("context_path") == self.home.to_str()
                    && record
                        .get("runtime")
                        .map(|v| v["engine"] == "cam-core/1")
                        .unwrap_or(false)
                {
                    if let Some(id) = record.id() {
                        let paths = cam_core::paths::CamPaths::from_home(&self.home);
                        let monitors = cam_core::monitor::identities(&paths, &record);
                        for identity in &monitors {
                            let _ = identity.signal(libc::SIGTERM);
                        }
                        let _ = self.tmux(id, &["kill-server"]);
                        for _ in 0..100 {
                            if monitors.iter().all(|identity| !identity.alive()) {
                                break;
                            }
                            std::thread::sleep(Duration::from_millis(10));
                        }
                        for identity in monitors {
                            if identity.alive() {
                                let _ = identity.signal(libc::SIGKILL);
                            }
                        }
                    }
                }
            }
        }
        std::thread::sleep(Duration::from_millis(200));
        let _ = fs::remove_dir_all(&self.home);
    }
}

#[test]
fn monitor_recovery_repairs_live_dead_records_and_does_not_kill_unrelated_pids() {
    let fixture = Fixture::new();
    fixture.tool(
        "native-agent",
        "printf 'LIVE_TOOL\\n'\nwhile IFS= read -r line; do printf 'GOT:%s\\n' \"$line\"; done",
    );
    let id = fixture.start("native-agent", &[]);
    let initial = fixture.wait(&id, |r| r["phase"] == "started" && r["pid"].is_u64());
    let first = cam_core::process_identity::Process::read(initial["pid"].as_u64().unwrap() as u32)
        .unwrap()
        .identity;
    assert!(first.signal(libc::SIGKILL).unwrap());
    let first_proc = PathBuf::from(format!("/proc/{}", first.pid));
    for _ in 0..200 {
        if !first_proc.exists() {
            break;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    assert!(!first.alive());
    assert!(
        !first_proc.exists(),
        "dead monitor was not reaped while the tool stayed alive"
    );
    fixture.checked(&["heal", "--monitor"]);
    let recovered = fixture.wait(&id, |r| {
        r["pid"]
            .as_u64()
            .map(|pid| pid != first.pid as u64)
            .unwrap_or(false)
    });
    let second = recovered["pid"].as_u64().unwrap() as u32;
    // Duplicate invocations exit without replacing the verified owner.
    fixture.checked(&["_monitor", &id, initial["launch_id"].as_str().unwrap()]);
    assert_eq!(fixture.records()[0]["pid"], second);
    let store = AgentStore::new(fixture.home.join(".cam/agents.json"));
    // Reproduce a stale terminal state while the original tool is still live.
    std::thread::sleep(Duration::from_millis(750));
    store.update(&id,None,json!({"status":"dead","state":"stopped","completed_at":"2026-01-01T00:00:00Z","exit_reason":"stale status"}).as_object().unwrap()).unwrap();
    std::thread::sleep(Duration::from_millis(1200));
    fixture.checked(&["send", &id, "--text", "STILL_ALIVE"]);
    for _ in 0..100 {
        if String::from_utf8_lossy(&fixture.run(&["capture", &id]).stdout)
            .contains("GOT:STILL_ALIVE")
        {
            break;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(
        String::from_utf8_lossy(&fixture.run(&["capture", &id]).stdout).contains("GOT:STILL_ALIVE")
    );
    fixture.checked(&["heal"]);
    let alive = fixture.wait(&id, |r| {
        r["status"] == "alive" && r["phase"] == "started" && r["pid"].is_u64()
    });
    assert!(alive["completed_at"].is_null());
    assert!(alive["exit_reason"].is_null());
    // A poisoned PID hint must never authorize signaling an arbitrary process.
    let mut unrelated = DisposableProcess(Command::new("/bin/sleep").arg("30").spawn().unwrap());
    // /proc/cmdline can be temporarily empty during exec. Recovery treats
    // this as unknown; wait for usable evidence before testing a PID hint.
    let deadline = Instant::now() + Duration::from_secs(2);
    let unrelated_identity = loop {
        if let Some(process) = cam_core::process_identity::Process::read(unrelated.0.id()) {
            break process.identity;
        }
        assert!(
            Instant::now() < deadline,
            "unrelated fixture did not become inspectable"
        );
        std::thread::sleep(Duration::from_millis(10));
    };
    store
        .update(
            &id,
            None,
            json!({"pid":unrelated.0.id()}).as_object().unwrap(),
        )
        .unwrap();
    fixture.checked(&["heal", "--restart"]);
    assert!(unrelated_identity.alive());
    unrelated.0.kill().unwrap();
    unrelated.0.wait().unwrap();
    let record = store.get(&id).unwrap().unwrap();
    let monitors = cam_core::monitor::identities(
        &cam_core::paths::CamPaths::from_home(&fixture.home),
        &record,
    );
    assert_eq!(monitors.len(), 1);
    fixture.checked(&["stop", &id]);
    assert!(cam_core::monitor::identities(
        &cam_core::paths::CamPaths::from_home(&fixture.home),
        &record
    )
    .is_empty());
    fixture.checked(&["heal"]);
    assert_eq!(fixture.records()[0]["status"], "dead");
    assert_eq!(fixture.records()[0]["state"], "stopped");
}

#[test]
fn auto_exit_requires_both_switches_and_stops_an_unattached_ready_tool() {
    let fixture = Fixture::new();
    // Force the worker to receive SIGHUP before kill-session returns to the
    // monitor, making the former stopped-vs-failed race deterministic.
    fixture.tool("tmux", &format!(
        "'{}' \"$@\"\n_tmux_rc=$?\nfor _tmux_arg do\n  if [ \"$_tmux_arg\" = kill-session ]; then /bin/sleep 0.6; fi\ndone\nexit \"$_tmux_rc\"",
        fixture.tmux.to_string_lossy().replace('\'', "'\\''")
    ));
    fs::write(fixture.home.join(".claude.json"), "{}").unwrap();
    fs::write(fixture.home.join(".cam/configs/claude.toml"),"[adapter]\ncursor_flag_support=false\n[launch]\nready_pattern='^READY'\nready_flags=['MULTILINE']\n[monitor]\nidle_stable_seconds=0.1\n").unwrap();
    fixture.tool("claude","if [ \"$1\" = --version ]; then echo Fixture; exit 0; fi\nprintf 'READY\\n'\nwhile IFS= read -r line; do :; done");
    let unarmed = fixture.start("claude", &["--auto-exit"]);
    fixture.wait(&unarmed, |r| {
        r["phase"] == "started" && r["state"] == "idle"
    });
    std::thread::sleep(Duration::from_millis(1500));
    assert_eq!(fixture.records()[0]["status"], "alive");
    let armed = fixture.start("claude", &["--auto-exit", "--auto-exit-enable"]);
    let terminal = fixture.wait(&armed, |r| r["status"] == "dead");
    assert_eq!(terminal["state"], "stopped");
    assert!(!fixture.tmux(&armed, &["has-session"]).status.success());
    fixture.checked(&["kill", &unarmed]);
}

#[test]
fn pi_boot_prompt_is_acknowledged_before_started_and_is_sent_once() {
    let fixture = Fixture::new();
    fixture.tool("pi","if [ \"$1\" = --version ]; then echo Fixture; exit 0; fi\nprintf '─────────────────\\n'\nwhile IFS= read -r line; do printf '%s\\n' \"$line\" >> \"$HOME/received\"; printf 'Working on request\\n'; done");
    let id = fixture.start("pi", &["Literal request 中文 '$HOME' ; $(false)"]);
    fixture.wait(&id, |r| r["phase"] == "started");
    assert_eq!(
        fs::read_to_string(fixture.home.join("received")).unwrap(),
        "Literal request 中文 '$HOME' ; $(false)\n"
    );
    std::thread::sleep(Duration::from_millis(1100));
    assert_eq!(
        fs::read_to_string(fixture.home.join("received"))
            .unwrap()
            .lines()
            .count(),
        1
    );
    let events = cam_core::events::EventStore::new(fixture.home.join(".cam/events.jsonl"))
        .read(Some(&id), None, 100)
        .unwrap();
    assert!(events.iter().any(|event| event["type"] == "boot_ready"
        && event["detail"]["prompt_sent"] == true
        && event["detail"]["phase"] == "submit"));
    fixture.checked(&["kill", &id]);
}

#[test]
fn custom_run_reboot_preserves_launch_options_stop_retains_other_panes_and_kill_removes_session() {
    let fixture = Fixture::new();
    fixture.tool("native-agent","printf '%s\\n' \"$@\" > \"$HOME/argv\"\nprintf '%s' \"$KEEP:$CHANGE\" > \"$HOME/effective\"\nprintf 'CUSTOM_READY\\n'\nwhile IFS= read -r line; do case \"$line\" in /quit) exit 0;; *) printf 'GOT:%s\\n' \"$line\";; esac; done");
    let id = fixture.start(
        "native-agent",
        &[
            "--tool-env",
            "KEEP=one",
            "--tool-env",
            "CHANGE=old",
            "--tool-args",
            "'literal words' '#literal'",
            "--name",
            "Native Lifecycle",
            "--tag",
            "rust",
            "--auto-exit",
            "--auto-exit-enable",
        ],
    );
    // Unknown tools become started at spawn. Wait for this stand-in's own
    // marker before reading files that its shell has not necessarily written.
    let ready = |r: &Value| {
        r["phase"] == "started"
            && String::from_utf8_lossy(&fixture.run(&["capture", &id]).stdout)
                .contains("CUSTOM_READY")
    };
    let original = fixture.wait(&id, &ready);
    assert_eq!(original["task"]["tool"], "others");
    assert_eq!(original["task"]["requested_tool"], "native-agent");
    assert_eq!(original["task"]["auto_exit"], false);
    assert_eq!(original["task"]["auto_exit_enable"], false);
    assert_eq!(
        fs::read_to_string(fixture.home.join("effective")).unwrap(),
        "one:old"
    );
    assert_eq!(
        fs::read_to_string(fixture.home.join("argv")).unwrap(),
        "literal words\n#literal\n"
    );
    let target = format!("cam-{id}:0.0");
    assert!(fixture
        .tmux(&id, &["split-window", "-d", "-t", &target, "/bin/sleep 60"])
        .status
        .success());
    fixture.checked(&["stop", &id]);
    let stopped = fixture.wait(&id, |r| r["status"] == "dead");
    assert_eq!(stopped["state"], "stopped");
    assert!(fixture.tmux(&id, &["has-session"]).status.success());
    let panes = fixture.tmux(
        &id,
        &[
            "list-panes",
            "-t",
            &format!("cam-{id}:0"),
            "-F",
            "#{pane_index}",
        ],
    );
    assert_eq!(String::from_utf8_lossy(&panes.stdout).lines().count(), 2);
    fixture.checked(&["reboot", &id, "--tool-env", "CHANGE=new"]);
    let rebooted = fixture.wait(&id, &ready);
    assert_ne!(rebooted["launch_id"], original["launch_id"]);
    assert_eq!(rebooted["task"]["name"], "Native Lifecycle");
    assert_eq!(rebooted["task"]["tags"], json!(["rust"]));
    assert_eq!(rebooted["task"]["prompt"], "");
    assert_eq!(
        fs::read_to_string(fixture.home.join("effective")).unwrap(),
        "one:new"
    );
    let panes = fixture.tmux(
        &id,
        &[
            "list-panes",
            "-t",
            &format!("cam-{id}:0"),
            "-F",
            "#{pane_index}",
        ],
    );
    assert_eq!(String::from_utf8_lossy(&panes.stdout).lines().count(), 1);
    fixture.checked(&["kill", &id]);
    let killed = fixture.wait(&id, |r| r["status"] == "dead");
    assert_eq!(killed["state"], "killed");
    assert!(!fixture.tmux(&id, &["has-session"]).status.success());
    std::thread::sleep(Duration::from_millis(600));
    assert_eq!(fixture.records()[0]["state"], "killed");
}

#[test]
fn failed_custom_tool_retains_shell_and_duplicate_worker_cannot_change_result() {
    let fixture = Fixture::new();
    fixture.tool("failing-agent", "printf 'INTENTIONAL_FAILURE\\n'\nexit 7");
    let id = fixture.start("failing-agent", &[]);
    let record = fixture.wait(&id, |r| r["status"] == "dead");
    assert_eq!(record["state"], "failed");
    assert!(record["exit_reason"].as_str().unwrap().contains('7'));
    assert!(fixture.tmux(&id, &["has-session"]).status.success());
    assert!(!fixture.run(&["_launch_worker", &id]).status.success());
    assert_eq!(fixture.records()[0], record);
    assert!(!fixture
        .home
        .join(format!(".cam/pids/{id}.launch.json"))
        .exists());
}

#[test]
fn known_adapter_passes_boot_confirmation_and_local_autorun_flags_with_real_tmux() {
    let fixture = Fixture::new();
    fs::write(fixture.home.join(".claude.json"), "{}").unwrap();
    fs::write(fixture.home.join(".cam/configs/claude.toml"),"[adapter]\ncursor_flag_support=false\n[launch]\nready_pattern='^READY'\nready_flags=['MULTILINE']\n[monitor]\nidle_stable_seconds=1\nconfirm_recent_lines=1\n[[confirm]]\npattern='^PRESS_ENTER_TRUST$'\nflags=['MULTILINE']\nresponse=''\nsend_enter=true\n").unwrap();
    fixture.tool("claude","if [ \"$1\" = --version ]; then printf 'Fixture Claude 1.0\\n'; exit 0; fi\nprintf '%s\\n' \"$@\" > \"$HOME/argv\"\nprintf 'PRESS_ENTER_TRUST\\n'\nIFS= read -r answer\nprintf '\\033[2J\\033[HREADY\\n'\nwhile IFS= read -r line; do [ \"$line\" = /quit ] && exit 0; done");
    let id = fixture.start("claude", &[]);
    fixture.wait(&id, |r| r["phase"] == "started");
    let argv = fs::read_to_string(fixture.home.join("argv")).unwrap();
    assert!(argv.contains("--dangerously-skip-permissions"));
    assert!(argv.contains("--session-id"));
    assert!(!argv.contains("--allowed-tools"));
    assert!(!argv.contains("--permission-mode"));
    fixture.wait(&id, |r| r["state"] == "idle");
    fixture.checked(&["send", &id, "--text", "/quit"]);
    let record = fixture.wait(&id, |r| r["status"] == "dead");
    assert_eq!(record["state"], "stopped");
    assert!(fixture.tmux(&id, &["has-session"]).status.success());
}

#[test]
fn remote_run_requires_a_server_and_reboot_validates_before_killing() {
    let fixture = Fixture::new();
    let output = fixture.run(&["run", "--node", "not-yet-native"]);
    assert_eq!(output.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&output.stderr).contains("local CAM Server endpoint"));
    assert!(fixture.records().is_empty());
    fixture.tool("native-agent", "while IFS= read -r line; do :; done");
    let id = fixture.start("native-agent", &[]);
    fixture.wait(&id, |r| r["phase"] == "started");
    assert!(!fixture
        .run(&["reboot", &id, "--tool-env", "INVALID-NAME=oops"])
        .status
        .success());
    assert_eq!(fixture.records()[0]["status"], "alive");
    assert!(fixture.tmux(&id, &["has-session"]).status.success());
}

#[test]
fn normal_login_run_works_without_api_flags_and_reboot_retains_login_policy() {
    let fixture = Fixture::new();
    fs::write(fixture.home.join(".claude.json"), "{}").unwrap();
    fs::write(fixture.home.join(".cam/configs/claude.toml"),"[adapter]\ncursor_flag_support=false\n[launch]\nready_pattern='^READY'\nready_flags=['MULTILINE']\n").unwrap();
    fixture.tool("claude","if [ \"$1\" = --version ]; then echo Fixture; exit 0; fi\necho start >> \"$HOME/tool-start-count\"\nprintf 'READY\\n'\nwhile IFS= read -r line; do :; done");
    let login = fixture.start("claude", &[]);
    let original = fixture.wait(&login, |r| r["phase"] == "started");
    assert!(fixture.home.join(".cam/api-models.json").is_file());
    fixture.checked(&["api", "default", "set", "glm52", "--tool", "claude"]);
    let api_path = fixture.home.join(".cam/api-models.json");
    let mut policy: Value = serde_json::from_slice(&fs::read(&api_path).unwrap()).unwrap();
    policy["providers"]["inference-hub"]["auth_key"] = json!("fixture");
    policy["providers"]["inference-hub"]["env_names"] = json!(["CAMC_POLICY_TEST_TOKEN"]);
    policy["providers"]["inference-hub"]["base_url"] = json!("http://127.0.0.1:9");
    fs::write(api_path, serde_json::to_vec(&policy).unwrap()).unwrap();
    fixture.checked(&["reboot", &login]);
    fixture.wait(&login, |r| {
        r["phase"] == "started" && r["launch_id"] != original["launch_id"]
    });
    assert_eq!(
        fs::read_to_string(fixture.home.join("tool-start-count"))
            .unwrap()
            .lines()
            .count(),
        2
    );
    let blocked = fixture.start("claude", &[]);
    let failed = fixture.wait(&blocked, |r| r["status"] == "dead");
    assert_eq!(failed["state"], "failed");
    assert_eq!(failed["api"]["name"], "glm-5.2");
    assert_eq!(
        fs::read_to_string(fixture.home.join("tool-start-count"))
            .unwrap()
            .lines()
            .count(),
        2
    );
    // An API-owned record must never silently switch to login on reboot.
    fixture.checked(&["api", "default", "clear", "--tool", "claude"]);
    fixture.checked(&["reboot", &blocked]);
    fixture.wait(&blocked, |r| {
        r["status"] == "dead" && r["api"]["name"] == "glm-5.2"
    });
    assert_eq!(
        fs::read_to_string(fixture.home.join("tool-start-count"))
            .unwrap()
            .lines()
            .count(),
        2
    );
    fixture.checked(&["kill", &login]);
}

#[test]
fn custom_launcher_runs_in_pane_zero_and_waits_for_target_receipt() {
    let fixture = Fixture::new();
    fixture.tool("native-agent","if [ \"$1\" = --version ]; then echo fixture; exit 0; fi\nprintf '%s\\n' \"$@\" > \"$HOME/argv\"\nprintf 'REMOTE_READY\\n'\nwhile IFS= read -r line; do :; done");
    fixture.tool("custom-launch","printf 'SUBMISSION_WAITING\\n'\n/bin/sleep 1\nfor last do :; done\nexec /bin/sh -c \"$last\"");
    let home = fixture.home.to_str().unwrap();
    let dir = fixture.home.join("bin");
    let prefix = format!("{} --interactive", dir.join("custom-launch").display());
    let home_override = format!("HOME={home}");
    let output = fixture.checked(&[
        "run",
        "--tool",
        "native-agent",
        "--path",
        home,
        "--tool-dir",
        dir.to_str().unwrap(),
        "--tool-launcher",
        &prefix,
        "--tool-env",
        &home_override,
        "--tool-args",
        "'literal words' --yolo",
    ]);
    assert!(!String::from_utf8_lossy(&output.stdout).contains("SUBMISSION_WAITING"));
    let id = fixture.records()[0]["id"].as_str().unwrap().to_owned();
    fixture.wait(&id, |r| {
        r["phase"] == "initializing" && r["runtime"]["launcher"]["transport"] == "custom"
    });
    fixture.wait(&id, |r| r["phase"] == "started");
    let argv = fs::read_to_string(fixture.home.join("argv")).unwrap();
    assert_eq!(argv, "literal words\n--yolo\n");
    let screen = fixture.checked(&["capture", &id]);
    assert!(String::from_utf8_lossy(&screen.stdout).contains("SUBMISSION_WAITING"));
    fixture.checked(&["kill", &id]);
}

#[test]
fn killing_a_waiting_launcher_cancels_tool_start_and_cleans_private_scripts() {
    let fixture = Fixture::new();
    fixture.tool(
        "native-agent",
        "if [ \"$1\" = --version ]; then echo fixture; exit 0; fi\n: > \"$HOME/should-not-start\"",
    );
    fixture.tool(
        "waiting-launch",
        "printf 'QUEUE_WAITING\\n'\n/bin/sleep 30\nfor last do :; done\nexec /bin/sh -c \"$last\"",
    );
    let home = fixture.home.to_str().unwrap();
    let dir = fixture.home.join("bin");
    let prefix = dir.join("waiting-launch");
    let env = format!("HOME={home}");
    fixture.checked(&[
        "run",
        "--tool",
        "native-agent",
        "--path",
        home,
        "--tool-dir",
        dir.to_str().unwrap(),
        "--tool-launcher",
        prefix.to_str().unwrap(),
        "--tool-env",
        &env,
    ]);
    let id = fixture.records()[0]["id"].as_str().unwrap().to_owned();
    let started = Instant::now();
    loop {
        let capture = fixture.run(&["capture", &id]);
        if String::from_utf8_lossy(&capture.stdout).contains("QUEUE_WAITING") {
            break;
        }
        assert!(started.elapsed() < Duration::from_secs(10));
        std::thread::sleep(Duration::from_millis(100));
    }
    assert_eq!(fixture.records()[0]["phase"], "initializing");
    let worker = fixture.records()[0]["runtime"]["worker_pid"]
        .as_u64()
        .unwrap();
    fixture.checked(&["kill", &id]);
    let stopped = Instant::now();
    while PathBuf::from(format!("/proc/{worker}")).exists() {
        assert!(stopped.elapsed() < Duration::from_secs(5));
        std::thread::sleep(Duration::from_millis(50));
    }
    assert!(!fixture.home.join("should-not-start").exists());
    assert!(!fs::read_dir(&fixture.home).unwrap().any(|e| e
        .unwrap()
        .file_name()
        .to_string_lossy()
        .starts_with(".camc-native-launch-")));
    assert_eq!(fixture.records()[0]["state"], "killed");
}
