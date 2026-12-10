use cam_core::process::executable_in_path;
use clap::ArgMatches;
use std::io::{self, Write};
use std::path::PathBuf;

#[derive(Debug)]
pub struct Failure {
    pub code: i32,
    pub message: String,
}

pub(crate) fn write(text: &str) -> Result<(), Failure> {
    write_os(text.as_ref())
}
pub(crate) fn write_os(text: &std::ffi::OsStr) -> Result<(), Failure> {
    use std::os::unix::ffi::OsStrExt;
    io::stdout()
        .lock()
        .write_all(text.as_bytes())
        .map_err(|e| Failure::new(1, e.to_string()))
}
impl Failure {
    pub(crate) fn new(code: i32, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

pub(crate) fn string<'a>(args: &'a ArgMatches, name: &str) -> Option<&'a str> {
    args.try_get_raw(name).ok().flatten()?.next()?.to_str()
}

pub(crate) fn strings(args: &ArgMatches, name: &str) -> Result<Vec<String>, Failure> {
    args.get_raw(name)
        .into_iter()
        .flatten()
        .map(|value| {
            value.to_str().map(str::to_owned).ok_or_else(|| {
                Failure::new(2, format!("{name} does not yet support non-UTF-8 values"))
            })
        })
        .collect()
}

pub(crate) fn fallback_tmux() -> PathBuf {
    std::env::var_os("PATH")
        .and_then(|path| executable_in_path("tmux".as_ref(), &path))
        .unwrap_or_else(|| PathBuf::from("tmux"))
}

pub(crate) fn print_json(value: &impl serde::Serialize) -> Result<(), Failure> {
    let stdout = io::stdout();
    let mut output = stdout.lock();
    serde_json::to_writer_pretty(&mut output, value).map_err(|e| Failure::new(1, e.to_string()))?;
    writeln!(output).map_err(|e| Failure::new(1, e.to_string()))
}

pub(crate) fn pending(command: &str) -> Failure {
    Failure::new(125,format!("camc-rs: native {command} is not ready; use installed camc (see docs/camc-rust-migration.md)"))
}
