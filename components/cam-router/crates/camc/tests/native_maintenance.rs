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
fn version_and_skills_inventory_are_read_only_and_source_aligned() {
    fixture("maintenance-inventory");
}
#[test]
fn init_installs_all_templates_and_only_force_replaces_user_edits() {
    fixture("maintenance-init");
}
#[test]
fn env_diagnostics_use_the_login_environment_without_writing_state() {
    fixture("maintenance-env");
}
#[test]
fn heal_tmux_reloads_recorded_sockets_and_preserves_other_panes() {
    fixture("maintenance-tmux");
}
#[test]
fn launch_and_heal_install_skills_without_blocking_stop_or_failed_install() {
    fixture("maintenance-skills");
}

#[test]
fn legacy_migration_preserves_live_tools_backups_metadata_and_custom_socket_routes() {
    fixture("maintenance-migrate");
}
#[test]
fn legacy_migration_keeps_unverified_sessions_and_rolls_back_failed_publication() {
    fixture("maintenance-migrate-failure");
}
#[test]
fn upgrade_refreshes_owned_monitors_and_resources_without_rebooting_tools() {
    fixture("maintenance-upgrade");
}
