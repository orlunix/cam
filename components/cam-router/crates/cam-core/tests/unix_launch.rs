use cam_core::{adapter::Adapter, runtime};
use cam_json::{unix_json as json, UnixText, UnixValue};
use std::{
    ffi::{OsStr, OsString},
    io::Write,
    os::unix::ffi::{OsStrExt, OsStringExt},
    process::{Command, Stdio},
};

#[test]
fn byte_shell_words_match_python_shlex_including_unicode_and_errors() {
    let cases: Vec<Vec<u8>> = vec![
        b"'' \"\" x".to_vec(),
        b"raw\xff".to_vec(),
        b"a\\ b '\xff' \"\\\xff\"".to_vec(),
        "汉字\u{2003}word 'café'".as_bytes().to_vec(),
        b"'broken".to_vec(),
        b"bad\\".to_vec(),
        b"'$(touch never)' \"a\\$b\"".to_vec(),
    ];
    let input = cases
        .iter()
        .map(|b| UnixText::from_os(OsStr::from_bytes(b)))
        .collect::<Vec<_>>();
    let code="import json,os,shlex,sys\nout=[]\nfor text in json.load(sys.stdin):\n try: out.append({'words':[os.fsencode(x).hex() for x in shlex.split(text)]})\n except ValueError as e: out.append({'error':str(e)})\nprint(json.dumps(out))";
    let mut child =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .args(["-B", "-c", code])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(&input).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let expected = UnixValue::parse(&output.stdout).unwrap();
    for (i, text) in cases.iter().enumerate() {
        let actual = match runtime::split_words_os(OsStr::from_bytes(text)) {
            Ok(words) => {
                json!({"words":words.iter().map(|w|w.as_bytes().iter().map(|b|format!("{b:02x}")).collect::<String>()).collect::<Vec<_>>()})
            }
            Err(error) => json!({"error":error.to_string()}),
        };
        assert_eq!(actual, expected[i], "case {i}");
    }
}

#[test]
fn adapter_substitutes_raw_workspace_and_keeps_autorun_policy_once() {
    let adapter=Adapter::from_data("raw-tool",serde_json::json!({"launch":{"command":["env","FIXTURE=1","raw-tool","{path}","{prompt}"],"launcher_autorun_args":["--autorun"]}}),Vec::new()).unwrap();
    let path = std::path::Path::new(OsStr::from_bytes(b"/tmp/work-\xff"));
    let extra = vec![
        OsString::from("--autorun"),
        OsString::from_vec(b"arg-\xff".to_vec()),
    ];
    let prompt = OsStr::from_bytes(b"prompt \xff {path}");
    let argv = adapter.command_os(prompt, path, true, &extra).unwrap();
    assert_eq!(argv[3].as_bytes(), b"/tmp/work-\xff");
    assert_eq!(argv[4].as_bytes(), prompt.as_bytes());
    assert_eq!(argv.iter().filter(|v| *v == "--autorun").count(), 1);
    assert_eq!(argv.last().unwrap().as_bytes(), b"arg-\xff");
    let local = adapter.command_os("", path, false, &[]).unwrap();
    assert!(!local.iter().any(|v| v == "--autorun"));
}

#[test]
fn launcher_bytes_match_python_strip_and_shell_words() {
    use cam_core::launcher::{parse_os, Selection};
    let cases = [
        b"\x1c auto \x1f".to_vec(),
        "\u{2003}none\u{85}".as_bytes().to_vec(),
        b" \xff-launch 'two words' {command}\t".to_vec(),
        [
            "\u{3000}".as_bytes(),
            b"/tmp/launch-\xff x",
            "\u{2029}".as_bytes(),
        ]
        .concat(),
        b"'broken\xff".to_vec(),
    ];
    let input = cases
        .iter()
        .map(|b| UnixText::from_os(OsStr::from_bytes(b)))
        .collect::<Vec<_>>();
    let code="import json,os,shlex,sys\nout=[]\nfor text in json.load(sys.stdin):\n text=text.strip()\n try: out.append({'mode':text} if text in ('none','auto','manual') else {'words':[os.fsencode(x).hex() for x in shlex.split(text)]})\n except ValueError as e: out.append({'error':str(e)})\nprint(json.dumps(out))";
    let mut child =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .args(["-B", "-c", code])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(&input).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let expected = UnixValue::parse(&output.stdout).unwrap();
    for (i, bytes) in cases.iter().enumerate() {
        let actual = match parse_os(OsStr::from_bytes(bytes)) {
            Ok(Selection::Local) => json!({"mode":"none"}),
            Ok(Selection::Auto) => json!({"mode":"auto"}),
            Ok(Selection::Manual) => json!({"mode":"manual"}),
            Ok(Selection::Custom(words)) => {
                json!({"words":words.iter().map(|w|w.as_bytes().iter().map(|b|format!("{b:02x}")).collect::<String>()).collect::<Vec<_>>()})
            }
            Err(error) => json!({"error":error.to_string()}),
        };
        assert_eq!(actual, expected[i], "case {i}");
    }
}
