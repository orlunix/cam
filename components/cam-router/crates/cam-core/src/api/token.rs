use crate::{io_error, paths::CamPaths, Result};
use std::{
    fmt, fs,
    path::{Path, PathBuf},
};

pub struct Token {
    value: String,
    pub source: String,
}
impl Token {
    pub fn expose(&self) -> &str {
        &self.value
    }
    pub fn is_empty(&self) -> bool {
        self.value.is_empty()
    }
}
impl fmt::Debug for Token {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Token")
            .field("source", &self.source)
            .finish_non_exhaustive()
    }
}
fn found(value: String, source: String) -> Token {
    Token { value, source }
}
fn normalize(key: &str) -> String {
    let key = key.trim().to_lowercase();
    let mut result = String::new();
    let mut separator = false;
    for ch in key.chars() {
        if ch == '-' || ch.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&ch) {
            if !separator {
                result.push('_');
            }
            separator = true;
        } else {
            result.push(ch);
            separator = false;
        }
    }
    result
}

/// API credentials are textual. A selected non-Unicode value is an error,
/// never a missing variable that could unexpectedly select another credential.
pub trait Variables {
    fn credential(&self, name: &str, normalized: bool) -> Result<Option<(String, String)>>;
}
fn matches(key: &str, name: &str, normalized: bool) -> bool {
    if normalized {
        normalize(key) == normalize(name)
    } else {
        key == name
    }
}
impl Variables for [(String, String)] {
    fn credential(&self, name: &str, normalized: bool) -> Result<Option<(String, String)>> {
        Ok(self
            .iter()
            .find(|(key, _)| matches(key, name, normalized))
            .cloned())
    }
}
impl Variables for Vec<(String, String)> {
    fn credential(&self, name: &str, normalized: bool) -> Result<Option<(String, String)>> {
        self.as_slice().credential(name, normalized)
    }
}
impl<const N: usize> Variables for [(String, String); N] {
    fn credential(&self, name: &str, normalized: bool) -> Result<Option<(String, String)>> {
        self.as_slice().credential(name, normalized)
    }
}
fn os_credential<'a>(
    entries: impl Iterator<Item = (&'a std::ffi::OsString, &'a std::ffi::OsString)>,
    name: &str,
    normalized: bool,
) -> Result<Option<(String, String)>> {
    for (key, value) in entries {
        let key = match key.to_str() {
            Some(key) => key,
            None => continue,
        };
        if matches(key, name, normalized) {
            let value = value.to_str().ok_or_else(|| {
                crate::Error::InvalidInput(format!(
                    "API credential environment variable {name} is not UTF-8"
                ))
            })?;
            return Ok(Some((key.to_owned(), value.to_owned())));
        }
    }
    Ok(None)
}
impl Variables for crate::runtime::Environment {
    fn credential(&self, name: &str, normalized: bool) -> Result<Option<(String, String)>> {
        os_credential(self.iter(), name, normalized)
    }
}
/// Direct CLI checks retain the process environment's original iteration order.
pub struct ProcessVariables(Vec<(std::ffi::OsString, std::ffi::OsString)>);
impl ProcessVariables {
    pub fn inherited() -> Self {
        Self(std::env::vars_os().collect())
    }
}
impl Variables for ProcessVariables {
    fn credential(&self, name: &str, normalized: bool) -> Result<Option<(String, String)>> {
        os_credential(
            self.0.iter().map(|(key, value)| (key, value)),
            name,
            normalized,
        )
    }
}
fn strip(value: &str) -> String {
    value
        .trim()
        .trim_matches(|ch| ch == '\'' || ch == '"')
        .into()
}
fn expand(paths: &CamPaths, path: &str) -> PathBuf {
    if path == "~" {
        paths.home.clone()
    } else if let Some(tail) = path.strip_prefix("~/") {
        paths.home.join(tail)
    } else {
        path.into()
    }
}
fn read(path: &Path, separator: char) -> Result<Vec<(String, String)>> {
    if !path.is_file() {
        return Ok(Vec::new());
    }
    let content = fs::read_to_string(path).map_err(|e| io_error(path, e))?;
    let mut pairs: Vec<(String, String)> = Vec::new();
    for raw in content.lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let line = line
            .strip_prefix("export ")
            .map(str::trim_start)
            .unwrap_or(line);
        if let Some((key, value)) = line.split_once(separator) {
            let key = key.trim();
            let value = strip(value);
            if !key.is_empty() && !value.is_empty() {
                if let Some(pair) = pairs.iter_mut().find(|(old, _)| old == key) {
                    pair.1 = value;
                } else {
                    pairs.push((key.into(), value));
                }
            }
        }
    }
    Ok(pairs)
}
fn lookup(pairs: &[(String, String)], label: &str, candidates: &[String]) -> Option<Token> {
    for candidate in candidates.iter().filter(|s| !s.is_empty()) {
        if let Some((key, value)) = pairs
            .iter()
            .find(|(key, _)| normalize(key) == normalize(candidate))
        {
            let value = strip(value);
            if !value.is_empty() {
                return Some(found(value, format!("{label}:{key}")));
            }
        }
    }
    None
}
pub fn resolve<E: Variables + ?Sized>(
    paths: &CamPaths,
    env: &E,
    auth_key: &str,
    env_names: &[String],
    cli: Option<&str>,
    token_file: Option<&str>,
    token_key: Option<&str>,
) -> Result<Token> {
    if let Some(value) = cli.filter(|s| !s.is_empty()) {
        return Ok(found(value.trim().into(), "cli".into()));
    }
    let mut names = env_names.to_vec();
    let auth = normalize(auth_key);
    if !auth.is_empty() && !names.iter().any(|name| normalize(name) == auth) {
        names.push(auth_key.into());
    }
    for name in &names {
        if let Some((_, value)) = env.credential(name, false)? {
            if !value.trim().is_empty() {
                return Ok(found(value.trim().into(), format!("env:{name}")));
            }
        }
    }
    // Unlike file values, environment values retain literal quote characters.
    for candidate in names
        .iter()
        .chain(std::iter::once(&auth_key.to_owned()))
        .filter(|s| !s.is_empty())
    {
        if let Some((key, value)) = env.credential(candidate, true)? {
            if !value.trim().is_empty() {
                return Ok(found(value.trim().into(), format!("env:{key}")));
            }
        }
    }
    if let Some(path) = token_file.filter(|s| !s.is_empty()) {
        let path = expand(paths, path);
        let suffix = path
            .extension()
            .and_then(|s| s.to_str())
            .unwrap_or("")
            .to_lowercase();
        let mut candidates = vec![token_key
            .filter(|s| !s.is_empty())
            .unwrap_or(auth_key)
            .into()];
        if token_key.filter(|s| !s.is_empty()).is_some() {
            candidates.push(auth_key.into());
        }
        candidates.extend(names.clone());
        if let Some(token) = lookup(
            &read(
                &path,
                if ["yaml", "yml"].contains(&suffix.as_str()) {
                    ':'
                } else {
                    '='
                },
            )?,
            path.file_name().and_then(|s| s.to_str()).unwrap_or(""),
            &candidates,
        ) {
            return Ok(token);
        }
    }
    let mut candidates = Vec::new();
    let mut seen = std::collections::BTreeSet::new();
    for name in &names {
        let key = normalize(name);
        if !key.is_empty() && seen.insert(key) {
            candidates.push(name.clone());
        }
    }
    if !auth.is_empty() && !seen.contains(&auth) {
        candidates.push(auth_key.into());
    }
    for (path, label, separator) in [
        (paths.cam_dir.join("token.env"), "token.env", '='),
        (
            paths.cam_dir.join("inference-hub.env"),
            "inference-hub.env",
            '=',
        ),
        (paths.home.join(".my_tokens.yaml"), "my_tokens.yaml", ':'),
    ] {
        if let Some(token) = lookup(&read(&path, separator)?, label, &candidates) {
            return Ok(token);
        }
    }
    Ok(found(String::new(), "none".into()))
}
