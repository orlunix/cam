//! Bounded subprocess I/O. No shell interpolation or argv formatting in errors.
//! Callers must redact stderr when running credential-bearing programs.
//! Timed-out children are explicitly killed and
//! reaped before returning; the two output pipes are drained concurrently.
use crate::{io_error, Error, Result};
use std::ffi::{OsStr, OsString};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::Duration;
use tokio::io::AsyncReadExt;
use tokio::sync::watch;

tokio::task_local! {static CANCEL: watch::Receiver<bool>;}
/// Native children also work in a minimal rootfs without /proc/self/exe.
pub fn current_executable() -> Result<PathBuf> {
    if let Ok(path) = std::env::current_exe() {
        return Ok(path);
    }
    let path = PathBuf::from(
        std::env::args_os()
            .next()
            .ok_or_else(|| Error::InvalidInput("cannot locate native camc".into()))?,
    );
    if let Some(found) = executable_in_path(
        path.as_os_str(),
        &std::env::var_os("PATH").unwrap_or_default(),
    ) {
        return Ok(found);
    }
    crate::runtime::absolute(&path)
}
/// Cancellation belongs to this launch task, never to another operation on
/// the same server/runtime. Probes explicitly kill and reap before unwinding.
pub async fn with_cancellation<F: std::future::Future>(
    receiver: watch::Receiver<bool>,
    future: F,
) -> F::Output {
    CANCEL.scope(receiver, future).await
}
pub fn cancellation_receiver() -> Option<watch::Receiver<bool>> {
    CANCEL.try_with(Clone::clone).ok()
}
pub fn check_cancelled() -> Result<()> {
    if CANCEL
        .try_with(|receiver| *receiver.borrow())
        .unwrap_or(false)
    {
        Err(Error::InvalidInput("Launch cancelled".into()))
    } else {
        Ok(())
    }
}
pub async fn wait_cancelled(receiver: &mut Option<watch::Receiver<bool>>) {
    if let Some(receiver) = receiver {
        loop {
            if *receiver.borrow() {
                return;
            }
            if receiver.changed().await.is_err() {
                break;
            }
        }
    }
    std::future::pending::<()>().await;
}

pub struct Output {
    pub code: Option<i32>,
    pub success: bool,
    pub stdout: String,
    /// Environment capture and other byte protocols must not use the lossy UI view.
    pub stdout_bytes: Vec<u8>,
    pub stderr: String,
}

pub async fn run(program: &Path, args: &[OsString], deadline: Duration) -> Result<Output> {
    run_with(program, args, None, None, deadline).await
}

pub async fn run_with(
    program: &Path,
    args: &[OsString],
    env: Option<&crate::runtime::Environment>,
    cwd: Option<&Path>,
    deadline: Duration,
) -> Result<Output> {
    check_cancelled()?;
    let mut command = tokio::process::Command::new(program);
    if let Some(env) = env {
        command.env_clear().envs(env);
    }
    if let Some(cwd) = cwd {
        command.current_dir(cwd);
    }
    command
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    let mut child = command.spawn().map_err(|e| io_error(program, e))?;
    let mut stdout = child.stdout.take().expect("stdout is piped");
    let mut stderr = child.stderr.take().expect("stderr is piped");
    let mut out_bytes = Vec::new();
    let mut err_bytes = Vec::new();
    let mut cancel = cancellation_receiver();
    let result = tokio::time::timeout(deadline, async {
        tokio::select! {
        result=async {
        let (status, _, _) = tokio::try_join!(
            child.wait(),
            stdout.read_to_end(&mut out_bytes),
            stderr.read_to_end(&mut err_bytes)
        )?;
        Ok::<_, std::io::Error>(status)
        }=>result,
        _=wait_cancelled(&mut cancel)=>Err(std::io::Error::new(std::io::ErrorKind::Interrupted,"Launch cancelled")),
        }
    })
    .await;
    let status = match result {
        Ok(Ok(status)) => status,
        Ok(Err(error)) => {
            let _ = child.kill().await;
            return Err(io_error(program, error));
        }
        Err(_) => {
            let _ = child.kill().await;
            return Err(Error::Timeout {
                program: program.into(),
            });
        }
    };
    Ok(Output {
        code: status.code(),
        success: status.success(),
        stdout: String::from_utf8_lossy(&out_bytes).into_owned(),
        stdout_bytes: out_bytes,
        stderr: String::from_utf8_lossy(&err_bytes).into_owned(),
    })
}

pub async fn checked(program: &Path, args: &[OsString], deadline: Duration) -> Result<Output> {
    let output = run(program, args, deadline).await?;
    if !output.success {
        return Err(Error::CommandFailed {
            program: program.into(),
            code: output.code,
            stderr: output.stderr,
        });
    }
    Ok(output)
}

pub fn executable_in_path(name: &OsStr, path: &OsStr) -> Option<std::path::PathBuf> {
    if Path::new(name).components().count() > 1 || Path::new(name).is_absolute() {
        return executable(Path::new(name)).then(|| name.into());
    }
    std::env::split_paths(path)
        .map(|dir| dir.join(name))
        .find(|candidate| executable(candidate))
}

pub fn executable(path: &Path) -> bool {
    use std::os::unix::ffi::OsStrExt;
    let name = match std::ffi::CString::new(path.as_os_str().as_bytes()) {
        Ok(v) => v,
        Err(_) => return false,
    };
    path.is_file() && unsafe { libc::access(name.as_ptr(), libc::X_OK) == 0 }
}
