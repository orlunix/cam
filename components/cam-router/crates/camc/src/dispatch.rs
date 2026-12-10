use crate::commands::{
    api, archive, info, launcher, lifecycle, maintenance, management, messages, scheduler,
    terminal, tunnel,
};
pub use crate::output::Failure;
use cam_core::paths::CamPaths;
use clap::ArgMatches;

pub async fn dispatch(matches: &ArgMatches, paths: &CamPaths) -> Result<(), Failure> {
    let reference = match crate::routing::route(matches, paths).await? {
        crate::routing::Decision::Handled(response) => return crate::routing::print(response),
        crate::routing::Decision::Local(id) => Some(id),
        crate::routing::Decision::Pass => None,
    };
    dispatch_with_reference(matches, paths, reference.as_deref()).await
}

/// Tunnel endpoint children execute a validated local operation, without
/// rediscovering another Server/bridge route for a missing local target.
pub async fn dispatch_local(matches: &ArgMatches, paths: &CamPaths) -> Result<(), Failure> {
    if !matches!(
        matches.subcommand_name(),
        Some("run" | "reboot" | "migrate")
    ) {
        crate::grammar::namespace_except(
            &crate::grammar::contract().parser,
            matches,
            crate::routing::local_unix_fields(matches.subcommand_name().unwrap_or("")),
        )
        .map_err(|error| Failure::new(2, error.to_string()))?;
    }
    let values = cam_json::UnixValue::Object(crate::grammar::namespace_unix(
        &crate::grammar::contract().parser,
        matches,
    ));
    let reference = crate::routing::local_raw_reference(&values, paths, false)?;
    dispatch_with_reference(matches, paths, reference.as_deref()).await
}
async fn dispatch_with_reference(
    matches: &ArgMatches,
    paths: &CamPaths,
    reference: Option<&str>,
) -> Result<(), Failure> {
    let json = matches.get_flag("json");
    match matches.subcommand() {
        Some(("init", args)) => maintenance::init(args, paths),
        Some(("upgrade", _)) => maintenance::upgrade(paths).await,
        Some(("env", args)) => maintenance::env(args, paths, json).await,
        Some(("skills", args)) => maintenance::skills(args, json),
        Some(("msg", args)) => messages::dispatch(args, paths, reference).await,
        Some(("cron", args)) => scheduler::dispatch(args, paths).await,
        Some(("tunnel", args)) => tunnel::dispatch(args, paths).await,
        Some(("list", args)) => info::list(args, paths, json).await,
        Some(("status", args)) => info::status(args, paths, json, reference).await,
        Some(("history", args)) => info::history(args, paths, json).await,
        Some(("capture", args)) => terminal::capture(args, paths, json, reference).await,
        Some(("send", args)) => terminal::send(args, paths, json, reference).await,
        Some(("key", args)) => terminal::key(args, paths, json, reference).await,
        Some(("logs", args)) => terminal::logs(args, paths, json, reference).await,
        Some(("attach", args)) => terminal::attach(args, paths, json, reference).await,
        Some(("run", args)) => lifecycle::run(args, paths).await,
        Some(("stop", args)) => lifecycle::terminate(args, paths, false, reference).await,
        Some(("exit", args)) => lifecycle::exit(args, paths, reference).await,
        Some(("kill", args)) => lifecycle::terminate(args, paths, true, reference).await,
        Some(("rm", args)) => lifecycle::remove(args, paths, reference).await,
        Some(("reboot" | "migrate", args)) => lifecycle::reboot(args, paths, reference).await,
        Some(("add", args)) => management::add(args, paths).await,
        Some(("prune", args)) => management::prune(args, paths).await,
        Some(("update", args)) => lifecycle::update(args, paths, reference),
        Some(("heal", args)) => lifecycle::heal(args, paths).await,
        Some(("launcher", args)) => launcher::launcher(args, paths, json).await,
        Some(("api", args)) => api::api(args, paths, json).await,
        Some(("archive", args)) => archive::dispatch(args, paths, json).await,
        Some((command, _)) => Err(crate::output::pending(command)),
        None => Ok(()),
    }
}
