use cam_core::{
    adapter::Adapter,
    api::{metadata, profiles::Document, runtime as api_runtime},
    paths::CamPaths,
    runtime::Runtime,
    runtime_home,
};
use serde_json::{json, Value};
use std::{
    fs,
    io::Write,
    path::PathBuf,
    process::{Command, Stdio},
};
struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let root = std::env::temp_dir().join(format!("cam-api-runtime-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(root.join(".cam")).unwrap();
        fs::create_dir(root.join(".codex")).unwrap();
        Self(root)
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn reference(script: &str, input: &Value) -> Value {
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    let mut child =
        Command::new(std::env::var("CAMC_REFERENCE_PYTHON").unwrap_or_else(|_| "python3".into()))
            .args(["-B", "-c", script])
            .arg(source)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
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
    cam_json::parse(&out.stdout).unwrap()
}
fn document(paths: &CamPaths) -> Document {
    let mut doc = Document::seed();
    doc.refresh().unwrap();
    for name in ["glm-5.2", "deepseek-v4-flash", "kimi-k3"] {
        doc.data["apis"][name]["enabled"] = json!(true);
    }
    let bytes = serde_json::to_vec(&doc.data).unwrap();
    fs::write(paths.cam_dir.join("api-models.json"), &bytes).unwrap();
    Document::parse(&bytes).unwrap()
}
#[test]
fn enabled_plans_keep_native_endpoint_alias_and_tool_environment_contracts() {
    let fixture = Fixture::new();
    let paths = CamPaths::from_home(&fixture.0);
    let doc = document(&paths);
    let cases = json!([
        ["claude", "glm52"],
        ["codex", "glm52"],
        ["claude", "glm-5.2"],
        ["claude", "kimi-k3"],
        ["pi", "glm52"],
        ["codex", "missing"]
    ]);
    let expected = reference(
        r#"import json,sys
sys.path.insert(0,sys.argv[1])
from camc_pkg import api_store as s,api_resolver as r,api_metadata as m
c=json.load(sys.stdin);root=c['root'];s.API_MODELS_FILE=root+'/.cam/api-models.json';s.CAM_DIR=root+'/.cam';r.CAM_DIR=root+'/.cam';r.CLAUDE_API_CONFIG_DIR=root+'/.cam/claude-api';r.ensure_ready=s.load_api_models
out=[]
for tool,name in c['cases']:
 try:out.append({'ok':r.resolve_run_plan(tool,name)})
 except ValueError:out.append({'error':True})
print(json.dumps(out))"#,
        &json!({"root":fixture.0,"cases":cases}),
    );
    for (i, case) in cases.as_array().unwrap().iter().enumerate() {
        match api_runtime::resolve_enabled_plan(
            &paths,
            &doc,
            case[0].as_str().unwrap(),
            case[1].as_str().unwrap(),
        ) {
            Ok(plan) => assert_eq!(plan, expected[i]["ok"], "case {i}"),
            Err(_) => assert_eq!(expected[i]["error"], true, "case {i}"),
        }
    }
}
#[test]
fn private_codex_catalog_preserves_marker_custom_settings_and_shared_donor() {
    let fixture = Fixture::new();
    let paths = CamPaths::from_home(&fixture.0);
    let doc = document(&paths);
    let original="# original donor\nmodel = \"login-model\"\ncustom = true\n[projects.\"/space path\"]\ntrust_level = \"trusted\"\n[model_providers.camc-ihub]\nbase_url = \"old\"\n[model_providers.other]\nbase_url = \"keep\"\n";
    fs::write(paths.home.join(".codex/config.toml"), original).unwrap();
    let template = json!({"slug":"gpt-5.5","supported_reasoning_levels":[],"other":{"$serde_json::private::Number":"literal"}});
    fs::write(
        paths.home.join(".codex/models_cache.json"),
        serde_json::to_vec(&json!({"models":[template]})).unwrap(),
    )
    .unwrap();
    let spec = json!({"environment":"CODEX_HOME","shared_home":"~/.codex","overlay":{"root":"~/.codex","config_file":"config.toml","config_format":"codex"}});
    let adapter = Adapter::from_data(
        "codex",
        json!({"adapter":{"isolate_tool_home":true},"runtime":spec}),
        Vec::new(),
    )
    .unwrap();
    let mut runtime = Runtime::explicit(
        [("HOME".into(), paths.home.to_string_lossy().into_owned())]
            .into_iter()
            .collect(),
        "/bin/sh".into(),
    );
    let storage = runtime_home::configure("owner_a", &adapter, &mut runtime, Some(true), false)
        .unwrap()
        .unwrap();
    let home = &storage["overlay"];
    let path = PathBuf::from(home["path"].as_str().unwrap());
    // Older snapshots can carry this header independently of the directory
    // ownership marker. Retain it when it is present.
    let snapshot = fs::read_to_string(path.join("config.toml")).unwrap();
    fs::write(
        path.join("config.toml"),
        format!("# camc-runtime-home: owner_a\n{snapshot}"),
    )
    .unwrap();
    api_runtime::configure_codex(
        &paths,
        "owner_a",
        home,
        &spec["overlay"],
        &doc,
        "glm52",
        "http://127.0.0.1:12345/v1/",
    )
    .unwrap();
    let config = fs::read_to_string(path.join("config.toml")).unwrap();
    assert!(config.starts_with("# camc-runtime-home:"));
    assert!(config.contains("custom = true"));
    assert!(config.contains("[model_providers.other]"));
    // Compare rewrites from the same input, rather than running the reference
    // on our output (the legacy writer retains leading blank lines).
    fs::write(
        path.join("config.toml"),
        format!("# camc-runtime-home: owner_a\n{snapshot}"),
    )
    .unwrap();
    let expected = reference(
        r#"import json,sys
sys.path.insert(0,sys.argv[1])
from camc_pkg import api_store as s,api_metadata as m,api_resolver as r
c=json.load(sys.stdin);s.API_MODELS_FILE=c['root']+'/.cam/api-models.json';m.CODEX_MODELS_CACHE_FILE=c['root']+'/.codex/models_cache.json'
r._write_codex_api_config(c['home'],'http://127.0.0.1:12345/v1','glm-5.2',model_id='glm-5.2')
with open(c['home']+'/config.toml') as f:config=f.read()
with open(c['home']+'/camc-model-catalog.json') as f:catalog=json.load(f)
print(json.dumps(dict(config=config,catalog=catalog)))"#,
        &json!({"root":fixture.0,"home":path}),
    );
    assert_eq!(config, expected["config"].as_str().unwrap());
    let models = metadata::catalog(&doc, "glm-5.2", &template, Some("responses"), "").unwrap();
    assert_eq!(json!({"models":models}), expected["catalog"]);
    assert_eq!(
        fs::read_to_string(paths.home.join(".codex/config.toml")).unwrap(),
        original
    );
    assert!(api_runtime::configure_codex(
        &paths,
        "wrong_owner",
        home,
        &spec["overlay"],
        &doc,
        "glm52",
        "http://local/v1"
    )
    .is_err());
    use std::os::unix::fs::symlink;
    symlink(paths.home.join(".codex"), path.join("shared-link")).unwrap();
    assert!(api_runtime::configure_codex(
        &paths,
        "owner_a",
        home,
        &json!({"catalog_file":"shared-link/new-catalog.json"}),
        &doc,
        "glm52",
        "http://local/v1"
    )
    .is_err());
    assert!(!paths.home.join(".codex/new-catalog.json").exists());
}
#[test]
fn codex_override_stripping_matches_reference_without_removing_other_tables() {
    let inputs=vec!["model='x'\nmodel_provider='y'\nmodel_catalog_json='z'\ncustom=true\n[projects.x]\nmodel='keep'\n[model_providers.camc-ihub]\nfoo=1\n[model_providers.camc-ihub.extra]\nbar=2\n[model_providers.user] # comment\nfoo=3\n", "# marker\n[project]\nmodel='keep'", "custom=true\n"];
    let expected = reference(
        r#"import json,sys
sys.path.insert(0,sys.argv[1])
from camc_pkg.api_resolver import _without_codex_api_overrides as strip
print(json.dumps([strip(text,'camc-ihub') for text in json.load(sys.stdin)]))"#,
        &json!(inputs),
    );
    for (i, input) in inputs.iter().enumerate() {
        assert_eq!(
            api_runtime::without_codex_overrides(input, "camc-ihub"),
            expected[i].as_str().unwrap()
        );
    }
}
