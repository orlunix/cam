use cam_core::{
    properties::{self, Update},
    record::AgentRecord,
    store::AgentStore,
};
use serde_json::{json, Value};
use std::{
    fs,
    io::Write,
    path::PathBuf,
    process::{Command, Stdio},
};
struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("cam-properties-{}", uuid::Uuid::new_v4()));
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
fn task_updates_match_source_for_legacy_fields_tags_and_launcher_policy() {
    let fixture = Fixture::new();
    let mut cases = Vec::new();
    for mut record in [
        json!({"id":"abc12345","name":"old","tool":"pi","prompt":"task","extra":{"big":123456789012345678901234567890u128}}),
        json!({"id":"abc12345","task":{"name":"old","tags":["x","x",3,null],"extra":[1,2]},"runtime":{"launcher":null}}),
        json!({"id":"abc12345","task":{"name":null,"tags":"invalid"},"runtime":{"launcher":{}}}),
        json!({"id":"abc12345","task":"legacy","auto_confirm":false,"runtime":"opaque"}),
        json!({"id":"abc12345","task":{},"runtime":{"future":[null,true]}}),
    ] {
        record["status"] = json!("alive");
        record["state"] = json!("idle");
        record["phase"] = json!("started");
        for change in [
            json!({}),
            json!({"name":""}),
            json!({"name":"renamed 你好"}),
            json!({"auto_confirm":true}),
            json!({"auto_confirm":false}),
            json!({"tags":["new","new","x"]}),
            json!({"untag":["x","missing"]}),
            json!({"tags":["new","x"],"untag":["new","x","x"],"name":"final","auto_confirm":true}),
        ] {
            cases.push(json!({"record":record,"change":change}));
        }
    }
    let script = r#"
import ast,copy,json,sys,types
from pathlib import Path
sys.path.insert(0,sys.argv[1]);from camc_pkg.storage import normalize_agent
source=Path(sys.argv[1])/'camc_pkg/cli.py';tree=ast.parse(source.read_text())
node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='cmd_update')
code=compile(ast.Module(body=[node],type_ignores=[]),str(source),'exec');out=[]
for case in json.load(sys.stdin):
 saved=[normalize_agent(copy.deepcopy(case['record']))];messages=[]
 class Store:
  def get(self,ref):return copy.deepcopy(saved[0])
  def save(self,record):saved[0]=normalize_agent(copy.deepcopy(record))
 def uses(record):return isinstance(record.get('runtime'),dict) and 'launcher' in record['runtime']
 scope={'sys':sys,'AgentStore':Store,'record_uses_tool_launcher':uses}
 scope.update({name:messages.append for name in ('print_info','print_warning','print_success','print_error')})
 exec(code,scope);change=case['change'];status=0
 try:scope['cmd_update'](types.SimpleNamespace(id='abc12345',name=change.get('name'),auto_confirm=change.get('auto_confirm'),tag=change.get('tags',[]),untag=change.get('untag',[])))
 except SystemExit as error:status=error.code
 out.append({'code':status,'record':saved[0],'messages':messages})
print(json.dumps(out))
"#;
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    let mut child =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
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
        .write_all(&serde_json::to_vec(&cases).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let expected: Vec<Value> = serde_json::from_slice(&output.stdout).unwrap();
    for (index, (case, expected)) in cases.iter().zip(expected).enumerate() {
        let store = AgentStore::new(fixture.0.join(format!("{index}.json")));
        store
            .save(AgentRecord::new(case["record"].clone()).unwrap())
            .unwrap();
        let change = &case["change"];
        let change = Update {
            name: change["name"].as_str().map(Into::into),
            auto_confirm: change["auto_confirm"].as_bool(),
            tags: cam_core::adapter::strings(change.get("tags"))
                .into_iter()
                .map(Into::into)
                .collect(),
            untag: cam_core::adapter::strings(change.get("untag"))
                .into_iter()
                .map(Into::into)
                .collect(),
        };
        let (code, messages) = match properties::update(&store, "abc12345", &change) {
            Ok(result) => {
                let mut messages = result.messages;
                messages.push(format!("Agent {} updated", result.id).into());
                (0, messages)
            }
            Err(error) => (1, vec![error.to_string().into()]),
        };
        assert_eq!(
            json!({"code":code,"record":store.list().unwrap()[0],"messages":messages}),
            expected,
            "case {case}"
        );
    }
}

#[test]
fn missing_foreign_and_corrupt_records_are_never_replaced() {
    let fixture = Fixture::new();
    let path = fixture.0.join("agents.json");
    let store = AgentStore::new(&path);
    let change = Update {
        name: Some("changed".into()),
        ..Update::default()
    };
    assert!(properties::update(&store, "missing", &change).is_err());
    assert!(!path.exists());
    store.save(AgentRecord::new(json!({"id":"abc12345","hostname":"foreign-node.invalid","task":{"name":"original"}})).unwrap()).unwrap();
    let before = fs::read(&path).unwrap();
    assert!(properties::update(&store, "abc12345", &change).is_err());
    assert_eq!(fs::read(&path).unwrap(), before);
    fs::write(&path, "{broken").unwrap();
    assert!(properties::update(&store, "abc12345", &change).is_err());
    assert_eq!(fs::read_to_string(&path).unwrap(), "{broken");
}
