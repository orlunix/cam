//! Real private tmux fixtures only; no access to the user's registry or agents.
use cam_core::process::executable_in_path;
use serde_json::{json, Value};
use std::fs;
use std::io::Write;
use std::path::PathBuf;
use std::process::{Command, Output, Stdio};
use std::time::{Duration, Instant};

struct Fixture {
    home: PathBuf,
    tmux: PathBuf,
    socket: PathBuf,
}
impl Fixture {
    fn new() -> Self {
        let home = std::env::temp_dir().join(format!("camc-rs-{}", uuid::Uuid::new_v4()));
        let sockets = home.join(".local/share/cam/sockets");
        fs::create_dir_all(&sockets).unwrap();
        fs::create_dir_all(home.join(".cam")).unwrap();
        let path = std::env::var_os("PATH").unwrap_or_default();
        let tmux = executable_in_path("tmux".as_ref(), &path)
            .expect("real tmux is required for this test");
        let socket = sockets.join("fixture.sock");
        let fixture = Self { home, tmux, socket };
        fs::write(fixture.home.join(".cam/agents.json"),serde_json::to_vec(&json!([{"id":"test1234","name":"Native Test","status":"alive","state":"running","tmux_session":"fixture","tmux_bin":fixture.tmux}])).unwrap()).unwrap();
        fixture
    }

    fn start(&self, command: &str) {
        let output = Command::new(&self.tmux)
            .args(["-u", "-S"])
            .arg(&self.socket)
            .args([
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-s",
                "fixture",
                "-x",
                "160",
                "-y",
                "50",
                command,
            ])
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
    }

    fn run(&self, args: &[&str], input: Option<&str>) -> Output {
        let binary = std::env::var_os("CAMC_NATIVE_TEST_BIN")
            .unwrap_or_else(|| env!("CARGO_BIN_EXE_camc-rs").into());
        let mut command = Command::new(binary);
        command
            .args(args)
            .env("HOME", &self.home)
            .env("PATH", "/nonexistent")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        let mut child = command.spawn().unwrap();
        if let Some(text) = input {
            child
                .stdin
                .take()
                .unwrap()
                .write_all(text.as_bytes())
                .unwrap();
        } else {
            drop(child.stdin.take());
        }
        child.wait_with_output().unwrap()
    }

    fn capture(&self, format: &str) -> Value {
        let output = self.run(
            &["--json", "capture", "Native Test", "--format", format],
            None,
        );
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        serde_json::from_slice(&output.stdout).unwrap()
    }

    fn wait_for(&self, marker: &str) -> Value {
        let start = Instant::now();
        loop {
            let output = self.capture("plain");
            if output["content"]
                .as_str()
                .unwrap()
                .lines()
                .any(|line| line.trim() == marker)
            {
                return output;
            }
            assert!(
                start.elapsed() < Duration::from_secs(10),
                "missing marker {marker}: {output}"
            );
            std::thread::sleep(Duration::from_millis(30));
        }
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        // If a formerly pending command becomes implemented, its native
        // session must still be reclaimed when an assertion fails.
        if let Ok(records) =
            cam_core::store::AgentStore::new(self.home.join(".cam/agents.json")).list()
        {
            for record in records {
                if record
                    .get("runtime")
                    .map(|r| r["engine"] == "cam-core/1")
                    .unwrap_or(false)
                {
                    if let Some(id) = record
                        .id()
                        .filter(|id| id.len() == 8 && id.bytes().all(|b| b.is_ascii_hexdigit()))
                    {
                        let _ = self.run(&["kill", id], None);
                    }
                }
            }
        }
        let _ = Command::new(&self.tmux)
            .args(["-S"])
            .arg(&self.socket)
            .args(["kill-server"])
            .output();
        let _ = fs::remove_dir_all(&self.home);
    }
}

#[test]
fn native_send_key_and_plain_ansi_capture_work_without_python_in_path() {
    let fixture = Fixture::new();
    fixture.start("exec /bin/sh");
    let output = fixture.run(
        &[
            "send",
            "test1234",
            "--text",
            "printf '\\033[31mNATIVE_COLOUR_OK\\033[0m\\n'",
            "--no-enter",
        ],
        None,
    );
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let output = fixture.run(&["key", "test1234", "-k", "Enter"], None);
    assert!(output.status.success());
    let plain = fixture.wait_for("NATIVE_COLOUR_OK");
    assert!(!plain["content"].as_str().unwrap().contains('\x1b'));
    let ansi = fixture.capture("ansi");
    assert!(ansi["content"].as_str().unwrap().contains('\x1b'));
    assert_eq!(
        plain["hash"],
        format!(
            "{:x}",
            md5::compute(plain["content"].as_str().unwrap().as_bytes())
        )[..8]
    );
}

#[test]
fn multiline_unicode_and_shell_characters_arrive_as_one_bracketed_paste() {
    let fixture = Fixture::new();
    let python = std::env::var_os("CAMC_REFERENCE_PYTHON")
        .map(PathBuf::from)
        .or_else(|| {
            executable_in_path(
                "python3".as_ref(),
                &std::env::var_os("PATH").unwrap_or_default(),
            )
        })
        .unwrap();
    let agent = fixture.home.join("input.py");
    let received = fixture.home.join("input.bin");
    fs::write(&agent,"import os,sys,tty\ntty.setraw(0)\nprint('READY_NATIVE',flush=True)\nf=open(sys.argv[1],'ab',buffering=0)\nwhile True:\n b=os.read(0,8192)\n if not b: break\n f.write(b)\n").unwrap();
    // Fixture paths contain only generated ASCII components; production sends
    // never construct shell strings (the test checks exact input bytes below).
    fixture.start(&format!(
        "exec {} {} {}",
        python.display(),
        agent.display(),
        received.display()
    ));
    fixture.wait_for("READY_NATIVE");
    let text = "你好🦀".repeat(5000) + "\n$(touch forbidden); `id`; 'quotes' \\\nsecond line";
    let output = fixture.run(&["send", "test1234", "--stdin"], Some(&text));
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let expected = format!("\x1b[200~{text}\x1b[201~\r");
    let start = Instant::now();
    loop {
        let bytes = fs::read(&received).unwrap_or_default();
        if bytes.len() >= expected.len() {
            assert_eq!(bytes, expected.as_bytes());
            break;
        }
        assert!(start.elapsed() < Duration::from_secs(10));
        std::thread::sleep(Duration::from_millis(20));
    }
}

#[test]
fn send_validates_input_sources_and_remote_run_requires_an_endpoint() {
    let fixture = Fixture::new();
    for args in [
        vec!["send", "missing"],
        vec!["send", "missing", "--text", "", "--stdin"],
    ] {
        let output = fixture.run(&args, None);
        assert_eq!(output.status.code(), Some(2));
        assert!(String::from_utf8_lossy(&output.stderr).contains("exactly one"));
    }
    let output = fixture.run(
        &["run", "--tool", "claude", "--node", "not-yet-native"],
        None,
    );
    assert_eq!(output.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&output.stderr).contains("local CAM Server endpoint"));
}

#[test]
fn native_history_json_retains_filter_and_zero_limit_semantics() {
    let fixture = Fixture::new();
    fs::write(fixture.home.join(".cam/events.jsonl"),"{\"agent_id\":\"test1234\",\"ts\":\"2026-01-01T00:00:00Z\",\"type\":\"monitor_start\",\"detail\":{}}\ninvalid\n").unwrap();
    let output = fixture.run(&["--json", "history", "test", "--limit", "0"], None);
    assert!(output.status.success());
    let value: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(value.as_array().unwrap().len(), 1);
    assert_eq!(value[0]["type"], "monitor_start");
}

#[test]
fn version_and_help_do_not_require_home_or_runtime_tools() {
    let binary = std::env::var_os("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|| env!("CARGO_BIN_EXE_camc-rs").into());
    for args in [
        vec!["version"],
        vec!["--json", "-v", "version"],
        vec!["--help"],
        vec!["run", "--help"],
    ] {
        let output = Command::new(&binary)
            .args(args)
            .env_remove("HOME")
            .env("PATH", "/nonexistent")
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
    }
}

#[test]
fn status_keeps_dead_tool_state_while_reporting_live_retained_tmux_activity() {
    let fixture = Fixture::new();
    let path = fixture.home.join(".cam/agents.json");
    let mut records: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    records[0]["status"] = json!("dead");
    records[0]["state"] = json!("stopped");
    records[0]["completed_at"] = json!("2001-01-01T00:00:00Z");
    fs::write(&path, serde_json::to_vec(&records).unwrap()).unwrap();
    let before = fs::read(&path).unwrap();
    fixture.start("exec /bin/sh");
    let output = fixture.run(&["--json", "status", "test"], None);
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let status: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(status["status"], "dead");
    assert_eq!(status["state"], "stopped");
    assert!(status["phase"].is_null());
    assert!(status["updated_at"].as_str().unwrap() > "2001-01-01T00:00:00Z");
    assert_eq!(
        fs::read(&path).unwrap(),
        before,
        "status must not persist dynamic activity"
    );
    let hashed = fixture.run(&["status", "test", "--hash", "missing"], None);
    assert!(hashed.status.success());
    let hashed: Value = serde_json::from_slice(&hashed.stdout).unwrap();
    let hash = hashed["hash"].as_str().unwrap();
    let unchanged = fixture.run(&["status", "test", "--hash", hash], None);
    assert_eq!(
        serde_json::from_slice::<Value>(&unchanged.stdout).unwrap(),
        json!({"unchanged":true,"hash":hash})
    );
}

#[test]
fn list_filters_host_status_and_tags_before_stable_order_and_limit() {
    let fixture = Fixture::new();
    let path = fixture.home.join(".cam/agents.json");
    let mut records: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    records[0]["task"] = json!({"name":"active","tool":"codex","tags":["B"]});
    records.as_array_mut().unwrap().extend([
        json!({"id":"older","status":"dead","state":"stopped","started_at":"2026-01-01T00:00:00Z","task":{"tags":["a"]}}),
        json!({"id":"untagged","status":"alive","started_at":"2999-01-01T00:00:00Z"}),
        json!({"id":"foreign","status":"alive","hostname":"camc-other-unrelated-test-host.invalid"})
    ]);
    fs::write(&path, serde_json::to_vec(&records).unwrap()).unwrap();
    let before = fs::read(&path).unwrap();
    fixture.start("exec /bin/sh");
    let list = |flags: &[&str]| {
        let mut args = vec!["--json", "list"];
        args.extend(flags);
        let output = fixture.run(&args, None);
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        serde_json::from_slice::<Value>(&output.stdout).unwrap()
    };
    let full = list(&[]);
    assert_eq!(
        full.as_array()
            .unwrap()
            .iter()
            .map(|v| v["id"].as_str().unwrap())
            .collect::<Vec<_>>(),
        ["older", "test1234", "untagged"]
    );
    assert_eq!(list(&["--status", "alive"]).as_array().unwrap().len(), 2);
    assert_eq!(list(&["--tag", "a"])[0]["id"], "older");
    assert_eq!(list(&["--last", "-1"]).as_array().unwrap().len(), 2);
    assert_eq!(list(&["--last", "0"]).as_array().unwrap().len(), 3);
    let all_status = fixture.run(&["--json", "status"], None);
    assert_eq!(
        serde_json::from_slice::<Value>(&all_status.stdout)
            .unwrap()
            .as_array()
            .unwrap()
            .len(),
        4
    );
    assert_eq!(fs::read(&path).unwrap(), before);
}

#[test]
fn empty_registry_and_missing_status_preserve_exit_and_hash_contract() {
    let fixture = Fixture::new();
    fs::write(fixture.home.join(".cam/agents.json"), "[]").unwrap();
    let output = fixture.run(&["--json", "list"], None);
    assert_eq!(
        serde_json::from_slice::<Value>(&output.stdout).unwrap(),
        json!([])
    );
    let output = fixture.run(&["--json", "status"], None);
    assert!(output.status.success());
    assert!(output.stdout.is_empty());
    assert_eq!(String::from_utf8(output.stderr).unwrap(), "No agents.\n");
    let output = fixture.run(&["status", "missing"], None);
    assert_eq!(output.status.code(), Some(1));
    let output = fixture.run(&["status", "missing", "--hash", "wrong"], None);
    assert_eq!(
        serde_json::from_slice::<Value>(&output.stdout).unwrap(),
        json!({"agents":[],"hash":"d7517139"})
    );
}

#[test]
fn human_information_output_keeps_names_lifecycle_and_event_details() {
    let fixture = Fixture::new();
    fixture.start("exec /bin/sh");
    for (args, expected) in [
        (
            vec!["list"],
            vec!["Agents", "Native Test", "alive", "running", "UPDATED"],
        ),
        (
            vec!["status", "test1234"],
            vec![
                "Agent: test1234",
                "Name:",
                "Native Test",
                "Phase:",
                "started",
                "(interactive)",
            ],
        ),
    ] {
        let output = fixture.run(&args, None);
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let text = String::from_utf8(output.stdout).unwrap();
        assert!(
            !text.contains('\x1b'),
            "non-tty output should not contain style escapes"
        );
        for value in expected {
            assert!(text.contains(value), "missing {value}: {text}");
        }
    }
    fs::write(fixture.home.join(".cam/events.jsonl"),"{\"agent_id\":\"test1234\",\"ts\":\"2026-01-01T00:00:00Z\",\"type\":\"state_change\",\"detail\":{\"from\":\"running\",\"to\":\"idle\"}}\n").unwrap();
    let output = fixture.run(&["history"], None);
    assert!(output.status.success());
    assert!(String::from_utf8_lossy(&output.stdout).contains("running -> idle"));
}

#[test]
fn logs_show_live_output_and_diagnose_an_unavailable_private_session() {
    let fixture = Fixture::new();
    fixture.start("printf '%s\\n' NATIVE_LOGS_READY; exec /bin/sh");
    fixture.wait_for("NATIVE_LOGS_READY");
    let output = fixture.run(&["logs", "test1234", "--tail", "50"], None);
    assert!(output.status.success());
    assert!(String::from_utf8_lossy(&output.stdout).contains("NATIVE_LOGS_READY"));
    let unavailable = Fixture::new();
    fs::write(&unavailable.socket, "").unwrap();
    let output = unavailable.run(&["attach", "test1234"], None);
    assert_eq!(output.status.code(), Some(1));
    let error = String::from_utf8_lossy(&output.stderr);
    assert!(error.contains("stale tmux socket"));
    assert!(error.contains("camc heal"));
    let output = unavailable.run(&["logs", "test1234"], None);
    assert!(output.status.success());
    assert_eq!(
        String::from_utf8(output.stdout).unwrap(),
        "(session not found)\n"
    );
}

#[test]
fn logs_follow_ctrl_c_returns_cleanly_and_keeps_the_tool_session() {
    let fixture = Fixture::new();
    fixture.start("printf '%s\\n' FOLLOW_READY_NATIVE; exec /bin/sh");
    fixture.wait_for("FOLLOW_READY_NATIVE");
    let python = std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into());
    let binary = std::env::var_os("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|| env!("CARGO_BIN_EXE_camc-rs").into());
    let script = r#"
import os,select,signal,subprocess,sys,time
env=dict(os.environ,HOME=sys.argv[2],PATH='/nonexistent')
p=subprocess.Popen([sys.argv[1],'logs','test1234','--follow'],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
try:
    data=b''
    deadline=time.monotonic()+10
    while b'FOLLOW_READY_NATIVE' not in data and time.monotonic()<deadline:
        if select.select([p.stdout],[],[],0.1)[0]: data+=os.read(p.stdout.fileno(),65536)
        if p.poll() is not None: break
    assert b'FOLLOW_READY_NATIVE' in data,data
    p.send_signal(signal.SIGINT)
    out,err=p.communicate(timeout=10)
    assert p.returncode==0,(p.returncode,err)
finally:
    if p.poll() is None: p.kill()
    p.wait()
"#;
    let output = Command::new(python)
        .args(["-B", "-c", script])
        .arg(binary)
        .arg(&fixture.home)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(fixture.capture("plain")["content"]
        .as_str()
        .unwrap()
        .contains("FOLLOW_READY_NATIVE"));
}

#[test]
fn real_pty_attach_forwards_input_and_detaches_without_killing_the_session() {
    let fixture = Fixture::new();
    fixture.start("printf '%s\\n' ATTACH_READY_NATIVE; exec /bin/sh");
    fixture.wait_for("ATTACH_READY_NATIVE");
    let python = std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into());
    let binary = std::env::var_os("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|| env!("CARGO_BIN_EXE_camc-rs").into());
    let script = r#"
import errno,os,pathlib,pty,select,signal,sys,time
for index,reference in enumerate(('test1234','')):
    sentinel=pathlib.Path(sys.argv[2])/('attach-result-'+str(index))
    pid,master=pty.fork()
    if pid==0:
        os.environ.update(HOME=sys.argv[2],PATH='/nonexistent',TERM='xterm-256color')
        os.environ.pop('TMUX',None)
        os.environ.pop('TMUX_PANE',None)
        os.execv(sys.argv[1],[sys.argv[1],'attach']+([reference] if reference else []))
    reaped=False
    try:
        data=b''
        deadline=time.monotonic()+10
        while b'ATTACH_READY_NATIVE' not in data and time.monotonic()<deadline:
            if select.select([master],[],[],0.1)[0]: data+=os.read(master,65536)
        assert b'ATTACH_READY_NATIVE' in data,data
        command="printf '%s' ATTACH_INPUT_NATIVE_OK > '"+str(sentinel)+"'\r"
        os.write(master,command.encode())
        deadline=time.monotonic()+10
        while time.monotonic()<deadline:
            if sentinel.exists() and sentinel.read_text()=='ATTACH_INPUT_NATIVE_OK': break
            if select.select([master],[],[],0.05)[0]: os.read(master,65536)
        assert sentinel.read_text()=='ATTACH_INPUT_NATIVE_OK'
        # Pace actual keystrokes: rapid input after a command can be treated
        # as a paste by tmux and deliberately bypass its prefix bindings.
        time.sleep(0.15)
        os.write(master,bytes([2]))
        time.sleep(0.1)
        os.write(master,b'd')
        deadline=time.monotonic()+10
        while time.monotonic()<deadline:
            found,status=os.waitpid(pid,os.WNOHANG)
            if found:
                reaped=True
                assert os.WIFEXITED(status) and os.WEXITSTATUS(status)==0,status
                break
            if select.select([master],[],[],0.05)[0]:
                try: os.read(master,65536)
                except OSError as ex:
                    if ex.errno!=errno.EIO: raise
        assert reaped,'attach did not detach'
    finally:
        os.close(master)
        if not reaped:
            try: os.kill(pid,signal.SIGKILL)
            except ProcessLookupError: pass
            os.waitpid(pid,0)
"#;
    let output = Command::new(python)
        .args(["-B", "-c", script])
        .arg(binary)
        .arg(&fixture.home)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(fixture.capture("plain")["content"]
        .as_str()
        .unwrap()
        .contains("ATTACH_READY_NATIVE"));
}

#[test]
fn local_colon_name_wins_while_foreign_records_cannot_use_a_local_tmux() {
    let fixture = Fixture::new();
    fixture.start("printf '%s\\n' LOCAL_FIRST_NATIVE; exec /bin/sh");
    fixture.wait_for("LOCAL_FIRST_NATIVE");
    let path = fixture.home.join(".cam/agents.json");
    let mut records: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    records[0]["name"] = json!("local:agent");
    fs::write(&path, serde_json::to_vec(&records).unwrap()).unwrap();
    let output = fixture.run(&["--json", "capture", "local:agent"], None);
    assert!(output.status.success());
    assert!(
        serde_json::from_slice::<Value>(&output.stdout).unwrap()["content"]
            .as_str()
            .unwrap()
            .contains("LOCAL_FIRST_NATIVE")
    );
    records[0]["hostname"] = json!("camc-unrelated-test-host.invalid");
    fs::write(path, serde_json::to_vec(&records).unwrap()).unwrap();
    let output = fixture.run(&["send", "test1234", "--text", "must-not-deliver"], None);
    assert_eq!(output.status.code(), Some(125));
    assert!(String::from_utf8_lossy(&output.stderr).contains("remote terminal routing"));
}
