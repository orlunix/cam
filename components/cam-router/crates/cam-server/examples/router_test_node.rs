//! Simulate separate Linux Nodes in process tests on one host. Not shipped.
fn main() {
    let argv=std::env::args().collect::<Vec<_>>();
    // Managed recovery validates /proc/PID/exe even when its socket is gone.
    // Match the production identity contract without bypassing those checks.
    if argv.len() == 2 && argv[1] == "version" {
        println!("cam-server {}", cam_server::VERSION);
        return;
    }
    if let Some(code)=cam_server::native_entrypoint(&argv){std::process::exit(code);}
    let runtime=tokio::runtime::Builder::new_multi_thread().worker_threads(2).enable_all().build().expect("test Node runtime");
    runtime.block_on(run());
}
async fn run() {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let outcome = async {
        if args.len() == 3 && args[0] == "status" && args[1] == "--socket" {
            use cam_protocol::{read_frame, write_frame};
            use serde_json::json;
            let stream = tokio::net::UnixStream::connect(&args[2]).await?;
            let (read, mut write) = stream.into_split();
            let mut read = tokio::io::BufReader::new(read);
            write_frame(&mut write, &json!({"type":"hello","version":1,"role":"camc"})).await?;
            read_frame(&mut read).await?;
            write_frame(&mut write, &json!({"type":"inspect"})).await?;
            let (status, _) = read_frame(&mut read).await?;
            println!("{}", status);
            return Ok(());
        }
        if args.len() != 3 || args[0] != "serve" || args[1] != "--config" {
            return Err(cam_protocol::error(
                "test fixture requires serve --config FILE",
            ));
        }
        cam_server::server::serve_test_node(cam_server::config::Config::load(
            std::path::Path::new(&args[2]),
        )?)
        .await
    }
    .await;
    if let Err(err) = outcome {
        eprintln!("test Node: {}", err);
        std::process::exit(2);
    }
}
