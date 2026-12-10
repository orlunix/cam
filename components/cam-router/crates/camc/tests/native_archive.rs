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
fn archive_creation_and_all_read_commands_interoperate_with_python() {
    fixture("archive-roundtrip");
}
#[test]
fn codex_sessions_bind_after_delayed_open_and_refuse_ambiguous_rollouts() {
    fixture("archive-sessions");
}
#[test]
fn remove_cleans_owned_resources_and_prompt_blocks_with_optional_archive() {
    fixture("archive-remove");
}
#[test]
fn failed_archive_still_removes_but_failed_kill_preserves_record_and_overlay() {
    fixture("archive-failures");
}
#[test]
fn legacy_imports_filters_missing_data_and_generation_guards_remain_explicit() {
    fixture("archive-legacy");
}
