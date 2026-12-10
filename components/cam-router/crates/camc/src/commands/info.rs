use crate::output::{fallback_tmux, pending, print_json, string, Failure};
use crate::{
    output::write,
    presentation::{self, Renderer},
};
use cam_core::record::AgentRecord;
use cam_core::{
    events::EventStore,
    info::{self, Snapshot},
    legacy_json,
    paths::CamPaths,
    store::AgentStore,
};
use cam_json::unix_json as json;
use chrono::Utc;
use clap::ArgMatches;
use serde_json::Value;

pub async fn list(args: &ArgMatches, paths: &CamPaths, json_output: bool) -> Result<(), Failure> {
    if args.get_flag("fleet_all") {
        return Err(pending("fleet routing"));
    }
    let hostname = info::hostname().map_err(|e| Failure::new(1, e.to_string()))?;
    let records = AgentStore::new(paths.agents())
        .list()
        .map_err(|e| Failure::new(1, e.to_string()))?;
    let status = string(args, "status");
    let tag = args
        .get_raw("tag")
        .and_then(|mut v| v.next())
        .map(cam_json::UnixText::from_os)
        .filter(|v| !v.is_empty());
    let mut records = records
        .into_iter()
        .filter(|a| info::same_host(a.text("hostname"), &hostname))
        .filter(|a| status.map(|v| a.text("status") == Some(v)).unwrap_or(true))
        .filter(|a| {
            tag.as_ref()
                .map(|t| {
                    a.task_field("tags")
                        .and_then(|v| v.as_array())
                        .map(|tags| tags.iter().any(|v| v.as_text() == Some(t)))
                        .unwrap_or(false)
                })
                .unwrap_or(true)
        })
        .collect::<Vec<_>>();
    if records.is_empty() {
        if json_output {
            print_json(&json!([]))?;
        } else {
            println!("No agents.");
        }
        return Ok(());
    }
    let mut snapshots = Vec::new();
    let fallback = fallback_tmux();
    for record in records.drain(..) {
        snapshots.push(Snapshot::read(record, paths, &fallback).await);
    }
    info::sort(&mut snapshots);
    let last = args
        .get_one::<i64>("last")
        .copied()
        .filter(|n| *n != 0)
        .unwrap_or(50);
    let length = if last < 0 {
        snapshots.len().saturating_sub(last.unsigned_abs() as usize)
    } else {
        last as usize
    };
    snapshots.truncate(length);
    if json_output {
        print_json(&json!(snapshots
            .iter()
            .map(Snapshot::json)
            .collect::<Vec<_>>()))?;
    } else {
        crate::output::write_os(
            &list_table(&snapshots)
                .to_os_string()
                .map_err(|e| Failure::new(1, e.to_string()))?,
        )?;
    }
    Ok(())
}

pub async fn status(
    args: &ArgMatches,
    paths: &CamPaths,
    json_output: bool,
    reference: Option<&str>,
) -> Result<(), Failure> {
    let filter = reference
        .or_else(|| string(args, "agent_id"))
        .filter(|v| !v.is_empty());
    let mut records = AgentStore::new(paths.agents())
        .list()
        .map_err(|e| Failure::new(1, e.to_string()))?;
    if let Some(filter) = filter {
        records.retain(|r| r.id().unwrap_or("").starts_with(filter));
    }
    if let Some(hash) = string(args, "hash").filter(|v| !v.is_empty()) {
        let agents = json!(records);
        let current_hash = legacy_json::status_hash(&agents);
        let result = if hash == current_hash {
            json!({"unchanged":true,"hash":current_hash})
        } else {
            json!({"agents":agents,"hash":current_hash})
        };
        println!("{}", legacy_json::encode(&result));
        return Ok(());
    }
    if records.is_empty() {
        if let Some(filter) = filter {
            return Err(Failure::new(
                1,
                format!("Error: agent '{filter}' not found"),
            ));
        }
        eprintln!("No agents.");
        return Ok(());
    }
    if !json_output {
        if filter.is_some() && records.len() == 1 {
            return crate::output::write_os(
                &cam_core::sdk::presentation::status_detail_text(&records[0], paths, true)
                    .to_os_string()
                    .map_err(|e| Failure::new(1, e.to_string()))?,
            );
        }
        let agents = json!(records);
        println!(
            "{}",
            legacy_json::encode(&json!({"hash":legacy_json::status_hash(&agents),"agents":agents}))
        );
        return Ok(());
    }
    let fallback = fallback_tmux();
    let mut snapshots = Vec::new();
    for record in records {
        snapshots.push(Snapshot::read(record, paths, &fallback).await.json());
    }
    if filter.is_some() && snapshots.len() == 1 {
        print_json(&snapshots[0])?;
    } else {
        print_json(&json!(snapshots))?;
    }
    Ok(())
}

pub async fn history(
    args: &ArgMatches,
    paths: &CamPaths,
    json_output: bool,
) -> Result<(), Failure> {
    let limit = args
        .get_one::<i64>("limit")
        .copied()
        .filter(|n| *n != 0)
        .unwrap_or(100);
    let events = EventStore::new(paths.events())
        .read(string(args, "id"), string(args, "since"), limit)
        .map_err(|e| Failure::new(1, e.to_string()))?;
    if json_output {
        print_json(&json!(events))?;
    } else if events.is_empty() {
        let suffix = string(args, "id")
            .filter(|v| !v.is_empty())
            .map(|id| format!(" for {id}"))
            .unwrap_or_default();
        println!("No events{suffix}.");
    } else {
        write(&history_table(&events))?;
    }
    Ok(())
}

fn task_text(record: &AgentRecord, key: &str, default: &str) -> cam_json::UnixText {
    record
        .task_field(key)
        .map(|v| {
            if v.is_null() {
                cam_json::UnixText::default()
            } else {
                v.as_text().cloned().unwrap_or_else(|| v.to_string().into())
            }
        })
        .unwrap_or_else(|| default.into())
}

fn list_table(snapshots: &[Snapshot]) -> cam_json::UnixText {
    let renderer = Renderer::stdout();
    let now = Utc::now();
    let tagged = snapshots.iter().any(|s| {
        s.record
            .task_field("tags")
            .and_then(|v| v.as_array())
            .map(|tags| !tags.is_empty())
            .unwrap_or(false)
    });
    let mut rows = Vec::new();
    for snapshot in snapshots {
        let record = &snapshot.record;
        let mut row: Vec<cam_json::UnixText> = vec![
            record
                .id()
                .unwrap_or("?")
                .chars()
                .take(8)
                .collect::<String>()
                .into(),
            task_text(record, "name", ""),
        ];
        if tagged {
            row.push(
                record
                    .task_field("tags")
                    .and_then(|v| v.as_array())
                    .map(|tags| {
                        let mut text = cam_json::UnixText::default();
                        for (index, tag) in tags.iter().filter_map(|v| v.as_text()).enumerate() {
                            if index > 0 {
                                text.push_str(",");
                            }
                            text.push_text(tag);
                        }
                        text
                    })
                    .unwrap_or_default(),
            );
        }
        let state = if record.text("phase") == Some("initializing") {
            "running/initializing"
        } else {
            record.text("state").unwrap_or("-")
        };
        row.extend([
            task_text(record, "tool", "?"),
            renderer.status(record.text("status").unwrap_or("?")).into(),
            renderer.state(state).into(),
            cam_json::UnixText::from_codepoints(
                task_text(record, "prompt", "").codepoints().take(24),
            )
            .unwrap(),
            renderer
                .paint(
                    &presentation::time_ago(snapshot.updated_at.as_deref(), now),
                    "dim",
                )
                .into(),
        ]);
        rows.push(row);
    }
    if tagged {
        renderer.table_text(
            "Agents",
            &[
                "ID", "NAME", "TAG", "TOOL", "STATUS", "STATE", "PROMPT", "UPDATED",
            ],
            &rows,
            &[8, 32, 20, 10, 12, 20, 24, 12],
            &[1],
        )
    } else {
        renderer.table_text(
            "Agents",
            &["ID", "NAME", "TOOL", "STATUS", "STATE", "PROMPT", "UPDATED"],
            &rows,
            &[8, 32, 10, 12, 20, 24, 12],
            &[1],
        )
    }
}

fn history_table(events: &[Value]) -> String {
    let renderer = Renderer::stdout();
    let text = |value: Option<&Value>, default: &str| {
        value.and_then(Value::as_str).unwrap_or(default).to_owned()
    };
    let rows = events
        .iter()
        .map(|event| {
            let kind = event.get("type").and_then(Value::as_str).unwrap_or("?");
            let detail = &event["detail"];
            let message = match kind {
                "state_change" => format!(
                    "{} -> {}",
                    text(detail.get("from"), "?"),
                    text(detail.get("to"), "?")
                ),
                "auto_confirm" => match detail
                    .get("response")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty())
                {
                    Some(v) => format!("response={v:?}"),
                    None => "(enter)".into(),
                },
                "tool_exit" => format!(
                    "{}: {}",
                    text(detail.get("state"), "dead"),
                    text(detail.get("reason"), "?")
                ),
                _ => {
                    if detail.is_null() || detail.as_object().map(|v| v.is_empty()).unwrap_or(false)
                    {
                        String::new()
                    } else {
                        legacy_json::encode(detail)
                    }
                }
            };
            let style = match kind {
                "state_change" => "cyan",
                "auto_confirm" => "yellow",
                "tool_exit" => "green",
                "monitor_start" => "blue",
                _ => "",
            };
            vec![
                text(event.get("agent_id"), "?").chars().take(8).collect(),
                text(event.get("ts"), "")
                    .chars()
                    .take(19)
                    .collect::<String>()
                    .replace('T', " "),
                renderer.paint(kind, style),
                message,
            ]
        })
        .collect::<Vec<_>>();
    renderer.table(
        "Events",
        &["AGENT", "TIME", "EVENT", "DETAIL"],
        &rows,
        &[8, 19, 20, 40],
        &[],
    )
}
