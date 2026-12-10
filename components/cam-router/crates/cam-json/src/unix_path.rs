//! Filesystem paths represented as ordinary Python-compatible JSON strings.
use crate::UnixText;
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use std::{
    ops::Deref,
    path::{Path, PathBuf},
};

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct UnixPath(PathBuf);
impl UnixPath {
    pub fn is_empty(&self) -> bool {
        self.0.as_os_str().is_empty()
    }
    pub fn as_path(&self) -> &Path {
        &self.0
    }
    pub fn as_str(&self) -> Option<&str> {
        self.0.to_str()
    }
    pub fn into_path_buf(self) -> PathBuf {
        self.0
    }
}
impl From<PathBuf> for UnixPath {
    fn from(path: PathBuf) -> Self {
        Self(path)
    }
}
impl From<&Path> for UnixPath {
    fn from(path: &Path) -> Self {
        Self(path.to_owned())
    }
}
impl From<&str> for UnixPath {
    fn from(path: &str) -> Self {
        Self(path.into())
    }
}
impl From<String> for UnixPath {
    fn from(path: String) -> Self {
        Self(path.into())
    }
}
impl Deref for UnixPath {
    type Target = Path;
    fn deref(&self) -> &Path {
        &self.0
    }
}
impl AsRef<Path> for UnixPath {
    fn as_ref(&self) -> &Path {
        &self.0
    }
}
impl Serialize for UnixPath {
    fn serialize<S: Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
        UnixText::from_os(self.0.as_os_str()).serialize(s)
    }
}
impl<'de> Deserialize<'de> for UnixPath {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        UnixText::deserialize(d)?
            .to_os_string()
            .map(|s| Self(s.into()))
            .map_err(|_| {
                serde::de::Error::custom("Path contains a surrogate that is not a Unix byte")
            })
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use std::{ffi::OsStr, os::unix::ffi::OsStrExt};
    #[test]
    fn path_json_keeps_filesystem_bytes_and_the_existing_string_schema() {
        let path = UnixPath::from(Path::new(OsStr::from_bytes(b"/tmp/work-\xff")));
        let encoded = serde_json::to_string(&path).unwrap();
        assert_eq!(encoded, "\"/tmp/work-\\udcff\"");
        assert_eq!(serde_json::from_str::<UnixPath>(&encoded).unwrap(), path);
        assert_eq!(
            serde_json::to_string(&UnixPath::from("/tmp/work")).unwrap(),
            "\"/tmp/work\""
        );
    }
    #[test]
    fn non_filesystem_surrogates_and_wrong_path_types_are_rejected() {
        for text in [r#""/tmp/\ud800""#, r#"null"#, r#"{"Unix":[255]}"#] {
            assert!(serde_json::from_str::<UnixPath>(text).is_err());
        }
    }
}
