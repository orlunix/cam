use cam_core::{process, terminal::strip_ansi, Error};
use serde_json::json;
use std::ffi::OsString;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

struct ProbeFixture(PathBuf);
impl ProbeFixture {
    fn new(state: &str) -> Self {
        use std::{fs, os::unix::fs::PermissionsExt};
        let root = std::env::temp_dir().join(format!("cam-tmux-probe-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&root).unwrap();
        fs::write(root.join("state"), state).unwrap();
        let script=format!("#!/bin/sh\ncd {}\nprintf 'call\\n' >> calls\nstate=$(cat state)\nif [ \"$1\" = kill-session ]; then if [ \"$state\" = open-target ]; then echo targetless > state; else echo closed > state; fi; echo 'lost server' >&2; exit 1; fi\ncase \"$state\" in\nopen|open-target) exit 0;;\nclosed) echo absent > state; echo 'lost server' >&2;;\nabsent) echo 'no server running' >&2;;\ntargetless) echo absent > state; echo 'no current target' >&2;;\nno-target) echo 'no current target' >&2;;\npermission) echo 'permission denied' >&2;;\n*) echo 'lost server' >&2;;\nesac\nexit 1\n",shell_words::quote(root.to_str().unwrap()));
        fs::write(root.join("tmux"), script).unwrap();
        fs::set_permissions(root.join("tmux"), fs::Permissions::from_mode(0o700)).unwrap();
        Self(root)
    }
    fn tmux(&self) -> cam_core::terminal::Tmux {
        let mut paths = cam_core::paths::CamPaths::from_home(&self.0);
        paths.socket_dirs.clear();
        cam_core::terminal::Tmux::for_record(None, &paths, "fixture", self.0.join("tmux")).unwrap()
    }
}
impl Drop for ProbeFixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

#[tokio::test]
async fn kill_confirms_absence_after_tmux_drops_its_shutdown_connection() {
    let fixture = ProbeFixture::new("open");
    fixture.tmux().kill().await.unwrap();
    assert_eq!(
        std::fs::read_to_string(fixture.0.join("state"))
            .unwrap()
            .trim(),
        "absent"
    );
}

#[tokio::test]
async fn kill_confirms_absence_after_tmux_loses_its_current_target() {
    let fixture = ProbeFixture::new("open-target");
    fixture.tmux().kill().await.unwrap();
    assert_eq!(
        std::fs::read_to_string(fixture.0.join("state"))
            .unwrap()
            .trim(),
        "absent"
    );
}

#[tokio::test]
async fn unusable_tmux_probes_remain_errors_and_have_bounded_retries() {
    for (state, count) in [("lost", 3), ("no-target", 3), ("permission", 1)] {
        let fixture = ProbeFixture::new(state);
        assert!(fixture.tmux().probe_session().await.is_err());
        assert_eq!(
            std::fs::read_to_string(fixture.0.join("calls"))
                .unwrap()
                .lines()
                .count(),
            count
        );
    }
}

#[tokio::test]
async fn stale_socket_unlink_preserves_live_listeners_regular_files_and_symlinks() {
    use std::{
        fs,
        os::unix::{fs::symlink, net::UnixListener},
    };
    struct Directory(PathBuf);
    impl Drop for Directory {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    let root = Directory(
        std::env::temp_dir().join(format!("cam-socket-cleanup-{}", uuid::Uuid::new_v4())),
    );
    fs::create_dir(&root.0).unwrap();
    let socket = root.0.join("listener.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    assert!(!cam_core::terminal::unlink_stale_socket(&socket)
        .await
        .unwrap());
    assert!(socket.exists());
    drop(listener);
    assert!(cam_core::terminal::unlink_stale_socket(&socket)
        .await
        .unwrap());
    assert!(!socket.exists());
    // A server between bind() and listen() refuses connections but still owns
    // its socket. Cleanup must not mistake that startup window for stale data.
    {
        use std::os::{
            fd::{AsRawFd, FromRawFd, OwnedFd},
            unix::ffi::OsStrExt,
        };
        let pending = root.0.join("pending.sock");
        let descriptor = unsafe { libc::socket(libc::AF_UNIX, libc::SOCK_STREAM, 0) };
        assert!(descriptor >= 0);
        let descriptor = unsafe { OwnedFd::from_raw_fd(descriptor) };
        let mut address: libc::sockaddr_un = unsafe { std::mem::zeroed() };
        address.sun_family = libc::AF_UNIX as _;
        let bytes = pending.as_os_str().as_bytes();
        assert!(bytes.len() < address.sun_path.len());
        for (index, byte) in bytes.iter().enumerate() {
            address.sun_path[index] = *byte as _;
        }
        assert_eq!(
            unsafe {
                libc::bind(
                    descriptor.as_raw_fd(),
                    (&address as *const libc::sockaddr_un).cast(),
                    std::mem::size_of_val(&address) as _,
                )
            },
            0
        );
        assert!(!cam_core::terminal::unlink_stale_socket(&pending)
            .await
            .unwrap());
        drop(descriptor);
        assert!(cam_core::terminal::unlink_stale_socket(&pending)
            .await
            .unwrap());
    }
    let regular = root.0.join("regular.sock");
    fs::write(&regular, "do not unlink").unwrap();
    assert!(!cam_core::terminal::unlink_stale_socket(&regular)
        .await
        .unwrap());
    assert_eq!(fs::read_to_string(&regular).unwrap(), "do not unlink");
    let link = root.0.join("link.sock");
    symlink(&regular, &link).unwrap();
    assert!(!cam_core::terminal::unlink_stale_socket(&link)
        .await
        .unwrap());
    assert!(fs::symlink_metadata(link).unwrap().file_type().is_symlink());
}

#[test]
fn ansi_stripping_matches_python_including_malformed_sequences_and_unicode() {
    let examples = vec![
        "plain 你好 🦀",
        "\x1b[31mred\x1b[0m",
        "\x1b[?25lhidden\x1b[?25h",
        "a\x1b]title\x07b",
        "\x1b(0box\x1b(B",
        "a\x1b7b",
        "a\x1b[unterminated",
        "a\x1b]unterminated",
        "a\x1b[12;3Hend",
        "a\x1b[Mmouse",
    ];
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    let python = std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into());
    let mut child = Command::new(python).args(["-B","-c","import json,sys\nsys.path.insert(0,sys.argv[1])\nfrom camc_pkg.utils import strip_ansi\nprint(json.dumps([strip_ansi(s) for s in json.load(sys.stdin)]))"])
        .arg(source).stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(&examples).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(output.status.success());
    let expected: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(
        json!(examples.iter().map(|s| strip_ansi(s)).collect::<Vec<_>>()),
        expected
    );
}

#[tokio::test(flavor = "current_thread")]
async fn subprocess_drains_both_pipes_and_has_a_bounded_timeout() {
    let args: Vec<OsString> = ["-c", "printf '%070000d' 0; printf '%070000d' 0 >&2"]
        .map(Into::into)
        .into();
    let output = process::run(Path::new("/bin/sh"), &args, Duration::from_secs(5))
        .await
        .unwrap();
    assert!(output.success);
    assert_eq!(output.stdout.len(), 70000);
    assert_eq!(output.stderr.len(), 70000);
    let start = Instant::now();
    let error = process::run(
        Path::new("/bin/sleep"),
        &["30".into()],
        Duration::from_millis(50),
    )
    .await
    .err()
    .unwrap();
    assert!(matches!(error, Error::Timeout { .. }));
    assert!(start.elapsed() < Duration::from_secs(2));
}

#[tokio::test(flavor = "current_thread")]
async fn subprocess_errors_never_print_argv_secrets() {
    let error = process::checked(
        Path::new("/bin/false"),
        &["test-secret-must-not-appear".into()],
        Duration::from_secs(5),
    )
    .await
    .err()
    .unwrap();
    assert!(!error.to_string().contains("test-secret"));
}
