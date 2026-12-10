use crate::{
    output::{self, Failure},
    presentation::Renderer,
};
use cam_core::{
    adapter::{self, Adapter},
    paths::CamPaths,
    resources,
    runtime::{self, Runtime},
};
use clap::ArgMatches;
use serde_json::json;
use std::path::PathBuf;

fn fail(error: impl std::fmt::Display) -> Failure {
    Failure::new(1, error.to_string())
}

pub fn version() -> Result<(), Failure> {
    let home = std::env::var_os("HOME")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from);
    let mut out = format!(
        "camc v{} (rust-candidate; source {})\n\nSupported tools:\n",
        resources::source_version(),
        resources::source_build()
    );
    for (name, _) in adapter::ADAPTER_ASSETS
        .iter()
        .filter(|(name, _)| !name.ends_with(".boot.toml"))
    {
        let suffix = home
            .as_ref()
            .map(|home| home.join(".cam/configs").join(name))
            .filter(|path| path.exists())
            .map(|path| format!(" (config: {})", path.display()))
            .unwrap_or_else(|| " (embedded)".into());
        out.push_str(&format!("  {}{suffix}\n", name.trim_end_matches(".toml")));
    }
    output::write(&out)
}

pub fn init(args: &ArgMatches, paths: &CamPaths) -> Result<(), Failure> {
    let renderer = Renderer::stdout();
    let env = Runtime::inherited();
    output::write(&format!(
        "camc v{} — Coding Agent Manager (Rust candidate)\n\nChecking dependencies...\n",
        resources::source_version()
    ))?;
    let tmux = env
        .get("PATH")
        .and_then(|path| cam_core::process::executable_in_path("tmux".as_ref(), path.as_ref()));
    match tmux {
        Some(path) => output::write(&format!(
            "{}\n",
            renderer.paint(&format!("✓ tmux: {}", path.display()), "green")
        ))?,
        None => {
            return Err(Failure::new(
                1,
                "tmux: NOT FOUND (required)\n  Install: apt install tmux",
            ))
        }
    }
    for name in ["claude", "codex", "cursor-agent", "pi"] {
        match env
            .get("PATH")
            .and_then(|path| cam_core::process::executable_in_path(name.as_ref(), path.as_ref()))
        {
            Some(path) => output::write(&format!("✓ {name}: {}\n", path.display()))?,
            None => output::write(&format!("  · {name}: not found\n"))?,
        }
    }
    let config = paths.cam_dir.join("configs");
    std::fs::create_dir_all(&config).map_err(fail)?;
    output::write(&format!(
        "\nSetting up directories...\n  Config: {}\n",
        paths.cam_dir.display()
    ))?;
    let force = args.get_flag("force");
    for (boot, title) in [
        (false, "Writing adapter configs..."),
        (true, "Writing boot configs..."),
    ] {
        output::write(&format!("\n{title}\n"))?;
        for (name, status) in resources::install_configs(&config, force, boot) {
            output::write(&match status.as_str() {
                "skipped_exists" => format!("  · {name}: exists (use --force to overwrite)\n"),
                "created" | "overwritten" => format!("✓ {name}\n"),
                _ => format!("✗ {name}: {status}\n"),
            })?;
        }
    }
    // machine/context was retired by user instruction; do not recreate its
    // stale source init template or require a removed loader to finish setup.
    output::write("\nSetup complete!\n\nQuick start:\n  camc run \"fix the tests\"          # Launch a Codex agent\n  camc run                           # Codex interactive mode\n  camc run -t claude \"fix tests\"    # Explicit Claude agent\n  camc list                          # Show all agents\n  camc logs <id> -f                   # Follow output\n  camc attach <id>                    # Attach to tmux\n  camc stop <id>                      # Stop an agent\n")
}

pub async fn upgrade(paths: &CamPaths) -> Result<(), Failure> {
    let killed = cam_core::maintenance::stop_monitors(paths)
        .await
        .map_err(fail)?;
    output::write(&format!(
        "Upgrade: killed {killed} old monitor process(es)\n"
    ))?;
    let config = resources::install_configs(&paths.cam_dir.join("configs"), false, false);
    let created = config
        .iter()
        .filter(|(_, status)| status.as_str() == "created")
        .map(|(name, _)| name.as_str())
        .collect::<Vec<_>>();
    if !created.is_empty() {
        output::write(&format!(
            "Upgrade: created adapter config template(s): {}\n",
            created.join(", ")
        ))?;
    }
    for (name, status) in config
        .iter()
        .filter(|(_, status)| status.starts_with("error:"))
    {
        eprintln!("upgrade: config template {name}: {status}");
    }
    let named = cam_core::maintenance::name_unnamed(paths).map_err(fail)?;
    if named > 0 {
        output::write(&format!("Upgrade: named {named} unnamed agent(s)\n"))?;
    }
    super::lifecycle::heal_local(paths, false, true).await
}

pub fn skills(args: &ArgMatches, json_mode: bool) -> Result<(), Failure> {
    if args.subcommand_name() != Some("list") {
        return Err(Failure::new(1, "usage: camc skills list"));
    }
    let rows = resources::skills();
    if json_mode {
        return output::print_json(&json!(rows));
    }
    if rows.is_empty() {
        return output::write("No embedded skills.\n");
    }
    let mut out = String::new();
    for row in rows {
        let desc = row["description"].as_str().unwrap();
        let desc = if desc.chars().count() > 72 {
            format!("{}...", desc.chars().take(69).collect::<String>())
        } else {
            desc.into()
        };
        out.push_str(&format!(
            "{:<20}  {:<8}  {}\n",
            row["name"].as_str().unwrap(),
            "✓",
            desc
        ));
    }
    output::write(&out)
}

pub async fn env(args: &ArgMatches, paths: &CamPaths, json_mode: bool) -> Result<(), Failure> {
    use cam_json::{unix_json as json, UnixValue as Value};
    let args = args.subcommand().map(|(_, args)| args).unwrap_or(args);
    let tool = output::string(args, "tool").unwrap_or("claude");
    let json_mode = json_mode
        || args
            .try_get_one::<bool>("json")
            .ok()
            .flatten()
            .copied()
            .unwrap_or(false);
    let adapter = Adapter::load(tool, &paths.cam_dir.join("configs"), false)
        .map_err(fail)?
        .unwrap();
    let binary = adapter::strings(adapter.data["launch"].get("command"))
        .first()
        .cloned();
    // Linux current_exe needs /proc/self/exe. A read-only diagnostic should
    // still report an environment when /proc is absent (e.g. a minimal chroot).
    // An unusable invocation path is handled by capture's normal fallback.
    let executable = std::env::current_exe()
        .ok()
        .or_else(|| std::env::args_os().next().map(PathBuf::from))
        .unwrap_or_default();
    let runtime = Runtime::capture(
        Runtime::inherited(),
        None,
        None,
        &executable,
        std::time::Duration::from_secs(5),
    )
    .await;
    let mut readiness = runtime::readiness(&runtime, &adapter, false, None)
        .await
        .map_err(fail)?;
    let source = readiness.resolved["readiness_source"]
        .as_str()
        .unwrap_or("fallback")
        .to_owned();
    readiness
        .resolved
        .as_object_mut()
        .unwrap()
        .remove(b"readiness_source".as_slice());
    if let Some(tmux) = readiness.resolved["tmux"].as_str() {
        let tmux = tmux.to_owned();
        let from = if runtime.resolve("tmux").is_some() {
            "env"
        } else {
            "bin-fallback"
        };
        readiness.resolved["tmux_source"] = json!(from);
        if from == "env" {
            readiness.issues.push((
                "warn".into(),
                format!("tmux resolved from effective PATH ({tmux})"),
            ));
        }
    }
    if let Some(warnings) = readiness.resolved["tool_resolution"]["warnings"].as_array() {
        for warning in warnings.iter().filter_map(Value::as_str) {
            if !readiness
                .issues
                .iter()
                .any(|(_, message)| message == warning)
            {
                readiness.issues.push(("warn".into(), warning.into()));
            }
        }
    }
    if !adapter.known()
        && !adapter.data["readiness"].is_object()
        && readiness.resolved["tool"].is_null()
    {
        let raw = binary.as_deref().unwrap_or(tool);
        let warning = format!("tool not found in PATH; passing raw name to tmux: {raw}");
        readiness
            .issues
            .retain(|(_, s)| s != &format!("Tool '{tool}' not found"));
        readiness.issues.push(("warn".into(), warning.clone()));
        readiness.resolved["tool"] = json!(raw);
        readiness.resolved["tool_resolution"] =
            json!({"tool":tool,"bin":raw,"source":"unresolved","warnings":[warning]});
    }
    let mut report = json!({"tool":tool,"tool_binary":binary,"env_setup":null,"source":runtime.source,"shell":null,"path":null,"warnings":runtime.warnings,"issues":readiness.issues.iter().map(|(level,message)|json!({"level":level,"message":message})).collect::<Vec<_>>(),"resolved":readiness.resolved,"readiness_source":source});
    report["resolved"]
        .as_object_mut()
        .unwrap()
        .retain(|_, v| !v.is_null());
    if json_mode {
        // OsString's default serde format is a tagged byte array. Diagnostics
        // instead retain Python's JSON string format, including surrogateescape.
        let cam_json::UnixValue::Object(mut fields) = cam_json::UnixValue::from(report) else { unreachable!() };
        let path = runtime
            .env
            .get("PATH")
            .map(|s| cam_json::UnixText::from_os(s))
            .unwrap_or_default();
        fields.insert("path".into(), cam_json::UnixValue::String(path));
        fields.insert(
            "shell".into(),
            cam_json::UnixValue::String(cam_json::UnixText::from_os(runtime.shell.as_os_str())),
        );
        return output::print_json(&cam_json::UnixValue::Object(fields));
    }
    // Human presentation does not feed execution or saved launch state.
    report["shell"] = json!(runtime.shell.display().to_string());
    report["path"] = json!(runtime
        .env
        .get("PATH")
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_default());
    let mut out=format!("Effective env source: {}\nReadiness source:     {}\nLogin shell:          {}\nPATH:                 {}\n",report["source"].as_str().unwrap_or(""),source,report["shell"].as_str().filter(|s|!s.is_empty()).unwrap_or("(unknown)"),report["path"].as_str().unwrap_or(""));
    if !runtime.warnings.is_empty() {
        out.push_str("Warnings from env capture:\n");
        for warning in &runtime.warnings {
            out.push_str(&format!("  - {warning}\n"));
        }
    }
    out.push_str(&format!(
        "Resolved:\n  tmux: {}\n  {tool}:   {}\n",
        report["resolved"]["tmux"].as_str().unwrap_or("(not found)"),
        report["resolved"]["tool"].as_str().unwrap_or("(not found)")
    ));
    if readiness.issues.is_empty() {
        out.push_str("Readiness: OK\n");
    } else {
        out.push_str("Readiness issues:\n");
        for (level, message) in readiness.issues {
            out.push_str(&format!("  [{}] {message}\n", level.to_uppercase()));
        }
    }
    output::write(&out)
}
