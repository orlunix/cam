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
fn external_sessions_can_be_adopted_readopted_and_healed_without_duplicates() {
    fixture("registry-adopt");
}
#[test]
fn prune_keeps_live_foreign_unknown_and_retained_shells_and_cleans_only_orphans() {
    fixture("registry-prune");
}
#[test]
fn migrate_restarts_every_tool_with_saved_options_and_accepts_legacy_records() {
    fixture("registry-migrate");
}
#[test]
fn legacy_cleanup_verifies_command_owner_home_and_pid_birth_before_signalling() {
    fixture("registry-legacy");
}
#[test]
fn prune_matches_python_default_dry_run_and_orphan_snapshot_behavior() {
    fixture("registry-parity");
}
