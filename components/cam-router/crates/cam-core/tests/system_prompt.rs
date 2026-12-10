use cam_core::{process, system_prompt};
use fs2::FileExt;
use serde_json::{json, Value};
use std::{
    fs,
    io::Write,
    os::unix::fs::{symlink, MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::Duration,
};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("cam-system-prompt-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn reference(cases: &Value) -> Value {
    let script = r#"
import json,runpy,sys,tempfile
from pathlib import Path
module=runpy.run_path(sys.argv[1]);out=[]
with tempfile.TemporaryDirectory() as root:
 for i,case in enumerate(json.load(sys.stdin)):
  path=Path(root)/str(i);path.write_text(case['existing'])
  module['write_block'](str(path),case['id'],case['prompt'])
  row={'first':path.read_text(),'has':module['has_block'](str(path),case['id'])}
  module['write_block'](str(path),case['id'],'replacement\n内容')
  row['replacement']=path.read_text()
  row['stripped']=module['strip_block'](str(path),case['id']);row['final']=path.read_text()
  out.append(row)
print(json.dumps(out))
"#;
    let source =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src/camc_pkg/system_prompt.py");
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
        .write_all(&serde_json::to_vec(cases).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).unwrap()
}

#[tokio::test]
async fn block_edit_replace_strip_and_newlines_match_the_python_reference() {
    let fixture = Fixture::new();
    let mut cases = Vec::new();
    for existing in ["", "project", "project\n", "project\n\n", "project\r\nold\rcontent\r\n",
        "<!-- camc:other begin -->\nother persona\n<!-- camc:other end -->\n\nproject\n",
        "prefix\n<!-- camc:alpha begin -->\nold\n<!-- camc:alpha end -->\nsuffix\n",
        "<!-- camc:alpha begin -->\nincomplete",
        "<!-- camc:alpha begin -->\nold\n<!-- camc:alpha end -->\n<!-- camc:alpha begin -->\nsecond\n<!-- camc:alpha end -->\n"] {
        for prompt in ["persona", "多行\n\n内容 🦀\n", "\nleading\ntrailing\n\n", "a $HOME ${1} $$", "x\t\u{1c}"] {
            cases.push(json!({"id":"alpha","existing":existing,"prompt":prompt}));
        }
    }
    let expected = reference(&json!(cases));
    let mut actual = Vec::new();
    for (index, case) in cases.iter().enumerate() {
        let path = fixture.0.join(index.to_string());
        fs::write(&path, case["existing"].as_str().unwrap()).unwrap();
        let id = case["id"].as_str().unwrap();
        system_prompt::write(&path, id, case["prompt"].as_str().unwrap())
            .await
            .unwrap();
        let first = fs::read_to_string(&path).unwrap();
        let has = system_prompt::has(&path, id);
        system_prompt::write(&path, id, "replacement\n内容")
            .await
            .unwrap();
        let replacement = fs::read_to_string(&path).unwrap();
        let stripped = system_prompt::strip(&path, id).await.unwrap();
        actual.push(json!({"first":first,"has":has,"replacement":replacement,"stripped":stripped,"final":fs::read_to_string(&path).unwrap()}));
    }
    assert_eq!(json!(actual), expected);
}

#[tokio::test]
async fn symlinks_hardlinks_permissions_and_literal_prompt_text_are_preserved() {
    let fixture = Fixture::new();
    let original = fixture.0.join("shared.md");
    fs::write(&original, "project\n").unwrap();
    fs::set_permissions(&original, fs::Permissions::from_mode(0o640)).unwrap();
    let link = fixture.0.join("CLAUDE.md");
    symlink("shared.md", &link).unwrap();
    let hard = fixture.0.join("AGENTS.md");
    fs::hard_link(&original, &hard).unwrap();
    let before = fs::metadata(&original).unwrap();
    system_prompt::write(&link, "agent.*", r"literal \1 \n $1 ${1}")
        .await
        .unwrap();
    system_prompt::write(&hard, "agent.*", r"replacement \1 \n $1 ${1}")
        .await
        .unwrap();
    let after = fs::metadata(&original).unwrap();
    assert_eq!(before.ino(), after.ino());
    assert_eq!(before.mode(), after.mode());
    assert_eq!(before.uid(), after.uid());
    assert!(fs::symlink_metadata(&link)
        .unwrap()
        .file_type()
        .is_symlink());
    assert!(fs::read_to_string(&original)
        .unwrap()
        .contains(r"replacement \1 \n $1 ${1}"));
    assert!(system_prompt::strip(&link, "agent.*").await.unwrap());
    assert_eq!(fs::read_to_string(&hard).unwrap(), "project\n");
    let dangling = fixture.0.join("new-link");
    symlink("new-target", &dangling).unwrap();
    assert!(!system_prompt::strip(&dangling, "agent").await.unwrap());
    system_prompt::write(&dangling, "agent", "persona")
        .await
        .unwrap();
    assert!(system_prompt::has(&fixture.0.join("new-target"), "agent"));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn concurrent_agent_blocks_and_cancellation_do_not_lose_existing_content() {
    let fixture = Fixture::new();
    let path = fixture.0.join("AGENTS.md");
    fs::write(&path, "project\n").unwrap();
    let mut tasks = Vec::new();
    for index in 0..12 {
        let path = path.clone();
        tasks.push(tokio::spawn(async move {
            system_prompt::write(
                &path,
                &format!("agent-{index}"),
                &format!("persona {index}"),
            )
            .await
            .unwrap();
        }));
    }
    for task in tasks {
        task.await.unwrap();
    }
    for index in 0..12 {
        assert!(system_prompt::has(&path, &format!("agent-{index}")));
    }
    let before = fs::read(&path).unwrap();
    let held = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(fixture.0.join(".AGENTS.md.camc.lock"))
        .unwrap();
    held.lock_exclusive().unwrap();
    let (sender, receiver) = tokio::sync::watch::channel(false);
    let target = path.clone();
    let task = tokio::spawn(process::with_cancellation(receiver, async move {
        system_prompt::write(&target, "cancelled", "never").await
    }));
    tokio::time::sleep(Duration::from_millis(40)).await;
    sender.send(true).unwrap();
    assert!(tokio::time::timeout(Duration::from_secs(1), task)
        .await
        .unwrap()
        .unwrap()
        .is_err());
    assert_eq!(fs::read(&path).unwrap(), before);
    drop(held);
    for index in 0..12 {
        system_prompt::strip(&path, &format!("agent-{index}"))
            .await
            .unwrap();
    }
    assert_eq!(fs::read_to_string(&path).unwrap(), "project\n");
}

#[tokio::test]
async fn input_precedence_empty_files_and_unsafe_targets_fail_without_truncation() {
    let fixture = Fixture::new();
    let home = fixture.0.join("home");
    fs::create_dir(&home).unwrap();
    fs::write(home.join("persona"), "file\r\n内容\r\n \t\u{1c}").unwrap();
    assert_eq!(
        system_prompt::load(
            Some("inline"),
            Some(Path::new("~/persona")),
            &fixture.0,
            &home
        )
        .unwrap(),
        "file\n内容"
    );
    fs::write(fixture.0.join("empty"), "").unwrap();
    assert_eq!(
        system_prompt::load(Some("inline"), Some(Path::new("empty")), &fixture.0, &home).unwrap(),
        ""
    );
    assert_eq!(
        system_prompt::load(Some("inline\u{1f}"), None, &fixture.0, &home).unwrap(),
        "inline"
    );
    assert!(system_prompt::load(None, Some(Path::new("missing")), &fixture.0, &home).is_err());
    for tool in ["claude", "codex", "cursor", "pi"] {
        assert!(system_prompt::target(tool, &fixture.0).is_some());
    }
    assert!(system_prompt::target("custom", &fixture.0).is_none());
    let path = fixture.0.join("invalid");
    fs::write(&path, [255, 254, 1]).unwrap();
    assert!(system_prompt::write(&path, "agent", "persona")
        .await
        .is_err());
    assert_eq!(fs::read(&path).unwrap(), [255, 254, 1]);
    let sentinel = fixture.0.join("sentinel");
    fs::write(&sentinel, "do not touch").unwrap();
    let target = fixture.0.join("instructions");
    fs::write(&target, "project").unwrap();
    symlink(&sentinel, fixture.0.join(".instructions.camc.lock")).unwrap();
    assert!(system_prompt::write(&target, "agent", "persona")
        .await
        .is_err());
    assert_eq!(fs::read_to_string(&sentinel).unwrap(), "do not touch");
    assert_eq!(fs::read_to_string(&target).unwrap(), "project");
}

#[test]
fn unix_source_names_home_expansion_and_file_precedence_keep_original_bytes() {
    use std::{ffi::OsString, os::unix::ffi::OsStringExt};
    let fixture = Fixture::new();
    let home = fixture.0.join(OsString::from_vec(b"home-\xff".to_vec()));
    let caller = fixture.0.join(OsString::from_vec(b"caller-\xfe".to_vec()));
    fs::create_dir_all(&home).unwrap();
    fs::create_dir_all(&caller).unwrap();
    let name = OsString::from_vec(b"persona-\xfd".to_vec());
    fs::write(home.join(&name), b"HOME\r\nCONTENT\r \t").unwrap();
    fs::write(caller.join(&name), b"CALLER\r\nCONTENT\r \t").unwrap();
    let tilde = PathBuf::from(OsString::from_vec(b"~/persona-\xfd".to_vec()));
    assert_eq!(
        system_prompt::resolve_file(&tilde, &caller, &home),
        home.join(&name)
    );
    assert_eq!(
        system_prompt::load(Some("ignored"), Some(&tilde), &caller, &home).unwrap(),
        "HOME\nCONTENT"
    );
    assert_eq!(
        system_prompt::load(Some("ignored"), Some(Path::new(&name)), &caller, &home).unwrap(),
        "CALLER\nCONTENT"
    );
    fs::write(caller.join("@cwd"), b"LITERAL").unwrap();
    assert_eq!(
        system_prompt::load(None, Some(Path::new("@cwd")), &caller, &home).unwrap(),
        "LITERAL"
    );
    fs::write(caller.join(&name), b"").unwrap();
    assert_eq!(
        system_prompt::load(
            Some("must stay ignored"),
            Some(Path::new(&name)),
            &caller,
            &home
        )
        .unwrap(),
        ""
    );
}

#[test]
fn numeric_named_user_expansion_matches_python_and_does_not_select_a_uid() {
    use std::{ffi::OsString, os::unix::ffi::OsStringExt};
    let fixture = Fixture::new();
    let python = std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into());
    for name in ["~0", "~4294967294/path"] {
        let output = Command::new(&python)
            .args(["-S", "-B", "-c", "import os,sys;sys.stdout.buffer.write(os.fsencode(os.path.abspath(os.path.expanduser(sys.argv[1]))))", name])
            .current_dir(&fixture.0).output().unwrap();
        assert!(output.status.success());
        let expected = PathBuf::from(OsString::from_vec(output.stdout));
        assert_eq!(
            system_prompt::resolve_file(Path::new(name), &fixture.0, &fixture.0),
            expected
        );
    }
}
