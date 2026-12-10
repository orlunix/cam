//! Actual exec data, rather than parser-only byte acceptance.
use std::{fs, path::PathBuf, process::Command};
struct Report(PathBuf);
impl Drop for Report {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn fixture(mode: &str) {
    let report = Report(
        std::env::temp_dir().join(format!("camc-unix-launch-report-{}", uuid::Uuid::new_v4())),
    );
    fs::create_dir(&report.0).unwrap();
    let binary = std::env::var("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|_| env!("CARGO_BIN_EXE_camc-rs").into());
    let output =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .args(["-B"])
            .arg(PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/support/unix_launch.py"))
            .arg(binary)
            .arg(report.0.join("result.json"))
            .arg(mode)
            .output()
            .unwrap();
    assert!(
        output.status.success(),
        "{}\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(String::from_utf8_lossy(&output.stdout).contains("PASS byte launch/reboot cases 15"));
}
#[test]
fn local_env_argv_workspace_and_tool_dir_bytes_survive_launch_and_reboot() {
    fixture("local");
}
#[test]
fn script_launcher_env_argv_and_paths_survive_launch_and_reboot() {
    fixture("custom");
}
