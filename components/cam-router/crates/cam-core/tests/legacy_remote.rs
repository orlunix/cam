use cam_core::{
    legacy_remote::{self as remote, bridge, tunnel, wire, Context, Route},
    paths::CamPaths,
    runtime::Environment,
};
use serde_json::{json, Value};
use std::{
    fs,
    io::Write,
    path::PathBuf,
    process::{Command, Stdio},
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
    net::TcpListener,
    time::Instant,
};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let p = std::env::temp_dir().join(format!("cam-legacy-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(p.join(".cam")).unwrap();
        Self(p)
    }
    fn context(&self) -> Context {
        Context::new(&CamPaths::from_home(&self.0), &Environment::new())
    }
    fn put(&self, path: &str, value: Value) {
        let path = self.0.join(".cam").join(path);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, serde_json::to_vec(&value).unwrap()).unwrap();
    }
    fn oracle(&self, script: &str, input: &Value) -> Value {
        let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
        let mut child=Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_|"python3".into())).args(["-B","-c",&format!("import json,sys\nsys.path.insert(0,sys.argv[1])\nfrom camc_pkg import bridge,tunnel\ndata=json.load(sys.stdin)\n{script}")]).arg(source).env("HOME",&self.0).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn().unwrap();
        child
            .stdin
            .take()
            .unwrap()
            .write_all(&serde_json::to_vec(input).unwrap())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        serde_json::from_slice(&out.stdout).unwrap()
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn args(a: &[&str]) -> Vec<String> {
    a.iter().map(|s| s.to_string()).collect()
}

#[test]
fn routes_and_machine_prefixes_match_the_python_reference() {
    let f = Fixture::new();
    let ctx = f.context();
    let machines = json!([{"type":"ssh","name":"gpu","host":"host","user":"u","port":2222},{"type":"ssh","name":"host:2222","host":"other"}]);
    f.put("machines.json", machines.clone());
    f.put("agents.json", json!([{"id":"local1","name":"local-name"}]));
    fs::create_dir_all(ctx.mailbox().join("outbox")).unwrap();
    let cases = json!([
        ["--json", "capture", "u@host:2222:a", "--remote-only"],
        ["status", "gpu:a"],
        ["status", "local1"],
        ["capture", "unknown"],
        ["--verbose", "msg", "send", "elsewhere:a", "-t", "hi"],
        ["msg", "wait", "thread"],
        ["stop", "gpu:a"],
        ["list", "-a", "--json"],
        ["status"],
        ["capture", "--lines", "2"],
        ["list"],
        ["status", "host:2222:a"]
    ]);
    let expected = f.oracle(
        r#"
class S:
 def list_ssh(self):return data['machines']
 def get(self,ref):return {'id':'local1'} if ref=='local1' else None
out=[]
for a in data['cases']:
 t=tunnel.tunnel_route(a,S())
 b=None if t else bridge.route(a,S())
 out.append({'machine':t[0]['name'],'argv':t[1]} if t else {'bridge':b} if b is not None else None)
print(json.dumps(out))
"#,
        &json!({"cases":cases,"machines":machines}),
    );
    let actual = cases
        .as_array()
        .unwrap()
        .iter()
        .map(|a| {
            let a = a
                .as_array()
                .unwrap()
                .iter()
                .map(|s| s.as_str().unwrap().to_owned())
                .collect::<Vec<_>>();
            match ctx.route(&a).unwrap() {
                Some(Route::Machine(m, a)) => json!({"machine":m["name"],"argv":a}),
                Some(Route::Bridge(a)) => json!({"bridge":a}),
                None => Value::Null,
            }
        })
        .collect::<Vec<_>>();
    assert_eq!(json!(actual), expected);
    let machine = &machines[0];
    for reference in [
        "gpu:a",
        "host:a",
        "host:2222:a",
        "u@host:a",
        "u@host:2222:a",
    ] {
        assert_eq!(
            tunnel::strip(&args(&["status", reference]), machine),
            args(&["status", "a"])
        );
    }
    assert!(ctx.machine_home("..").is_err());
    assert!(ctx.machine_home("a/b").is_err());
    f.put("agents.json", json!([{"id":"local1","name":"local:agent"}]));
    assert!(ctx
        .route(&args(&["capture", "local:agent"]))
        .unwrap()
        .is_none());
    f.put("agents.json", json!([{"id":"local1","name":"gpu:a"}]));
    assert!(matches!(
        ctx.route(&args(&["capture", "gpu:a"])).unwrap(),
        Some(Route::Machine(_, _))
    ));
}

#[test]
fn coverage_claims_and_response_rendering_match_python() {
    let f = Fixture::new();
    let cards = json!({"a":{"covers":[{"name":"one","key":"u@one:22"}]},"b":{"covers":["two"]}});
    let cases = json!([
        ["status", "one:a"],
        ["msg", "send", "two:a"],
        ["status", "other:a"],
        ["list"],
        ["status", "bare"]
    ]);
    let responses = json!([{"ok":true,"text":"a\nb"},{"ok":true},{"ok":false,"error":"bad","candidates":["x","y"]}]);
    let expected=f.oracle(r#"
import contextlib,io
out=[]
for a in data['cases']:out.append([bridge._should_claim({'argv':a},data['cards'],h) for h in ('a','b','c')])
r=[]
for v in data['responses']:
 o,e=io.StringIO(),io.StringIO()
 with contextlib.redirect_stdout(o),contextlib.redirect_stderr(e):rc=bridge._emit_response(v)
 r.append([rc,o.getvalue(),e.getvalue()])
print(json.dumps([out,r]))
"#,&json!({"cards":cards,"cases":cases,"responses":responses}));
    let cards = cards
        .as_object()
        .unwrap()
        .iter()
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    let claims = cases
        .as_array()
        .unwrap()
        .iter()
        .map(|a| {
            ["a", "b", "c"]
                .iter()
                .map(|h| bridge::should_claim(&json!({"argv":a}), &cards, h))
                .collect::<Vec<_>>()
        })
        .collect::<Vec<_>>();
    let rendered = responses
        .as_array()
        .unwrap()
        .iter()
        .map(|v| {
            let o = remote::emit(v);
            json!([o.code, o.stdout, o.stderr])
        })
        .collect::<Vec<_>>();
    assert_eq!(json!([claims, rendered]), expected);
    assert!(!remote::fresh(&json!({"ts":"bad"}), 60.0, 10.0));
    assert!(!remote::fresh(&json!({"ts":100.0}), 60.0, 161.0));
    assert!(remote::fresh(&json!({"ts":100.0}), 60.0, 160.0));
}

#[test]
fn io_is_materialized_before_publication_and_metadata_remains_private() {
    use std::os::unix::fs::PermissionsExt;
    let f = Fixture::new();
    let ctx = f.context();
    let file = f.0.join("text");
    fs::write(&file, "你好\nsecond\n").unwrap();
    let a = vec![
        "send".into(),
        "n:a".into(),
        "--file".into(),
        file.to_str().unwrap().into(),
        "--stdin".into(),
    ];
    assert_eq!(
        ctx.resolve_send_io(&a, &mut "stdin text".as_bytes())
            .unwrap(),
        args(&[
            "send",
            "n:a",
            "--text",
            "你好\nsecond\n",
            "--text",
            "stdin text"
        ])
    );
    assert!(ctx
        .resolve_send_io(
            &args(&["send", "a", "-f", "/nonexistent/cam-test-file"]),
            &mut &b""[..]
        )
        .is_err());
    let p = f.0.join(".cam/private/request.json");
    remote::write_json(&p, &json!({"x":1})).unwrap();
    assert_eq!(fs::metadata(p).unwrap().permissions().mode() & 0o777, 0o600);
    assert_eq!(
        fs::metadata(f.0.join(".cam/private"))
            .unwrap()
            .permissions()
            .mode()
            & 0o777,
        0o700
    );
}

#[test]
fn hub_claims_respect_coverage_live_owners_and_interrupted_drains() {
    let f = Fixture::new();
    let ctx = f.context();
    f.put(
        "camb/hubs/peer.json",
        json!({"hub_id":"peer","ts":remote::now(),"covers":["peer-node"]}),
    );
    f.put(
        "camb/outbox/a.json",
        json!({"id":"a","argv":["status","peer-node:x"]}),
    );
    f.put(
        "camb/outbox/b.json",
        json!({"id":"b","argv":["status","other:x"]}),
    );
    f.put(
        "camb/outbox/c.json.claimed-dead",
        json!({"id":"c","argv":["list"]}),
    );
    f.put(
        "camb/outbox/d.json.claimed-peer",
        json!({"id":"d","argv":["list"]}),
    );
    fs::write(ctx.mailbox().join("outbox/broken.json"), "{").unwrap();
    let drain = ctx.hub_drain("mine").unwrap();
    assert_eq!(
        drain
            .requests
            .iter()
            .map(|r| r["id"].as_str().unwrap())
            .collect::<Vec<_>>(),
        vec!["b", "c"]
    );
    drop(drain); // stdout failure/interruption: preserve claims.
    let drain = ctx.hub_drain("mine").unwrap();
    assert_eq!(drain.requests.len(), 2);
    drain.acknowledge();
    assert!(ctx.mailbox().join("outbox/a.json").is_file());
    assert!(ctx.mailbox().join("outbox/d.json.claimed-peer").is_file());
    assert!(ctx.mailbox().join("outbox/broken.json").is_file());
    assert!(ctx.hub_drain("../../bad").is_err());
}

async fn listener() -> (TcpListener, u16) {
    let l = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = l.local_addr().unwrap().port();
    (l, port)
}
async fn read_request(stream: tokio::net::TcpStream) -> (BufReader<tokio::net::TcpStream>, Value) {
    let mut r = BufReader::new(stream);
    let mut line = String::new();
    r.read_line(&mut line).await.unwrap();
    let v = serde_json::from_str(&line).unwrap();
    (r, v)
}

#[tokio::test]
async fn wire_distinguishes_unsent_accepted_and_uncertain_and_checks_ids() {
    let req = json!({"id":"one","argv":["list"]});
    let (l, port) = listener().await;
    drop(l);
    assert!(matches!(
        wire::call(port, "tok", &req, Instant::now() + Duration::from_secs(1))
            .await
            .unwrap(),
        wire::Delivery::NotSent
    ));
    for mode in ["ok", "mismatch", "drop", "invalid", "timeout"] {
        let (l, port) = listener().await;
        let t = tokio::spawn(async move {
            let (s, _) = l.accept().await.unwrap();
            let (mut r, frame) = read_request(s).await;
            assert_eq!(frame["token"], "tok");
            match mode {
                "ok" => r
                    .get_mut()
                    .write_all(b"{\"id\":\"one\",\"ok\":true,\"text\":\"yes\"}\n")
                    .await
                    .unwrap(),
                "mismatch" => r
                    .get_mut()
                    .write_all(b"{\"id\":\"other\",\"ok\":true}\n")
                    .await
                    .unwrap(),
                "invalid" => r.get_mut().write_all(b"[]\n").await.unwrap(),
                "timeout" => tokio::time::sleep(Duration::from_millis(120)).await,
                _ => (),
            }
        });
        let response = wire::call(
            port,
            "tok",
            &req,
            Instant::now() + Duration::from_millis(80),
        )
        .await
        .unwrap();
        if mode == "ok" {
            assert!(matches!(response, wire::Delivery::Response(_)));
        } else {
            assert!(matches!(response, wire::Delivery::Unknown));
        }
        t.await.unwrap();
    }
    let huge = json!({"argv":["send","a","-t","x".repeat(remote::FRAME_CAP)]});
    assert!(
        wire::call(port, "tok", &huge, Instant::now() + Duration::from_secs(1))
            .await
            .is_err()
    );
}

#[tokio::test]
async fn tunnel_flush_serializes_competitors_and_never_replays_uncertain_delivery() {
    let f = Fixture::new();
    let ctx = f.context();
    let machine = json!({"name":"m","type":"ssh","host":"h"});
    let (l, port) = listener().await;
    f.put(
        "tunnels/m.json",
        json!({"state":"up","ts":remote::now(),"local_port":port}),
    );
    fs::write(f.0.join(".cam/tunnels/m.token"), "tok\n").unwrap();
    f.put(
        "tunnels/m/outbox/one.json",
        json!({"id":"one","argv":["capture","m:a"]}),
    );
    let server = tokio::spawn(async move {
        let (s, _) = l.accept().await.unwrap();
        let (_r, frame) = read_request(s).await;
        assert_eq!(frame["request"]["argv"], json!(["capture", "a"]));
    });
    let (a, b) = tokio::join!(ctx.tunnel_flush(&machine), ctx.tunnel_flush(&machine));
    let a = a.unwrap();
    let b = b.unwrap();
    assert_eq!(a.0 + b.0, 1);
    server.await.unwrap();
    assert!(remote::json_files(&ctx.machine_home("m").unwrap().join("outbox")).is_empty());
    let rows = ctx.tunnel_inbox("m").unwrap();
    assert_eq!(rows.len(), 1);
    assert!(rows[0].1["error"].as_str().unwrap().contains("not retried"));
    assert_eq!(rows[0].1["argv"], json!(["capture", "m:a"]));
    assert_eq!(ctx.tunnel_flush(&machine).await.unwrap(), (0, 0));
}
