use cam_core::events::EventStore;
use cam_core::record::{resolve, AgentRecord};
use cam_core::store::AgentStore;
use serde_json::{json, Map, Value};
use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::process::{Command, Stdio};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let root = std::env::var_os("CAMC_TEST_STATE_ROOT")
            .map(PathBuf::from)
            .unwrap_or_else(std::env::temp_dir);
        let path = root.join(format!("cam-core-test-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
    fn store(&self) -> AgentStore {
        AgentStore::new(self.0.join("agents.json"))
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn record(value: Value) -> AgentRecord {
    AgentRecord::new(value).unwrap()
}
fn fields(value: Value) -> Map<String, Value> {
    value.as_object().unwrap().clone()
}

fn reference(script: &str, input: &Value) -> Value {
    let python = std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into());
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    let prelude = "import json, sys\nsys.path.insert(0, sys.argv[1])\nfrom camc_pkg.storage import AgentStore, normalize_agent, EventStore\ndata = json.load(sys.stdin)\n";
    let mut process = Command::new(python)
        .args(["-B", "-c", &format!("{prelude}{script}")])
        .arg(source)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    process
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(input).unwrap())
        .unwrap();
    let output = process.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "Python reference failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).unwrap()
}

#[test]
fn lifecycle_matrix_matches_python_and_preserves_extension_fields() {
    let mut inputs = Vec::new();
    for status in [
        Value::Null,
        json!("alive"),
        json!("dead"),
        json!("starting"),
        json!("pending"),
        json!("complete"),
        json!("completed"),
        json!("stopped"),
        json!("failed"),
        json!("killed"),
        json!("legacy-unknown"),
    ] {
        for state in [
            Value::Null,
            json!("idle"),
            json!("running"),
            json!("initializing"),
            json!("stopped"),
            json!("failed"),
            json!("killed"),
            json!("editing"),
        ] {
            for phase in [
                Value::Null,
                json!("initializing"),
                json!("started"),
                json!("planning"),
            ] {
                for preparing in [Value::Null, json!(false), json!(true), json!("yes")] {
                    inputs.push(json!({"id": "abc123", "status": status, "state": state,
                        "phase": phase, "runtime": {"preparing": preparing, "future": [1,2]},
                        "extension": {"unicode": "你好 🦀", "opaque": [null, true, 3]}}));
                }
            }
        }
    }
    let expected = reference(
        "print(json.dumps([normalize_agent(a) for a in data]))",
        &json!(inputs),
    );
    let actual: Vec<_> = inputs.into_iter().map(record).collect();
    assert_eq!(serde_json::to_value(actual).unwrap(), expected);
}

#[test]
fn lookup_precedence_matches_python_for_legacy_and_nested_records() {
    let agents = json!([
        {"id":"abc1", "name":"Build", "tmux_session":"private-session"},
        {"id":"abc2", "task":{"name":"Other"}, "name":"ignored", "session":"legacy-session"},
        {"id":"4", "name":"Dup"}, {"id":"efgh", "name":"Dup"},
        {"id":"xyz", "name":"中文"}
    ]);
    let queries = json!([
        "abc1",
        "abc",
        "private-session",
        "legacy-session",
        "other",
        "oth",
        "ignored",
        "du",
        "dup",
        "4",
        "1",
        " 2 ",
        "+3",
        "0",
        "99",
        "xyz",
        "中",
        "missing"
    ]);
    let input = json!({"agents":agents,"queries":queries});
    let expected = reference("s=AgentStore()\ns._read=lambda: [normalize_agent(a) for a in data['agents']]\nprint(json.dumps([s.get(q) for q in data['queries']]))", &input);
    let records: Vec<_> = input["agents"]
        .as_array()
        .unwrap()
        .iter()
        .cloned()
        .map(record)
        .collect();
    let actual: Vec<_> = input["queries"]
        .as_array()
        .unwrap()
        .iter()
        .map(|q| resolve(&records, q.as_str().unwrap()).cloned())
        .collect();
    assert_eq!(serde_json::to_value(actual).unwrap(), expected);
}

#[test]
fn first_terminal_result_and_reboot_launch_identity_win_over_late_monitors() {
    let fixture = Fixture::new();
    let store = fixture.store();
    store.save(record(json!({"id":"a", "launch_id":"first", "status":"alive", "state":"running", "custom":{"keep":true}}))).unwrap();
    assert!(store
        .update(
            "a",
            Some("first"),
            &fields(json!({"status":"dead", "state":"stopped"}))
        )
        .unwrap()
        .is_some());
    assert!(store
        .update(
            "a",
            Some("first"),
            &fields(json!({"status":"dead", "state":"failed"}))
        )
        .unwrap()
        .is_none());
    assert!(store
        .update("a", None, &fields(json!({"state":"running"})))
        .unwrap()
        .is_none());
    assert_eq!(
        store.get("a").unwrap().unwrap().text("state"),
        Some("stopped")
    );
    store.update("a", None, &fields(json!({"launch_id":"second", "status":"alive", "state":"running", "phase":"initializing"}))).unwrap();
    assert!(store
        .update(
            "a",
            Some("first"),
            &fields(json!({"status":"dead", "state":"killed"}))
        )
        .unwrap()
        .is_none());
    let current = store.get("a").unwrap().unwrap();
    assert_eq!(current.text("status"), Some("alive"));
    assert_eq!(
        current.get("custom"),
        Some(&cam_json::unix_json!({"keep":true}))
    );
}

#[test]
fn mutation_sequence_matches_python() {
    let operations = json!([
        ["save", {"id":"a", "status":"starting", "launch_id":"one", "future":{"x":[1,2]}}],
        ["update", "a", "one", {"phase":"started", "state":"idle"}],
        ["update", "a", "old", {"status":"dead", "state":"failed"}],
        ["update", "a", "one", {"status":"dead", "state":"stopped"}],
        ["update", "a", "one", {"status":"dead", "state":"failed"}],
        ["update", "a", null, {"state":"running"}],
        ["update", "a", null, {"status":"alive", "state":"initializing", "launch_id":"two"}],
        ["save", {"id":"b", "status":"completed"}], ["remove", "missing"], ["remove", "b"]
    ]);
    let expected = reference(
        r#"
import tempfile, os
with tempfile.TemporaryDirectory() as root:
    s=AgentStore(os.path.join(root,'agents.json'))
    results=[]
    for op in data:
        if op[0]=='save': result=s.save(op[1])
        elif op[0]=='update': result=s.update(op[1],expected_launch_id=op[2],**op[3])
        else: result=s.remove(op[1])
        results.append({'result':result,'agents':s.list()})
    print(json.dumps(results))
"#,
        &operations,
    );
    let fixture = Fixture::new();
    let store = fixture.store();
    let mut results = Vec::new();
    for op in operations.as_array().unwrap() {
        let result = match op[0].as_str().unwrap() {
            "save" => {
                store.save(record(op[1].clone())).unwrap();
                Value::Null
            }
            "update" => serde_json::to_value(
                store
                    .update(
                        op[1].as_str().unwrap(),
                        op[2].as_str(),
                        &fields(op[3].clone()),
                    )
                    .unwrap(),
            )
            .unwrap(),
            _ => json!(store.remove(op[1].as_str().unwrap()).unwrap()),
        };
        results.push(json!({"result":result,"agents":store.list().unwrap()}));
    }
    assert_eq!(json!(results), expected);
}

#[test]
fn corrupted_registry_is_reported_and_never_replaced() {
    let fixture = Fixture::new();
    let store = fixture.store();
    let broken = b"[{\"id\":\"important\",\"secret\":\"not-complete";
    fs::write(store.path(), broken).unwrap();
    assert!(store.list().is_err());
    assert!(store.save(record(json!({"id":"new"}))).is_err());
    assert!(store.remove("important").is_err());
    assert_eq!(fs::read(store.path()).unwrap(), broken);
}

#[test]
fn concurrent_writers_do_not_lose_records_and_files_are_private() {
    let fixture = Fixture::new();
    let store = fixture.store();
    let workers: Vec<_> = (0..6)
        .map(|worker| {
            let store = store.clone();
            std::thread::spawn(move || {
                for item in 0..20 {
                    store
                        .save(record(json!({"id":format!("{worker}-{item}")})))
                        .unwrap();
                }
            })
        })
        .collect();
    for worker in workers {
        worker.join().unwrap();
    }
    assert_eq!(store.list().unwrap().len(), 120);
    assert_eq!(
        fs::metadata(store.path()).unwrap().permissions().mode() & 0o777,
        0o600
    );
    let leftovers = fs::read_dir(&fixture.0)
        .unwrap()
        .filter_map(|p| p.ok())
        .filter(|p| p.file_name().to_string_lossy().contains(".tmp."))
        .count();
    assert_eq!(leftovers, 0);
}

#[test]
fn event_filter_tail_and_rotation_match_reference() {
    let fixture = Fixture::new();
    let path = fixture.0.join("events.jsonl");
    let events = vec![
        json!({"agent_id":"abc1","ts":"2026-01-01T00:00:00Z","type":"monitor_start","detail":{}}),
        json!({"agent_id":"abc2","ts":"2026-01-02T00:00:00Z","type":"state_change","detail":{"from":"running","to":"idle"}}),
        json!({"agent_id":"xyz","ts":"2026-01-03T00:00:00Z","type":"tool_exit","detail":{"state":"stopped"}}),
    ];
    let bytes = events
        .iter()
        .map(|e| format!("{}\n", e))
        .collect::<String>()
        + "invalid interrupted write\n";
    fs::write(&path, bytes).unwrap();
    let store = EventStore::new(&path);
    let queries = json!([
        [null, null, 0],
        [null, null, 1],
        [null, null, -1],
        ["abc", null, 2],
        [null, "2026-01-02T00:00:00Z", 100],
        ["missing", null, 0]
    ]);
    let expected = reference("s=EventStore(data['path'])\nprint(json.dumps([s.read(agent_id=q[0],since=q[1],limit=q[2]) for q in data['queries']]))", &json!({"path":path,"queries":queries}));
    let actual: Vec<_> = queries
        .as_array()
        .unwrap()
        .iter()
        .map(|q| {
            store
                .read(q[0].as_str(), q[1].as_str(), q[2].as_i64().unwrap())
                .unwrap()
        })
        .collect();
    assert_eq!(json!(actual), expected);
    assert_eq!(store.rotate_before("2026-01-02T00:00:00Z").unwrap(), 1);
    assert_eq!(store.read(None, None, 0).unwrap(), events[1..]);
}

#[test]
fn concurrent_event_append_is_valid_jsonl_and_missing_storage_is_empty() {
    let fixture = Fixture::new();
    assert!(fixture.store().list().unwrap().is_empty());
    let events = EventStore::new(fixture.0.join("events.jsonl"));
    assert!(events.read(None, None, 0).unwrap().is_empty());
    let workers: Vec<_> = (0..5)
        .map(|worker| {
            let events = events.clone();
            std::thread::spawn(move || {
                for n in 0..50 {
                    events
                        .append(
                            &format!("a-{worker}"),
                            "test",
                            json!({"n":n,"unicode":"你好"}),
                        )
                        .unwrap();
                }
            })
        })
        .collect();
    for worker in workers {
        worker.join().unwrap();
    }
    assert_eq!(events.read(None, None, 0).unwrap().len(), 250);
}

#[test]
fn python_and_rust_share_the_same_registry_lock() {
    let fixture = Fixture::new();
    let store = fixture.store();
    let python = std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into());
    let mut child = Command::new(python).args(["-B", "-c", "import fcntl,sys\nf=open(sys.argv[1],'w')\nfcntl.flock(f,fcntl.LOCK_EX)\nprint('locked',flush=True)\nsys.stdin.read(1)"])
        .arg(fixture.0.join("agents.json.lock")).stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().unwrap();
    let mut release = child.stdin.take().unwrap();
    let mut line = String::new();
    BufReader::new(child.stdout.take().unwrap())
        .read_line(&mut line)
        .unwrap();
    assert_eq!(line.trim(), "locked");
    let (sent, received) = std::sync::mpsc::channel();
    let worker = std::thread::spawn(move || {
        sent.send(store.save(record(json!({"id":"after-lock"}))))
            .unwrap();
    });
    assert!(matches!(
        received.recv_timeout(std::time::Duration::from_millis(80)),
        Err(std::sync::mpsc::RecvTimeoutError::Timeout)
    ));
    release.write_all(b"x").unwrap();
    assert!(child.wait().unwrap().success());
    received
        .recv_timeout(std::time::Duration::from_secs(5))
        .unwrap()
        .unwrap();
    worker.join().unwrap();
    assert!(fixture.store().get("after-lock").unwrap().is_some());
}

#[test]
fn mixed_python_and_rust_mutations_keep_all_records() {
    let fixture = Fixture::new();
    let store = fixture.store();
    let python = std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into());
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    let mut child = Command::new(python).args(["-B", "-c", "import sys\nsys.path.insert(0,sys.argv[1])\nfrom camc_pkg.storage import AgentStore\ns=AgentStore(sys.argv[2])\nfor n in range(60): s.save({'id':'python-'+str(n),'future':{'source':'python'}})"])
        .arg(source).arg(store.path()).spawn().unwrap();
    let native_result = (|| {
        for n in 0..60 {
            store.save(record(
                json!({"id":format!("rust-{n}"),"future":{"source":"rust"}}),
            ))?;
        }
        Ok::<_, cam_core::Error>(())
    })();
    // Wait before asserting: even a failed native write must not leave the
    // reference process recreating its fixture directory during cleanup.
    let python_status = child.wait().unwrap();
    native_result.unwrap();
    assert!(python_status.success());
    assert_eq!(store.list().unwrap().len(), 120);
}

#[test]
fn unrelated_updates_never_round_unknown_large_integer_fields() {
    let fixture = Fixture::new();
    let store = fixture.store();
    let number = "12345678901234567890123456789012345678901234567890";
    let raw = format!("[{{\"id\":\"a\",\"extension\":{{\"large_integer\":{number}}}}}]");
    fs::write(store.path(), raw).unwrap();
    store
        .update("a", None, &fields(json!({"name":"new name"})))
        .unwrap();
    let bytes = fs::read_to_string(store.path()).unwrap();
    assert!(
        bytes.contains(number),
        "opaque integer was rounded: {bytes}"
    );
    let expected = reference(
        "print(json.dumps(data))",
        &serde_json::from_str::<Value>(&bytes).unwrap(),
    );
    assert_eq!(
        serde_json::to_value(store.list().unwrap()).unwrap(),
        expected
    );
}
