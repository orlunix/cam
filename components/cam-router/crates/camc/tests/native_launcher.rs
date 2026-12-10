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
fn manual_wait_inspect_heal_reboot_and_inside_pane_dispatch() {
    fixture("manual");
}
#[test]
fn failed_and_stopped_tools_restore_in_the_same_pane_with_saved_options() {
    fixture("recovered");
}
#[test]
fn restore_refuses_busy_unsafe_stale_foreign_and_duplicate_requests() {
    fixture("guards");
}
#[test]
fn failed_paste_or_enter_returns_to_manual_wait_and_can_be_retried() {
    fixture("rollback");
}
#[test]
fn restored_agents_use_battach_without_ssh_or_qsub() {
    fixture("battach");
}
#[test]
fn legacy_container_jobs_keep_independent_ssh_reuse() {
    fixture("ssh");
}
#[test]
fn qsub_waits_in_pane_zero_and_missing_project_is_saved_only_on_use() {
    fixture("qsub");
}
#[test]
fn api_profiles_restore_with_the_current_allocation_and_a_fresh_proxy() {
    fixture("api");
}
#[test]
fn legacy_pending_requests_keep_prompt_options_and_transfer_worker_ownership_once() {
    fixture("legacy-pending");
}
#[test]
fn legacy_dispatch_failure_restores_original_bytes_and_concurrent_metadata() {
    fixture("legacy-rollback");
}
#[test]
fn legacy_stopped_agents_restore_in_the_same_pane_without_resume() {
    fixture("legacy-recovery");
}
#[test]
fn invalid_legacy_requests_and_changed_generations_remain_untouched() {
    fixture("legacy-guards");
}
