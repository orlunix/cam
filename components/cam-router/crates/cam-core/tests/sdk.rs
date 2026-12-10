use cam_core::{
    record::AgentRecord,
    sdk::{management, operation},
};
use serde_json::{json, Value};
use std::{
    io::Write,
    path::PathBuf,
    process::{Command, Stdio},
};

fn oracle(script: &str, input: &Value) -> Value {
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    let mut child =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .args([
                "-B",
                "-c",
                &format!(
            "import json,sys\nsys.path.insert(0,sys.argv[1])\ndata=json.load(sys.stdin)\n{script}"
        ),
            ])
            .arg(source)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(input).unwrap())
        .unwrap();
    let out = child.wait_with_output().unwrap();
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(&out.stdout).unwrap()
}

#[test]
fn metadata_nested_defaults_and_legacy_fallbacks_match_source() {
    let records = [
        json!({"id":"plain", "hostname":"tmux-owner", "name":"Legacy", "tool":"claude", "tags":["legacy", 7]}),
        json!({"id":"nested", "name":"Legacy", "tool":"claude", "tags":["legacy"], "task":{}}),
        json!({"id":"empty", "name":"Legacy", "tool":"claude", "context_path":"", "path":"/workspace", "task":{"name":"", "tool":"", "tags":["new",false]}}),
        json!({"id":"null", "name":"Legacy", "tool":null, "task":{"name":null,"tool":null,"tags":null}}),
        json!({"id":"new", "task":{"name":"新 🦀", "tool":"codex", "tags":["new"]}}),
    ].into_iter().map(|v|AgentRecord::new(v).unwrap()).collect::<Vec<_>>();
    let expected=oracle("from camc_pkg.server_management import _agent_metadata\nprint(json.dumps([_agent_metadata(r,'node') for r in data]))", &json!(records));
    assert_eq!(
        json!(records
            .iter()
            .map(|r| management::metadata(r, "node").unwrap())
            .collect::<Vec<_>>()),
        expected
    );
}

#[test]
fn addressed_operations_match_the_public_source_protocol() {
    // Option allowlists were removed from the Python transport. Compare its
    // public operation contract instead of importing a deleted private table.
    let expected = oracle("from camc_pkg.server_protocol import CAM_AGENT_OPERATIONS\nprint(json.dumps(sorted(CAM_AGENT_OPERATIONS)))", &Value::Null);
    let mut actual = cam_protocol::AGENT_OPERATIONS.to_vec();
    actual.sort();
    assert_eq!(json!(actual), expected);
    for name in actual { assert!(operation::options(name).is_some()); }
    assert!(operation::options("agent.list").is_none());
}

#[tokio::test]
async fn relationship_tags_remain_metadata_and_do_not_validate_roles() {
    use cam_core::{paths::CamPaths, runtime::Environment, sdk::Context, store::AgentStore};
    struct Temp(std::path::PathBuf);
    impl Drop for Temp {
        fn drop(&mut self) { let _ = std::fs::remove_dir_all(&self.0); }
    }
    let temp = Temp(std::env::temp_dir().join(format!("cam-tags-{}", uuid::Uuid::new_v4())));
    let paths = CamPaths::from_home(&temp.0);
    let context = Context { paths: paths.clone(), env: Environment::new(),
        executable: std::env::current_exe().unwrap(), node: "node-a".into(),
        state: temp.0.join("state.db") };
    let store = AgentStore::new(paths.agents());
    let record = AgentRecord::new(json!({"id":"beefcafe", "hostname":cam_core::info::hostname().unwrap(),
        "status":"alive", "state":"running", "pid":123, "launch_id":"same-launch",
        "task":{"name":"worker", "tool":"claude", "tags":["review"]}})).unwrap();
    store.save(record.clone()).unwrap();
    let tags = json!(["review", "parent:11111111", "children:22222222",
        "parent:node-a:11111111", "parent:node-z:22222222",
        "children:example.com:33333333"]);
    let result = context.control("agent.update", &json!({"agent_id":"beefcafe", "tags":tags})).await.unwrap();
    assert_eq!(result["agent"]["tags"], tags);
    let saved = store.get("beefcafe").unwrap().unwrap();
    assert_eq!(saved.text("launch_id"), record.text("launch_id"));
    assert_eq!(saved.get("pid"), record.get("pid"));
    assert_eq!(saved.get("status"), record.get("status"));
    let before = std::fs::read(paths.agents()).unwrap();
    for bad in ["bad tag".to_string(), "parent:node:$(id)".to_string(), "x".repeat(65)] {
        assert!(context.control("agent.update", &json!({"agent_id":"beefcafe", "tags":[bad]})).await.is_err());
        assert_eq!(std::fs::read(paths.agents()).unwrap(), before);
    }
    context.control("agent.update", &json!({"agent_id":"beefcafe", "tags":["review"]})).await.unwrap();
    assert_eq!(store.get("beefcafe").unwrap().unwrap(), record);
}
