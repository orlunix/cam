use camc::grammar::{self, ArgumentSpec, CommandSpec};
use serde_json::{json, Value};
use std::io::Write;
use std::path::PathBuf;
use std::process::{Command, Stdio};

fn sample(arg: &ArgumentSpec) -> String {
    if let Some(choices) = &arg.choices {
        return choices[0]
            .as_str()
            .map(str::to_string)
            .unwrap_or_else(|| choices[0].to_string());
    }
    if arg.value_type.as_deref() == Some("int") {
        "3".into()
    } else {
        "sample".into()
    }
}

fn add_arg(args: &mut Vec<String>, arg: &ArgumentSpec) {
    if !arg.options.is_empty() {
        args.push(
            arg.options
                .iter()
                .find(|o| o.starts_with("--"))
                .unwrap_or(&arg.options[0])
                .clone(),
        );
    }
    if arg.action != "_StoreTrueAction" {
        args.push(sample(arg));
    }
}

fn cases(spec: &CommandSpec, prefix: Vec<String>, output: &mut Vec<Vec<String>>) {
    let mut base = prefix;
    for arg in &spec.arguments {
        if arg.required
            && arg.nargs.as_str() != Some("...")
            && !(arg.options.is_empty() && arg.nargs.as_str() == Some("*"))
        {
            add_arg(&mut base, arg);
        }
    }
    for group in &spec.groups {
        if group.required {
            let arg = spec
                .arguments
                .iter()
                .find(|a| a.dest == group.arguments[0])
                .unwrap();
            if !arg.required {
                add_arg(&mut base, arg);
            }
        }
    }
    output.push(base.clone());
    for arg in &spec.arguments {
        if arg.options.is_empty() || arg.required {
            continue;
        }
        let mut variant = base.clone();
        add_arg(&mut variant, arg);
        output.push(variant);
    }
    for child in &spec.commands {
        let mut child_prefix = base.clone();
        child_prefix.push(child.name.clone());
        cases(child, child_prefix, output);
    }
}

#[test]
fn every_command_and_option_matches_reference_argparse_namespace_or_exit_code() {
    let contract = grammar::contract();
    let mut inputs = Vec::new();
    cases(&contract.parser, vec!["camc".into()], &mut inputs);
    for argv in [
        vec!["camc", "run", "--tool", "claude", "--tool", "codex"],
        vec!["camc", "reboot", "agent", "--use-env-tool"],
        vec!["camc", "update", "agent", "--auto-confirm", "false"],
        vec!["camc", "update", "agent", "--auto-confirm", "YES"],
        vec!["camc", "capture", "agent", "--lines", "-1"],
        vec!["camc", "send", "agent", "--text", ""],
        vec!["camc", "launcher", "--agent", "a", "inspect", "--json"],
        vec!["camc", "--json", "launcher", "inspect"],
        vec!["camc", "run", "--tool-args=--yolo"],
        vec!["camc", "run", "--tool-args", "--extra 'literal argument'"],
        vec!["camc", "run", "--tool-args", "--yolo --no-alt-screen"],
        vec!["camc", "run", "--tool-args", "-z literal value"],
        vec!["camc", "run", "--tool-args", "--tool x=y"],
        vec!["camc", "run", "--tool-args", "--name=literal value"],
        vec!["camc", "run", "--tool-args", "-n literal value"],
        vec!["camc", "run", "--tool-args", "--tag", "fixture"],
        vec!["camc", "run", "--tool-args", "--extra"],
        vec!["camc", "run", "--tool-args", "--", "--literal"],
        vec!["camc", "run", "--name", "-12"],
        vec!["camc", "run", "--name", "-.25"],
        vec!["camc", "run", "--name", "-١٢"],
        vec!["camc", "run", "--name", "-not-a-number"],
        vec!["camc", "run", "--name", "-12e3"],
        vec![
            "camc",
            "reboot",
            "agent",
            "--tool-args",
            "--foo 'literal value'",
        ],
        vec!["camc", "launcher", "--agent", "--literal name", "inspect"],
        vec!["camc", "run", "--isolate-tool-home", "2"],
        vec!["camc", "a", "agent"],
        vec!["camc", "archive", "agent"],
        vec![
            "camc",
            "cron",
            "add",
            "--name",
            "x",
            "--every",
            "5m",
            "--",
            "/bin/echo",
            "--foo",
        ],
    ] {
        inputs.push(argv.iter().map(|s| s.to_string()).collect());
    }
    let inputs: Vec<_> = inputs.into_iter().map(grammar::normalize_argv).collect();
    let script = r#"
import contextlib, io, json, os, runpy, sys
parser = runpy.run_path(sys.argv[1])['python_parser']()
result=[]
for argv in json.load(sys.stdin):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            ns=vars(parser.parse_args(argv[1:]))
        if ns.get('path') == os.getcwd(): ns['path']='@cwd'
        # cmd_cron removes this argparse-preserved separator before execution;
        # clap already removes it. Compare the argv the command actually uses.
        if ns.get('cmd_argv',[])[:1] == ['--']: ns['cmd_argv']=ns['cmd_argv'][1:]
        result.append({'ok':ns})
    except SystemExit as ex:
        result.append({'exit':ex.code})
print(json.dumps(result))
"#;
    let python = std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into());
    let exporter =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../scripts/export-camc-contract.py");
    let mut child = Command::new(python)
        .args(["-B", "-c", script])
        .arg(exporter)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(&inputs).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let expected: Vec<Value> = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(inputs.len(), expected.len(), "reference omitted CLI cases");
    println!(
        "Compared {} generated CLI cases against Python argparse",
        inputs.len()
    );
    for (argv, expected) in inputs.iter().zip(expected) {
        let actual = match grammar::parse(argv) {
            Ok(matches) => json!({"ok":grammar::namespace(&contract.parser,&matches).unwrap()}),
            Err(error) => json!({"exit":error.exit_code()}),
        };
        assert_eq!(actual, expected, "argv={argv:?}");
    }
}

#[test]
fn unix_byte_values_match_reference_argparse_without_replacement_characters() {
    use cam_json::UnixValue;
    use std::{
        collections::BTreeMap,
        ffi::OsString,
        os::unix::ffi::{OsStrExt, OsStringExt},
    };
    let inputs: Vec<Vec<OsString>> = vec![
        vec![
            "camc".into(),
            "run".into(),
            "--path".into(),
            OsString::from_vec(b"/tmp/work-\xff".to_vec()),
        ],
        vec![
            "camc".into(),
            "run".into(),
            "--tool-env".into(),
            OsString::from_vec(b"VALUE=\xfe'\n$(false)".to_vec()),
        ],
        vec![
            "camc".into(),
            "run".into(),
            OsString::from_vec(b"--tool-env=VALUE=\xff".to_vec()),
        ],
        vec![
            "camc".into(),
            "run".into(),
            "--tool-args".into(),
            OsString::from_vec(b"--literal '\xfd'".to_vec()),
        ],
        vec![
            "camc".into(),
            "run".into(),
            "--tool-dir".into(),
            OsString::from_vec(b"/tmp/bin-\xff".to_vec()),
        ],
        vec![
            "camc".into(),
            "run".into(),
            "--name".into(),
            OsString::from_vec(b"name-\xff".to_vec()),
        ],
        vec![
            "camc".into(),
            "run".into(),
            OsString::from_vec(b"prompt-\xff".to_vec()),
        ],
        vec![
            "camc".into(),
            "cron".into(),
            "add".into(),
            "--name".into(),
            "job".into(),
            "--every".into(),
            "5m".into(),
            "--".into(),
            "/bin/echo".into(),
            OsString::from_vec(vec![0xff]),
        ],
        vec![
            "camc".into(),
            "--help".into(),
            OsString::from_vec(vec![0xff]),
        ],
        vec![
            "camc".into(),
            "run".into(),
            "--tool-env".into(),
            "VALUE=�".into(),
        ],
    ];
    let wire: Vec<Vec<String>> = inputs
        .iter()
        .map(|argv| {
            argv.iter()
                .map(|s| s.as_bytes().iter().map(|b| format!("{b:02x}")).collect())
                .collect()
        })
        .collect();
    let exporter =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../scripts/export-camc-contract.py");
    let script = r#"
import contextlib,io,json,os,runpy,sys
parser=runpy.run_path(sys.argv[1])['python_parser']()
result=[]
for encoded in json.load(sys.stdin):
 argv=[os.fsdecode(bytes.fromhex(value)) for value in encoded]
 try:
  with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
   ns=vars(parser.parse_args(argv[1:]))
  if ns.get('path')==os.getcwd(): ns['path']='@cwd'
  if ns.get('cmd_argv',[])[:1]==['--']: ns['cmd_argv']=ns['cmd_argv'][1:]
  result.append({'ok':ns})
 except SystemExit as error: result.append({'exit':error.code})
print(json.dumps(result))
"#;
    let mut child =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .args(["-B", "-c", script])
            .arg(exporter)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(&wire).unwrap())
        .unwrap();
    let result = child.wait_with_output().unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let UnixValue::Array(expected)=UnixValue::parse(&result.stdout).unwrap() else {panic!("reference must return an array")};
    assert_eq!(inputs.len(), expected.len());
    for (index, (argv, expected)) in inputs.iter().zip(expected).enumerate() {
        let actual = match grammar::parse(argv) {
            Ok(matches) => UnixValue::Object(BTreeMap::from([(
                "ok".into(),
                UnixValue::Object(grammar::namespace_unix(
                    &grammar::contract().parser,
                    &matches,
                )),
            )])),
            Err(error) => UnixValue::from(json!({"exit":error.exit_code()})),
        };
        assert_eq!(actual, expected, "byte argument case {index}");
    }
}
