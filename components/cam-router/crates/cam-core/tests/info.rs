use cam_core::{
    info::{self, Snapshot},
    legacy_json,
    record::AgentRecord,
};
use serde_json::{json, Value};
use std::io::Write;
use std::path::PathBuf;
use std::process::{Command, Stdio};

fn python(script: &str, input: &Value) -> Value {
    let program = std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into());
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    let mut child = Command::new(program)
        .args(["-B", "-c", script])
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
    let result = child.wait_with_output().unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    serde_json::from_slice(&result.stdout).unwrap()
}

#[test]
fn legacy_sorted_json_and_hash_match_python_for_unicode_integers_and_random_floats() {
    let mut cases = vec![
        json!(null),
        json!([]),
        json!({"z":"你好 🦀 \n\u{0}\u{7f}","a":[true,false,null,"\"\\/"]}),
    ];
    for raw in [
        "0",
        "-0",
        "-0.0",
        "1.0",
        "0.00001",
        "0.0001",
        "10000000000000000.0",
        "1.23e20",
        "1e-100",
        "1e400",
        "-1e400",
        "12345678901234567890123456789012345678901234567890",
    ] {
        cases.push(serde_json::from_str(raw).unwrap());
    }
    let mut seed = 123456789u64;
    for _ in 0..2000 {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        let value = f64::from_bits(seed);
        if value.is_finite() {
            cases.push(serde_json::Number::from_f64(value).unwrap().into());
        }
    }
    let expected = python("import hashlib,json,sys\nprint(json.dumps([{'json':json.dumps(v,sort_keys=True),'hash':hashlib.md5(json.dumps(v,sort_keys=True).encode()).hexdigest()[:8]} for v in json.load(sys.stdin)]))",&json!(cases));
    for (value, expected) in cases.iter().zip(expected.as_array().unwrap()) {
        assert_eq!(
            legacy_json::encode(value),
            expected["json"].as_str().unwrap(),
            "value={value}"
        );
        assert_eq!(
            legacy_json::status_hash(value),
            expected["hash"].as_str().unwrap(),
            "value={value}"
        );
    }
}

#[test]
fn public_agent_json_matches_python_for_flat_and_nested_schema() {
    let cases = json!([
        {"record":{"id":"a"},"updated_at":null,"socket":null},
        {"record":{"id":"b","name":null,"tool":"codex","prompt":"你好","auto_confirm":false,"auto_exit":true,"tags":["legacy"],"session":"cam-b","path":"/tmp/work space","monitor_pid":42,"started_at":"2026-01-01T00:00:00Z"},"updated_at":"2026-01-02T00:00:00Z","socket":"/tmp/cam-b.sock"},
        {"record":{"id":"c","status":"completed","task":{"name":"nested","tool":"claude","tags":["a"],"future":{"keep":true}},"context":{"name":"remote","host":"example.org"},"context_path":"/workspace","tmux_session":"cam-c","tmux_socket":"/explicit/socket","pid":null,"monitor_pid":17,"session_id":"sid","retry_count":2,"cost_estimate":1.25,"files_changed":["a.rs"]},"updated_at":"2026-02-01T00:00:00Z","socket":"/fallback/socket"},
        {"record":{"id":"d","task":{},"context":{"host":"localhost","name":"home"},"context_name":"","tmux_session":"","session":"old-session","pid":0,"hostname":"node.example.org"},"updated_at":null,"socket":null},
        {"record":{"id":"e","task":{"tags":null,"name":null},"transport_type":"ssh","context_id":"ctx","context_path":null,"path":"/legacy","state":"idle","status":"alive"},"updated_at":null,"socket":null}
    ]);
    let script = r#"
import ast,json,pathlib,sys
sys.path.insert(0,sys.argv[1])
from camc_pkg.storage import normalize_agent
source=pathlib.Path(sys.argv[1])/'camc_pkg/cli.py'
tree=ast.parse(source.read_text())
scope={'_SENTINEL':object()}
for function in tree.body:
    if isinstance(function,ast.FunctionDef) and function.name in ('_tf','_sf','_agent_to_cam_json'):
        module=ast.parse('pass')
        module.body=[function]
        exec(compile(module,str(source),'exec'),scope)
result=[]
for case in json.load(sys.stdin):
    scope['_find_tmux_socket']=lambda session: case['socket']
    scope['_compute_updated_at']=lambda record: case['updated_at']
    result.append(scope['_agent_to_cam_json'](normalize_agent(case['record']),_updated_at_override=case['updated_at']))
print(json.dumps(result))
"#;
    let expected = python(script, &cases);
    let actual: Vec<_> = cases
        .as_array()
        .unwrap()
        .iter()
        .map(|case| {
            let record = AgentRecord::new(case["record"].clone()).unwrap();
            info::agent_json(
                &record,
                case["socket"].as_str().map(std::path::Path::new),
                case["updated_at"].as_str(),
            )
        })
        .collect();
    assert_eq!(json!(actual), expected);
}

#[test]
fn grouping_and_timestamp_fallback_keep_dead_tools_and_retained_tmux_distinct() {
    let make = |id: &str, tags: Value, updated: Option<&str>| Snapshot {
        record: AgentRecord::new(json!({"id":id,"task":{"tags":tags}})).unwrap(),
        updated_at: updated.map(str::to_string),
        socket: None,
    };
    let mut values = vec![
        make("untagged", json!([]), Some("2026-03-01")),
        make("z", json!(["Z"]), Some("2026-04-01")),
        make("a-old", json!(["a"]), Some("2026-01-01")),
        make("a-new", json!(["A"]), Some("2026-02-01")),
        make("tie", json!(["a"]), Some("2026-02-01")),
    ];
    info::sort(&mut values);
    assert_eq!(
        values
            .iter()
            .map(|s| s.record.id().unwrap())
            .collect::<Vec<_>>(),
        ["a-new", "tie", "a-old", "z", "untagged"]
    );
    let record = AgentRecord::new(json!({"id":"a","status":"dead","state":"stopped","started_at":"2026-01-01","completed_at":"2026-01-03"})).unwrap();
    assert_eq!(
        info::static_updated_at(&record).as_deref(),
        Some("2026-01-03")
    );
    assert_eq!(record.text("status"), Some("dead"));
    assert_eq!(info::epoch_iso(1).as_deref(), Some("1970-01-01T00:00:01Z"));
    assert!(info::epoch_iso(0).is_none());
    assert!(info::epoch_iso(i64::MAX).is_none());
    assert!(info::same_host(None, "node.example.org"));
    assert!(info::same_host(Some("node"), "node.example.org"));
    assert!(!info::same_host(Some("other"), "node.example.org"));
}
