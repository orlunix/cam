use crate::{
    legacy_remote::fail,
    output::{self, string, Failure},
};
use cam_core::{
    legacy_remote::{daemon::Daemon, Context},
    paths::CamPaths,
    runtime::Runtime,
};
use clap::ArgMatches;
use serde_json::json;

pub async fn dispatch(args: &ArgMatches, paths: &CamPaths) -> Result<(), Failure> {
    let context = Context::new(paths, &Runtime::inherited());
    let (sub, args) = args.subcommand().ok_or_else(|| {
        Failure::new(
            1,
            "Usage: camc tunnel {up|down|status|agents|inbox|flush|serve}",
        )
    })?;
    if sub == "serve" {
        let daemon = Daemon::from_process(paths).map_err(fail)?;
        let port = args
            .get_one::<i64>("port")
            .map(|p| u16::try_from(*p).map_err(|_| Failure::new(1, "invalid tunnel port")))
            .transpose()?;
        if args.get_flag("ensure") {
            let port = daemon.ensure_service(port).await.map_err(fail)?;
            output::write(&format!("ok {port}\n"))?;
        } else {
            daemon.serve(port).await.map_err(fail)?;
        }
        return Ok(());
    }
    let machines = context.machines().map_err(fail)?;
    let machines = if matches!(sub, "agents" | "inbox" | "flush") {
        if let Some(name) = string(args, "name") {
            vec![machines
                .iter()
                .find(|m| m["name"] == name)
                .cloned()
                .ok_or_else(|| Failure::new(1, format!("Error: no ssh machine '{name}'")))?]
        } else {
            machines
        }
    } else {
        machines
    };
    match sub {
        "up" | "down" => {
            let selected = if args.get_flag("all") {
                machines
            } else {
                output::strings(args, "names")?
                    .iter()
                    .map(|name| {
                        machines
                            .iter()
                            .find(|m| m["name"] == *name)
                            .cloned()
                            .ok_or_else(|| {
                                Failure::new(1, format!("Error: no ssh machine '{name}'"))
                            })
                    })
                    .collect::<Result<Vec<_>, _>>()?
            };
            if selected.is_empty() {
                return Err(Failure::new(1,"No machines selected (give names or --all; configure with '~/.cam/machines.json')"));
            }
            let daemon = Daemon::from_process(paths).map_err(fail)?;
            let mut errors = 0;
            for machine in selected {
                let name = machine["name"].as_str().unwrap_or("");
                let result = if sub == "up" {
                    daemon.up(name).await
                } else {
                    daemon.down(name).await
                };
                match result {
                    Ok(true) => output::write(&format!(
                        "✓ tunnel keeper {}: {name}\n",
                        if sub == "up" { "started" } else { "stopped" }
                    ))?,
                    Ok(false) => output::write(&format!(
                        "⚠ {}: {name}\n",
                        if sub == "up" {
                            "tunnel keeper already running"
                        } else {
                            "no tunnel keeper running"
                        }
                    ))?,
                    Err(error) => {
                        errors += 1;
                        eprintln!("✗ tunnel keeper {sub} failed: {name} — {error}");
                    }
                }
            }
            if errors > 0 {
                return Err(Failure::new(1, ""));
            }
        }
        "status" => {
            let rows = context.tunnel_status().map_err(fail)?;
            if args.get_flag("json") {
                output::print_json(&json!(rows))?;
            } else if rows.is_empty() {
                output::write("No SSH machines configured.\n")?;
            } else {
                output::write(
                    "NAME  STATE  KEEPER  LOCAL_PORT  QUEUED  INBOX  RECONNECTS  LAST_ERROR\n",
                )?;
                for row in rows {
                    output::write(&format!(
                        "{}  {}  {}  {}  {}  {}  {}  {}\n",
                        row["name"].as_str().unwrap_or(""),
                        row["state"].as_str().unwrap_or("down"),
                        row["keeper"].as_str().unwrap_or("stopped"),
                        row["local_port"]
                            .as_u64()
                            .map(|n| n.to_string())
                            .unwrap_or_else(|| "-".into()),
                        row["queued"],
                        row["inbox"],
                        row["reconnects"],
                        row["last_error"].as_str().unwrap_or("-")
                    ))?;
                }
            }
        }
        "flush" => {
            let (sent, left) = context.tunnel_flush(&machines[0]).await.map_err(fail)?;
            output::write(&format!("flushed {sent} request(s), {left} remaining\n"))?;
            if left > 0 {
                return Err(Failure::new(2, ""));
            }
        }
        "agents" => {
            if machines.is_empty() {
                output::write("No SSH machines configured.\n")?;
                return Ok(());
            }
            let mut failures = 0;
            for (i, machine) in machines.iter().enumerate() {
                let (ok, text) = context.tunnel_agents(machine).await.map_err(fail)?;
                if args.get_flag("json") {
                    output::write(&format!(
                        "{}\n",
                        json!({"machine":machine["name"],"ok":ok,"text":text})
                    ))?;
                } else {
                    if machines.len() > 1 {
                        output::write(&format!(
                            "{}== {} ==\n",
                            if i > 0 { "\n" } else { "" },
                            machine["name"].as_str().unwrap_or("")
                        ))?;
                    }
                    output::write(&format!(
                        "{}\n",
                        if ok { text } else { format!("({text})") }
                    ))?;
                }
                if !ok {
                    failures += 1;
                }
            }
            if failures == machines.len() {
                return Err(Failure::new(1, ""));
            }
        }
        "inbox" => {
            let mut any = false;
            for machine in machines {
                let name = machine["name"].as_str().unwrap_or("");
                for (path, response) in context.tunnel_inbox(name).map_err(fail)? {
                    any = true;
                    if args.get_flag("json") {
                        output::write(&format!("{response}\n"))?;
                    } else {
                        let argv = response["argv"]
                            .as_array()
                            .into_iter()
                            .flatten()
                            .map(cam_core::legacy_remote::text)
                            .collect::<Vec<_>>()
                            .join(" ");
                        let ok = response["ok"] == true;
                        output::write(&format!(
                            "[{name}] {}  {argv}\n",
                            if ok { "ok" } else { "error" }
                        ))?;
                        if let Some(text) = response[if ok { "text" } else { "error" }]
                            .as_str()
                            .filter(|s| !s.is_empty())
                        {
                            output::write(&format!("{text}\n"))?;
                        }
                    }
                    std::fs::remove_file(&path).map_err(fail)?;
                }
            }
            if !any && !args.get_flag("json") {
                output::write("No queued replies.\n")?;
            }
        }
        _ => return Err(Failure::new(1, "unknown tunnel operation")),
    }
    Ok(())
}
