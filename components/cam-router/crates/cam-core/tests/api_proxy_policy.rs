use cam_core::api::{http, proxy_policy as p};
use serde_json::{json, Value};
use std::{
    io::Write,
    path::PathBuf,
    process::{Command, Stdio},
    time::{Duration, SystemTime},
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

#[test]
fn native_paths_headers_and_retry_budgets_match_source() {
    let bases = [
        "https://example.invalid",
        "https://example.invalid/v1/",
        "https://example.invalid/api",
        "http://127.0.0.1:1234/v1?ignored=yes",
    ];
    let paths = [
        "/messages",
        "/v1/messages?beta=1",
        "/v1/messages/count_tokens/",
        "/responses",
        "/v1/responses/",
        "/chat/completions",
        "/v1/chat/completions",
        "/v2/messages",
        "/health",
        "",
        "relative?q=1",
        "/unknown?key=DUMMY",
    ];
    let mut input = Vec::new();
    let mut actual = Vec::new();
    for base in bases {
        for path in paths {
            input.push(json!([base, path]));
            actual.push(json!([p::upstream_path(base, path), p::endpoint(path)]));
        }
    }
    let expected = reference("import sys,json;sys.path.insert(0,sys.argv[1]);from camc_pkg import api_proxy as p;print(json.dumps([[p.upstream_request_path(*v),p.native_endpoint_for_path(v[1])] for v in json.load(sys.stdin)]))", &json!(input));
    assert_eq!(json!(actual), expected);
    let mut headers = reqwest::header::HeaderMap::new();
    for (key, value) in [
        ("host", "untrusted.invalid"),
        ("authorization", "Bearer DUMMY"),
        ("connection", "keep-alive"),
        ("accept-encoding", "gzip"),
        ("anthropic-beta", "tools"),
        ("content-type", "application/json"),
    ] {
        headers.insert(
            reqwest::header::HeaderName::from_bytes(key.as_bytes()).unwrap(),
            value.parse().unwrap(),
        );
    }
    let actual = http::request_headers(&headers, 123)
        .iter()
        .map(|(k, v)| (k.to_string(), json!(v.to_str().unwrap())))
        .collect::<serde_json::Map<_, _>>();
    let expected=reference("import sys,json;sys.path.insert(0,sys.argv[1]);from camc_pkg import api_proxy as p;print(json.dumps({k.lower():v for k,v in p.upstream_request_headers(json.load(sys.stdin),123).items()}))", &json!({"host":"untrusted.invalid","authorization":"Bearer DUMMY","connection":"keep-alive","accept-encoding":"gzip","anthropic-beta":"tools","content-type":"application/json"}));
    assert_eq!(json!(actual), expected);
    for status in [200, 400, 401, 408, 409, 429, 500, 502, 503, 504] {
        for body in [
            "schema invalid",
            "INVALID_ARGUMENT: Internal error occurred",
        ] {
            let expected=reference("import sys,json;sys.path.insert(0,sys.argv[1]);from camc_pkg import api_proxy as p;s,b=json.load(sys.stdin);v=p.RETRY_STATUS_POLICIES.get(s);print(json.dumps({k:v[k] for k in ('max_elapsed','initial_delay','max_delay')} if v and (not v.get('retry_if') or v['retry_if'](s,b.encode())) else None))", &json!([status,body]));
            let actual=p::retry_policy(status,body.as_bytes()).map(|v|json!({"max_elapsed":v.max_elapsed,"initial_delay":v.initial_delay,"max_delay":v.max_delay}));
            assert_eq!(json!(actual), expected);
        }
    }
    let now = SystemTime::UNIX_EPOCH + Duration::from_secs(1_700_000_000);
    for value in [
        "",
        "garbage",
        "-1",
        "0.5",
        "999",
        "Tue, 14 Nov 2023 22:13:30 GMT",
    ] {
        let expected=reference("import sys,json;sys.path.insert(0,sys.argv[1]);from camc_pkg import api_proxy as p;print(json.dumps(p._retry_after_seconds(json.load(sys.stdin),now=1700000000)))",&json!(value));
        assert_eq!(json!(p::retry_after(value, now)), expected);
    }
    let rate = p::retry_policy(429, b"").unwrap();
    assert_eq!(p::retry_delay(rate, 0, 0., Some(500.), 1.), Some(30.));
    assert_eq!(p::retry_delay(rate, 0, 299.9, Some(0.), 1.), None);
    assert_eq!(p::retry_delay(rate, 20, 200., None, 1.2), Some(36.));
    assert_eq!(p::retry_delay(rate, 0, 300., None, 1.), None);
}

#[test]
fn continuation_reasoning_and_text_policy_match_source_combinations() {
    let calls = json!([{"type":"reasoning","id":"reason"},{"type":"function_call","call_id":"c1","name":"read","arguments":"{}"},{"type":"message","id":"m1"}]);
    let inputs = vec![
        json!(null),
        json!([]),
        json!([{"type":"message"}]),
        json!([{"type":"function_call_output","call_id":"c1","output":"literal"}]),
        json!([{"type":"reasoning"},{"type":"function_call","call_id":"c2"},{"type":"message"},{"type":"function_call_output","call_id":"c2"},{"type":"message"}]),
        json!(["text",{"type":"computer_call_output","call_id":"c1"}]),
    ];
    let mapping = json!({"xhigh":"max","HIGH":"unused","high":"high"});
    let mut cases = Vec::new();
    let mut actual = Vec::new();
    for previous in [Value::Null, json!("r1"), json!("missing")] {
        for input in &inputs {
            for text in [Value::Null, json!({}), json!({"format":null})] {
                for effort in [Value::Null, json!("xhigh"), json!("HIGH"), json!("unknown")] {
                    let value = json!({"previous_response_id":previous,"input":input,"text":text,"reasoning":{"effort":effort},"output_config":{"effort":" XHIGH "},"extension":{"$serde_json::private::Number":"literal"}});
                    let mut result = value.clone();
                    let mut cache = p::ResponseCache::new(128);
                    cache.put("r1", calls.as_array().unwrap().clone());
                    let flags = [
                        p::expand_continuation(&mut result, &cache),
                        p::normalize_history(&mut result),
                        p::normalize_text(&mut result),
                        p::normalize_reasoning(&mut result, &mapping),
                    ];
                    cases.push(value);
                    actual.push(json!([flags, result]));
                }
            }
        }
    }
    let expected = reference(
        r#"import sys,json
sys.path.insert(0,sys.argv[1]);from camc_pkg import api_proxy as p
v=json.load(sys.stdin);out=[]
for item in v['cases']:
 c=p.ResponseCallCache();c.put('r1',v['calls'])
 flags=[p.expand_tool_continuation(item,c),p.normalize_tool_history(item),p.normalize_response_text_format(item),p.normalize_reasoning_effort(item,v['mapping'])]
 out.append([flags,item])
print(json.dumps(out))"#,
        &json!({"calls":calls,"mapping":mapping,"cases":cases}),
    );
    assert_eq!(actual.len(), 216);
    for (index, (actual, expected)) in actual.iter().zip(expected.as_array().unwrap()).enumerate() {
        assert_eq!(actual, expected, "case {index}");
    }
}

#[test]
fn json_sse_outputs_usage_and_fifo_cache_match_source() {
    let bodies=vec!["".to_string(),"invalid\ndata: broken\ndata: [DONE]\n".into(),
        json!({"object":"response","id":"r1","output":[{"type":"function_call","call_id":"c1"},{"type":"function_call","call_id":"c1"},{"type":"message","id":"m1","extension":{"$serde_json::private::Number":"literal"}}],"usage":{"input_tokens":12,"output_tokens":4,"input_tokens_details":{"cached_tokens":2},"private":"DUMMY_SECRET"}}).to_string(),
        "event: response.output_item.done\ndata: {\"type\":\"response.output_item.done\",\"response_id\":\"r2\",\"item\":{\"type\":\"message\",\"id\":\"m2\"}}\n\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"r2\",\"output\":[{\"type\":\"message\",\"id\":\"m2\"}],\"usage\":{\"prompt_tokens\":true,\"completion_tokens\":1.5,\"total_tokens\":3}}}\n\ndata: [DONE]\n".into()];
    let expected=reference("import sys,json;sys.path.insert(0,sys.argv[1]);from camc_pkg import api_proxy as p;print(json.dumps([[p.extract_response_output(b.encode()),p.extract_usage(b.encode()),p.usage_log_shape(p.extract_usage(b.encode()),False)] for b in json.load(sys.stdin)]))",&json!(bodies));
    for (body, expected) in bodies.iter().zip(expected.as_array().unwrap()) {
        assert_eq!(
            json!([
                p::response_output(body.as_bytes()),
                p::usage(body.as_bytes()),
                p::usage_shape(&p::usage(body.as_bytes()), false)
            ]),
            *expected
        );
        assert!(!p::usage_shape(&p::usage(body.as_bytes()), true).contains("DUMMY_SECRET"));
    }
    let mut cache = p::ResponseCache::new(2);
    cache.put("a", vec![json!({"id":"a"})]);
    cache.put("b", vec![json!({"id":"b"})]);
    assert!(cache.get("a").is_some());
    cache.put("c", vec![json!({"id":"c"})]);
    assert!(cache.get("a").is_none());
    cache.put("b", vec![json!({"id":"new"})]);
    cache.put("d", vec![json!({"id":"d"})]);
    assert!(cache.get("c").is_none());
    assert_eq!(cache.get("b"), Some(vec![json!({"id":"new"})]));
}
