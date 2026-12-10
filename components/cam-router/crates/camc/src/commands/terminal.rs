use crate::output::{fallback_tmux, pending, print_json, string, Failure};
use cam_core::{info, record::AgentRecord};
use cam_core::{paths::CamPaths, store::AgentStore, terminal::Tmux};
use clap::ArgMatches;
use serde_json::json;
use std::ffi::OsString;
use std::io::{self, Read, Write};
use std::os::unix::ffi::OsStringExt;
use std::os::unix::process::CommandExt;
use std::time::Duration;

pub async fn capture(
    args: &ArgMatches,
    paths: &CamPaths,
    json_output: bool,
    reference: Option<&str>,
) -> Result<(), Failure> {
    let tmux = terminal(args, paths, reference)?;
    let format = string(args, "format").unwrap_or("plain");
    let lines = args.get_one::<i64>("lines").copied().unwrap_or(0);
    // Legacy capture treats an unavailable terminal as an empty capture.
    let output = tmux
        .capture(lines, format == "ansi")
        .await
        .unwrap_or_default();
    if json_output {
        print_json(
            &json!({"content":output,"hash":format!("{:x}",md5::compute(output.as_bytes()))[..8],"format":format}),
        )?;
    } else {
        io::stdout()
            .write_all(output.as_bytes())
            .map_err(|e| Failure::new(1, e.to_string()))?;
    }
    Ok(())
}

pub async fn send(
    args: &ArgMatches,
    paths: &CamPaths,
    _json_output: bool,
    reference: Option<&str>,
) -> Result<(), Failure> {
    let text = send_text(args)?;
    let tmux = terminal(args, paths, reference)?;
    tmux.send_os(&text, !args.get_flag("no_enter"))
        .await
        .map_err(|_| Failure::new(1, "Failed to send input"))?;
    println!("Sent.");
    Ok(())
}

pub async fn key(
    args: &ArgMatches,
    paths: &CamPaths,
    _json_output: bool,
    reference: Option<&str>,
) -> Result<(), Failure> {
    let tmux = terminal(args, paths, reference)?;
    let key = string(args, "key").unwrap_or("");
    tmux.key(key)
        .await
        .map_err(|e| Failure::new(1, format!("Failed to send key: {e}")))?;
    println!("Sent key: {key}");
    Ok(())
}

pub async fn logs(
    args: &ArgMatches,
    paths: &CamPaths,
    _json_output: bool,
    reference: Option<&str>,
) -> Result<(), Failure> {
    let reference = reference.or_else(|| string(args, "id")).unwrap_or("");
    let record = AgentStore::new(paths.agents())
        .get(reference)
        .map_err(|e| Failure::new(1, e.to_string()))?
        .ok_or_else(|| Failure::new(1, format!("Error: agent '{reference}' not found")))?;
    let tmux = agent_terminal(&record, paths)?;
    let tail = args
        .get_one::<i64>("tail")
        .copied()
        .filter(|n| *n != 0)
        .unwrap_or(50);
    if !args.get_flag("follow") {
        let output = tmux.capture(tail, false).await.unwrap_or_default();
        if !output.is_empty() {
            println!("{output}");
        } else if tmux.exists().await {
            println!("(no output)");
        } else {
            println!("(session not found)");
        }
        return Ok(());
    }
    // Finish each bounded query before handling SIGINT so cancelling follow
    // cannot abandon a child process while it still owns terminal I/O.
    let mut interrupt = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt())
        .map_err(|e| Failure::new(1, e.to_string()))?;
    let mut previous = String::new();
    loop {
        let output = tmux.capture(tail.max(200), false).await.unwrap_or_default();
        if output != previous {
            crate::output::write(&format!("\x1b[H\x1b[2J{output}\n"))?;
            previous = output;
        }
        if !tmux.exists().await {
            println!("\n--- session ended ---");
            return Ok(());
        }
        tokio::select! {
            _=interrupt.recv()=>return Ok(()),
            _=tokio::time::sleep(Duration::from_secs(1))=>(),
        }
    }
}

pub async fn attach(
    args: &ArgMatches,
    paths: &CamPaths,
    _json_output: bool,
    reference: Option<&str>,
) -> Result<(), Failure> {
    let store = AgentStore::new(paths.agents());
    let record = if let Some(reference) = reference.or_else(|| string(args, "id")) {
        store
            .get(reference)
            .map_err(|e| Failure::new(1, e.to_string()))?
            .ok_or_else(|| Failure::new(1, format!("Error: agent '{reference}' not found")))?
    } else {
        let mut records = store.list().map_err(|e| Failure::new(1, e.to_string()))?;
        records.retain(|r| r.text("status") == Some("alive"));
        records.sort_by(|a, b| {
            b.text("started_at")
                .unwrap_or("")
                .cmp(a.text("started_at").unwrap_or(""))
        });
        let record = records
            .into_iter()
            .next()
            .ok_or_else(|| Failure::new(1, "Error: no running agents"))?;
        println!(
            "Attaching to most recent: {} ({})",
            if record.name().is_empty() {
                record.id().unwrap_or("")
            } else {
                record.name()
            },
            record.id().unwrap_or("")
        );
        record
    };
    let tmux = agent_terminal(&record, paths)?;
    if !tmux.exists().await {
        let reason = if tmux.socket.is_some() {
            "stale tmux socket (server not running)".to_owned()
        } else {
            format!("tmux session '{}' not found", tmux.session)
        };
        let id = record.id().unwrap_or("");
        return Err(Failure::new(1,format!("Error: agent '{id}' — {reason}.\n  Run 'camc heal' to clean up, or 'camc rm {id}' to remove the record.")));
    }
    io::stdout()
        .flush()
        .map_err(|e| Failure::new(1, e.to_string()))?;
    let error = tmux.attach_command().exec();
    Err(Failure::new(1, error.to_string()))
}

fn agent_terminal(record: &AgentRecord, paths: &CamPaths) -> Result<Tmux, Failure> {
    if !info::same_host(
        record.text("hostname"),
        &info::hostname().map_err(|e| Failure::new(1, e.to_string()))?,
    ) {
        return Err(pending("remote terminal routing"));
    }
    let session = record
        .session_field("tmux_session")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    if session.is_empty() {
        return Err(Failure::new(1, "Agent has no tmux session"));
    }
    Tmux::for_record(Some(record), paths, session, fallback_tmux())
        .map_err(|e| Failure::new(1, e.to_string()))
}

fn terminal(args: &ArgMatches, paths: &CamPaths, reference: Option<&str>) -> Result<Tmux, Failure> {
    let reference = reference.or_else(|| string(args, "id")).unwrap_or("");
    // Server/tunnel resolution precedes local dispatch. A leftover explicit
    // remote target must never become a local tmux window specifier.
    let store = AgentStore::new(paths.agents());
    let record = store
        .get(reference)
        .map_err(|e| Failure::new(1, e.to_string()))?;
    if let Some(record) = &record {
        return agent_terminal(record, paths);
    }
    if reference.contains(':') {
        return Err(pending("remote terminal routing"));
    }
    let session = match &record {
        Some(record) => record
            .session_field("tmux_session")
            .and_then(|v| v.as_str())
            .unwrap_or(""),
        None => reference,
    };
    if session.is_empty() {
        return Err(Failure::new(1, "Agent has no tmux session"));
    }
    Tmux::for_record(record.as_ref(), paths, session, fallback_tmux())
        .map_err(|e| Failure::new(1, e.to_string()))
}

pub(crate) fn send_text(args: &ArgMatches) -> Result<OsString, Failure> {
    let raw = |key| args.get_raw(key).and_then(|mut values| values.next());
    let text = raw("text");
    let file = raw("file").filter(|path| !path.is_empty());
    let stdin = args.get_flag("stdin");
    if usize::from(text.is_some()) + usize::from(file.is_some()) + usize::from(stdin) != 1 {
        return Err(Failure::new(
            2,
            "Provide exactly one of --text, --file, or --stdin",
        ));
    }
    if let Some(file) = file {
        return std::fs::read_to_string(file)
            .map(universal_newlines)
            .map(OsString::from)
            .map_err(|e| Failure::new(1, format!("Unable to read --file: {e}")));
    }
    if stdin {
        let mut text = Vec::new();
        io::stdin()
            .read_to_end(&mut text)
            .map_err(|e| Failure::new(1, e.to_string()))?;
        // Python stdin uses surrogateescape and retains CR/CRLF; --file is
        // strict UTF-8 with universal newlines. Keep the sources distinct.
        return Ok(OsString::from_vec(text));
    }
    Ok(text.unwrap_or_default().into())
}

fn universal_newlines(text: String) -> String {
    text.replace("\r\n", "\n").replace('\r', "\n")
}
