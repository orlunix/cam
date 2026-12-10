//! Internal proxy process entry point, kept outside the public CLI grammar.
use crate::{
    api::proxy::{BoundProxy, Config},
    paths::CamPaths,
};
use clap::{Arg, Command};
use serde_json::{json, Value};
use std::io::Write;

pub async fn run(argv: &[String]) -> crate::Result<()> {
    let mut parser = Command::new("camc-rs _api_proxy");
    for name in [
        "upstream-url",
        "upstream-model",
        "alias",
        "owner",
        "generation",
        "available-endpoints",
        "reasoning-map",
    ] {
        parser = parser.arg(
            Arg::new(name)
                .long(name)
                .required(["upstream-url", "upstream-model", "alias"].contains(&name)),
        );
    }
    let args = parser
        .arg(
            Arg::new("port")
                .long("port")
                .value_parser(clap::value_parser!(u16))
                .default_value("0"),
        )
        .get_matches_from(std::iter::once("_api_proxy".to_owned()).chain(argv.iter().cloned()));
    let value = |name| args.get_one::<String>(name).cloned().unwrap_or_default();
    let endpoints = cam_json_compatible(&value("available-endpoints")).and_then(|v| match v {
        Value::Array(items) => Some(
            items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_owned)
                .collect(),
        ),
        Value::Object(items) => Some(items.keys().cloned().collect()),
        _ => None,
    });
    let mapping = cam_json_compatible(&value("reasoning-map"))
        .filter(Value::is_object)
        .unwrap_or(json!({}));
    // The owner record, not a terminal's SIGHUP, controls this process lifetime.
    unsafe {
        libc::signal(libc::SIGHUP, libc::SIG_IGN);
    }
    let proxy = BoundProxy::bind(
        Config {
            port: *args.get_one::<u16>("port").unwrap(),
            upstream_url: value("upstream-url"),
            model: value("upstream-model"),
            alias: value("alias"),
            owner: value("owner"),
            reasoning_mapping: mapping,
            available_endpoints: endpoints,
        },
        &CamPaths::from_env()?,
    )?;
    println!("{}", proxy.port);
    let _ = std::io::stdout().flush();
    let paths = CamPaths::from_env()?;
    let owner = value("owner");
    let generation = value("generation");
    proxy
        .serve_until(async {
            let mut terminate =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                    .expect("SIGTERM handler");
            let owner_end=async {
                if generation.is_empty() { std::future::pending::<()>().await; }
                crate::api::process::wait_revoked(&paths,&owner,&generation).await;
            };
            tokio::select! { _ = tokio::signal::ctrl_c() => {}, _ = terminate.recv() => {}, _ = owner_end => {} }
        })
        .await
}
fn cam_json_compatible(value: &str) -> Option<Value> {
    cam_json::parse(value.as_bytes()).ok()
}
