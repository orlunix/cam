//! Per-agent blocks in the tool's ordinary workspace instructions. Existing
//! inodes, symlinks, permissions and unrelated agents' blocks are preserved.
use crate::{file, io_error, Error, Result};
use regex::{NoExpand, Regex};
use std::{
    ffi::{CStr, CString, OsStr},
    fs::{self, OpenOptions},
    io::{Read, Seek, SeekFrom, Write},
    os::unix::{ffi::OsStrExt, fs::OpenOptionsExt},
    path::{Path, PathBuf},
};

pub fn target(tool: &str, workdir: &Path) -> Option<PathBuf> {
    match tool {
        "claude" => Some(workdir.join("CLAUDE.md")),
        "codex" | "cursor" | "pi" => Some(workdir.join("AGENTS.md")),
        _ => None,
    }
}
fn whitespace(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}
fn universal_lines(text: &str) -> String {
    text.replace("\r\n", "\n").replace('\r', "\n")
}
fn named_home(name: &OsStr) -> Option<PathBuf> {
    let user = CString::new(name.as_bytes()).ok()?;
    let mut size = 16384;
    loop {
        let mut buffer = vec![0u8; size];
        let mut entry = std::mem::MaybeUninit::<libc::passwd>::uninit();
        let mut result = std::ptr::null_mut();
        let code = unsafe {
            libc::getpwnam_r(
                user.as_ptr(),
                entry.as_mut_ptr(),
                buffer.as_mut_ptr().cast(),
                size,
                &mut result,
            )
        };
        if code == libc::ERANGE && size < 1024 * 1024 {
            size *= 2;
            continue;
        }
        if code != 0 || result.is_null() {
            return crate::account::home_for_name(name);
        }
        let entry = unsafe { entry.assume_init() };
        if entry.pw_dir.is_null() {
            return None;
        }
        return Some(
            Path::new(std::ffi::OsStr::from_bytes(
                unsafe { CStr::from_ptr(entry.pw_dir) }.to_bytes(),
            ))
            .to_owned(),
        );
    }
}
pub fn resolve_file(value: &Path, workdir: &Path, home: &Path) -> PathBuf {
    let bytes = value.as_os_str().as_bytes();
    let path = if let Some(rest) = bytes.strip_prefix(b"~") {
        let split = rest.iter().position(|byte| *byte == b'/');
        let (user, tail) = split
            .map(|at| (&rest[..at], &rest[at + 1..]))
            .unwrap_or((rest, &[]));
        let base = if user.is_empty() {
            Some(home.to_owned())
        } else {
            named_home(OsStr::from_bytes(user))
        };
        base.map(|base| base.join(OsStr::from_bytes(tail)))
            .unwrap_or_else(|| value.to_owned())
    } else {
        value.to_owned()
    };
    if path.is_absolute() {
        path
    } else {
        workdir.join(path)
    }
}
/// File takes precedence over inline text, including an empty file. Relative
/// paths use the supplied base; new launches first resolve against the caller.
pub fn load(
    inline: Option<&str>,
    source: Option<&Path>,
    workdir: &Path,
    home: &Path,
) -> Result<String> {
    let text = if let Some(source) = source.filter(|s| !s.as_os_str().is_empty()) {
        let path = resolve_file(source, workdir, home);
        universal_lines(&fs::read_to_string(&path).map_err(|e| io_error(&path, e))?)
    } else {
        inline.unwrap_or("").into()
    };
    Ok(text.trim_end_matches(whitespace).into())
}
fn markers(id: &str) -> Result<(String, String, Regex)> {
    if id.is_empty() || id.contains(['\0', '\n', '\r']) {
        return Err(Error::InvalidInput("Invalid system-prompt agent id".into()));
    }
    let begin = format!("<!-- camc:{id} begin -->");
    let end = format!("<!-- camc:{id} end -->");
    let pattern = Regex::new(&format!(
        "(?s){}\n.*?\n{}\n?",
        regex::escape(&begin),
        regex::escape(&end)
    ))
    .map_err(|_| Error::InvalidInput("Invalid system-prompt markers".into()))?;
    Ok((begin, end, pattern))
}
fn real_path(path: &Path, create: bool) -> Result<PathBuf> {
    let mut path = path.to_owned();
    for _ in 0..40 {
        match fs::symlink_metadata(&path) {
            Ok(meta) if meta.file_type().is_symlink() => {
                let link = fs::read_link(&path).map_err(|e| io_error(&path, e))?;
                path = if link.is_absolute() {
                    link
                } else {
                    file::parent(&path).join(link)
                };
            }
            Ok(meta) if !meta.is_file() => {
                return Err(Error::InvalidInput(
                    "System-prompt target must be a regular file".into(),
                ))
            }
            Ok(_) => return fs::canonicalize(&path).map_err(|e| io_error(&path, e)),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                if create {
                    file::ensure_parent(&path)?;
                }
                let parent = fs::canonicalize(file::parent(&path))
                    .map_err(|e| io_error(file::parent(&path), e))?;
                return Ok(parent.join(path.file_name().ok_or_else(|| {
                    Error::InvalidInput("System-prompt filename missing".into())
                })?));
            }
            Err(error) => return Err(io_error(&path, error)),
        }
    }
    Err(Error::InvalidInput("System-prompt symlink loop".into()))
}

/// Cooperating native writers use a persistent sidecar lock across agent IDs.
/// Keep an existing inode rather than replacing permissions, ACLs or hardlinks.
async fn edit(
    path: &Path,
    create: bool,
    change: impl FnOnce(&str) -> Option<String>,
) -> Result<bool> {
    if !create
        && fs::symlink_metadata(path).is_err_and(|e| e.kind() == std::io::ErrorKind::NotFound)
    {
        return Ok(false);
    }
    let path = real_path(path, create)?;
    if !create
        && fs::symlink_metadata(&path).is_err_and(|e| e.kind() == std::io::ErrorKind::NotFound)
    {
        return Ok(false);
    }
    let mut lock_name = std::ffi::OsString::from(".");
    lock_name.push(path.file_name().unwrap());
    lock_name.push(".camc.lock");
    let lock_path = file::parent(&path).join(lock_name);
    let lock = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&lock_path)
        .map_err(|e| io_error(&lock_path, e))?;
    if !lock
        .metadata()
        .map_err(|e| io_error(&lock_path, e))?
        .is_file()
    {
        return Err(Error::InvalidInput("Unsafe system-prompt lock".into()));
    }
    let _lock = file::lock_open_cancellable(lock, &lock_path).await?;
    let mut file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(create)
        .mode(0o666)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&path)
        .map_err(|e| io_error(&path, e))?;
    if !file.metadata().map_err(|e| io_error(&path, e))?.is_file() {
        return Err(Error::InvalidInput("Unsafe system-prompt target".into()));
    }
    let mut existing = String::new();
    file.read_to_string(&mut existing)
        .map_err(|e| io_error(&path, e))?;
    let Some(text) = change(&universal_lines(&existing)) else { return Ok(false); };
    file.seek(SeekFrom::Start(0))
        .map_err(|e| io_error(&path, e))?;
    file.write_all(text.as_bytes())
        .map_err(|e| io_error(&path, e))?;
    file.set_len(text.len() as u64)
        .map_err(|e| io_error(&path, e))?;
    file.sync_all().map_err(|e| io_error(&path, e))?;
    Ok(true)
}
pub async fn write(path: &Path, id: &str, prompt: &str) -> Result<()> {
    let (begin, end, pattern) = markers(id)?;
    let block = format!("{begin}\n{}\n{end}\n", prompt.trim_end_matches('\n'));
    edit(path, true, |existing| {
        Some(if existing.contains(&begin) {
            // A replacement is literal prompt text, never regex replacement code.
            pattern.replace_all(existing, NoExpand(&block)).into_owned()
        } else {
            let separator = if existing.is_empty() || existing.ends_with("\n\n") {
                ""
            } else if existing.ends_with('\n') {
                "\n"
            } else {
                "\n\n"
            };
            format!("{existing}{separator}{block}")
        })
    })
    .await?;
    Ok(())
}
pub fn has(path: &Path, id: &str) -> bool {
    markers(id)
        .ok()
        .and_then(|(begin, _, _)| {
            fs::read_to_string(path)
                .ok()
                .map(|text| text.contains(&begin))
        })
        .unwrap_or(false)
}
pub async fn strip(path: &Path, id: &str) -> Result<bool> {
    let (begin, _, pattern) = markers(id)?;
    edit(path, false, |existing| {
        if !existing.contains(&begin) {
            return None;
        }
        let removed = pattern.replace_all(existing, "");
        let text = Regex::new("\n{3,}").unwrap().replace_all(&removed, "\n\n");
        let text = text.trim_end_matches(whitespace);
        Some(if text.trim_matches(whitespace).is_empty() {
            String::new()
        } else {
            format!("{text}\n")
        })
    })
    .await
}
