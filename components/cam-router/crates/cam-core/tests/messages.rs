use cam_core::{
    adapter::Pattern,
    messages::{ledger::Ledger, wait::Stability},
    paths::CamPaths,
};
use serde_json::{json, Value};
use std::{
    fs,
    io::Write,
    os::unix::fs::PermissionsExt,
    path::PathBuf,
    process::{Command, Stdio},
};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("cam-message-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(path.join(".cam")).unwrap();
        Self(path)
    }
    fn paths(&self) -> CamPaths {
        CamPaths::from_home(&self.0)
    }
    fn ledger(&self) -> Ledger {
        Ledger::new(&self.paths())
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn reference(fixture: &Fixture, script: &str, input: &Value) -> Value {
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    let mut process=Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_|"python3".into()))
        .args(["-B","-c",&format!("import json,sys\nsys.path.insert(0,sys.argv[1])\nfrom camc_pkg import cli\ndata=json.load(sys.stdin)\n{script}")])
        .arg(source).env("HOME",&fixture.0).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn().unwrap();
    process
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(input).unwrap())
        .unwrap();
    let output = process.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).unwrap()
}

#[test]
fn legacy_and_mailbox_records_match_python_and_keep_read_receipts_scoped() {
    let fixture = Fixture::new();
    let ledger = fixture.ledger();
    ledger.append([
        json!({"msg_id":"thread","status":"sent","to":"Beta","ts":"2026-01-01"}),
        json!({"msg_id":"thread","record":"turn","seq":2,"text":"answer","ts":"2026-01-03"}),
        json!({"msg_id":"thread","record":"turn","seq":1,"text":"question","ts":"2026-01-02"}),
        json!({"msg_id":"thread","record":"delivery","seq":1,"mailbox_id":"agent:a","ts":"2026-01-02"}),
        json!({"msg_id":"thread","record":"delivery","seq":2,"mailbox_id":"agent:b","ts":"2026-01-03"}),
        json!({"msg_id":"thread","record":"delivery","seq":1,"mailbox_id":"session:a","ts":"2026-01-02"}),
        json!({"msg_id":"thread","record":"read","seq":1,"mailbox_id":"agent:a","ts":"2026-01-04"}),
        json!({"msg_id":"thread","status":"replied","reply":"first answer","ts":"2026-01-03"}),
        json!({"msg_id":"thread","status":"replied","reply":"later answer","ts":"2026-01-04"}),
    ]).unwrap();
    // A broken row must not hide later valid rows.
    let mut file = fs::OpenOptions::new()
        .append(true)
        .open(&ledger.path)
        .unwrap();
    file.write_all(b"{broken interrupted row\n").unwrap();
    ledger
        .append([json!({"msg_id":"other","status":"sent","ts":"2026-01-05"})])
        .unwrap();
    let candidates = vec!["agent:a".into(), "session:a".into(), "agent:b".into()];
    let expected = reference(
        &fixture,
        r#"
result={'turns':cli._msg_thread_turns('thread'),'seq':cli._msg_thread_seq('thread')+1,'reply':cli._msg_find_replied('thread'),'records':list(cli._msg_ledger_iter())}
for include in (False,True): result[str(include)]=cli._msg_inbox(data,include_read=include)
print(json.dumps(result))
"#,
        &json!(candidates),
    );
    assert_eq!(json!(ledger.turns("thread")), expected["turns"]);
    assert_eq!(json!(ledger.next_seq("thread")), expected["seq"]);
    assert_eq!(json!(ledger.replied("thread")), expected["reply"]);
    assert_eq!(json!(ledger.records(None)), expected["records"]);
    for (all, key) in [(false, "False"), (true, "True")] {
        let items = ledger
            .inbox(&candidates, all)
            .into_iter()
            .map(|i| json!([i.delivery, i.turn, i.read]))
            .collect::<Vec<_>>();
        assert_eq!(json!(items), expected[key]);
    }
    assert_eq!(ledger.inbox(&["agent:a".into()], false).len(), 0);
    assert_eq!(ledger.inbox(&["session:a".into()], false).len(), 1);
}

#[test]
fn concurrent_appends_are_complete_private_and_preserve_opaque_json() {
    let fixture = Fixture::new();
    let ledger = fixture.ledger();
    let workers=(0..6).map(|worker| {let ledger=ledger.clone();std::thread::spawn(move || {
        for seq in 0..15 {ledger.append([json!({"msg_id":format!("{worker}-{seq}"),"text":"你好 🦀","opaque":{"keep":[true,null,3]}})]).unwrap();}
    })}).collect::<Vec<_>>();
    for worker in workers {
        worker.join().unwrap();
    }
    assert_eq!(ledger.records(None).len(), 90);
    assert_eq!(
        fs::metadata(&ledger.path).unwrap().permissions().mode() & 0o777,
        0o600
    );
    for row in ledger.records(None) {
        assert_eq!(row["opaque"]["keep"], json!([true, null, 3]));
    }
}

#[test]
fn null_reply_is_not_a_success_and_first_replied_record_wins() {
    let fixture = Fixture::new();
    let ledger = fixture.ledger();
    ledger
        .append([
            json!({"msg_id":"null","status":"replied","reply":null}),
            json!({"msg_id":"null","status":"replied","reply":"later"}),
            json!({"msg_id":"empty","status":"replied"}),
        ])
        .unwrap();
    assert_eq!(ledger.replied("null"), None);
    assert_eq!(ledger.replied("empty"), Some(String::new()));
}

#[test]
fn short_message_ids_match_python_and_preserve_legacy_references() {
    use cam_core::messages::ledger::MessageIds;
    let fixture = Fixture::new();
    let first = "a1b2c3d4111122223333444455556666";
    let second = "a1b2c3d4222233334444555566667777";
    let third = "a1b2c3d4111133334444555566667777";
    let cases = json!([
        [first, [first]], [first, [first, second]], [first, [first, third]],
        [first, [first, "a1b2c3d4"]], ["a1b2c3d4", [first, "a1b2c3d4"]],
        ["request-1", ["request-1"]], ["f".repeat(64), ["f".repeat(64)]]
    ]);
    let expected = reference(&fixture, r#"
from camc_pkg.server_client import cam_short_message_id,cam_resolve_message_id,cam_message_references
print(json.dumps([[cam_short_message_id(mid,set(ids)),cam_resolve_message_id(cam_short_message_id(mid,set(ids)),set(ids)),cam_message_references(mid,set(ids))] for mid,ids in data]))
"#, &cases);
    let actual = cases.as_array().unwrap().iter().map(|case| {
        let ids = MessageIds::new(case[1].as_array().unwrap().iter()
            .map(|v| v.as_str().unwrap().to_owned()));
        let id = case[0].as_str().unwrap();
        let short = ids.short(id);
        json!([short, ids.resolve(&short).unwrap(), ids.references(id)])
    }).collect::<Vec<_>>();
    assert_eq!(json!(actual), expected);
    let ids = MessageIds::new([first.to_owned(), second.to_owned()]);
    assert!(ids.resolve("a1b2c3d4").unwrap_err().to_string().contains("ambiguous message ID"));
    assert_eq!(ids.resolve("unknown").unwrap(), "unknown");
    assert_eq!(ids.result(&format!("MSG_ID={first}\nTHREAD_ID={second}\n")),
               "MSG_ID=a1b2c3d41111\nTHREAD_ID=a1b2c3d42222\n");
}

#[test]
fn saved_contexts_across_nodes_disambiguate_short_ids() {
    let fixture = Fixture::new();
    let first = "a1b2c3d4111122223333444455556666";
    let second = "a1b2c3d4222233334444555566667777";
    let root = fixture.paths().cam_dir.join("server/messages");
    for (node, id) in [("node-a", first), ("node-b", second)] {
        fs::create_dir_all(root.join(node)).unwrap();
        fs::write(root.join(node).join(format!("{id}.json")), b"{}").unwrap();
    }
    let ids = fixture.ledger().ids().unwrap();
    assert_eq!(ids.short(first), &first[..12]);
    assert_eq!(ids.resolve(&first[..12]).unwrap(), first);
    assert!(ids.resolve(&first[..8]).is_err());
}

#[test]
fn transport_ids_participate_in_collision_checks_without_changing_thread_ids() {
    let fixture = Fixture::new();
    let thread = "a1b2c3d4111122223333444455556666";
    let transport = "a1b2c3d4222233334444555566667777";
    fixture.ledger().append([json!({"msg_id":thread,"message_id":transport})]).unwrap();
    let ids = fixture.ledger().ids().unwrap();
    assert_eq!(ids.short(thread), &thread[..12]);
    assert_eq!(ids.short(transport), &transport[..12]);
    assert_eq!(ids.resolve(&transport[..12]).unwrap(), transport);
}

#[test]
fn waiting_accepts_short_or_historical_markers_and_rejects_collisions() {
    use cam_core::messages::ledger::MessageIds;
    let first = "a1b2c3d4111122223333444455556666";
    let second = "a1b2c3d4222233334444555566667777";
    for (marker, known, accepted) in [
        (first, vec![first], true),
        (&first[..8], vec![first], true),
        (&first[..12], vec![first, second], true),
        (&first[..8], vec![first, second], false),
        (&second[..12], vec![first, second], false),
    ] {
        let ids = MessageIds::new(known.into_iter().map(str::to_owned));
        let mut model = Stability::with_ids(first, &ids);
        let screen = format!("[camc msg#{marker}]: question\nanswer\n");
        let mut result = None;
        for _ in 0..6 {
            result = model.observe(&screen, None, None);
        }
        assert_eq!(result.as_deref(), if accepted {Some("answer")} else {None});
        assert_eq!(model.saw_marker, accepted);
    }
}

#[test]
fn reply_stability_and_scrollback_match_python_without_wall_clock_sleeps() {
    let fixture = Fixture::new();
    let answer =
        "[camc msg#abc]: question\nanswer\n> quote\nF = m · a\n  model · ~/work\n❯ placeholder\n";
    let cases = json!([
        {"steps":vec![json!([answer,answer]);6]},
        {"steps":vec![json!(["unrelated text","unrelated text"]);7]},
        {"steps":vec![json!(["[camc msg#abc]: question\npartial\nThinking…",null]);7]},
        {"steps":vec![json!(["[camc msg#abc]: question\npartial\nCUSTOM_BUSY",null]);7],"busy":"CUSTOM_BUSY"},
        {"steps":[["[camc msg#abc]: question\nfirst",null],["[camc msg#abc]: question\nsecond",null],["[camc msg#abc]: question\nsecond",null],["[camc msg#abc]: question\nsecond",null],["[camc msg#abc]: question\nsecond",null],["[camc msg#abc]: question\nsecond",null]]},
        {"steps":vec![json!(["last visible lines",answer]);6]},
        {"steps":[[answer,null],["marker lost","marker lost"],["marker lost",null],["marker lost",null],["marker lost",null],["marker lost",null]]},
        {"steps":[[answer,null],["",null],["",null],["",null],["",null],["",null]]}
    ]);
    let expected = reference(
        &fixture,
        r#"
import re
answers=[]
for case in data:
    clock=[0]
    cli.time.time=lambda: clock[0]
    cli.time.sleep=lambda delay: clock.__setitem__(0,clock[0]+1)
    def capture(session,lines):
        row=case['steps'][min(clock[0],len(case['steps'])-1)]
        return (row[1] if row[1] is not None else row[0]) if lines==0 else row[0]
    cli.capture_tmux=capture
    result=cli._msg_wait_loop('private','abc',len(case['steps']),tool_busy=re.compile(case['busy']) if case.get('busy') else None)
    answers.append(result)
print(json.dumps(answers))
"#,
        &cases,
    );
    let mut actual = Vec::new();
    for case in cases.as_array().unwrap() {
        let mut model = Stability::new("abc");
        let mut result = None;
        let busy = case["busy"].as_str().map(|p| Pattern::new(p, &[]).unwrap());
        for step in case["steps"].as_array().unwrap() {
            let normal = step[0].as_str().unwrap();
            let full = step[1].as_str().unwrap_or(normal);
            let screen = if model.full { full } else { normal };
            let captured = model.needs_full(screen).then_some(full);
            if let Some(text) = model.observe(screen, captured, busy.as_ref()) {
                result = Some(text);
                break;
            }
        }
        let status = if result.is_some() {
            "replied"
        } else if model.saw_marker {
            "reply_not_stable"
        } else {
            "no_marker"
        };
        actual.push(json!([result, status]));
    }
    assert_eq!(json!(actual), expected);
    assert_eq!(expected[0][0], "answer\n> quote\nF = m · a");
}
