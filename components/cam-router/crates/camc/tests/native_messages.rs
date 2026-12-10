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
fn ledger_cli_matches_python_and_read_receipts_survive_new_processes() {
    fixture("message-ledger");
}
#[test]
fn local_tmux_delivery_reply_and_enter_recovery_keep_one_thread() {
    fixture("message-delivery");
}
#[test]
fn server_routing_keeps_local_precedence_and_flattens_remote_inputs() {
    fixture("message-routing");
}
#[test]
fn server_errors_and_disconnects_never_retry_a_submitted_operation() {
    fixture("message-errors");
}
#[test]
fn remote_threads_can_reply_and_wait_without_resubmitting_the_original() {
    fixture("message-server-thread");
}
