//! One effective environment for probes and execution, never global mutation.
use crate::{adapter::Adapter, process, Error, Result};
use serde::Serialize;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::{
    ffi::{OsStr, OsString},
    fs,
    path::{Path, PathBuf},
    time::Duration,
};

mod environment;
pub use environment::Environment;
pub const ENV_MARKER: &str = "__CAMC_NATIVE_ENV_V1__\0";

#[derive(Clone)]
pub struct Runtime {
    pub env: Environment,
    pub source: String,
    pub shell: PathBuf,
    pub warnings: Vec<String>,
}

impl std::fmt::Debug for Runtime {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Runtime")
            .field("source", &self.source)
            .field("shell", &self.shell)
            .field("env_keys", &self.env.keys().collect::<Vec<_>>())
            .field("warnings", &self.warnings)
            .finish()
    }
}

pub fn login_shell(env: &Environment) -> PathBuf {
    if let Some(account) = crate::account::current() {
        if !account.shell.as_os_str().is_empty() && account.shell.exists() {
            return account.shell;
        }
    }
    env.get("SHELL")
        .map(PathBuf::from)
        .filter(|path| path.exists())
        .unwrap_or_else(|| "/bin/sh".into())
}

impl Runtime {
    pub fn explicit(env: Environment, shell: PathBuf) -> Self {
        Self {
            env,
            source: "explicit".into(),
            shell,
            warnings: Vec::new(),
        }
    }
    pub fn inherited() -> Environment {
        Environment::inherited()
    }
    pub fn clean(&mut self) {
        for name in [
            "TMUX",
            "TMUX_PANE",
            "CLAUDECODE",
            "NO_COLOR",
            "NODE_DISABLE_COLORS",
        ] {
            self.env.remove(name);
        }
        self.env
            .insert("SHELL".into(), self.shell.as_os_str().to_owned());
    }
    pub fn home_path(&self, value: &str) -> PathBuf {
        if value == "~" {
            return self
                .env
                .get("HOME")
                .map(PathBuf::from)
                .unwrap_or_else(|| "~".into());
        }
        if let Some(rest) = value.strip_prefix("~/") {
            if let Some(home) = self.env.get("HOME") {
                return Path::new(home).join(rest);
            }
        }
        value.into()
    }

    pub async fn capture(
        inherited: Environment,
        shell: Option<PathBuf>,
        setup: Option<&str>,
        dumper: &Path,
        timeout: Duration,
    ) -> Self {
        let shell = shell.unwrap_or_else(|| login_shell(&inherited));
        let mut capture = shell.clone();
        let base = capture.file_name().and_then(|s| s.to_str()).unwrap_or("");
        if (["csh", "tcsh"].contains(&base) || setup.is_some()) && Path::new("/bin/bash").exists() {
            capture = "/bin/bash".into();
        }
        let command = format!(
            "{}exec {} _env_dump",
            setup.map(|s| format!("{s} && ")).unwrap_or_default(),
            shell_words::quote(&dumper.to_string_lossy())
        );
        let base = capture.file_name().and_then(|s| s.to_str()).unwrap_or("");
        let mut args = Vec::<OsString>::new();
        if ["bash", "zsh", "ksh"].contains(&base) {
            args.push("-l".into());
        }
        args.extend(["-c".into(), command.into()]);
        let output = process::run_with(&capture, &args, Some(&inherited), None, timeout).await;
        let captured = output
            .as_ref()
            .ok()
            .filter(|o| o.success)
            .and_then(|o| {
                let marker = ENV_MARKER.as_bytes();
                o.stdout_bytes
                    .windows(marker.len())
                    .position(|part| part == marker)
                    .map(|at| &o.stdout_bytes[at + marker.len()..])
            })
            .map(|data| {
                Environment::from_os(data.split(|byte| *byte == 0).filter_map(|item| {
                    let at = item.iter().position(|byte| *byte == b'=')?;
                    Some((
                        OsString::from_vec(item[..at].to_vec()),
                        OsString::from_vec(item[at + 1..].to_vec()),
                    ))
                }))
            })
            .filter(|env| env.get("PATH").map(|p| !p.is_empty()).unwrap_or(false));
        let mut result = match captured {
            Some(env) => Self {
                env,
                source: "login_shell".into(),
                shell,
                warnings: Vec::new(),
            },
            None => Self {
                env: inherited,
                source: "current_env_fallback".into(),
                shell,
                warnings: vec!["Login-shell environment capture failed; using current env".into()],
            },
        };
        result.clean();
        result
    }

    pub fn apply_overrides(&mut self, entries: &[String]) -> Result<Vec<String>> {
        self.apply_overrides_os(&entries.iter().map(OsString::from).collect::<Vec<_>>())
    }

    pub fn apply_overrides_text(&mut self, entries: &[cam_json::UnixText]) -> Result<Vec<String>> {
        self.apply_overrides_os(&text_os(entries)?)
    }

    pub fn apply_overrides_os(&mut self, entries: &[OsString]) -> Result<Vec<String>> {
        let reference = regex::bytes::Regex::new(
            r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))",
        )
        .unwrap();
        let mut keys = Vec::new();
        for entry in entries {
            let bytes = entry.as_bytes();
            let at = bytes
                .iter()
                .position(|byte| *byte == b'=')
                .ok_or_else(|| Error::InvalidInput("--tool-env must use NAME=VALUE".into()))?;
            let name = std::str::from_utf8(&bytes[..at])
                .map_err(|_| Error::InvalidInput("Invalid --tool-env name".into()))?;
            if !env_name(name) {
                return Err(Error::InvalidInput(format!(
                    "Invalid --tool-env name: {name}"
                )));
            }
            let value = &bytes[at + 1..];
            if value.contains(&0) {
                return Err(Error::InvalidInput(
                    "--tool-env value may not contain NUL".into(),
                ));
            }
            let mut expanded = Vec::with_capacity(value.len());
            let mut previous = 0;
            for capture in reference.captures_iter(value) {
                let found = capture.get(0).unwrap();
                expanded.extend_from_slice(&value[previous..found.start()]);
                let key = capture
                    .get(1)
                    .or_else(|| capture.get(2))
                    .unwrap()
                    .as_bytes();
                if let Some(value) = self.env.get(std::ffi::OsStr::from_bytes(key)) {
                    expanded.extend_from_slice(value.as_bytes());
                }
                previous = found.end();
            }
            expanded.extend_from_slice(&value[previous..]);
            self.env.insert(name.into(), OsString::from_vec(expanded));
            keys.push(name.into());
        }
        Ok(keys)
    }

    pub fn resolve(&self, name: &str) -> Option<PathBuf> {
        self.resolve_os(OsStr::new(name))
    }
    pub fn resolve_os(&self, name: &OsStr) -> Option<PathBuf> {
        process::executable_in_path(
            name,
            self.env
                .get("PATH")
                .map(|s| s.as_ref())
                .unwrap_or_else(|| "".as_ref()),
        )
        .and_then(|path| absolute(&path).ok())
    }
}

pub fn env_name(value: &str) -> bool {
    !value.is_empty()
        && value.bytes().enumerate().all(|(index, ch)| {
            ch == b'_' || ch.is_ascii_alphabetic() || (index > 0 && ch.is_ascii_digit())
        })
}

/// Python shlex.split(posix=True, comments=False), including its deliberate
/// backslash behavior in double quotes. This is argv parsing, never execution.
pub fn split_words(text: &str) -> Result<Vec<String>> {
    split_words_os(OsStr::new(text))?
        .into_iter()
        .map(|word| {
            word.into_string()
                .map_err(|_| Error::InvalidInput("Invalid UTF-8 shell word".into()))
        })
        .collect()
}

pub fn split_words_os(text: &OsStr) -> Result<Vec<OsString>> {
    let mut result = Vec::new();
    let mut word = Vec::new();
    let mut quote = None;
    let mut started = false;
    let mut chars = text.as_bytes().iter().copied();
    while let Some(ch) = chars.next() {
        match quote {
            Some(b'\'') => {
                if ch == b'\'' {
                    quote = None;
                } else {
                    word.push(ch);
                }
            }
            Some(b'"') => match ch {
                b'"' => quote = None,
                b'\\' => {
                    let next = chars
                        .next()
                        .ok_or_else(|| Error::InvalidInput("No escaped character".into()))?;
                    if next != b'"' && next != b'\\' {
                        word.push(b'\\');
                    }
                    word.push(next);
                }
                _ => word.push(ch),
            },
            _ => match ch {
                b' ' | b'\t' | b'\r' | b'\n' => {
                    if started {
                        result.push(std::mem::take(&mut word));
                        started = false;
                    }
                }
                b'\'' | b'"' => {
                    quote = Some(ch);
                    started = true;
                }
                b'\\' => {
                    word.push(
                        chars
                            .next()
                            .ok_or_else(|| Error::InvalidInput("No escaped character".into()))?,
                    );
                    started = true;
                }
                _ => {
                    word.push(ch);
                    started = true;
                }
            },
        }
    }
    if quote.is_some() {
        return Err(Error::InvalidInput("No closing quotation".into()));
    }
    if started {
        result.push(word);
    }
    if result.iter().any(|s| s.contains(&0)) {
        return Err(Error::InvalidInput("Arguments may not contain NUL".into()));
    }
    Ok(result.into_iter().map(OsString::from_vec).collect())
}

pub fn tool_args(entries: &[String]) -> Result<Vec<String>> {
    let mut result = Vec::new();
    for entry in entries {
        result.extend(split_words(entry)?);
    }
    Ok(result)
}

/// Shell quoting is literal data handling; no payload is evaluated here.
pub fn quote_os(value: &OsStr) -> OsString {
    if let Some(value) = value.to_str() {
        return shell_words::quote(value).into_owned().into();
    }
    let mut result = vec![b'\''];
    for byte in value.as_bytes() {
        if *byte == b'\'' {
            result.extend_from_slice(b"'\\''");
        } else {
            result.push(*byte);
        }
    }
    result.push(b'\'');
    OsString::from_vec(result)
}
pub fn command_line<S: AsRef<OsStr>>(argv: &[S]) -> OsString {
    let mut result = OsString::new();
    for (index, arg) in argv.iter().enumerate() {
        if index > 0 {
            result.push(" ");
        }
        result.push(quote_os(arg.as_ref()));
    }
    result
}
pub fn tool_args_text(entries: &[cam_json::UnixText]) -> Result<Vec<OsString>> {
    let mut result = Vec::new();
    for entry in entries {
        let text = entry.to_os_string().map_err(|_| {
            Error::InvalidInput("Argument contains a surrogate that is not a Unix byte".into())
        })?;
        result.extend(split_words_os(&text)?);
    }
    Ok(result)
}
pub fn text_os(entries: &[cam_json::UnixText]) -> Result<Vec<OsString>> {
    entries
        .iter()
        .map(|s| {
            s.to_os_string()
                .map_err(|_| Error::InvalidInput("Launch value is not a Unix string".into()))
        })
        .collect()
}

pub fn absolute(path: &Path) -> Result<PathBuf> {
    let path = if path.is_absolute() {
        path.to_owned()
    } else {
        std::env::current_dir()
            .map_err(|e| crate::io_error(path, e))?
            .join(path)
    };
    let mut normalized = PathBuf::new();
    for part in path.components() {
        match part {
            std::path::Component::ParentDir => {
                normalized.pop();
            }
            std::path::Component::CurDir => (),
            part => normalized.push(part.as_os_str()),
        }
    }
    Ok(normalized)
}

pub fn golden_paths(tool: &str) -> &'static [&'static str] {
    match tool {
        "claude" => &[
            "/opt/ai-tools/anthropic-ai/claude/latest/claude",
            "/opt/ai-tools/anthropic-ai/claude/stable/claude",
            "/opt/cam/shared/tools/claude-code/bin/claude",
        ],
        "codex" => &[
            "/opt/ai-tools/openai/codex/latest/bin/codex",
            "/opt/ai-tools/openai/codex/stable/bin/codex",
            "/opt/cam/shared/tools/codex/bin/codex",
            "~/.local/bin/codex",
        ],
        "cursor" => &[
            "/opt/ai-tools/cursor/cursor-cli/latest/bin/cursor-agent",
            "/opt/cam/shared/tools/cursor/cursor-cli/latest/bin/cursor-agent",
        ],
        "pi" => &[
            "/opt/ai-tools/earendil-works/pi-coding-agent/latest/bin/pi",
            "/opt/ai-tools/earendil-works/pi-coding-agent/stable/bin/pi",
        ],
        _ => &[],
    }
}

pub fn aliases(tool: &str) -> Vec<&str> {
    if tool == "cursor" {
        vec!["cursor-agent", "agent"]
    } else {
        vec![tool]
    }
}

#[derive(Clone, Debug, Serialize)]
pub struct Resolution {
    pub tool: cam_json::UnixText,
    pub bin: Option<cam_json::UnixPath>,
    pub source: String,
    pub warnings: Vec<String>,
}
pub fn resolve_tool(
    runtime: &Runtime,
    tool: &str,
    configured: Option<&str>,
    env_only: bool,
    tool_dir: Option<&Path>,
) -> Result<Resolution> {
    resolve_tool_os(
        runtime,
        OsStr::new(tool),
        configured.map(OsStr::new),
        env_only,
        tool_dir,
    )
}
pub fn resolve_tool_os(
    runtime: &Runtime,
    tool: &OsStr,
    configured: Option<&OsStr>,
    env_only: bool,
    tool_dir: Option<&Path>,
) -> Result<Resolution> {
    let aliases = tool
        .to_str()
        .map(|tool| {
            self::aliases(tool)
                .into_iter()
                .map(OsString::from)
                .collect::<Vec<_>>()
        })
        .unwrap_or_else(|| vec![tool.to_owned()]);
    let mut result = Resolution {
        tool: cam_json::UnixText::from_os(tool),
        bin: None,
        source: "missing".into(),
        warnings: Vec::new(),
    };
    if let Some(directory) = tool_dir {
        if !directory.is_absolute() || !directory.is_dir() {
            return Err(Error::InvalidInput(
                "--tool-dir must be an absolute directory".into(),
            ));
        }
        for alias in &aliases {
            let path = directory.join(alias);
            if process::executable(&path) {
                result.bin = Some(path.into());
                result.source = "tool-dir".into();
                return Ok(result);
            }
        }
        result.warnings.push(
            "Tool not found in --tool-dir; falling back to configured/PATH resolution".into(),
        );
    }
    if let Some(configured) = configured.filter(|v| !v.is_empty()) {
        if Path::new(configured).is_absolute() && !env_only {
            if process::executable(Path::new(configured)) {
                result.bin = Some(Path::new(configured).into());
                result.source = "configured".into();
                return Ok(result);
            }
            result
                .warnings
                .push("Configured tool path is not executable; falling back to golden/PATH".into());
        } else if !Path::new(configured).is_absolute()
            && !aliases.iter().any(|alias| alias.as_os_str() == configured)
        {
            if let Some(path) = runtime.resolve_os(configured) {
                result.bin = Some(path.into());
                result.source = if env_only { "env-forced" } else { "env" }.into();
                return Ok(result);
            }
        }
    }
    if !env_only {
        for path in tool.to_str().map(golden_paths).unwrap_or(&[]) {
            let path = runtime.home_path(path);
            if process::executable(&path) {
                result.bin = Some(path.into());
                result.source = "golden".into();
                return Ok(result);
            }
        }
    }
    for alias in &aliases {
        if let Some(path) = runtime.resolve_os(alias) {
            result.bin = Some(path.into());
            result.source = if env_only { "env-forced" } else { "env" }.into();
            return Ok(result);
        }
    }
    Ok(result)
}

#[derive(Debug, Serialize)]
pub struct Readiness {
    pub issues: Vec<(String, String)>,
    pub resolved: cam_json::UnixValue,
}
impl Readiness {
    pub fn failed(&self) -> bool {
        self.issues.iter().any(|(level, _)| level == "error")
    }
}

pub async fn terminal_readiness(runtime: &Runtime) -> Result<Readiness> {
    let mut issues = runtime
        .warnings
        .iter()
        .map(|s| ("warn".into(), s.clone()))
        .collect::<Vec<_>>();
    let tmux = runtime.resolve("tmux").or_else(|| {
        process::executable(Path::new("/bin/tmux")).then(|| PathBuf::from("/bin/tmux"))
    });
    if let Some(tmux) = &tmux {
        let probe = process::run_with(
            tmux,
            &["-V".into()],
            Some(&runtime.env),
            None,
            Duration::from_secs(3),
        )
        .await;
        let regex = regex::Regex::new(r"(\d+)\.(\d+)").unwrap();
        let version = probe.ok().filter(|p| p.success).and_then(|p| {
            regex.captures(&p.stdout).map(|m| {
                (
                    m[1].parse::<u32>().unwrap_or(0),
                    m[2].parse::<u32>().unwrap_or(0),
                )
            })
        });
        if version.map(|v| v < (2, 4)).unwrap_or(true) {
            issues.push(("error".into(), "Cannot verify tmux >= 2.4".into()));
        }
    } else {
        issues.push(("error".into(), "tmux not found".into()));
    }
    Ok(Readiness {
        issues,
        resolved: cam_json::unix_json!({"tmux":tmux.map(cam_json::UnixPath::from)}),
    })
}

pub async fn readiness(
    runtime: &Runtime,
    adapter: &Adapter,
    env_only: bool,
    tool_dir: Option<&Path>,
) -> Result<Readiness> {
    let command = crate::adapter::strings(adapter.data["launch"].get("command"));
    let binary = Adapter::binary_index(&command)
        .and_then(|index| command.get(index))
        .map(String::as_str);
    let configured = binary
        .filter(|p| Path::new(p).is_absolute())
        .or_else(|| adapter.data["readiness"]["binary"].as_str())
        .or(binary);
    readiness_for(
        runtime,
        adapter,
        OsStr::new(&adapter.tool),
        configured.map(OsStr::new),
        env_only,
        tool_dir,
    )
    .await
}
pub async fn readiness_for(
    runtime: &Runtime,
    adapter: &Adapter,
    tool: &OsStr,
    configured: Option<&OsStr>,
    env_only: bool,
    tool_dir: Option<&Path>,
) -> Result<Readiness> {
    let base = terminal_readiness(runtime).await?;
    let mut issues = base.issues;
    let tmux = base.resolved["tmux"].clone();
    let resolution = resolve_tool_os(runtime, tool, configured, env_only, tool_dir)?;
    if let Some(binary) = &resolution.bin {
        if adapter.known() || adapter.data["readiness"].is_object() {
            let mut args = crate::adapter::strings(adapter.data["readiness"].get("version_args"));
            if args.is_empty() {
                args.push("--version".into());
            }
            let args = args.into_iter().map(Into::into).collect::<Vec<_>>();
            let timeout = adapter
                .number("readiness", "version_timeout", 5.0)
                .clamp(0.1, 120.0);
            if !process::run_with(
                binary,
                &args,
                Some(&runtime.env),
                None,
                Duration::from_secs_f64(timeout),
            )
            .await
            .map(|p| p.success)
            .unwrap_or(false)
            {
                issues.push((
                    "error".into(),
                    "Tool version probe failed; executable cannot run in this environment".into(),
                ));
            }
        }
    } else {
        issues.push(("error".into(), format!("Tool '{}' not found", adapter.tool)));
    }
    for file in adapter.data["readiness"]["required_files"]
        .as_array()
        .into_iter()
        .flatten()
    {
        if let Some(path) = file["path"].as_str() {
            let path = runtime.home_path(path);
            if fs::File::open(&path).is_err() {
                issues.push((
                    "error".into(),
                    format!(
                        "{} auth file missing or unreadable: {}",
                        adapter.tool,
                        path.display()
                    ),
                ));
            }
        }
    }
    let optional_files = adapter.data["readiness"]["optional_files"].as_array();
    let optional_env = adapter.data["readiness"]["optional_env"].as_array();
    let configured_optional = optional_files.map(|v| !v.is_empty()).unwrap_or(false)
        || optional_env.map(|v| !v.is_empty()).unwrap_or(false);
    let any = optional_files
        .into_iter()
        .flatten()
        .filter_map(|v| v["path"].as_str())
        .any(|p| fs::File::open(runtime.home_path(p)).is_ok())
        || optional_env
            .into_iter()
            .flatten()
            .filter_map(|v| v["name"].as_str())
            .any(|name| {
                runtime
                    .env
                    .get(name)
                    .map(|v| !v.is_empty())
                    .unwrap_or(false)
            });
    if configured_optional && !any {
        issues.push((
            "warn".into(),
            "No optional auth/config source found; auth is not verified".into(),
        ));
    }
    Ok(Readiness {
        issues,
        resolved: cam_json::unix_json!({"tmux":tmux,"tool":resolution.bin,"tool_resolution":resolution,"readiness_source":if adapter.data["readiness"].is_object() {"adapter"} else {"fallback"}}),
    })
}
