use cam_core::paths::CamPaths;
use camc::grammar;

fn main() {
    let mut argv = grammar::normalize_argv(std::env::args_os().collect::<Vec<_>>());
    if let Some(code) = cam_core::entrypoint::run(&argv) {
        std::process::exit(code);
    }
    let local_only = argv.get(1).and_then(|s| s.to_str()) == Some("_tunnel_exec");
    if local_only {
        argv.remove(1);
        argv = camc::legacy_remote::local_ferry_argv(argv);
    }
    if argv.len() == 3 && argv[1] == "_tunnel_keep" {
        let result = (|| {
            let paths = CamPaths::from_env()?;
            let daemon = cam_core::legacy_remote::daemon::Daemon::from_process(&paths)?;
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .expect("tunnel keeper runtime");
            let name = argv[2]
                .to_str()
                .ok_or_else(|| cam_core::Error::InvalidInput("Invalid tunnel name".into()))?;
            runtime.block_on(daemon.keep(name))
        })();
        if let Err(error) = result {
            eprintln!("camc: {error}");
            std::process::exit(1);
        }
        return;
    }
    if argv.last().and_then(|s| s.to_str()) == Some("version")
        && argv.len() > 1
        && argv[1..argv.len() - 1]
            .iter()
            .all(|v| ["--json", "--verbose", "-v"].contains(&v.to_str().unwrap_or("")))
    {
        print_version();
        return;
    }
    // Legacy ferry preserves raw argv (including remote-only options). Version
    // stays above this boundary and retains its zero-runtime fast path.
    if !local_only && camc::legacy_remote::eligible(&argv[1..]) {
        let paths = CamPaths::from_env().unwrap_or_else(|error| {
            eprintln!("{error}");
            std::process::exit(1)
        });
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("remote route runtime");
        match runtime.block_on(camc::legacy_remote::preparse(&argv[1..], &paths)) {
            Ok(true) => return,
            Ok(false) => (),
            Err(error) => {
                if !error.message.is_empty() {
                    eprintln!("{}", error.message);
                }
                std::process::exit(error.code);
            }
        }
    }
    let matches = grammar::parse(&argv).unwrap_or_else(|error| error.exit());
    match matches.subcommand() {
        Some(("version", _)) => print_version(),
        None => {
            let _ = grammar::parser().print_help();
            println!();
        }
        Some(_) => {
            let paths = match CamPaths::from_env() {
                Ok(paths) => paths,
                Err(error) => {
                    eprintln!("{error}");
                    std::process::exit(1);
                }
            };
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .expect("could not initialize CLI runtime");
            let result = if local_only {
                runtime.block_on(camc::dispatch::dispatch_local(&matches, &paths))
            } else {
                runtime.block_on(camc::dispatch::dispatch(&matches, &paths))
            };
            if let Err(error) = result {
                if !error.message.is_empty() {
                    eprintln!("{}", error.message);
                }
                std::process::exit(error.code);
            }
        }
    }
}

fn print_version() {
    if let Err(error) = camc::version() {
        eprintln!("{}", error.message);
        std::process::exit(error.code);
    }
}
