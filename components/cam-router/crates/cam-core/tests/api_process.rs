//! Startup errors must reap their children; registry status is not revocation.
use cam_core::{
    api::process::{self as proxy, ManagedProxy},
    paths::CamPaths,
    process,
    record::AgentRecord,
    runtime::Environment,
    store::AgentStore,
};
use serde_json::json;
use std::{fs, os::unix::fs::PermissionsExt, path::PathBuf, time::Duration};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let root = std::env::temp_dir().join(format!("cam-api-process-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&root).unwrap();
        Self(root)
    }
    fn child(&self, output: &str) -> PathBuf {
        let path = self.0.join("child");
        fs::write(
            &path,
            format!(
                "#!/bin/sh\necho $$ > {}\n{output}\nexec /bin/sleep 30\n",
                shell_words::quote(self.0.join("pid").to_str().unwrap())
            ),
        )
        .unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o700)).unwrap();
        path
    }
    fn assert_reaped(&self) {
        let pid = fs::read_to_string(self.0.join("pid")).unwrap();
        assert!(!PathBuf::from(format!("/proc/{}", pid.trim())).exists());
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[tokio::test]
async fn failed_proxy_startup_reaps_timeout_invalid_port_and_unverified_owner() {
    for (output, message) in [
        ("", "timed out"),
        ("echo invalid-port", "valid port"),
        ("echo 12345", "verify API proxy owner"),
    ] {
        let fixture = Fixture::new();
        let result = ManagedProxy::start(
            &CamPaths::from_home(&fixture.0),
            &fixture.child(output),
            "1234abcd",
            "generation",
            &json!({}),
            &Environment::new(),
            Duration::from_millis(600),
        )
        .await;
        assert!(result.err().unwrap().to_string().contains(message));
        fixture.assert_reaped();
    }
}

#[tokio::test]
async fn cancelling_proxy_startup_reaps_without_waiting_for_its_deadline() {
    let fixture = Fixture::new();
    let child = fixture.child("");
    let paths = CamPaths::from_home(&fixture.0);
    let env = Environment::new();
    let plan = json!({});
    let (sender, receiver) = tokio::sync::watch::channel(false);
    let cancel = async {
        for _ in 0..200 {
            if fs::read_to_string(fixture.0.join("pid"))
                .map(|pid| !pid.trim().is_empty())
                .unwrap_or(false)
            {
                sender.send(true).unwrap();
                return;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        panic!("fixture child did not start");
    };
    let start = process::with_cancellation(
        receiver,
        ManagedProxy::start(
            &paths,
            &child,
            "1234abcd",
            "generation",
            &plan,
            &env,
            Duration::from_secs(30),
        ),
    );
    let (result, _) = tokio::time::timeout(Duration::from_secs(4), async {
        tokio::join!(start, cancel)
    })
    .await
    .unwrap();
    assert!(result.err().unwrap().to_string().contains("cancelled"));
    fixture.assert_reaped();
}

#[tokio::test]
async fn proxy_revocation_requires_positive_evidence_not_stale_dead_or_corrupt_registry() {
    let fixture = Fixture::new();
    let paths = CamPaths::from_home(&fixture.0);
    let store = AgentStore::new(paths.agents());
    let record = AgentRecord::new(
        json!({"id":"1234abcd","launch_id":"first", "status":"dead", "state":"failed", "api":{}}),
    )
    .unwrap();
    store.save(record.clone()).unwrap();
    assert!(!proxy::revoked(&record, "first"));
    let wait = proxy::wait_revoked(&paths, "1234abcd", "first");
    tokio::pin!(wait);
    assert!(tokio::time::timeout(Duration::from_millis(100), &mut wait)
        .await
        .is_err());
    fs::write(paths.agents(), b"{corrupt").unwrap();
    assert!(tokio::time::timeout(Duration::from_millis(350), &mut wait)
        .await
        .is_err());
    fs::write(
        paths.agents(),
        serde_json::to_vec(&vec![record.clone()]).unwrap(),
    )
    .unwrap();
    // A stale launch's revoke must never revoke its replacement.
    let replacement =
        AgentRecord::new(json!({"id":"1234abcd","launch_id":"second", "api":{}})).unwrap();
    store.save(replacement.clone()).unwrap();
    proxy::revoke(&store, &record).unwrap();
    assert!(!proxy::revoked(
        &store.get("1234abcd").unwrap().unwrap(),
        "second"
    ));
    tokio::time::timeout(Duration::from_secs(1), &mut wait)
        .await
        .unwrap();
    proxy::revoke(&store, &replacement).unwrap();
    assert!(proxy::revoked(
        &store.get("1234abcd").unwrap().unwrap(),
        "second"
    ));
    store.remove("1234abcd").unwrap();
    tokio::time::timeout(
        Duration::from_secs(1),
        proxy::wait_revoked(&paths, "1234abcd", "second"),
    )
    .await
    .unwrap();
}
