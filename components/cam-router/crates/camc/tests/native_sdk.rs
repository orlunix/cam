use std::{path::PathBuf, process::Command};

fn fixture(mode: &str) {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let binary = std::env::var("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|_| env!("CARGO_BIN_EXE_camc-rs").into());
    let source = root.join("../../../../src");
    let out =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .arg("-B")
            .arg(root.join("tests/support/manual_launcher.py"))
            .arg(binary)
            .arg(mode)
            .arg(source)
            .output()
            .unwrap();
    assert!(
        out.status.success(),
        "{}\n{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    assert_eq!(
        String::from_utf8_lossy(&out.stdout).trim(),
        format!("PASS {mode}")
    );
}

#[test]
fn native_servers_execute_full_agent_lifecycle_and_reply_over_a_replacement_client() {
    fixture("sdk-lifecycle");
}
#[test]
fn native_servers_preserve_agent_to_agent_message_threads() {
    fixture("sdk-mailbox");
}
#[test]
fn native_server_backend_correlates_sources_and_does_not_replay_after_a_crash() {
    fixture("sdk-faults");
}
#[test]
fn native_sdk_manages_and_attaches_real_auxiliary_tmux_terminals() {
    fixture("sdk-terminals");
}
