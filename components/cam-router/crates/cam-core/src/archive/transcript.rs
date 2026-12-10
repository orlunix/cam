//! Claude JSONL interpretation shared by archive creation and conversation
//! rendering. Raw input-key order is retained without changing wire JSON maps.
use crate::{legacy_json, record::unix_truthy as json_truthy};
use cam_json::{unix_json as json, UnixText, UnixValue as Value};
use serde_json::value::RawValue;
use std::collections::BTreeMap;

pub fn truncate(text: &str, limit: usize) -> String {
    text.chars().take(limit).collect()
}
fn space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}
fn space_point(point: u32) -> bool {
    char::from_u32(point).map(space).unwrap_or(false)
}
pub fn truncate_text(text: &UnixText, limit: usize) -> UnixText {
    UnixText::from_codepoints(text.codepoints().take(limit)).unwrap()
}
pub fn trim_text(text: &UnixText) -> UnixText {
    let points = text.codepoints().collect::<Vec<_>>();
    let first = points
        .iter()
        .position(|point| !space_point(*point))
        .unwrap_or(points.len());
    let last = points
        .iter()
        .rposition(|point| !space_point(*point))
        .map(|n| n + 1)
        .unwrap_or(first);
    UnixText::from_codepoints(points[first..last].iter().copied()).unwrap()
}
fn trim_end_text(text: &UnixText) -> UnixText {
    let points = text.codepoints().collect::<Vec<_>>();
    let last = points
        .iter()
        .rposition(|point| !space_point(*point))
        .map(|n| n + 1)
        .unwrap_or(0);
    UnixText::from_codepoints(points[..last].iter().copied()).unwrap()
}
fn first_line_text(text: &UnixText) -> UnixText {
    UnixText::from_codepoints(text.codepoints().take_while(|point| {
        !matches!(*point, 10 | 13 | 11 | 12 | 28 | 29 | 30 | 133 | 8232 | 8233)
    }))
    .unwrap()
}
pub fn text_lines(text: &UnixText) -> Vec<UnixText> {
    let points = text.codepoints().collect::<Vec<_>>();
    let mut lines = Vec::new();
    let mut start = 0;
    let mut index = 0;
    while index < points.len() {
        if matches!(
            points[index],
            10 | 13 | 11 | 12 | 28 | 29 | 30 | 133 | 8232 | 8233
        ) {
            lines.push(UnixText::from_codepoints(points[start..index].iter().copied()).unwrap());
            if points[index] == 13 && points.get(index + 1) == Some(&10) {
                index += 1;
            }
            start = index + 1;
        }
        index += 1;
    }
    if start < points.len() {
        lines.push(UnixText::from_codepoints(points[start..].iter().copied()).unwrap());
    }
    lines
}
pub fn trim(text: &str) -> &str {
    text.trim_matches(space)
}
pub fn lines(bytes: &[u8]) -> Vec<&[u8]> {
    let mut result = Vec::new();
    let mut start = 0;
    let mut index = 0;
    while index < bytes.len() {
        if matches!(bytes[index], b'\r' | b'\n') {
            result.push(&bytes[start..index]);
            if bytes[index] == b'\r' && bytes.get(index + 1) == Some(&b'\n') {
                index += 1;
            }
            start = index + 1;
        }
        index += 1;
    }
    if start < bytes.len() {
        result.push(&bytes[start..]);
    }
    result
}
pub struct Record<'a> {
    pub raw: &'a [u8],
    pub value: Option<Value>,
    input_order: Vec<Vec<String>>,
}
pub fn parse(bytes: &[u8]) -> Vec<Record<'_>> {
    lines(bytes)
        .into_iter()
        .map(|raw| {
            let bytes = raw.strip_prefix(b"\xef\xbb\xbf").unwrap_or(raw);
            let value = Value::parse(bytes).ok().filter(Value::is_object);
            let input_order = legacy_json::raw_at(bytes, &["message", "content"])
                .and_then(|raw| serde_json::from_str::<Vec<&RawValue>>(raw.get()).ok())
                .unwrap_or_default()
                .iter()
                .map(|block| legacy_json::ordered_keys(block.get().as_bytes(), &["input"]))
                .collect();
            Record {
                raw,
                value,
                input_order,
            }
        })
        .collect()
}
fn text<'a>(value: &'a Value, key: &str) -> &'a str {
    value.get(key).and_then(Value::as_str).unwrap_or("")
}
fn unix(value: &Value, key: &str) -> UnixText {
    value
        .get(key)
        .and_then(Value::as_text)
        .cloned()
        .unwrap_or_default()
}
fn either_text(value: &Value, a: &str, b: &str) -> UnixText {
    value
        .get(a)
        .filter(|v| json_truthy(v))
        .or_else(|| value.get(b))
        .and_then(Value::as_text)
        .cloned()
        .unwrap_or_default()
}
fn either<'a>(value: &'a Value, a: &str, b: &str) -> &'a str {
    value
        .get(a)
        .filter(|v| json_truthy(v))
        .and_then(Value::as_str)
        .or_else(|| value.get(b).and_then(Value::as_str))
        .unwrap_or("")
}
fn user_text(content: &Value) -> UnixText {
    if let Some(text) = content.as_text() {
        return text.clone();
    }
    content
        .as_array()
        .into_iter()
        .flatten()
        .find(|block| block["type"] == "text")
        .map(|block| unix(block, "text"))
        .unwrap_or_default()
}
fn tool_results(content: &Value) -> bool {
    content
        .as_array()
        .map(|items| items.iter().all(|item| item["type"] == "tool_result"))
        .unwrap_or(false)
}
fn wrapper(text: &UnixText) -> bool {
    let text = UnixText::from_codepoints(text.codepoints().skip_while(|point| space_point(*point)))
        .unwrap();
    text.starts_with(&"<local-command-".into()) || text.starts_with(&"<command-".into())
}
fn key(value: Option<&Value>) -> Option<String> {
    let value = value.filter(|value| json_truthy(value))?;
    (value.is_string() || value.is_number() || value.is_boolean()).then(|| value.to_string())
}
fn error_text(block: &Value, limit: usize) -> Option<UnixText> {
    let content = &block["content"];
    let text = if let Some(text) = content.as_text() {
        Some(text.clone())
    } else {
        content
            .as_array()
            .into_iter()
            .flatten()
            .filter(|block| block["type"] == "text")
            .map(|block| unix(block, "text"))
            .find(|text| !trim_text(text).is_empty())
    }?;
    let text = trim_text(&text);
    (!text.is_empty()).then(|| truncate_text(&first_line_text(&text), limit))
}

#[derive(Clone, Copy)]
pub enum Style {
    Summary,
    Show,
}
pub fn target(tool: &str, input: &Value, order: &[String], style: Style) -> UnixText {
    if !input.is_object() {
        return UnixText::default();
    }
    let summary = matches!(style, Style::Summary);
    let raw = match tool {
        "Bash" => first_line_text(&trim_text(&unix(input, "command"))),
        "Edit" | "Write" | "Read" => either_text(input, "file_path", "path"),
        "Glob" => unix(input, "pattern"),
        "Grep" if summary => {
            let mut target = unix(input, "pattern");
            let path = unix(input, "path");
            if !path.is_empty() {
                target.push_str("  [in ");
                target.push_text(&path);
                target.push_str("]");
            }
            target
        }
        "Grep" => unix(input, "pattern"),
        "WebFetch" | "WebSearch" => either_text(input, "url", "query"),
        "Task" => either_text(input, "description", "prompt"),
        "TodoWrite" if summary => format!(
            "{} items",
            input["todos"].as_array().map(Vec::len).unwrap_or(0)
        )
        .into(),
        _ => order
            .iter()
            .filter_map(|name| input.get(name.as_str()).and_then(Value::as_text))
            .next()
            .cloned()
            .unwrap_or_default(),
    };
    if summary && matches!(tool, "Bash" | "Grep" | "Task") {
        truncate_text(&raw, 120)
    } else if summary
        && !matches!(
            tool,
            "Edit" | "Write" | "Read" | "Glob" | "WebFetch" | "WebSearch" | "TodoWrite"
        )
    {
        truncate_text(&raw, 120)
    } else {
        raw
    }
}

pub fn summarize(bytes: &[u8]) -> Value {
    let records = parse(bytes);
    let mut turns = Vec::<Value>::new();
    let mut current: Option<Value> = None;
    let mut tool_calls = Vec::<Value>::new();
    let mut by_id = BTreeMap::<String, usize>::new();
    let mut files = BTreeMap::<UnixText, Value>::new();
    let mut last_text = UnixText::default();
    let mut turn_last = UnixText::default();
    fn close(turns: &mut Vec<Value>, current: Option<Value>, last: &UnixText) {
        if let Some(mut turn) = current {
            turn["summary_paragraph"] = json!(last
                .split("\n\n")
                .iter()
                .map(trim_text)
                .filter(|part| !part.is_empty())
                .last()
                .unwrap_or_default());
            turns.push(turn);
        }
    }
    for (index, record) in records.iter().enumerate() {
        let Some(value)=record.value.as_ref() else {continue;};
        let message = &value["message"];
        let content = &message["content"];
        let ts = either(value, "timestamp", "__none");
        let ts = if ts.is_empty() {
            text(message, "timestamp")
        } else {
            ts
        };
        if value["type"] == "user"
            && !value.get("isMeta").map(json_truthy).unwrap_or(false)
            && message["role"] == "user"
        {
            if tool_results(content) {
                for block in content.as_array().into_iter().flatten() {
                    let Some(id)=key(block.get("tool_use_id").filter(|v|json_truthy(v)).or_else(||block.get("toolUseId"))) else {continue;};
                    if let Some(index) = by_id.get(&id) {
                        let error = block.get("is_error").map(json_truthy).unwrap_or(false);
                        tool_calls[*index]["ok"] = json!(!error);
                        tool_calls[*index]["error"] =
                            json!(if error { error_text(block, 160) } else { None });
                    }
                }
                continue;
            }
            let prompt = user_text(content);
            if wrapper(&prompt) {
                continue;
            }
            close(&mut turns, current.take(), &turn_last);
            turn_last = UnixText::default();
            current = Some(
                json!({"idx":turns.len()+1,"line":index+1,"ts":ts,"end_ts":ts,
                "prompt":truncate_text(&prompt,400),"reply":"","tools":[],"files":[],"summary_paragraph":""}),
            );
        } else if value["type"] == "assistant" {
            let Some(turn)=current.as_mut() else {continue;};
            let Some(blocks)=content.as_array() else {continue;};
            let turn_index = turn["idx"].as_u64().unwrap();
            for (block_index, block) in blocks.iter().enumerate() {
                if block["type"] == "tool_use" {
                    let tool = block.get("name").cloned().unwrap_or(json!("?"));
                    let tools = turn["tools"].as_array_mut().unwrap();
                    if !tools.contains(&tool) {
                        tools.push(tool.clone());
                    }
                    let name = tool.as_str().unwrap_or("");
                    let input = &block["input"];
                    let order = record
                        .input_order
                        .get(block_index)
                        .map(Vec::as_slice)
                        .unwrap_or(&[]);
                    let call = json!({"turn":turn_index,"line":index+1,"tool":tool,"target":target(name,input,order,Style::Summary),"ok":null,"error":null});
                    if let Some(id) = key(block.get("id")) {
                        by_id.insert(id, tool_calls.len());
                    }
                    tool_calls.push(call);
                    if matches!(name, "Edit" | "Write") {
                        let path = either_text(input, "file_path", "path");
                        if !path.is_empty() {
                            let paths = turn["files"].as_array_mut().unwrap();
                            if !paths.contains(&json!(path)) {
                                paths.push(json!(path));
                            }
                            let file = files
                                .entry(path)
                                .or_insert_with(|| json!({"edits":0,"writes":0,"turns":[]}));
                            let counter = if name == "Edit" { "edits" } else { "writes" };
                            file[counter] = json!(file[counter].as_u64().unwrap() + 1);
                            let indices = file["turns"].as_array_mut().unwrap();
                            if !indices.contains(&json!(turn_index)) {
                                indices.push(json!(turn_index));
                            }
                        }
                    }
                } else if block["type"] == "text" {
                    let txt = unix(block, "text");
                    if !trim_text(&txt).is_empty() {
                        if turn["reply"] == "" {
                            turn["reply"] = json!(truncate_text(&txt, 300));
                        }
                        last_text = txt.clone();
                        turn_last = txt;
                    }
                }
            }
            if !ts.is_empty() {
                turn["end_ts"] = json!(ts);
            }
        }
    }
    close(&mut turns, current, &turn_last);
    let first = turns
        .first()
        .map(|turn| turn["ts"].clone())
        .unwrap_or(Value::Null);
    let last = turns
        .last()
        .map(|turn| turn["end_ts"].clone())
        .unwrap_or(Value::Null);
    json!({"totals":{"prompts":turns.len(),"tool_uses":tool_calls.len(),"first_ts":first,"last_ts":last},
        "turns":turns,"tool_calls":tool_calls,"files_changed":Value::Object(files),"last_assistant_text":last_text,"line_count":records.len()})
}

pub fn conversation(bytes: &[u8], manifest: &Value, summary: &Value, raw: bool) -> UnixText {
    let records = parse(bytes);
    let turns = summary["turns"].as_array().cloned().unwrap_or_default();
    if turns.is_empty() {
        return "(no turns in this archive)\n".into();
    }
    if raw {
        return records
            .iter()
            .map(|record| format!("{}\n", String::from_utf8_lossy(record.raw)))
            .collect::<String>()
            .into();
    }
    let mut statuses = BTreeMap::<String, Option<UnixText>>::new();
    for record in &records {
        let Some(value)=record.value.as_ref().filter(|v|v["type"]=="user") else {continue;};
        for block in value["message"]["content"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|b| b["type"] == "tool_result")
        {
            if let Some(id) = key(block
                .get("tool_use_id")
                .filter(|v| json_truthy(v))
                .or_else(|| block.get("toolUseId")))
            {
                statuses.insert(
                    id,
                    if block.get("is_error").map(json_truthy).unwrap_or(false) {
                        error_text(block, 200)
                    } else {
                        None
                    },
                );
            }
        }
    }
    let mut output = UnixText::from("=== ");
    output.push_text(&unix(manifest, "agent_name"));
    output.push_str(&format!(
        " ({}) · {} turns · {} → {} ===\n\n",
        text(manifest, "agent_id"),
        turns.len(),
        truncate(text(&summary["totals"], "first_ts"), 10),
        truncate(text(&summary["totals"], "last_ts"), 10)
    ));
    for turn in &turns {
        let index = turn["idx"].as_u64().unwrap_or(1).saturating_sub(1);
        let line = turn["line"].as_u64().unwrap_or(0) as usize;
        let end = turns
            .iter()
            .filter_map(|turn| turn["line"].as_u64())
            .find(|next| *next > line as u64)
            .map(|next| next.saturating_sub(1) as usize)
            .unwrap_or(records.len());
        let mut question = false;
        let mut answer = false;
        for (offset, record) in records
            .iter()
            .enumerate()
            .take(end)
            .skip(line.saturating_sub(1))
        {
            let Some(value)=record.value.as_ref() else {continue;};
            let message = &value["message"];
            let content = &message["content"];
            if value["type"] == "user"
                && !value.get("isMeta").map(json_truthy).unwrap_or(false)
                && message["role"] == "user"
            {
                if tool_results(content) || question {
                    continue;
                }
                let prompt = user_text(content);
                if wrapper(&prompt) {
                    continue;
                }
                output.push_str(&format!(
                    "## Q{index}  {}  L{}\n",
                    truncate(text(turn, "ts"), 16).replace('T', " "),
                    offset + 1,
                ));
                output.push_text(&trim_end_text(&prompt));
                output.push_str("\n\n");
                question = true;
            } else if value["type"] == "assistant" {
                let Some(blocks)=content.as_array() else {continue;};
                let ts = either(value, "timestamp", "__none");
                let ts = if ts.is_empty() {
                    text(message, "timestamp")
                } else {
                    ts
                };
                if !answer {
                    output.push_str(&format!(
                        "## A{index}  {}\n",
                        truncate(ts, 19).replace('T', " ")
                    ));
                    answer = true;
                }
                for (block_index, block) in blocks.iter().enumerate() {
                    if block["type"] == "text" {
                        let text = unix(block, "text");
                        if !trim_text(&text).is_empty() {
                            output.push_text(&trim_end_text(&text));
                            output.push_str("\n\n");
                        }
                    } else if block["type"] == "tool_use" {
                        let name = block.get("name").and_then(Value::as_str).unwrap_or("?");
                        let order = record
                            .input_order
                            .get(block_index)
                            .map(Vec::as_slice)
                            .unwrap_or(&[]);
                        let target = target(name, &block["input"], order, Style::Show);
                        let error = key(block.get("id"))
                            .and_then(|id| statuses.get(&id))
                            .and_then(Option::as_ref);
                        output
                            .push_str(&format!("  {} ", if error.is_some() { "✗" } else { "▸" },));
                        let name_text = block
                            .get("name")
                            .and_then(Value::as_text)
                            .cloned()
                            .unwrap_or_else(|| "?".into());
                        output.push_text(&name_text);
                        output.push_str("(");
                        output.push_text(&display_trunc_text(&target, 120));
                        output.push_str(")\n");
                        if let Some(error) = error {
                            output.push_str("      └─ ");
                            output.push_text(&display_trunc_text(error, 120));
                            output.push_str("\n");
                        }
                    }
                }
            }
        }
        output.push_str("\n");
    }
    output
}
pub fn display_trunc(text: &str, limit: usize) -> String {
    display_trunc_text(&text.into(), limit)
        .as_str()
        .expect("Unicode input produces Unicode output")
        .to_owned()
}
pub fn display_trunc_text(text: &UnixText, limit: usize) -> UnixText {
    let text = trim_text(&text.replace("\n", " "));
    if text.char_count() > limit {
        let mut output = truncate_text(&text, limit.saturating_sub(1));
        output.push_str("…");
        output
    } else {
        text.into()
    }
}
