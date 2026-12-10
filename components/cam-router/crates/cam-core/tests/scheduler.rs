use cam_core::{
    paths::CamPaths,
    runtime::Environment,
    scheduler::{schedule, store, Context},
};
use cam_json::{unix_json as json, UnixPath, UnixText, UnixValue as Value};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    os::unix::fs::PermissionsExt,
    path::PathBuf,
    process::{Command, Stdio},
    sync::{Arc, Mutex},
    time::Duration,
};

struct Fixture {
    home: PathBuf,
    ctx: Context,
}
impl Fixture {
    fn new() -> Self {
        let home = std::env::temp_dir().join(format!("cam-schedule-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(home.join("tmp")).unwrap();
        let mut env = Environment::new();
        env.insert("HOME".into(), home.as_os_str().to_owned());
        env.insert("TMPDIR".into(), home.join("tmp").into_os_string());
        env.insert("PATH".into(), "/usr/bin:/bin".into());
        let ctx = Context {
            paths: CamPaths::from_home(&home),
            executable: "/must-not-spawn".into(),
            env,
        };
        Self { home, ctx }
    }
    fn job(&self, id: &str, command: Value) -> Value {
        let time = schedule::now();
        let mut job=schedule::build_job(id,&json!({"type":"interval","every_seconds":60,"next_due_at":schedule::iso(time-chrono::Duration::minutes(1))}),command,&json!({"no_expire":true}),&schedule::policy()["DEFAULT_CONFIG"],time,&cam_core::info::hostname().unwrap(),json!({"type":"human","user":"fixture","tty":""})).unwrap();
        job["id"] = json!(id);
        self.ctx.jobs().save(&job).unwrap();
        job
    }
    fn queue(&self, job: &Value, id: &str) {
        store::append(&self.ctx.runs(),json!({"event":"run_queued","job_id":job["id"],"run_id":id,"due_at":job["schedule"]["next_due_at"],"host":job["host"]})).unwrap();
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.home);
    }
}
fn reference(fixture: &Fixture, script: &str, input: &Value) -> Value {
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    let python = std::env::var_os("CAMC_REFERENCE_PYTHON")
        .map(PathBuf::from)
        .or_else(|| {
            cam_core::process::executable_in_path(
                "python3".as_ref(),
                &std::env::var_os("PATH").unwrap_or_default(),
            )
        })
        .unwrap();
    let mut process=Command::new(python).args(["-B","-c",&format!("import json,sys\nfrom datetime import datetime\nsys.path.insert(0,sys.argv[1])\nfrom camc_pkg import cron,cron_loop\ndata=json.load(sys.stdin)\n{script}")]).arg(source).envs(&fixture.ctx.env).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).spawn().unwrap();
    process
        .stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(input).unwrap())
        .unwrap();
    let out = process.wait_with_output().unwrap();
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(&out.stdout).unwrap()
}

#[test]
fn schedule_presets_initial_due_and_misfire_advance_match_python() {
    let fixture = Fixture::new();
    let now = schedule::now().with_timezone(schedule::now().offset());
    let time = schedule::parse_iso(&format!("2026-05-12T09:30:00{}", now.format("%:z"))).unwrap();
    let presets = json!([
        ["every", "30m"],
        ["every", "2h"],
        ["daily", "9:05"],
        ["daily", "23:59"],
        ["at", "2026-05-12T10:30:00-07:00"],
        ["at", "2026-05-12T10:30:00"],
        ["in", "45m"]
    ]);
    let expected = reference(
        &fixture,
        r#"
now=datetime.fromisoformat(data['now']);cron._now_local=lambda:now
out=[]
for kind,text in data['presets']:
    schedule=getattr(cron,'parse_'+kind)(text)
    schedule['next_due_at']=cron._initial_next_due_at(schedule,now)
    out.append([schedule,cron.advance_next_due_at(schedule,now),cron.advance_next_due_at(schedule,now.replace(day=14))])
print(json.dumps(out))
"#,
        &json!({"now":schedule::iso(time),"presets":presets}),
    );
    let mut actual = Vec::new();
    for p in presets.as_array().unwrap() {
        let mut value =
            schedule::parse(p[0].as_str().unwrap(), p[1].as_str().unwrap(), time).unwrap();
        value["next_due_at"] = schedule::initial(&value, time).unwrap();
        actual.push(json!([
            value,
            schedule::advance(&value, time).unwrap(),
            schedule::advance(&value, time + chrono::Duration::days(2)).unwrap()
        ]));
    }
    assert_eq!(json!(actual), expected);
    for text in ["0m", "-1h", "2s", "1.5m", "", "1h extra"] {
        assert!(schedule::duration(text).is_err(), "{text}");
    }
    for text in ["25:00", "12:60", "abc", "9:5"] {
        assert!(schedule::parse("daily", text, time).is_err());
    }
}

#[test]
fn job_and_loop_builders_match_python_fields_and_preserve_explicit_policies() {
    let fixture = Fixture::new();
    let time = schedule::parse_iso("2026-05-12T09:30:00-07:00").unwrap();
    let stamp = schedule::iso(time);
    let owner = json!({"id":"owner001","name":"legacy","task":{"name":"Owner"},"hostname":"node","tmux_session":"cam-owner001"});
    let cases = vec![
        json!({}),
        json!({"no_expire":true}),
        json!({"ttl_days":2,"max_attempts":5}),
        json!({"expires_at":"2026-05-15T10:00:00Z","host":"remote"}),
    ];
    let expected = reference(
        &fixture,
        r#"
now=datetime.fromisoformat(data['now']);cron._now_local=lambda:now;cron_loop._now_local=lambda:now
cron._new_job_id=lambda:'fixedid';cron_loop._new_loop_id=lambda:'fixedid'
cron._hostname=lambda:'node'
out=[]
for options in data['options']:
    out.append(cron.build_job('job',{'type':'interval','every_seconds':1800},{'argv':['literal','--','你好']},created_at=data['now'],created_by={'type':'human','user':'fixture','tty':''},**options))
out.append(cron_loop.build_loop('loop',{'type':'daily','time':'09:00','timezone':'local'},'prompt\n你好',data['owner'],max_attempts=7))
print(json.dumps(out))
"#,
        &json!({"now":stamp,"owner":owner,"options":cases}),
    );
    let mut actual = cases
        .iter()
        .map(|options| {
            schedule::build_job(
                "job",
                &json!({"type":"interval","every_seconds":1800}),
                json!({"argv":["literal","--","你好"]}),
                options,
                &schedule::policy()["DEFAULT_CONFIG"],
                time,
                "node",
                json!({"type":"human","user":"fixture","tty":""}),
            )
            .unwrap()
        })
        .collect::<Vec<_>>();
    actual.push(
        schedule::build_loop(
            "loop",
            &json!({"type":"daily","time":"09:00","timezone":"local"}),
            "prompt\n你好",
            &owner,
            Some(7),
            time,
        )
        .unwrap(),
    );
    for value in &mut actual {
        value["id"] = json!("fixedid");
    }
    assert_eq!(json!(actual), expected);
}

#[tokio::test]
async fn tick_queues_without_executing_and_deduplicates_even_a_stale_due_file() {
    let fixture = Fixture::new();
    let original = fixture.job("job00001", json!({"argv":["/must-not-run"]}));
    let ids = Arc::new(Mutex::new(Vec::new()));
    let captured = ids.clone();
    let result = fixture
        .ctx
        .tick_with(schedule::now(), move |id| {
            captured.lock().unwrap().push(id.to_owned());
            Ok(123)
        })
        .await
        .unwrap();
    assert_eq!(result["queued"], 1);
    assert_eq!(ids.lock().unwrap().len(), 1);
    let updated = fixture.ctx.jobs().find("job00001").unwrap().unwrap();
    assert_ne!(
        updated["schedule"]["next_due_at"],
        original["schedule"]["next_due_at"]
    );
    assert_eq!(
        store::records(&fixture.ctx.runs())
            .iter()
            .filter(|r| r["event"] == "run_queued")
            .count(),
        1
    );
    fixture.ctx.jobs().save(&original).unwrap();
    let result = fixture
        .ctx
        .tick_with(schedule::now(), |_| panic!("duplicate spawn"))
        .await
        .unwrap();
    assert_eq!(result["queued"], 0);
}

#[tokio::test]
async fn tick_skips_foreign_and_missing_hosts_including_foreign_expiration() {
    let fixture = Fixture::new();
    let mut foreign = fixture.job("foreign1", json!({"argv":["unused"]}));
    foreign["host"] = json!("other-node");
    foreign["policy"]["expires_at"] = json!("2000-01-01T00:00:00Z");
    fixture.ctx.jobs().save(&foreign).unwrap();
    let mut missing = fixture.job("missing1", json!({"argv":["unused"]}));
    missing.as_object_mut().unwrap().remove("host".as_bytes());
    fixture.ctx.jobs().save(&missing).unwrap();
    assert_eq!(
        fixture
            .ctx
            .tick_with(schedule::now(), |_| panic!("foreign spawn"))
            .await
            .unwrap()["queued"],
        0
    );
    assert!(fixture.ctx.jobs().find("foreign1").unwrap().is_some());
    assert_eq!(
        store::records(&fixture.ctx.runs())
            .iter()
            .filter(|r| r["event"] == "job_skipped_host")
            .count(),
        2
    );
}

#[tokio::test]
async fn tick_obeys_nonblocking_lock_disabled_config_corruption_and_budget() {
    let fixture = Fixture::new();
    fixture.job("job00001", json!({"argv":["unused"]}));
    let held = store::try_lock(&fixture.ctx.ensure_runtime().unwrap().join("tick.lock"))
        .unwrap()
        .unwrap();
    assert_eq!(
        fixture
            .ctx
            .tick_with(schedule::now(), |_| panic!())
            .await
            .unwrap()["status"],
        "skipped_locked"
    );
    drop(held);
    let path = fixture.ctx.root().join("config.json");
    store::write(&path, &json!({"enabled":false})).unwrap();
    assert_eq!(
        fixture
            .ctx
            .tick_with(schedule::now(), |_| panic!())
            .await
            .unwrap()["status"],
        "disabled"
    );
    fs::write(&path, b"{broken").unwrap();
    assert_eq!(
        fixture
            .ctx
            .tick_with(schedule::now(), |_| panic!())
            .await
            .unwrap()["status"],
        "error"
    );
    assert_eq!(fs::read(&path).unwrap(), b"{broken");
    store::write(
        &path,
        &json!({"enabled":true,"tick":{"max_jobs_per_tick":1}}),
    )
    .unwrap();
    fixture.job("job00002", json!({"argv":["unused"]}));
    assert_eq!(
        fixture
            .ctx
            .tick_with(schedule::now(), |_| Ok(1))
            .await
            .unwrap()["queued"],
        1
    );
    fs::write(fixture.ctx.jobs().directory.join("broken.json"), b"{broken").unwrap();
    assert_eq!(
        fixture
            .ctx
            .tick_with(schedule::now(), |_| panic!())
            .await
            .unwrap()["status"],
        "error"
    );
}

#[tokio::test]
async fn worker_executes_once_logs_output_and_archives_successful_once_jobs() {
    let fixture = Fixture::new();
    let mut job=fixture.job("job00001",json!({"argv":["/bin/sh","-c","printf '你好 worker\\n'; printf 'stderr\\n' >&2"],"timeout_seconds":2}));
    job["schedule"]["type"] = json!("once");
    fixture.ctx.jobs().save(&job).unwrap();
    fixture.queue(&job, "run00001");
    assert_eq!(
        fixture.ctx.run("run00001").await.unwrap()["status"],
        "succeeded"
    );
    assert_eq!(
        fixture.ctx.run("run00001").await.unwrap()["status"],
        "terminal"
    );
    assert!(fixture.ctx.jobs().find("job00001").unwrap().is_none());
    let log = fixture.ctx.root().join("logs/run00001.log");
    let text = fs::read_to_string(&log).unwrap();
    assert!(text.contains("你好 worker") && text.contains("stderr"));
    assert_eq!(
        fs::metadata(log).unwrap().permissions().mode() & 0o777,
        0o600
    );
    assert_eq!(
        store::records(&fixture.ctx.runs())
            .iter()
            .filter(|r| r["event"] == "run_started")
            .count(),
        1
    );
    let archived = fs::read_dir(fixture.ctx.root().join("archive"))
        .unwrap()
        .next()
        .unwrap()
        .unwrap()
        .path();
    assert_eq!(
        store::read(&archived).unwrap()["recycle_reason"],
        "once_completed"
    );
}

#[tokio::test]
async fn two_workers_cannot_execute_a_run_twice_and_removed_jobs_do_not_reappear() {
    let fixture = Fixture::new();
    let gate = fixture.home.join("gate");
    let ready = fixture.home.join("ready");
    let count = fixture.home.join("count");
    let command = format!(
        "printf x >> '{}'; touch '{}'; while [ ! -f '{}' ]; do /bin/sleep .02; done",
        count.display(),
        ready.display(),
        gate.display()
    );
    let job = fixture.job("job00001", json!({"shell":command,"timeout_seconds":3}));
    fixture.queue(&job, "run00001");
    let context = fixture.ctx.clone();
    let first = tokio::spawn(async move { context.run("run00001").await.unwrap() });
    for _ in 0..100 {
        if ready.exists() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert!(ready.exists());
    assert_eq!(
        fixture.ctx.run("run00001").await.unwrap()["status"],
        "started"
    );
    {
        let jobs = fixture.ctx.jobs();
        let _lock = jobs.lock().unwrap();
        jobs.delete("job00001").unwrap();
    }
    fs::write(gate, b"release").unwrap();
    assert_eq!(first.await.unwrap()["status"], "succeeded");
    assert_eq!(fs::read(count).unwrap(), b"x");
    assert!(fixture.ctx.jobs().find("job00001").unwrap().is_none());
}

#[tokio::test]
async fn failed_and_timed_out_workers_record_attempts_then_recycle_at_the_limit() {
    let fixture = Fixture::new();
    let mut job = fixture.job("job00001", json!({"shell":"exit 9","timeout_seconds":2}));
    job["policy"]["max_attempts"] = json!(2);
    fixture.ctx.jobs().save(&job).unwrap();
    fixture.queue(&job, "run00001");
    assert_eq!(fixture.ctx.run("run00001").await.unwrap()["exit_code"], 9);
    assert_eq!(
        fixture.ctx.jobs().find("job00001").unwrap().unwrap()["state"]["attempts"],
        1
    );
    let mut job = fixture.ctx.jobs().find("job00001").unwrap().unwrap();
    job["command"] = json!({"argv":["/bin/sleep","10"],"timeout_seconds":1});
    fixture.ctx.jobs().save(&job).unwrap();
    fixture.queue(&job, "run00002");
    assert_eq!(
        fixture.ctx.run("run00002").await.unwrap()["status"],
        "run_timed_out"
    );
    assert!(fixture.ctx.jobs().find("job00001").unwrap().is_none());
    assert!(store::records(&fixture.ctx.runs())
        .iter()
        .any(|r| r["event"] == "job_recycled" && r["reason"] == "too_many_failures"));
}

#[tokio::test]
async fn loop_readiness_defers_without_spending_budget_and_failures_disable_the_loop() {
    let fixture = Fixture::new();
    let host = cam_core::info::hostname().unwrap();
    let owner = json!({"id":"owner001","name":"Owner","hostname":host,"status":"alive","state":"running","tmux_session":"cam-owner001"});
    fs::create_dir_all(&fixture.ctx.paths.cam_dir).unwrap();
    fs::write(
        fixture.ctx.paths.agents(),
        serde_json::to_vec(&json!([owner])).unwrap(),
    )
    .unwrap();
    let storage = fixture.ctx.loops("owner001").unwrap();
    let mut record = schedule::build_loop(
        "loop",
        &json!({"type":"interval","every_seconds":60,"next_due_at":"2000-01-01T00:00:00Z"}),
        "prompt",
        &owner,
        Some(1),
        schedule::now(),
    )
    .unwrap();
    record["extension"] = json!({"keep":[1,2]});
    storage.add(record.clone()).await.unwrap();
    let before = storage.load().unwrap();
    assert_eq!(
        fixture
            .ctx
            .tick_loops_with(schedule::now(), |_| async { panic!("busy dispatch") })
            .await
            .unwrap(),
        0
    );
    assert_eq!(storage.load().unwrap(), before);
    let mut owner = owner;
    owner["state"] = json!("idle");
    fs::write(
        fixture.ctx.paths.agents(),
        serde_json::to_vec(&json!([owner])).unwrap(),
    )
    .unwrap();
    assert_eq!(
        fixture
            .ctx
            .tick_loops_with(schedule::now(), |_| std::future::ready((
                false,
                "failed fixture".into()
            )))
            .await
            .unwrap(),
        1
    );
    let current = storage.load().unwrap()["loops"][0].clone();
    assert_eq!(current["enabled"], false);
    assert_eq!(current["state"]["attempts"], 1);
    assert_eq!(current["extension"], record["extension"]);
}

#[tokio::test]
async fn loop_edits_share_python_lock_and_concurrent_adds_keep_every_entry() {
    let fixture = Fixture::new();
    let storage = fixture.ctx.loops("owner001").unwrap();
    let mut workers = Vec::new();
    for n in 0..8 {
        let storage = storage.clone();
        workers.push(tokio::spawn(async move {
            storage
                .add(json!({"id":format!("loop{n}"),"name":format!("Loop {n}"),"extension":n}))
                .await
                .unwrap()
        }));
    }
    for worker in workers {
        worker.await.unwrap();
    }
    assert_eq!(
        storage.load().unwrap()["loops"].as_array().unwrap().len(),
        8
    );
    let python = std::env::var_os("CAMC_REFERENCE_PYTHON")
        .map(PathBuf::from)
        .or_else(|| {
            cam_core::process::executable_in_path(
                "python3".as_ref(),
                &std::env::var_os("PATH").unwrap_or_default(),
            )
        })
        .unwrap();
    let source = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../../src");
    let mut child=Command::new(python).args(["-B","-c","import sys\nsys.path.insert(0,sys.argv[1])\nfrom camc_pkg.cron_loop import LoopStore\ndef hold(envelope):\n envelope['source_extension']={'keep':[1,2]}\n print('LOCKED',flush=True)\n sys.stdin.read(1)\n return envelope\nLoopStore('owner001')._modify(hold)\n"]).arg(source).envs(&fixture.ctx.env).stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().unwrap();
    let mut line = String::new();
    BufReader::new(child.stdout.take().unwrap())
        .read_line(&mut line)
        .unwrap();
    assert_eq!(line.trim(), "LOCKED");
    let locked_storage = storage.clone();
    let mut pending = tokio::spawn(async move {
        locked_storage
            .add(json!({"id":"after-source","name":"After Source"}))
            .await
    });
    let waited = tokio::time::timeout(Duration::from_millis(80), &mut pending)
        .await
        .is_err();
    child.stdin.take().unwrap().write_all(b"x").unwrap();
    let status = child.wait().unwrap();
    let result = pending.await.unwrap();
    assert!(waited && status.success());
    result.unwrap();
    assert_eq!(
        storage.load().unwrap()["source_extension"],
        json!({"keep":[1,2]})
    );
    let expected = reference(
        &fixture,
        "s=cron_loop.LoopStore('owner001');print(json.dumps(s.load()))",
        &Value::Null,
    );
    assert_eq!(storage.load().unwrap(), expected);
    assert!(storage
        .add(json!({"id":"duplicate","name":"Loop 0"}))
        .await
        .is_err());
    storage.remove("loop0").await.unwrap();
    assert_eq!(
        storage.load().unwrap()["loops"].as_array().unwrap().len(),
        8
    );
}

#[tokio::test]
async fn invalid_limits_fail_closed_and_zero_attempts_keeps_the_legacy_default() {
    let fixture = Fixture::new();
    let mut job = fixture.job("job00001", json!({"argv":["/bin/false"]}));
    for config in [
        json!({"tick":{"max_jobs_per_tick":"invalid"}}),
        json!({"tick":{"max_jobs_per_tick":null}}),
        json!({"tick":[1]}),
    ] {
        store::write(&fixture.ctx.root().join("config.json"), &config).unwrap();
        assert!(store::config(&fixture.ctx.paths).is_err());
        // Parallel tests fork subprocesses, which can briefly inherit this
        // flock until exec closes it. Honor the nonblocking lock contract,
        // with a deadline so a real leaked lock still fails the test.
        let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
        let result = loop {
            let result = fixture
                .ctx
                .tick_with(schedule::now(), |_| panic!("invalid limit started work"))
                .await
                .unwrap();
            if result["status"] != "skipped_locked" {
                break result;
            }
            assert!(
                tokio::time::Instant::now() < deadline,
                "tick lock did not release"
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        };
        assert_eq!(result["status"], "error");
    }
    let mut config = schedule::policy()["DEFAULT_CONFIG"].clone();
    config["default_ttl_days"] = json!("invalid");
    assert!(schedule::build_job(
        "invalid",
        &json!({"type":"interval","every_seconds":60}),
        json!({}),
        &json!({}),
        &config,
        schedule::now(),
        "host",
        json!({})
    )
    .is_err());
    job["policy"]["max_attempts"] = json!(0);
    fixture.ctx.jobs().save(&job).unwrap();
    for n in 1..=3 {
        let id = format!("run{n}");
        fixture.queue(&job, &id);
        assert_eq!(fixture.ctx.run(&id).await.unwrap()["status"], "run_failed");
        assert_eq!(
            fixture.ctx.jobs().find("job00001").unwrap().is_some(),
            n < 3
        );
    }
}

#[test]
fn legacy_job_migration_and_ambiguous_lookup_keep_source_storage_contract() {
    let fixture = Fixture::new();
    let path = fixture.ctx.root().join("jobs.json");
    fs::create_dir_all(fixture.ctx.root()).unwrap();
    fs::write(&path,serde_json::to_vec(&json!({"jobs":[{"id":"abc11111","name":"First","host":"foreign","schedule":{"type":"interval","every_seconds":60,"next_due_at":"2030-01-01T00:00:00+00:00"},"created_at":"2026-01-01T00:00:00+00:00","command":{"argv":["x"]}},{"id":"abc22222","name":"Second","host":"foreign","schedule":{"type":"once","run_at":"2030-01-01T00:00:00+00:00"},"created_at":"2026-01-01T00:00:00+00:00"}]})).unwrap()).unwrap();
    let expected=reference(&fixture,"old=json.load(open(cron.CRON_LEGACY_FILE));print(json.dumps([cron._normalize_legacy_record(j) for j in old['jobs']]))",&Value::Null);
    assert_eq!(
        fixture.ctx.jobs().migrate("node", schedule::now()).unwrap(),
        2
    );
    assert_eq!(json!(fixture.ctx.jobs().jobs().unwrap()), expected);
    assert!(!path.exists() && fixture.ctx.root().join("jobs.json.migrated").exists());
    assert!(fixture.ctx.jobs().find("abc").is_err());
    assert_eq!(
        fixture.ctx.jobs().find("First").unwrap().unwrap()["id"],
        "abc11111"
    );
}

#[tokio::test]
async fn unix_home_cwd_executable_and_argv_survive_storage_and_execution() {
    use std::{
        ffi::OsString,
        os::unix::ffi::{OsStrExt, OsStringExt},
    };
    let mut fixture = Fixture::new();
    let home = fixture.home.join(OsString::from_vec(b"home-\xff".to_vec()));
    let cwd = home.join(OsString::from_vec(b"work-\xfe".to_vec()));
    fs::create_dir_all(&cwd).unwrap();
    fixture.ctx.paths = CamPaths::from_home(&home);
    fixture
        .ctx
        .env
        .insert("HOME".into(), home.as_os_str().to_owned());
    let executable = home.join(OsString::from_vec(b"command-\xfd".to_vec()));
    fs::write(&executable, b"#!/bin/sh\nprintf '%s\\n' \"$PWD\" \"$@\"\n").unwrap();
    fs::set_permissions(&executable, fs::Permissions::from_mode(0o700)).unwrap();
    let argument = UnixText::from_os(&OsString::from_vec(b"arg-\xfc $HOME; literal".to_vec()));
    let mut job = fixture.job(
        "bytes001",
        json!({
            "cwd": UnixPath::from(cwd.as_path()),
            "argv": [UnixText::from_os(executable.as_os_str()), argument, "--"],
            "timeout_seconds": 3
        }),
    );
    let extension =
        Value::parse(br#"{"surrogate":"\ud800","key\udcff":[184467440737095516160,1.25]}"#)
            .unwrap();
    job["source_extension"] = extension.clone();
    fixture.ctx.jobs().save(&job).unwrap();
    fixture.queue(&job, "bytes-run");
    let result = fixture.ctx.run("bytes-run").await.unwrap();
    assert_eq!(result["status"], "succeeded");
    let log_path = fixture.ctx.root().join("logs/bytes-run.log");
    let mut expected = cwd.as_os_str().as_bytes().to_vec();
    expected.push(b'\n');
    expected.extend(argument.to_os_string().unwrap().as_bytes());
    expected.extend_from_slice(b"\n--\n");
    assert_eq!(fs::read(&log_path).unwrap(), expected);
    let stored = fixture.ctx.jobs().find("bytes001").unwrap().unwrap();
    assert_eq!(stored["command"], job["command"]);
    assert_eq!(stored["source_extension"], extension);
    let events = store::records(&fixture.ctx.runs());
    let started = events.iter().find(|r| r["event"] == "run_started").unwrap();
    assert_eq!(
        started["log_path"],
        json!(UnixPath::from(log_path.as_path()))
    );
    assert!(events.iter().any(|r| r["event"] == "run_succeeded"));
    fixture.ctx.recycle_job(&stored, "fixture").unwrap();
    let archive = fs::read_dir(fixture.ctx.root().join("archive"))
        .unwrap()
        .next()
        .unwrap()
        .unwrap()
        .path();
    assert_eq!(
        store::read(&archive).unwrap()["source_extension"],
        extension
    );
    assert!(fixture.ctx.jobs().find("bytes001").unwrap().is_none());
}

#[tokio::test]
async fn shell_command_bytes_and_raw_named_json_files_remain_readable() {
    use std::{
        ffi::OsString,
        os::unix::ffi::{OsStrExt, OsStringExt},
    };
    let fixture = Fixture::new();
    let marker = fixture
        .home
        .join(OsString::from_vec(b"marker-\xff".to_vec()));
    let mut shell = UnixText::from("printf shell-ok > '");
    shell.push_text(&UnixText::from_os(marker.as_os_str()));
    shell.push_str("'");
    let job = fixture.job("shell001", json!({"shell":shell,"timeout_seconds":3}));
    let original = fixture.ctx.jobs().path("shell001").unwrap();
    let renamed = fixture
        .ctx
        .jobs()
        .directory
        .join(OsString::from_vec(b"legacy-\xfe.json".to_vec()));
    fs::rename(&original, &renamed).unwrap();
    fixture.ctx.jobs().validate().unwrap();
    assert_eq!(fixture.ctx.jobs().jobs().unwrap().len(), 1);
    assert_eq!(
        fixture.ctx.jobs().find("shell001").unwrap().unwrap()["command"],
        job["command"]
    );
    // Restore the canonical path before executing: state updates write by ID.
    fs::rename(&renamed, &original).unwrap();
    fixture.queue(&job, "shell-run");
    assert_eq!(
        fixture.ctx.run("shell-run").await.unwrap()["status"],
        "succeeded"
    );
    assert_eq!(fs::read(&marker).unwrap(), b"shell-ok");
    assert!(marker.as_os_str().as_bytes().ends_with(b"\xff"));
}
