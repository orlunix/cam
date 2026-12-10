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
fn system_prompts_survive_reboot_and_same_pane_restore_without_losing_file_policy() {
    fixture("management-prompt");
}
#[test]
fn graceful_exit_supports_all_tools_and_forced_fallback_retains_other_panes() {
    fixture("management-exit");
}
#[test]
fn update_keeps_live_processes_and_launcher_auto_confirmation_policy() {
    fixture("management-update");
}
#[test]
fn graceful_api_exit_reclaims_owned_proxies_and_retains_terminal() {
    fixture("management-api");
}
#[test]
fn abandoned_intents_recover_and_poisoned_tool_pids_never_authorize_host_signals() {
    fixture("management-operation");
}

#[test]
fn unix_system_files_and_launcher_aliases_keep_source_behavior_and_replay() {
    fixture("management-unix-launch");
}
