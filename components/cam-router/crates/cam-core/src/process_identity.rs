//! Linux process evidence. Stored PIDs are hints; identity is PID + kernel
//! start time, owned by the caller. Inspect executable/script slots, never
//! arbitrary prompt arguments, before classifying a tool or daemon.
use crate::{io_error, Error, Result};
use serde::{Deserialize, Serialize};
use std::{
    fs,
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    time::Duration,
};

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct Identity {
    pub pid: u32,
    pub start_ticks: u64,
}
#[derive(Clone, Debug)]
pub struct Process {
    pub identity: Identity,
    pub parent: u32,
    pub state: char,
    pub argv: Vec<String>,
}
fn base(value: &str) -> &str {
    value.rsplit('/').next().unwrap_or(value)
}
fn stat_suffix(stat: &[u8]) -> Option<&str> {
    // comm may contain arbitrary bytes and parentheses. The final ')' ends it.
    std::str::from_utf8(&stat[stat.iter().rposition(|b| *b == b')')? + 1..]).ok()
}
impl Process {
    pub fn read(pid: u32) -> Option<Self> {
        let root = PathBuf::from(format!("/proc/{pid}"));
        if fs::metadata(&root).ok()?.uid() != unsafe { libc::getuid() } {
            return None;
        }
        // comm is an arbitrary Unix executable name, not necessarily UTF-8.
        // Only the numeric/state suffix participates in process identity.
        let stat = fs::read(root.join("stat")).ok()?;
        let fields = stat_suffix(&stat)?.split_whitespace().collect::<Vec<_>>();
        let state = fields.first()?.chars().next()?;
        if matches!(state, 'Z' | 'X') {
            return None;
        }
        let start_ticks = fields.get(19)?.parse().ok()?;
        let parent = fields.get(1)?.parse().ok()?;
        let argv = fs::read(root.join("cmdline"))
            .ok()?
            .split(|b| *b == 0)
            .filter(|s| !s.is_empty())
            .map(|s| String::from_utf8_lossy(s).into_owned())
            .collect::<Vec<_>>();
        if argv.is_empty() {
            return None;
        }
        Some(Self {
            identity: Identity { pid, start_ticks },
            parent,
            state,
            argv,
        })
    }
    pub fn is_tool(&self, tool: &str) -> bool {
        Self::argv_is_tool(&self.argv, tool)
    }
    /// Read-only callers such as resume conflict checks may also inspect a
    /// foreign process's visible argv. This does not authorize signalling it.
    pub(crate) fn argv_is_tool(argv: &[String], tool: &str) -> bool {
        let executable = match argv.first() {
            Some(value) => base(value),
            None => return false,
        };
        let tool = base(tool);
        let alias = if tool == "cursor" {
            "cursor-agent"
        } else {
            tool
        };
        let shells = ["sh", "bash", "csh", "tcsh", "zsh", "fish", "dash", "ksh"];
        if executable == tool
            || executable == alias
            || (shells.contains(&tool) && executable.trim_start_matches('-') == tool)
        {
            return true;
        }
        if argv.len() < 2 {
            return false;
        }
        let interpreter = ["node", "nodejs", "bun"].contains(&executable)
            || executable.starts_with("python")
            || executable.starts_with("pypy")
            || shells.contains(&executable);
        if !interpreter || argv[1].starts_with('-') {
            return false;
        }
        if base(&argv[1]) == tool || base(&argv[1]) == alias {
            return true;
        }
        let package = match tool {
            "codex" => "@openai/codex/",
            "claude" => "@anthropic-ai/claude-code/",
            "cursor" => "cursor-agent/",
            "pi" => "pi-coding-agent/",
            _ => return false,
        };
        argv[1].contains(package)
            && [".js", ".mjs", ".cjs"]
                .iter()
                .any(|suffix| argv[1].ends_with(suffix))
    }
    /// Locate the command slot, never a marker embedded in prompt arguments.
    pub fn entrypoint(&self, kind: &str) -> Option<usize> {
        let executable = base(self.argv.first()?);
        let position = if ["camc", "camc-rs", "cam-server"].contains(&executable)
            || std::env::current_exe()
                .ok()
                .map(|path| self.executable_is(&path))
                .unwrap_or(false)
        {
            1
        } else if executable.starts_with("python") || executable.starts_with("pypy") {
            if self.argv.get(1).map(String::as_str) == Some("-m") {
                if self.argv.get(2).map(String::as_str) != Some("camc_pkg") {
                    return None;
                }
                3
            } else {
                if !self
                    .argv
                    .get(1)
                    .map(|s| ["camc", "camc.py", "__main__.py"].contains(&base(s)))
                    .unwrap_or(false)
                {
                    return None;
                }
                2
            }
        } else {
            return None;
        };
        (self.argv.get(position).map(String::as_str) == Some(kind)).then_some(position)
    }
    pub fn is_daemon(&self, kind: &str, id: &str) -> bool {
        self.entrypoint(kind)
            .and_then(|index| self.argv.get(index + 1))
            .map(String::as_str)
            == Some(id)
    }
    /// An explicitly recorded native executable also supports renamed binaries.
    /// Compare the kernel's executable path, never argv[0] or a prompt marker.
    pub fn executable_is(&self, path: &Path) -> bool {
        let normalize = |p: PathBuf| {
            use std::os::unix::ffi::{OsStrExt, OsStringExt};
            let bytes = p.as_os_str().as_bytes();
            let bytes = bytes.strip_suffix(b" (deleted)").unwrap_or(bytes);
            PathBuf::from(std::ffi::OsString::from_vec(bytes.to_vec()))
        };
        fs::read_link(format!("/proc/{}/exe", self.identity.pid))
            .ok()
            .map(|actual| {
                normalize(actual)
                    == normalize(fs::canonicalize(path).unwrap_or_else(|_| path.into()))
            })
            .unwrap_or(false)
    }
    pub fn is_daemon_executable(&self, kind: &str, id: &str, path: &Path) -> bool {
        self.is_daemon(kind, id)
            || (self.executable_is(path)
                && self.argv.get(1).map(String::as_str) == Some(kind)
                && self.argv.get(2).map(String::as_str) == Some(id))
    }
    pub fn home_is(&self, home: &Path) -> bool {
        use std::os::unix::ffi::OsStrExt;
        fs::read(format!("/proc/{}/environ", self.identity.pid))
            .ok()
            .map(|env| {
                env.split(|b| *b == 0)
                    .any(|entry| entry.strip_prefix(b"HOME=") == Some(home.as_os_str().as_bytes()))
            })
            .unwrap_or(false)
    }
    pub fn children(&self) -> Option<Vec<u32>> {
        fs::read_to_string(format!(
            "/proc/{}/task/{}/children",
            self.identity.pid, self.identity.pid
        ))
        .ok()
        .map(|text| {
            text.split_whitespace()
                .filter_map(|s| s.parse().ok())
                .collect()
        })
    }
}
impl Identity {
    /// Prove the original process exited. Unreadable/malformed evidence is
    /// unknown, unlike `!alive()` which is unsuitable as exit confirmation.
    pub fn exited(&self) -> bool {
        match fs::read(format!("/proc/{}/stat", self.pid)) {
            Ok(stat) => stat_suffix(&stat)
                .map(|rest| {
                    let fields = rest.split_whitespace().collect::<Vec<_>>();
                    matches!(fields.first(), Some(&"Z" | &"X"))
                        || fields
                            .get(19)
                            .and_then(|value| value.parse::<u64>().ok())
                            .map(|birth| birth != self.start_ticks)
                            .unwrap_or(false)
                })
                .unwrap_or(false),
            Err(error) => error.kind() == std::io::ErrorKind::NotFound,
        }
    }
    pub fn alive(&self) -> bool {
        Process::read(self.pid)
            .map(|p| p.identity == *self)
            .unwrap_or(false)
    }
    pub fn signal(&self, signal: i32) -> Result<bool> {
        if self.pid <= 1 || !self.alive() {
            return Ok(false);
        }
        let rc = unsafe { libc::kill(self.pid as i32, signal) };
        if rc == 0 {
            Ok(true)
        } else {
            let error = std::io::Error::last_os_error();
            if error.raw_os_error() == Some(libc::ESRCH) {
                Ok(false)
            } else {
                Err(io_error(Path::new("/proc"), error))
            }
        }
    }
    pub async fn terminate(&self, grace: Duration) -> Result<()> {
        self.signal(libc::SIGTERM)?;
        let deadline = tokio::time::Instant::now() + grace;
        while self.alive() && tokio::time::Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        if self.alive() {
            self.signal(libc::SIGKILL)?;
        }
        Ok(())
    }
}
pub fn daemons(kind: &str, id: &str) -> Vec<Identity> {
    let mut result = fs::read_dir("/proc")
        .into_iter()
        .flatten()
        .filter_map(|e| e.ok())
        .filter_map(|e| e.file_name().to_str()?.parse::<u32>().ok())
        .filter_map(Process::read)
        .filter(|p| p.is_daemon(kind, id))
        .map(|p| p.identity)
        .collect::<Vec<_>>();
    result.sort_by_key(|p| p.pid);
    result
}
pub fn verified_daemon(pid: u32, kind: &str, id: &str) -> Option<Identity> {
    let p = Process::read(pid)?;
    p.is_daemon(kind, id).then_some(p.identity)
}
pub fn current() -> Result<Identity> {
    Process::read(std::process::id())
        .map(|p| p.identity)
        .ok_or_else(|| Error::InvalidInput("Cannot verify current process identity".into()))
}
