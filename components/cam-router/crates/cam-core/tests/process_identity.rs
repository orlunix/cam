use cam_core::process_identity::{Identity, Process};
use std::os::unix::{ffi::OsStrExt, fs::symlink};
use std::{
    fs,
    io::{BufRead, BufReader},
    path::PathBuf,
    process::{Child, Command, Stdio},
    time::Duration,
};
struct Guard(Child, PathBuf);
impl Drop for Guard {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
        let _ = fs::remove_dir_all(&self.1);
    }
}
#[test]
fn byte_valued_executable_name_preserves_live_and_recycled_process_evidence() {
    let directory = std::env::temp_dir().join(format!("cam-identity-{}", uuid::Uuid::new_v4()));
    fs::create_dir(&directory).unwrap();
    let script = directory.join(std::ffi::OsStr::from_bytes(b"sleep-\xff)"));
    symlink("/bin/sleep", &script).unwrap();
    let mut guard = Guard(Command::new(&script).arg("30").spawn().unwrap(), directory);
    let pid = guard.0.id();
    for _ in 0..100 {
        let stat = fs::read(format!("/proc/{pid}/stat")).unwrap();
        if std::str::from_utf8(&stat).is_err() {
            let process = Process::read(pid).expect("raw comm still has a numeric identity");
            assert!(process.identity.alive());
            assert!(!process.identity.exited());
            let recycled = Identity {
                pid,
                start_ticks: process.identity.start_ticks + 1,
            };
            assert!(recycled.exited());
            assert!(!recycled.signal(libc::SIGTERM).unwrap());
            guard.0.kill().unwrap();
            guard.0.wait().unwrap();
            assert!(process.identity.exited());
            return;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    panic!("raw executable did not reach exec");
}
#[test]
fn tool_identity_uses_script_slots_and_recycled_birth_cannot_receive_a_signal() {
    let directory = std::env::temp_dir().join(format!("cam-identity-{}", uuid::Uuid::new_v4()));
    fs::create_dir(&directory).unwrap();
    let script = directory.join("codex");
    fs::write(&script, "import time; time.sleep(30)").unwrap();
    let python = std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into());
    let mut guard = Guard(
        Command::new(&python)
            .arg("-c")
            .arg("import time; print('IDENTITY_READY', flush=True); time.sleep(30)")
            .arg("codex")
            .env("HOME", &directory)
            .stdout(Stdio::piped())
            .spawn()
            .unwrap(),
        directory,
    );
    // /proc/cmdline can be transiently empty during exec. Wait for the
    // interpreter to run before checking argv slots; unknown evidence must
    // continue to fail closed in production Process::read.
    let mut ready = String::new();
    BufReader::new(guard.0.stdout.take().unwrap())
        .read_line(&mut ready)
        .unwrap();
    assert_eq!(ready, "IDENTITY_READY\n");
    let process = Process::read(guard.0.id()).expect("ready child has a process identity");
    assert!(!process.identity.exited());
    assert!(!process.is_tool("codex"));
    assert!(!process.is_daemon("_monitor", "codex"));
    let wrong = Identity {
        pid: process.identity.pid,
        start_ticks: process.identity.start_ticks + 1,
    };
    assert!(!wrong.signal(libc::SIGTERM).unwrap());
    assert!(wrong.exited());
    assert!(process.identity.alive());
    guard.0.kill().unwrap();
    guard.0.wait().unwrap();
    assert!(process.identity.exited());
    guard.0 = Command::new(python)
        .arg(script)
        .env("HOME", &guard.1)
        .spawn()
        .unwrap();
    for _ in 0..100 {
        if Process::read(guard.0.id())
            .map(|p| p.is_tool("codex"))
            .unwrap_or(false)
        {
            return;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    panic!("real Python tool script was not classified");
}
