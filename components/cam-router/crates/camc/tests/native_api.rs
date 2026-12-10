//! API CLI parity against the reference uses private homes and no network.
use serde_json::Value;
use std::{
    fs,
    path::PathBuf,
    process::{Command, Output},
};
struct Home(PathBuf);
impl Home {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("camc-api-cli-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
    fn run(&self, args: &[&str], native: bool) -> Output {
        let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
        let mut command = if native {
            Command::new(
                std::env::var_os("CAMC_NATIVE_TEST_BIN")
                    .unwrap_or_else(|| env!("CARGO_BIN_EXE_camc-rs").into()),
            )
        } else {
            let mut cmd = Command::new(
                std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()),
            );
            cmd.args(["-B", "-m", "camc_pkg"]);
            cmd
        };
        command
            .args(args)
            .env("HOME", &self.0)
            .env("PATH", "/bin:/usr/bin")
            .env("PYTHONPATH", source)
            .env("PYTHONDONTWRITEBYTECODE", "1")
            .env_remove("TMUX")
            .env_remove("TMUX_PANE")
            .output()
            .unwrap()
    }
}
impl Drop for Home {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
#[test]
fn api_list_and_default_subcommands_keep_reference_json_and_human_output() {
    let native = Home::new();
    let legacy = Home::new();
    let cases = vec![
        vec!["--json", "api", "list", "--all"],
        vec!["api", "default", "show"],
        vec!["api", "default", "show", "--json"],
        vec!["--json", "api", "default", "show"],
        vec!["api", "default", "set", "glm52", "--tool", "codex"],
        vec!["api", "default", "show", "--json"],
        vec!["api", "default", "clear", "--tool", "codex"],
        vec!["api", "list", "--all"],
        vec!["--json", "api", "list"],
    ];
    for args in cases {
        let actual = native.run(&args, true);
        let expected = legacy.run(&args, false);
        assert_eq!(
            actual.status.code(),
            expected.status.code(),
            "{args:?}: {}",
            String::from_utf8_lossy(&actual.stderr)
        );
        assert!(
            expected.status.success(),
            "source failed: {}",
            String::from_utf8_lossy(&expected.stderr)
        );
        let actual_json = serde_json::from_slice::<Value>(&actual.stdout);
        let expected_json = serde_json::from_slice::<Value>(&expected.stdout);
        match (actual_json, expected_json) {
            (Ok(a), Ok(b)) => assert_eq!(a, b, "{args:?}"),
            _ => assert_eq!(
                String::from_utf8_lossy(&actual.stdout),
                String::from_utf8_lossy(&expected.stdout),
                "{args:?}"
            ),
        }
    }
}
