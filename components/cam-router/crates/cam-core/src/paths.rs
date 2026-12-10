use crate::{Error, Result};
use std::path::PathBuf;

/// Paths are passed into engines so isolated tests and Server operations never
/// have to mutate process-wide HOME or race another request's environment.
#[derive(Clone, Debug)]
pub struct CamPaths {
    pub home: PathBuf,
    pub cam_dir: PathBuf,
    pub socket_dirs: Vec<PathBuf>,
}

impl CamPaths {
    pub fn from_home(home: impl Into<PathBuf>) -> Self {
        let home = home.into();
        Self {
            cam_dir: home.join(".cam"),
            socket_dirs: vec![
                PathBuf::from("/tmp/cam-sockets"),
                PathBuf::from("/tmp/cam-agent-sockets"),
                home.join(".local/share/cam/sockets"),
            ],
            home,
        }
    }

    pub fn from_env() -> Result<Self> {
        let home = match std::env::var_os("HOME").filter(|v| !v.is_empty()) {
            Some(home) => PathBuf::from(home),
            None => passwd_home(unsafe { libc::getuid() })?,
        };
        Ok(Self::from_home(home))
    }

    pub fn agents(&self) -> PathBuf {
        self.cam_dir.join("agents.json")
    }
    pub fn events(&self) -> PathBuf {
        self.cam_dir.join("events.jsonl")
    }
}

fn passwd_home(uid: libc::uid_t) -> Result<PathBuf> {
    if let Some(account) = crate::account::lookup(uid) {
        if !account.home.as_os_str().is_empty() {
            return Ok(account.home);
        }
    }
    Err(Error::InvalidInput(
        "Cannot determine the current user's home directory; set HOME".into(),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn user_home_fallback_matches_the_local_passwd_record_when_present() {
        let text = std::fs::read_to_string("/etc/passwd").unwrap();
        let entry = text
            .lines()
            .find_map(|line| {
                let fields = line.split(':').collect::<Vec<_>>();
                if fields.len() > 5 && !fields[5].is_empty() {
                    Some((
                        fields[2].parse::<libc::uid_t>().ok()?,
                        PathBuf::from(fields[5]),
                    ))
                } else {
                    None
                }
            })
            .expect("Linux development fixture needs a passwd entry");
        assert_eq!(passwd_home(entry.0).unwrap(), entry.1);
    }
}
