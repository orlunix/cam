use super::*;
use std::{
    os::unix::fs::{symlink, PermissionsExt},
    process::Command,
};
struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("cam-maintenance-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn conversion_keeps_reboot_policies_and_extensions_when_introducing_nested_task() {
    let record=AgentRecord::new(json!({"id":"old","session":"legacy","path":"/tmp/old","tool":"claude","requested_tool":"claude",
        "name":"old","auto_confirm":false,"auto_exit":true,"auto_exit_enable":true,"tags":["keep"],"system_prompt":"persona",
        "runtime":{"custom_launch":{"tool_dir":"/tools","tool_launcher":"manual","tool_env":["VALUE=literal"],"tool_args":["--extra","two words"]}},"extension":{"keep":true}})).unwrap();
    let converted = converted(
        &record,
        info::agent_json(&record, None, None),
        "abc12345",
        "cam-abc12345-m",
        None,
    )
    .unwrap();
    assert_eq!(converted.task_field("auto_confirm"), Some(&json!(false)));
    assert_eq!(converted.get("extension"), record.get("extension"));
    let replay = crate::launch::RunOptions::from_record(&converted).unwrap();
    assert_eq!(replay.tool_launcher, "manual");
    assert_eq!(replay.tool_env, ["VALUE=literal"]);
    assert_eq!(replay.tags, ["keep"]);
    assert_eq!(replay.system_prompt.as_deref(), Some("persona"));
    assert!(replay.auto_exit && replay.auto_exit_enable);
    assert_eq!(replay.tool_dir.as_deref(), Some(Path::new("/tools")));
    assert_eq!(replay.tool_args, ["--extra", "'two words'"]);
}

#[test]
fn legacy_backup_preserves_bytes_and_mtime_without_overwriting_collision_targets() {
    let fixture = Fixture::new();
    let path = fixture.0.join("agents.json");
    let raw = b"[ {\"id\":\"old\",\"session\":\"legacy\",\"future\":[]} ]\n\n";
    fs::write(&path, raw).unwrap();
    fs::set_permissions(&path, fs::Permissions::from_mode(0o640)).unwrap();
    let time = filetime::FileTime::from_unix_time(1234567, 456);
    filetime::set_file_mtime(&path, time).unwrap();
    let base = file::sibling(&path, ".legacy-20261030-010203");
    fs::write(&base, "existing backup").unwrap();
    let target = fixture.0.join("target");
    fs::write(&target, "must survive").unwrap();
    symlink(&target, file::sibling(&base, "-2")).unwrap();
    let output = backup(&AgentStore::new(&path), raw, "20261030-010203").unwrap();
    assert_eq!(output, file::sibling(&base, "-3"));
    assert_eq!(fs::read(&output).unwrap(), raw);
    let metadata = fs::metadata(&output).unwrap();
    assert_eq!(metadata.permissions().mode() & 0o777, 0o600);
    assert_eq!(
        filetime::FileTime::from_last_modification_time(&metadata),
        time
    );
    assert_eq!(fs::read_to_string(base).unwrap(), "existing backup");
    assert_eq!(fs::read_to_string(target).unwrap(), "must survive");
}

#[tokio::test]
async fn registry_edit_wait_is_cancellable_and_dropping_an_edit_leaves_original_bytes() {
    let fixture = Fixture::new();
    let path = fixture.0.join("agents.json");
    let store = AgentStore::new(&path);
    let raw = b"[ {\"id\":\"old\",\"future\":[]} ]\n\n";
    fs::write(&path, raw).unwrap();
    let mut held = store.edit().await.unwrap();
    held.records.clear();
    assert!(
        tokio::time::timeout(Duration::from_millis(50), store.edit())
            .await
            .is_err()
    );
    drop(held);
    assert_eq!(fs::read(&path).unwrap(), raw);
    let mut edit = tokio::time::timeout(Duration::from_secs(1), store.edit())
        .await
        .unwrap()
        .unwrap();
    edit.records[0].merge_unix(cam_json::unix_json!({"extra":"new"}).as_object().unwrap());
    edit.commit().unwrap();
    assert_eq!(store.list().unwrap()[0].get("future"), Some(&json!([])));
}

#[test]
fn unnamed_agent_updates_match_source_and_keep_extensions_and_existing_names() {
    let fixture = Fixture::new();
    let paths = CamPaths::from_home(&fixture.0);
    fs::create_dir(&paths.cam_dir).unwrap();
    let records = json!([
        {"id":"one11111","context_path":"/one/demo","task":{"name":"","tool":"pi","future":true}},
        {"id":"two22222","context_path":"/two/demo","name":null,"unknown":[1,2]},
        {"id":"three333","context_path":"/one/demo","task":{"name":"existing"}},
        {"id":"four4444","context_path":"/Unicode/名字/","task":{"name":null}},
        {"id":"five5555","context_path":"/","name":false},
        {"id":"six66666","context_path":"/six","task":{"name":123}},
        {"id":"seven777","context_path":"./","task":{"name":""}},
        {"id":"eight888","context_path":"../","task":{"name":""}}
    ]);
    fs::write(paths.agents(), serde_json::to_vec(&records).unwrap()).unwrap();
    let reference = fixture.0.join("reference.json");
    fs::write(&reference, serde_json::to_vec(&records).unwrap()).unwrap();
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    let code="import contextlib,io,json,sys\nsys.path.insert(0,sys.argv[1])\nfrom camc_pkg import cli,storage\nstore=storage.AgentStore(sys.argv[2])\ncli.AgentStore=lambda:store\ncli._kill_all_monitors=lambda:0\ncli.install_default_configs=lambda **kwargs:{}\ncli._do_heal=lambda:None\ncli._refresh_embedded_skills_after_heal=lambda:None\nwith contextlib.redirect_stdout(io.StringIO()):cli.cmd_upgrade(None)\nprint(json.dumps(store.list()))";
    let result =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .args(["-B", "-c", code])
            .arg(source)
            .arg(reference)
            .env("HOME", &fixture.0)
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .output()
            .unwrap();
    assert!(result.status.success(), "{:?}", result);
    let expected: Value = serde_json::from_slice(&result.stdout).unwrap();
    assert_eq!(name_unnamed(&paths).unwrap(), 6);
    assert_eq!(
        json!(AgentStore::new(paths.agents()).list().unwrap()),
        expected
    );
    let before = fs::read(paths.agents()).unwrap();
    assert_eq!(name_unnamed(&paths).unwrap(), 0);
    assert_eq!(fs::read(paths.agents()).unwrap(), before);
    assert!(!paths.cam_dir.join("context.json").exists());
}
