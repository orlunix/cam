//! Embedded TOML policy, optional user overrides and literal tool argv.
use crate::{Error, Result};
use fancy_regex::Regex;
use serde_json::{json, Value};
use std::{
    ffi::{OsStr, OsString},
    fs,
    os::unix::ffi::OsStrExt,
    path::Path,
};

include!(concat!(env!("OUT_DIR"), "/adapter_assets.rs"));

#[derive(Debug)]
pub struct Pattern {
    pub source: String,
    compiled: Regex,
}
impl Pattern {
    pub fn new(source: &str, flags: &[String]) -> Result<Self> {
        let mut modes = String::new();
        for (name, mode) in [("IGNORECASE", 'i'), ("MULTILINE", 'm'), ("DOTALL", 's')] {
            if flags.iter().any(|v| v.eq_ignore_ascii_case(name)) {
                modes.push(mode);
            }
        }
        let expression = if modes.is_empty() {
            source.replace(r"\Z", r"\z")
        } else {
            format!("(?{modes}:{})", source.replace(r"\Z", r"\z"))
        };
        let compiled = Regex::new(&expression)
            .map_err(|_| Error::InvalidInput("Invalid adapter regex".into()))?;
        Ok(Self {
            source: source.into(),
            compiled,
        })
    }
    pub fn matches(&self, text: &str) -> bool {
        self.compiled.is_match(text).unwrap_or(false)
    }
}

#[derive(Debug)]
pub struct ConfirmRule {
    pub pattern: Pattern,
    pub response: String,
    pub enter: bool,
}

#[derive(Debug)]
pub struct Adapter {
    pub tool: String,
    pub data: Value,
    pub ready: Option<Pattern>,
    pub busy: Option<Pattern>,
    pub done: Option<Pattern>,
    pub confirm: Vec<ConfirmRule>,
    pub warnings: Vec<String>,
}

pub fn strings(value: Option<&Value>) -> Vec<String> {
    value
        .and_then(|value| value.as_array())
        .map(|items| {
            items
                .iter()
                .filter_map(|value| value.as_str())
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default()
}

/// Saved Unix launch values must never be silently filtered as non-strings.
pub fn os_strings(value: Option<&cam_json::UnixValue>) -> Result<Vec<std::ffi::OsString>> {
    value
        .and_then(|v| v.as_array())
        .into_iter()
        .flatten()
        .filter_map(|v| v.as_text())
        .map(|v| {
            v.to_os_string().map_err(|_| {
                Error::InvalidInput(
                    "Saved launch string contains a surrogate that is not a Unix byte".into(),
                )
            })
        })
        .collect()
}
pub fn saved_strings(value: Option<&cam_json::UnixValue>) -> Result<Vec<String>> {
    os_strings(value)?
        .into_iter()
        .map(|v| {
            v.into_string().map_err(|_| {
                Error::InvalidInput("Saved launch option requires the Unix-byte launch path".into())
            })
        })
        .collect()
}

fn pattern(data: &Value, section: &str, key: &str, flag_key: &str) -> Result<Option<Pattern>> {
    data[section][key]
        .as_str()
        .filter(|s| !s.is_empty())
        .map(|s| Pattern::new(s, &strings(data[section].get(flag_key))))
        .transpose()
}

pub fn parse(text: &str) -> Result<Value> {
    let data: toml::Value =
        toml::from_str(text).map_err(|_| Error::InvalidInput("Invalid adapter TOML".into()))?;
    serde_json::to_value(data)
        .map_err(|_| Error::InvalidInput("Unsupported adapter TOML value".into()))
}

pub fn merge(base: &mut Value, extra: Value) {
    match (base, extra) {
        (Value::Object(base), Value::Object(extra)) => {
            for (key, value) in extra {
                if key == "confirm"
                    && value.is_array()
                    && base
                        .get(&key)
                        .map(|value| value.is_array())
                        .unwrap_or(false)
                {
                    base.get_mut(&key)
                        .unwrap()
                        .as_array_mut()
                        .unwrap()
                        .extend(value.as_array().unwrap().iter().cloned());
                } else if let Some(previous) = base.get_mut(&key) {
                    merge(previous, value);
                } else {
                    base.insert(key, value);
                }
            }
        }
        (base, extra) => *base = extra,
    }
}

fn retired_confirm(tool: &str, source: &str) -> bool {
    if tool == "codex" && source == r"^›\s+1\.\s*Yes.*$" {
        return true;
    }
    let expressions: &[&str] = match tool {
        "claude" => &[
            "trust this folder",
            "Do you want to proceed",
            "Allow once",
            "Allow always",
        ],
        "codex" => &[
            "Yes, allow Codex to work in this folder",
            "Do you trust the contents of this directory",
            "retry without sandbox",
            "Press enter to confirm or esc to cancel",
        ],
        "cursor" => &[
            "Trust this workspace",
            r"Run\s*\(once\)",
            r"Run\s*\(always\)",
        ],
        _ => &[],
    };
    expressions.iter().any(|p| {
        regex::RegexBuilder::new(p)
            .case_insensitive(true)
            .build()
            .map(|re| re.is_match(source))
            .unwrap_or(false)
    })
}

impl Adapter {
    pub fn load(tool: &str, directory: &Path, boot: bool) -> Result<Option<Self>> {
        let file = format!("{tool}{}.toml", if boot { ".boot" } else { "" });
        let embedded = ADAPTER_ASSETS
            .iter()
            .find(|(name, _)| *name == file)
            .map(|(_, text)| *text);
        let mut data = match embedded {
            Some(text) => parse(text)?,
            None if boot => return Ok(None),
            None => {
                json!({"adapter":{"config_dir":".agents"},"launch":{"command":[tool],"prompt_after_launch":false}})
            }
        };
        let mut warnings = Vec::new();
        // Unknown PATH tools retain the generic adapter; their names can be
        // paths and must never become config-file traversal.
        if embedded.is_some() {
            match fs::read_to_string(directory.join(&file)) {
                Ok(text) => match parse(&text) {
                    Ok(mut external) => {
                        if !boot {
                            if let Some(rules) = external
                                .get_mut("confirm")
                                .and_then(|value| value.as_array_mut())
                            {
                                rules.retain(|rule| {
                                    !retired_confirm(tool, rule["pattern"].as_str().unwrap_or(""))
                                });
                            }
                        }
                        merge(&mut data, external);
                    }
                    Err(_) => warnings.push(format!(
                        "Failed to load external {file}; embedded policy retained"
                    )),
                },
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => (),
                Err(_) => warnings.push(format!(
                    "Failed to read external {file}; embedded policy retained"
                )),
            }
        }
        if !boot && tool == "codex" {
            if let Some(ready) = data["launch"]["ready_pattern"]
                .as_str()
                .filter(|s| !s.is_empty() && !s.contains('›'))
            {
                let _ = ready;
                data["launch"]["ready_pattern"] = json!(r"^\s*[❯›>]");
                let mut flags = strings(data["launch"].get("ready_flags"));
                if !flags.iter().any(|v| v == "MULTILINE") {
                    flags.push("MULTILINE".into());
                }
                data["launch"]["ready_flags"] = json!(flags);
            }
        }
        Self::from_data(tool, data, warnings).map(Some)
    }

    pub fn from_data(tool: &str, data: Value, warnings: Vec<String>) -> Result<Self> {
        let ready = pattern(&data, "launch", "ready_pattern", "ready_flags")?;
        let busy = pattern(&data, "monitor", "busy_pattern", "busy_flags")?;
        let done = pattern(&data, "monitor", "done_pattern", "done_flags")?;
        let mut confirm = Vec::new();
        for rule in data["confirm"].as_array().into_iter().flatten() {
            let source = rule["pattern"].as_str().ok_or_else(|| {
                Error::InvalidInput("Confirmation rule requires a pattern".into())
            })?;
            confirm.push(ConfirmRule {
                pattern: Pattern::new(source, &strings(rule.get("flags")))?,
                response: rule["response"].as_str().unwrap_or("").into(),
                enter: rule["send_enter"].as_bool().unwrap_or(true),
            });
        }
        Ok(Self {
            tool: tool.into(),
            data,
            ready,
            busy,
            done,
            confirm,
            warnings,
        })
    }

    pub fn known(&self) -> bool {
        ["claude", "codex", "cursor", "pi"].contains(&self.tool.as_str())
    }
    pub fn config_dir(&self) -> &str {
        self.data["adapter"]["config_dir"]
            .as_str()
            .filter(|s| !s.is_empty())
            .unwrap_or(".agents")
    }
    pub fn number(&self, section: &str, key: &str, default: f64) -> f64 {
        self.data[section][key].as_f64().unwrap_or(default)
    }
    pub fn boolean(&self, section: &str, key: &str, default: bool) -> bool {
        self.data[section][key].as_bool().unwrap_or(default)
    }
    pub fn binary_index<S: AsRef<OsStr>>(argv: &[S]) -> Option<usize> {
        let mut index = 0;
        if argv.first().map(|s| s.as_ref()) == Some(OsStr::new("env")) {
            index = 1;
            while index < argv.len()
                && argv[index].as_ref().as_bytes().contains(&b'=')
                && !argv[index].as_ref().as_bytes().starts_with(b"-")
            {
                index += 1;
            }
        }
        (index < argv.len()).then_some(index)
    }

    pub fn command(
        &self,
        prompt: &str,
        path: &Path,
        managed: bool,
        extra: &[String],
    ) -> Result<Vec<String>> {
        let extra = extra.iter().map(OsString::from).collect::<Vec<_>>();
        self.command_os(prompt, path, managed, &extra)?
            .into_iter()
            .map(|s| {
                s.into_string()
                    .map_err(|_| Error::InvalidInput("Command requires Unix argv".into()))
            })
            .collect()
    }
    pub fn command_os<P: AsRef<OsStr>>(
        &self,
        prompt: P,
        path: &Path,
        managed: bool,
        extra: &[OsString],
    ) -> Result<Vec<OsString>> {
        let prompt = prompt.as_ref();
        let mut argv = strings(self.data["launch"].get("command"))
            .into_iter()
            .map(|token| {
                for (name, value) in [("{prompt}", prompt), ("{path}", path.as_os_str())] {
                    if token.contains(name) {
                        let mut result = OsString::new();
                        for (index, part) in token.split(name).enumerate() {
                            if index > 0 {
                                result.push(value);
                            }
                            result.push(part);
                        }
                        return result;
                    }
                }
                token.into()
            })
            .collect::<Vec<OsString>>();
        if self.boolean("launch", "trust_workspace", false) {
            argv.extend(["-c".into(), workspace_trust(path)?.into()]);
        }
        if self.boolean("launch", "auto_permission_mode", false) {
            let index = Self::binary_index(&argv).unwrap_or(0) + 1;
            argv.splice(index..index, ["--permission-mode".into(), "auto".into()]);
        }
        if managed {
            if let Some(index) = argv
                .windows(2)
                .position(|a| a[0] == "--permission-mode" && a[1] == "auto")
            {
                argv.drain(index..index + 2);
            }
            for arg in strings(self.data["launch"].get("launcher_autorun_args")) {
                let arg = OsString::from(arg);
                if !argv.contains(&arg) && !extra.contains(&arg) {
                    argv.push(arg);
                }
            }
        }
        argv.extend_from_slice(extra);
        Ok(argv)
    }
}

pub fn workspace_trust(path: &Path) -> Result<String> {
    let path = fs::canonicalize(path).map_err(|e| crate::io_error(path, e))?;
    let mut root = path.as_path();
    loop {
        if root.join(".git").exists() {
            break;
        }
        match root.parent() {
            Some(parent) => root = parent,
            None => {
                root = &path;
                break;
            }
        }
    }
    let mut paths = vec![root];
    if root != path {
        paths.push(&path);
    }
    let entries = paths
        .iter()
        .map(|p| {
            format!(
                "{}={{trust_level=\"trusted\"}}",
                crate::legacy_json::encode(&cam_json::UnixText::from_os(p.as_os_str()))
            )
        })
        .collect::<Vec<_>>();
    Ok(format!("projects={{{}}}", entries.join(",")))
}
