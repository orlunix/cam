use crate::{io_error, Error, Result};
use fs2::FileExt;
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

pub(crate) fn parent(path: &Path) -> &Path {
    path.parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."))
}

pub(crate) fn ensure_parent(path: &Path) -> Result<()> {
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(parent(path))
        .map_err(|e| io_error(parent(path), e))
}

pub(crate) fn sibling(path: &Path, suffix: &str) -> PathBuf {
    let mut name = path.as_os_str().to_os_string();
    name.push(suffix);
    name.into()
}

pub(crate) fn lock(path: &Path) -> Result<File> {
    ensure_parent(path)?;
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(0o600)
        .open(path)
        .map_err(|e| io_error(path, e))?;
    file.lock_exclusive().map_err(|e| io_error(path, e))?;
    Ok(file) // flock releases when File is dropped, including unwinding paths.
}

/// Async lifecycle locks must not block the runtime's signal/cancellation task.
pub(crate) async fn lock_cancellable(path: &Path) -> Result<File> {
    ensure_parent(path)?;
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(0o600)
        .open(path)
        .map_err(|e| io_error(path, e))?;
    lock_open_cancellable(file, path).await
}

pub(crate) async fn lock_open_cancellable(file: File, path: &Path) -> Result<File> {
    let mut cancellation = crate::process::cancellation_receiver();
    loop {
        crate::process::check_cancelled()?;
        match file.try_lock_exclusive() {
            Ok(()) => return Ok(file),
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => (),
            Err(error) => return Err(io_error(path, error)),
        }
        tokio::select! {
            _=crate::process::wait_cancelled(&mut cancellation)=>crate::process::check_cancelled()?,
            _=tokio::time::sleep(std::time::Duration::from_millis(25))=>(),
        }
    }
}

pub(crate) fn atomic_write(path: &Path, bytes: &[u8]) -> Result<()> {
    ensure_parent(path)?;
    let temp = sibling(path, &format!(".tmp.{}", uuid::Uuid::new_v4()));
    let result = (|| {
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&temp)
            .map_err(|e| io_error(&temp, e))?;
        file.write_all(bytes).map_err(|e| io_error(&temp, e))?;
        file.sync_all().map_err(|e| io_error(&temp, e))?;
        fs::rename(&temp, path).map_err(|e| io_error(path, e))?;
        File::open(parent(path))
            .and_then(|f| f.sync_all())
            .map_err(|e| io_error(parent(path), e))?;
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(&temp);
    }
    result
}

pub(crate) fn json_error(path: &Path, source: serde_json::Error) -> Error {
    Error::Json {
        path: path.to_owned(),
        source,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn a_contended_operation_lock_keeps_cancellation_responsive() {
        let directory =
            std::env::temp_dir().join(format!("cam-operation-lock-{}", uuid::Uuid::new_v4()));
        let path = directory.join("operation.lock");
        let held = lock(&path).unwrap();
        let (sender, receiver) = tokio::sync::watch::channel(false);
        let task = tokio::spawn(crate::process::with_cancellation(receiver, async move {
            lock_cancellable(&path).await
        }));
        tokio::time::sleep(std::time::Duration::from_millis(30)).await;
        sender.send(true).unwrap();
        let result = tokio::time::timeout(std::time::Duration::from_secs(1), task)
            .await
            .unwrap()
            .unwrap();
        assert!(result.err().unwrap().to_string().contains("cancelled"));
        drop(held);
        std::fs::remove_dir_all(directory).unwrap();
    }
}
