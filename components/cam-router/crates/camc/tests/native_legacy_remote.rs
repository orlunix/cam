use std::{path::PathBuf, process::Command};
fn fixture(mode: &str) {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let binary = std::env::var("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|_| env!("CARGO_BIN_EXE_camc-rs").into());
    let output =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .arg("-B")
            .arg(root.join("tests/support/legacy_remote_fixture.py"))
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
fn machine_tunnel_uses_raw_remote_options_and_absolute_send_inputs() {
    fixture("machine");
}
#[test]
fn fleet_priority_coverage_rejection_and_mailbox_responses() {
    fixture("fleet");
}
#[test]
fn disconnects_preserve_uncertainty_without_any_fallback_replay() {
    fixture("uncertain");
}
#[test]
fn unavailable_tunnels_queue_and_flush_to_a_readable_inbox() {
    fixture("mailbox");
}
#[test]
fn hub_drain_supports_legacy_and_claimed_requests() {
    fixture("drain");
}
