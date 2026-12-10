//! Launcher policy stays outside the CLI and worker. Discovery is bounded;
//! runtime transport retries stop permanently once the target receipt exists.
mod inspect;
mod lsf;
mod scripts;

pub use inspect::{inspect, inspect_for_user};

pub use lsf::{
    detect_current, normalized_host, parse_jobs, verify_job, Allocation, Candidate, Plan, Programs,
    Stage, Transport,
};
pub use scripts::{Artifact, TargetCommand};

use crate::{runtime, Error, Result};
use std::ffi::{OsStr, OsString};
use std::os::unix::ffi::OsStrExt;
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Selection {
    Local,
    Auto,
    Manual,
    Custom(Vec<OsString>),
}
pub fn parse(text: &str) -> Result<Selection> {
    parse_os(OsStr::new(text))
}
pub fn parse_text(text: &cam_json::UnixText) -> Result<Selection> {
    let text = text.to_os_string().map_err(|_| {
        Error::InvalidInput("Launcher is not representable by Unix surrogateescape".into())
    })?;
    parse_os(&text)
}
fn trim_space(text: &OsStr) -> &OsStr {
    // Python str.strip includes Unicode spaces and the four C0 separators.
    // Decode only a single edge scalar; undecodable Unix bytes are not spaces.
    let width = |bytes: &[u8], tail: bool| {
        (1..=bytes.len().min(4))
            .find(|&n| {
                let part = if tail {
                    &bytes[bytes.len() - n..]
                } else {
                    &bytes[..n]
                };
                std::str::from_utf8(part)
                    .ok()
                    .map(|s| {
                        let mut chars = s.chars();
                        let ch = chars.next().unwrap();
                        chars.next().is_none()
                            && (ch.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&ch))
                    })
                    .unwrap_or(false)
            })
            .unwrap_or(0)
    };
    let mut bytes = text.as_bytes();
    loop {
        let n = width(bytes, false);
        if n == 0 {
            break;
        }
        bytes = &bytes[n..];
    }
    loop {
        let n = width(bytes, true);
        if n == 0 {
            break;
        }
        bytes = &bytes[..bytes.len() - n];
    }
    OsStr::from_bytes(bytes)
}
pub fn parse_os(text: &OsStr) -> Result<Selection> {
    let text = trim_space(text);
    match text.to_str() {
        Some("none") => return Ok(Selection::Local),
        Some("auto") => return Ok(Selection::Auto),
        Some("manual") => return Ok(Selection::Manual),
        _ => (),
    }
    if text == "qsub-4g"
        || text == "ssh-auto"
        || text
            .to_str()
            .and_then(|s| {
                s.strip_prefix("ssh-auto:")
                    .map(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
            })
            .unwrap_or(false)
    {
        return Err(Error::InvalidInput(
            "Removed launcher preset; use auto or a custom prefix".into(),
        ));
    }
    let argv = runtime::split_words_os(text)?;
    if argv.is_empty() {
        return Err(Error::InvalidInput(
            "--tool-launcher must not be empty".into(),
        ));
    }
    if argv.iter().filter(|s| s.as_os_str() == "{command}").count() > 1
        || argv.iter().any(|s| {
            s.as_bytes()
                .windows(b"{command}".len())
                .any(|part| part == b"{command}")
                && s != "{command}"
        })
    {
        return Err(Error::InvalidInput(
            "--tool-launcher permits one standalone {command} element".into(),
        ));
    }
    Ok(Selection::Custom(argv))
}

pub fn target_environment(
    env: &runtime::Environment,
    storage: Option<&serde_json::Value>,
    explicit: &[String],
) -> runtime::Environment {
    let mut target = runtime::Environment::new();
    for name in ["TERM", "COLORTERM"] {
        if let Some(value) = env.get(name).filter(|s| !s.is_empty()) {
            target.insert(name.into(), value.clone());
        }
    }
    let mut paths = Vec::new();
    for entry in std::env::split_paths(
        env.get("PATH")
            .map(|value| value.as_os_str())
            .unwrap_or(std::ffi::OsStr::new("")),
    )
    .chain(["/opt/cluster/bin", "/home/user/bin", "/opt/lsf/bin"].map(std::path::PathBuf::from))
    {
        let entry = entry.into_os_string();
        let bytes = entry.as_bytes();
        if bytes.starts_with(b"/")
            && !bytes.windows(10).any(|part| part == b"/tmp/arg0/")
            && !bytes.ends_with(b"/tmp/arg0")
            && !paths.contains(&entry)
        {
            paths.push(entry);
        }
    }
    target.insert(
        "PATH".into(),
        std::env::join_paths(paths).expect("PATH entries were split on Unix separators"),
    );
    if let Some(name) = storage
        .and_then(|s| s["environment"].as_str())
        .filter(|name| runtime::env_name(name))
    {
        target.insert(name.into(), env.get(name).cloned().unwrap_or_default());
    }
    for name in explicit
        .iter()
        .filter(|s| s.as_str() != "PATH" && runtime::env_name(s))
    {
        if let Some(value) = env.get(name) {
            target.insert(name.clone(), value.clone());
        }
    }
    target
}
