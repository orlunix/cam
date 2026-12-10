use crate::{
    paths::CamPaths,
    presentation::{self, Renderer},
    record::AgentRecord,
};
use cam_json::{UnixText, UnixValue};
use chrono::Utc;

fn field_text(value: Option<&UnixValue>, default: &str, unix: bool) -> UnixText {
    value
        .and_then(|value| {
            if unix {
                value.as_text().cloned()
            } else {
                value.as_str().map(UnixText::from)
            }
        })
        .unwrap_or_else(|| default.into())
}

fn task_text(record: &AgentRecord, key: &str, default: &str, unix: bool) -> UnixText {
    record
        .task_field(key)
        .map(|v| {
            if v.is_null() {
                UnixText::default()
            } else {
                if unix {
                    v.as_text().cloned().unwrap_or_else(|| v.to_string().into())
                } else {
                    v.as_str()
                        .map(UnixText::from)
                        .unwrap_or_else(|| v.to_string().into())
                }
            }
        })
        .unwrap_or_else(|| default.into())
}

pub fn status_detail(record: &AgentRecord, paths: &CamPaths, color: bool) -> String {
    // Existing Unicode-only Server output keeps its prior representation.
    status_detail_impl(record, paths, color, false)
        .as_str()
        .expect("Unicode rendering produces Unicode output")
        .to_owned()
}

pub fn status_detail_text(record: &AgentRecord, paths: &CamPaths, color: bool) -> UnixText {
    status_detail_impl(record, paths, color, true)
}

fn status_detail_impl(record: &AgentRecord, paths: &CamPaths, color: bool, unix: bool) -> UnixText {
    let renderer = if color {
        Renderer::stdout()
    } else {
        Renderer::plain()
    };
    let mut pairs = vec![
        ("ID".into(), record.id().unwrap_or("?").into()),
        ("Name".into(), task_text(record, "name", "", unix)),
        ("Tool".into(), task_text(record, "tool", "?", unix)),
        ("Status".into(), field_text(record.get("status"), "?", unix)),
        ("State".into(), field_text(record.get("state"), "-", unix)),
        ("Phase".into(), field_text(record.get("phase"), "-", unix)),
        (
            "Path".into(),
            field_text(record.session_field("context_path"), "?", unix),
        ),
        (
            "Session".into(),
            field_text(record.session_field("tmux_session"), "?", unix),
        ),
    ];
    let session_id = field_text(record.get("session_id"), "", unix);
    if !session_id.is_empty() {
        pairs.push(("Session ID".into(), session_id.clone()));
        let path = field_text(record.session_field("context_path"), "", unix);
        if !path.is_empty() {
            let slug = UnixText::from_codepoints(
                path.codepoints()
                    .map(|point| if point == 47 { 45 } else { point })
                    .skip_while(|point| *point == 45),
            )
            .unwrap();
            let mut filename = session_id;
            filename.push_str(".jsonl");
            // A local file lookup uses the same filesystem bytes as its display.
            if let (Ok(slug), Ok(filename)) = (slug.to_os_string(), filename.to_os_string()) {
                let file = paths
                    .home
                    .join(".claude/projects")
                    .join(slug)
                    .join(filename);
                let suffix = match file.metadata() {
                    Ok(metadata) => {
                        let age = metadata.modified().ok().map(|time| {
                            chrono::DateTime::<Utc>::from(time)
                                .format("%Y-%m-%dT%H:%M:%SZ")
                                .to_string()
                        });
                        format!(
                            " ({}, {})",
                            presentation::file_size(metadata.len()),
                            presentation::time_ago(age.as_deref(), Utc::now())
                        )
                    }
                    Err(_) => " (not found)".into(),
                };
                let mut info = if unix {
                    UnixText::from_os(file.as_os_str())
                } else {
                    file.display().to_string().into()
                };
                info.push_str(&suffix);
                pairs.push(("Session File".into(), info));
            }
        }
    }
    pairs.push((
        "Started".into(),
        field_text(record.get("started_at"), "-", unix),
    ));
    for (key, label) in [("completed_at", "Completed"), ("exit_reason", "Exit")] {
        if record
            .get(key)
            .map(|v| {
                if unix {
                    v.as_text().is_some()
                } else {
                    v.as_str().is_some()
                }
            })
            .unwrap_or(false)
        {
            pairs.push((label.into(), field_text(record.get(key), "", unix)));
        }
    }
    let prompt = task_text(record, "prompt", "", unix);
    let prompt = if prompt.is_empty() {
        "(interactive)".into()
    } else if prompt.char_count() > 80 {
        let mut prompt = UnixText::from_codepoints(prompt.codepoints().take(80)).unwrap();
        prompt.push_str("...");
        prompt
    } else {
        prompt
    };
    pairs.push(("Prompt".into(), prompt));
    let system = UnixText::from_codepoints(
        task_text(record, "system_prompt", "", unix)
            .codepoints()
            .map(|point| if point == 10 { 32 } else { point }),
    )
    .unwrap();
    if !system.is_empty() {
        pairs.push((
            "System".into(),
            if system.char_count() > 200 {
                let mut system = UnixText::from_codepoints(system.codepoints().take(200)).unwrap();
                system.push_str("...");
                system
            } else {
                system
            },
        ));
    }
    if record
        .task_field("auto_exit")
        .and_then(|value| value.as_bool())
        == Some(true)
    {
        pairs.push(("Auto-exit".into(), "ON".into()));
    }
    renderer.detail_text(&format!("Agent: {}", record.id().unwrap_or("?")), &pairs)
}
