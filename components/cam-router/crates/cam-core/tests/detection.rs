use cam_core::{
    adapter::{Adapter, ConfirmRule},
    detection,
};
use serde_json::{json, Value};
use std::{
    io::Write,
    path::PathBuf,
    process::{Command, Stdio},
};
fn hit(rule: Option<&ConfirmRule>) -> Value {
    rule.map(|r| json!([r.response, r.enter]))
        .unwrap_or(Value::Null)
}

#[test]
fn claude_regular_screen_prompt_is_ready_with_hidden_cursor_but_boot_choices_are_not() {
    let absent = std::env::temp_dir().join(format!("cam-no-config-{}", uuid::Uuid::new_v4()));
    let adapter = Adapter::load("claude", &absent, false).unwrap().unwrap();
    let boot = Adapter::load("claude", &absent, true).unwrap();
    let ready = "● CAMC_NATIVE_CLAUDE_FIRST_OK\n────\n❯\u{a0}\n────\n bypass permissions on";
    assert!(detection::ready_for_boot(
        ready,
        boot.as_ref(),
        &adapter,
        Some(20.0),
        Some(0)
    ));
    for choice in [
        "No, exit",
        "Yes, I trust this folder",
        "Yes, I accept",
        "1. Yes, allow",
    ] {
        let menu = format!("❯ {choice}\nEnter to confirm · Esc to cancel");
        for flag in [Some(0), Some(1), None] {
            assert!(
                !detection::ready_for_boot(&menu, boot.as_ref(), &adapter, Some(20.0), flag),
                "{menu}"
            );
        }
    }
}

#[test]
fn readiness_and_confirmation_match_python_across_tools_menus_cursor_and_stability() {
    let mut cases = Vec::new();
    let mut actual = Vec::new();
    let absent = std::env::temp_dir().join(format!("cam-no-config-{}", uuid::Uuid::new_v4()));
    for tool in ["claude", "codex", "cursor", "pi"] {
        let adapter = Adapter::load(tool, &absent, false).unwrap().unwrap();
        let boot = Adapter::load(tool, &absent, true).unwrap();
        for output in [
            "",
            "❯",
            "› hello",
            "→ ",
            "old prompt\nWorking (1s)\nmore output",
            "─".repeat(20).as_str(),
            "Working\n─────────────────",
            "❯ 1. Yes, allow Codex to work in this folder\n2. No",
            "› 1. Yes, proceed\n3. No, and tell Codex what to do differently",
            "│ Do you trust the contents of this directory? │\n❯ 1. Yes, continue",
            "old\n❯\none\ntwo\nthree\nfour\nfive",
            "\x1b[32m❯\x1b[0m",
        ] {
            for cursor in [None, Some(0), Some(1)] {
                for age in [None, Some(0.0), Some(10.0), Some(60.0)] {
                    cases.push(json!({"config":adapter.data,"boot":boot.as_ref().map(|b| &b.data),"output":output,"cursor":cursor,"age":age}));
                    actual.push(json!({"ready":detection::ready(output,&adapter,age,cursor),"boot":detection::ready_for_boot(output,boot.as_ref(),&adapter,age,cursor),"confirm":hit(detection::confirm(output,&adapter,false,cursor)),"initializing":hit(boot.as_ref().and_then(|b| detection::confirm(output,b,true,cursor)).or_else(|| detection::confirm(output,&adapter,true,cursor)))}));
                }
            }
        }
    }
    let script="import json,sys\nsys.path.insert(0,sys.argv[1])\nfrom camc_pkg.adapters import AdapterConfig\nfrom camc_pkg.detection import is_ready_for_input,is_ready_for_boot,should_auto_confirm,should_confirm_initializing\ndef brief(hit): return None if hit is None else list(hit[:2])\nresult=[]\nfor x in json.load(sys.stdin):\n c=AdapterConfig(x['config']); b=AdapterConfig(x['boot']) if x['boot'] else None; out=x['output']; flag=x['cursor']; age=x['age']\n initial,_=should_confirm_initializing(out,b,c)\n result.append(dict(ready=is_ready_for_input(out,c,stable_for=age,cursor_flag=flag),boot=is_ready_for_boot(out,b,c,stable_for=age,cursor_flag=flag),confirm=brief(should_auto_confirm(out,c,cursor_flag=flag)),initializing=brief(initial)))\nprint(json.dumps(result))";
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
    for (index, (actual, expected)) in actual.iter().zip(expected).enumerate() {
        assert_eq!(*actual, expected, "case {index}: {}", cases[index]);
    }
    assert_eq!(cases.len(), 576);
}
