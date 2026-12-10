//! Isolated Client fixture; never distributed in release packages.
#[tokio::main]
async fn main() -> cam_protocol::Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) == Some("version") {
        println!("cam-clientd {}", env!("CARGO_PKG_VERSION"));
        return Ok(());
    }
    if args.len() == 2 && matches!(args[0].as_str(), "setup" | "setup-native") {
        let request: serde_json::Value = serde_json::from_slice(&std::fs::read(&args[1])?)?;
        let result = if args[0] == "setup-native" {
            cam_server::setup::cli(serde_json::from_value(request)?, None).await
                .map_err(|reason| cam_protocol::error(reason.0))?
        } else {
            cam_tui::ssh::test_setup_exchange(&request).await?
        };
        println!("{result}");
        return Ok(());
    }
    if args.len() != 3 || args[0] != "serve" || args[1] != "--config" {
        return Err(cam_protocol::error("fixture requires serve --config FILE"));
    }
    let path = std::path::PathBuf::from(&args[2]);
    cam_tui::daemon::serve_test_client(cam_tui::config::Config::load(&path)?, path).await
}
