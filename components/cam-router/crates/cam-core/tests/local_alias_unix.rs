use cam_core::{
    record::{self, AgentRecord},
    server_client,
    store::AgentStore,
};
use cam_json::{unix_json as json, UnixText};
use std::fs;

#[test]
fn byte_aliases_keep_store_precedence_and_server_ambiguity_and_locality() {
    let directory = std::env::temp_dir().join(format!("cam-local-alias-{}", uuid::Uuid::new_v4()));
    fs::create_dir(&directory).unwrap();
    struct Cleanup(std::path::PathBuf);
    impl Drop for Cleanup {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    let _cleanup = Cleanup(directory.clone());
    let store = AgentStore::new(directory.join("agents.json"));
    let name = UnixText::parse_json(r#""Alpha-\udcff""#).unwrap();
    let mut longer = name.clone();
    longer.push_str("-more");
    let first =
        AgentRecord::new(json!({"id":"first-id","hostname":"local","task":{"name":name}})).unwrap();
    let second =
        AgentRecord::new(json!({"id":"second-id","hostname":"local","task":{"name":longer}}))
            .unwrap();
    store.save(first.clone()).unwrap();
    store.save(second.clone()).unwrap();
    let upper = UnixText::parse_json(r#""ALPHA-\udcff""#).unwrap();
    assert_eq!(
        store.get_text(&upper).unwrap().unwrap().id(),
        Some("first-id")
    );
    assert_eq!(
        server_client::local_agent_text(&store, &upper, "local")
            .unwrap()
            .unwrap()
            .id(),
        Some("first-id")
    );
    let prefix = UnixText::from("AlPhA-");
    assert!(record::resolve_text(&[first.clone(), second], &prefix).is_none());
    assert!(server_client::local_agent_text(&store, &prefix, "local").is_err());
    store
        .save(
            AgentRecord::new(json!({"id":"second-id","hostname":"local","task":{"name":name}}))
                .unwrap(),
        )
        .unwrap();
    assert_eq!(
        store.get_text(&upper).unwrap().unwrap().id(),
        Some("first-id")
    );
    assert!(server_client::local_agent_text(&store, &upper, "local").is_err());
    store
        .save(
            AgentRecord::new(json!({"id":"second-id","hostname":"foreign","task":{"name":name}}))
                .unwrap(),
        )
        .unwrap();
    assert_eq!(
        server_client::local_agent_text(&store, &upper, "local")
            .unwrap()
            .unwrap()
            .id(),
        Some("first-id")
    );

    let paths = cam_core::paths::CamPaths::from_home(&directory);
    let routed = AgentStore::new(paths.agents());
    let colon_name = UnixText::parse_json(r#""peer:\udcff""#).unwrap();
    routed
        .save(AgentRecord::new(json!({"id":"route-local","task":{"name":colon_name}})).unwrap())
        .unwrap();
    let context =
        cam_core::legacy_remote::Context::new(&paths, &cam_core::runtime::Environment::new());
    let argv = vec![
        std::ffi::OsString::from("capture"),
        colon_name.to_os_string().unwrap(),
    ];
    assert!(!context.needs_remote(&argv).unwrap());
    fs::write(
        paths.cam_dir.join("machines.json"),
        r#"[{"type":"ssh","name":"peer","host":"peer.invalid"}]"#,
    )
    .unwrap();
    assert!(
        context.needs_remote(&argv).unwrap(),
        "registered machine prefix keeps priority over a local colon name"
    );
}
