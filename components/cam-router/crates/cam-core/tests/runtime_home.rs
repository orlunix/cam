use cam_core::{
    adapter::Adapter,
    runtime::Runtime,
    runtime_home::{self, MARKER},
};
use serde_json::{json, Value};
use std::{
    fs,
    os::unix::fs::{symlink, PermissionsExt},
    path::{Path, PathBuf},
};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let p = std::env::temp_dir().join(format!("cam-home-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&p).unwrap();
        Self(p)
    }
    fn runtime(&self) -> Runtime {
        Runtime::explicit(
            [
                ("HOME".into(), self.0.to_string_lossy().into_owned()),
                ("USER".into(), "cam-test".into()),
                ("PATH".into(), "/bin:/usr/bin".into()),
                ("CODEX_HOME".into(), "/other/parent/session".into()),
                ("CODEX_SQLITE_HOME".into(), "/other/database".into()),
            ]
            .into(),
            "/bin/sh".into(),
        )
    }
    fn adapter(&self) -> Adapter {
        let mut adapter = Adapter::load("codex", &self.0, false).unwrap().unwrap();
        adapter.data["runtime"]["local_links"] =
            json!([format!("tmp/arg0={}/local/arg0", self.0.display())]);
        adapter
    }
    fn donor(&self) -> PathBuf {
        let donor = self.0.join(".codex");
        fs::create_dir_all(&donor).unwrap();
        donor
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn mode(path: &Path) -> u32 {
    fs::metadata(path).unwrap().permissions().mode() & 0o777
}

#[test]
fn codex_snapshot_and_shared_links_never_modify_donor_or_inherit_parent_home() {
    let fixture = Fixture::new();
    let donor = fixture.donor();
    let original="check_for_update_on_startup = true\nallow_login_shell = true\n[profile]\ncheck_for_update_on_startup = true\n";
    fs::write(donor.join("config.toml"), original).unwrap();
    fs::write(donor.join("auth.json"), "private credentials").unwrap();
    let user_hooks = "{\"hooks\":{\"user-owned\":[\"preserve\"]}}";
    fs::write(donor.join("hooks.json"), user_hooks).unwrap();
    fs::create_dir(donor.join("skills")).unwrap();
    fs::create_dir(donor.join("sessions")).unwrap();
    let mut runtime = fixture.runtime();
    let info = runtime_home::configure("abcd1234", &fixture.adapter(), &mut runtime, None, true)
        .unwrap()
        .unwrap();
    let home = donor.join("abcd1234");
    assert_eq!(runtime.env["CODEX_HOME"], home.as_os_str());
    assert!(!runtime.env.contains_key("CODEX_SQLITE_HOME"));
    assert_eq!(info["donor_home"], json!(donor));
    assert_eq!(info["isolate_tool_home"], true);
    assert_eq!(mode(&home), 0o700);
    assert_eq!(mode(&home.join("config.toml")), 0o600);
    assert_eq!(
        fs::read_to_string(donor.join("config.toml")).unwrap(),
        original
    );
    let private = fs::read_to_string(home.join("config.toml")).unwrap();
    assert!(private.starts_with("check_for_update_on_startup = false\nallow_login_shell = false\n"));
    assert!(private.contains("[profile]\ncheck_for_update_on_startup = true"));
    assert!(!fs::symlink_metadata(home.join("config.toml"))
        .unwrap()
        .file_type()
        .is_symlink());
    assert_eq!(
        fs::read_link(home.join("auth.json")).unwrap(),
        donor.join("auth.json")
    );
    assert!(home.join("sessions").is_dir());
    // CAMC installs no tool hooks. A tool's existing user-owned file is shared
    // like auth/skills and must survive both preparation and overlay removal.
    assert_eq!(
        fs::read_link(home.join("hooks.json")).unwrap(),
        donor.join("hooks.json")
    );
    assert_eq!(
        fs::read_to_string(home.join("hooks.json")).unwrap(),
        user_hooks
    );
    assert!(runtime_home::remove(&info["overlay"], "wrong-owner").unwrap() == false);
    assert!(runtime_home::remove(&info["overlay"], "abcd1234").unwrap());
    assert!(donor.join("auth.json").exists());
    assert_eq!(
        fs::read_to_string(donor.join("hooks.json")).unwrap(),
        user_hooks
    );
    assert!(!home.exists());
}

#[test]
fn shared_home_bootstraps_links_before_publication_and_prunes_both_path_aliases() {
    let fixture = Fixture::new();
    let donor = fixture.donor();
    let local = fixture.0.join("local/arg0");
    let database = fixture.0.join("local/sqlite");
    fs::write(
        donor.join("config.toml"),
        format!("sqlite_home = '{}'\n", database.display()),
    )
    .unwrap();
    let mut runtime = fixture.runtime();
    runtime.env.insert(
        "PATH".into(),
        format!(
            "{}/bin:/bin:{}/sub:/usr/bin",
            donor.join("tmp/arg0").display(),
            local.display()
        )
        .into(),
    );
    let info = runtime_home::configure(
        "abcd1234",
        &fixture.adapter(),
        &mut runtime,
        Some(false),
        false,
    )
    .unwrap()
    .unwrap();
    assert_eq!(runtime.env["CODEX_HOME"], donor.as_os_str());
    assert_eq!(runtime.env["PATH"], "/bin:/usr/bin");
    assert_eq!(mode(&local), 0o700);
    assert_eq!(mode(&database), 0o700);
    assert!(donor.join("tmp/arg0").is_dir());
    assert_eq!(info["links"][0]["mode"], "0700");
    assert!(info.get("overlay").is_none());
    assert!(!donor.join("abcd1234").exists());
}

#[test]
fn existing_unowned_targets_and_symlink_configs_are_rejected_without_overwriting() {
    let fixture = Fixture::new();
    let donor = fixture.donor();
    let home = donor.join("abcd1234");
    fs::create_dir(&home).unwrap();
    fs::write(home.join("keep"), "keep me").unwrap();
    let mut runtime = fixture.runtime();
    assert!(
        runtime_home::configure("abcd1234", &fixture.adapter(), &mut runtime, None, false).is_err()
    );
    assert_eq!(fs::read_to_string(home.join("keep")).unwrap(), "keep me");
    assert!(!runtime_home::remove(&json!({"path":home,"root":donor}), "abcd1234").unwrap());
    let sibling = donor.join("other");
    fs::create_dir(&sibling).unwrap();
    symlink(&sibling, donor.join("efab1234")).unwrap();
    assert!(
        runtime_home::configure("efab1234", &fixture.adapter(), &mut runtime, None, false).is_err()
    );
    assert!(sibling.is_dir());
}

#[test]
fn failed_new_overlay_is_removed_and_donor_and_previous_home_are_preserved() {
    let fixture = Fixture::new();
    let donor = fixture.donor();
    fs::write(donor.join("config.toml"), "hello=true\n").unwrap();
    let mut config = fixture.adapter();
    config.data["runtime"]["local_links"] = json!(["../../escape=/tmp/never"]);
    let mut runtime = fixture.runtime();
    assert!(runtime_home::configure("abcd1234", &config, &mut runtime, None, false).is_err());
    assert!(!donor.join("abcd1234").exists());
    assert_eq!(
        fs::read_to_string(donor.join("config.toml")).unwrap(),
        "hello=true\n"
    );
    config.data["runtime"]["overlay"]["shared"] = json!(["../escape"]);
    assert!(runtime_home::configure("abcd1234", &config, &mut runtime, None, false).is_err());
    assert!(!donor.join("abcd1234").exists());
}

#[test]
fn reused_overlay_refreshes_only_private_config_and_does_not_link_other_agents() {
    let fixture = Fixture::new();
    let donor = fixture.donor();
    let config = fixture.adapter();
    fs::write(donor.join("config.toml"), "value=1\n").unwrap();
    let mut runtime = fixture.runtime();
    runtime_home::configure("aaaa1111", &config, &mut runtime, None, false).unwrap();
    fs::write(donor.join("aaaa1111/keep-session"), "session").unwrap();
    fs::write(donor.join("config.toml"), "value=2\n").unwrap();
    runtime_home::configure("bbbb2222", &config, &mut runtime, None, false).unwrap();
    assert!(!donor.join("bbbb2222/aaaa1111").exists());
    assert!(!fs::read_dir(donor.join("bbbb2222"))
        .unwrap()
        .any(|entry| entry
            .unwrap()
            .file_name()
            .to_string_lossy()
            .ends_with(".runtime.lock")));
    runtime_home::configure("aaaa1111", &config, &mut runtime, None, false).unwrap();
    assert!(fs::read_to_string(donor.join("aaaa1111/config.toml"))
        .unwrap()
        .contains("value=2"));
    assert_eq!(
        fs::read_to_string(donor.join("aaaa1111/keep-session")).unwrap(),
        "session"
    );
}

#[test]
fn local_links_cannot_traverse_a_private_home_symlink_or_replace_user_files() {
    let fixture = Fixture::new();
    let donor = fixture.donor();
    let outside = fixture.0.join("outside");
    fs::create_dir(&outside).unwrap();
    symlink(&outside, donor.join("tmp")).unwrap();
    let mut runtime = fixture.runtime();
    assert!(runtime_home::configure(
        "abcd1234",
        &fixture.adapter(),
        &mut runtime,
        Some(false),
        false
    )
    .is_err());
    assert!(!outside.join("arg0").exists());
    assert!(!donor.join(MARKER).exists());
}

#[test]
fn pi_optional_overlay_uses_private_settings_and_leaves_sessions_unshared() {
    let fixture = Fixture::new();
    let donor = fixture.0.join(".pi/agent");
    fs::create_dir_all(donor.join("sessions")).unwrap();
    fs::write(donor.join("settings.json"), "{\"theme\":\"dark\"}").unwrap();
    fs::write(donor.join("auth.json"), "{}").unwrap();
    let adapter = Adapter::load("pi", &fixture.0, false).unwrap().unwrap();
    let mut runtime = fixture.runtime();
    let shared = runtime_home::configure("abcd1234", &adapter, &mut runtime, None, false)
        .unwrap()
        .unwrap();
    assert_eq!(shared["isolate_tool_home"], false);
    let info = runtime_home::configure("abcd1234", &adapter, &mut runtime, Some(true), false)
        .unwrap()
        .unwrap();
    let home = donor.join("abcd1234");
    assert_eq!(runtime.env["PI_CODING_AGENT_DIR"], home.as_os_str());
    assert!(!home.join("sessions").exists());
    assert!(!fs::symlink_metadata(home.join("settings.json"))
        .unwrap()
        .file_type()
        .is_symlink());
    assert_eq!(
        info["overlay"]["shared"]["settings.json"],
        Value::String("copied".into())
    );
}

#[test]
fn requesting_isolation_for_an_adapter_without_a_runtime_fails_explicitly() {
    let fixture = Fixture::new();
    let mut runtime = fixture.runtime();
    let adapter = Adapter::load("claude", &fixture.0, false).unwrap().unwrap();
    assert!(
        runtime_home::configure("abcd1234", &adapter, &mut runtime, Some(true), false).is_err()
    );
    assert!(
        runtime_home::configure("abcd1234", &adapter, &mut runtime, Some(false), false)
            .unwrap()
            .is_none()
    );
}
