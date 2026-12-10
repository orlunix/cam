use super::{invalid, Result};
use crate::io_error;
use cam_json::{UnixText, UnixValue as Value};
use flate2::read::GzDecoder;
use std::{
    ffi::OsStr,
    fs,
    io::Read,
    os::unix::ffi::OsStrExt,
    path::{Path, PathBuf},
};

pub fn files(directory: &Path) -> Result<Vec<PathBuf>> {
    if !directory.is_dir() {
        return Ok(Vec::new());
    }
    let mut result = fs::read_dir(directory)
        .map_err(|e| io_error(directory, e))?
        .flatten()
        .map(|entry| entry.path())
        .filter(|path| {
            path.file_name()
                .map(|s| s.as_bytes().ends_with(b".tar.gz"))
                .unwrap_or(false)
        })
        .collect::<Vec<_>>();
    result.sort_by_key(|path| UnixText::from_os(path.as_os_str()));
    Ok(result)
}
pub fn resolve(directory: &Path, reference: &str) -> Result<Option<PathBuf>> {
    resolve_os(directory, OsStr::new(reference))
}
pub fn resolve_os(directory: &Path, reference: &OsStr) -> Result<Option<PathBuf>> {
    let reference_text = UnixText::from_os(reference);
    let direct = Path::new(reference);
    if direct.is_file() {
        return Ok(Some(direct.into()));
    }
    let direct = directory.join(reference);
    if direct.is_file() {
        return Ok(Some(direct));
    }
    let files = files(directory)?;
    let mut matches = files
        .iter()
        .filter(|path| UnixText::from_os(path.file_name().unwrap()).starts_with(&reference_text))
        .cloned()
        .collect::<Vec<_>>();
    if matches.is_empty() {
        matches = files
            .into_iter()
            .filter(|path| UnixText::from_os(path.file_name().unwrap()).contains(&reference_text))
            .collect();
    }
    matches.sort_by(|a, b| {
        b.metadata()
            .and_then(|m| m.modified())
            .ok()
            .cmp(&a.metadata().and_then(|m| m.modified()).ok())
            .then_with(|| UnixText::from_os(a.as_os_str()).cmp(&UnixText::from_os(b.as_os_str())))
    });
    Ok(matches.into_iter().next())
}
pub fn read_member(path: &Path, name: &str) -> Result<Option<Vec<u8>>> {
    let file = fs::File::open(path).map_err(|e| io_error(path, e))?;
    let mut archive = tar::Archive::new(GzDecoder::new(file));
    let mut result = None;
    for entry in archive.entries().map_err(|e| io_error(path, e))? {
        let mut entry = entry.map_err(|e| io_error(path, e))?;
        if entry.path().map_err(|e| io_error(path, e))?.as_os_str() == OsStr::new(name) {
            if !entry.header().entry_type().is_file() {
                return Err(invalid("Archive member is not a regular file"));
            }
            let mut bytes = Vec::new();
            entry
                .read_to_end(&mut bytes)
                .map_err(|e| io_error(path, e))?;
            result = Some(bytes);
        }
    }
    Ok(result)
}
pub fn metadata(path: &Path) -> Result<(Option<Value>, Option<Value>)> {
    fn member(path: &Path, name: &str) -> Result<Option<Value>> {
        let bytes = match read_member(path, name) {
            Ok(bytes) => bytes,
            Err(_) => return Ok(None),
        };
        let value = bytes
            .filter(|bytes| !bytes.is_empty())
            .map(|bytes| {
                Value::parse(&bytes)
                    .map_err(|_| invalid(format!("Invalid {name} in {}", path.display())))
            })
            .transpose()?;
        if value
            .as_ref()
            .map(|value| !value.is_null() && !value.is_object())
            .unwrap_or(false)
        {
            return Err(invalid(format!(
                "Invalid {name} object in {}",
                path.display()
            )));
        }
        Ok(value.filter(|value| !value.is_null()))
    }
    Ok((
        member(path, "MANIFEST.json")?,
        member(path, "summary.json")?,
    ))
}
