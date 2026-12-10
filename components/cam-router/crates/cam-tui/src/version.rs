//! Inspect Client deployment capability without reading any user configuration.
use cam_protocol::{error, Result};
use serde_json::json;

pub fn output(program: &str, args: &[String]) -> Result<Option<String>> {
    if !matches!(
        args.first().map(String::as_str),
        Some("version" | "--version")
    ) {
        return Ok(None);
    }
    if args.len() > 2 || (args.len() == 2 && args[1] != "--json") {
        return Err(error("version accepts only --json"));
    }
    Ok(Some(if args.len() == 2 {
        json!({"version":env!("CARGO_PKG_VERSION"),"protocol":1,
            "native_setup":1,"server_version":cam_server::VERSION})
        .to_string()
    } else {
        format!("{program} {}", env!("CARGO_PKG_VERSION"))
    }))
}
