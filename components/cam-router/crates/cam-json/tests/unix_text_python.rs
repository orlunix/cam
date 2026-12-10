//! Use the actual Python surrogateescape/JSON semantics as the reference.
use cam_json::{UnixText, UnixValue};
use std::{
    ffi::OsStr,
    io::Write,
    os::unix::ffi::OsStrExt,
    process::{Command, Stdio},
};

#[test]
fn unix_strings_match_python_byte_encoding_and_json_round_trips() {
    let mut texts = vec![UnixText::from(""), UnixText::from("中😀\u{f0000}�\\udcff")];
    for raw in [
        r#""\ud800""#,
        r#""\ud800x\udcff""#,
        r#""\udc00""#,
        r#""\ud800\udc00""#,
    ] {
        texts.push(UnixText::parse_json(raw).unwrap());
    }
    texts.push(UnixText::from_os(OsStr::from_bytes(
        &(0..=255).collect::<Vec<u8>>(),
    )));
    let mut random = 0x20261030_u64;
    for length in 1..=160 {
        let bytes = (0..length)
            .map(|_| {
                random ^= random << 13;
                random ^= random >> 7;
                random ^= random << 17;
                random as u8
            })
            .collect::<Vec<_>>();
        texts.push(UnixText::from_os(OsStr::from_bytes(&bytes)));
    }
    let input = UnixValue::Array(texts.iter().cloned().map(UnixValue::String).collect()).to_json();
    let script = r#"import json,os,sys
result=[]
for text in json.load(sys.stdin):
 try: encoded=os.fsencode(text).hex()
 except UnicodeEncodeError: encoded=None
 result.append(dict(hex=encoded,json=json.dumps(text,ensure_ascii=True)))
print(json.dumps(result,ensure_ascii=True))"#;
    let mut child =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .args(["-B", "-c", script])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(input.as_bytes())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let rows: Vec<serde_json::Value> = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(rows.len(), texts.len());
    for (index, (row, text)) in rows.iter().zip(&texts).enumerate() {
        let hex = text.to_os_string().ok().map(|value| {
            value
                .as_bytes()
                .iter()
                .map(|byte| format!("{byte:02x}"))
                .collect::<String>()
        });
        assert_eq!(row["hex"].as_str(), hex.as_deref(), "case {index}");
        assert_eq!(
            UnixText::parse_json(row["json"].as_str().unwrap()).unwrap(),
            *text,
            "case {index}"
        );
    }
}
