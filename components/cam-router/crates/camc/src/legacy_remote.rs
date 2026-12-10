//! Raw argv compatibility routes run before Clap, as in the legacy CLI. Current
//! Server IPC owns supported requests whenever its endpoint is configured.
use crate::output::{self, Failure};
use cam_core::{
    legacy_remote::{Context, Output},
    paths::CamPaths,
    runtime::Runtime,
    server_client,
};

pub fn eligible<S: AsRef<std::ffi::OsStr> + Clone + From<&'static str>>(argv: &[S]) -> bool {
    argv.first().and_then(|s| s.as_ref().to_str()) == Some("--hub-drain")
        || cam_core::legacy_remote::target_pos(argv).is_some()
        || {
            let argv = cam_core::legacy_remote::ferry(argv);
            argv.first().and_then(|s| s.as_ref().to_str()) == Some("list")
                && argv
                    .iter()
                    .any(|s| matches!(s.as_ref().to_str(), Some("-a" | "--all")))
        }
}
/// The legacy ferry appends global JSON after the verb. A local-only child
/// must restore it to the root parser when that command has no own JSON flag.
pub fn local_ferry_argv<S: AsRef<std::ffi::OsStr> + From<&'static str>>(
    mut argv: Vec<S>,
) -> Vec<S> {
    if argv.last().and_then(|s| s.as_ref().to_str()) != Some("--json") {
        return argv;
    }
    let contract = crate::grammar::contract();
    let mut spec = &contract.parser;
    for token in argv.iter().skip(1) {
        match spec.commands.iter().find(|c| {
            token.as_ref() == std::ffi::OsStr::new(&c.name)
                || c.aliases
                    .iter()
                    .any(|a| token.as_ref() == std::ffi::OsStr::new(a))
        }) {
            Some(child) => spec = child,
            None => break,
        }
    }
    if !spec
        .arguments
        .iter()
        .any(|a| a.options.iter().any(|o| o == "--json"))
    {
        argv.pop();
        argv.insert(1, "--json".into());
    }
    argv
}
pub async fn preparse<S: AsRef<std::ffi::OsStr>>(
    argv: &[S],
    paths: &CamPaths,
) -> Result<bool, Failure> {
    let env = Runtime::inherited();
    let context = Context::new(paths, &env);
    let drain = argv.first().and_then(|s| s.as_ref().to_str()) == Some("--hub-drain");
    if !drain && !matches!(server_client::endpoint(paths, &env), Ok(None)) {
        return Ok(false);
    }
    if !drain
        && argv.iter().any(|s| s.as_ref().to_str().is_none())
        && !context.needs_remote(argv).map_err(fail)?
    {
        return Ok(false);
    }
    let argv = argv
        .iter()
        .map(|value| {
            value.as_ref().to_str().map(str::to_owned).ok_or_else(|| {
                Failure::new(
                    2,
                    "Legacy remote routing does not yet support non-UTF-8 arguments",
                )
            })
        })
        .collect::<Result<Vec<_>, _>>()?;
    if argv.first().map(String::as_str) == Some("--hub-drain") {
        let mut id = String::new();
        let mut i = 1;
        while i < argv.len() {
            if argv[i] == "--bridge-id" && i + 1 < argv.len() {
                id = argv[i + 1].clone();
                i += 2;
            } else {
                if let Some(value) = argv[i].strip_prefix("--bridge-id=") {
                    id = value.into();
                }
                i += 1;
            }
        }
        let drain = context.hub_drain(&id).map_err(fail)?;
        output::write(&format!(
            "{}\n",
            serde_json::to_string(&drain.requests).map_err(fail)?
        ))?;
        drain.acknowledge();
        return Ok(true);
    }
    let route = context.route(&argv).map_err(fail)?;
    if let Some(route) = route {
        let response = context
            .submit(route, &mut std::io::stdin().lock())
            .await
            .map_err(fail)?;
        print(response)?;
        return Ok(true);
    }
    Ok(false)
}
pub(crate) fn fail(error: impl std::fmt::Display) -> Failure {
    Failure::new(1, format!("camc: {error}"))
}
pub(crate) fn print(response: Output) -> Result<(), Failure> {
    use std::io::Write;
    output::write(&response.stdout)?;
    std::io::stderr()
        .write_all(response.stderr.as_bytes())
        .map_err(fail)?;
    if response.code == 0 {
        Ok(())
    } else {
        Err(Failure::new(response.code, ""))
    }
}
