//! Resource parity and preservation. Every writable path belongs to this test.
use cam_core::{adapter, paths::CamPaths, record::AgentRecord, resources};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs,
    os::unix::fs::{symlink, PermissionsExt},
    path::PathBuf,
    process::Command,
    time::Duration,
};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("cam-resources-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
    fn paths(&self) -> CamPaths {
        CamPaths::from_home(self.0.join("home"))
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn inventory_and_all_embedded_files_match_the_python_source() {
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    let output = Command::new(
        std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()),
    )
    .args(["-B", "-c", "import json,sys;sys.path.insert(0,sys.argv[1]);from camc_pkg import skills;print(json.dumps([skills.list_skills(),skills._EMBEDDED_SKILLS]))"])
    .arg(source)
    .output()
    .unwrap();
    assert!(output.status.success(), "{:?}", output);
    let expected: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json!(resources::skills()), expected[0]);
    let files = resources::SKILL_ASSETS
        .iter()
        .map(|(name, files)| (*name, files.iter().copied().collect::<BTreeMap<_, _>>()))
        .collect::<BTreeMap<_, _>>();
    assert_eq!(json!(files), expected[1]);
}

#[test]
fn config_templates_preserve_user_edits_until_explicit_force() {
    let root = Fixture::new();
    let configs = root.0.join("configs");
    fs::create_dir(&configs).unwrap();
    fs::write(configs.join("claude.toml"), "user customization").unwrap();
    let first = resources::install_configs(&configs, false, false);
    assert_eq!(first["claude.toml"], "skipped_exists");
    assert_eq!(
        fs::read_to_string(configs.join("claude.toml")).unwrap(),
        "user customization"
    );
    assert_eq!(first.values().filter(|v| *v == "created").count(), 3);
    assert_eq!(
        resources::install_configs(&configs, false, true)
            .values()
            .filter(|v| *v == "created")
            .count(),
        3
    );
    assert!(resources::install_configs(&configs, true, false)
        .values()
        .all(|v| v == "overwritten"));
    for (name, text) in adapter::ADAPTER_ASSETS {
        assert_eq!(fs::read_to_string(configs.join(name)).unwrap(), *text);
    }
    assert!(!configs.join("context.json").exists());
}

#[tokio::test]
async fn skills_skip_custom_roots_and_force_replaces_links_without_deleting_extras() {
    let root = Fixture::new();
    let paths = root.paths();
    let work = root.0.join("work");
    fs::create_dir(&work).unwrap();
    let (name, assets) = resources::SKILL_ASSETS[0];
    let output = work.join(".claude/skills").join(name);
    let donor = root.0.join("donor");
    fs::create_dir_all(output.parent().unwrap()).unwrap();
    fs::create_dir(&donor).unwrap();
    fs::write(donor.join("SKILL.md"), "user donor").unwrap();
    symlink(&donor, &output).unwrap();
    let first = resources::install_skills(&paths, &work, ".claude", false).await;
    assert_eq!(first[name], "skipped_exists");
    assert!(output.is_symlink());
    let forced = resources::install_skills(&paths, &work, ".claude", true).await;
    assert_eq!(forced[name], "overwritten");
    assert!(!output.is_symlink());
    assert_eq!(
        fs::read_to_string(donor.join("SKILL.md")).unwrap(),
        "user donor"
    );
    fs::write(output.join(".nfs-user-extra"), "keep").unwrap();
    fs::write(output.join("SKILL.md"), "edited").unwrap();
    assert_eq!(
        resources::install_skills(&paths, &work, ".claude", false).await[name],
        "skipped_exists"
    );
    assert_eq!(
        fs::read_to_string(output.join("SKILL.md")).unwrap(),
        "edited"
    );
    resources::install_skills(&paths, &work, ".claude", true).await;
    for (relative, text) in assets {
        assert_eq!(fs::read_to_string(output.join(relative)).unwrap(), *text);
    }
    assert_eq!(
        fs::read_to_string(output.join(".nfs-user-extra")).unwrap(),
        "keep"
    );
    fs::remove_dir_all(&output).unwrap();
    symlink(root.0.join("missing-donor"), &output).unwrap();
    assert!(
        !resources::install_skills(&paths, &work, ".claude", true).await[name]
            .starts_with("error:")
    );
    assert!(!output.is_symlink());
    assert!(!root.0.join("missing-donor").exists());
}

#[tokio::test]
async fn workspace_install_lock_yields_and_cancellation_does_not_leak_the_lease() {
    let root = Fixture::new();
    let paths = root.paths();
    let work = root.0.join("work");
    fs::create_dir(&work).unwrap();
    let first = resources::prepare_skills(&paths, &work, ".agents")
        .await
        .unwrap();
    let pending = resources::prepare_skills(&paths, &work, ".agents");
    assert!(tokio::time::timeout(Duration::from_millis(80), pending)
        .await
        .is_err());
    assert!(!work.join(".agents").exists());
    drop(first);
    let next = tokio::time::timeout(
        Duration::from_secs(1),
        resources::prepare_skills(&paths, &work, ".agents"),
    )
    .await
    .unwrap()
    .unwrap();
    assert!(next.install(false).values().all(|s| s == "created"));
    let lock = fs::read_dir(paths.cam_dir.join("pids"))
        .unwrap()
        .next()
        .unwrap()
        .unwrap()
        .path();
    assert_eq!(
        fs::metadata(lock).unwrap().permissions().mode() & 0o777,
        0o600
    );
}

#[tokio::test]
async fn heal_refreshes_each_local_tool_workspace_even_when_stopped_and_skips_foreign() {
    let root = Fixture::new();
    let paths = root.paths();
    let mut records = Vec::new();
    for (tool, directory) in [
        ("claude", ".claude"),
        ("codex", ".codex"),
        ("cursor", ".cursor"),
        ("pi", ".agents"),
    ] {
        let work = root.0.join(tool);
        fs::create_dir(&work).unwrap();
        let (name, _) = resources::SKILL_ASSETS[0];
        fs::create_dir_all(work.join(directory).join("skills").join(name)).unwrap();
        fs::write(
            work.join(directory)
                .join("skills")
                .join(name)
                .join("SKILL.md"),
            "stale",
        )
        .unwrap();
        records.push(AgentRecord::new(json!({"id":tool,"status":"dead","state":"stopped","context_path":work,"task":{"tool":tool}})).unwrap());
    }
    let foreign = root.0.join("foreign");
    fs::create_dir(&foreign).unwrap();
    records.push(
        AgentRecord::new(
            json!({"id":"foreign","hostname":"foreign.invalid","context_path":foreign}),
        )
        .unwrap(),
    );
    records.push(
        AgentRecord::new(json!({"id":"missing","context_path":root.0.join("absent")})).unwrap(),
    );
    assert_eq!(
        resources::refresh_local_skills(&paths, &records)
            .await
            .unwrap(),
        4
    );
    for record in &records[..4] {
        let work = PathBuf::from(record.text("context_path").unwrap());
        let tool = record.task_field("tool").unwrap().as_str().unwrap();
        let adapter = adapter::Adapter::load(tool, &paths.cam_dir.join("configs"), false)
            .unwrap()
            .unwrap();
        for (name, files) in resources::SKILL_ASSETS {
            for (relative, text) in *files {
                assert_eq!(
                    fs::read_to_string(
                        work.join(adapter.config_dir())
                            .join("skills")
                            .join(name)
                            .join(relative)
                    )
                    .unwrap(),
                    *text
                );
            }
        }
    }
    assert_eq!(fs::read_dir(foreign).unwrap().count(), 0);
}
