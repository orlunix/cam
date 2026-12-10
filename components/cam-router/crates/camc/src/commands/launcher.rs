use crate::output::{self, Failure};
use cam_core::{launch::control, paths::CamPaths, runtime::Runtime};
use cam_json::UnixText;
use clap::ArgMatches;
use std::os::unix::process::CommandExt;

fn fail(error: impl std::fmt::Display) -> Failure {
    Failure::new(2, error.to_string())
}
fn text(args: &ArgMatches, name: &str) -> Option<UnixText> {
    args.try_get_raw(name)
        .ok()
        .flatten()?
        .next()
        .filter(|s| !s.is_empty())
        .map(UnixText::from_os)
}

pub async fn launcher(args: &ArgMatches, paths: &CamPaths, json: bool) -> Result<(), Failure> {
    let inspected = args.subcommand_matches("inspect");
    let reference = inspected
        .and_then(|child| text(child, "agent"))
        .or_else(|| text(args, "agent"));
    let env = Runtime::inherited();
    let context = control::context_text(paths, reference.as_ref(), &env)
        .await
        .map_err(fail)?;
    if let Some(child) = inspected {
        let report = control::inspection(paths, &context, env)
            .await
            .map_err(fail)?;
        if json
            || child
                .try_get_one::<bool>("json")
                .ok()
                .flatten()
                .copied()
                .unwrap_or(false)
        {
            return output::print_json(&report);
        }
        return output::write_os(
            &control::format_inspection(&report, control::retryable(paths, &context.record))
                .to_os_string()
                .map_err(fail)?,
        );
    }
    let executable = std::env::current_exe().map_err(fail)?;
    let restarted = control::restore(paths, &context, reference.is_some(), &executable)
        .await
        .map_err(fail)?;
    if restarted.fresh {
        output::write("[launcher] retained pane: starting a fresh tool session\n")?;
    }
    output::write("[launcher] auto: self -> battach -> ssh -> qsub\n")?;
    if restarted.inside_pane_zero {
        let _error = std::process::Command::new(&executable)
            .args(["_launch_worker", &restarted.id])
            .exec();
        control::rollback(paths, &restarted).map_err(fail)?;
        return Err(fail(
            "Could not execute launcher worker; inspect the pane before retrying",
        ));
    }
    output::write(&format!(
        "Restoring {} in pane 0; follow startup there.\n",
        restarted.id
    ))
}
