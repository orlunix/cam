use cam_core::{archive::transcript, legacy_json};
use serde_json::{json, Value};
use std::{
    io::Write,
    path::PathBuf,
    process::{Command, Stdio},
};
fn reference(cases: &[Vec<u8>]) -> Vec<Value> {
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src/camc_pkg/cli.py");
    let script = r#"
import ast,contextlib,io,json,os,sys,types
from pathlib import Path
tree=ast.parse(Path(sys.argv[1]).read_text());names={'_jsonl_summary','cmd_archive_show','_trunc'}
nodes=[node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name in names]
scope={'sys':sys,'os':os};exec(compile(ast.Module(body=nodes,type_ignores=[]),sys.argv[1],'exec'),scope)
out=[]
for hexdata in json.load(sys.stdin):
 data=bytes.fromhex(hexdata)
 try:
  summary=scope['_jsonl_summary'](data);manifest={'agent_name':'Fixture 你好','agent_id':'12345678'}
  scope['_resolve_archive']=lambda ref:'fixture.tar.gz'
  scope['_load_archive_meta']=lambda path:(manifest,summary)
  scope['_read_archive_member']=lambda path,name:data
  row={'summary':summary}
  for raw in (False,True):
   output=io.StringIO()
   with contextlib.redirect_stdout(output):scope['cmd_archive_show'](types.SimpleNamespace(ref='fixture',json=raw))
   row['raw' if raw else 'human']=output.getvalue()
  out.append(row)
 except Exception as error:out.append({'error':type(error).__name__})
print(json.dumps(out))
"#;
    let inputs = cases
        .iter()
        .map(|bytes| bytes.iter().map(|b| format!("{b:02x}")).collect::<String>())
        .collect::<Vec<_>>();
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
        .write_all(&serde_json::to_vec(&inputs).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).unwrap()
}
fn append(bytes: &mut Vec<u8>, value: Value) {
    bytes.extend(serde_json::to_vec(&value).unwrap());
    bytes.push(b'\n');
}
fn user(content: Value) -> Value {
    json!({"type":"user","timestamp":"2026-10-30T10:00:00Z","message":{"role":"user","content":content}})
}
fn assistant(content: Value) -> Value {
    json!({"type":"assistant","timestamp":"2026-10-30T10:00:10Z","message":{"role":"assistant","content":content}})
}
#[test]
fn summaries_and_full_conversation_match_source_across_tools_results_and_unicode() {
    let mut cases = vec![Vec::new(), b"invalid\n\n".to_vec()];
    for count in [1, 2, 12, 25] {
        let mut bytes = Vec::new();
        append(
            &mut bytes,
            assistant(json!([{"type":"text","text":"before first user is ignored"}])),
        );
        append(&mut bytes, user(json!([])));
        append(&mut bytes, user(json!("  <local-command-stdout>ignored")));
        append(
            &mut bytes,
            json!({"type":"user","isMeta":true,"message":{"role":"user","content":"meta"}}),
        );
        for turn in 0..count {
            append(
                &mut bytes,
                user(if turn % 2 == 0 {
                    json!(format!("Prompt {turn} {}", "多行🦀".repeat(150)))
                } else {
                    json!([{"type":"image","data":"fixture"},{"type":"text","text":format!("List prompt {turn}")}])
                }),
            );
            let mut blocks = vec![
                json!({"type":"text","text":format!("First reply {turn}: {}", "内容".repeat(180))}),
            ];
            for (index, (name, input)) in [
                ("Bash", json!({"command":" echo fixture\nsecond line"})),
                ("Read", json!({"file_path":"README mentions error"})),
                ("Edit", json!({"path":"/work/file.rs"})),
                ("Write", json!({"file_path":"/work/file.rs"})),
                ("Glob", json!({"pattern":"**/*.rs"})),
                ("Grep", json!({"pattern":"hello","path":"/work"})),
                ("WebFetch", json!({"url":"https://fixture.invalid"})),
                ("WebSearch", json!({"query":"fixture query"})),
                ("Task", json!({"description":"fixture worker"})),
                ("TodoWrite", json!({"todos":[{},{}]})),
            ]
            .into_iter()
            .enumerate()
            {
                blocks.push(json!({"type":"tool_use","id":format!("{turn}-{index}"),"name":name,"input":input}));
            }
            blocks.push(json!({"type":"text","text":"Final narrative\n\nLast paragraph 🦀"}));
            append(&mut bytes, assistant(json!(blocks)));
            bytes.extend_from_slice(b"{\"type\":\"assistant\",\"message\":{\"content\":[{\"type\":\"tool_use\",\"name\":\"Unknown\",\"input\":{\"z-first\":\"first string\",\"a-second\":\"wrong string\"}}]}}\n");
            append(
                &mut bytes,
                user(json!([
                    {"type":"tool_result","tool_use_id":format!("{turn}-1"),"is_error":false,"content":"Read output contains ERROR but succeeded"},
                    {"type":"tool_result","toolUseId":format!("{turn}-2"),"is_error":true,"content":[{"type":"image"},{"type":"text","text":"  failure line\nmore details"}]}
                ])),
            );
            bytes.extend_from_slice(b"\nnot-json\n");
        }
        cases.push(bytes.clone());
        cases.push(
            bytes
                .iter()
                .flat_map(|byte| {
                    if *byte == b'\n' {
                        vec![b'\r', b'\n']
                    } else {
                        vec![*byte]
                    }
                })
                .collect(),
        );
    }
    let expected = reference(&cases);
    let manifest = cam_json::unix_json!({"agent_name":"Fixture 你好","agent_id":"12345678"});
    for (index, (bytes, expected)) in cases.iter().zip(expected).enumerate() {
        assert!(
            expected.get("error").is_none(),
            "source case {index}: {expected}"
        );
        let summary = transcript::summarize(bytes);
        assert_eq!(summary, expected["summary"], "summary case {index}");
        assert_eq!(
            transcript::conversation(bytes, &manifest, &summary, false)
                .as_str()
                .unwrap(),
            expected["human"].as_str().unwrap(),
            "human case {index}"
        );
        assert_eq!(
            transcript::conversation(bytes, &manifest, &summary, true)
                .as_str()
                .unwrap(),
            expected["raw"].as_str().unwrap(),
            "raw case {index}"
        );
    }
}

#[test]
fn malformed_records_and_empty_bash_commands_do_not_destroy_the_summary() {
    let mut bytes = Vec::new();
    append(&mut bytes, user(json!("fixture")));
    append(
        &mut bytes,
        assistant(json!([{"type":"tool_use","name":"Bash","input":{"command":""}}])),
    );
    let legacy = reference(&[bytes.clone()]);
    assert_eq!(legacy[0]["error"], "IndexError");
    bytes.extend_from_slice(b"[]\nnull\n\xff\n");
    let summary = transcript::summarize(&bytes);
    assert_eq!(summary["totals"]["prompts"], 1);
    assert_eq!(summary["tool_calls"][0]["target"], "");
    assert_eq!(summary["line_count"], 5);
}

#[test]
fn sorted_pretty_agent_snapshots_retain_python_escaping_and_numbers() {
    let value = json!({"unicode":"你好 🦀\n","numbers":[-0.0,1e-7,123456789012345678901234567890u128],"nested":{"empty":[],"bool":true}});
    let script =
        "import json,sys;print(json.dumps(json.load(sys.stdin),indent=2,sort_keys=True),end='')";
    let mut child =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .args(["-B", "-c", script])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(&value).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(output.status.success());
    assert_eq!(legacy_json::pretty_sorted(&value).as_bytes(), output.stdout);
}
