use crate::output::{self, Failure};
use cam_core::{management, paths::CamPaths};
use cam_json::UnixText;
use clap::ArgMatches;

pub async fn add(args: &ArgMatches, paths: &CamPaths) -> Result<(), Failure> {
    let session = output::string(args, "session").unwrap_or("");
    let raw = |key| {
        args.get_raw(key)
            .and_then(|mut values| values.next())
            .map(UnixText::from_os)
    };
    let tool = raw("tool").unwrap_or_else(|| "claude".into());
    let name = raw("name");
    let result = management::adopt(
        paths,
        session,
        &tool,
        name.as_ref(),
        &std::env::current_dir().map_err(|e| Failure::new(1, e.to_string()))?,
        &std::env::current_exe().map_err(|e| Failure::new(1, e.to_string()))?,
    )
    .await
    .map_err(|e| Failure::new(1, e.to_string()))?;
    let mut text = if result.existing {
        UnixText::from(format!(
            "Re-adopted '{session}' as agent {}\n",
            result.record.id().unwrap()
        ))
    } else {
        let mut text = UnixText::from(format!(
            "Adopted '{session}' as agent {} (tool=",
            result.record.id().unwrap()
        ));
        text.push_text(&tool);
        text.push_str(")\n");
        text
    };
    if !result.existing {
        if let Some(id) = result.record.text("session_id").filter(|s| !s.is_empty()) {
            text.push_str(&format!("  Session ID: {id}\n"));
        }
    }
    if let Some(pid) = result.monitor_pid {
        text.push_str(&format!("  Monitor already running (PID {pid})\n"));
    }
    if let Some(warning) = result.warning {
        text.push_str(&format!("[add] {warning}\n"));
    }
    output::write_os(
        &text
            .to_os_string()
            .map_err(|e| Failure::new(1, e.to_string()))?,
    )
}
pub async fn prune(args: &ArgMatches, paths: &CamPaths) -> Result<(), Failure> {
    let orphans = args.get_flag("orphans");
    let dry = args.get_flag("dry_run");
    let report = management::prune(paths, orphans, dry)
        .await
        .map_err(|e| Failure::new(1, e.to_string()))?;
    let mut out = report.messages.join("\n");
    if !out.is_empty() {
        out.push('\n');
    }
    if dry {
        out.push_str("[dry-run] ");
    }
    if orphans {
        out.push_str(&format!(
            "removed {} orphan{}; cleaned {} stale file{}\n",
            report.removed,
            if report.removed == 1 { "" } else { "s" },
            report.cleaned,
            if report.cleaned == 1 { "" } else { "s" }
        ));
    } else {
        out.push_str("nothing to do\n");
    }
    output::write(&out)
}
