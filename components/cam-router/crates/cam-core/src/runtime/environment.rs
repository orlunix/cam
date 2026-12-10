//! Process environments are Unix byte strings. Text-only policy lookups must
//! opt into Unicode; execve receives the original bytes, including fallback env.
use cam_json::{UnixText, UnixValue};
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use std::{
    collections::{btree_map, BTreeMap},
    ffi::{OsStr, OsString},
    ops::{Deref, DerefMut, Index},
};

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Environment(BTreeMap<OsString, OsString>);

impl Environment {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn inherited() -> Self {
        Self(std::env::vars_os().collect())
    }

    pub fn from_os(entries: impl IntoIterator<Item = (OsString, OsString)>) -> Self {
        Self(entries.into_iter().collect())
    }

    pub fn get(&self, key: impl AsRef<OsStr>) -> Option<&OsString> {
        self.0.get(key.as_ref())
    }

    pub fn get_str(&self, key: impl AsRef<OsStr>) -> Option<&str> {
        self.get(key).and_then(|value| value.to_str())
    }

    /// Programmatic variable names are validated text; values remain bytes.
    pub fn insert(&mut self, key: String, value: OsString) -> Option<OsString> {
        self.0.insert(key.into(), value)
    }

    pub fn remove(&mut self, key: impl AsRef<OsStr>) -> Option<OsString> {
        self.0.remove(key.as_ref())
    }

    pub fn contains_key(&self, key: impl AsRef<OsStr>) -> bool {
        self.0.contains_key(key.as_ref())
    }
}

impl Deref for Environment {
    type Target = BTreeMap<OsString, OsString>;
    fn deref(&self) -> &Self::Target {
        &self.0
    }
}
impl DerefMut for Environment {
    fn deref_mut(&mut self) -> &mut Self::Target {
        &mut self.0
    }
}
impl Index<&str> for Environment {
    type Output = OsString;
    fn index(&self, key: &str) -> &Self::Output {
        self.get(key).expect("environment variable is missing")
    }
}
impl Extend<(String, String)> for Environment {
    fn extend<I: IntoIterator<Item = (String, String)>>(&mut self, entries: I) {
        self.0.extend(
            entries
                .into_iter()
                .map(|(key, value)| (key.into(), value.into())),
        );
    }
}
impl<'a> IntoIterator for &'a Environment {
    type Item = (&'a OsString, &'a OsString);
    type IntoIter = btree_map::Iter<'a, OsString, OsString>;
    fn into_iter(self) -> Self::IntoIter {
        self.0.iter()
    }
}
impl IntoIterator for Environment {
    type Item = (OsString, OsString);
    type IntoIter = btree_map::IntoIter<OsString, OsString>;
    fn into_iter(self) -> Self::IntoIter {
        self.0.into_iter()
    }
}
impl FromIterator<(String, String)> for Environment {
    fn from_iter<I: IntoIterator<Item = (String, String)>>(entries: I) -> Self {
        Self(
            entries
                .into_iter()
                .map(|(key, value)| (key.into(), value.into()))
                .collect(),
        )
    }
}
impl From<BTreeMap<String, String>> for Environment {
    fn from(entries: BTreeMap<String, String>) -> Self {
        entries.into_iter().collect()
    }
}
impl<const N: usize> From<[(String, String); N]> for Environment {
    fn from(entries: [(String, String); N]) -> Self {
        entries.into_iter().collect()
    }
}
impl Serialize for Environment {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        UnixValue::Object(
            self.0
                .iter()
                .map(|(key, value)| {
                    (
                        UnixText::from_os(key),
                        UnixValue::String(UnixText::from_os(value)),
                    )
                })
                .collect(),
        )
        .serialize(serializer)
    }
}
impl<'de> Deserialize<'de> for Environment {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let value = UnixValue::deserialize(deserializer)?;
        let fields = match value {
            UnixValue::Object(fields) => fields,
            _ => return Err(serde::de::Error::custom("environment must be an object")),
        };
        let mut result = BTreeMap::new();
        for (key, value) in fields {
            let key = key.to_os_string().map_err(serde::de::Error::custom)?;
            let value = value
                .as_text()
                .ok_or_else(|| serde::de::Error::custom("environment value must be a string"))?
                .to_os_string()
                .map_err(serde::de::Error::custom)?;
            result.insert(key, value);
        }
        Ok(Self(result))
    }
}
