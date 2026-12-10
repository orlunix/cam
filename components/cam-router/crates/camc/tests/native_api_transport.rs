use std::{path::PathBuf, process::Command};

fn fixture(mode: &str) {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let binary = std::env::var("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|_| env!("CARGO_BIN_EXE_camc-rs").into());
    let output =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .arg("-B")
            .arg(root.join("tests/support/api_transport.py"))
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
fn actual_proxy_streams_retries_expands_continuations_and_stops_owned_process() {
    fixture("proxy");
}
#[test]
fn api_check_matches_source_and_keeps_concurrent_default_updates() {
    fixture("catalog");
}
#[test]
fn https_uses_ca_files_and_hashed_directories_and_rejects_bad_trust_or_hostname() {
    fixture("tls");
}
