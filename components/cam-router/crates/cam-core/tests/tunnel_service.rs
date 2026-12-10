use cam_core::{
    legacy_remote::{
        self as remote,
        daemon::{self, Daemon},
        service, ssh, Context,
    },
    paths::CamPaths,
    runtime::Environment,
};
use serde_json::{json, Value};
use std::{
    fs,
    io::Write,
    os::unix::fs::{symlink, PermissionsExt},
    path::PathBuf,
    process::{Command, Stdio},
};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let p = std::env::temp_dir().join(format!("cam-tunnel-core-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(p.join(".cam")).unwrap();
        Self(p)
    }
    fn daemon(&self) -> Daemon {
        let mut env = Environment::new();
        env.insert("HOME".into(), self.0.as_os_str().to_owned());
        env.insert("PATH".into(), "/usr/bin:/bin".into());
        Daemon {
            context: Context::new(&CamPaths::from_home(&self.0), &env),
            executable: PathBuf::from("/bin/echo"),
        }
    }
    fn oracle(&self, script: &str, value: &Value) -> Value {
        let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
        let mut child=Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_|"python3".into())).args(["-B","-c",&format!("import json,sys\nsys.path.insert(0,sys.argv[1])\nfrom camc_pkg import tunnel\ndata=json.load(sys.stdin)\n{script}")]).arg(source).env("HOME",&self.0).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn().unwrap();
        child
            .stdin
            .take()
            .unwrap()
            .write_all(&serde_json::to_vec(value).unwrap())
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
        let _ = fs::remove_dir_all(self.daemon().context.node_dir());
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn args(a: &[&str]) -> Vec<String> {
    a.iter().map(|s| s.to_string()).collect()
}

#[tokio::test]
async fn authentication_allowlist_and_responses_match_the_reference() {
    let f = Fixture::new();
    let d = f.daemon();
    let frames = json!([null,{"token":"wrong","request":{"id":"auth","argv":["list"]}},{"token":"token"},{"token":"token","request":{"id":"empty","argv":[]}},{"token":"token","request":{"id":"proto","proto":2,"argv":["list"]}},{"token":"token","request":{"id":"verb","argv":["run"]}},{"token":"token","request":{"id":"prefix","argv":["status","node:a"]}},{"token":"token","request":{"id":"msg","argv":["msg","read"]}},{"token":"token","request":{"id":"ok","argv":["list"]}}]);
    let expected=f.oracle(r#"
s=tunnel.TunnelServer.__new__(tunnel.TunnelServer)
s.token='token';s.audit=__import__('os').path.join(__import__('os').environ['HOME'],'source-audit.jsonl');s.exec_fn=lambda argv,timeout:(0,'_tunnel_exec '+ ' '.join(argv)+'\n','')
print(json.dumps([s.tunnel_dispatch(frame) for frame in data]))
"#,&frames);
    let mut responses = Vec::new();
    for frame in frames.as_array().unwrap() {
        responses.push(d.service_dispatch(frame, "token").await);
    }
    assert_eq!(json!(responses), expected);
    assert!(service::validate(&args(&["list", "--all"])).is_some());
    let audit = fs::read_to_string(f.0.join(".cam/logs/tunnel-serve-audit.jsonl")).unwrap();
    assert!(!audit.contains("\"token\""));
    assert!(!audit.contains("wrong"));
}

#[tokio::test]
async fn duplicate_and_interrupted_requests_never_execute_twice() {
    let f = Fixture::new();
    let mut d = f.daemon();
    let script = f.0.join("executor");
    fs::write(
        &script,
        format!(
            "#!/bin/sh\nprintf 'run\\n' >> {}\nprintf 'PONG\\n'\n",
            shell_words::quote(f.0.join("counter").to_str().unwrap())
        ),
    )
    .unwrap();
    fs::set_permissions(&script, fs::Permissions::from_mode(0o700)).unwrap();
    d.executable = script;
    let req = json!({"token":"t","request":{"id":"../opaque/id","argv":["list"]}});
    let (a, b) = tokio::join!(d.service_dispatch(&req, "t"), d.service_dispatch(&req, "t"));
    assert_eq!(a, b);
    assert_eq!(a["text"], "PONG");
    assert_eq!(fs::read_to_string(f.0.join("counter")).unwrap(), "run\n");
    let changed = json!({"token":"t","request":{"id":"../opaque/id","argv":["list","--json"]}});
    assert!(d.service_dispatch(&changed, "t").await["error"]
        .as_str()
        .unwrap()
        .contains("reused"));
    let path = remote::json_files(&f.0.join(".cam/tunnel/requests"))
        .pop()
        .unwrap();
    let mut row = remote::read_json(&path).unwrap();
    row.as_object_mut().unwrap().remove("response");
    remote::write_json(&path, &row).unwrap();
    assert!(d.service_dispatch(&req, "t").await["error"]
        .as_str()
        .unwrap()
        .contains("not retried"));
    fs::write(&path, "{").unwrap();
    assert!(d.service_dispatch(&req, "t").await["error"]
        .as_str()
        .unwrap()
        .contains("damaged"));
    assert_eq!(fs::read_to_string(f.0.join("counter")).unwrap(), "run\n");
}

#[test]
fn tokens_are_stable_private_and_refuse_symlinks() {
    let f = Fixture::new();
    let path = f.0.join(".cam/tunnel/token");
    let first = daemon::private_token(&path).unwrap();
    assert_eq!(first, daemon::private_token(&path).unwrap());
    assert_eq!(first.len(), 32);
    assert_eq!(
        fs::metadata(&path).unwrap().permissions().mode() & 0o777,
        0o600
    );
    let link = f.0.join(".cam/tunnel/link");
    symlink(&path, &link).unwrap();
    assert!(daemon::private_token(&link).is_err());
}

#[test]
fn runtime_cards_are_node_local_and_foreign_home_cards_are_not_usable() {
    let f = Fixture::new();
    let d = f.daemon();
    let node = d.context.ensure_node_dir().unwrap();
    assert!(!node.starts_with(&f.0));
    assert_eq!(
        fs::metadata(&node).unwrap().permissions().mode() & 0o777,
        0o700
    );
    remote::write_json(
        &f.0.join(".cam/tunnels/peer.json"),
        &json!({"state":"up","hostname":"foreign.invalid","local_port":123,"ts":remote::now()}),
    )
    .unwrap();
    assert!(d.context.tunnel_connection("peer").unwrap().is_none());
    let native =
        json!({"state":"down","hostname":cam_core::info::hostname().unwrap(),"ts":remote::now()});
    d.context.publish_keeper("peer", &native).unwrap();
    assert_eq!(d.context.tunnel_card("peer").unwrap(), Some(native));
    assert!(d
        .identity(&json!({"pid":std::process::id()}), "_tunnel_keep", "peer")
        .is_none());
}

#[test]
fn ssh_arguments_quote_paths_and_keep_the_forward_in_the_foreground() {
    let f = Fixture::new();
    let d = f.daemon();
    let machine = json!({"name":"peer","host":"example.invalid","user":"some-user","port":2222,"key_file":"~/.ssh/key with space","remote_home":"/tmp/home with 'quote'","camc_path":"/tmp/native binary"});
    let command = ssh::serve_command(&machine);
    assert!(!command.contains("python"));
    assert!(!command.contains("bash"));
    let words = shell_words::split(&command).unwrap();
    assert_eq!(&words[..2], ["/bin/sh", "-c"]);
    assert!(words[2].contains("exec '/tmp/native binary' tunnel serve --ensure"));
    let args = ssh::forward_args(&d.context, &machine, 42345, 42177)
        .unwrap()
        .into_iter()
        .map(|v| v.to_string_lossy().into_owned())
        .collect::<Vec<_>>();
    assert!(args.contains(&"ControlPersist=no".into()));
    assert!(args.contains(&"ControlMaster=yes".into()));
    assert!(args.contains(&"BatchMode=yes".into()));
    assert!(args.contains(&"127.0.0.1:42345:127.0.0.1:42177".into()));
    assert_eq!(args.last().unwrap(), "some-user@example.invalid");
    assert!(ssh::control_path(&d.context, &machine).as_os_str().len() < 80);
    let mut alias = machine.clone();
    alias["name"] = json!("other-alias");
    assert_ne!(
        ssh::control_path(&d.context, &machine),
        ssh::control_path(&d.context, &alias)
    );
    assert!(ssh::target(&json!({"host":"-oProxyCommand=anything"})).is_err());
}

#[tokio::test]
async fn free_port_selection_matches_the_reference_hash_and_explicit_override() {
    let f = Fixture::new();
    let d = f.daemon();
    let m = json!({"name":"port-reference"});
    let expected = f
        .oracle(
            "print(json.dumps(tunnel._pick_local_port(data,probe=lambda _:False)))",
            &m,
        )
        .as_u64()
        .unwrap() as u16;
    let listener = tokio::net::TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, expected))
        .await
        .ok();
    let chosen = d.pick_local_port(&m).await.unwrap();
    assert_ne!(chosen, expected);
    assert_eq!(
        d.pick_local_port(&json!({"name":"peer","tunnel_port":43123}))
            .await
            .unwrap(),
        43123
    );
    drop(listener);
}
