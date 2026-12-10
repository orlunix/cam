use cam_core::{
    paths::CamPaths,
    runtime::Environment,
    server_client::{self, Connection},
    store::AgentStore,
};
use serde_json::{json, Value};
use std::{
    fs,
    os::unix::fs::PermissionsExt,
    path::PathBuf,
    time::{Duration, Instant},
};
use tokio::{
    io::BufReader,
    net::{UnixListener, UnixStream},
};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("cam-ipc-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(path.join(".cam/server")).unwrap();
        Self(path)
    }
    fn paths(&self) -> CamPaths {
        CamPaths::from_home(&self.0)
    }
    fn listen(&self) -> (PathBuf, UnixListener) {
        let path = self.0.join("server.sock");
        let listener = UnixListener::bind(&path).unwrap();
        (path, listener)
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
async fn read(peer: &mut BufReader<UnixStream>) -> Value {
    cam_protocol::read_frame(peer).await.unwrap().0
}
async fn write(peer: &mut BufReader<UnixStream>, value: &Value) {
    cam_protocol::write_frame(peer.get_mut(), value)
        .await
        .unwrap();
}
async fn hello(listener: UnixListener) -> BufReader<UnixStream> {
    let mut peer = BufReader::new(listener.accept().await.unwrap().0);
    assert_eq!(
        read(&mut peer).await,
        json!({"type":"hello","version":1,"role":"camc"})
    );
    write(
        &mut peer,
        &json!({"type":"hello","version":1,"node_id":"local"}),
    )
    .await;
    peer
}
fn request() -> Value {
    server_client::request(
        "local",
        json!({"node_id":"remote","agent_id":"abc12345"}),
        "agent.capture",
        json!({"lines":500}),
        30.0,
    )
}
fn response(request: &Value) -> Value {
    json!({"version":1,"type":"message","message_id":server_client::new_id(),"reply_to":request["message_id"],"source":request["target"],"target":{"node_id":"local","receiver_id":"operation.results"},"operation":"operation.result","expires_at":cam_protocol::stamp(cam_protocol::now()+60),"payload":{"status":"ok","stdout":"你好\n","stderr":"warning\n","exit_code":7}})
}

#[tokio::test]
async fn real_unix_protocol_resolves_once_and_returns_stdout_stderr_and_exact_exit_code() {
    let fixture = Fixture::new();
    let (path, listener) = fixture.listen();
    let server = tokio::spawn(async move {
        let mut peer = hello(listener).await;
        assert_eq!(
            read(&mut peer).await,
            json!({"type":"resolve","node":"remote","agent":"name"})
        );
        write(
            &mut peer,
            &json!({"type":"resolved","node_id":"remote","agent_id":"abc12345"}),
        )
        .await;
        let message = read(&mut peer).await;
        assert_eq!(message["operation"], "agent.capture");
        write(&mut peer, &response(&message)).await;
        // Once the request has been accepted, there must be no retry frame.
        assert!(cam_protocol::read_frame(&mut peer).await.is_err());
    });
    let mut client = Connection::connect(&path, 1.0).await.unwrap();
    assert_eq!(
        client.resolve(Some("remote"), Some("name")).await.unwrap(),
        json!({"node_id":"remote","agent_id":"abc12345"})
    );
    let result = client.submit(&request(), false).await.unwrap();
    assert_eq!(
        (result.stdout.as_str(), result.stderr.as_str(), result.code),
        ("你好\n", "warning\n", 7)
    );
    drop(client);
    server.await.unwrap();
}

#[tokio::test]
async fn unrelated_or_malformed_results_fail_without_resubmission() {
    for case in [
        "correlation",
        "node",
        "agent",
        "receiver",
        "same-id",
        "bool-exit",
        "float-exit",
        "large-exit",
        "unknown-success",
        "payload",
        "expired",
    ] {
        let fixture = Fixture::new();
        let (path, listener) = fixture.listen();
        let server = tokio::spawn(async move {
            let mut peer = hello(listener).await;
            let message = read(&mut peer).await;
            let mut result = response(&message);
            match case {
                "correlation" => result["reply_to"] = json!("unrelated"),
                "node" => result["source"]["node_id"] = json!("other"),
                "agent" => result["source"]["agent_id"] = json!("other"),
                "receiver" => result["target"]["receiver_id"] = json!("other"),
                "same-id" => result["message_id"] = message["message_id"].clone(),
                "bool-exit" => result["payload"]["exit_code"] = json!(true),
                "float-exit" => result["payload"]["exit_code"] = json!(7.0),
                "large-exit" => result["payload"]["exit_code"] = json!(256),
                "unknown-success" => {
                    result["payload"]["status"] = json!("unknown");
                    result["payload"]["exit_code"] = json!(0);
                }
                "payload" => result["payload"]["stdout"] = json!([]),
                "expired" => result["expires_at"] = json!("2000-01-01T00:00:00Z"),
                _ => unreachable!(),
            }
            write(&mut peer, &result).await;
            assert!(
                cam_protocol::read_frame(&mut peer).await.is_err(),
                "retried {case}"
            );
        });
        let mut client = Connection::connect(&path, 1.0).await.unwrap();
        assert!(
            client.submit(&request(), false).await.is_err(),
            "accepted {case}"
        );
        drop(client);
        server.await.unwrap();
    }
}

#[tokio::test]
async fn pending_frames_cannot_extend_the_original_deadline() {
    let fixture = Fixture::new();
    let (path, listener) = fixture.listen();
    let server = tokio::spawn(async move {
        let mut peer = hello(listener).await;
        let message = read(&mut peer).await;
        let mut result = response(&message);
        result["payload"]["status"] = json!("pending");
        for _ in 0..20 {
            if cam_protocol::write_frame(peer.get_mut(), &result)
                .await
                .is_err()
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
    });
    let mut client = Connection::connect(&path, 0.12).await.unwrap();
    let start = Instant::now();
    let error = client
        .submit(&request(), false)
        .await
        .err()
        .unwrap()
        .to_string();
    assert!(error.contains("timed out"), "{error}");
    assert!(start.elapsed() < Duration::from_millis(450));
    drop(client);
    server.await.unwrap();
}

#[tokio::test]
async fn message_wait_ignores_delivery_receipt_then_accepts_correlated_agent_reply() {
    let fixture = Fixture::new();
    let (path, listener) = fixture.listen();
    let server = tokio::spawn(async move {
        let mut peer = hello(listener).await;
        let message = read(&mut peer).await;
        let mut delivered = response(&message);
        delivered["payload"]["kind"] = json!("delivery");
        delivered["payload"]["exit_code"] = json!(0);
        write(&mut peer, &delivered).await;
        let mut answer = delivered;
        answer["message_id"] = json!(server_client::new_id());
        answer["operation"] = json!("message.send");
        answer["target"] = message["source"].clone();
        answer["payload"] = json!({"args":{"text":"actual reply"}});
        write(&mut peer, &answer).await;
    });
    let mut client = Connection::connect(&path, 1.0).await.unwrap();
    let mut message = request();
    message["operation"] = json!("message.send");
    message["source"]["agent_id"] = json!("sender01");
    let result = client.submit(&message, true).await.unwrap();
    assert_eq!(result.stdout, "actual reply\n");
    assert_eq!(result.code, 0);
    server.await.unwrap();
}

#[test]
fn local_lookup_ignores_foreign_names_but_rejects_local_ambiguity() {
    let fixture = Fixture::new();
    let paths = fixture.paths();
    fs::write(
        paths.agents(),
        serde_json::to_vec(&json!([
            {"id":"foreign","name":"same","hostname":"other"},
            {"id":"local001","name":"same","hostname":"host","tmux_session":"session"},
            {"id":"local002","name":"second","hostname":"host"}
        ]))
        .unwrap(),
    )
    .unwrap();
    let store = AgentStore::new(paths.agents());
    assert_eq!(
        server_client::local_agent(&store, "same", "host")
            .unwrap()
            .unwrap()
            .id(),
        Some("local001")
    );
    assert_eq!(
        server_client::local_agent(&store, "session", "host")
            .unwrap()
            .unwrap()
            .id(),
        Some("local001")
    );
    assert!(server_client::local_agent(&store, "local00", "host").is_err());
    assert!(server_client::local_agent(&store, "foreign", "host")
        .unwrap()
        .is_none());
}

#[test]
fn endpoint_discovery_honors_private_card_and_explicit_override() {
    let fixture = Fixture::new();
    let paths = fixture.paths();
    let mut env = Environment::new();
    let card = paths.cam_dir.join("server").join(format!(
        "endpoint-{}.json",
        cam_core::info::hostname().unwrap()
    ));
    fs::write(&card, b"{\"socket\":\"~/owned.sock\"}").unwrap();
    fs::set_permissions(&card, fs::Permissions::from_mode(0o600)).unwrap();
    assert_eq!(
        server_client::endpoint(&paths, &env).unwrap(),
        Some(paths.home.join("owned.sock"))
    );
    fs::set_permissions(&card, fs::Permissions::from_mode(0o666)).unwrap();
    assert!(server_client::endpoint(&paths, &env).unwrap().is_none());
    env.insert("CAM_SERVER_SOCKET".into(), "~/override.sock".into());
    assert_eq!(
        server_client::endpoint(&paths, &env).unwrap(),
        Some(paths.home.join("override.sock"))
    );
}

#[tokio::test]
async fn shared_home_contexts_are_node_scoped_and_duplicate_transport_turns_are_ignored() {
    let fixture = Fixture::new();
    let paths = fixture.paths();
    let mut message = request();
    message["operation"] = json!("message.send");
    message["payload"] = json!({"args":{"text":"first"}});
    message["thread_id"] = message["message_id"].clone();
    server_client::save_context(&paths, &message, "outgoing").unwrap();
    server_client::save_context(&paths, &message, "incoming").unwrap();
    let id = message["message_id"].as_str().unwrap();
    assert!(server_client::has_context(&paths, id).unwrap());
    for node in ["local", "remote"] {
        let path = server_client::context_dir(&paths, Some(node)).join(format!("{id}.json"));
        assert_eq!(
            fs::metadata(path).unwrap().permissions().mode() & 0o777,
            0o600
        );
    }
    let mut workers = Vec::new();
    for _ in 0..6 {
        let paths = paths.clone();
        let message = message.clone();
        workers.push(tokio::spawn(async move {
            server_client::record_turn(&paths, &message).await.unwrap();
        }));
    }
    for worker in workers {
        worker.await.unwrap();
    }
    let ledger = cam_core::messages::ledger::Ledger::new(&paths);
    assert_eq!(ledger.turns(id).len(), 1);
    let mut second = message.clone();
    second["message_id"] = json!(server_client::new_id());
    second["payload"]["args"]["text"] = json!("follow-up");
    server_client::record_turn(&paths, &second).await.unwrap();
    server_client::save_context(&paths, &second, "outgoing").unwrap();
    assert_eq!(ledger.turns(id).len(), 2);
    assert_eq!(ledger.turns(id)[1]["seq"], 2);
    let saved: Value = serde_json::from_slice(
        &fs::read(server_client::context_dir(&paths, Some("local")).join(format!("{id}.json")))
            .unwrap(),
    )
    .unwrap();
    assert_eq!(saved["message"]["message_id"], second["message_id"]);
    assert!(server_client::has_context(&paths, "../../escape").is_ok_and(|found| !found));
}
