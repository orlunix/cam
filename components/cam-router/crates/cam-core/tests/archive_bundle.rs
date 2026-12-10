use cam_core::{
    archive::{self, Options},
    events::EventStore,
    paths::CamPaths,
    record::AgentRecord,
    sessions,
    store::AgentStore,
};
use chrono::{TimeZone, Utc};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs,
    os::unix::fs::{symlink, PermissionsExt},
    path::PathBuf,
};
const SID: &str = "019f6919-3328-7d53-bc32-71523711d9ae";
#[test]
fn archive_references_match_character_units_and_sort_raw_bytes_like_python() {
    use std::ffi::{OsStr, OsString};
    use std::os::unix::ffi::{OsStrExt, OsStringExt};
    let fixture = Fixture::new();
    let unicode = fixture.root.join("é.tar.gz");
    fs::write(&unicode, b"").unwrap();
    for reference in [b"\xc3".as_slice(), b"\xa9"] {
        assert!(
            archive::resolve_os(&fixture.root, OsStr::from_bytes(reference))
                .unwrap()
                .is_none()
        );
    }
    assert_eq!(archive::resolve(&fixture.root, "é").unwrap(), Some(unicode));
    let raw = fixture
        .root
        .join(OsString::from_vec(b"byte-\xff.tar.gz".to_vec()));
    let astral = fixture.root.join("byte-🦀.tar.gz");
    fs::write(&raw, b"").unwrap();
    fs::write(&astral, b"").unwrap();
    let files = archive::files(&fixture.root).unwrap();
    assert!(
        files.iter().position(|p| p == &raw).unwrap()
            < files.iter().position(|p| p == &astral).unwrap()
    );
}
struct Fixture {
    root: PathBuf,
    paths: CamPaths,
}
impl Fixture {
    fn new() -> Self {
        let root = std::env::temp_dir().join(format!("cam-archive-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&root).unwrap();
        let mut paths = CamPaths::from_home(root.join("home"));
        paths.socket_dirs = vec![root.join("sockets")];
        Self { root, paths }
    }
    fn save(&self, tool: &str) -> AgentRecord {
        let record=AgentRecord::new(json!({"id":"12345678","launch_id":"fixture","session_id":SID,
            "task":{"name":"Fixture 你好","tool":tool,"extension":{"preserve":123456789012345678901234567890u128}},
            "context_path":self.root.join("work"),"tmux_session":"","status":"dead","state":"stopped"})).unwrap();
        AgentStore::new(self.paths.agents())
            .save(record.clone())
            .unwrap();
        record
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.root);
    }
}
#[tokio::test]
async fn claude_bundle_keeps_history_subagents_events_hashes_and_immutable_snapshots() {
    let fixture = Fixture::new();
    let record = fixture.save("claude");
    let project =
        sessions::project_dirs(&fixture.paths.home, &fixture.root.join("work"))[0].clone();
    fs::create_dir_all(project.join(SID).join("subagents")).unwrap();
    let transcript=b"{\"type\":\"user\",\"message\":{\"role\":\"user\",\"content\":\"fixture\"}}\n{\"type\":\"assistant\",\"message\":{\"content\":[{\"type\":\"text\",\"text\":\"done\"}]}}\n";
    fs::write(project.join(format!("{SID}.jsonl")), transcript).unwrap();
    fs::write(
        project.join(SID).join("subagents/child.jsonl"),
        "child bytes",
    )
    .unwrap();
    fs::create_dir_all(fixture.paths.cam_dir.join("logs")).unwrap();
    fs::write(
        fixture.paths.cam_dir.join("logs/monitor-12345678.log"),
        "monitor bytes",
    )
    .unwrap();
    EventStore::new(fixture.paths.events())
        .append("12345678", "fixture", json!({"text":"你好"}))
        .unwrap();
    EventStore::new(fixture.paths.events())
        .append("other", "excluded", json!({}))
        .unwrap();
    let now = Utc.with_ymd_and_hms(2026, 10, 30, 10, 0, 0).unwrap();
    let first = archive::create_at(&fixture.paths, "12345678", &Options::default(), now)
        .await
        .unwrap();
    let bytes = fs::read(&first.path).unwrap();
    let second = archive::create_at(&fixture.paths, "12345678", &Options::default(), now)
        .await
        .unwrap();
    assert_ne!(first.path, second.path);
    assert_eq!(fs::read(&first.path).unwrap(), bytes);
    assert_eq!(
        first.path.metadata().unwrap().permissions().mode() & 0o777,
        0o600
    );
    let (manifest, summary) = archive::metadata(&first.path).unwrap();
    let manifest = manifest.unwrap();
    let summary = summary.unwrap();
    assert_eq!(manifest["schema"], "camc-archive/1");
    assert_eq!(summary["totals"]["prompts"], 1);
    assert_eq!(summary["last_assistant_text"], "done");
    let saved: Value = serde_json::from_slice(
        &archive::read_member(&first.path, "agent.json")
            .unwrap()
            .unwrap(),
    )
    .unwrap();
    assert_eq!(saved, serde_json::to_value(&record).unwrap());
    assert_eq!(
        archive::read_member(&first.path, "claude/session.jsonl")
            .unwrap()
            .unwrap(),
        transcript
    );
    assert_eq!(
        archive::read_member(&first.path, "claude/session-dir/subagents/child.jsonl")
            .unwrap()
            .unwrap(),
        b"child bytes"
    );
    for member in manifest["files"].as_array().unwrap() {
        let bytes = archive::read_member(&first.path, member["path"].as_str().unwrap())
            .unwrap()
            .unwrap();
        assert_eq!(member["size"], json!(bytes.len()));
        assert_eq!(member["sha256"], format!("{:x}", Sha256::digest(&bytes)));
    }
    let events = archive::read_member(&first.path, "events.jsonl")
        .unwrap()
        .unwrap();
    assert_eq!(
        events
            .split(|byte| *byte == b'\n')
            .filter(|line| !line.is_empty())
            .count(),
        1
    );
    assert_eq!(
        archive::list(&archive::default_directory(&fixture.paths))
            .unwrap()
            .len(),
        2
    );
}
#[tokio::test]
async fn codex_collects_only_a_valid_binding_and_never_guesses_claude_history() {
    let fixture = Fixture::new();
    let mut record = fixture.save("codex");
    let path = fixture.root.join(format!("rollout-fixture-{SID}.jsonl"));
    fs::write(&path,serde_json::to_vec(&json!({"type":"session_meta","payload":{"session_id":SID,"cwd":fixture.root.join("work")}})).unwrap()).unwrap();
    record.merge(json!({"session_path":path}).as_object().unwrap());
    AgentStore::new(fixture.paths.agents())
        .save(record)
        .unwrap();
    let valid = archive::create(&fixture.paths, "12345678", &Options::default())
        .await
        .unwrap();
    assert!(archive::read_member(&valid.path, "codex/session.jsonl")
        .unwrap()
        .is_some());
    let mut record = AgentStore::new(fixture.paths.agents())
        .get("12345678")
        .unwrap()
        .unwrap();
    record.merge(json!({"session_id":"different"}).as_object().unwrap());
    AgentStore::new(fixture.paths.agents())
        .save(record)
        .unwrap();
    let invalid = archive::create(&fixture.paths, "12345678", &Options::default())
        .await
        .unwrap();
    assert!(archive::read_member(&invalid.path, "codex/session.jsonl")
        .unwrap()
        .is_none());
    assert!(invalid
        .warnings
        .iter()
        .any(|warning| warning.contains("invalid")));
}
#[tokio::test]
async fn dangling_output_links_repair_without_following_snapshot_collisions_or_leaving_partials() {
    let fixture = Fixture::new();
    fixture.save("pi");
    let link = fixture.root.join("archives");
    symlink("target/archives", &link).unwrap();
    let result = archive::create(
        &fixture.paths,
        "12345678",
        &Options {
            output: Some(link.clone()),
            session_id: None,
        },
    )
    .await
    .unwrap();
    assert!(result.path.is_file());
    assert!(fs::symlink_metadata(&link)
        .unwrap()
        .file_type()
        .is_symlink());
    assert!(fs::read_dir(&link)
        .unwrap()
        .flatten()
        .all(|entry| !entry.file_name().to_string_lossy().ends_with(".partial")));
    let sentinel = fixture.root.join("sentinel");
    fs::write(&sentinel, "unchanged").unwrap();
    assert!(archive::create(
        &fixture.paths,
        "12345678",
        &Options {
            output: Some(sentinel.clone()),
            session_id: None
        }
    )
    .await
    .is_err());
    assert_eq!(fs::read_to_string(&sentinel).unwrap(), "unchanged");
    let bad = archive::create(
        &fixture.paths,
        "12345678",
        &Options {
            output: None,
            session_id: Some("../escape".into()),
        },
    )
    .await;
    assert!(bad.is_err());
}
#[test]
fn filters_zero_limit_references_and_missing_archives_keep_all_requested_turns() {
    let summary = cam_json::unix_json!({"turns":(0..15).map(|i|json!({"idx":i,"prompt":format!("Prompt {i}"),"tools":if i%2==0{vec!["Edit"]}else{vec!["Read"]}})).collect::<Vec<_>>()});
    assert_eq!(archive::filter_turns(&summary, None, None, 0).len(), 15);
    assert_eq!(archive::filter_turns(&summary, None, None, 10).len(), 10);
    assert_eq!(
        archive::filter_turns(&summary, Some("PROMPT"), Some(" Edit , Bash "), 0).len(),
        8
    );
    let fixture = Fixture::new();
    assert!(archive::resolve(&fixture.root, "missing")
        .unwrap()
        .is_none());
    assert!(archive::list(&fixture.root).unwrap().is_empty());
}
