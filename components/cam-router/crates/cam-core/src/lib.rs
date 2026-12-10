//! Shared agent engine. No CLI, environment mutation or service startup on import.
mod account;
pub mod adapter;
pub mod api;
pub mod archive;
pub mod detection;
pub mod entrypoint;
pub mod events;
pub mod info;
pub mod launch;
pub mod launcher;
pub mod legacy_json;
pub mod legacy_remote;
pub mod maintenance;
pub mod management;
pub mod messages;
pub mod monitor;
mod operation;
pub mod paths;
pub mod presentation;
pub mod process;
pub mod process_identity;
pub mod properties;
pub mod record;
pub mod recovery;
pub mod resources;
pub mod runtime;
pub mod runtime_home;
pub mod scheduler;
pub mod sdk;
pub mod server_client;
pub mod sessions;
pub mod store;
pub mod system_prompt;
pub mod terminal;

mod file;

use std::{fmt, io, path::PathBuf};

pub type Result<T> = std::result::Result<T, Error>;

#[derive(Debug)]
pub enum Error {
    Io {
        path: PathBuf,
        source: io::Error,
    },
    Json {
        path: PathBuf,
        source: serde_json::Error,
    },
    InvalidRecord(String),
    InvalidInput(String),
    CommandFailed {
        program: PathBuf,
        code: Option<i32>,
        stderr: String,
    },
    Timeout {
        program: PathBuf,
    },
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Io { path, source } => write!(f, "{}: {}", path.display(), source),
            Self::Json { path, source } => {
                write!(f, "invalid JSON in {}: {}", path.display(), source)
            }
            Self::InvalidRecord(message) => write!(f, "invalid agent record: {message}"),
            Self::InvalidInput(message) => write!(f, "{message}"),
            Self::CommandFailed {
                program,
                code,
                stderr,
            } => write!(
                f,
                "{} exited {:?}: {}",
                program.display(),
                code,
                stderr.trim()
            ),
            Self::Timeout { program } => write!(f, "{} timed out", program.display()),
        }
    }
}

impl std::error::Error for Error {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Io { source, .. } => Some(source),
            Self::Json { source, .. } => Some(source),
            _ => None,
        }
    }
}

pub(crate) fn io_error(path: &std::path::Path, source: io::Error) -> Error {
    Error::Io {
        path: path.to_owned(),
        source,
    }
}
