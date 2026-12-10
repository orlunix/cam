use super::{Error, Result};
use fs2::FileExt;
use serde_json::Value;
use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    os::unix::fs::{symlink, DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
};

pub fn sibling(path: &Path, suffix: &str) -> PathBuf {
    let mut name = path.as_os_str().to_owned();
    name.push(suffix);
    name.into()
}
pub fn private_dir(path: &Path) -> Result<()> {
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(path)?;
    let info = fs::symlink_metadata(path)?;
    if !info.is_dir() || info.uid() != crate::config::uid() || info.mode() & 0o077 != 0 {
        return Err(Error("unsafe_directory"));
    }
    Ok(())
}
pub fn read_json(path: &Path) -> Result<Value> {
    Ok(serde_json::from_slice(&private_bytes(path)?)?)
}
fn private_bytes(path: &Path) -> Result<Vec<u8>> {
    let mut file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let info = file.metadata()?;
    if !info.is_file() || info.uid() != crate::config::uid() || info.mode() & 0o077 != 0 {
        return Err(Error("unsafe_config"));
    }
    let mut data = Vec::new();
    file.read_to_end(&mut data)?;
    Ok(data)
}
pub fn write_json(path: &Path, value: &Value) -> Result<()> {
    write_bytes(path, &serde_json::to_vec_pretty(value)?)
}
pub fn backup_json(source: &Path, destination: &Path) -> Result<()> {
    let data = private_bytes(source)?;
    let _: Value = serde_json::from_slice(&data)?;
    write_bytes(destination, &data)
}
fn write_bytes(path: &Path, bytes: &[u8]) -> Result<()> {
    let parent = path.parent().ok_or(Error("unsafe_config"))?;
    private_dir(parent)?;
    let temporary = parent.join(format!(".setup-{}", uuid::Uuid::new_v4().simple()));
    let result = (|| {
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&temporary)?;
        file.write_all(bytes)?;
        file.sync_all()?;
        fs::rename(&temporary, path)?;
        Ok(())
    })();
    let _ = fs::remove_file(&temporary);
    result
}
pub fn lock(path: &Path) -> Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(path)?;
    let info = file.metadata()?;
    if !info.is_file() || info.uid() != crate::config::uid() || info.mode() & 0o077 != 0 {
        return Err(Error("unsafe_lock"));
    }
    file.try_lock_exclusive().map_err(|e| {
        if e.kind() == std::io::ErrorKind::WouldBlock {
            Error("setup_busy")
        } else {
            Error("setup_failed")
        }
    })?;
    Ok(file)
}
pub fn exists(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok()
}
pub fn link(target: &Path, path: &Path) -> Result<()> {
    let parent = path.parent().ok_or(Error("setup_failed"))?;
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(parent)?;
    let temporary = parent.join(format!(".setup-link-{}", uuid::Uuid::new_v4().simple()));
    symlink(target, &temporary)?;
    let result = fs::rename(&temporary, path).map_err(Into::into);
    let _ = fs::remove_file(temporary);
    result
}
pub enum Previous {
    Absent,
    Link(PathBuf),
    File { backup: PathBuf, mode: u32 },
}
pub struct Change {
    pub path: PathBuf,
    pub previous: Previous,
}
impl Change {
    pub fn capture(path: &Path, root: &Path) -> Result<Self> {
        let previous = match fs::symlink_metadata(path) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Previous::Absent,
            Err(e) => return Err(e.into()),
            Ok(info) => {
                if info.uid() != crate::config::uid()
                    || (!info.is_file() && !info.file_type().is_symlink())
                {
                    return Err(Error("unsafe_camc_entry"));
                }
                if info.file_type().is_symlink() {
                    Previous::Link(fs::read_link(path)?)
                } else {
                    let backup = root.join(format!(
                        "camc-before-update-{}",
                        uuid::Uuid::new_v4().simple()
                    ));
                    let mut output = OpenOptions::new()
                        .create_new(true)
                        .write(true)
                        .mode(0o600)
                        .open(&backup)?;
                    std::io::copy(&mut File::open(path)?, &mut output)?;
                    Previous::File {
                        backup,
                        mode: info.mode() & 0o7777,
                    }
                }
            }
        };
        Ok(Self {
            path: path.into(),
            previous,
        })
    }
    pub fn restore(&self) -> Result<()> {
        match &self.previous {
            Previous::Absent => {
                if exists(&self.path) {
                    fs::remove_file(&self.path)?;
                }
                Ok(())
            }
            Previous::Link(target) => link(target, &self.path),
            Previous::File { backup, mode } => {
                let temporary = sibling(
                    &self.path,
                    &format!(".restore-{}", uuid::Uuid::new_v4().simple()),
                );
                let result = (|| {
                    fs::copy(backup, &temporary)?;
                    fs::set_permissions(&temporary, fs::Permissions::from_mode(*mode))?;
                    fs::rename(&temporary, &self.path)?;
                    Ok(())
                })();
                let _ = fs::remove_file(temporary);
                result
            }
        }
    }
}
