use std::{path::PathBuf, process::Command};
fn fixture(mode: &str) {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let binary = std::env::var("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|_| env!("CARGO_BIN_EXE_camc-rs").into());
    let output =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .arg("-B")
            .arg(root.join("tests/support/manual_launcher.py"))
            .arg(binary)
            .arg(mode)
            .arg(root.join("../../../../src"))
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
fn cron_and_loop_cli_storage_and_projections_match_python() {
    fixture("scheduler-parity");
}
#[test]
fn detached_workers_execute_argv_shell_failures_and_group_timeouts() {
    fixture("scheduler-run");
}
#[test]
fn concurrent_ticks_and_workers_do_not_duplicate_or_resurrect_removed_jobs() {
    fixture("scheduler-tick");
}
#[test]
fn scheduler_is_singleton_and_heal_upgrade_repair_only_owned_processes() {
    fixture("scheduler-daemon");
}
#[test]
fn prompt_loops_reach_real_private_tmux_and_defer_busy_foreign_and_missing_owners() {
    fixture("scheduler-loop");
}
#[test]
fn corrupt_disabled_and_expired_jobs_fail_closed_without_touching_foreign_data() {
    fixture("scheduler-guards");
}

#[test]
fn unix_cwd_commands_and_prompt_files_match_python_and_execute() {
    fixture("scheduler-unix");
}
