use cam_core::{
    adapter::Adapter,
    monitor::model::{self, Model},
};
use serde_json::{json, Value};
use std::{
    io::Write,
    path::PathBuf,
    process::{Command, Stdio},
};
#[test]
fn normalized_hashes_and_monitor_actions_match_the_current_python_pipeline() {
    let absent =
        std::env::temp_dir().join(format!("cam-monitor-no-config-{}", uuid::Uuid::new_v4()));
    let screens = [
        "hello\n❯\nstatus",
        "Working (1s)\n›\nstatus",
        "Working (2s)\n›\nstatus",
        "done for 2s\n❯\nbar",
        "正在思考 ２３ 秒 🚀\n❯\nbar",
        "❯ 1. Yes, continue\n2. No\nbar",
        "› 1. Yes, proceed\n3. No, and tell Codex what to do differently\nbar",
        "─────────────────\nbar",
        "\x1b[31mtext\x1b[0m\n>\nbar",
    ];
    let mut cases = Vec::new();
    let mut actual = Vec::new();
    for tool in ["claude", "codex", "cursor", "pi"] {
        for initializing in [false, true] {
            for auto in [false, true] {
                for flag in [None, Some(0), Some(1)] {
                    let adapter = Adapter::load(tool, &absent, false).unwrap().unwrap();
                    let boot = Adapter::load(tool, &absent, true).unwrap();
                    let wait =
                        boot.as_ref()
                            .unwrap_or(&adapter)
                            .number("launch", "startup_wait", 2.0);
                    let mut state = Model::new(100.0, initializing, wait);
                    let mut ticks = Vec::new();
                    let mut results = Vec::new();
                    for (index, output) in screens.iter().cycle().take(36).enumerate() {
                        let now = 100.0 + index as f64 * 17.0;
                        ticks.push(json!({"output":output,"now":now}));
                        results.push(json!({"hashes":model::hashes(output),"actions":state.tick(output,flag,now,&adapter,boot.as_ref(),auto,"",false)}));
                    }
                    cases.push(json!({"config":adapter.data,"boot":boot.as_ref().map(|b| &b.data),"initializing":initializing,"auto":auto,"flag":flag,"ticks":ticks}));
                    actual.push(json!(results));
                }
            }
        }
    }
    let script = r#"import json,sys
sys.path.insert(0,sys.argv[1])
from camc_pkg.adapters import AdapterConfig
from camc_pkg import monitor as m,monitor_features as f
from camc_pkg.detection import is_ready_for_input,is_ready_for_boot
results=[]
for case in json.load(sys.stdin):
 cfg=AdapterConfig(case['config']); boot=AdapterConfig(case['boot']) if case['boot'] else None
 r=f.MonitorRuntime('test',cfg,now=100.0);r.in_initializing=case['initializing'];r.boot_config=boot;r.boot_deadline=100.0+(boot or cfg).startup_wait;r.prompt_after_launch=cfg.prompt_after_launch
 features=f.build_features();rows=[]
 for tick in case['ticks']:
  out=tick['output'];now=tick['now'];flag=case['flag'];norm=m._normalize_screen(out);h0=m._content_hash(norm);h1=m._content_hash(m._strip_ascii_digits(norm));old=r.prev_hash;changed=h0!=old;r.prev_hash=h0
  if h1!=r.prev_hash1:r.last_change_hash1=now
  r.prev_hash1=h1;tail=[s for s in out.rstrip('\n').split('\n') if s.strip()][-5:];tailtext='\n'.join(tail)
  snap=f.MonitorSnapshot(output=out,hash=h0,hash0=h0,hash1=h1,prev_hash=old,changed=changed,now=now,cycle=0,prompt_visible=is_ready_for_boot(out,boot,cfg,cursor_flag=flag) if r.in_initializing else is_ready_for_input(out,cfg,cursor_flag=flag),screen_busy=bool(cfg.busy_pattern and cfg.busy_pattern.search(tailtext)),screen_done=bool(cfg.done_pattern and cfg.done_pattern.search(tailtext)),bare_prompt=any(s.strip() in ('❯','>','›') for s in tail),tail_lines=tail,idle_for=now-r.last_change,idle_for_hash1=now-r.last_change_hash1,cursor_flag=flag)
  actions=[];halt=False
  for phase in ('before_confirm','confirm','after_confirm'):
   for feature in features:
    if feature.name=='auto_confirm' and not case['auto']:continue
    for a in getattr(feature,phase)(snap,r):
     kind=a['kind']
     if kind=='store_update':actions.append(dict(kind='update',fields=a['fields']))
     elif kind=='event':actions.append(dict(kind='event',name=a['name'],detail=a.get('detail')))
     elif kind=='send_key':actions.append(dict(kind='key',key=a['key']))
     elif kind=='send_input':actions.append(dict(kind='send',text=a['text'],enter=a.get('send_enter',True)))
     elif kind=='halt_cycle':actions.append(dict(kind='halt',sleep=a.get('sleep',0)));halt=True;break
    if halt:break
   if halt:break
  rows.append(dict(hashes=[h0,h1],actions=actions))
 results.append(rows)
print(json.dumps(results))"#;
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
        .write_all(&serde_json::to_vec(&cases).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let expected: Vec<Value> = cam_json::parse(&output.stdout)
        .unwrap()
        .as_array()
        .unwrap()
        .clone();
    for (index, (actual, expected)) in actual.iter().zip(expected).enumerate() {
        assert_eq!(*actual, expected, "case {index}: {}", cases[index]);
    }
}

#[test]
fn stable_message_feedback_has_bounded_retries_and_persists_before_halting() {
    use cam_core::monitor::model::{Action, Feedback};
    let adapter=Adapter::from_data("fixture",json!({"adapter":{"cursor_flag_support":false},"launch":{"ready_pattern":"^READY"},"monitor":{"idle_stable_seconds":10000}}),Vec::new()).unwrap();
    let mut state = Model::new(100.0, false, 2.0);
    let value=cam_json::parse(br#"{"kind":"message","text":"text","baseline_hash0":null,"baseline_hash1":null,"baseline_at":null,"attempts":0,"next_at":0,"thread":"keep-me","opaque":{"$serde_json::private::Number":"not-a-number"}}"#).unwrap();
    state.feedback = Some(Feedback::from_value(&value).unwrap());
    state.tick(
        "READY\nstatus",
        None,
        100.0,
        &adapter,
        None,
        false,
        "",
        false,
    );
    for (time, attempt, next) in [(160.0, 1, 280.0), (280.0, 2, 580.0)] {
        let actions = state.tick(
            "READY\nstatus",
            None,
            time,
            &adapter,
            None,
            false,
            "",
            false,
        );
        assert!(matches!(&actions[0],Action::Key {key} if key=="Enter"));
        let persisted = match &actions[1] {
            Action::Update { fields } => &fields["screen_fallback"],
            _ => panic!("feedback must persist before halt"),
        };
        assert_eq!(persisted["attempts"], attempt);
        assert_eq!(persisted["next_at"], next);
        assert_eq!(persisted["thread"], "keep-me");
        assert_eq!(
            persisted["opaque"]["$serde_json::private::Number"],
            "not-a-number"
        );
        assert!(matches!(actions.last().unwrap(), Action::Halt { .. }));
    }
    let actions = state.tick(
        "READY\nstatus",
        None,
        580.0,
        &adapter,
        None,
        false,
        "",
        false,
    );
    assert!(matches!(&actions[1],Action::Update {fields} if fields["screen_fallback"].is_null()));
    assert!(state.feedback.is_none());
    assert!(state
        .tick(
            "READY\nstatus",
            None,
            1200.0,
            &adapter,
            None,
            false,
            "",
            false
        )
        .is_empty());
}

#[test]
fn boot_rule_uses_its_own_sleep_and_deduplicates_numeric_only_screen_changes() {
    use cam_core::monitor::model::Action;
    let adapter=Adapter::from_data("fixture",json!({"adapter":{"cursor_flag_support":false},"monitor":{"confirm_sleep":9.0,"confirm_cooldown":5.0}}),Vec::new()).unwrap();
    let boot=Adapter::from_data("fixture",json!({"launch":{"startup_wait":10.0},"monitor":{"confirm_sleep":0.25},"confirm":[{"pattern":"Accept [0-9]+","response":"1","send_enter":false}]}),Vec::new()).unwrap();
    let mut state = Model::new(100.0, true, 10.0);
    let actions = state.tick(
        "Accept 12\nstatus",
        Some(0),
        105.0,
        &adapter,
        Some(&boot),
        true,
        "",
        false,
    );
    assert!(matches!(actions.last().unwrap(),Action::Halt {sleep} if *sleep==0.25));
    assert_eq!(state.boot_deadline, 165.0);
    let actions = state.tick(
        "Accept 13\nstatus",
        Some(0),
        111.0,
        &adapter,
        Some(&boot),
        true,
        "",
        false,
    );
    assert!(!actions
        .iter()
        .any(|action| matches!(action, Action::Key { .. } | Action::Send { .. })));
}
