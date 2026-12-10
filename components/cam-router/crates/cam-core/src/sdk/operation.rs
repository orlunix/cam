use super::{flag, invalid, number, pretty, text, Context, Output};
use crate::{
    adapter, info,
    launch::{self, RunOptions},
    legacy_json,
    messages::Engine,
    record::AgentRecord,
    server_client,
    store::AgentStore,
    Result,
};
use serde_json::{json, Value};

pub fn options(operation: &str) -> Option<&'static [&'static str]> {
    Some(match operation {
        "agent.capture" => &["id", "lines", "format", "no_fast_path"],
        "agent.status" => &["agent_id", "hash"],
        "agent.send" => &["id", "text", "file", "stdin", "no_enter", "no_fast_path"],
        "agent.key" => &["id", "key"],
        "agent.stop" | "agent.kill" => &["id"],
        "agent.remove" => &["id", "archive", "kill"],
        "agent.reboot" => &[
            "id",
            "to",
            "tool_launcher",
            "tool_env",
            "tool_dir",
            "tool_args",
            "use_env_tool",
        ],
        "agent.run" => &[
            "prompt",
            "tool",
            "path",
            "name",
            "auto_exit",
            "auto_exit_enable",
            "tag",
            "resume_session",
            "use_env_tool",
            "tool_dir",
            "tool_env",
            "tool_args",
            "tool_launcher",
            "isolate_tool_home",
            "system_prompt",
            "system_file",
            "api",
            "no_default_api",
            "api_token",
        ],
        "message.send" => &[
            "to",
            "msg_cmd",
            "text",
            "timeout",
            "no_wait",
            "expect_reply",
        ],
        _ => return None,
    })
}
pub fn validate_options(message: &Value) -> Result<()> {
    let allowed =
        options(text(message, "operation")).ok_or_else(|| invalid("UNSUPPORTED_OPERATION"))?;
    let args = message["payload"]["args"]
        .as_object()
        .ok_or_else(|| invalid("missing structured operation args"))?;
    if args
        .keys()
        .any(|k| k != "json" && !allowed.contains(&k.as_str()))
    {
        return Err(invalid("unsupported operation options"));
    }
    Ok(())
}
pub fn run_display(record: &AgentRecord) -> String {
    let progress = if record
        .get("runtime")
        .map(|r| r["manual_launcher"] == "waiting")
        .unwrap_or(false)
    {
        "Waiting in pane 0; run camc launcher to start the tool."
    } else {
        "Preparing in tmux; attach to follow launch progress."
    };
    format!("  ID: {}  Tool: {}  Session: {}\n  Name: {}\n  Path: {}\n  {progress}\n  Attach: camc-rs attach {}\n",record.id().unwrap_or(""),record.task_field("tool").and_then(|value| value.as_str()).unwrap_or(""),record.text("tmux_session").unwrap_or(""),record.name(),record.text("context_path").unwrap_or(""),record.id().unwrap_or(""))
}
impl Context {
    fn run_options(&self, args: &Value) -> Result<RunOptions> {
        let path = text(args, "path");
        let path = if path.is_empty() {
            std::env::current_dir().map_err(|e| invalid(e.to_string()))?
        } else {
            crate::runtime::absolute(std::path::Path::new(path))?
        };
        Ok(RunOptions {
            tool: if text(args, "tool").is_empty() {
                "claude".into()
            } else {
                text(args, "tool").into()
            },
            path: path.into(),
            name: args["name"]
                .as_str()
                .filter(|s| !s.is_empty())
                .map(Into::into),
            prompt: text(args, "prompt").into(),
            resume_session: args["resume_session"].as_str().map(str::to_owned),
            system_prompt: args["system_prompt"].as_str().map(str::to_owned),
            system_file: args["system_file"].as_str().map(cam_json::UnixPath::from),
            tool_dir: args["tool_dir"].as_str().map(cam_json::UnixPath::from),
            tool_env: adapter::strings(args.get("tool_env"))
                .into_iter()
                .map(Into::into)
                .collect(),
            tool_args: adapter::strings(args.get("tool_args"))
                .into_iter()
                .map(Into::into)
                .collect(),
            tool_launcher: args["tool_launcher"]
                .as_str()
                .map(Into::into)
                .unwrap_or_else(|| launch::default_launcher(&self.env).into()),
            use_env_tool: flag(args, "use_env_tool"),
            isolate_tool_home: args
                .get("isolate_tool_home")
                .filter(|v| !v.is_null())
                .map(crate::record::json_truthy),
            tags: adapter::strings(args.get("tag"))
                .into_iter()
                .map(Into::into)
                .collect(),
            auto_exit: flag(args, "auto_exit"),
            auto_exit_enable: flag(args, "auto_exit_enable"),
            reboot: false,
            api: args["api"].as_str().map(str::to_owned),
            api_token: args["api_token"].as_str().map(str::to_owned),
            no_default_api: flag(args, "no_default_api"),
        })
    }
    pub async fn native_operation(&self, message: &Value) -> Result<Output> {
        validate_options(message)?;
        let operation = text(message, "operation");
        let id = text(&message["target"], "agent_id");
        let args = &message["payload"]["args"];
        let record = if operation == "agent.run" {
            if AgentStore::new(self.paths.agents())
                .list()?
                .iter()
                .any(|r| r.id() == Some(id))
            {
                return Err(invalid("agent ID already exists"));
            }
            None
        } else {
            Some(self.local_record(id)?)
        };
        for field in ["id", "agent_id", "to"] {
            if let Some(value) = args.get(field).filter(|v| !v.is_null()) {
                if value.as_str() != Some(id) {
                    return Err(invalid("payload target mismatch"));
                }
            }
        }
        match operation {
            "agent.run" => {
                let record = launch::begin_with_id(
                    &self.paths,
                    self.run_options(args)?,
                    &self.executable,
                    None,
                    Some(id),
                )
                .await?;
                Ok(Output::text(run_display(&record)))
            }
            "agent.reboot" => {
                if !text(args, "to").is_empty() {
                    return Ok(Output::error(
                        2,
                        "Use --tool-launcher for remote reboot; --to is not supported\n",
                    ));
                }
                let record = record.unwrap();
                let mut options = RunOptions::from_record(&record)?;
                if let Some(value) = args["tool_launcher"].as_str() {
                    options.tool_launcher = value.into();
                }
                if let Some(value) = args["tool_dir"].as_str() {
                    options.tool_dir = Some(value.into());
                }
                if let Some(value) = args["use_env_tool"].as_bool() {
                    options.use_env_tool = value;
                }
                if !args["tool_args"].is_null() {
                    options.tool_args = adapter::strings(args.get("tool_args"))
                        .into_iter()
                        .map(Into::into)
                        .collect();
                }
                let overrides = adapter::strings(args.get("tool_env"))
                    .into_iter()
                    .map(Into::into)
                    .collect();
                if let Err(e) = options.merge_tool_env(overrides) {
                    return Ok(Output::error(2, format!("{e}\n")));
                }
                if let Err(e) = options.validate_replay(&record) {
                    return Ok(Output::error(2, format!("{e}\n")));
                }
                let previous = launch::stop_for_reboot(&self.paths, id).await?;
                let record =
                    launch::begin(&self.paths, options, &self.executable, Some(&previous)).await?;
                Ok(Output::text(run_display(&record)))
            }
            "agent.stop" | "agent.kill" => {
                launch::terminate(&self.paths, id, operation == "agent.kill").await?;
                Ok(Output::text(format!(
                    "{} {id}\n",
                    if operation == "agent.kill" {
                        "Killed"
                    } else {
                        "Stopped"
                    }
                )))
            }
            "agent.remove" => {
                let result = launch::remove(&self.paths, id, flag(args, "archive")).await?;
                let mut out = String::new();
                if let Some(created) = result.archive {
                    out.push_str(&crate::archive::created_text(&created)?);
                }
                for warning in result.warnings {
                    out.push_str(&format!("[rm] {warning}\n"));
                }
                if let Some(path) = result.prompt_removed {
                    out.push_str(&format!(
                        "System prompt block removed from {}\n",
                        path.display()
                    ));
                }
                out.push_str(&format!("Removed agent {id}\n"));
                Ok(Output::text(out))
            }
            "agent.capture" => {
                let tmux = self.tmux(record.as_ref().unwrap())?;
                let format = args["format"].as_str().unwrap_or("plain");
                let content = tmux
                    .capture(number(args, "lines", 0), format == "ansi")
                    .await
                    .unwrap_or_default();
                Ok(Output::text(if flag(args, "json") {
                    pretty(
                        &json!({"content":content,"hash":format!("{:x}",md5::compute(content.as_bytes()))[..8],"format":format}),
                    )
                } else {
                    content
                }))
            }
            "agent.status" => {
                let record = record.unwrap();
                let records = AgentStore::new(self.paths.agents())
                    .list()?
                    .into_iter()
                    .filter(|r| r.id().unwrap_or("").starts_with(id))
                    .collect::<Vec<_>>();
                if !text(args, "hash").is_empty() {
                    let data = cam_json::unix_json!(records);
                    let hash = legacy_json::status_hash(&data);
                    return Ok(Output::text(format!(
                        "{}\n",
                        legacy_json::encode(&if text(args, "hash") == hash {
                            cam_json::unix_json!({"unchanged":true,"hash":hash})
                        } else {
                            cam_json::unix_json!({"agents":data,"hash":hash})
                        })
                    )));
                }
                if !flag(args, "json") {
                    return Ok(Output::text(super::presentation::status_detail(
                        &record,
                        &self.paths,
                        false,
                    )));
                }
                let fallback = self
                    .tmux(&record)
                    .map(|t| t.program)
                    .unwrap_or_else(|_| "/bin/tmux".into());
                let mut views = Vec::new();
                for record in records {
                    views.push(
                        info::Snapshot::read(record, &self.paths, &fallback)
                            .await
                            .json(),
                    );
                }
                Ok(Output::text(pretty(&if views.len() == 1 {
                    views.remove(0)
                } else {
                    cam_json::unix_json!(views)
                })))
            }
            "agent.send" => {
                if flag(args, "stdin") || !text(args, "file").is_empty() {
                    return Err(invalid("send file/stdin must be resolved on the sender"));
                }
                let text = args["text"]
                    .as_str()
                    .ok_or_else(|| invalid("one of --text/--file/--stdin is required"))?;
                self.tmux(record.as_ref().unwrap())?
                    .send(text, !flag(args, "no_enter"))
                    .await?;
                Ok(Output::text("Sent.\n"))
            }
            "agent.key" => {
                let key = text(args, "key");
                self.tmux(record.as_ref().unwrap())?.key(key).await?;
                Ok(Output::text(format!("Sent key: {key}\n")))
            }
            "message.send" => {
                let engine = Engine::new(&self.paths, &self.env);
                let target = engine.target(id)?;
                let thread = message["thread_id"]
                    .as_str()
                    .unwrap_or(text(message, "message_id"));
                let _lock = engine.ledger.thread_lock(thread).await?;
                server_client::save_context(&self.paths, message, "incoming")?;
                engine.inject_addressed(&target, message).await?;
                if !message["reply_to"].is_null() {
                    engine.ledger.append([
                        json!({"msg_id":thread,"status":"replied","reply":text(args,"text")}),
                    ])?;
                }
                Ok(Output::text(format!(
                    "MSG_ID={}\nSTATUS=sent\n",
                    text(message, "message_id")
                )))
            }
            _ => Err(invalid("UNSUPPORTED_OPERATION")),
        }
    }
}
