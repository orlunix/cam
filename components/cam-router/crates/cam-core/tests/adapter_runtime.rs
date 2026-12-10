use cam_core::{
    adapter::{self, Adapter},
    runtime::{self, Runtime},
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
        let p = std::env::temp_dir().join(format!("cam-adapter-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&p).unwrap();
        Self(p)
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn every_embedded_policy_loads_and_managed_commands_keep_current_permission_contract() {
    let fixture = Fixture::new();
    for (file, _) in adapter::ADAPTER_ASSETS {
        let boot = file.ends_with(".boot.toml");
        let tool = file.split('.').next().unwrap();
        let config = Adapter::load(tool, &fixture.0, boot).unwrap().unwrap();
        if boot {
            continue;
        }
        let command = config.command("hello", &fixture.0, true, &[]).unwrap();
        for (tool, flag) in [
            ("claude", "--dangerously-skip-permissions"),
            ("codex", "--yolo"),
            ("cursor", "--force"),
            ("pi", "--approve"),
        ] {
            if config.tool == tool {
                assert!(command.iter().any(|arg| arg == flag), "{tool}: {command:?}");
            }
        }
        if tool == "claude" {
            assert_eq!(
                &command[..3],
                [
                    "env",
                    "CLAUDE_CODE_DISABLE_MOUSE=1",
                    "CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1"
                ]
            );
            assert!(!command
                .iter()
                .any(|s| s == "--allowed-tools" || s == "--permission-mode"));
        }
        if tool == "codex" {
            assert!(command.iter().any(|s| s == "--no-alt-screen"));
            assert!(command
                .iter()
                .any(|s| s.contains("trust_level=\"trusted\"")));
        }
        if tool == "cursor" {
            assert!(command.iter().any(|s| s == "--workspace"));
        }
        if tool == "pi" {
            assert!(command.windows(2).any(|s| s == ["--tui-mode", "regular"]));
        }
    }
}

#[test]
fn overlays_replace_scalar_lists_append_confirms_and_scrub_retired_rules() {
    let fixture = Fixture::new();
    fs::write(fixture.0.join("codex.toml"),"[launch]\nready_pattern=\"^old\"\n[readiness]\nversion_args=[\"-V\"]\n[[confirm]]\npattern=\"Do you trust the contents of this directory\"\n[[confirm]]\npattern=\"^CUSTOM$\"\nresponse=\"yes\"\n").unwrap();
    let config = Adapter::load("codex", &fixture.0, false).unwrap().unwrap();
    assert_eq!(config.data["readiness"]["version_args"], json!(["-V"]));
    assert!(config.ready.as_ref().unwrap().matches("›"));
    assert_eq!(config.confirm.len(), 3);
    assert!(config.confirm.last().unwrap().pattern.matches("CUSTOM"));
    assert!(
        Adapter::load("unlisted-tool", &fixture.0, false)
            .unwrap()
            .unwrap()
            .command("", &fixture.0, true, &[])
            .unwrap()
            == ["unlisted-tool"]
    );
}

#[test]
fn literal_argv_and_environment_expansion_match_python_without_shell_execution() {
    let examples = vec![
        "one 'two words' \"three words\"",
        "'' \"\" a'b'c",
        "a #literal after",
        r#""\$NAME" "\q" "\\""#,
        "a\\\nb",
        "unclosed'",
        "trailing\\",
        "--flag='$(touch nope)' 中文",
        "\tA\rB\nC",
    ];
    let mut child=Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into())).args(["-B","-c","import json,shlex,sys\nresult=[]\nfor s in json.load(sys.stdin):\n try: result.append(shlex.split(s,posix=True))\n except ValueError: result.append(None)\nprint(json.dumps(result))"]).stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(&examples).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(output.status.success());
    let expected: Vec<Value> = serde_json::from_slice(&output.stdout).unwrap();
    for (example, expected) in examples.iter().zip(expected) {
        assert_eq!(
            runtime::split_words(example)
                .ok()
                .map(|v| json!(v))
                .unwrap_or(Value::Null),
            expected,
            "{example:?}"
        );
    }
    let mut env = Runtime::explicit(
        [
            (String::from("HOME"), String::from("/private/account")),
            ("A".into(), "value with spaces".into()),
            ("NO_COLOR".into(), "1".into()),
        ]
        .into(),
        "/bin/sh".into(),
    );
    env.apply_overrides(&["B=${A}/$MISSING".into(), "A=$B".into()])
        .unwrap();
    assert_eq!(env.env["A"], "value with spaces/");
    env.clean();
    assert!(!env.env.contains_key("NO_COLOR"));
    assert_eq!(
        env.home_path("~/.codex"),
        PathBuf::from("/private/account/.codex")
    );
    assert!(env.apply_overrides(&["BAD-NAME=x".into()]).is_err());
}

#[test]
fn workspace_trust_uses_git_root_and_preserves_explicit_autorun_args_once() {
    let fixture = Fixture::new();
    fs::create_dir(fixture.0.join(".git")).unwrap();
    let work = fixture.0.join("sub dir");
    fs::create_dir(&work).unwrap();
    let config = Adapter::load("codex", &fixture.0, false).unwrap().unwrap();
    let argv = config.command("", &work, true, &["--yolo".into()]).unwrap();
    assert_eq!(argv.iter().filter(|s| *s == "--yolo").count(), 1);
    let trust = argv.iter().find(|s| s.starts_with("projects=")).unwrap();
    assert!(trust.contains(fixture.0.to_str().unwrap()));
    assert!(trust.contains(work.to_str().unwrap()));
}
