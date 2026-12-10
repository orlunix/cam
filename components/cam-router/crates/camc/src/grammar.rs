//! Declarative CLI compatibility grammar. The contract is generated from the
//! Python reference at development time, never by starting Python at runtime.
use clap::{Arg, ArgAction, ArgGroup, Command};
use serde::Deserialize;
use serde_json::Value;
use std::{
    ffi::{OsStr, OsString},
    os::unix::ffi::OsStrExt,
};

#[derive(Debug, Deserialize)]
pub struct Contract {
    pub schema_version: u32,
    pub parser: CommandSpec,
    pub internal_entrypoints: Vec<String>,
    pub preparse: Vec<String>,
    pub retired: Vec<String>,
}

#[derive(Debug, Deserialize)]
pub struct CommandSpec {
    pub name: String,
    pub aliases: Vec<String>,
    pub summary: Option<String>,
    pub hidden: bool,
    pub description: Option<String>,
    pub arguments: Vec<ArgumentSpec>,
    pub groups: Vec<GroupSpec>,
    pub commands: Vec<CommandSpec>,
    pub subcommand_dest: Option<String>,
}

#[derive(Debug, Deserialize)]
pub struct GroupSpec {
    pub required: bool,
    pub arguments: Vec<String>,
}

#[derive(Debug, Deserialize)]
pub struct ArgumentSpec {
    pub dest: String,
    pub options: Vec<String>,
    pub action: String,
    pub nargs: Value,
    pub required: bool,
    pub default: Value,
    pub suppress_default: bool,
    pub choices: Option<Vec<Value>>,
    #[serde(rename = "type")]
    pub value_type: Option<String>,
    pub metavar: Option<Value>,
    pub hidden: bool,
    pub help: Option<String>,
}

pub fn contract() -> Contract {
    serde_json::from_str(include_str!("../contract/cli.json"))
        .expect("checked-in CLI contract must deserialize")
}

pub fn parser() -> Command {
    command(&contract().parser)
}

pub fn parse<S: AsRef<OsStr>>(argv: &[S]) -> Result<clap::ArgMatches, clap::Error> {
    let contract = contract();
    check_option_typos_for(argv, &contract.parser)?;
    command(&contract.parser).try_get_matches_from(option_values(argv, &contract.parser))
}

/// argparse treats unknown option-looking tokens containing a space, and
/// negative numeric tokens, as values. Protect only those values with `=`;
/// allowing arbitrary hyphen values would swallow real flags on missing input.
fn option_values<S: AsRef<OsStr>>(argv: &[S], root: &CommandSpec) -> Vec<OsString> {
    fn recognized<'a>(key: &str, spec: &'a CommandSpec) -> Option<&'a ArgumentSpec> {
        spec.arguments
            .iter()
            .find(|arg| arg.options.iter().any(|option| option == key))
            .or_else(|| {
                key.starts_with("--")
                    .then(|| {
                        spec.arguments
                            .iter()
                            .find(|arg| arg.options.iter().any(|option| option.starts_with(key)))
                    })
                    .flatten()
            })
    }
    fn looks_optional(token: &OsStr, spec: &CommandSpec) -> bool {
        let Some(key) = option_key(token) else { return false; };
        if key == "--help" || key == "-h" || recognized(key, spec).is_some() {
            return true;
        }
        if key.starts_with("--") {
            return "--help".starts_with(key);
        }
        if key.starts_with('-') {
            let short = key.chars().take(2).collect::<String>();
            return short == "-h" || spec.arguments.iter().any(|a| a.options.contains(&short));
        }
        false
    }
    let mut result = Vec::<OsString>::with_capacity(argv.len());
    let mut spec = root;
    let mut pending = false;
    for (index, token) in argv.iter().enumerate() {
        let token = token.as_ref();
        if index == 0 {
            result.push(token.to_owned());
            continue;
        }
        if token == "--" {
            result.extend(argv[index..].iter().map(|s| s.as_ref().to_owned()));
            break;
        }
        if pending {
            pending = false;
            if !looks_optional(token, spec) {
                static NEGATIVE: std::sync::OnceLock<regex::Regex> = std::sync::OnceLock::new();
                let negative = token
                    .to_str()
                    .map(|text| {
                        NEGATIVE
                            .get_or_init(|| regex::Regex::new(r"^-\d+$|^-\d*\.\d+$").unwrap())
                            .is_match(text)
                    })
                    .unwrap_or(false);
                if token.as_bytes().starts_with(b"-")
                    && (token.as_bytes().contains(&b' ') || negative)
                {
                    result.last_mut().unwrap().push("=");
                    result.last_mut().unwrap().push(token);
                } else {
                    result.push(token.to_owned());
                }
                continue;
            }
        }
        if let Some(argument) = option_key(token).and_then(|key| recognized(key, spec)) {
            pending = argument.action != "_StoreTrueAction" && !token.as_bytes().contains(&b'=');
        } else if let Some(child) = spec.commands.iter().find(|child| {
            token == OsStr::new(&child.name) || child.aliases.iter().any(|a| token == OsStr::new(a))
        }) {
            spec = child;
        } else if !token.as_bytes().starts_with(b"-")
            && spec
                .arguments
                .iter()
                .any(|arg| arg.nargs.as_str() == Some("..."))
        {
            result.extend(argv[index..].iter().map(|s| s.as_ref().to_owned()));
            break;
        }
        result.push(token.to_owned());
    }
    result
}

/// Option names are text; an inline value after '=' can still be opaque bytes.
fn option_key(token: &OsStr) -> Option<&str> {
    std::str::from_utf8(
        token
            .as_bytes()
            .split(|b| *b == b'=')
            .next()
            .unwrap_or_default(),
    )
    .ok()
}

fn command(spec: &CommandSpec) -> Command {
    let mut result = Command::new(spec.name.clone())
        .disable_version_flag(true)
        .disable_help_subcommand(true)
        .args_override_self(true)
        .infer_long_args(true)
        .hide(spec.hidden);
    if let Some(about) = &spec.summary {
        result = result.about(about.clone());
    }
    if let Some(description) = &spec.description {
        result = result.long_about(description.clone());
    }
    result = result.aliases(spec.aliases.clone());
    for argument in &spec.arguments {
        result = result.arg(arg(argument));
    }
    for (index, group) in spec.groups.iter().enumerate() {
        result = result.group(
            ArgGroup::new(format!("exclusive-{index}"))
                .args(group.arguments.clone())
                .required(group.required)
                .multiple(false),
        );
    }
    for child in &spec.commands {
        result = result.subcommand(command(child));
    }
    result
}

fn value_text(value: &Value) -> String {
    match value {
        Value::String(v) => v.clone(),
        other => other.to_string(),
    }
}

fn arg(spec: &ArgumentSpec) -> Arg {
    let mut result = Arg::new(spec.dest.clone())
        .required(spec.required)
        .hide(spec.hidden);
    let mut has_long = false;
    let mut has_short = false;
    for option in &spec.options {
        if let Some(long) = option.strip_prefix("--") {
            result = if has_long {
                result.visible_alias(long.to_owned())
            } else {
                result.long(long.to_owned())
            };
            has_long = true;
        } else if let Some(short) = option.strip_prefix('-').and_then(|s| s.chars().next()) {
            result = if has_short {
                result.visible_short_alias(short)
            } else {
                result.short(short)
            };
            has_short = true;
        }
    }
    if let Some(help) = &spec.help {
        result = result.help(help.clone());
    }
    if let Some(Value::String(name)) = &spec.metavar {
        result = result.value_name(name.clone());
    }
    if spec.action == "_StoreTrueAction" {
        return result.action(ArgAction::SetTrue);
    }
    if spec.action == "_AppendAction" {
        result = result.action(ArgAction::Append);
    } else {
        result = result.action(ArgAction::Set);
    }
    match spec.nargs.as_str() {
        Some("?") => result = result.num_args(0..=1),
        Some("*") => {
            result = result.num_args(0..);
            // argparse also marks '*' positionals required internally while
            // accepting zero values (tunnel up/down --all have no names).
            if spec.options.is_empty() {
                result = result.required(false);
            }
        }
        Some("...") => {
            result = result
                // argparse marks REMAINDER.required=true internally but still
                // accepts zero values. Shell and prompt-loop jobs rely on it.
                .required(false)
                .num_args(0..)
                .trailing_var_arg(true)
                .allow_hyphen_values(true)
        }
        _ => result = result.num_args(1),
    }
    // Optional argparse positionals report required=false even for nargs=None;
    // nargs=None positionals in this contract are required=true.
    if let Some(choices) = &spec.choices {
        result = result.value_parser(clap::builder::PossibleValuesParser::new(
            choices.iter().map(value_text).collect::<Vec<_>>(),
        ));
    } else if spec.value_type.as_deref() == Some("int") {
        result = result
            .value_parser(clap::value_parser!(i64))
            .allow_negative_numbers(true);
    } else {
        result = result.value_parser(clap::builder::OsStringValueParser::new());
    }
    if !spec.default.is_null() && !spec.suppress_default && spec.action != "_AppendAction" {
        // Dynamic defaults are resolved by the environment/launch engine, not
        // baked in from the build machine's cwd or configured installation.
        let default = value_text(&spec.default);
        if !default.starts_with('@') {
            result = result.default_value(default);
        }
    }
    result
}

/// Legacy aliases and `archive REF` expansion happen before the parser.
pub fn normalize_argv<S: AsRef<OsStr> + From<&'static str>>(mut argv: Vec<S>) -> Vec<S> {
    match argv.get(1).and_then(|s| s.as_ref().to_str()) {
        Some("a") => argv[1] = "attach".into(),
        Some("ls") => argv[1] = "list".into(),
        _ => (),
    }
    if argv.get(1).and_then(|s| s.as_ref().to_str()) == Some("archive") {
        if let Some(reference) = argv.get(2) {
            if !reference.as_ref().as_bytes().starts_with(b"-")
                && !["list", "info", "summary", "show", "create"]
                    .contains(&reference.as_ref().to_str().unwrap_or(""))
            {
                argv.insert(2, "create".into());
            }
        }
    }
    argv
}

/// Keep the existing actionable error for `-tool` / `-path` typos; clap would
/// otherwise accept them as an attached value to `-t` / `-p`.
pub fn check_option_typos<S: AsRef<OsStr>>(argv: &[S]) -> Result<(), clap::Error> {
    let contract = contract();
    check_option_typos_for(argv, &contract.parser)
}

fn check_option_typos_for<S: AsRef<OsStr>>(
    argv: &[S],
    root: &CommandSpec,
) -> Result<(), clap::Error> {
    let mut spec = root;
    let mut value_next = false;
    for token in argv.iter().skip(1) {
        let token = token.as_ref();
        if token == "--" {
            break;
        }
        let key = option_key(token).unwrap_or("");
        if key.starts_with('-') && !key.starts_with("--") {
            for argument in spec.arguments.iter().filter(|a| !a.hidden) {
                if let Some(long) = argument.options.iter().find(|v| v.starts_with("--")) {
                    if key == format!("-{}", &long[2..]) {
                        let short = argument.options.iter().find(|v| !v.starts_with("--"));
                        let suggestion = short
                            .map(|s| format!("'{long}' or '{s}'"))
                            .unwrap_or_else(|| format!("'{long}'"));
                        return Err(clap::Error::raw(
                            clap::error::ErrorKind::UnknownArgument,
                            format!("unknown option '{key}' (did you mean {suggestion}?)\n"),
                        ));
                    }
                }
            }
        }
        if value_next {
            value_next = false;
            continue;
        }
        if let Some(child) = spec.commands.iter().find(|c| {
            token == OsStr::new(&c.name) || c.aliases.iter().any(|a| token == OsStr::new(a))
        }) {
            spec = child;
            continue;
        }
        if token.as_bytes().starts_with(b"-") {
            let argument = spec
                .arguments
                .iter()
                .find(|a| a.options.iter().any(|o| o == key));
            if let Some(argument) = argument {
                value_next =
                    argument.action != "_StoreTrueAction" && !token.as_bytes().contains(&b'=');
            }
        } else if spec
            .arguments
            .iter()
            .any(|a| a.nargs.as_str() == Some("..."))
        {
            break;
        }
    }
    Ok(())
}

/// Produce a namespace for differential tests and future dispatch. Remainder
/// argv excludes the command separator (legacy cmd_cron strips it after parse).
/// The caller supplies dynamic defaults separately from the parser.
pub fn namespace(
    spec: &CommandSpec,
    matches: &clap::ArgMatches,
) -> Result<serde_json::Map<String, Value>, clap::Error> {
    namespace_except(spec, matches, &[])
}

/// Validate the Unicode fields while a local handler consumes the named fields
/// through namespace_unix. Exclusions never enter a wire-v1 request unchanged.
pub fn namespace_except(
    spec: &CommandSpec,
    matches: &clap::ArgMatches,
    local_fields: &[&str],
) -> Result<serde_json::Map<String, Value>, clap::Error> {
    let mut fields = namespace_unix(spec, matches);
    for field in local_fields {
        fields.remove(field.as_bytes());
    }
    let value = cam_json::UnixValue::Object(fields);
    match value.into_unicode() {
        Ok(Value::Object(fields)) => Ok(fields),
        _ => Err(clap::Error::raw(
            clap::error::ErrorKind::InvalidUtf8,
            "This operation does not yet support non-UTF-8 arguments\n",
        )),
    }
}

/// Parse OS values without lossy decoding. Unicode-only engines explicitly
/// use namespace(); Unix-facing launch/state boundaries consume this map.
pub fn namespace_unix(
    spec: &CommandSpec,
    matches: &clap::ArgMatches,
) -> std::collections::BTreeMap<cam_json::UnixText, cam_json::UnixValue> {
    use cam_json::{UnixText, UnixValue as Value};
    use clap::parser::ValueSource;
    let mut result = std::collections::BTreeMap::new();
    for arg in &spec.arguments {
        let supplied = matches.value_source(&arg.dest) == Some(ValueSource::CommandLine);
        if arg.suppress_default && !supplied {
            continue;
        }
        let value = if !supplied {
            if matches!(arg.nargs.as_str(), Some("*" | "...")) {
                Value::Array(Vec::new())
            } else {
                arg.default.clone().into()
            }
        } else if arg.action == "_StoreTrueAction" {
            Value::Bool(true)
        } else if arg.action == "_AppendAction" || matches!(arg.nargs.as_str(), Some("*" | "...")) {
            Value::Array(
                matches
                    .get_raw(&arg.dest)
                    .into_iter()
                    .flatten()
                    .map(|v| Value::String(UnixText::from_os(v)))
                    .collect(),
            )
        } else if arg.value_type.as_deref() == Some("int") && arg.choices.is_none() {
            matches
                .get_one::<i64>(&arg.dest)
                .copied()
                .map(|v| Value::Number(v.into()))
                .unwrap_or(Value::Null)
        } else {
            let value = matches
                .get_raw(&arg.dest)
                .and_then(|mut values| values.next());
            if arg.value_type.as_deref() == Some("int") {
                value
                    .and_then(|v| v.to_str()?.parse::<i64>().ok())
                    .map(|v| Value::Number(v.into()))
                    .unwrap_or(Value::Null)
            } else if arg.value_type.as_deref() == Some("<lambda>") {
                Value::Bool(
                    value
                        .map(|v| {
                            ["true", "1", "yes"]
                                .contains(&v.to_str().unwrap_or("").to_lowercase().as_str())
                        })
                        .unwrap_or(false),
                )
            } else {
                value
                    .map(|v| Value::String(UnixText::from_os(v)))
                    .unwrap_or_else(|| arg.default.clone().into())
            }
        };
        result.insert(arg.dest.clone().into(), value);
    }
    if let Some(dest) = &spec.subcommand_dest {
        if let Some((name, child_matches)) = matches.subcommand() {
            result.insert(dest.clone().into(), Value::String(name.into()));
            if let Some(child) = spec.commands.iter().find(|child| child.name == name) {
                result.extend(namespace_unix(child, child_matches));
            }
        } else {
            result.insert(dest.clone().into(), Value::Null);
        }
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(args: &[&str]) -> clap::ArgMatches {
        parser()
            .try_get_matches_from(normalize_argv(args.iter().map(|s| s.to_string()).collect()))
            .unwrap()
    }

    #[test]
    fn complete_grammar_has_no_clap_conflicts() {
        parser().debug_assert();
    }

    #[test]
    fn unix_arguments_keep_original_bytes_and_help_does_not_decode_unused_values() {
        use std::os::unix::ffi::OsStringExt;
        let args = vec![
            "camc".into(),
            "--help".into(),
            OsString::from_vec(vec![0xff]),
        ];
        assert_eq!(
            super::parse(&args).unwrap_err().kind(),
            clap::error::ErrorKind::DisplayHelp
        );
        let args = vec![
            "camc".into(),
            "run".into(),
            "--path".into(),
            OsString::from_vec(b"/tmp/work-\xff".to_vec()),
            OsString::from_vec(b"--tool-env=BYTE_VALUE=\xfe'\n$(false)".to_vec()),
            OsString::from_vec(b"--tool-args=-literal \xfd".to_vec()),
        ];
        let parsed = super::parse(&args).unwrap();
        let unix = cam_json::UnixValue::Object(namespace_unix(&contract().parser, &parsed));
        assert_eq!(
            unix.get("path")
                .unwrap()
                .as_text()
                .unwrap()
                .to_os_string()
                .unwrap(),
            OsString::from_vec(b"/tmp/work-\xff".to_vec())
        );
        let serialized = unix.to_json();
        assert!(serialized.contains("\\udcff"));
        assert!(serialized.contains("\\udcfe"));
        assert!(serialized.contains("\\udcfd"));
        assert_eq!(
            cam_json::UnixValue::parse(serialized.as_bytes()).unwrap(),
            unix
        );
        // A still-Unicode-only consumer must report an error, never substitute
        // bytes, silently use defaults, or expose an environment value.
        let error = namespace(&contract().parser, &parsed).unwrap_err();
        assert_eq!(error.kind(), clap::error::ErrorKind::InvalidUtf8);
        assert!(!error.to_string().contains("BYTE_VALUE"));
    }

    #[test]
    fn aliases_and_archive_shorthand_preserve_opaque_references() {
        use std::os::unix::ffi::OsStringExt;
        let reference = OsString::from_vec(b"agent-\xff".to_vec());
        let args = normalize_argv(vec![
            OsString::from("camc"),
            "archive".into(),
            reference.clone(),
        ]);
        assert_eq!(
            args,
            vec![
                OsString::from("camc"),
                "archive".into(),
                "create".into(),
                reference.clone()
            ]
        );
        let args = normalize_argv(vec![OsString::from("camc"), "a".into(), reference.clone()]);
        assert_eq!(
            args,
            vec![OsString::from("camc"), "attach".into(), reference]
        );
    }

    #[test]
    fn explicit_launch_policies_and_repeated_env_are_retained() {
        let matches = parse(&[
            "camc",
            "--json",
            "run",
            "--tool",
            "claude",
            "--tool-env",
            "A=one two",
            "--tool-env",
            "B=$A",
            "--tool-launcher",
            "qsub -Is",
            "--tool-args=--custom",
            "--isolate-tool-home",
            "0",
            "hi",
        ]);
        assert!(matches.get_flag("json"));
        let run = matches.subcommand_matches("run").unwrap();
        assert_eq!(run.get_raw("tool").unwrap().next().unwrap(), "claude");
        assert_eq!(
            run.get_raw("tool_env")
                .unwrap()
                .map(|s| s.to_str().unwrap())
                .collect::<Vec<_>>(),
            ["A=one two", "B=$A"]
        );
        assert_eq!(
            run.get_raw("tool_launcher").unwrap().next().unwrap(),
            "qsub -Is"
        );
        assert_eq!(
            run.get_raw("isolate_tool_home").unwrap().next().unwrap(),
            "0"
        );
    }

    #[test]
    fn aliases_archive_and_nested_commands_parse() {
        assert!(parse(&["camc", "a", "3"])
            .subcommand_matches("attach")
            .is_some());
        assert!(parse(&["camc", "ls"]).subcommand_matches("list").is_some());
        let archive = parse(&["camc", "archive", "agent1"]);
        assert!(archive
            .subcommand_matches("archive")
            .unwrap()
            .subcommand_matches("create")
            .is_some());
        let launcher = parse(&["camc", "launcher", "inspect", "--agent", "agent1", "--json"]);
        assert!(launcher
            .subcommand_matches("launcher")
            .unwrap()
            .subcommand_matches("inspect")
            .unwrap()
            .get_flag("json"));
    }

    #[test]
    fn schedule_group_is_required_and_exclusive() {
        for argv in [
            vec![
                "camc", "cron", "add", "--name", "shell", "--every", "1h", "--shell", "true",
            ],
            vec![
                "camc", "cron", "add", "--name", "loop", "--every", "1h", "--loop", "--owner",
                "owner", "--prompt", "hello",
            ],
        ] {
            let parsed = parse(&argv);
            assert!(parsed
                .subcommand_matches("cron")
                .unwrap()
                .subcommand_matches("add")
                .unwrap()
                .get_raw("cmd_argv")
                .is_none());
        }
        for args in [
            vec!["camc", "cron", "add", "--name", "example"],
            vec![
                "camc", "cron", "add", "--name", "example", "--daily", "01:00", "--every", "5m",
            ],
        ] {
            assert!(parser().try_get_matches_from(args).is_err());
        }
        let parsed = parse(&[
            "camc",
            "cron",
            "add",
            "--name",
            "job",
            "--every",
            "5m",
            "--",
            "/bin/echo",
            "--some-flag",
            "hello world",
        ]);
        let add = parsed
            .subcommand_matches("cron")
            .unwrap()
            .subcommand_matches("add")
            .unwrap();
        assert_eq!(
            add.get_raw("cmd_argv")
                .unwrap()
                .map(|s| s.to_str().unwrap())
                .collect::<Vec<_>>(),
            ["/bin/echo", "--some-flag", "hello world"]
        );
    }

    #[test]
    fn retired_commands_and_removed_flags_stay_rejected() {
        for command in contract().retired {
            assert!(parser().try_get_matches_from(["camc", &command]).is_err());
        }
        assert!(parser()
            .try_get_matches_from(["camc", "reboot", "agent1", "--no-inherit-env"])
            .is_err());
    }

    #[test]
    fn single_dash_typos_are_rejected_without_inspecting_command_payloads() {
        for argv in [
            vec!["camc", "run", "-tool", "claude"],
            vec!["camc", "run", "-path=/tmp"],
        ] {
            let error = check_option_typos(&argv.iter().map(|s| s.to_string()).collect::<Vec<_>>())
                .unwrap_err();
            assert!(error.to_string().contains("did you mean"));
        }
        for argv in [
            vec!["camc", "run", "--tool-args=-tool"],
            vec![
                "camc", "cron", "add", "--name", "test", "--every", "5m", "--", "example", "-tool",
            ],
        ] {
            assert!(
                check_option_typos(&argv.iter().map(|s| s.to_string()).collect::<Vec<_>>()).is_ok()
            );
        }
    }
}
