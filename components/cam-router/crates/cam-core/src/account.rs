//! UID-backed account data and named-user home expansion. Static musl reads
//! local passwd entries first; bounded host helpers supply NSS/LDAP fallback.
//! Current-user identity never comes from USER/LOGNAME, PATH or shell output.
use std::{
    ffi::{CStr, OsStr, OsString},
    io::{self, Read},
    os::{
        fd::AsRawFd,
        unix::{ffi::OsStringExt, process::CommandExt},
    },
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::{Duration, Instant},
};

const MAX_RECORD: usize = 1024 * 1024;
const HOST_TIMEOUT: Duration = Duration::from_secs(3);

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Account {
    pub uid: libc::uid_t,
    pub home: PathBuf,
    pub shell: PathBuf,
}

pub(crate) fn current() -> Option<Account> {
    lookup(unsafe { libc::getuid() })
}

pub(crate) fn lookup(uid: libc::uid_t) -> Option<Account> {
    with_host_lookup(
        uid,
        local(uid),
        &[Path::new("/usr/bin/getent"), Path::new("/bin/getent")],
        HOST_TIMEOUT,
    )
}

fn local(uid: libc::uid_t) -> Option<Account> {
    let mut size = 4096;
    while size <= MAX_RECORD {
        let mut entry: libc::passwd = unsafe { std::mem::zeroed() };
        let mut found = std::ptr::null_mut();
        let mut buffer = vec![0u8; size];
        let status = unsafe {
            libc::getpwuid_r(
                uid,
                &mut entry,
                buffer.as_mut_ptr().cast(),
                buffer.len(),
                &mut found,
            )
        };
        if status == libc::ERANGE {
            size *= 2;
            continue;
        }
        if status != 0 || found.is_null() || entry.pw_uid != uid {
            return None;
        }
        let path = |pointer: *const libc::c_char| {
            if pointer.is_null() {
                PathBuf::new()
            } else {
                PathBuf::from(OsString::from_vec(
                    unsafe { CStr::from_ptr(pointer) }.to_bytes().to_vec(),
                ))
            }
        };
        return Some(Account {
            uid,
            home: path(entry.pw_dir),
            shell: path(entry.pw_shell),
        });
    }
    None
}

fn with_host_lookup(
    uid: libc::uid_t,
    local: Option<Account>,
    programs: &[&Path],
    timeout: Duration,
) -> Option<Account> {
    if local.is_some() {
        return local;
    }
    let deadline = Instant::now() + timeout;
    for program in programs {
        let remaining = deadline.checked_duration_since(Instant::now())?;
        if let Some(record) =
            host_output(program, uid, remaining).and_then(|bytes| parse(&bytes, uid))
        {
            return Some(record);
        }
    }
    None
}

fn parse(bytes: &[u8], uid: libc::uid_t) -> Option<Account> {
    let line = bytes.strip_suffix(b"\n").unwrap_or(bytes);
    if line.contains(&b'\n') || line.contains(&0) {
        return None;
    }
    let fields: Vec<_> = line.split(|byte| *byte == b':').collect();
    if fields.len() != 7
        || fields[0].is_empty()
        || fields[2].is_empty()
        || !fields[2].iter().all(u8::is_ascii_digit)
        || std::str::from_utf8(fields[2])
            .ok()?
            .parse::<libc::uid_t>()
            .ok()?
            != uid
    {
        return None;
    }
    let home = PathBuf::from(OsString::from_vec(fields[5].to_vec()));
    let shell = PathBuf::from(OsString::from_vec(fields[6].to_vec()));
    if !home.is_absolute() || (!shell.as_os_str().is_empty() && !shell.is_absolute()) {
        return None;
    }
    Some(Account { uid, home, shell })
}

/// Drain a small nonblocking pipe, bounding time and output even for a broken
/// NSS helper. On failure kill/reap our still-owned process group. A reaped PID
/// is never signaled: try_wait's terminal result returns immediately.
fn host_output(program: &Path, uid: libc::uid_t, timeout: Duration) -> Option<Vec<u8>> {
    host_output_key(program, OsStr::new(&uid.to_string()), timeout)
}

/// Named-user expansion is distinct from current-UID identity lookup. The
/// trusted host NSS utility may return a canonical name for an accepted alias.
pub(crate) fn home_for_name(name: &OsStr) -> Option<PathBuf> {
    use std::os::unix::ffi::OsStrExt;
    let numeric = !name.is_empty() && name.as_bytes().iter().all(u8::is_ascii_digit);
    let deadline = Instant::now() + HOST_TIMEOUT;
    for program in [Path::new("/usr/bin/getent"), Path::new("/bin/getent")] {
        let remaining = deadline.checked_duration_since(Instant::now())?;
        // Numeric getent keys select UIDs. Enumerate only for a numeric
        // login name and compare its exact passwd name; never select UID 0
        // when expanding ~0. This shares the bounded NSS pipe supervisor.
        let output = if numeric {
            host_output_args(program, &[OsStr::new("passwd")], remaining).and_then(|bytes| {
                bytes
                    .split(|b| *b == b'\n')
                    .find(|line| line.split(|b| *b == b':').next() == Some(name.as_bytes()))
                    .map(<[u8]>::to_vec)
            })
        } else {
            host_output_key(program, name, remaining)
        };
        if let Some(bytes) = output {
            let uid = bytes
                .split(|byte| *byte == b':')
                .nth(2)
                .and_then(|v| std::str::from_utf8(v).ok())
                .and_then(|v| v.parse::<libc::uid_t>().ok());
            if let Some(account) = uid.and_then(|uid| parse(&bytes, uid)) {
                return Some(account.home);
            }
        }
    }
    None
}
fn host_output_key(program: &Path, key: &OsStr, timeout: Duration) -> Option<Vec<u8>> {
    host_output_args(program, &[OsStr::new("passwd"), key], timeout)
}
fn host_output_args(program: &Path, args: &[&OsStr], timeout: Duration) -> Option<Vec<u8>> {
    let mut command = Command::new(program);
    command
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    unsafe {
        command.pre_exec(|| {
            if libc::setsid() < 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(())
            }
        });
    }
    let mut child = command.spawn().ok()?;
    let mut stdout = child.stdout.take().expect("stdout is piped");
    let mut reaped = false;
    let outcome = (|| -> io::Result<Option<Vec<u8>>> {
        let flags = unsafe { libc::fcntl(stdout.as_raw_fd(), libc::F_GETFL) };
        if flags < 0
            || unsafe { libc::fcntl(stdout.as_raw_fd(), libc::F_SETFL, flags | libc::O_NONBLOCK) }
                < 0
        {
            return Err(io::Error::last_os_error());
        }
        let deadline = Instant::now() + timeout;
        let mut output = Vec::new();
        let mut drain = |output: &mut Vec<u8>| -> io::Result<()> {
            let mut buffer = [0u8; 4096];
            loop {
                match stdout.read(&mut buffer) {
                    Ok(0) => return Ok(()),
                    Ok(count) => {
                        if output.len() + count > MAX_RECORD {
                            return Err(io::Error::new(
                                io::ErrorKind::InvalidData,
                                "account lookup output too large",
                            ));
                        }
                        output.extend_from_slice(&buffer[..count]);
                    }
                    Err(error) if error.kind() == io::ErrorKind::WouldBlock => return Ok(()),
                    Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                    Err(error) => return Err(error),
                }
            }
        };
        loop {
            drain(&mut output)?;
            let status = match child.try_wait() {
                Ok(status) => status,
                Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                Err(error) => {
                    reaped = true;
                    return Err(error);
                }
            };
            if let Some(status) = status {
                reaped = true;
                // Data written immediately before exit can arrive after the
                // first drain. This pipe remains nonblocking for the final read.
                drain(&mut output)?;
                return Ok(status.success().then_some(output));
            }
            if Instant::now() >= deadline {
                return Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    "account lookup timed out",
                ));
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    })();
    if outcome.is_err() && !reaped {
        unsafe {
            libc::kill(-(child.id() as libc::pid_t), libc::SIGKILL);
        }
        let _ = child.kill();
        let _ = child.wait();
    }
    outcome.ok().flatten()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        fs,
        os::unix::{ffi::OsStrExt, fs::PermissionsExt},
    };

    struct Fixture(PathBuf);
    impl Fixture {
        fn new() -> Self {
            let root = std::env::temp_dir().join(format!(
                "camc-account-{}-{}",
                std::process::id(),
                std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .unwrap()
                    .as_nanos()
            ));
            fs::create_dir(&root).unwrap();
            Self(root)
        }
        fn program(&self, body: &str) -> PathBuf {
            let path = self.0.join("getent");
            fs::write(&path, format!("#!/bin/sh\n{body}\n")).unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
            path
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn records_validate_requested_uid_and_retain_original_path_bytes() {
        let result = parse(b"user:x:42:30:Name:/home/user-\xff:/bin/csh\n", 42).unwrap();
        assert_eq!(result.home.as_os_str().as_bytes(), b"/home/user-\xff");
        assert_eq!(result.shell, Path::new("/bin/csh"));
        for record in [
            b"other:x:43:30:N:/home/user:/bin/sh\n".as_slice(),
            b"user:x:42:30:N:relative:/bin/sh",
            b"user:x:42:30:N:/home/user:relative",
            b"user:x:42:30:N:/home/user:/bin/sh\nother:x:42:0:N:/x:/bin/sh\n",
            b"user:x:42:30:N:/home/user\0:/bin/sh\n",
            b"garbage",
        ] {
            assert!(parse(record, 42).is_none());
        }
    }

    #[test]
    fn local_account_skips_host_helper_and_missing_local_uses_numeric_uid() {
        let fixture = Fixture::new();
        let program=fixture.program("[ \"$1\" = passwd ] && [ \"$2\" = 42 ] || exit 9\nprintf 'user:x:42:30:Name:/home/user:/bin/csh\\n'");
        let local = Account {
            uid: 42,
            home: "/local/home".into(),
            shell: "/bin/sh".into(),
        };
        assert_eq!(
            with_host_lookup(
                42,
                Some(local.clone()),
                &[Path::new("/nonexistent")],
                Duration::from_secs(1)
            ),
            Some(local)
        );
        assert_eq!(
            with_host_lookup(42, None, &[&program], Duration::from_secs(1))
                .unwrap()
                .home,
            Path::new("/home/user")
        );
        fixture.program("printf 'other:x:43:30:Name:/home/user:/bin/sh\\n'");
        assert!(with_host_lookup(42, None, &[&program], Duration::from_secs(1)).is_none());
        fixture.program("printf 'user:x:42:30:Name:/home/user:/bin/sh\\n'; exit 1");
        assert!(with_host_lookup(42, None, &[&program], Duration::from_secs(1)).is_none());
    }

    #[test]
    fn named_lookup_passes_literal_os_bytes_to_the_bounded_helper() {
        let fixture = Fixture::new();
        let program = fixture.program("printf '%s' \"$2\" > \"${0%/*}/key\"\nprintf 'canonical:x:42:30:N:/home/user:/bin/sh\\n'");
        let key = OsStr::from_bytes(b"alias-\xff;$(/bin/false)");
        let output = host_output_key(&program, key, Duration::from_secs(1)).unwrap();
        assert_eq!(fs::read(fixture.0.join("key")).unwrap(), key.as_bytes());
        assert_eq!(parse(&output, 42).unwrap().home, Path::new("/home/user"));
    }

    #[test]
    fn helper_output_and_execution_time_are_bounded() {
        // Subreaper state is process-wide. Run this fixture alone so parallel
        // Tokio/process tests cannot reap its adopted descendant or inherit its
        // subreaper policy. Keep the same timeout and termination assertions.
        const CHILD: &str = "CAMC_TEST_ACCOUNT_BOUNDS_CHILD";
        if std::env::var_os(CHILD).as_deref() != Some(std::ffi::OsStr::new("1")) {
            let output = std::process::Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "account::tests::helper_output_and_execution_time_are_bounded",
                    "--test-threads=1",
                ])
                .env(CHILD, "1")
                .output()
                .unwrap();
            assert!(
                output.status.success(),
                "{}\n{}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
            return;
        }
        let fixture = Fixture::new();
        assert_eq!(
            unsafe { libc::prctl(libc::PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) },
            0
        );
        let program = fixture.program("/bin/sleep 30 &\nchild=$!\nprintf '%s\\n' \"$child\" > \"${0%/*}/child\"\nwait \"$child\"");
        let began = Instant::now();
        // Exercise descendant cleanup after the shell has had a realistic
        // startup budget on shared hosts. The two-second bound below and the
        // required descendant termination are unchanged; production uses its
        // own fixed lookup budget.
        assert!(with_host_lookup(42, None, &[&program], Duration::from_millis(500)).is_none());
        assert!(began.elapsed() < Duration::from_secs(2));
        let child = fs::read_to_string(fixture.0.join("child"))
            .unwrap()
            .trim()
            .parse::<libc::pid_t>()
            .unwrap();
        let deadline = Instant::now() + Duration::from_secs(2);
        let mut status = 0;
        loop {
            let result = unsafe { libc::waitpid(child, &mut status, libc::WNOHANG) };
            if result == child {
                assert!(libc::WIFSIGNALED(status));
                break;
            }
            assert_eq!(result, 0, "the fixture must own the adopted child");
            if Instant::now() >= deadline {
                unsafe {
                    libc::kill(child, libc::SIGKILL);
                    libc::waitpid(child, &mut status, 0);
                }
                panic!("timed-out NSS helper left a live descendant");
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        fixture.program("exec /bin/cat /dev/zero");
        assert!(with_host_lookup(42, None, &[&program], Duration::from_secs(1)).is_none());
    }
}
