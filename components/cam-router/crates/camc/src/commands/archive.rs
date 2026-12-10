use crate::{
    output::{self, Failure},
    presentation::{file_size, Renderer},
};
use cam_core::{
    archive::{self, transcript},
    paths::CamPaths,
    record::unix_truthy,
    sessions,
};
use cam_json::{unix_json as json, UnixText, UnixValue as Value};
use clap::ArgMatches;
use std::path::PathBuf;

fn fail(error: impl std::fmt::Display) -> Failure {
    Failure::new(1, error.to_string())
}
fn raw(args: &ArgMatches, key: &str) -> Option<UnixText> {
    args.get_raw(key)
        .and_then(|mut values| values.next())
        .map(UnixText::from_os)
}
fn value(args: &ArgMatches, key: &str) -> UnixText {
    raw(args, key).unwrap_or_default()
}
fn text<'a>(value: &'a Value, key: &str) -> &'a str {
    value.get(key).and_then(Value::as_str).unwrap_or("")
}
fn field(value: &Value, key: &str) -> UnixText {
    value
        .get(key)
        .and_then(Value::as_text)
        .cloned()
        .unwrap_or_default()
}
fn count(value: &Value, key: &str) -> u64 {
    value.get(key).and_then(Value::as_u64).unwrap_or(0)
}
fn string(value: &Value) -> UnixText {
    match value {
        Value::String(text) => text.clone(),
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        _ => value.to_string().into(),
    }
}
fn write(text: &UnixText) -> Result<(), Failure> {
    output::write_os(&text.to_os_string().map_err(fail)?)
}
fn line(out: &mut UnixText, prefix: &str, value: &UnixText) {
    out.push_str(prefix);
    out.push_text(value);
    out.push_str("\n");
}
fn join(parts: impl IntoIterator<Item = UnixText>, separator: &str) -> UnixText {
    let mut out = UnixText::default();
    for (index, part) in parts.into_iter().enumerate() {
        if index > 0 {
            out.push_str(separator);
        }
        out.push_text(&part);
    }
    out
}
fn json_mode(args: &ArgMatches, global: bool) -> bool {
    global
        || args
            .try_get_one::<bool>("json")
            .ok()
            .flatten()
            .copied()
            .unwrap_or(false)
}
fn read_dir(paths: &CamPaths) -> PathBuf {
    std::env::var_os("CAMC_ARCHIVES_DIR")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| archive::default_directory(paths))
}
fn resolve(paths: &CamPaths, reference: &UnixText) -> Result<PathBuf, Failure> {
    archive::resolve_os(&read_dir(paths), &reference.to_os_string().map_err(fail)?)
        .map_err(fail)?
        .ok_or_else(|| {
            let name = reference
                .as_str()
                .map(|s| format!("'{s}'"))
                .unwrap_or_else(|| reference.to_json());
            fail(format!("Error: archive {name} not found"))
        })
}
fn filename(path: &std::path::Path) -> UnixText {
    UnixText::from_os(path.file_name().unwrap_or_default())
}
fn on_disk(path: &UnixText) -> bool {
    path.to_os_string()
        .map(PathBuf::from)
        .map(|p| p.is_file())
        .unwrap_or(false)
}
fn duration(a: &str, b: &str) -> String {
    fn parse(value: &str) -> Option<(chrono::DateTime<chrono::Utc>, bool)> {
        if let Some(time) = sessions::timestamp(value) {
            return Some((time, true));
        }
        chrono::NaiveDateTime::parse_from_str(value, "%Y-%m-%dT%H:%M:%S%.f")
            .ok()
            .or_else(|| {
                chrono::NaiveDate::parse_from_str(value, "%Y-%m-%d")
                    .ok()?
                    .and_hms_opt(0, 0, 0)
            })
            .map(|time| (time.and_utc(), false))
    }
    let Some((a,aware_a))=parse(a) else{return "?".into();};
    let Some((b,aware_b))=parse(b) else{return "?".into();};
    if aware_a != aware_b {
        return "?".into();
    }
    let seconds = (b - a).num_seconds();
    if seconds < 60 {
        format!("{seconds}s")
    } else if seconds < 3600 {
        format!("{}m", seconds / 60)
    } else if seconds < 86400 {
        format!("{}h", seconds / 3600)
    } else {
        format!("{}d", seconds / 86400)
    }
}

pub async fn dispatch(
    args: &ArgMatches,
    paths: &CamPaths,
    global_json: bool,
) -> Result<(), Failure> {
    match args.subcommand() {
        Some(("create", args)) => {
            let output = raw(args,"output").map(|s|s.to_os_string().map(PathBuf::from)).transpose().map_err(fail)?;
            let options = archive::Options { output, session_id: output::string(args,"session_id").map(str::to_owned) };
            print_created(&archive::create_text(paths, &value(args,"id"), &options).await.map_err(fail)?)
        }
        Some(("list", args)) => list(paths, json_mode(args,global_json)),
        Some(("info", args)) => info(paths, &value(args,"ref")),
        Some(("summary", args)) => summary(paths,args,json_mode(args,global_json)),
        Some(("show", args)) => show(paths,&value(args,"ref"),json_mode(args,global_json)),
        _ => Err(fail("Usage:\n  camc archive <id|name>\n  camc archive list\n  camc archive info <id|name>\n  camc archive summary <id|name>\n  camc archive show <id|name>")),
    }
}
pub fn print_created(result: &archive::Created) -> Result<(), Failure> {
    write(&archive::created_text_raw(result).map_err(fail)?)
}
fn list(paths: &CamPaths, json_output: bool) -> Result<(), Failure> {
    let directory = read_dir(paths);
    let rows = archive::list(&directory).map_err(fail)?;
    if rows.is_empty() && archive::files(&directory).map_err(fail)?.is_empty() {
        let mut out = UnixText::from("No archives in ");
        out.push_text(&UnixText::from_os(directory.as_os_str()));
        out.push_str("\n");
        return write(&out);
    }
    if json_output {
        return output::print_json(&json!(rows));
    }
    let mut title = UnixText::from("Archives (");
    title.push_text(&UnixText::from_os(directory.as_os_str()));
    title.push_str(")");
    if rows.is_empty() {
        let mut out = UnixText::from("No archives in ");
        out.push_text(&UnixText::from_os(directory.as_os_str()));
        out.push_str("\n");
        return write(&out);
    }
    let table = rows
        .iter()
        .map(|row| {
            vec![
                string(&row["id"]),
                transcript::display_trunc_text(&string(&row["name"]), 16),
                string(&row["sid"]),
                string(&row["created"]),
                string(&row["turns"]),
                string(&row["tools"]),
                file_size(count(row, "size")).into(),
            ]
        })
        .collect::<Vec<_>>();
    let mut out = Renderer::stdout().table_text(
        title,
        &["ID", "NAME", "SID", "CREATED", "TURNS", "TOOLS", "SIZE"],
        &table,
        &[usize::MAX; 7],
        &[],
    );
    out.push_str(&format!(
        "  total: {} archive(s), {} — {} prompts, {} tool uses\n",
        rows.len(),
        file_size(rows.iter().map(|row| count(row, "size")).sum()),
        rows.iter().map(|row| count(row, "turns")).sum::<u64>(),
        rows.iter().map(|row| count(row, "tools")).sum::<u64>()
    ));
    write(&out)
}
fn info(paths: &CamPaths, reference: &UnixText) -> Result<(), Failure> {
    let path = resolve(paths, reference)?;
    let (manifest, summary) = archive::metadata(&path).map_err(fail)?;
    let manifest = manifest.ok_or_else(|| {
        fail(format!(
            "Error: MANIFEST.json missing inside {}",
            path.display()
        ))
    })?;
    let summary = summary.unwrap_or(json!({}));
    let totals = &summary["totals"];
    let mut out = UnixText::from("archive info: ");
    out.push_text(&filename(&path));
    out.push_str("\n\n  AGENT\n");
    line(&mut out, "    id         ", &field(&manifest, "agent_id"));
    line(&mut out, "    name       ", &field(&manifest, "agent_name"));
    let sid = field(&manifest, "session_id");
    line(
        &mut out,
        "    session    ",
        &if sid.is_empty() { "(none)".into() } else { sid },
    );
    out.push_str("\n  LOCATION\n");
    line(
        &mut out,
        "    archive    ",
        &UnixText::from_os(path.as_os_str()),
    );
    let source = field(&summary, "source_jsonl");
    if !source.is_empty() {
        line(&mut out, "    source     ", &source);
        out.push_str(&format!(
            "               ({})\n",
            if on_disk(&source) {
                "still on disk"
            } else {
                "no longer on disk"
            }
        ));
    }
    let files = manifest["files"].as_array().cloned().unwrap_or_default();
    out.push_str("\n  PROVENANCE\n");
    line(&mut out, "    host       ", &field(&manifest, "hostname"));
    line(&mut out, "    created    ", &field(&manifest, "created_at"));
    let version = manifest["camc_version"]
        .as_text()
        .cloned()
        .unwrap_or_else(|| "?".into());
    line(&mut out, "    camc       v", &version);
    out.push_str(&format!(
        "    size       {}\n    files      {}\n\n",
        file_size(path.metadata().map_err(fail)?.len()),
        files.len()
    ));
    if unix_truthy(totals) {
        out.push_str(&format!("  SESSION\n    prompts    {}\n    tool uses  {}\n    started    {}\n    last msg   {}   ({} active)\n\n",
            count(totals,"prompts"),count(totals,"tool_uses"),
            totals["first_ts"].as_str().filter(|s|!s.is_empty()).unwrap_or("?"),
            totals["last_ts"].as_str().filter(|s|!s.is_empty()).unwrap_or("?"),duration(text(totals,"first_ts"),text(totals,"last_ts"))));
    }
    out.push_str("  FILES\n");
    for file in &files {
        let name = field(file, "path");
        out.push_str("    ");
        out.push_text(&name);
        out.push_str(&" ".repeat(48usize.saturating_sub(name.char_count())));
        out.push_str(&format!("  {}\n", file_size(count(file, "size"))));
    }
    let last = field(&summary, "last_assistant_text");
    if !transcript::trim_text(&last).is_empty() {
        out.push_str("\n  SESSION SUMMARY  (last assistant text)\n");
        for text in transcript::text_lines(&last) {
            line(&mut out, "    ", &text);
        }
    }
    write(&out)
}
fn summary(paths: &CamPaths, args: &ArgMatches, json_output: bool) -> Result<(), Failure> {
    let path = resolve(paths, &value(args, "ref"))?;
    let (manifest, summary) = archive::metadata(&path).map_err(fail)?;
    let summary = summary.filter(unix_truthy).ok_or_else(|| {
        fail(format!(
            "Error: {} has no summary.json (probably built by an older camc)",
            path.file_name().unwrap_or_default().to_string_lossy()
        ))
    })?;
    let manifest = manifest.unwrap_or(json!({}));
    let limit = args
        .try_get_one::<i64>("limit")
        .ok()
        .flatten()
        .copied()
        .unwrap_or(10);
    let turns = archive::filter_turns_text(
        &summary,
        raw(args, "search").as_ref(),
        raw(args, "tool").as_ref(),
        limit,
    );
    if json_output {
        return output::print_json(&json!({"archive":filename(&path),"turns":turns}));
    }
    let total = count(&summary["totals"], "prompts");
    let mut out = field(&manifest, "agent_name");
    out.push_str(&format!(
        " ({})   sid {}   {} prompts\n  archive:  ",
        text(&manifest, "agent_id"),
        transcript::truncate(text(&manifest, "session_id"), 8),
        total
    ));
    out.push_text(&UnixText::from_os(path.as_os_str()));
    out.push_str("\n");
    let source = field(&summary, "source_jsonl");
    if !source.is_empty() {
        out.push_str("  source:   ");
        out.push_text(&source);
        out.push_str(&format!(
            "   ({})\n",
            if on_disk(&source) {
                "live on disk"
            } else {
                "no longer on disk"
            }
        ));
    }
    out.push_str("\n");
    let rows = turns
        .iter()
        .map(|turn| {
            vec![
                string(&turn["idx"]),
                transcript::truncate(text(turn, "ts"), 16)
                    .replace('T', " ")
                    .into(),
                transcript::display_trunc_text(&field(turn, "prompt"), 40),
                transcript::display_trunc_text(
                    &join(
                        turn["tools"].as_array().into_iter().flatten().map(string),
                        ",",
                    ),
                    18,
                ),
                duration(text(turn, "ts"), text(turn, "end_ts")).into(),
                format!("L{}", count(turn, "line")).into(),
                transcript::display_trunc_text(&field(turn, "summary_paragraph"), 48),
            ]
        })
        .collect::<Vec<_>>();
    out.push_text(&Renderer::stdout().table_text(
        "",
        &["#", "WHEN", "PROMPT", "TOOLS", "DUR", "LINE", "SUMMARY"],
        &rows,
        &[usize::MAX; 7],
        &[],
    ));
    if turns.len() < total as usize {
        out.push_str(&format!(
            "  (showing {} of {} — pass --limit N or --limit 0 for all)\n",
            turns.len(),
            total
        ));
    }
    write(&out)
}
fn show(paths: &CamPaths, reference: &UnixText, json_output: bool) -> Result<(), Failure> {
    let path = resolve(paths, reference)?;
    let (manifest, summary) = archive::metadata(&path).map_err(fail)?;
    let summary = summary.filter(unix_truthy).ok_or_else(|| {
        fail(format!(
            "Error: {} has no summary.json",
            path.file_name().unwrap_or_default().to_string_lossy()
        ))
    })?;
    let bytes = archive::read_member(&path, "claude/session.jsonl")
        .map_err(fail)?
        .ok_or_else(|| {
            fail(format!(
                "Error: no claude/session.jsonl in {}",
                path.display()
            ))
        })?;
    write(&transcript::conversation(
        &bytes,
        &manifest.unwrap_or(json!({})),
        &summary,
        json_output,
    ))
}
