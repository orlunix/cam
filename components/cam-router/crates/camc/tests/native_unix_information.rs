use std::{fs, path::PathBuf, process::Command};

#[test]
fn local_byte_names_tags_and_aliases_match_python_without_touching_other_records() {
    run_fixture(
        "unix_information.py",
        "PASS private local metadata cases 13",
    );
}

#[test]
fn terminal_byte_arguments_file_paths_and_stdin_match_python() {
    run_fixture("unix_terminal.py", "PASS private terminal cases 9");
}

#[test]
fn adoption_keeps_unix_names_tools_workspaces_and_legacy_records() {
    run_fixture("unix_adoption.py", "PASS private adoption cases 5");
}

#[test]
fn archives_keep_unix_metadata_paths_and_references() {
    run_fixture("unix_archive.py", "PASS private archive cases 10");
}

fn run_fixture(script: &str, marker: &str) {
    let directory =
        std::env::temp_dir().join(format!("cam-unix-info-report-{}", uuid::Uuid::new_v4()));
    fs::create_dir(&directory).unwrap();
    struct Cleanup(PathBuf);
    impl Drop for Cleanup {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    let _cleanup = Cleanup(directory.clone());
    let binary = std::env::var("CAMC_NATIVE_TEST_BIN")
        .unwrap_or_else(|_| env!("CARGO_BIN_EXE_camc-rs").into());
    let result =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .arg("-B")
            .arg(
                PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                    .join("tests/support")
                    .join(script),
            )
            .arg(binary)
            .arg(directory.join("report.json"))
            .output()
            .unwrap();
    assert!(
        result.status.success(),
        "{}\n{}",
        String::from_utf8_lossy(&result.stdout),
        String::from_utf8_lossy(&result.stderr)
    );
    assert!(String::from_utf8_lossy(&result.stdout).contains(marker));
}
