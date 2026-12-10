//! Exercise the actual shared registry across Python/native writers. These
//! fixtures never inspect or mutate the user's registry or existing agents.
use cam_core::{info, legacy_json, monitor, properties, store::AgentStore};
use cam_json::{unix_json as json, UnixText, UnixValue};
use std::{
    fs,
    io::Write,
    os::unix::ffi::OsStrExt,
    path::PathBuf,
    process::{Command, Stdio},
};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("cam-registry-unix-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
    fn store(&self) -> AgentStore {
        AgentStore::new(self.0.join("agents.json"))
    }
    fn python(&self, script: &str, input: &[u8]) -> Vec<u8> {
        let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
        let prelude="import sys,json\nsys.path.insert(0,sys.argv[1])\nfrom camc_pkg.storage import AgentStore\ns=AgentStore(sys.argv[2])\n";
        let mut child = Command::new(
            std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()),
        )
        .args(["-B", "-c", &format!("{prelude}{script}")])
        .arg(source)
        .arg(self.store().path())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
        child.stdin.take().unwrap().write_all(input).unwrap();
        let out = child.wait_with_output().unwrap();
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        out.stdout
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

const RECORD: &[u8] = br#"{"id":"abc12345","launch_id":"first","status":"alive","state":"idle","phase":"started","context_path":"/tmp/work-\udcff","task":{"name":"raw-\udc80","tool":"codex","tags":["old","tag-\udcff"],"future":{"\udcff":"\ud800","literal":"\\udcff","replacement":"\ufffd"}},"runtime":{"preparing":false,"future":["\udcff",{"$serde_json::private::Number":"not-a-number"}]},"opaque":{"\udc80":["\udcff","\ud800",1234567890123456789012345678901234567890],"$serde_json::private::RawValue":"null"}}"#;

#[test]
fn python_native_python_updates_preserve_unix_bytes_surrogates_and_extensions() {
    let fixture = Fixture::new();
    fixture.python("s.save(json.load(sys.stdin))", RECORD);
    let store = fixture.store();
    let original = store.get("abc12345").unwrap().unwrap();
    let expected_task = original.get("task").unwrap().clone();
    let expected_opaque = original.get("opaque").unwrap().clone();
    assert!(monitor::guarded_update(
        &store,
        "abc12345",
        Some("first"),
        &json!({"state":"running","phase":"started"})
    )
    .unwrap());
    properties::update(
        &store,
        "abc12345",
        &properties::Update {
            tags: vec!["new".into()],
            ..Default::default()
        },
    )
    .unwrap();
    let native = store.get("abc12345").unwrap().unwrap();
    assert_eq!(native.get("opaque"), Some(&expected_opaque));
    assert_eq!(
        native.get("task").unwrap()["future"],
        expected_task["future"]
    );
    assert_eq!(native.get("task").unwrap()["name"], expected_task["name"]);
    assert_eq!(
        native.get("task").unwrap()["tags"][1],
        expected_task["tags"][1]
    );
    assert_eq!(native.get("task").unwrap()["tags"][2], "new");
    assert_eq!(native.get("runtime"), original.get("runtime"));
    let after=fixture.python("s.update('abc12345',expected_launch_id='first',python_seen=True)\nprint(json.dumps(s.get('abc12345')))",b"");
    let after = UnixValue::parse(&after).unwrap();
    assert_eq!(after["opaque"], expected_opaque);
    assert_eq!(after["task"], native.get("task").unwrap().clone());
    assert_eq!(after["python_seen"], true);
    let work = after["context_path"]
        .as_text()
        .unwrap()
        .to_os_string()
        .unwrap();
    assert_eq!(work.as_bytes(), b"/tmp/work-\xff");
    let nested = &after["task"]["future"];
    assert_ne!(nested["literal"], nested["replacement"]);
    assert_eq!(nested.get("literal").unwrap().as_str(), Some("\\udcff"));
}

#[test]
fn raw_registry_status_hash_and_snapshot_match_python() {
    let fixture = Fixture::new();
    fixture.python("s.save(json.load(sys.stdin))", RECORD);
    let store = fixture.store();
    let records = store.list().unwrap();
    let expected=fixture.python("import hashlib\na=s.list()\nv=json.dumps(a,sort_keys=True)\nprint(json.dumps({'encoded':v,'hash':hashlib.md5(v.encode()).hexdigest()[:8]}))",b"");
    let expected = UnixValue::parse(&expected).unwrap();
    assert_eq!(
        legacy_json::encode(&records),
        expected["encoded"].as_str().unwrap()
    );
    assert_eq!(
        legacy_json::status_hash(&records),
        expected["hash"].as_str().unwrap()
    );
    let socket = std::path::Path::new(std::ffi::OsStr::from_bytes(b"/tmp/socket-\xff"));
    let snapshot = info::agent_json(&records[0], Some(socket), None);
    let expected_record = UnixValue::parse(RECORD).unwrap();
    assert_eq!(snapshot["task"], expected_record["task"]);
    assert_eq!(snapshot["context_path"], expected_record["context_path"]);
    assert_eq!(
        snapshot["tmux_socket"],
        json!(UnixText::from_os(socket.as_os_str()))
    );
    assert_eq!(
        UnixValue::parse(&serde_json::to_vec(&snapshot).unwrap()).unwrap(),
        snapshot
    );
}

#[test]
fn mixed_python_native_writers_keep_all_fields_and_generation_guards() {
    let fixture = Fixture::new();
    fixture.python("s.save(json.load(sys.stdin))", RECORD);
    let store = fixture.store();
    std::thread::scope(|scope| {
        scope.spawn(|| { fixture.python("for n in range(20): s.update('abc12345',expected_launch_id='first',**{'python_'+str(n):'\\udcff'})",b""); });
        for n in 0..20 {
            let fields = serde_json::json!({format!("native_{n}"):n});
            store
                .update("abc12345", Some("first"), fields.as_object().unwrap())
                .unwrap()
                .unwrap();
        }
    });
    let record = store.get("abc12345").unwrap().unwrap();
    for n in 0..20 {
        assert!(record.get(&format!("native_{n}")).is_some());
        assert_eq!(
            record
                .get(&format!("python_{n}"))
                .unwrap()
                .as_text()
                .unwrap()
                .to_os_string()
                .unwrap()
                .as_bytes(),
            b"\xff"
        );
    }
    let before = fs::read(store.path()).unwrap();
    assert!(!monitor::guarded_update(
        &store,
        "abc12345",
        Some("stale"),
        &json!({"status":"dead","state":"failed"})
    )
    .unwrap());
    // A rejected guarded update may reformat the registry, but must preserve
    // every field and the active generation.
    assert_eq!(
        UnixValue::parse(&fs::read(store.path()).unwrap()).unwrap(),
        UnixValue::parse(&before).unwrap()
    );
    assert_eq!(
        store.get("abc12345").unwrap().unwrap().text("status"),
        Some("alive")
    );
}

#[test]
fn nested_json_builder_does_not_turn_literal_reserved_keys_into_types() {
    let data = UnixValue::parse(RECORD).unwrap();
    let key = UnixText::from_os(std::ffi::OsStr::from_bytes(b"key-\xff"));
    let built = json!({"records":[data.clone(),null,true,1],(key.clone()):{"nested":data["opaque"].clone()},});
    let parsed = UnixValue::parse(&serde_json::to_vec(&built).unwrap()).unwrap();
    assert_eq!(parsed["records"][0], data);
    assert!(parsed.as_object().unwrap().contains_key(&key));
    assert!(parsed["records"][0]["runtime"]["future"][1].is_object());
    assert_eq!(
        parsed["records"][0]["opaque"]["$serde_json::private::RawValue"],
        "null"
    );
}

#[test]
fn monitor_feedback_retries_preserve_raw_extension_fields() {
    use cam_core::{
        adapter::Adapter,
        monitor::model::{Action, Feedback, Model},
    };
    let value=UnixValue::parse(br#"{"kind":"message","text":"\udcff","opaque":{"\udcff":"\ud800"},"literal":"\\udcff","huge":123456789012345678901234567890}"#).unwrap();
    let mut model = Model::new(100.0, false, 2.0);
    model.feedback = Some(Feedback::from_value(&value).unwrap());
    let adapter=Adapter::from_data("fixture",serde_json::json!({"adapter":{"cursor_flag_support":false},"launch":{"ready_pattern":"^READY"},"monitor":{"idle_stable_seconds":10000}}),Vec::new()).unwrap();
    model.tick(
        "READY\nstatus",
        None,
        100.0,
        &adapter,
        None,
        false,
        "",
        false,
    );
    let actions = model.tick(
        "READY\nstatus",
        None,
        160.0,
        &adapter,
        None,
        false,
        "",
        false,
    );
    let persisted = actions
        .iter()
        .find_map(|a| match a {
            Action::Update { fields } if fields["screen_fallback"].is_object() => {
                Some(&fields["screen_fallback"])
            }
            _ => None,
        })
        .unwrap();
    for key in ["text", "opaque", "literal", "huge"] {
        assert_eq!(persisted[key], value[key]);
    }
    assert_eq!(persisted["attempts"], 1);
}

#[test]
fn runtime_cleanup_checks_raw_paths_and_owner_marker() {
    let fixture = Fixture::new();
    let root = fixture.0.join(std::ffi::OsStr::from_bytes(b"runtime-\xff"));
    let path = root.join("abc12345");
    fs::create_dir_all(&path).unwrap();
    let root_text = UnixText::from_os(root.as_os_str());
    let info = json!({"root":root_text,"path":UnixText::from_os(path.as_os_str()),"future":"keep"});
    let marker = json!({"schema":"camc-runtime-home/1","owner_id":"wrong","root":root_text});
    fs::write(
        path.join(cam_core::runtime_home::MARKER),
        serde_json::to_vec(&marker).unwrap(),
    )
    .unwrap();
    assert!(!cam_core::runtime_home::remove(&info, "abc12345").unwrap());
    assert!(path.exists());
    let marker = json!({"schema":"camc-runtime-home/1","owner_id":"abc12345","root":root_text});
    fs::write(
        path.join(cam_core::runtime_home::MARKER),
        serde_json::to_vec(&marker).unwrap(),
    )
    .unwrap();
    assert!(cam_core::runtime_home::remove(&info, "abc12345").unwrap());
    assert!(!path.exists());
    assert!(!cam_core::runtime_home::remove(&info, "abc12345").unwrap());
}

#[test]
fn unicode_only_wire_metadata_errors_explicitly_without_damaging_local_state() {
    let raw = UnixValue::parse(RECORD).unwrap();
    let record = cam_core::record::AgentRecord::new(raw.clone()).unwrap();
    let error = cam_core::sdk::management::metadata(&record, "node")
        .unwrap_err()
        .to_string();
    assert!(error.contains("wire protocol v1"));
    assert!(!error.contains("raw-") && !error.contains("work-"));
    let mut compatible = raw;
    compatible["context_path"] = json!("/tmp/work");
    compatible["task"]["name"] = json!("Agent");
    compatible["task"]["tags"] = json!(["a"]);
    let record = cam_core::record::AgentRecord::new(compatible).unwrap();
    assert!(cam_core::sdk::management::metadata(&record, "node").is_ok());
    assert!(record.get("opaque").is_some());
}
