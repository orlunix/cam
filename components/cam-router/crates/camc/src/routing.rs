//! Parse once, resolve local IDs explicitly, otherwise submit one Server request.
use crate::{
    grammar,
    output::{self, Failure},
};
use cam_core::{
    info,
    messages::{ledger::Ledger, Engine},
    paths::CamPaths,
    runtime::Runtime,
    server_client::{self, Connection, Response},
    store::AgentStore,
};
use clap::ArgMatches;
use serde_json::{json, Value};

pub enum Decision {
    Pass,
    Local(String),
    Handled(Response),
}

pub(crate) fn local_unix_fields(command: &str) -> &'static [&'static str] {
    match command {
        "list" => &["tag"],
        "launcher" => &["agent"],
        "cron" => &[
            "cwd",
            "cmd_argv",
            "shell_cmd",
            "prompt_file",
            "name",
            "owner",
            "id_or_name",
        ],
        "update" => &["id", "name", "tag", "untag"],
        "add" => &["name", "tool"],
        "archive" => &["id", "ref", "output", "search", "tool"],
        "send" => &["id", "text", "file"],
        "stop" | "kill" | "rm" | "exit" | "capture" | "key" | "logs" | "attach" => &["id"],
        _ => &[],
    }
}

/// Normalize a byte-valued local alias to its existing ASCII ID. Local-only
/// dispatch keeps AgentStore precedence; configured Server routing additionally
/// requires locality and an unambiguous match.
pub(crate) fn local_raw_reference(
    values: &cam_json::UnixValue,
    paths: &CamPaths,
    strict: bool,
) -> Result<Option<String>, Failure> {
    let command = values["command"].as_str().unwrap_or("");
    if !matches!(
        command,
        "stop"
            | "kill"
            | "rm"
            | "exit"
            | "capture"
            | "send"
            | "key"
            | "logs"
            | "attach"
            | "update"
            | "reboot"
            | "migrate"
    ) {
        return Ok(None);
    }
    let reference = match values["id"].as_text().filter(|s| s.as_str().is_none()) {
        Some(reference) => reference,
        None => return Ok(None),
    };
    if values["node"]
        .as_str()
        .map(|s| !s.is_empty())
        .unwrap_or(false)
    {
        return Err(Failure::new(
            2,
            "Remote Node selectors require a Unicode agent reference",
        ));
    }
    let store = AgentStore::new(paths.agents());
    let record = if strict {
        server_client::local_agent_text(
            &store,
            reference,
            &info::hostname().map_err(|e| fail(e, None))?,
        )
        .map_err(|e| Failure::new(2, e.to_string()))?
    } else {
        store
            .get_text(reference)
            .map_err(|e| Failure::new(1, e.to_string()))?
    };
    record
        .map(|r| r.id().unwrap().to_owned())
        .map(Some)
        .ok_or_else(|| Failure::new(1, "Agent not found"))
}
fn fail(error: impl std::fmt::Display, message: Option<&Value>) -> Failure {
    let correlation = message
        .map(|m| {
            format!(
                " (message_id={}, target={}:{})",
                m["message_id"].as_str().unwrap_or(""),
                m["target"]["node_id"].as_str().unwrap_or(""),
                m["target"]["agent_id"].as_str().unwrap_or("")
            )
        })
        .unwrap_or_default();
    Failure::new(
        2,
        format!("camc: CAM Server: {error}{correlation}; no legacy retry was attempted"),
    )
}
pub async fn route(matches: &ArgMatches, paths: &CamPaths) -> Result<Decision, Failure> {
    let env = Runtime::inherited();
    let endpoint = server_client::endpoint(paths, &env);
    let mut values = cam_json::UnixValue::Object(grammar::namespace_unix(
        &grammar::contract().parser,
        matches,
    ));
    let command = values["command"].as_str().unwrap_or("").to_owned();
    // Preserve existing validation for handlers not yet using Unix values.
    // Launch/reboot select a local target before any Unicode-only wire encoding.
    if !["run", "reboot", "migrate"].contains(&command.as_str()) {
        grammar::namespace_except(
            &grammar::contract().parser,
            matches,
            local_unix_fields(&command),
        )
        .map_err(|e| Failure::new(2, e.to_string()))?;
    }

    if let Some(id) = local_raw_reference(&values, paths, !matches!(&endpoint, Ok(None)))? {
        return Ok(Decision::Local(id));
    }

    if matches!(&endpoint, Ok(None)) {
        if values["node"]
            .as_str()
            .map(|s| !s.is_empty())
            .unwrap_or(false)
        {
            return Err(Failure::new(
                2,
                "camc: --node requires a local CAM Server endpoint",
            ));
        }
        return Ok(Decision::Pass);
    }
    let operation = match command.as_str() {
        "msg" => "message.send",
        "send" => "agent.send",
        "capture" => "agent.capture",
        "run" => "agent.run",
        "stop" => "agent.stop",
        "rm" => "agent.remove",
        "kill" => "agent.kill",
        "reboot" => "agent.reboot",
        "key" => "agent.key",
        "status" => "agent.status",
        _ => {
            if command == "list" && values["fleet_all"].as_bool() == Some(true) {
                return Err(Failure::new(
                    2,
                    "camc: remote list is not supported by the CAM Server protocol",
                ));
            }
            return Ok(Decision::Pass);
        }
    };
    if command == "msg" && values["msg_cmd"] != "send" {
        return Ok(Decision::Pass);
    }
    let field = match command.as_str() {
        "msg" => "to",
        "status" => "agent_id",
        _ => "id",
    };
    let mut node = if command == "run" {
        values["node"]
            .as_str()
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
    } else {
        None
    };
    let mut agent = None;
    if command == "run" {
        if node.is_none() {
            return Ok(Decision::Pass);
        }
    } else {
        let reference = values[field]
            .as_str()
            .filter(|s| !s.is_empty())
            .unwrap_or("");
        if reference.is_empty() {
            return Ok(Decision::Pass);
        }
        if let Some((target, reference)) = reference.rsplit_once(':') {
            if target.is_empty() || reference.is_empty() {
                return Err(Failure::new(2, "camc: expected Node:agent"));
            }
            node = Some(target.into());
            agent = Some(reference.to_owned());
        } else {
            let local = server_client::local_agent(
                &AgentStore::new(paths.agents()),
                reference,
                &info::hostname().map_err(|e| fail(e, None))?,
            )
            .map_err(|e| Failure::new(2, format!("camc: {e}")))?;
            if let Some(local) = local {
                return Ok(Decision::Local(local.id().unwrap().into()));
            }
            agent = Some(reference.to_owned());
        }
    }
    // File paths are local inputs, even for a remote send. Resolve the input
    // before encoding the Unicode-only wire payload, retaining local OS bytes.
    if command == "send" {
        let args = matches.subcommand().unwrap().1;
        values["text"] =
            cam_json::UnixText::from_os(&crate::commands::terminal::send_text(args)?).into();
        values["file"] = cam_json::UnixValue::Null;
        values["stdin"] = false.into();
    }
    // Only an actual remote request is limited by wire-v1 Unicode fields.
    let mut values = values
        .into_unicode()
        .map_err(|e| Failure::new(2, e.to_string()))?;
    let no_wait = values["no_wait"].as_bool().unwrap_or(false);
    let message_ids = if command == "msg" && no_wait {
        Some(Ledger::new(paths).ids().map_err(|e| fail(e, None))?)
    } else { None };
    let original_to = values["to"].clone();
    let default = if command == "msg" && !no_wait {
        values["timeout"].as_f64().unwrap_or(600.0)
    } else {
        30.0
    };
    let timeout = env
        .get("CAM_SERVER_TIMEOUT")
        .map(|s| {
            s.to_str()
                .ok_or_else(|| fail("invalid CAM_SERVER_TIMEOUT", None))?
                .trim()
                .replace('_', "")
                .parse::<f64>()
                .map_err(|_| fail("invalid CAM_SERVER_TIMEOUT", None))
        })
        .transpose()?
        .unwrap_or(default);
    let endpoint = endpoint.map_err(|e| fail(e, None))?.unwrap();
    let mut connection = Connection::connect(&endpoint, timeout)
        .await
        .map_err(|e| fail(e, None))?;
    let mut target = connection
        .resolve(node.as_deref(), agent.as_deref())
        .await
        .map_err(|e| fail(e, None))?;
    if command == "run" {
        target["agent_id"] = json!(&server_client::new_id()[..8]);
    }
    let object = values.as_object_mut().unwrap();
    for key in ["command", "node", "verbose"] {
        object.remove(key);
    }
    if command == "run" {
        let explicit_path = matches.subcommand().unwrap().1.value_source("path")
            == Some(clap::parser::ValueSource::CommandLine);
        let path = values["path"]
            .as_str()
            .filter(|s| explicit_path || *s != "@cwd")
            .map(std::path::PathBuf::from)
            .unwrap_or_else(|| std::path::PathBuf::from("."));
        let path = cam_core::runtime::absolute(&path).map_err(|e| fail(e, None))?;
        values["path"] = json!(path
            .into_os_string()
            .into_string()
            .map_err(|_| Failure::new(2, "Remote workspace requires valid UTF-8"))?);
        if matches
            .subcommand()
            .unwrap()
            .1
            .value_source("tool_launcher")
            != Some(clap::parser::ValueSource::CommandLine)
        {
            values["tool_launcher"] = Value::Null;
        }
    } else {
        values[field] = target["agent_id"].clone();
    }
    let mut message =
        server_client::request(&connection.node_id, target, operation, values, timeout);
    if command == "msg" {
        if let Some(sender) = Engine::new(paths, &env).sender().await {
            message["source"]["agent_id"] = sender["sender_id"].clone();
        }
        message["payload"]["expect_response"] = json!(!no_wait);
        message["thread_id"] = message["message_id"].clone();
        server_client::save_context(paths, &message, "outgoing")
            .map_err(|e| fail(e, Some(&message)))?;
        Ledger::new(paths).append([json!({"msg_id":message["message_id"],"status":"sent","to":original_to,"expect_reply":true,"server_message":true,"text":message["payload"]["args"]["text"]})]).map_err(|e|fail(e,Some(&message)))?;
        server_client::record_turn(paths, &message)
            .await
            .map_err(|e| fail(e, Some(&message)))?;
    }
    let mut response = connection
        .submit(&message, command == "msg" && !no_wait)
        .await
        .map_err(|e| fail(e, Some(&message)))?;
    if command == "msg" && response.code == 0 && !no_wait {
        let _=Ledger::new(paths).append([json!({"msg_id":message["message_id"],"status":"replied","reply":response.stdout.trim_end_matches('\n')})]);
    }
    if response.code == 0 {
        if let Some(ids) = message_ids {
            response.stdout = ids.result(&response.stdout);
        }
    }
    Ok(Decision::Handled(response))
}
pub fn print(response: Response) -> Result<(), Failure> {
    output::write(&response.stdout)?;
    use std::io::Write;
    std::io::stderr()
        .write_all(response.stderr.as_bytes())
        .map_err(|e| Failure::new(1, e.to_string()))?;
    if response.code == 0 {
        Ok(())
    } else {
        Err(Failure::new(response.code as i32, ""))
    }
}
