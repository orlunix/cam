//! Local, deterministic LSF/SSH stand-ins; no real allocation or remote host.
use cam_core::{
    launcher::{self, Artifact, Plan, Programs, Selection, Stage, TargetCommand, Transport},
    process,
    runtime::{Environment, Runtime},
};
use serde_json::json;
use std::{
    fs,
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    time::Duration,
};
struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let path =
            std::env::temp_dir().join(format!("cam-launch-{} with space's", uuid::Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
    fn script(&self, name: &str, body: &str) -> PathBuf {
        let path = self.0.join(name);
        fs::write(&path, format!("#!/bin/sh\n{body}\n")).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
        path
    }
    fn runtime(&self) -> Runtime {
        Runtime::explicit(
            [
                ("HOME".into(), self.0.to_string_lossy().into_owned()),
                ("PATH".into(), format!("{}:/usr/bin:/bin", self.0.display())),
                (
                    "TRACE".into(),
                    self.0.join("trace").to_string_lossy().into_owned(),
                ),
                (
                    "RESULT_PATH".into(),
                    self.0.join("result").to_string_lossy().into_owned(),
                ),
                ("AMBIENT_SECRET".into(), "must-not-be-forwarded".into()),
            ]
            .into(),
            "/bin/sh".into(),
        )
    }
    fn tool(&self) -> PathBuf {
        self.script("tool","if [ \"$1\" = --version ]; then echo fixture; exit 0; fi\nprintf '%s\\n' \"$@\" > \"$RESULT_PATH\"\nexit 7")
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn long_job(id: &str, host: &str) -> String {
    format!("Job <{id}>, User <tester>, Project <project>, Queue <queue>, Service Class <autorun>, Status <RUN>, Interactive pseudo-terminal shell mode\nJob Description <CAM_JOB_QUEUE=interactive_16g>\nWed Oct 10 00:00:00: Dispatched to <{host}>;\n")
}
fn stage(transport: Transport, program: &Path, id: &str) -> Stage {
    Stage {
        transport: transport.clone(),
        argv: match transport {
            Transport::Battach => vec![
                program.as_os_str().to_owned(),
                "-L".into(),
                "{command}".into(),
                id.into(),
            ],
            _ => vec![program.as_os_str().to_owned(), "{command}".into()],
        },
        project: String::new(),
        tool_path: "".into(),
        job: None,
    }
}

#[test]
fn prefix_validation_and_target_environment_preserve_current_contract() {
    assert_eq!(launcher::parse(" auto ").unwrap(), Selection::Auto);
    assert_eq!(launcher::parse("none").unwrap(), Selection::Local);
    assert!(matches!(
        launcher::parse("qsub -Is").unwrap(),
        Selection::Custom(_)
    ));
    for raw in [
        "",
        "qsub-4g",
        "ssh-auto:123",
        "ssh {command} {command}",
        "ssh x{command}",
        "'unclosed",
    ] {
        assert!(launcher::parse(raw).is_err(), "{raw}");
    }
    let fixture = Fixture::new();
    let mut runtime = fixture.runtime();
    runtime
        .env
        .insert("PATH".into(), "relative:/x/tmp/arg0/bin:/bin:/bin".into());
    runtime
        .env
        .insert("CODEX_HOME".into(), "/private/agent".into());
    runtime.env.insert("TOKEN".into(), "explicit".into());
    let target = launcher::target_environment(
        &runtime.env,
        Some(&json!({"environment":"CODEX_HOME"})),
        &["TOKEN".into()],
    );
    assert_eq!(target["CODEX_HOME"], "/private/agent");
    assert_eq!(target["TOKEN"], "explicit");
    assert!(!target.contains_key("AMBIENT_SECRET"));
    assert!(!target.get_str("PATH").unwrap().contains("arg0"));
    assert!(!target.get_str("PATH").unwrap().contains("relative"));
}

#[test]
fn allocation_checks_fail_closed_on_pend_foreign_host_non_autorun_and_description_spoofing() {
    let valid = long_job("123", "2*host-a.example");
    assert!(launcher::verify_job(&valid, "123", "HOST-A", "tester", true).is_some());
    for wrong in [
        valid.replace("<RUN>", "<PEND>"),
        valid.replace("<tester>", "<other>"),
        valid.replace("autorun", "normal"),
        valid.replace("2*host-a.example", "host-b"),
        valid.replace("Interactive pseudo-terminal shell mode", "Batch mode"),
    ] {
        assert!(
            launcher::verify_job(&wrong, "123", "host-a", "tester", true).is_none(),
            "{wrong}"
        );
    }
    let spoof = valid
        .replace("Status <RUN>", "Status <PEND>")
        .replace("Job Description <", "Job Description <Status <RUN> ");
    assert!(launcher::verify_job(&spoof, "123", "host-a", "tester", false).is_none());
    let requeued = format!("{valid}Wed Oct 10 00:00:01: Dispatched to <host-b>;\n");
    assert!(launcher::verify_job(&requeued, "123", "host-a", "tester", false).is_none());
    assert_eq!(launcher::normalized_host("<4*HOST-A.example.>"), "host-a");
}

#[test]
fn candidate_ranking_preserves_distinct_allocations_on_the_same_host() {
    let rows="100|RUN|autorun|Y|a|other|tcsh|tcsh|\n101|RUN|autorun|Y|b|project|tcsh|tcsh|\n102|RUN|autorun|Y|b|project|tcsh|tcsh|CAM_TOOL=codex\n103|PEND|autorun|Y|c|project|tcsh|tcsh|\n104|RUN|normal|Y|d|project|tcsh|tcsh|";
    let repeated =
        format!("{rows}\n102|RUN|autorun|Y|b|project|tcsh|tcsh|CAM_TOOL=codex");
    let jobs = launcher::parse_jobs(&repeated, "codex", "project");
    assert_eq!(
        jobs.iter().map(|j| j.job_id.as_str()).collect::<Vec<_>>(),
        ["102", "101", "100"]
    );
}

#[tokio::test]
async fn verified_current_allocation_is_direct_and_never_queries_or_submits_nested_qsub() {
    let fixture = Fixture::new();
    let runtime = fixture.runtime();
    let jobs = fixture.script(
        "bjobs",
        &format!(
            "printf '%s' {}",
            shell_words::quote(&long_job("123", "host-a"))
        ),
    );
    let mut env = runtime.env.clone();
    env.insert("LSB_JOBID".into(), "123".into());
    let programs = Programs {
        bjobs: Some(jobs),
        ..Programs::default()
    };
    let mut reports = Vec::new();
    let plan = Plan::auto_for_user(
        &runtime,
        &env,
        programs,
        &fixture.0,
        "codex",
        "tool".as_ref(),
        std::path::Path::new(""),
        &[],
        "tester",
        "host-a",
        &mut |s| reports.push(s.to_owned()),
    )
    .await
    .unwrap();
    assert!(plan.current.is_some());
    assert!(plan.stages.is_empty());
    assert_eq!(plan.metadata().unwrap()["transport"], "direct");
    assert!(reports.last().unwrap().starts_with("self: selected"));
    let missing = Programs::default();
    assert!(
        launcher::detect_current(&missing, &env, "host-a", "tester", &fixture.0)
            .await
            .is_none()
    );
}

#[tokio::test]
async fn api_auto_accepts_only_verified_self_before_rejecting_remote_launchers() {
    let fixture = Fixture::new();
    let runtime = fixture.runtime();
    let account = std::process::Command::new("/usr/bin/id")
        .arg("-un")
        .output()
        .unwrap();
    assert!(account.status.success());
    let user = String::from_utf8(account.stdout).unwrap().trim().to_owned();
    let host = cam_core::info::hostname().unwrap();
    let valid = long_job("123", &host).replace("<tester>", &format!("<{user}>"));
    let never = fixture.script("never", "echo UNSAFE >> \"$TRACE\"; exit 99");
    let mut env = runtime.env.clone();
    env.insert("LSB_JOBID".into(), "123".into());
    for (text, nv, accepted) in [
        (valid.clone(), false, true),
        (valid.replace("<RUN>", "<PEND>"), false, false),
        (
            valid.replace(&format!("<{user}>"), "<foreign-user>"),
            false,
            false,
        ),
        (valid.replace("autorun", "ordinary"), false, false),
        (
            valid.replace(&format!("<{host}>"), "<wrong-host>"),
            false,
            false,
        ),
        (
            valid.replace("Interactive pseudo-terminal shell mode", "Batch mode"),
            false,
            false,
        ),
        (
            valid.replace("Status <RUN>", "Application <legacy-container>, Status <RUN>"),
            true,
            false,
        ),
        (String::new(), false, false),
    ] {
        let bjobs = fixture.script(
            "bjobs",
            &format!(
                "printf '%s\\n' \"$*\" >> \"$TRACE\"\nprintf '%s' {}",
                shell_words::quote(&text)
            ),
        );
        let programs = Programs {
            bjobs: Some(bjobs),
            battach: Some(never.clone()),
            ssh: Some(never.clone()),
            qsub: Some(never.clone()),
            project_wrapper: nv.then(|| never.clone()),
        };
        let result = Plan::for_api(
            &runtime,
            &env,
            programs.clone(),
            &fixture.0,
            Selection::Auto,
            &mut |_| {},
        )
        .await;
        if accepted {
            let plan = result.unwrap();
            assert!(plan.current.is_some() && plan.stages.is_empty());
            assert_eq!(plan.metadata().unwrap()["transport"], "direct");
        } else {
            assert!(result
                .unwrap_err()
                .to_string()
                .contains("not compatible with an API profile"));
        }
        // Explicit local selection never probes LSF. Custom remote selection
        // rejects before preparing or executing any remote transport.
        let before = fs::read_to_string(fixture.0.join("trace")).unwrap();
        let local = Plan::for_api(
            &runtime,
            &env,
            programs.clone(),
            &fixture.0,
            Selection::Local,
            &mut |_| {},
        )
        .await
        .unwrap();
        assert!(!local.is_remote() && local.current.is_none());
        assert!(Plan::for_api(
            &runtime,
            &env,
            programs,
            &fixture.0,
            Selection::Custom(vec!["qsub".into(), "-Is".into()]),
            &mut |_| {}
        )
        .await
        .is_err());
        assert_eq!(fs::read_to_string(fixture.0.join("trace")).unwrap(), before);
    }
    let trace = fs::read_to_string(fixture.0.join("trace")).unwrap();
    assert!(trace.lines().all(|line| line == "-l -UF 123"), "{trace}");
    assert!(Plan::for_api(
        &runtime,
        &Environment::new(),
        Programs::default(),
        &fixture.0,
        Selection::Auto,
        &mut |_| {}
    )
    .await
    .is_err());
}

#[tokio::test]
async fn inspection_matches_source_without_transport_tool_project_save_or_state_changes() {
    use std::{
        io::Write,
        process::{Command, Stdio},
    };
    let fixture = Fixture::new();
    let jobs=fixture.script("bjobs", "printf 'bjobs %s\\n' \"$*\" >> \"$TRACE\"\nif [ \"$1\" = -noheader ]; then [ \"$QUERY_FAIL\" = 1 ] && exit 7; /bin/cat \"$ROWS\"; else /bin/cat \"$JOB_ROOT/job-$3\"; fi");
    let nv=fixture.script("project-wrapper", "printf 'project_wrapper %s\\n' \"$*\" >> \"$TRACE\"\n[ \"$1\" = resolve_validate ] || { echo UNSAFE >> \"$TRACE\"; exit 99; }\nif [ \"$PROJECT_FAIL\" = 1 ]; then echo \"UnregisteredProjectNameException project_name: '' must-not-be-forwarded\" >&2; exit 1; fi\necho project");
    let never = fixture.script("never", "echo UNSAFE >> \"$TRACE\"; exit 99");
    fs::write(fixture.0.join("rows"),"123|RUN|autorun|Y|host-a|project|tcsh|tcsh|CAM_JOB_QUEUE=interactive_16g\n124|RUN|autorun|Y|host-b|other|tcsh|tcsh|\n125|RUN|autorun|Y|host-c|project|tcsh|tcsh|\n126|PEND|autorun|Y|host-d|project|tcsh|tcsh|\n").unwrap();
    for (id, host, app) in [
        ("123", "host-a", "example-container"),
        ("124", "host-b", "legacy-container"),
        ("125", "host-c", "example-container"),
    ] {
        let mut text = long_job(id, host).replace(
            "Status <RUN>",
            &format!("Application <{app}>, Status <RUN>"),
        );
        if id == "125" {
            text = text.replace("<tester>", "<foreign>");
        }
        fs::write(fixture.0.join(format!("job-{id}")), text).unwrap();
    }
    fs::write(fixture.0.join("job-999"), long_job("999", "wrong-host")).unwrap();
    fs::write(
        fixture.0.join("unchanged-request"),
        b"private pending request",
    )
    .unwrap();
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    for case in [
        "none",
        "lsf",
        "nv",
        "empty-project",
        "query-failed",
        "wrong-current",
        "no-user",
    ] {
        let mut runtime = fixture.runtime();
        runtime.env.extend([
            (
                "ROWS".into(),
                fixture.0.join("rows").to_string_lossy().into_owned(),
            ),
            ("JOB_ROOT".into(), fixture.0.to_string_lossy().into_owned()),
            (
                "LSB_JOBID".into(),
                if case == "wrong-current" {
                    "999"
                } else {
                    "123"
                }
                .into(),
            ),
            (
                "PROJECT_FAIL".into(),
                if case == "empty-project" { "1" } else { "0" }.into(),
            ),
            (
                "QUERY_FAIL".into(),
                if case == "query-failed" { "1" } else { "0" }.into(),
            ),
        ]);
        let available = case != "none";
        let nv_available = available && case != "lsf";
        let programs = Programs {
            bjobs: available.then(|| jobs.clone()),
            battach: available.then(|| never.clone()),
            ssh: available.then(|| never.clone()),
            qsub: nv_available.then(|| never.clone()),
            project_wrapper: nv_available.then(|| nv.clone()),
        };
        let mut binaries = serde_json::Map::new();
        for (name, path) in [
            ("bjobs", &programs.bjobs),
            ("battach", &programs.battach),
            ("ssh", &programs.ssh),
            ("qsub", &programs.qsub),
            ("project-wrapper", &programs.project_wrapper),
        ] {
            if let Some(path) = path {
                binaries.insert(name.into(), json!(path));
            }
        }
        let user = if case == "no-user" {
            None
        } else {
            Some("tester")
        };
        let actual =
            launcher::inspect_for_user(&runtime, &programs, &fixture.0, "codex", user, "host-a")
                .await
                .unwrap();
        let script = r#"import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from camc_pkg import tool_launcher as t
c=json.load(sys.stdin);bins=c['binaries']
t._launcher_binary=lambda env,names:next((bins[Path(name).name] for name in names if Path(name).name in bins),None)
t._current_username=lambda env:c['user'] or ''
original=t.detect_current_autorun_allocation
t.detect_current_autorun_allocation=lambda env:original(env,local_host='host-a',current_user=c['user'])
print(json.dumps(t.inspect_tool_launcher('codex',c['workdir'],c['env'])))"#;
        let mut child = Command::new(
            std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()),
        )
        .args(["-B", "-c", script])
        .arg(&source)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
        child
            .stdin
            .take()
            .unwrap()
            .write_all(
                &serde_json::to_vec(
                    &json!({"binaries":binaries,"user":user,"workdir":fixture.0,"env":runtime.env}),
                )
                .unwrap(),
            )
            .unwrap();
        let result = child.wait_with_output().unwrap();
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        let expected = cam_json::parse(&result.stdout).unwrap();
        assert_eq!(actual, expected, "{case}");
        assert!(!actual.to_string().contains("must-not-be-forwarded"));
    }
    assert!(!fs::read_to_string(fixture.0.join("trace"))
        .unwrap()
        .contains("UNSAFE"));
    assert_eq!(
        fs::read(fixture.0.join("unchanged-request")).unwrap(),
        b"private pending request"
    );
    assert!(!fs::read_dir(&fixture.0).unwrap().any(|entry| entry
        .unwrap()
        .file_name()
        .to_string_lossy()
        .starts_with(".camc-")));
}

#[tokio::test]
async fn planner_probes_battach_before_independent_ssh_and_pins_absolute_tool() {
    let fixture = Fixture::new();
    let runtime = fixture.runtime();
    let tool = fixture.tool();
    let jobs=fixture.script("bjobs",&format!("if [ \"$1\" = -noheader ]; then echo '123|RUN|autorun|Y|host-a|project|tcsh|tcsh|'; else printf '%s' {}; fi",shell_words::quote(&long_job("123","host-a"))));
    let attach = fixture.script("battach", "echo battach >> \"$TRACE\"\nexit 255");
    let ssh = fixture.script(
        "ssh",
        "echo ssh >> \"$TRACE\"\nfor last do :; done\nexec /bin/sh -c \"$last\"",
    );
    let programs = Programs {
        bjobs: Some(jobs),
        battach: Some(attach),
        ssh: Some(ssh),
        ..Programs::default()
    };
    let plan = Plan::auto_for_user(
        &runtime,
        &Environment::new(),
        programs,
        &fixture.0,
        "tool",
        "tool".as_ref(),
        &tool,
        &["--version".into()],
        "tester",
        "host-a",
        &mut |_| {},
    )
    .await
    .unwrap();
    assert_eq!(plan.stages[0].transport, Transport::Ssh);
    assert_eq!(plan.stages[0].tool_path.as_path(), tool.as_path());
    assert_eq!(
        fs::read_to_string(fixture.0.join("trace")).unwrap(),
        "battach\nssh\n"
    );
    assert!(!fs::read_dir(&fixture.0).unwrap().any(|e| e
        .unwrap()
        .file_name()
        .to_string_lossy()
        .starts_with(".camc-native-probe-")));
}

async fn execute(fixture: &Fixture, plan: &Plan) -> (process::Output, PathBuf) {
    let runtime = fixture.runtime();
    let tool = fixture.tool();
    let argv = vec![
        "env".into(),
        "CLAUDE_CODE_DISABLE_MOUSE=1".into(),
        tool.as_os_str().to_owned(),
        "literal words".into(),
        "$(touch should-not-exist)".into(),
        "--yolo".into(),
    ];
    let env =
        launcher::target_environment(&runtime.env, None, &["RESULT_PATH".into(), "TRACE".into()]);
    let target = TargetCommand {
        argv: &argv,
        name: "tool".as_ref(),
        preferred: &tool,
        version_args: &["--version".into()],
        workdir: &fixture.0,
        bootstrap_dirs: &[],
        env: &env,
        unset: &["NO_COLOR".into()],
    };
    let artifact = Artifact::build(plan, &target, fixture.0.join("tool-exit")).unwrap();
    let directory = artifact.directory().to_owned();
    let output = process::run_with(
        Path::new(&artifact.command[0]),
        &[],
        Some(&runtime.env),
        Some(&fixture.0),
        Duration::from_secs(5),
    )
    .await
    .unwrap();
    if output.code == Some(7) {
        assert!(artifact.started_transport().is_some());
    }
    drop(artifact);
    assert!(!directory.exists());
    (output, fixture.0.join("result"))
}

#[tokio::test]
async fn runtime_retries_transport_failures_then_stops_after_tool_started_even_on_nonzero_exit() {
    let fixture = Fixture::new();
    let bad = fixture.script("bad", "echo battach >> \"$TRACE\"; exit 255");
    let good = fixture.script("good", "echo ssh >> \"$TRACE\"; exec /bin/sh -c \"$1\"");
    let never = fixture.script("never", "echo NEVER >> \"$TRACE\"; exit 0");
    let plan = Plan {
        current: None,
        programs: Programs::default(),
        require_rocky89: false,
        stages: vec![
            stage(Transport::Battach, &bad, "123"),
            stage(Transport::Ssh, &good, ""),
            stage(Transport::Custom, &never, ""),
        ],
    };
    let (output, result) = execute(&fixture, &plan).await;
    assert_eq!(output.code, Some(7), "{}", output.stderr);
    assert_eq!(
        fs::read_to_string(fixture.0.join("trace")).unwrap(),
        "battach\nssh\n"
    );
    assert_eq!(
        fs::read_to_string(result).unwrap(),
        "literal words\n$(touch should-not-exist)\n--yolo\n"
    );
    assert!(!fixture.0.join("should-not-exist").exists());
}

#[tokio::test]
async fn all_transport_failures_exit_125_and_never_start_a_local_tool() {
    let fixture = Fixture::new();
    let fail = fixture.script("fail", "exit 255");
    let plan = Plan {
        current: None,
        programs: Programs::default(),
        require_rocky89: false,
        stages: vec![
            stage(Transport::Battach, &fail, "123"),
            stage(Transport::Ssh, &fail, ""),
        ],
    };
    let (output, result) = execute(&fixture, &plan).await;
    assert_eq!(output.code, Some(125));
    assert!(!result.exists());
}

#[tokio::test]
async fn qsub_is_deferred_until_reached_saves_only_missing_project_and_uses_interactive_16g() {
    let fixture = Fixture::new();
    let nv=fixture.script("project-wrapper","case \"$1\" in\nresolve_validate) if [ -f \"$HOME/saved\" ]; then echo project; else echo \"UnregisteredProjectNameException project_name: ''\"; exit 1; fi;;\nsave) echo \"$*\" >> \"$TRACE\"; : > \"$HOME/saved\";;\nrun) shift 2; exec \"$@\";;\nesac");
    let qsub = fixture.script(
        "qsub",
        "printf '%s\\n' \"$@\" >> \"$TRACE\"\nfor last do :; done\nexec /bin/sh -c \"$last\"",
    );
    let fail = fixture.script("fail", "exit 255");
    let plan = Plan {
        current: None,
        programs: Programs {
            project_wrapper: Some(nv),
            qsub: Some(qsub),
            ..Programs::default()
        },
        require_rocky89: false,
        stages: vec![
            stage(Transport::Battach, &fail, "123"),
            Stage {
                transport: Transport::Qsub,
                argv: Vec::new(),
                project: String::new(),
                tool_path: "".into(),
                job: None,
            },
        ],
    };
    let (output, _) = execute(&fixture, &plan).await;
    assert_eq!(output.code, Some(7), "{}", output.stderr);
    let trace = fs::read_to_string(fixture.0.join("trace")).unwrap();
    assert!(trace.contains("save ./ example-project"));
    assert!(trace.contains("interactive_16g"));
    assert!(trace.contains("--qsla\nautorun"));
    assert!(trace.contains("-app\nexample-container"));
}
