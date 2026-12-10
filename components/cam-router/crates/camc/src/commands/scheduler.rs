use crate::output::{self, Failure};
use cam_core::{
    info,
    paths::CamPaths,
    record::AgentRecord,
    scheduler::{self, schedule, store, string, Context},
    store::AgentStore,
};
use cam_json::{unix_json as json, UnixPath, UnixText, UnixValue as Value};
use clap::ArgMatches;

fn text<'a>(args: &'a ArgMatches, key: &str) -> Option<&'a str> {
    output::string(args, key)
}
fn raw<'a>(args: &'a ArgMatches, key: &str) -> Option<&'a std::ffi::OsStr> {
    args.try_get_raw(key).ok().flatten()?.next()
}
fn integer(args: &ArgMatches, key: &str) -> Option<i64> {
    args.try_get_one::<i64>(key).ok().flatten().copied()
}
fn fail(operation: &str, error: impl std::fmt::Display) -> Failure {
    Failure::new(1, format!("camc cron {operation}: {error}"))
}
fn write_named(prefix: &str, name: &UnixText, suffix: &str) -> Result<(), Failure> {
    let mut text = UnixText::from(prefix);
    text.push_text(name);
    text.push_str(suffix);
    let output = text
        .to_os_string()
        .unwrap_or_else(|_| text.to_json().into());
    output::write_os(&output)
}
fn record_name(record: &Value) -> UnixText {
    record["name"].as_text().cloned().unwrap_or_default()
}
fn name_column(record: &Value) -> UnixText {
    let name = record_name(record);
    let mut name = UnixText::from_codepoints(name.codepoints().take(20)).unwrap();
    name.push_str(&" ".repeat(20 - name.char_count()));
    name
}
fn short(value: &str, n: usize) -> String {
    value.chars().take(n).collect()
}
fn print_json(value: &Value) -> Result<(), Failure> {
    output::write(&(serde_json::to_string(value).map_err(|e| fail("", e))? + "\n"))
}
fn value(value: &Value, default: &str) -> String {
    match value {
        Value::Null => default.into(),
        Value::String(s) => s.as_str().map(str::to_owned).unwrap_or_else(|| s.to_json()),
        Value::Bool(b) => if *b { "True" } else { "False" }.into(),
        v => v.to_string(),
    }
}
fn fallback<'a>(value: &'a Value, default: &'a str) -> &'a str {
    value.as_str().filter(|s| !s.is_empty()).unwrap_or(default)
}
fn owner_field(owner: &AgentRecord, key: &str) -> UnixText {
    owner
        .get("task")
        .and_then(|v| v.get(key))
        .filter(|v| !v.is_null())
        .or_else(|| owner.get(key))
        .and_then(|v| v.as_text())
        .cloned()
        .unwrap_or_default()
}
fn owner(paths: &CamPaths, label: &UnixText) -> Result<AgentRecord, String> {
    if label.is_empty() {
        return Err("owner is required".into());
    }
    AgentStore::new(paths.agents())
        .get_text(label)
        .map_err(|e| e.to_string())?
        .ok_or_else(|| {
            format!(
                "no agent matching '{}'",
                label
                    .as_str()
                    .map(str::to_owned)
                    .unwrap_or_else(|| label.to_json())
            )
        })
}
fn loop_store(ctx: &Context, owner: &AgentRecord) -> Result<store::LoopStore, Failure> {
    let mut storage = ctx
        .loops(owner.id().unwrap_or(""))
        .map_err(|e| fail("--loop", e))?;
    storage.owner_name = owner_field(owner, "name");
    storage.session = owner_field(owner, "tmux_session");
    Ok(storage)
}
async fn ensure(ctx: &Context) {
    if let Err(error) = ctx.ensure_scheduler(false).await {
        eprintln!("camc cron: scheduler startup failed: {error}");
    }
}
fn parse(args: &ArgMatches) -> Result<Value, Failure> {
    let operation = if args.get_flag("loop") {
        "add --loop"
    } else {
        "add"
    };
    for (key, kind) in [
        ("every", "every"),
        ("daily", "daily"),
        ("at_time", "at"),
        ("in_dur", "in"),
    ] {
        if let Some(text) = text(args, key).filter(|s| !s.is_empty()) {
            return schedule::parse(kind, text, schedule::now()).map_err(|e| fail(operation, e));
        }
    }
    Err(fail(operation, "a schedule preset is required"))
}
pub async fn dispatch(args: &ArgMatches, paths: &CamPaths) -> Result<(), Failure> {
    let ctx = Context::from_process(paths).map_err(|e| fail("", e))?;
    match args.subcommand() {
        Some(("add", args)) => add(args, &ctx).await,
        Some(("list", args)) => list(args, &ctx).await,
        Some(("rm", args)) => remove(args, &ctx).await,
        Some(("tick", _)) => {
            let result = ctx
                .tick(schedule::now())
                .await
                .map_err(|e| fail("tick", e))?;
            let queued = result["queued"].as_i64().unwrap_or(0);
            if queued != 0 {
                output::write(&format!("cron tick: queued {queued} job(s)\n"))?;
            }
            Ok(())
        }
        Some(("run", args)) => {
            let result = ctx
                .run(text(args, "run_id").unwrap_or(""))
                .await
                .map_err(|e| fail("run", e))?;
            if [
                "run_failed",
                "run_timed_out",
                "missing",
                "no_job",
                "no_command",
            ]
            .contains(&string(&result, "status"))
            {
                Err(Failure::new(1, ""))
            } else {
                Ok(())
            }
        }
        _ => Err(Failure::new(
            1,
            schedule::policy()["usage"]
                .as_str()
                .unwrap_or("usage: camc cron {add,rm,list,tick,run} ..."),
        )),
    }
}
async fn add(args: &ArgMatches, ctx: &Context) -> Result<(), Failure> {
    let loop_mode = args.get_flag("loop");
    let operation = if loop_mode { "add --loop" } else { "add" };
    let name = raw(args, "name").map(UnixText::from_os).unwrap_or_default();
    let words = args
        .get_raw("cmd_argv")
        .into_iter()
        .flatten()
        .map(UnixText::from_os)
        .collect::<Vec<_>>();
    // Clap already removes the outer separator; subsequent `--` are argv.
    let argv = words.clone();
    let shell = raw(args, "shell_cmd")
        .filter(|s| !s.is_empty())
        .map(UnixText::from_os);
    if loop_mode {
        let label = raw(args, "owner")
            .map(UnixText::from_os)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| fail(operation, "--owner is required"))?;
        if name.is_empty() {
            return Err(fail(operation, "--name is required"));
        }
        if shell.is_some() || words.iter().any(|s| s.as_str() != Some("--")) {
            return Err(fail(operation,"--shell and `-- COMMAND...` are not allowed in loop mode (loops send prompt text only)"));
        }
        let mut prompt = text(args, "prompt").unwrap_or("").to_owned();
        if let Some(path) = raw(args, "prompt_file").filter(|s| !s.is_empty()) {
            if !prompt.is_empty() {
                return Err(fail(
                    operation,
                    "--prompt and --prompt-file are mutually exclusive",
                ));
            }
            let path = cam_core::server_client::expand_os(path, &ctx.paths);
            prompt = std::fs::read_to_string(&path)
                .map_err(|e| fail(operation, format!("--prompt-file unreadable: {e}")))?
                .replace("\r\n", "\n")
                .replace('\r', "\n");
        }
        if prompt.trim().is_empty() {
            return Err(fail(operation, "--prompt or --prompt-file is required"));
        }
        let schedule = parse(args)?;
        let owner = owner(&ctx.paths, &label).map_err(|e| fail(operation, e))?;
        let record = schedule::build_loop(
            &name,
            &schedule,
            &prompt,
            &Value::from_serialize(&owner).map_err(|e| fail(operation, e))?,
            integer(args, "max_attempts"),
            schedule::now(),
        )
        .map_err(|e| fail(operation, e))?;
        let storage = loop_store(ctx, &owner)?;
        storage
            .add(record.clone())
            .await
            .map_err(|e| fail(operation, e))?;
        write_named(
            "added agent loop ",
            &name,
            &format!(" ({})\nowner: ", string(&record, "id")),
        )?;
        let label = if storage.owner_name.is_empty() {
            "(unnamed)".into()
        } else {
            storage.owner_name.clone()
        };
        write_named(
            "",
            &label,
            &format!(" ({})\nexecutor: host-tick\n", storage.owner),
        )?;
        if scheduler::same_host(
            owner.text("hostname").unwrap_or(""),
            &info::hostname().map_err(|e| fail(operation, e))?,
        ) {
            ensure(ctx).await;
        }
        return Ok(());
    }
    if ["owner", "prompt", "prompt_file"]
        .iter()
        .any(|key| raw(args, key).map(|s| !s.is_empty()).unwrap_or(false))
    {
        return Err(fail(
            operation,
            "--owner / --prompt / --prompt-file require --loop",
        ));
    }
    let schedule = parse(args)?;
    if shell.is_some() && !argv.is_empty() {
        return Err(fail(
            operation,
            "--shell is mutually exclusive with -- COMMAND...",
        ));
    }
    if shell.is_none() && argv.is_empty() {
        return Err(fail(
            operation,
            "a command is required — pass `-- argv...` or --shell",
        ));
    }
    let cwd = cam_core::runtime::absolute(std::path::Path::new(
        raw(args, "cwd")
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| ".".as_ref()),
    ))
    .map_err(|e| fail(operation, e))?;
    let mut command =
        json!({"cwd":UnixPath::from(cwd),"timeout_seconds":integer(args,"timeout").unwrap_or(60)});
    if !argv.is_empty() {
        command["argv"] = json!(argv);
    } else {
        command["shell"] = json!(shell.unwrap());
    }
    store::ensure_config(&ctx.paths).map_err(|e| fail(operation, e))?;
    let config =
        store::config(&ctx.paths).unwrap_or_else(|_| schedule::policy()["DEFAULT_CONFIG"].clone());
    let options = json!({"ttl_days":integer(args,"ttl_days"),"max_attempts":integer(args,"max_attempts"),"expires_at":text(args,"expires_at"),"no_expire":args.get_flag("no_expire"),"host":text(args,"host")});
    let record = schedule::build_job(
        &name,
        &schedule,
        command,
        &options,
        &config,
        schedule::now(),
        &info::hostname().map_err(|e| fail(operation, e))?,
        ctx.creator(),
    )
    .map_err(|e| fail(operation, e))?;
    let jobs = ctx.jobs();
    {
        let _lock = jobs.lock().map_err(|e| fail(operation, e))?;
        jobs.add(&record).map_err(|e| fail(operation, e))?;
    }
    write_named(
        "added cron job ",
        &name,
        &format!(" ({})\n", string(&record, "id")),
    )?;
    if scheduler::same_host(
        string(&record, "host"),
        &info::hostname().map_err(|e| fail(operation, e))?,
    ) {
        ensure(ctx).await;
    }
    Ok(())
}
async fn remove(args: &ArgMatches, ctx: &Context) -> Result<(), Failure> {
    let key = raw(args, "id_or_name")
        .map(UnixText::from_os)
        .unwrap_or_default();
    if args.get_flag("loop") {
        let label = raw(args, "owner")
            .map(UnixText::from_os)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| fail("rm --loop", "--owner is required"))?;
        let owner = owner(&ctx.paths, &label).map_err(|e| fail("rm --loop", e))?;
        let storage = loop_store(ctx, &owner)?;
        let record = storage
            .remove_text(&key)
            .await
            .map_err(|e| fail("rm --loop", e))?
            .ok_or_else(|| {
                fail(
                    "rm --loop",
                    format!(
                        "no loop matched {} for owner '{}'",
                        key.to_json(),
                        storage.owner
                    ),
                )
            })?;
        return write_named(
            "removed agent loop ",
            &record_name(&record),
            &format!(" ({}) for owner {}\n", string(&record, "id"), storage.owner),
        );
    }
    let jobs = ctx.jobs();
    let _lock = jobs.lock().map_err(|e| fail("rm", e))?;
    jobs.validate().map_err(|e| fail("rm", e))?;
    let record = jobs
        .find_text(&key)
        .map_err(|e| fail("rm", e))?
        .ok_or_else(|| fail("rm", format!("no job matched {}", key.to_json())))?;
    let archive = store::archive(&ctx.root().join("archive"), &record, "manual_remove", false)
        .map_err(|e| fail("rm", e))?;
    jobs.delete(string(&record, "id"))
        .map_err(|e| fail("rm", e))?;
    store::append(&ctx.runs(),json!({"event":"job_removed","job_id":record["id"],"job_name":record["name"],"archive_path":UnixPath::from(archive)})).map_err(|e|fail("rm",e))?;
    ctx.emit(
        "cron_job_recycled",
        json!({"job_id":record["id"],"reason":"manual_remove"}),
    );
    write_named(
        "removed cron job ",
        &record_name(&record),
        &format!(" ({})\n", string(&record, "id")),
    )
}
async fn list(args: &ArgMatches, ctx: &Context) -> Result<(), Failure> {
    let json_out = args.get_flag("json_out");
    if args.get_flag("loop") {
        let label = raw(args, "owner")
            .map(UnixText::from_os)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| fail("list --loop", "--owner is required"))?;
        let owner = match owner(&ctx.paths, &label) {
            Ok(owner) => owner,
            Err(error) => {
                if json_out {
                    print_json(&json!({"agent_id":label,"count":0,"loops":[],"error":error}))?;
                    return Err(Failure::new(1, ""));
                }
                return Err(fail("list --loop", error));
            }
        };
        let storage = loop_store(ctx, &owner)?;
        let envelope = storage
            .load()
            .map_err(|e| fail("list --loop", format!("loop file corrupt: {e}")))?;
        let records = envelope["loops"].as_array().unwrap();
        if !records.is_empty()
            && scheduler::same_host(
                owner.text("hostname").unwrap_or(""),
                &info::hostname().map_err(|e| fail("list --loop", e))?,
            )
        {
            ensure(ctx).await;
        }
        if json_out {
            let records=records.iter().map(|r|{let schedule=r.get("schedule").filter(|v|v.is_object()).cloned().unwrap_or(json!({}));let action=r.get("action").filter(|v|v.is_object()).cloned().unwrap_or(json!({}));let state=r.get("state").filter(|v|v.is_object()).cloned().unwrap_or(json!({}));json!({"id":r.get("id"),"name":r.get("name"),"owner":r.get("owner"),"enabled":scheduler::enabled(r),"schedule":schedule,"prompt":action.get("text").cloned().unwrap_or(json!("")),"next_due_at":schedule.get("next_due_at"),"last_status":state.get("last_status"),"last_due_at":state.get("last_due_at"),"last_run_id":state.get("last_msg_id"),"action":action,"policy":r.get("policy"),"state":state})}).collect::<Vec<_>>();
            return print_json(
                &json!({"agent_id":storage.owner,"agent_name":storage.owner_name,"count":records.len(),"loops":records}),
            );
        }
        if records.is_empty() {
            let label = if storage.owner_name.is_empty() {
                storage.owner.clone().into()
            } else {
                storage.owner_name.clone()
            };
            return write_named("No agent loops for ", &label, ".\n");
        }
        output::write(&format!(
            "{:<9}  {:<20}  {:<15}  {:<3}  {:<19}  {:<9}  {}\n",
            "ID", "NAME", "SCHED", "EN", "NEXT", "LAST", "MSG"
        ))?;
        for r in records.iter() {
            write_named(
                &format!("{:<9}  ", short(string(r, "id"), 9)),
                &name_column(r),
                &format!(
                    "  {:<15}  {:<3}  {:<19}  {:<9}  {}\n",
                    short(&schedule::label(r), 15),
                    if scheduler::enabled(r) { "y" } else { "n" },
                    short(fallback(&r["schedule"]["next_due_at"], "-"), 19),
                    short(fallback(&r["state"]["last_status"], "-"), 9),
                    fallback(&r["state"]["last_msg_id"], "-")
                ),
            )?;
        }
        return Ok(());
    }
    let jobs = ctx.jobs();
    if jobs.root.join("jobs.json").exists() {
        let _lock = jobs.lock().map_err(|e| fail("list", e))?;
        jobs.migrate(
            &info::hostname().map_err(|e| fail("list", e))?,
            schedule::now(),
        )
        .map_err(|e| fail("list", e))?;
    }
    jobs.validate().map_err(|e| fail("list", e))?;
    let records = jobs.jobs().map_err(|e| fail("list", e))?;
    let host = info::hostname().map_err(|e| fail("list", e))?;
    if records.iter().any(|r| {
        scheduler::enabled(r)
            && !string(r, "host").is_empty()
            && scheduler::same_host(string(r, "host"), &host)
    }) {
        ensure(ctx).await;
    }
    if json_out {
        let records=records.iter().map(|r|json!({"id":r.get("id"),"name":r.get("name"),"enabled":scheduler::enabled(r),"kind":r.get("kind"),"schedule":r.get("schedule"),"host":r.get("host"),"expires_at":r["policy"].get("expires_at"),"max_attempts":r["policy"].get("max_attempts"),"attempts":r["state"].get("attempts").cloned().unwrap_or(json!(0)),"last_status":r["state"].get("last_status"),"last_due_at":r["state"].get("last_due_at"),"last_run_id":r["state"].get("last_run_id")})).collect::<Vec<_>>();
        return print_json(&json!({"count":records.len(),"jobs":records}));
    }
    if records.is_empty() {
        return output::write("No cron jobs.\n");
    }
    output::write(&format!(
        "{:<9}  {:<20}  {:<18}  {:<3}  {:<15}  {:<19}  {:<7}  {}\n",
        "ID", "NAME", "SCHED", "EN", "HOST", "EXPIRES", "ATT/MAX", "LAST"
    ))?;
    for r in records.iter() {
        write_named(
            &format!("{:<9}  ", short(string(r, "id"), 9)),
            &name_column(r),
            &format!(
                "  {:<18}  {:<3}  {:<15}  {:<19}  {:<7}  {}\n",
                short(&schedule::label(r), 18),
                if scheduler::enabled(r) { "y" } else { "n" },
                short(string(r, "host"), 15),
                short(fallback(&r["policy"]["expires_at"], "-"), 19),
                format!(
                    "{}/{}",
                    value(r["state"].get("attempts").unwrap_or(&json!(0)), "None"),
                    value(
                        r["policy"].get("max_attempts").unwrap_or(&json!("?")),
                        "None"
                    )
                ),
                fallback(&r["state"]["last_status"], "-")
            ),
        )?;
    }
    Ok(())
}
