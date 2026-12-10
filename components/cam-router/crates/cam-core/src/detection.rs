//! Pure screen classification shared by startup and the monitor.
use crate::{
    adapter::{Adapter, ConfirmRule},
    terminal::strip_ansi,
};

fn lines(output: &str, limit: usize) -> String {
    let lines = output
        .lines()
        .filter(|s| !s.trim().is_empty())
        .collect::<Vec<_>>();
    lines[lines.len().saturating_sub(limit)..].join("\n")
}
fn clean(output: &str, adapter: &Adapter) -> String {
    if adapter.boolean("launch", "strip_ansi", false) {
        strip_ansi(output)
    } else {
        output.into()
    }
}
fn cursor_line(output: &str) -> Option<&str> {
    output.lines().rev().find(|s| {
        let mut chars = s.trim_start().chars();
        matches!(chars.next(), Some('❯' | '›' | '→' | '>'))
            && chars.next().map(char::is_whitespace).unwrap_or(true)
    })
}
pub fn confirm<'a>(
    output: &str,
    adapter: &'a Adapter,
    initializing: bool,
    cursor_flag: Option<u8>,
) -> Option<&'a ConfirmRule> {
    if !initializing
        && adapter.boolean("adapter", "cursor_flag_support", true)
        && cursor_flag != Some(0)
    {
        return None;
    }
    let clean = clean(output, adapter);
    let clean = clean
        .lines()
        .map(|s| s.trim_matches(|c| "─│┌┐└┘├┤┬┴┼╭╮╰╯ \t".contains(c)))
        .collect::<Vec<_>>()
        .join("\n");
    let tail = lines(
        &clean,
        adapter
            .number("monitor", "confirm_recent_lines", 128.0)
            .clamp(1.0, 128.0) as usize,
    );
    adapter
        .confirm
        .iter()
        .find(|rule| rule.pattern.matches(&tail))
}
pub fn ready(
    output: &str,
    adapter: &Adapter,
    stable_for: Option<f64>,
    cursor_flag: Option<u8>,
) -> bool {
    let cursor_supported = adapter.boolean("adapter", "cursor_flag_support", true);
    if cursor_supported && cursor_flag != Some(1) {
        return false;
    }
    let pattern = match &adapter.ready {
        Some(v) => v,
        None => return true,
    };
    let clean = clean(output, adapter);
    if !cursor_supported && confirm(&clean, adapter, true, None).is_some() {
        return false;
    }
    let tail = lines(&clean, 4);
    if let Some(line) = cursor_line(&tail) {
        if stable_for.map(|age| age < 10.0).unwrap_or(false) {
            return false;
        }
        pattern.matches(line)
    } else {
        pattern.matches(&tail)
    }
}
pub fn ready_for_boot(
    output: &str,
    boot: Option<&Adapter>,
    adapter: &Adapter,
    stable_for: Option<f64>,
    cursor_flag: Option<u8>,
) -> bool {
    let clean = clean(output, boot.unwrap_or(adapter));
    let active = lines(&clean, 4);
    if let Some(line) = cursor_line(&active) {
        if boot
            .and_then(|a| confirm(line, a, true, None))
            .or_else(|| confirm(line, adapter, true, None))
            .is_some()
        {
            return false;
        }
    }
    if cursor_flag != Some(1)
        && (boot.and_then(|a| confirm(output, a, true, None)).is_some()
            || confirm(output, adapter, true, None).is_some())
    {
        return false;
    }
    boot.map(|a| ready(output, a, stable_for, cursor_flag))
        .unwrap_or(false)
        || ready(output, adapter, stable_for, cursor_flag)
}
