//! CLI-only rendering. Engines return structured data and never print tables.
use crate::terminal::strip_ansi_units;
use cam_json::UnixText;
use chrono::{DateTime, NaiveDateTime, Utc};
use std::io::{self, IsTerminal};
use unicode_width::{UnicodeWidthChar, UnicodeWidthStr};

pub struct Renderer {
    color: bool,
}
impl Renderer {
    pub fn plain() -> Self {
        Self { color: false }
    }
    pub fn stdout() -> Self {
        Self {
            color: io::stdout().is_terminal(),
        }
    }
    pub fn paint(&self, text: &str, style: &str) -> String {
        self.paint_text(&text.into(), style)
            .as_str()
            .expect("Unicode input produces Unicode output")
            .to_owned()
    }

    pub fn paint_text(&self, text: &UnixText, style: &str) -> UnixText {
        let code = match style {
            "red" => 31,
            "green" => 32,
            "yellow" => 33,
            "blue" => 34,
            "magenta" => 35,
            "cyan" => 36,
            "bold" => 1,
            "dim" => 2,
            _ => 0,
        };
        if self.color && code != 0 {
            let mut output = UnixText::from(format!("\x1b[{code}m"));
            output.push_text(text);
            output.push_str("\x1b[0m");
            output
        } else {
            text.into()
        }
    }

    pub fn status(&self, status: &str) -> String {
        match status {
            "alive" => self.paint("▶ alive", "green"),
            "dead" => self.paint("■ dead", "dim"),
            other => other.into(),
        }
    }

    pub fn state(&self, state: &str) -> String {
        let (icon, style) = match state {
            "running" => ("▶", "green"),
            "idle" => ("💤", "dim"),
            "stopped" => ("■", "yellow"),
            "failed" => ("✗", "red"),
            "killed" => ("☠", "red"),
            "initializing" => ("...", "yellow"),
            "started" => ("▶", "green"),
            "" | "-" => return self.paint("-", "dim"),
            other => return other.into(),
        };
        self.paint(&format!("{icon} {state}"), style)
    }

    pub fn table(
        &self,
        title: &str,
        headers: &[&str],
        rows: &[Vec<String>],
        caps: &[usize],
        wrap: &[usize],
    ) -> String {
        let rows = rows
            .iter()
            .map(|row| row.iter().map(UnixText::from).collect())
            .collect::<Vec<_>>();
        self.table_text(title, headers, &rows, caps, wrap)
            .as_str()
            .expect("Unicode table inputs produce Unicode output")
            .to_owned()
    }

    pub fn table_text(
        &self,
        title: impl Into<UnixText>,
        headers: &[&str],
        rows: &[Vec<UnixText>],
        caps: &[usize],
        wrap: &[usize],
    ) -> UnixText {
        if rows.is_empty() {
            return UnixText::default();
        }
        let rows = rows
            .iter()
            .map(|row| {
                row.iter()
                    .map(|cell| cell.codepoints().collect::<Vec<_>>())
                    .collect::<Vec<_>>()
            })
            .collect::<Vec<_>>();
        let mut widths: Vec<_> = headers.iter().map(|h| h.width()).collect();
        for row in &rows {
            for (index, cell) in row.iter().enumerate().take(widths.len()) {
                widths[index] = widths[index].max(text_width(&strip_ansi_units(cell)));
            }
        }
        for (index, width) in widths.iter_mut().enumerate() {
            *width = (*width).min(caps.get(index).copied().unwrap_or(40)).max(1);
        }
        let line = |cells: &[Vec<u32>]| {
            let mut output = Vec::new();
            for (index, cell) in cells.iter().enumerate() {
                if index > 0 {
                    output.extend([32, 32]);
                }
                output.extend_from_slice(cell);
                output.extend(
                    std::iter::repeat(32)
                        .take(widths[index].saturating_sub(text_width(&strip_ansi_units(cell)))),
                );
            }
            output
        };
        let mut output = self
            .paint_text(&title.into(), "bold")
            .codepoints()
            .collect::<Vec<_>>();
        output.push(10);
        output.extend(line(
            &headers
                .iter()
                .map(|h| h.chars().map(u32::from).collect())
                .collect::<Vec<_>>(),
        ));
        output.push(10);
        output.extend(
            std::iter::repeat(45).take(widths.iter().sum::<usize>() + 2 * (headers.len() - 1)),
        );
        output.push(10);
        for row in &rows {
            let cells: Vec<Vec<Vec<u32>>> = widths
                .iter()
                .enumerate()
                .map(|(index, width)| {
                    let raw = row.get(index).map(Vec::as_slice).unwrap_or(&[]);
                    let plain = strip_ansi_units(raw);
                    if wrap.contains(&index) {
                        wrap_cells(&plain, *width)
                    } else if text_width(&plain) > *width {
                        vec![truncate_units(&plain, *width)]
                    } else {
                        vec![raw.to_vec()]
                    }
                })
                .collect();
            for index in 0..cells.iter().map(Vec::len).max().unwrap_or(1) {
                let values = cells
                    .iter()
                    .map(|lines| lines.get(index).cloned().unwrap_or_default())
                    .collect::<Vec<_>>();
                output.extend(line(&values));
                output.push(10);
            }
        }
        UnixText::from_codepoints(output).expect("formatting preserves valid code points")
    }

    pub fn detail(&self, title: &str, pairs: &[(String, String)]) -> String {
        let pairs = pairs
            .iter()
            .map(|(key, value)| (key.clone(), UnixText::from(value)))
            .collect::<Vec<_>>();
        self.detail_text(title, &pairs)
            .as_str()
            .expect("Unicode detail inputs produce Unicode output")
            .to_owned()
    }

    pub fn detail_text(&self, title: &str, pairs: &[(String, UnixText)]) -> UnixText {
        let width = pairs
            .iter()
            .map(|(key, _)| key.chars().count())
            .max()
            .unwrap_or(10);
        let mut output = UnixText::from(format!(
            "{}\n",
            self.paint(&format!("── {title} {}", "─".repeat(30)), "green")
        ));
        for (key, value) in pairs {
            output.push_str(&format!(
                "  {key}:{}",
                " ".repeat(width - key.chars().count() + 1)
            ));
            output.push_text(value);
            output.push_str("\n");
        }
        output.push_str(&self.paint(&"─".repeat(40), "green"));
        output.push_str("\n");
        output
    }
}

fn unit_width(point: u32) -> usize {
    char::from_u32(point)
        .map(|c| c.width().unwrap_or(0))
        .unwrap_or(1)
}
fn text_width(text: &[u32]) -> usize {
    // Replacement characters are a width-only view. Output retains the
    // original units, including one unit per surrogateescaped Unix byte.
    text.iter()
        .map(|c| char::from_u32(*c).unwrap_or('\u{fffd}'))
        .collect::<String>()
        .width()
}
fn wrap_cells(text: &[u32], width: usize) -> Vec<Vec<u32>> {
    let mut lines = Vec::new();
    let mut line = Vec::new();
    let mut used = 0;
    for &character in text {
        let cells = unit_width(character);
        if character == 10 || (used + cells > width && !line.is_empty()) {
            lines.push(std::mem::take(&mut line));
            used = 0;
        }
        if character != 10 {
            line.push(character);
            used += cells;
        }
    }
    if !line.is_empty() || lines.is_empty() {
        lines.push(line);
    }
    lines
}

pub fn truncate(text: &str, width: usize) -> String {
    truncate_units(&text.chars().map(u32::from).collect::<Vec<_>>(), width)
        .into_iter()
        .map(|c| char::from_u32(c).unwrap())
        .collect()
}
fn truncate_units(text: &[u32], width: usize) -> Vec<u32> {
    if text_width(text) <= width {
        return text.to_vec();
    }
    let mut output = Vec::new();
    let mut used = 0;
    for &character in text {
        let cells = unit_width(character);
        if used + cells > width.saturating_sub(1) {
            break;
        }
        output.push(character);
        used += cells;
    }
    if width > 0 {
        output.push('…' as u32);
    }
    output
}

pub fn time_ago(timestamp: Option<&str>, now: DateTime<Utc>) -> String {
    let timestamp = match timestamp {
        Some(v) if !v.is_empty() => v,
        _ => return String::new(),
    };
    let clean = timestamp.replace('Z', "").replace("+00:00", "");
    let prefix = clean.chars().take(19).collect::<String>();
    let parsed = match NaiveDateTime::parse_from_str(&prefix, "%Y-%m-%dT%H:%M:%S") {
        Ok(v) => v,
        Err(_) => return timestamp.chars().take(16).collect(),
    };
    let seconds = now.naive_utc().signed_duration_since(parsed).num_seconds();
    if seconds < 60 {
        format!("{seconds}s ago")
    } else if seconds < 3600 {
        format!("{}m ago", seconds / 60)
    } else if seconds < 86400 {
        format!("{}h ago", seconds / 3600)
    } else {
        format!("{}d ago", seconds / 86400)
    }
}

pub fn file_size(bytes: u64) -> String {
    let mut size = bytes as f64;
    for unit in ["B", "KB", "MB", "GB"] {
        if size < 1024.0 {
            return if unit == "B" {
                format!("{size:.0} {unit}")
            } else {
                format!("{size:.1} {unit}")
            };
        }
        size /= 1024.0;
    }
    format!("{size:.1} TB")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::terminal::strip_ansi;
    use chrono::TimeZone;
    #[test]
    fn byte_cells_keep_their_units_through_ansi_stripping_and_wrapping() {
        use std::os::unix::ffi::OsStrExt;
        let text = UnixText::from_os(std::ffi::OsStr::from_bytes(b"A\xc3\x1b[31m\xa9B"));
        let rendered = Renderer::plain().table_text("Rows", &["N"], &[vec![text]], &[3], &[0]);
        let bytes = rendered.to_os_string().unwrap();
        assert!(bytes.as_bytes().ends_with(b"A\xc3\xa9\nB  \n"));
        assert!(!bytes.as_bytes().windows(3).any(|b| b == b"\xef\xbf\xbd"));
    }
    #[test]
    fn wide_names_wrap_without_disappearing_and_colors_do_not_shift_columns() {
        let renderer = Renderer { color: true };
        let name = "a很长的名字🦀";
        let output = renderer.table(
            "Agents",
            &["NAME", "STATE"],
            &[vec![name.into(), renderer.state("running")]],
            &[6, 20],
            &[0],
        );
        assert!(output.contains("\x1b[32m"));
        let visible = strip_ansi(&output);
        assert!(visible.contains("a很长"));
        assert!(visible.contains("的名字"));
        assert!(visible.contains("🦀"));
        assert!(visible.contains("▶ running"));
        assert_eq!(truncate("你好🦀", 4), "你…");
    }
    #[test]
    fn relative_times_and_file_sizes_keep_existing_units() {
        let now = Utc.with_ymd_and_hms(2026, 1, 2, 0, 0, 0).unwrap();
        assert_eq!(time_ago(Some("2026-01-01T23:59:10Z"), now), "50s ago");
        assert_eq!(time_ago(Some("2026-01-01T00:00:00Z"), now), "1d ago");
        assert_eq!(time_ago(Some("invalid"), now), "invalid");
        assert_eq!(file_size(1024), "1.0 KB");
    }
}
