use cam_core::{
    api::{
        self, metadata,
        profiles::{Document, Selection, Store},
        routing, token,
    },
    paths::CamPaths,
};
use serde_json::{json, Value};
use std::{
    fs,
    io::Write,
    path::PathBuf,
    process::{Command, Stdio},
};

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
struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!("cam-api-policy-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(path.join(".cam")).unwrap();
        Self(path)
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn profile_alias_and_effort_disk_roundtrips_match_source_sorting() {
    let fixture = Fixture::new();
    let paths = CamPaths::from_home(&fixture.0);
    fs::write(fixture.0.join(".cam/api-models.json"), br#"{"version":"1.0.5","apis":{"z-profile":{"model":"z","aliases":["collision"],"reasoning":{"mapping":{"codex":{"max":"max","low":"low","high":"high"}}}},"a-profile":{"model":"a","aliases":["collision"]}}}"#).unwrap();
    let store = Store::new(&paths);
    let mut actual = Vec::new();
    for _ in 0..3 {
        store.ensure().unwrap();
        store.set_default("codex", Some("glm52")).unwrap();
        let mut doc = store.load().unwrap();
        doc.refresh().unwrap();
        actual.push(json!({"winner":doc.resolve("collision").unwrap(),"keys":doc.api_keys(),"efforts":doc.effort_keys("z-profile")}));
    }
    let source_home = fixture.0.join("reference");
    fs::create_dir_all(&source_home).unwrap();
    let expected = reference(
        r#"import sys,json,os
sys.path.insert(0,sys.argv[1]);from camc_pkg import api_store as s
v=json.load(sys.stdin);s.CAM_DIR=v['home'];s.API_MODELS_FILE=os.path.join(s.CAM_DIR,'api-models.json')
open(s.API_MODELS_FILE,'w').write(v['raw']);out=[]
for _ in range(3):
 s.ensure_ready();s.set_tool_default_api(s.ensure_ready(),'codex','glm52');d=s.ensure_ready()
 out.append(dict(winner=s.resolve_api_name(d,'collision'),keys=list(d['apis']),efforts=list(d['apis']['z-profile']['reasoning']['mapping']['codex'])))
print(json.dumps(out))"#,
        &json!({"home":source_home,"raw":r#"{"version":"1.0.5","apis":{"z-profile":{"model":"z","aliases":["collision"],"reasoning":{"mapping":{"codex":{"max":"max","low":"low","high":"high"}}}},"a-profile":{"model":"a","aliases":["collision"]}}}"#}),
    );
    assert_eq!(json!(actual), expected);
}
fn assert_json(actual: &Value, expected: &Value, label: &str) {
    fn first(a: &Value, b: &Value, path: String) -> Option<String> {
        if a == b {
            return None;
        }
        if a.is_number()
            && b.is_number()
            && cam_core::legacy_json::encode(a) == cam_core::legacy_json::encode(b)
        {
            return None;
        }
        match (a, b) {
            (Value::Object(a), Value::Object(b)) => {
                for key in a.keys().chain(b.keys()) {
                    if a.get(key) != b.get(key) {
                        return match (a.get(key), b.get(key)) {
                            (Some(a), Some(b)) => first(a, b, format!("{path}.{key}")),
                            (a, b) => Some(format!("{path}.{key}: {a:?} != {b:?}")),
                        };
                    }
                }
                None
            }
            (Value::Array(a), Value::Array(b)) if a.len() == b.len() => a
                .iter()
                .zip(b)
                .enumerate()
                .find_map(|(i, (a, b))| first(a, b, format!("{path}[{i}]"))),
            _ => Some(format!("{path}: {a} != {b}")),
        }
    }
    if let Some(difference) = first(actual, expected, label.into()) {
        panic!("{difference}");
    }
}

#[test]
fn curated_profiles_migrations_alias_order_and_model_catalog_match_python() {
    let source = r#"import json,sys
sys.path.insert(0,sys.argv[1])
from camc_pkg import api_store as s,api_metadata as m
out=[]
for case in json.load(sys.stdin):
 d=s._default_seed() if case['raw'] is None else json.loads(case['raw'])
 if s._api_schema_needs_refresh(d.get('version')):d['version']=s.API_SCHEMA_VERSION
 s.merge_curated_apis(d)
 out.append(dict(data=d,all=s.list_apis(d,True),enabled=s.list_apis(d),defaults=s.list_tool_default_apis(d),catalog=m.codex_catalog_models('glm-5.2',data=d,template=case['template'],require_endpoint='responses')))
print(json.dumps(out))"#;
    let template = json!({"slug":"gpt-5.5","unknown":{"$serde_json::private::Number":"keep-me"},"supported_reasoning_levels":[],"custom_catalog":[1,2]});
    let raw_cases = vec![
        None,
        Some(
            r#"{"version":"0.9","default":"retired","default_provider":"retired","_templates":{},"providers":{"inference-hub":{"base_url":"https://example.invalid/v1","proxy":"old","token_file":"~/custom.yaml"},"custom":{"base_url":"http://test.invalid","proxy_port":1,"extra":true}},"apis":{"zeta":{"model":"z","aliases":["same"],"enabled":true,"available_endpoints":["responses"]},"alpha":{"model":"a","aliases":["same"],"enabled":true,"available_endpoints":["messages"]},"glm-5.2":{"enabled":true,"available_endpoints":[" Responses ","messages","responses","garbage"],"reasoning":{"supported":["LOW","max","max"],"mapping":{"claude":{"max":"high"},"codex":{"max":"ultra","low":"small"}},"default":{"codex":"MAX"}},"metadata":{"context_window":8192},"url":"retired"}},"defaults":{"claude":["same"],"codex":["glm52","other"]},"opaque":{"$serde_json::private::Number":"keep-me","big":123456789012345678901234567890}}"#,
        ),
        Some(
            r#"{"version":"99.1","apis":{"kimi-k3-high":{"model":"old-high","enabled":true,"aliases":["old-hi"],"client_models":{"claude":"old-c"}},"kimi-k3-max":{"model":"old-max","enabled":false,"aliases":["old-max"],"reasoning":{"mapping":{"codex":{"max":"a","low":"b"}},"default":{"codex":"low"}}}},"defaults":{"codex":["kimi-k3-high","kimi-k3-max"]},"tool_supported_apis":{"codex":["kimi-k3-max","kimi-k3-high"]}}"#,
        ),
        Some(
            r#"{"apis":{"glm-5.2":{"enabled":true,"reasoning":{},"metadata":{}},"kimi-k3":{"enabled":false,"legacy_aliases":["older"]},"kimi-k3-low":{"enabled":true}},"debug_api_proxy":"wrong","defaults":{"claude":[],"codex":[null]}}"#,
        ),
    ];
    let cases = raw_cases
        .iter()
        .map(|raw| json!({"raw":raw,"template":template}))
        .collect::<Vec<_>>();
    let expected = reference(source, &json!(cases));
    for (i, raw) in raw_cases.iter().enumerate() {
        let mut doc = match raw {
            Some(raw) => Document::parse(raw.as_bytes()).unwrap(),
            None => Document::seed(),
        };
        doc.refresh().unwrap();
        let actual = json!({"data":doc.data,"all":doc.list(true).unwrap(),"enabled":doc.list(false).unwrap(),"defaults":doc.defaults().unwrap(),"catalog":metadata::catalog(&doc,"glm-5.2",&template,Some("responses"),"FIXED").unwrap()});
        // The source clock only appears for unsynced fallback metadata inside
        // catalog rows, which do not expose synced_at in the catalog itself.
        assert_json(&actual, &expected[i], &format!("profile case {i}"));
    }
}

#[test]
fn metadata_reasoning_and_endpoint_rules_match_reference_for_sparse_models() {
    let inputs = vec![
        Value::Null,
        json!({}),
        json!({"max_input_tokens":"+8192","max_tokens":" 004096 ","supports_function_calling":false,"supports_reasoning":0}),
        json!({"max_input_tokens":-2.8,"max_output_tokens":true,"mode":"chat"}),
        json!({"max_input_tokens":1e30,"max_output_tokens":"not-an-int"}),
        json!({"context_window":0,"max_output_tokens":null,"supports_tools":false,"custom":{"$serde_json::private::Number":"literal"}}),
    ];
    let profiles = vec![
        Value::Null,
        json!({}),
        json!({"supported":["LOW","max","max",null],"mapping":{"claude":{"MAX":"HIGH","bad":"max"},"codex":{"xhigh":"MAX"}},"default":{"codex":" MAX "},"verified":"yes","source":"custom"}),
    ];
    let mut cases = Vec::new();
    let mut actual = Vec::new();
    for name in ["glm-5.2", "qwen3.8-27b", "unknown"] {
        for input in &inputs {
            for reasoning in &profiles {
                cases.push(json!({"name":name,"input":input,"reasoning":reasoning}));
                actual.push(json!({"cost":metadata::from_cost_entry(input),"fallback":metadata::fallbacks(name,input),"reasoning":metadata::reasoning(Some(reasoning)),"merged":metadata::merge(name,"model",&json!({"model":input}),"FIXED")}));
            }
        }
    }
    let expected = reference(
        r#"import json,sys
sys.path.insert(0,sys.argv[1])
from camc_pkg import api_metadata as m
out=[]
for c in json.load(sys.stdin):
 out.append(dict(cost=m.metadata_from_cost_entry(c['input']),fallback=m.apply_metadata_fallbacks(c['name'],c['input']),reasoning=m.normalize_reasoning_profile(c['reasoning']),merged=m.merge_api_metadata(c['name'],'model',{'model':c['input']},synced_at='FIXED')))
print(json.dumps(out))"#,
        &json!(cases),
    );
    assert_json(&json!(actual), &expected, "metadata");
    assert_eq!(metadata::claude_effort(None, "MAX").unwrap(), "max");
    assert!(metadata::claude_effort(
        Some(&json!({"supported":["max"],"mapping":{"claude":{}}})),
        "max"
    )
    .is_err());
    assert_eq!(
        metadata::endpoints(&json!([
            " Responses ",
            "responses",
            "messages",
            false,
            "completions"
        ])),
        vec!["responses", "messages", "completions"]
    );
    let plan = routing::plan(
        "codex",
        &json!({"base_url":"https://example.invalid/v1/"}),
        &json!({"available_endpoints":["responses"]}),
        None,
        "",
    )
    .unwrap();
    assert_eq!(plan["local_base_url"], "https://example.invalid/v1");
    assert!(routing::plan(
        "codex",
        &json!({"base_url":"https://example.invalid"}),
        &json!({"available_endpoints":["messages"]}),
        None,
        ""
    )
    .is_err());
}

#[test]
fn tokens_keep_reference_precedence_first_key_order_and_redacted_debug() {
    let fixture = Fixture::new();
    let paths = CamPaths::from_home(&fixture.0);
    let content="export Inference-Hub = 'file-first'\ninference_hub=file-second\nInference-Hub=\"file-updated\"\n";
    fs::write(paths.cam_dir.join("token.env"), content).unwrap();
    fs::write(
        paths.cam_dir.join("inference-hub.env"),
        "Inference-Hub=legacy",
    )
    .unwrap();
    fs::write(
        paths.home.join(".my_tokens.yaml"),
        "Inference-Hub: old-yaml",
    )
    .unwrap();
    fs::write(
        paths.home.join("provider.yaml"),
        "Different-Key: 'provider-secret-sentinel'\nInference-Hub: provider-fallback",
    )
    .unwrap();
    let cases = vec![
        json!({"env":[],"cli":null,"file":null,"key":null}),
        json!({"env":[["INFERENCE_HUB_TOKEN","exact-env"]],"cli":null,"file":"~/provider.yaml","key":"Different-Key"}),
        json!({"env":[["inference-hub-token","'quoted-env'"]],"cli":null,"file":null,"key":null}),
        json!({"env":[],"cli":"cli-secret-sentinel","file":"~/provider.yaml","key":"Different-Key"}),
        json!({"env":[],"cli":null,"file":"~/provider.yaml","key":"Different-Key"}),
        json!({"env":[],"cli":"  ","file":null,"key":null}),
    ];
    let expected = reference(
        r#"import json,sys,os
sys.path.insert(0,sys.argv[1])
from camc_pkg import api_token as t
case=json.load(sys.stdin);root=case['root'];t.TOKEN_ENV_FILE=root+'/.cam/token.env';t.LEGACY_TOKEN_ENV=root+'/.cam/inference-hub.env';t.MY_TOKENS_YAML=root+'/.my_tokens.yaml'
out=[]
for c in case['cases']:
 os.environ.clear();os.environ.update(c['env']);os.environ['HOME']=root
 out.append(t.resolve_token('inference_hub',['INFERENCE_HUB_TOKEN'],cli_token=c['cli'],token_file=c['file'],token_key=c['key']))
print(json.dumps(out))"#,
        &json!({"root":fixture.0,"cases":cases}),
    );
    for (i, case) in cases.iter().enumerate() {
        let env: Vec<(String, String)> = case["env"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| (v[0].as_str().unwrap().into(), v[1].as_str().unwrap().into()))
            .collect();
        let token = token::resolve(
            &paths,
            &env,
            "inference_hub",
            &["INFERENCE_HUB_TOKEN".into()],
            case["cli"].as_str(),
            case["file"].as_str(),
            case["key"].as_str(),
        )
        .unwrap();
        assert_eq!(json!([token.expose(), token.source]), expected[i]);
        assert!(!format!("{token:?}").contains("secret-sentinel"));
    }
    assert_eq!(
        fs::read_to_string(paths.cam_dir.join("token.env")).unwrap(),
        content
    );
}

#[test]
fn profile_defaults_are_atomic_private_and_preserve_extension_values() {
    use std::os::unix::fs::PermissionsExt;
    let fixture = Fixture::new();
    let paths = CamPaths::from_home(&fixture.0);
    let store = Store::new(&paths);
    let raw=br#"{"version":"99.0","extension":{"$serde_json::private::Number":"literal","big":123456789012345678901234567890},"apis":{}}"#;
    fs::write(paths.cam_dir.join("api-models.json"), raw).unwrap();
    assert!(matches!(
        store
            .ensure()
            .unwrap()
            .select("claude", None, false)
            .unwrap(),
        Selection::Login
    ));
    assert_eq!(
        store.set_default("codex", Some("glm52")).unwrap(),
        Some("glm-5.2".into())
    );
    let doc = store.load().unwrap();
    assert_eq!(doc.data["version"], "99.0");
    assert_eq!(
        doc.data["extension"]["$serde_json::private::Number"],
        "literal"
    );
    assert_eq!(
        doc.data["extension"]["big"].to_string(),
        "123456789012345678901234567890"
    );
    assert_eq!(
        fs::metadata(paths.cam_dir.join("api-models.json"))
            .unwrap()
            .permissions()
            .mode()
            & 0o777,
        0o600
    );
    assert!(
        matches!(doc.select("codex",None,false).unwrap(),Selection::Profile {name,..} if name=="glm-5.2")
    );
    assert!(matches!(
        doc.select("codex", None, true).unwrap(),
        Selection::Login
    ));
    store.set_default("codex", None).unwrap();
    assert!(store.load().unwrap().default_name("codex").is_none());
    let before = fs::read(paths.cam_dir.join("api-models.json")).unwrap();
    assert!(store.set_default("pi", Some("glm52")).is_err());
    assert_eq!(
        fs::read(paths.cam_dir.join("api-models.json")).unwrap(),
        before
    );
    fs::write(paths.cam_dir.join("api-models.json"), "broken").unwrap();
    assert!(store.ensure().is_err());
    assert_eq!(
        fs::read_to_string(paths.cam_dir.join("api-models.json")).unwrap(),
        "broken"
    );
    assert!(api::policy()["seed"].is_object());
}

#[test]
fn concurrent_refresh_cannot_erase_default_updates() {
    let fixture = Fixture::new();
    let paths = CamPaths::from_home(&fixture.0);
    Store::new(&paths).ensure().unwrap();
    let barrier = std::sync::Arc::new(std::sync::Barrier::new(3));
    let mut handles = Vec::new();
    for tool in [Some("claude"), Some("codex"), None] {
        let paths = paths.clone();
        let barrier = barrier.clone();
        handles.push(std::thread::spawn(move || {
            barrier.wait();
            for _ in 0..20 {
                let store = Store::new(&paths);
                if let Some(tool) = tool {
                    store.set_default(tool, Some("glm52")).unwrap();
                } else {
                    store.ensure().unwrap();
                }
            }
        }));
    }
    for handle in handles {
        handle.join().unwrap();
    }
    let doc = Store::new(&paths).load().unwrap();
    assert_eq!(doc.default_name("claude"), Some("glm-5.2".into()));
    assert_eq!(doc.default_name("codex"), Some("glm-5.2".into()));
}
