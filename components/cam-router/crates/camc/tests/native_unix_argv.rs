use std::{ffi::OsString, fs, os::unix::ffi::OsStringExt, path::PathBuf, process::Command};

struct Home(PathBuf);
impl Drop for Home {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn help_ignores_unused_opaque_argv_without_initializing_a_home_or_panicking() {
    let home = Home(std::env::temp_dir().join(format!("camc-unix-argv-{}", uuid::Uuid::new_v4())));
    let binary = std::env::var("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|_| env!("CARGO_BIN_EXE_camc-rs").into());
    for prefix in [vec!["--help"], vec!["run", "--help"]] {
        let result = Command::new(&binary)
            .args(prefix)
            .arg(OsString::from_vec(vec![0xff]))
            .env_clear()
            .env("HOME", &home.0)
            .env("PATH", "/usr/bin:/bin")
            .env("SHELL", "/bin/sh")
            .output()
            .unwrap();
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        assert!(!result.stdout.is_empty());
        assert!(!home.0.exists(), "help must not initialize agent state");
    }
}

#[test]
fn environment_diagnostic_path_is_a_json_string_and_retains_opaque_bytes() {
    use std::os::unix::ffi::OsStrExt;
    let home =
        Home(std::env::temp_dir().join(format!("camc-unix-diagnostic-{}", uuid::Uuid::new_v4())));
    fs::create_dir(&home.0).unwrap();
    let binary = std::env::var("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|_| env!("CARGO_BIN_EXE_camc-rs").into());
    let path = OsString::from_vec(b"/usr/bin:/bin:/tmp/camc-byte-bin-\xff".to_vec());
    let result = Command::new(binary)
        .args([
            "env",
            "check",
            "--tool",
            "camc-missing-byte-fixture",
            "--json",
        ])
        .env_clear()
        .env("HOME", &home.0)
        .env("PATH", &path)
        .env("SHELL", "/bin/sh")
        .output()
        .unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let report = cam_json::UnixValue::parse(&result.stdout).unwrap();
    let value = report
        .get("path")
        .unwrap()
        .as_text()
        .expect("PATH must remain a JSON string");
    let path = value.to_os_string().unwrap();
    // Login initialization may add system directories after the inherited PATH.
    assert!(path
        .as_bytes()
        .split(|b| *b == b':')
        .any(|entry| entry == b"/tmp/camc-byte-bin-\xff"));
    assert!(!home.0.join(".cam/agents.json").exists());
}

#[test]
fn real_cli_reads_updates_and_hashes_python_surrogateescaped_registry_data() {
    let home =
        Home(std::env::temp_dir().join(format!("camc-unix-registry-{}", uuid::Uuid::new_v4())));
    fs::create_dir_all(home.0.join(".cam")).unwrap();
    let record=cam_json::UnixValue::parse(br#"{"id":"abc12345","launch_id":"first","status":"alive","state":"idle","phase":"started","context_path":"/tmp/work-\udcff","task":{"name":"Byte registry","tool":"codex","tags":["a","\udcff"],"future":{"\udc80":"\ud800"}},"runtime":{"future":["\udcff"]},"opaque":{"$serde_json::private::Number":"not-a-number","big":123456789012345678901234567890}}"#).unwrap();
    fs::write(
        home.0.join(".cam/agents.json"),
        serde_json::to_vec(&cam_json::unix_json!([record])).unwrap(),
    )
    .unwrap();
    let binary = std::env::var("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|_| env!("CARGO_BIN_EXE_camc-rs").into());
    let run = |args: &[&str]| {
        let out = Command::new(&binary)
            .args(args)
            .env_clear()
            .env("HOME", &home.0)
            .env("PATH", "/usr/bin:/bin")
            .env("SHELL", "/bin/sh")
            .output()
            .unwrap();
        assert!(
            out.status.success(),
            "{args:?}: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        out
    };
    let list = cam_json::UnixValue::parse(&run(&["--json", "list"]).stdout).unwrap();
    assert_eq!(list[0]["task"], record["task"]);
    assert_eq!(list[0]["context_path"], record["context_path"]);
    let status =
        cam_json::UnixValue::parse(&run(&["--json", "status", "abc12345"]).stdout).unwrap();
    assert_eq!(status["task"], record["task"]);
    let hashed = cam_json::UnixValue::parse(&run(&["status", "--hash", "stale"]).stdout).unwrap();
    assert_eq!(hashed["agents"][0]["opaque"], record["opaque"]);
    let hash = hashed["hash"].as_str().unwrap();
    let unchanged = cam_json::UnixValue::parse(&run(&["status", "--hash", hash]).stdout).unwrap();
    assert_eq!(unchanged["unchanged"], true);
    run(&["update", "abc12345", "--tag", "new"]);
    let records =
        cam_json::UnixValue::parse(&fs::read(home.0.join(".cam/agents.json")).unwrap()).unwrap();
    assert_eq!(records[0]["opaque"], record["opaque"]);
    assert_eq!(records[0]["runtime"], record["runtime"]);
    assert_eq!(records[0]["task"]["future"], record["task"]["future"]);
    assert_eq!(records[0]["task"]["tags"][2], "new");
    assert!(!home.0.join(".claude/settings.json").exists());
    assert!(!home.0.join(".codex/config.toml").exists());
}
