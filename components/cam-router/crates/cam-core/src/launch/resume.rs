//! Claude session writer protection. The source guard scans actual process
//! argv; a private advisory lease also covers native preparation before exec.
use super::*;
use fs2::FileExt;
use sha2::{Digest, Sha256};

fn owns_session(argv: &[String], session: &str) -> bool {
    if session.is_empty() || !argv.iter().any(|arg| arg == session) {
        return false;
    }
    let basename = |s: &str| s.rsplit('/').next().unwrap_or(s).to_lowercase();
    argv.first()
        .map(|s| basename(s) == "claude")
        .unwrap_or(false)
        || argv
            .get(1)
            .map(|s| basename(s).ends_with("claude"))
            .unwrap_or(false)
        || process_identity::Process::argv_is_tool(argv, "claude")
}

fn users(session: &str) -> Vec<u32> {
    let mut result = Vec::new();
    if let Ok(entries) = fs::read_dir("/proc") {
        for entry in entries.flatten() {
            let pid = match entry.file_name().to_string_lossy().parse::<u32>() {
                Ok(pid) => pid,
                Err(_) => continue,
            };
            if let Ok(bytes) = fs::read(entry.path().join("cmdline")) {
                let argv = bytes
                    .split(|b| *b == 0)
                    .filter(|s| !s.is_empty())
                    .map(|s| String::from_utf8_lossy(s).into_owned())
                    .collect::<Vec<_>>();
                if owns_session(&argv, session) {
                    result.push(pid);
                }
            }
        }
    }
    result.sort_unstable();
    result
}

pub(super) struct Lease {
    _file: fs::File,
}
impl Drop for Lease {
    fn drop(&mut self) {
        // A child may retain a copy between fork and exec. Closing only our
        // descriptor would leave the shared open-file-description locked.
        let _ = FileExt::unlock(&self._file);
    }
}
impl Lease {
    pub(super) fn acquire(paths: &CamPaths, session: &str) -> Result<Self> {
        // Never use the caller's resume selector as a path component. Keep
        // the inode after release: unlinking a flock file races waiting opens.
        let path = paths
            .cam_dir
            .join("pids/session-locks")
            .join(format!("{:x}.lock", Sha256::digest(session.as_bytes())));
        file::ensure_parent(&path)?;
        let parent =
            fs::symlink_metadata(path.parent().unwrap()).map_err(|e| io_error(&path, e))?;
        if !parent.is_dir()
            || parent.uid() != unsafe { libc::getuid() }
            || parent.mode() & 0o077 != 0
        {
            return Err(invalid("Unsafe Claude session lock directory"));
        }
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(&path)
            .map_err(|e| io_error(&path, e))?;
        let metadata = file.metadata().map_err(|e| io_error(&path, e))?;
        if !metadata.is_file()
            || metadata.uid() != unsafe { libc::getuid() }
            || metadata.mode() & 0o077 != 0
        {
            return Err(invalid("Unsafe Claude session lock file"));
        }
        file.try_lock_exclusive().map_err(|e| {
            if e.kind() == std::io::ErrorKind::WouldBlock {
                invalid("Cannot start Claude: this session is already being prepared or used by another native worker")
            } else { io_error(&path, e) }
        })?;
        let users = users(session);
        if !users.is_empty() {
            return Err(invalid(&format!("Cannot resume: Claude session is still in use by PID(s) {}. Run 'camc exit <id>' on the existing agent first.",
                users.iter().map(u32::to_string).collect::<Vec<_>>().join(", "))));
        }
        Ok(Self { _file: file })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn process_guard_retains_source_rules_and_recognizes_package_wrappers() {
        let session = "11111111-2222-3333-4444-555555555555";
        for argv in [
            vec!["/bin/claude", "--resume", session],
            vec!["/bin/python3", "/bin/claude", "--session-id", session],
            vec!["CLAUDE", session],
            vec![
                "node",
                "/tools/@anthropic-ai/claude-code/cli.js",
                "--resume",
                session,
            ],
        ] {
            assert!(owns_session(
                &argv.iter().map(|s| s.to_string()).collect::<Vec<_>>(),
                session
            ));
        }
        for argv in [
            vec!["/bin/bash", "-c", session],
            vec![
                "/bin/claude",
                "--resume=11111111-2222-3333-4444-555555555555",
            ],
            vec!["/bin/claude", "prefix-11111111-2222-3333-4444-555555555555"],
            vec!["/bin/codex", session],
            vec![
                "/bin/bash",
                "-c",
                "/tools/@anthropic-ai/claude-code/cli.js",
                session,
            ],
        ] {
            assert!(!owns_session(
                &argv.iter().map(|s| s.to_string()).collect::<Vec<_>>(),
                session
            ));
        }
    }
    #[test]
    fn lease_rejects_concurrent_writers_and_releases_without_unlinking() {
        let home = std::env::temp_dir().join(format!("cam-resume-{}", uuid::Uuid::new_v4()));
        let paths = CamPaths::from_home(&home);
        let lease = Lease::acquire(&paths, "selector/../../with spaces").unwrap();
        assert!(Lease::acquire(&paths, "selector/../../with spaces").is_err());
        // Model a descriptor retained by a concurrently forked child.
        let inherited = lease._file.try_clone().unwrap();
        drop(lease);
        let lease = Lease::acquire(&paths, "selector/../../with spaces").unwrap();
        assert_eq!(
            fs::read_dir(paths.cam_dir.join("pids/session-locks"))
                .unwrap()
                .count(),
            1
        );
        drop(lease);
        drop(inherited);
        fs::remove_dir_all(home).unwrap();
    }
}
