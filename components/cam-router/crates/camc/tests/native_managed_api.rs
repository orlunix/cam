use std::{path::PathBuf, process::Command};
fn fixture(mode: &str) {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let binary = std::env::var("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|_| env!("CARGO_BIN_EXE_camc-rs").into());
    let result =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .arg("-B")
            .arg(root.join("tests/support/managed_api.py"))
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
fn claude_api_run_proxy_reaping_reboot_and_stop() {
    fixture("claude");
}
#[test]
fn codex_default_api_keeps_private_config_and_fresh_reboot() {
    fixture("codex");
}
#[test]
fn failed_api_preparation_and_tool_exit_reclaim_proxy() {
    fixture("failures");
}
#[test]
fn stopping_during_catalog_fetch_cancels_preparation() {
    fixture("cancelled");
}
#[test]
fn stale_dead_status_and_poisoned_proxy_pid_preserve_correct_ownership() {
    fixture("stale");
}
