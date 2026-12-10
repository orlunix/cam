use crate::{
    grammar,
    output::{self, Failure},
};
use cam_core::{
    launch::{self, RunOptions},
    paths::CamPaths,
    runtime::{self, Runtime},
    store::AgentStore,
};
use cam_json::{UnixPath, UnixText, UnixValue};
use clap::ArgMatches;
use serde_json::Value;

fn fail(error: impl std::fmt::Display) -> Failure {
    Failure::new(1, error.to_string())
}
fn values(name: &str, args: &ArgMatches) -> Result<Value, Failure> {
    let contract = grammar::contract();
    let spec = contract
        .parser
        .commands
        .iter()
        .find(|s| s.name == name)
        .unwrap();
    grammar::namespace(spec, args)
        .map(Value::Object)
        .map_err(|error| Failure::new(2, error.to_string()))
}
struct LaunchValues {
    value: Value,
    reference: Option<UnixText>,
    tool: Option<UnixText>,
    name: Option<UnixText>,
    prompt: UnixText,
    tags: Vec<UnixText>,
    tool_launcher: Option<UnixText>,
    path: Option<UnixPath>,
    tool_dir: Option<UnixPath>,
    system_file: Option<UnixPath>,
    tool_env: Vec<UnixText>,
    tool_args: Option<Vec<UnixText>>,
}
fn launch_values(name: &str, args: &ArgMatches) -> Result<LaunchValues, Failure> {
    let contract = grammar::contract();
    let spec = contract
        .parser
        .commands
        .iter()
        .find(|s| s.name == name)
        .unwrap();
    let mut data = UnixValue::Object(grammar::namespace_unix(spec, args));
    let path = |value: UnixValue| -> Result<Option<UnixPath>, Failure> {
        if value.is_null() || value.as_str() == Some("") {
            return Ok(None);
        }
        value
            .into_typed()
            .map(Some)
            .map_err(|_| Failure::new(2, "Invalid Unix launch path"))
    };
    let strings = |value: UnixValue| -> Result<Option<Vec<UnixText>>, Failure> {
        if value.is_null() {
            return Ok(None);
        }
        value
            .into_typed()
            .map(Some)
            .map_err(|_| Failure::new(2, "Invalid Unix launch arguments"))
    };
    let workspace = if name == "run"
        && args.value_source("path") != Some(clap::parser::ValueSource::CommandLine)
    {
        data["path"].take();
        None
    } else {
        path(data["path"].take())?
    };
    let tool_dir = path(data["tool_dir"].take())?;
    let system_file = path(data["system_file"].take())?;
    let tool_env = strings(data["tool_env"].take())?.unwrap_or_default();
    let tool_args = strings(data["tool_args"].take())?;
    let text = |value: UnixValue| -> Result<Option<UnixText>, Failure> {
        if value.is_null() {
            return Ok(None);
        }
        value
            .into_typed()
            .map(Some)
            .map_err(|_| Failure::new(2, "Invalid Unix launch text"))
    };
    let tool_launcher = if name == "run"
        && args.value_source("tool_launcher") != Some(clap::parser::ValueSource::CommandLine)
    {
        data["tool_launcher"].take();
        None
    } else {
        text(data["tool_launcher"].take())?
    };
    let name = text(data["name"].take())?.filter(|s| !s.is_empty());
    let tool = text(data["tool"].take())?.filter(|s| !s.is_empty());
    let prompt = text(data["prompt"].take())?.unwrap_or_default();
    let tags = strings(data["tag"].take())?.unwrap_or_default();
    let reference = text(data["id"].take())?;
    let value = data
        .into_unicode()
        .map_err(|_| Failure::new(2, "This launch field requires valid UTF-8"))?;
    Ok(LaunchValues {
        value,
        reference,
        tool,
        name,
        prompt,
        tags,
        tool_launcher,
        path: workspace,
        tool_dir,
        system_file,
        tool_env,
        tool_args,
    })
}

fn text<'a>(value: &'a Value, key: &str) -> Option<&'a str> {
    value[key].as_str().filter(|s| !s.is_empty())
}
fn display(record: &cam_core::record::AgentRecord) -> Result<(), Failure> {
    let progress = if record
        .get("runtime")
        .map(|r| r["manual_launcher"] == "waiting")
        .unwrap_or(false)
    {
        "Waiting in pane 0; run camc launcher to start the tool."
    } else {
        "Preparing in tmux; attach to follow launch progress."
    };
    let field = |value: Option<&UnixValue>| {
        value
            .and_then(UnixValue::as_text)
            .map(|s| s.to_os_string().unwrap_or_else(|_| s.to_json().into()))
            .unwrap_or_default()
    };
    let mut line =
        std::ffi::OsString::from(format!("  ID: {}  Tool: ", record.id().unwrap_or(""),));
    line.push(field(record.task_field("tool")));
    line.push(format!(
        "  Session: {}\n  Name: ",
        record.text("tmux_session").unwrap_or("")
    ));
    line.push(field(record.task_field("name")));
    line.push("\n  Path: ");
    line.push(field(record.session_field("context_path")));
    line.push(format!(
        "\n  {progress}\n  Attach: camc-rs attach {}\n",
        record.id().unwrap_or("")
    ));
    output::write_os(&line)
}

pub async fn run(args: &ArgMatches, paths: &CamPaths) -> Result<(), Failure> {
    let raw = launch_values("run", args)?;
    let value = raw.value;
    // No requested policy may be silently ignored while its native module is
    // being migrated. The candidate remains separate from production camc.
    if text(&value, "node").is_some() {
        return Err(output::pending("run --node"));
    }
    let tool = raw.tool.unwrap_or_else(|| "codex".into());
    let launcher = raw
        .tool_launcher
        .unwrap_or_else(|| launch::default_launcher(&Runtime::inherited()).into());
    let path = match raw.path {
        Some(path) => runtime::absolute(&path).map_err(fail)?,
        None => std::env::current_dir().map_err(fail)?,
    }
    .into();
    let options = RunOptions {
        tool,
        path,
        name: raw.name,
        prompt: raw.prompt,
        resume_session: text(&value, "resume_session").map(str::to_owned),
        system_prompt: text(&value, "system_prompt").map(str::to_owned),
        system_file: raw.system_file,
        tool_dir: raw.tool_dir,
        tool_env: raw.tool_env,
        tool_args: raw.tool_args.unwrap_or_default(),
        tool_launcher: launcher,
        use_env_tool: value["use_env_tool"].as_bool().unwrap_or(false),
        isolate_tool_home: value["isolate_tool_home"].as_i64().map(|n| n != 0),
        tags: raw.tags,
        auto_exit: value["auto_exit"].as_bool().unwrap_or(false),
        auto_exit_enable: value["auto_exit_enable"].as_bool().unwrap_or(false),
        reboot: false,
        api: text(&value, "api").map(str::to_owned),
        api_token: text(&value, "api_token").map(str::to_owned),
        no_default_api: value["no_default_api"].as_bool().unwrap_or(false),
    };
    options.validate().map_err(fail)?;
    let executable = std::env::current_exe().map_err(fail)?;
    let record = launch::begin(paths, options, &executable, None)
        .await
        .map_err(fail)?;
    display(&record)
}

pub async fn terminate(
    args: &ArgMatches,
    paths: &CamPaths,
    kill: bool,
    reference: Option<&str>,
) -> Result<(), Failure> {
    let reference = reference
        .or_else(|| output::string(args, "id"))
        .unwrap_or("");
    let record = launch::terminate(paths, reference, kill)
        .await
        .map_err(fail)?;
    output::write(&format!(
        "{} {}\n",
        if kill { "Killed" } else { "Stopped" },
        record.id().unwrap_or("")
    ))
}

pub async fn exit(
    args: &ArgMatches,
    paths: &CamPaths,
    reference: Option<&str>,
) -> Result<(), Failure> {
    let reference = reference
        .or_else(|| output::string(args, "id"))
        .unwrap_or("");
    let result = launch::graceful_exit(paths, reference)
        .await
        .map_err(fail)?;
    let id = result.record.id().unwrap_or("");
    output::write(&if result.stopped_preparation {
        format!("Stopped agent {id} (pane 0 reset; tmux retained if present)\n")
    } else if result.clean {
        format!("Agent {id} exited cleanly (tmux session still alive)\n")
    } else {
        format!("Agent {id} did not exit cleanly; process was killed (tmux alive)\n")
    })
}

pub async fn remove(
    args: &ArgMatches,
    paths: &CamPaths,
    reference: Option<&str>,
) -> Result<(), Failure> {
    let reference = reference
        .or_else(|| output::string(args, "id"))
        .unwrap_or("");
    let result = launch::remove(paths, reference, args.get_flag("archive"))
        .await
        .map_err(fail)?;
    if let Some(created) = &result.archive {
        super::archive::print_created(created)?;
    }
    let mut out = String::new();
    for warning in result.warnings {
        out.push_str(&format!("[rm] {warning}\n"));
    }
    if let Some(path) = result.prompt_removed {
        out.push_str(&format!(
            "System prompt block removed from {}\n",
            path.display()
        ));
    }
    out.push_str(&format!("Removed agent {}\n", result.id));
    output::write(&out)
}

pub async fn reboot(
    args: &ArgMatches,
    paths: &CamPaths,
    reference: Option<&str>,
) -> Result<(), Failure> {
    let raw = launch_values("reboot", args)?;
    let value = raw.value;
    let store = AgentStore::new(paths.agents());
    let reference = reference
        .or_else(|| raw.reference.as_ref().and_then(UnixText::as_str))
        .unwrap_or("");
    let record = store
        .get(reference)
        .map_err(fail)?
        .ok_or_else(|| Failure::new(1, "Agent not found"))?;
    if text(&value, "to").is_some() {
        return Err(Failure::new(
            2,
            "Use --tool-launcher for remote reboot; --to is not supported",
        ));
    }
    let mut options = RunOptions::from_record(&record).map_err(fail)?;
    if let Some(launcher) = raw.tool_launcher {
        options.tool_launcher = launcher;
    }
    if let Some(dir) = raw.tool_dir {
        options.tool_dir = Some(dir);
    }
    if let Some(env) = value["use_env_tool"].as_bool() {
        options.use_env_tool = env;
    }
    if let Some(args) = raw.tool_args {
        options.tool_args = args;
    }
    options
        .merge_tool_env(raw.tool_env)
        .map_err(|e| Failure::new(2, e.to_string()))?;
    // Reference replay validation exits 2, before destroying the old session.
    options
        .validate_replay(&record)
        .map_err(|error| Failure::new(2, error.to_string()))?;
    let old = launch::stop_for_reboot(paths, reference)
        .await
        .map_err(fail)?;
    let executable = std::env::current_exe().map_err(fail)?;
    let record = launch::begin(paths, options, &executable, Some(&old))
        .await
        .map_err(fail)?;
    display(&record)
}

pub fn update(args: &ArgMatches, paths: &CamPaths, reference: Option<&str>) -> Result<(), Failure> {
    let contract = grammar::contract();
    let spec = contract
        .parser
        .commands
        .iter()
        .find(|s| s.name == "update")
        .unwrap();
    let value = UnixValue::Object(grammar::namespace_unix(spec, args));
    let tags = |name: &str| -> Vec<UnixText> {
        value[name]
            .as_array()
            .map(|values| {
                values
                    .iter()
                    .filter_map(UnixValue::as_text)
                    .cloned()
                    .collect()
            })
            .unwrap_or_default()
    };
    let change = cam_core::properties::Update {
        name: value["name"].as_text().cloned(),
        auto_confirm: value["auto_confirm"].as_bool(),
        tags: tags("tag"),
        untag: tags("untag"),
    };
    let result = cam_core::properties::update(
        &AgentStore::new(paths.agents()),
        reference.or_else(|| value["id"].as_str()).unwrap_or(""),
        &change,
    )
    .map_err(fail)?;
    let mut output = std::ffi::OsString::new();
    for message in result.messages {
        output.push(message.to_os_string().map_err(fail)?);
        output.push("\n");
    }
    output.push(format!("Agent {} updated\n", result.id));
    output::write_os(&output)
}

pub async fn heal(args: &ArgMatches, paths: &CamPaths) -> Result<(), Failure> {
    let value = values("heal", args)?;
    if value["tmux"].as_bool() == Some(true) {
        let records = AgentStore::new(paths.agents()).list().map_err(fail)?;
        let (path, report) = cam_core::resources::refresh_tmux(paths, &records)
            .await
            .map_err(fail)?;
        return output::write(&format!(
            "Tmux: refreshed {}; {} server(s) reloaded, {} failed, {} skipped\n",
            path.display(),
            report.reloaded,
            report.failed,
            report.skipped
        ));
    }
    if value["restart"].as_bool() == Some(true) {
        return heal_local(paths, true, false).await;
    }
    if value["upgrade"].as_bool() == Some(true) {
        output::write("Note: 'heal --upgrade' is deprecated, use 'camc upgrade'\n")?;
        return super::maintenance::upgrade(paths).await;
    }
    if value["agents"].as_bool() == Some(true) {
        let report = cam_core::maintenance::migrate_legacy(paths)
            .await
            .map_err(fail)?;
        if let Some(path) = report.backup {
            output::write(&format!("Legacy agents backup: {}\n", path.display()))?;
        }
        return output::write(&format!(
            "Legacy agent migration: {} migrated, {} skipped\n",
            report.migrated, report.skipped
        ));
    }
    heal_local(paths, false, false).await
}

pub(super) async fn heal_local(
    paths: &CamPaths,
    restart: bool,
    restart_scheduler: bool,
) -> Result<(), Failure> {
    let executable = std::env::current_exe().map_err(fail)?;
    let report = cam_core::recovery::heal(paths, &executable, restart)
        .await
        .map_err(fail)?;
    for id in &report.repaired {
        output::write(&format!(
            "  {id}: state repaired (local process verified)\n"
        ))?;
    }
    for id in &report.restarted {
        output::write(&format!("  {id}: monitor restarted\n"))?;
    }
    output::write(&format!(
        "Monitors: {} healthy, {} restarted, {} duplicates removed; {} state repairs, {} skipped\n",
        report.healthy.len(),
        report.restarted.len(),
        report.duplicates_removed,
        report.repaired.len(),
        report.skipped.len()
    ))?;
    if report.legacy_pending > 0 {
        output::write("Legacy monitor/proxy migration pending; use installed camc for full legacy maintenance.\n")?;
    }
    let refreshed = cam_core::resources::refresh_local_skills(
        paths,
        &AgentStore::new(paths.agents()).list().map_err(fail)?,
    )
    .await
    .map_err(fail)?;
    if refreshed > 0 {
        output::write(&format!(
            "Heal: refreshed bundled skills in {refreshed} agent workspace(s)\n"
        ))?;
    }
    let context = cam_core::scheduler::Context::from_process(paths).map_err(fail)?;
    match context.repair_scheduler(restart_scheduler).await {
        Ok(Some(result))
            if !["running", "starting"].contains(&result["status"].as_str().unwrap_or("")) =>
        {
            output::write(&format!(
                "Cron: scheduler repair failed: {}\n",
                result["error"]
                    .as_str()
                    .unwrap_or_else(|| result["status"].as_str().unwrap_or("unknown"))
            ))?;
        }
        Err(error) => output::write(&format!("Cron: scheduler repair failed: {error}\n"))?,
        _ => (),
    }
    Ok(())
}
