use cam_core::{paths::CamPaths, process_identity::Process, sessions};
use serde_json::json;
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    path::PathBuf,
    process::{Child, Command, Stdio},
};
const ID: &str = "019f6919-3328-7d53-bc32-71523711d9ae";
struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("cam-sessions-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn reference(cases: &impl serde::Serialize) -> cam_json::UnixValue {
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src/camc_pkg/cli.py");
    let script = r#"
import ast,json,os,re,sys
from pathlib import Path
tree=ast.parse(Path(sys.argv[1]).read_text());names={'_parse_iso_timestamp','_codex_rollout_metadata','_project_dirs_for_workdir'}
nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
scope={'os':os,'re':re,'json':json,'_CODEX_ROLLOUT_RE':re.compile(r'^rollout-.+-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$')}
exec(compile(ast.Module(body=nodes,type_ignores=[]),sys.argv[1],'exec'),scope);out=[]
for row in json.load(sys.stdin):
 if row['kind']=='metadata':out.append(scope['_codex_rollout_metadata'](row['path'],row['cwd'],expected_id=row.get('id'),started_at=row.get('started')))
 elif row['kind']=='projects':out.append(scope['_project_dirs_for_workdir'](row['cwd']))
print(json.dumps(out))
"#;
    let mut child =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .args(["-B", "-c", script])
            .arg(source)
            .env("HOME", "/fixture-home")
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
    cam_json::UnixValue::parse(&output.stdout).unwrap()
}
#[test]
fn raw_workspaces_project_variants_and_codex_home_keep_their_filesystem_bytes() {
    use cam_json::{unix_json as raw_json, UnixText};
    use std::ffi::OsStr;
    use std::os::unix::ffi::OsStrExt;
    let fixture = Fixture::new();
    let work = fixture.0.join(OsStr::from_bytes(b"work_\xff.dot"));
    let home = fixture.0.join(OsStr::from_bytes(b"codex-\xfe"));
    fs::create_dir(&work).unwrap();
    fs::create_dir_all(home.join("sessions")).unwrap();
    let rollout = home
        .join("sessions")
        .join(format!("rollout-fixture-{ID}.jsonl"));
    let meta = raw_json!({"type":"session_meta","payload":{"session_id":ID,
        "cwd":UnixText::from_os(work.as_os_str()),"timestamp":"2026-08-05T10:00:01Z"}});
    fs::write(&rollout, meta.to_string()).unwrap();
    let cases = raw_json!([
        {"kind":"projects","cwd":UnixText::from_os(work.as_os_str())},
        {"kind":"metadata","path":UnixText::from_os(rollout.as_os_str()),
         "cwd":UnixText::from_os(work.as_os_str()),"id":ID,"started":"2026-08-05T10:00:00Z"}
    ]);
    let expected = reference(&cases);
    let projects = sessions::project_dirs(std::path::Path::new("/fixture-home"), &work)
        .iter()
        .map(|p| UnixText::from_os(p.as_os_str()))
        .collect::<Vec<_>>();
    assert_eq!(raw_json!(projects), expected[0]);
    assert_eq!(
        raw_json!(sessions::codex_metadata(
            &rollout,
            &work,
            Some(ID),
            Some("2026-08-05T10:00:00Z")
        )),
        expected[1]
    );
    let script = fixture.0.join("codex");
    fs::write(
        &script,
        "import sys,time\nf=open(sys.argv[1],'rb')\nprint('READY',flush=True)\ntime.sleep(30)\n",
    )
    .unwrap();
    let python = std::env::var_os("CAMC_REFERENCE_PYTHON").unwrap_or_else(|| "python3".into());
    let mut child = Guard(
        Command::new(python)
            .arg(&script)
            .arg(&rollout)
            .env("CODEX_HOME", &home)
            .env("HOME", &fixture.0)
            .stdout(Stdio::piped())
            .spawn()
            .unwrap(),
    );
    let mut ready = String::new();
    BufReader::new(child.0.stdout.take().unwrap())
        .read_line(&mut ready)
        .unwrap();
    assert_eq!(ready.trim(), "READY");
    let process = Process::read(child.0.id()).unwrap();
    let bound = sessions::codex_open_rollout(
        &process,
        &CamPaths::from_home(&fixture.0),
        &work,
        "2026-08-05T10:00:00Z",
    );
    assert_eq!(
        bound,
        Some((ID.into(), fs::canonicalize(&rollout).unwrap()))
    );
}
#[test]
fn project_encoding_and_command_line_session_extraction_keep_legacy_variants() {
    let cases = [
        "/workspace/user/test/",
        "/work",
        "relative/path_with.dots",
        "/工作区/with space",
    ]
    .iter()
    .map(|cwd| json!({"kind":"projects","cwd":cwd}))
    .collect::<Vec<_>>();
    let expected = reference(&json!(cases));
    for (case, expected) in cases.iter().zip(expected.as_array().unwrap()) {
        assert_eq!(
            json!(sessions::project_dirs(
                std::path::Path::new("/fixture-home"),
                std::path::Path::new(case["cwd"].as_str().unwrap())
            )),
            *expected
        );
    }
    for argv in [
        vec!["claude".into(), "--session-id".into(), ID.into()],
        vec!["claude".into(), format!("--resume={ID}")],
    ] {
        assert_eq!(sessions::from_argv(&argv), Some(ID.into()));
    }
    assert!(sessions::from_argv(&[
        "claude".into(),
        "--session-id".into(),
        "bad".into(),
        ID.into()
    ])
    .is_none());
}
#[test]
fn codex_metadata_matches_source_uuid_cwd_timestamp_and_invalid_input_rules() {
    let fixture = Fixture::new();
    let work = fixture.0.join("work");
    fs::create_dir(&work).unwrap();
    let mut cases = Vec::new();
    let mut actual = Vec::new();
    for (index, (created, started)) in [
        ("2026-08-05T10:00:01Z", "2026-08-05T10:00:00Z"),
        ("2026-08-05T03:00:01-07:00", "2026-08-05T10:00:00+0000"),
        (
            "2026-08-05T10:00:00.123456900Z",
            "2026-08-05T10:00:00.123456950Z",
        ),
        ("2026-08-05T09:59:59Z", "2026-08-05T10:00:00Z"),
        ("invalid", "2026-08-05T10:00:00Z"),
    ]
    .into_iter()
    .enumerate()
    {
        for variant in 0..7 {
            let directory = fixture.0.join(format!("{index}-{variant}"));
            fs::create_dir(&directory).unwrap();
            let path = directory.join(if variant == 1 {
                format!("invalid-{ID}.jsonl")
            } else {
                format!("rollout-fixture-{ID}.jsonl")
            });
            let value = json!({"type":if variant==2{"wrong"}else{"session_meta"},"timestamp":created,"payload":{
                "session_id":if variant==3{"00000000-0000-0000-0000-000000000000"}else{ID},
                "cwd":if variant==4{directory.clone()}else{work.clone()},"timestamp":created}});
            fs::write(
                &path,
                if variant == 5 {
                    b"invalid".to_vec()
                } else {
                    serde_json::to_vec(&value).unwrap()
                },
            )
            .unwrap();
            let expected_id = if variant == 6 {
                Some("00000000-0000-0000-0000-000000000000")
            } else {
                None
            };
            cases.push(json!({"kind":"metadata","path":path,"cwd":work,"id":expected_id,"started":started}));
            actual.push(json!(sessions::codex_metadata(
                &path,
                &work,
                expected_id,
                Some(started)
            )));
        }
    }
    assert_eq!(json!(actual), reference(&json!(cases)));
}
struct Guard(Child);
impl Drop for Guard {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}
#[test]
fn codex_binding_requires_one_live_open_file_under_its_own_sessions_root() {
    let fixture = Fixture::new();
    let paths = CamPaths::from_home(&fixture.0);
    let home = fixture.0.join("codex-home");
    fs::create_dir_all(home.join("sessions")).unwrap();
    let work = fixture.0.join("work");
    fs::create_dir(&work).unwrap();
    let rollout = home
        .join("sessions")
        .join(format!("rollout-fixture-{ID}.jsonl"));
    fs::write(&rollout,serde_json::to_vec(&json!({"type":"session_meta","payload":{"session_id":ID,"cwd":work,"timestamp":"2026-08-05T10:00:00Z"}})).unwrap()).unwrap();
    let script = fixture.0.join("codex");
    fs::write(&script,"import sys,time\nfiles=[open(path,'rb') for path in sys.argv[1:]]\nprint('READY',flush=True)\ntime.sleep(90)\n").unwrap();
    let python = std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into());
    let open = |files: &[PathBuf]| {
        let mut child = Guard(
            Command::new(&python)
                .arg(&script)
                .args(files)
                .env("CODEX_HOME", &home)
                .env("HOME", &fixture.0)
                .stdout(Stdio::piped())
                .spawn()
                .unwrap(),
        );
        let mut ready = String::new();
        BufReader::new(child.0.stdout.take().unwrap())
            .read_line(&mut ready)
            .unwrap();
        assert_eq!(ready, "READY\n");
        child
    };
    let child = open(&[rollout.clone()]);
    let process = Process::read(child.0.id()).unwrap();
    assert_eq!(
        sessions::codex_open_rollout(&process, &paths, &work, "2026-08-05T10:00:00Z"),
        Some((ID.into(), rollout.clone()))
    );
    drop(child);
    let other = home.join("sessions/other");
    fs::create_dir(&other).unwrap();
    let duplicate = other.join(rollout.file_name().unwrap());
    fs::copy(&rollout, &duplicate).unwrap();
    let child = open(&[rollout.clone(), duplicate]);
    let process = Process::read(child.0.id()).unwrap();
    assert!(
        sessions::codex_open_rollout(&process, &paths, &work, "2026-08-05T10:00:00Z").is_none()
    );
    drop(child);
    let outside = fixture.0.join(rollout.file_name().unwrap());
    fs::copy(&rollout, &outside).unwrap();
    let child = open(&[outside]);
    let process = Process::read(child.0.id()).unwrap();
    assert!(
        sessions::codex_open_rollout(&process, &paths, &work, "2026-08-05T10:00:00Z").is_none()
    );
}
