use std::{path::PathBuf, process::Command};
fn fixture(mode: &str) {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let binary = std::env::var("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|_| env!("CARGO_BIN_EXE_camc-rs").into());
    let output =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .arg("-B")
            .arg(root.join("tests/support/tunnel_service_fixture.py"))
            .arg(binary)
            .arg(mode)
            .output()
            .unwrap();
    assert!(
        output.status.success(),
        "{}\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        String::from_utf8_lossy(&output.stdout).trim(),
        format!("PASS {mode}")
    );
}
#[test]
fn native_service_authenticates_and_reuses_its_owned_endpoint() {
    fixture("service");
}
#[test]
fn keeper_starts_a_real_native_endpoint_and_proxies_real_tcp_requests() {
    fixture("forward");
}
#[test]
fn renamed_remote_native_executable_is_reused_by_a_standard_controller() {
    fixture("renamed");
}
#[test]
fn missing_remote_native_binary_is_safely_synced_with_configs() {
    fixture("sync");
}
#[test]
fn failed_forward_reconnects_and_killed_keeper_orphans_are_reclaimed() {
    fixture("reconnect");
}
#[test]
fn foreign_pids_and_wrong_architecture_cannot_be_killed_or_overwritten() {
    fixture("ownership");
}
#[test]
fn truncated_upload_does_not_publish_a_partial_remote_executable() {
    fixture("truncated");
}
