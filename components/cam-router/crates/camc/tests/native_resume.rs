use std::{path::PathBuf, process::Command};

fn fixture(mode: &str) {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let binary = std::env::var("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|_| env!("CARGO_BIN_EXE_camc-rs").into());
    let result =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .arg("-B")
            .arg(root.join("tests/support/manual_launcher.py"))
            .arg(binary)
            .arg(mode)
            .arg(root.join("../../../../src"))
            .output()
            .unwrap();
    assert!(
        result.status.success(),
        "{}\n{}",
        String::from_utf8_lossy(&result.stdout),
        String::from_utf8_lossy(&result.stderr)
    );
    assert_eq!(
        String::from_utf8_lossy(&result.stdout).trim(),
        format!("PASS {mode}")
    );
}

#[test]
fn local_resume_keeps_source_tool_policy_and_reboot_starts_fresh() {
    fixture("resume-local");
}
#[test]
fn legacy_manual_resume_transfers_once_and_same_pane_retry_starts_fresh() {
    fixture("resume-legacy");
}
#[test]
fn claude_session_writers_refuse_conflicts_and_release_on_failure_or_stop() {
    fixture("resume-guards");
}
#[test]
fn resume_reaches_the_same_tool_command_on_all_auto_transports() {
    fixture("resume-transports");
}
#[test]
fn resumed_api_launch_keeps_private_proxy_and_reboot_starts_a_new_session() {
    fixture("resume-api");
}
