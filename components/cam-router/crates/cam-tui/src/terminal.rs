//! Per-tab VT model, stable scroll/selection, keyboard and clipboard adapters.
use base64::{engine::general_purpose::STANDARD, Engine};
use cam_protocol::{error, Result};
use crossterm::event::{KeyCode, KeyEvent, KeyModifiers, MouseButton, MouseEvent, MouseEventKind};
use ratatui::{
    buffer::Buffer,
    layout::Rect,
    style::{Color, Modifier, Style},
    widgets::Widget,
};
use std::{
    cell::RefCell,
    io::{Read, Write},
    os::unix::io::AsRawFd,
    process::{Command, Stdio},
    time::{Duration, Instant},
};

pub type Point = (i32, u16);
pub struct Terminal {
    pub parser: vt100::Parser,
    pending: Vec<u8>,
    pending_sizes: Vec<(usize, u16, u16)>,
    pub paused: bool,
    pub overflow: bool,
    pub selection: Option<(Point, Point)>,
    pub dragging: bool,
    contrast: RefCell<ContrastCache>,
}
impl Terminal {
    pub fn new(rows: u16, cols: u16, history: usize) -> Self {
        Self {
            parser: vt100::Parser::new(rows.max(2), cols.max(2), history),
            pending: vec![],
            pending_sizes: vec![],
            paused: false,
            overflow: false,
            selection: None,
            dragging: false,
            contrast: RefCell::new(ContrastCache::default()),
        }
    }
    pub fn process(&mut self, data: &[u8]) {
        if self.paused {
            if self.pending.len() + data.len() > 8 * 1024 * 1024 {
                self.overflow = true;
            } else if !self.overflow {
                self.pending.extend(data);
            }
        } else {
            self.parser.process(data);
        }
    }
    pub fn resize(&mut self, rows: u16, cols: u16) {
        if self.paused {
            if self.pending_sizes.last().map(|s| s.0) == Some(self.pending.len()) {
                self.pending_sizes.pop();
            }
            self.pending_sizes.push((self.pending.len(), rows, cols));
        } else {
            self.parser.screen_mut().set_size(rows, cols);
        }
    }
    pub fn scroll(&mut self, delta: i32) {
        self.paused = true;
        let offset = self.parser.screen().scrollback() as i64;
        self.parser.screen_mut()
            .set_scrollback((offset + delta as i64).max(0) as usize);
        if self.parser.screen().scrollback() == 0 && self.selection.is_none() {
            self.bottom();
        }
    }
    pub fn bottom(&mut self) {
        self.selection = None;
        self.dragging = false;
        self.parser.screen_mut().set_scrollback(0);
        self.paused = false;
        if !self.overflow {
            let mut offset = 0;
            for &(end, rows, cols) in &self.pending_sizes {
                self.parser.process(&self.pending[offset..end]);
                self.parser.screen_mut().set_size(rows, cols);
                offset = end;
            }
            self.parser.process(&self.pending[offset..]);
            self.pending.clear();
            self.pending_sizes.clear();
        }
    }
    pub fn point(&self, row: u16, col: u16) -> Point {
        (row as i32 - self.parser.screen().scrollback() as i32, col)
    }
    pub fn select(&mut self, row: u16, col: u16, begin: bool) {
        self.paused = true;
        let col = if begin
            && self
                .parser
                .screen()
                .cell(row, col)
                .map(|c| c.is_wide_continuation())
                .unwrap_or(false)
        {
            col.saturating_sub(1)
        } else {
            col
        };
        let p = self.point(row, col);
        if begin || self.selection.is_none() {
            self.selection = Some((p, p));
            self.dragging = true;
        } else if let Some(s) = &mut self.selection {
            s.1 = p;
        }
    }
    pub fn selected(&self, row: u16, col: u16) -> bool {
        if let Some((a, b)) = self.selection {
            let (a, b) = if a <= b { (a, b) } else { (b, a) };
            let p = self.point(row, col);
            p >= a && p <= b
        } else {
            false
        }
    }
    pub fn selection_text(&mut self) -> String {
        let Some((a,b))=self.selection else{return String::new()};
        let (a, b) = if a <= b { (a, b) } else { (b, a) };
        let offset = self.parser.screen().scrollback();
        let (rows, cols) = self.parser.screen().size();
        let mut text = String::new();
        for y in a.0..=b.0 {
            self.parser.screen_mut().set_scrollback((-y).max(0) as usize);
            let row = y.max(0) as u16;
            if row >= rows {
                break;
            }
            let first = if y == a.0 { a.1 } else { 0 };
            let last = if y == b.0 {
                b.1.min(cols.saturating_sub(1))
            } else {
                cols.saturating_sub(1)
            };
            let mut line = String::new();
            for x in first..=last {
                if let Some(cell) = self.parser.screen().cell(row, x) {
                    if cell.is_wide_continuation() {
                        continue;
                    }
                    let value = cell.contents();
                    line.push_str(if value.is_empty() { " " } else { &value });
                }
            }
            text.push_str(line.trim_end());
            if y < b.0 && !self.parser.screen().row_wrapped(row) {
                text.push('\n');
            }
        }
        self.parser.screen_mut().set_scrollback(offset);
        text
    }
    pub fn paste(&self, text: &str) -> Result<Vec<u8>> {
        if text.len() > 65520 {
            return Err(error(
                "paste exceeds the 64 KiB input-event limit; paste a smaller selection",
            ));
        }
        if self.parser.screen().bracketed_paste() {
            Ok(format!("\x1b[200~{text}\x1b[201~").into_bytes())
        } else if text.contains(['\n', '\r']) {
            Err(error(
                "tool has not enabled bracketed paste; multiline paste was withheld",
            ))
        } else {
            Ok(text.as_bytes().to_vec())
        }
    }

    /// Encode application input using the modes requested by this pane.
    pub fn key(&self, key: KeyEvent) -> Vec<u8> {
        let modifier = 1 + u8::from(key.modifiers.contains(KeyModifiers::SHIFT))
            + 2 * u8::from(key.modifiers.contains(KeyModifiers::ALT))
            + 4 * u8::from(key.modifiers.contains(KeyModifiers::CONTROL));
        let suffix = match key.code {
            KeyCode::Up => Some('A'), KeyCode::Down => Some('B'),
            KeyCode::Right => Some('C'), KeyCode::Left => Some('D'),
            KeyCode::Home => Some('H'), KeyCode::End => Some('F'),
            KeyCode::F(n @ 1..=4) => Some((b'P' + n - 1) as char),
            _ => None,
        };
        if let Some(suffix) = suffix {
            return if modifier > 1 {
                format!("\x1b[1;{modifier}{suffix}").into_bytes()
            } else {
                let prefix = if matches!(key.code, KeyCode::F(_)) || self.parser.screen().application_cursor() { 'O' } else { '[' };
                format!("\x1b{prefix}{suffix}").into_bytes()
            };
        }
        let number = match key.code {
            KeyCode::Insert => Some(2), KeyCode::Delete => Some(3),
            KeyCode::PageUp => Some(5), KeyCode::PageDown => Some(6),
            KeyCode::F(n @ 5..=12) => Some([15, 17, 18, 19, 20, 21, 23, 24][(n - 5) as usize]),
            _ => None,
        };
        if let Some(number) = number {
            return if modifier > 1 { format!("\x1b[{number};{modifier}~") }
                else { format!("\x1b[{number}~") }.into_bytes();
        }
        encode_key(key)
    }

    /// Do not send mouse escapes to a shell/app which has not requested them.
    pub fn mouse(&self, mouse: MouseEvent, row: u16, col: u16) -> Vec<u8> {
        use vt100::{MouseProtocolEncoding as Encoding, MouseProtocolMode as Mode};
        let screen = self.parser.screen();
        let mode = screen.mouse_protocol_mode();
        if mode == Mode::None { return vec![]; }
        let button = |button| match button { MouseButton::Left => 0, MouseButton::Middle => 1, MouseButton::Right => 2 };
        let (mut code, release) = match mouse.kind {
            MouseEventKind::Down(b) => (button(b), false),
            MouseEventKind::Up(b) if mode != Mode::Press => (button(b), true),
            MouseEventKind::Drag(b) if matches!(mode, Mode::ButtonMotion | Mode::AnyMotion) => (button(b) + 32, false),
            MouseEventKind::Moved if mode == Mode::AnyMotion => (35, false),
            MouseEventKind::ScrollUp => (64, false), MouseEventKind::ScrollDown => (65, false),
            MouseEventKind::ScrollLeft => (66, false), MouseEventKind::ScrollRight => (67, false),
            _ => return vec![],
        };
        if mouse.modifiers.contains(KeyModifiers::SHIFT) { code += 4; }
        if mouse.modifiers.contains(KeyModifiers::ALT) { code += 8; }
        if mouse.modifiers.contains(KeyModifiers::CONTROL) { code += 16; }
        if screen.mouse_protocol_encoding() == Encoding::Sgr {
            return format!("\x1b[<{code};{};{}{}", col + 1, row + 1, if release { 'm' } else { 'M' }).into_bytes();
        }
        if release { code = (code & !3) | 3; }
        if screen.mouse_protocol_encoding() == Encoding::Utf8 {
            return format!("\x1b[M{}{}{}", char::from_u32(code + 32).unwrap(),
                char::from_u32(col as u32 + 33).unwrap(), char::from_u32(row as u32 + 33).unwrap()).into_bytes();
        }
        if col > 222 || row > 222 { return vec![]; }
        vec![27, b'[', b'M', (code + 32) as u8, (col + 33) as u8, (row + 33) as u8]
    }
}
// Contrast protection is opt-in for the agent's primary pane only.
pub struct View<'a>(pub &'a Terminal, pub crate::theme::Theme, pub bool);
fn color(value: vt100::Color, default: Color) -> Color {
    match value {
        vt100::Color::Default => default,
        vt100::Color::Idx(i) => Color::Indexed(i),
        vt100::Color::Rgb(r, g, b) => Color::Rgb(r, g, b),
    }
}
fn known_rgb(color: Color) -> Option<[u8; 3]> {
    match color {
        Color::Rgb(r, g, b) => Some([r, g, b]),
        Color::Indexed(i @ 16..=231) => {
            let cube = [0, 95, 135, 175, 215, 255];
            let n = (i - 16) as usize;
            Some([cube[n / 36], cube[n / 6 % 6], cube[n % 6]])
        }
        Color::Indexed(i @ 232..=255) => Some([8 + (i - 232) * 10; 3]),
        // The first 16 entries belong to the user's terminal palette.
        _ => None,
    }
}
fn luminance(rgb: [u8; 3]) -> f64 {
    let channel = |v: u8| {
        let v = v as f64 / 255.0;
        if v <= 0.04045 { v / 12.92 } else { ((v + 0.055) / 1.055).powf(2.4) }
    };
    0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2])
}
fn contrast(a: f64, b: f64) -> f64 {
    (a.max(b) + 0.05) / (a.min(b) + 0.05)
}
fn blend(a: [u8; 3], b: [u8; 3], weight: u32) -> [u8; 3] {
    let mix = |i| ((a[i] as u32 * (256 - weight) + b[i] as u32 * weight + 128) / 256) as u8;
    [mix(0), mix(1), mix(2)]
}
fn contrast_rgb(color: Color) -> Option<[u8; 3]> {
    // Xterm neutral references, used only by the manual primary-pane guard.
    // Claude uses ANSI white for code; Codex can use ANSI black input backgrounds.
    // Colored entries remain under the user's terminal palette control.
    match color {
        Color::Indexed(0) => Some([0; 3]),
        Color::Indexed(7) => Some([229; 3]),
        Color::Indexed(8) => Some([127; 3]),
        Color::Indexed(15) => Some([255; 3]),
        _ => known_rgb(color),
    }
}
fn readable_foreground(fg: Color, bg: Color, dim: bool) -> (Color, bool) {
    let (Some(rgb), Some(background)) = (contrast_rgb(fg), contrast_rgb(bg)) else { return (fg, dim) };
    // Keep faint text weaker than normal text, below the chrome's 4.5:1 floor.
    // Native DIM varies; only replace it when the estimated faint is unreadable.
    let shown = if dim { blend(rgb, background, 128) } else { rgb };
    let minimum = if dim { 3.0 } else { 3.5 };
    let bg_luma = luminance(background);
    if contrast(luminance(shown), bg_luma) >= minimum { return (fg, dim); }
    let target = if contrast(0.0, bg_luma) > contrast(1.0, bg_luma) { [0; 3] } else { [255; 3] };
    let (mut low, mut high) = (0, 256);
    while high - low > 1 {
        let middle = (low + high) / 2;
        if contrast(luminance(blend(shown, target, middle)), bg_luma) >= minimum { high = middle; }
        else { low = middle; }
    }
    let [r, g, b] = blend(shown, target, high);
    (Color::Rgb(r, g, b), false) // Avoid applying native fading a second time.
}
// Color corrections depend only on this key, including the resolved background.
// Keep them across frames and theme/size changes, bounded for RGB-heavy output.
type ColorPair = (Color, Color, bool);
#[derive(Default)]
struct ContrastCache {
    entries: std::collections::HashMap<ColorPair, (Color, bool)>,
    last: Option<(ColorPair, (Color, bool))>,
}
impl ContrastCache {
    fn resolve(&mut self, key: ColorPair) -> (Color, bool) {
        if let Some((previous, value)) = self.last {
            if previous == key { return value; }
        }
        let value = if let Some(value) = self.entries.get(&key) { *value } else {
            if self.entries.len() >= 256 { self.entries.clear(); }
            let value = readable_foreground(key.0, key.1, key.2);
            self.entries.insert(key, value);
            value
        };
        self.last = Some((key, value));
        value
    }
}
impl Widget for View<'_> {
    fn render(self, area: Rect, buf: &mut Buffer) {
        let colors = self.1.palette();
        let screen = self.0.parser.screen();
        let (rows, cols) = screen.size();
        let protect = self.2 && self.1 != crate::theme::Theme::Auto;
        let mut adjusted = self.0.contrast.borrow_mut();
        for y in 0..area.height.min(rows) {
            for x in 0..area.width.min(cols) {
                if let Some(cell) = screen.cell(y, x) {
                    if cell.is_wide_continuation() {
                        continue;
                    }
                    // Older terminals ignore faint on RGB colors. For plain
                    // themed text, use the palette's readable lowlight instead.
                    // Auto and explicit tool colors keep native ANSI intensity.
                    let themed_faint = self.1 != crate::theme::Theme::Auto
                        && cell.dim()
                        && cell.fgcolor() == vt100::Color::Default
                        && cell.bgcolor() == vt100::Color::Default
                        && !cell.inverse();
                    let fg = if themed_faint { colors.hint } else { color(cell.fgcolor(), colors.text) };
                    let bg = color(cell.bgcolor(), colors.background);
                    let dim = cell.dim() && !themed_faint;
                    let selected = self.0.selected(y, x);
                    // Default text/lowlight already meets the palette's contrast
                    // floor. Skip blank/default cells and all Auto/auxiliary work.
                    let (fg, dim) = if protect && !cell.inverse() && !selected
                        && (cell.fgcolor() != vt100::Color::Default || cell.bgcolor() != vt100::Color::Default) {
                        adjusted.resolve((fg, bg, dim))
                    } else { (fg, dim) };
                    let mut style = Style::default().fg(fg).bg(bg);
                    for (enabled, modifier) in [
                        (cell.bold(), Modifier::BOLD),
                        (dim, Modifier::DIM),
                        (cell.italic(), Modifier::ITALIC),
                        (cell.underline(), Modifier::UNDERLINED),
                        (cell.inverse(), Modifier::REVERSED),
                    ] {
                        if enabled {
                            style = style.add_modifier(modifier);
                        }
                    }
                    if selected {
                        style = Style::default().fg(colors.text).bg(colors.background)
                            .add_modifier(Modifier::REVERSED);
                    }
                    let text = cell.contents();
                    buf.get_mut(area.x + x, area.y + y)
                        .set_symbol(if text.is_empty() { " " } else { &text })
                        .set_style(style);
                }
            }
        }
    }
}
pub fn encode_key(key: KeyEvent) -> Vec<u8> {
    let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
    let alt = key.modifiers.contains(KeyModifiers::ALT);
    let text = match key.code {
        KeyCode::Char(c) if ctrl && c.is_ascii() => vec![(c.to_ascii_lowercase() as u8) & 0x1f],
        KeyCode::Char(c) => c.to_string().into_bytes(),
        KeyCode::Enter => b"\r".to_vec(),
        KeyCode::Backspace => vec![127],
        KeyCode::Esc => vec![27],
        KeyCode::Tab => vec![9],
        KeyCode::BackTab => b"\x1b[Z".to_vec(),
        KeyCode::Up => b"\x1b[A".to_vec(),
        KeyCode::Down => b"\x1b[B".to_vec(),
        KeyCode::Right => b"\x1b[C".to_vec(),
        KeyCode::Left => b"\x1b[D".to_vec(),
        KeyCode::Home => b"\x1b[H".to_vec(),
        KeyCode::End => b"\x1b[F".to_vec(),
        KeyCode::Delete => b"\x1b[3~".to_vec(),
        KeyCode::Insert => b"\x1b[2~".to_vec(),
        KeyCode::F(n) if (1..=4).contains(&n) => {
            format!("\x1bO{}", (b'P' + n - 1) as char).into_bytes()
        }
        KeyCode::F(n) if (5..=12).contains(&n) => {
            let codes = [15, 17, 18, 19, 20, 21, 23, 24];
            format!("\x1b[{}~", codes[(n - 5) as usize]).into_bytes()
        }
        _ => vec![],
    };
    if alt && !text.is_empty() {
        [vec![27], text].concat()
    } else {
        text
    }
}
fn clipboard_programs(write: bool) -> Vec<(String, Vec<&'static str>)> {
    let mut programs = vec![];
    if std::env::var_os("WAYLAND_DISPLAY").is_some() {
        programs.push((
            if write { "wl-copy" } else { "wl-paste" },
            if write { vec![] } else { vec!["--no-newline"] },
        ));
    }
    if std::env::var_os("DISPLAY").is_some() {
        programs.push((
            "xclip",
            if write {
                vec!["-selection", "clipboard"]
            } else {
                vec!["-selection", "clipboard", "-o"]
            },
        ));
        programs.push((
            "xsel",
            vec!["--clipboard", if write { "--input" } else { "--output" }],
        ));
    }
    #[cfg(target_os = "macos")]
    programs.push((if write { "pbcopy" } else { "pbpaste" }, vec![]));
    let sibling = std::env::current_exe()
        .ok()
        .and_then(|path| path.parent().map(std::path::Path::to_path_buf));
    let mut resolved = vec![];
    for (program, args) in programs {
        resolved.push((program.to_string(), args.clone()));
        if let Some(dir) = &sibling {
            let path = dir.join(program);
            if path.is_file() {
                resolved.push((path.to_string_lossy().into_owned(), args));
            }
        }
    }
    resolved
}
pub fn copy(text: &str) -> Result<String> {
    if text.is_empty() {
        return Err(error("selection is empty"));
    }
    for (program, args) in clipboard_programs(true) {
        if clipboard_helper(
            &program,
            &args,
            Some(text.as_bytes()),
            Duration::from_secs(2),
        )
        .is_ok()
        {
            return Ok("Copied to local clipboard".into());
        }
    }
    // An unsupported OSC 52 (or broken outer tmux passthrough) can expose
    // its base64 payload as screen text. Never emit one without opt-in.
    if std::env::var("CAM_TUI_CLIPBOARD").as_deref() != Ok("osc52") {
        return Err(error(
            "System clipboard unavailable: install xclip/xsel (X11) or wl-clipboard (Wayland); no terminal request sent",
        ));
    }
    if text.len() > 100_000 {
        return Err(error(
            "selection exceeds OSC 52 limit; use a native clipboard or select less text",
        ));
    }
    let osc = format!("\x1b]52;c;{}\x07", STANDARD.encode(text));
    let stdout = std::io::stdout();
    let mut stdout = stdout.lock();
    if std::env::var_os("TMUX").is_some() {
        write!(
            stdout,
            "\x1bPtmux;{}\x1b\\",
            osc.replace('\x1b', "\x1b\x1b")
        )?;
    } else {
        stdout.write_all(osc.as_bytes())?;
    }
    stdout.flush()?;
    Ok("Copy request sent to your terminal (OSC 52; no clipboard confirmation)".into())
}
pub fn read_clipboard() -> Result<String> {
    for (program, args) in clipboard_programs(false) {
        if let Ok(output) = clipboard_helper(&program, &args, None, Duration::from_secs(2)) {
            return Ok(String::from_utf8(output)?);
        }
    }
    Err(error(
        "local clipboard reader unavailable; use your terminal's Paste shortcut",
    ))
}

fn clipboard_helper(
    program: &str,
    args: &[&str],
    input: Option<&[u8]>,
    timeout: Duration,
) -> Result<Vec<u8>> {
    let mut child = Command::new(program)
        .args(args)
        .stdin(if input.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(if input.is_some() {
            Stdio::null()
        } else {
            Stdio::piped()
        })
        .stderr(Stdio::null())
        .spawn()?;
    let mut write = child.stdin.take();
    let mut read = child.stdout.take();
    let outcome: Result<Vec<u8>> = (|| {
        for fd in write
            .as_ref()
            .map(AsRawFd::as_raw_fd)
            .into_iter()
            .chain(read.as_ref().map(AsRawFd::as_raw_fd))
        {
            let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
            if flags < 0 || unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) } < 0
            {
                return Err(std::io::Error::last_os_error().into());
            }
        }
        let mut written = 0;
        let input = input.unwrap_or_default();
        let mut output = vec![];
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(pipe) = &mut write {
                match pipe.write(&input[written..]) {
                    Ok(n) => written += n,
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {}
                    Err(e) => return Err(e.into()),
                }
                if written == input.len() {
                    write.take();
                }
            }
            if let Some(pipe) = &mut read {
                let mut chunk = [0; 8192];
                loop {
                    match pipe.read(&mut chunk) {
                        Ok(0) => {
                            read.take();
                            break;
                        }
                        Ok(n) => {
                            output.extend_from_slice(&chunk[..n]);
                            if output.len() > 1024 * 1024 {
                                return Err(error("clipboard exceeds 1 MiB read limit"));
                            }
                        }
                        Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => break,
                        Err(e) => return Err(e.into()),
                    }
                }
            }
            if let Some(status) = child.try_wait()? {
                if !status.success() {
                    return Err(error("clipboard helper failed"));
                }
                if write.is_none() && read.is_none() {
                    return Ok(output);
                }
            }
            if Instant::now() >= deadline {
                return Err(error("clipboard helper timed out"));
            }
            std::thread::sleep(Duration::from_millis(5));
        }
    })();
    if outcome.is_err() {
        let _ = child.kill();
        let _ = child.wait();
    }
    outcome
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn contrast_cache_stays_bounded_and_tracks_theme_background_and_faint() {
        use crate::theme::Theme;
        let mut t = Terminal::new(2, 8, 0);
        let mut buf = Buffer::empty(Rect::new(0, 0, 8, 2));
        for theme in [Theme::Auto, Theme::Light, Theme::Dark] {
            View(&t, theme, true).render(buf.area, &mut buf);
        }
        assert!(t.contrast.borrow().entries.is_empty(), "default text needs no calculation");
        for i in 0..600u16 {
            let rgb = [(i % 256) as u8, (i / 256) as u8, 235];
            t.process(format!("\x1b[H\x1b[0;38;2;{};{};{}mN\x1b[2mD", rgb[0], rgb[1], rgb[2]).as_bytes());
            for theme in [Theme::Light, Theme::Dark, Theme::Auto] {
                buf.reset(); // Ratatui resets its back buffer between real frames.
                View(&t, theme, true).render(buf.area, &mut buf);
                let fg = Color::Rgb(rgb[0], rgb[1], rgb[2]);
                for (x, dim) in [(0, false), (1, true)] {
                    let expected = if theme == Theme::Auto { (fg, dim) }
                        else { readable_foreground(fg, theme.palette().background, dim) };
                    assert_eq!(buf.get(x, 0).fg, expected.0);
                    assert_eq!(buf.get(x, 0).modifier.contains(Modifier::DIM), expected.1);
                }
                assert!(t.contrast.borrow().entries.len() <= 256);
            }
        }
        let count = t.contrast.borrow().entries.len();
        t.resize(3, 12);
        for _ in 0..10 { View(&t, Theme::Dark, true).render(buf.area, &mut buf); }
        assert_eq!(t.contrast.borrow().entries.len(), count, "reuse resolved pairs after resize/redraw");
    }

    #[test]
    fn gentle_contrast_uses_the_background_and_keeps_readable_colors() {
        for (fg, bg, dim) in [
            (Color::Rgb(235,235,235), Color::Rgb(255,248,231), false),
            (Color::Rgb(160,235,160), Color::Rgb(255,248,231), false),
            (Color::Indexed(254), Color::Rgb(255,248,231), true),
            (Color::Rgb(35,40,50), Color::Rgb(30,30,30), false),
            (Color::Indexed(235), Color::Rgb(30,30,30), true),
            (Color::Rgb(235,235,235), Color::Rgb(240,240,240), false),
        ] {
            let (adjusted, native_dim) = readable_foreground(fg,bg,dim);
            let ratio = contrast(luminance(known_rgb(adjusted).unwrap()), luminance(known_rgb(bg).unwrap()));
            let minimum = if dim {3.0} else {3.5};
            assert!((minimum..minimum+0.15).contains(&ratio), "{fg:?} on {bg:?}: {ratio}");
            assert!(!native_dim);
            assert_ne!(adjusted,fg);
            assert!(![Color::Rgb(0,0,0),Color::Rgb(255,255,255)].contains(&adjusted));
            if !dim {assert_eq!(readable_foreground(adjusted,bg,false),(adjusted,false));}
        }
        let green = readable_foreground(Color::Rgb(160,235,160),Color::Rgb(255,248,231),false).0;
        let [r,g,b] = known_rgb(green).unwrap();
        assert!(g > r && g > b, "keep the original green hue");
        for bg in [Color::Rgb(255,248,231), Color::Rgb(30,30,30)] {
            let fg = Color::Rgb(120,120,120);
            assert_eq!(readable_foreground(fg,bg,false),(fg,false));
        }
        // Colored ANSI entries and unknown backgrounds remain native.
        assert_eq!(readable_foreground(Color::Indexed(2),Color::Rgb(255,248,231),true),(Color::Indexed(2),true));
        assert_eq!(readable_foreground(Color::Rgb(240,240,240),Color::Indexed(2),false),(Color::Rgb(240,240,240),false));
        assert_eq!(known_rgb(Color::Indexed(16)),Some([0;3]));
        assert_eq!(known_rgb(Color::Indexed(231)),Some([255;3]));
        assert_eq!(known_rgb(Color::Indexed(232)),Some([8;3]));
        assert_eq!(known_rgb(Color::Indexed(255)),Some([238;3]));
    }

    #[test]
    fn claude_ansi_neutrals_are_readable_only_in_the_manual_primary_pane() {
        use crate::theme::Theme;
        for (theme, sgr, index, faint) in [
            (Theme::Light, "37", 7, false), (Theme::Light, "2;37", 7, true),
            (Theme::Light, "97", 15, false), (Theme::Light, "2;97", 15, true),
            (Theme::Light, "38;5;7", 7, false), (Theme::Light, "38;5;15", 15, false),
            (Theme::Dark, "30", 0, false), (Theme::Dark, "2;30", 0, true),
            (Theme::Dark, "2;90", 8, true),
        ] {
            let mut t = Terminal::new(2, 8, 0);
            t.process(format!("\x1b[{sgr}mCODE").as_bytes());
            let original = t.parser.screen().contents_formatted();
            for (selected_theme, primary) in [(theme, true), (theme, false), (Theme::Auto, true)] {
                let mut buf = Buffer::empty(Rect::new(0, 0, 8, 2));
                View(&t, selected_theme, primary).render(buf.area, &mut buf);
                let cell = buf.get(0, 0);
                assert_eq!(cell.bg, selected_theme.palette().background);
                if primary && selected_theme != Theme::Auto {
                    let fg = known_rgb(cell.fg).expect("repair produces explicit readable RGB");
                    let bg = known_rgb(cell.bg).unwrap();
                    let ratio = contrast(luminance(fg), luminance(bg));
                    let minimum = if faint { 3.0 } else { 3.5 };
                    assert!((minimum..minimum + 0.15).contains(&ratio), "{sgr}: {ratio}");
                    assert!(!cell.modifier.contains(Modifier::DIM));
                } else {
                    assert_eq!(cell.fg, Color::Indexed(index));
                    assert_eq!(cell.modifier.contains(Modifier::DIM), faint);
                }
            }
            assert_eq!(t.parser.screen().contents_formatted(), original);
        }
    }

    #[test]
    fn input_background_is_preserved_and_controls_default_text_contrast() {
        use crate::theme::Theme;
        for (theme, sgr, bg) in [
            (Theme::Light, "40", Color::Indexed(0)),
            (Theme::Light, "48;5;0", Color::Indexed(0)),
            (Theme::Light, "48;5;235", Color::Indexed(235)),
            (Theme::Light, "48;2;30;30;30", Color::Rgb(30,30,30)),
            (Theme::Dark, "47", Color::Indexed(7)),
            (Theme::Dark, "107", Color::Indexed(15)),
            (Theme::Dark, "48;2;255;248;231", Color::Rgb(255,248,231)),
        ] {
            let mut t = Terminal::new(2, 8, 0);
            t.process(format!("\x1b[{sgr}mN\x1b[2mD\x1b[0m").as_bytes());
            let original = t.parser.screen().contents_formatted();
            for (selected_theme, primary) in [(theme, true), (theme, false), (Theme::Auto, true)] {
                let mut buf = Buffer::empty(Rect::new(0, 0, 8, 2));
                View(&t, selected_theme, primary).render(buf.area, &mut buf);
                for (x, faint) in [(0, false), (1, true)] {
                    let cell = buf.get(x, 0);
                    assert_eq!(cell.bg, bg, "preserve the input area's background");
                    if primary && selected_theme != Theme::Auto {
                        let ratio = contrast(luminance(contrast_rgb(cell.fg).unwrap()), luminance(contrast_rgb(bg).unwrap()));
                        let minimum = if faint { 3.0 } else { 3.5 };
                        assert!((minimum..minimum + 0.15).contains(&ratio), "{sgr}: {ratio}");
                        assert!(!cell.modifier.contains(Modifier::DIM));
                    } else {
                        assert_eq!(cell.fg, selected_theme.palette().text);
                        assert_eq!(cell.modifier.contains(Modifier::DIM), faint);
                    }
                }
            }
            assert_eq!(t.parser.screen().contents_formatted(), original);
        }
    }

    #[test]
    fn contrast_protection_is_scoped_and_preserves_reverse_selection_and_source() {
        use crate::theme::Theme;
        for theme in [Theme::Auto,Theme::Light,Theme::Dark] {
            let mut t = Terminal::new(3,20,100);
            let rgb = if theme == Theme::Dark {[35,40,50]} else {[235,235,235]};
            t.process(format!("\x1b[38;2;{};{};{}mN\x1b[2mD\x1b[22;7mI\x1b[0m",rgb[0],rgb[1],rgb[2]).as_bytes());
            let original = t.parser.screen().contents_formatted();
            for primary in [false,true] {
                let mut buf = Buffer::empty(Rect::new(0,0,20,3));
                View(&t,theme,primary).render(buf.area,&mut buf);
                let fg = Color::Rgb(rgb[0],rgb[1],rgb[2]);
                if primary && theme != Theme::Auto {
                    assert_ne!(buf.get(0,0).fg,fg);
                    assert_ne!(buf.get(1,0).fg,fg);
                    assert_ne!(buf.get(0,0).fg,buf.get(1,0).fg,"keep faint distinct");
                    assert!(!buf.get(1,0).modifier.contains(Modifier::DIM));
                } else {
                    assert_eq!(buf.get(0,0).fg,fg);
                    assert_eq!(buf.get(1,0).fg,fg);
                    assert!(buf.get(1,0).modifier.contains(Modifier::DIM));
                }
                assert_eq!(buf.get(2,0).fg,fg);
                assert!(buf.get(2,0).modifier.contains(Modifier::REVERSED));
                assert_eq!(buf.get(0,0).bg,theme.palette().background);
            }
            assert_eq!(t.parser.screen().contents_formatted(),original);
            t.select(0,0,true);t.select(0,1,false);
            let mut buf = Buffer::empty(Rect::new(0,0,20,3));
            View(&t,theme,true).render(buf.area,&mut buf);
            assert_eq!(buf.get(0,0).fg,theme.palette().text);
            assert_eq!(buf.get(0,0).bg,theme.palette().background);
            assert!(buf.get(0,0).modifier.contains(Modifier::REVERSED));
        }
        // An explicit background, rather than the theme label, controls correction.
        let mut t = Terminal::new(2,8,10);
        t.process(b"\x1b[48;2;240;240;240m\x1b[38;2;235;235;235mX");
        let mut buf = Buffer::empty(Rect::new(0,0,8,2));
        View(&t,Theme::Dark,true).render(buf.area,&mut buf);
        let c=buf.get(0,0);
        assert_eq!(c.bg,Color::Rgb(240,240,240));
        assert!(contrast(luminance(known_rgb(c.fg).unwrap()),luminance([240;3]))>=3.5);
    }

    #[test]
    fn application_keys_follow_cursor_mode_and_preserve_navigation_modifiers() {
        let mut t = Terminal::new(24, 80, 100);
        let key = |code, modifiers| KeyEvent::new(code, modifiers);
        assert_eq!(t.key(key(KeyCode::Down, KeyModifiers::NONE)), b"\x1b[B");
        t.process(b"\x1b[?1h");
        assert_eq!(t.key(key(KeyCode::Down, KeyModifiers::NONE)), b"\x1bOB");
        assert_eq!(t.key(key(KeyCode::Home, KeyModifiers::NONE)), b"\x1bOH");
        assert_eq!(t.key(key(KeyCode::Right, KeyModifiers::CONTROL)), b"\x1b[1;5C");
        assert_eq!(t.key(key(KeyCode::Left, KeyModifiers::SHIFT | KeyModifiers::ALT)), b"\x1b[1;4D");
        assert_eq!(t.key(key(KeyCode::PageUp, KeyModifiers::NONE)), b"\x1b[5~");
        assert_eq!(t.key(key(KeyCode::PageDown, KeyModifiers::CONTROL)), b"\x1b[6;5~");
        assert_eq!(t.key(key(KeyCode::Delete, KeyModifiers::SHIFT)), b"\x1b[3;2~");
        assert_eq!(t.key(key(KeyCode::F(1), KeyModifiers::CONTROL)), b"\x1b[1;5P");
        assert_eq!(t.key(key(KeyCode::F(6), KeyModifiers::ALT)), b"\x1b[17;3~");
        assert_eq!(t.key(key(KeyCode::Char('v'), KeyModifiers::CONTROL)), [22]);
        t.process(b"\x1b[?1l");
        assert_eq!(t.key(key(KeyCode::Down, KeyModifiers::NONE)), b"\x1b[B");
    }

    #[test]
    fn application_mouse_obeys_requested_tracking_and_encoding() {
        let mut t = Terminal::new(24, 80, 100);
        let mouse = |kind| MouseEvent { kind, column: 40, row: 8, modifiers: KeyModifiers::NONE };
        let down = mouse(MouseEventKind::Down(MouseButton::Right));
        assert!(t.mouse(down, 4, 7).is_empty());
        t.process(b"\x1b[?1002h\x1b[?1006h");
        assert_eq!(t.mouse(down, 4, 7), b"\x1b[<2;8;5M");
        assert_eq!(t.mouse(mouse(MouseEventKind::Up(MouseButton::Right)), 4, 7), b"\x1b[<2;8;5m");
        assert_eq!(t.mouse(mouse(MouseEventKind::Drag(MouseButton::Left)), 4, 7), b"\x1b[<32;8;5M");
        assert_eq!(t.mouse(mouse(MouseEventKind::ScrollUp), 4, 7), b"\x1b[<64;8;5M");
        let modified = MouseEvent { modifiers: KeyModifiers::SHIFT | KeyModifiers::CONTROL, ..down };
        assert_eq!(t.mouse(modified, 4, 7), b"\x1b[<22;8;5M");
        assert!(t.mouse(mouse(MouseEventKind::Moved), 4, 7).is_empty());
        t.process(b"\x1b[?1002l\x1b[?1000h\x1b[?1006l");
        assert!(t.mouse(mouse(MouseEventKind::Drag(MouseButton::Left)), 4, 7).is_empty());
        assert_eq!(t.mouse(down, 4, 7), b"\x1b[M\x22\x28\x25");
        assert_eq!(t.mouse(mouse(MouseEventKind::Up(MouseButton::Right)), 4, 7), b"\x1b[M\x23\x28\x25");
        assert!(t.mouse(down, 4, 223).is_empty());
        t.process(b"\x1b[?1005h");
        assert_eq!(t.mouse(down, 4, 223), "\x1b[M\"\u{100}%".as_bytes());
        t.process(b"\x1b[?1000l");
        assert!(t.mouse(down, 4, 7).is_empty());
    }

    #[test]
    fn history_pause_replays_geometry_before_the_corresponding_output() {
        let mut live = Terminal::new(4,12,100);
        let mut paused = Terminal::new(4,12,100);
        for t in [&mut live, &mut paused] { t.process(b"old screen"); }
        paused.paused = true;
        for t in [&mut live, &mut paused] {
            t.process(b"\r\nprevious");
            t.resize(3,8);
            t.process(b"\x1b[2J\x1b[Habcdefghijk\r\nREADY");
        }
        assert_eq!(paused.parser.screen().size(), (4,12));
        paused.bottom();
        assert_eq!(paused.parser.screen().size(), (3,8));
        assert_eq!(paused.parser.screen().contents(), live.parser.screen().contents());
        assert_eq!(paused.parser.screen().cursor_position(), live.parser.screen().cursor_position());
    }
    #[test]
    fn function_keys_remain_encodable_when_cam_shortcuts_are_disabled() {
        for (n, expected) in [(5,15),(6,17),(7,18),(8,19),(9,20),(10,21),(11,23),(12,24)] {
            assert_eq!(encode_key(KeyEvent::new(KeyCode::F(n),KeyModifiers::NONE)), format!("\x1b[{expected}~").into_bytes());
        }
        assert_eq!(encode_key(KeyEvent::new(KeyCode::Char('q'),KeyModifiers::CONTROL)), vec![17]);
        assert_eq!(encode_key(KeyEvent::new(KeyCode::Char('v'),KeyModifiers::CONTROL)), vec![22]);
    }
    #[test]
    fn theme_changes_default_terminal_colors_and_preserves_explicit_ansi_colors() {
        for theme in [crate::theme::Theme::Auto,crate::theme::Theme::Dark,crate::theme::Theme::Light] {
            let mut t = Terminal::new(3,20,100);
            t.process(b"default\x1b[31mR\x1b[38;2;12;34;56mC\x1b[0mX");
            let mut buffer = Buffer::empty(Rect::new(0,0,20,3));
            View(&t,theme,false).render(buffer.area,&mut buffer);
            assert_eq!(buffer.get(0,0).fg,theme.palette().text);
            assert_eq!(buffer.get(0,0).bg,theme.palette().background);
            assert_eq!(buffer.get(7,0).fg,Color::Indexed(1));
            assert_eq!(buffer.get(8,0).fg,Color::Rgb(12,34,56));
            assert_eq!(buffer.get(9,0).fg,theme.palette().text);
            t.select(0,0,true); t.select(0,3,false);
            View(&t,theme,false).render(buffer.area,&mut buffer);
            assert!(buffer.get(0,0).modifier.contains(Modifier::REVERSED));
            assert_eq!(t.selection_text(),"defa");
        }
    }
    #[test]
    fn faint_text_is_distinct_and_intensity_resets_preserve_colors() {
        for theme in [crate::theme::Theme::Auto, crate::theme::Theme::Dark, crate::theme::Theme::Light] {
            let mut t = Terminal::new(3, 20, 100);
            t.process(b"N\x1b[2mD\x1b[22mN\x1b[1mB\x1b[2mD\x1b[22mN\x1b[2;38;2;12;34;56mR\x1b[22mR\x1b[2mD\x1b[0mN");
            let mut buffer = Buffer::empty(Rect::new(0, 0, 20, 3));
            View(&t, theme, false).render(buffer.area, &mut buffer);
            for x in 0..10 {
                let themed_faint = theme != crate::theme::Theme::Auto && [1, 4].contains(&x);
                assert_eq!(buffer.get(x, 0).modifier.contains(Modifier::DIM), [1, 4, 6, 8].contains(&x) && !themed_faint, "{theme:?}: cell {x}");
                if themed_faint {
                    assert_eq!(buffer.get(x, 0).fg, theme.palette().hint);
                    assert_ne!(buffer.get(x, 0).fg, theme.palette().text);
                }
                assert_eq!(buffer.get(x, 0).modifier.contains(Modifier::BOLD), x == 3, "{theme:?}: cell {x}");
            }
            for x in [6, 7, 8] {
                assert_eq!(buffer.get(x, 0).fg, Color::Rgb(12, 34, 56));
            }
            assert_eq!(buffer.get(9, 0).fg, theme.palette().text);
        }
    }

    #[test]
    fn faint_text_survives_chunks_history_and_paused_output() {
        let mut t = Terminal::new(3, 20, 100);
        t.process(b"\x1b[");
        t.process(b"2mDIM\x1b[2");
        t.process(b"2mNORMAL\r\none\r\ntwo\r\nthree");
        t.scroll(1);
        let mut buffer = Buffer::empty(Rect::new(0, 0, 20, 3));
        View(&t, crate::theme::Theme::Auto, false).render(buffer.area, &mut buffer);
        assert_eq!(buffer.get(0, 0).symbol, "D");
        assert!(buffer.get(0, 0).modifier.contains(Modifier::DIM));
        assert!(!buffer.get(3, 0).modifier.contains(Modifier::DIM));
        t.process(b"\r\n\x1b[2mfaint\x1b[22mnormal");
        t.resize(3, 18);
        t.select(0, 0, true);
        t.select(0, 8, false);
        assert_eq!(t.selection_text(), "DIMNORMAL");
        t.bottom();
        let mut buffer = Buffer::empty(Rect::new(0, 0, 18, 3));
        View(&t, crate::theme::Theme::Auto, false).render(buffer.area, &mut buffer);
        assert_eq!(buffer.get(0, 2).symbol, "f");
        assert!(buffer.get(0, 2).modifier.contains(Modifier::DIM));
        assert!(!buffer.get(5, 2).modifier.contains(Modifier::DIM));
        t.process(b"\r\x1b[2KPLAIN");
        let mut buffer = Buffer::empty(Rect::new(0, 0, 18, 3));
        View(&t, crate::theme::Theme::Auto, false).render(buffer.area, &mut buffer);
        assert!(!buffer.get(0, 2).modifier.contains(Modifier::DIM));
    }

    #[test]
    fn clipboard_helpers_are_bounded_and_confirm_exit_status() {
        assert_eq!(
            clipboard_helper(
                "/bin/sh",
                &["-c", "printf clipboard"],
                None,
                Duration::from_secs(1)
            )
            .unwrap(),
            b"clipboard"
        );
        assert!(clipboard_helper("/bin/sleep", &["5"], None, Duration::from_millis(50)).is_err());
        assert!(clipboard_helper(
            "/bin/cat",
            &[],
            Some(&vec![b'x'; 65536]),
            Duration::from_secs(1)
        )
        .is_ok());
    }
    #[test]
    fn utf8_and_escape_chunks_keep_colors() {
        let mut t = Terminal::new(4, 20, 100);
        t.process(b"\x1b[3");
        t.process(b"1m\xe4\xb8");
        t.process(b"\xad\xe6\x96\x87");
        assert!(t.parser.screen().contents().contains("中文"));
        assert_eq!(
            t.parser.screen().cell(0, 0).unwrap().fgcolor(),
            vt100::Color::Idx(1)
        );
    }
    #[test]
    fn selecting_the_second_half_of_wide_text_keeps_whole_characters() {
        let mut t = Terminal::new(3, 20, 100);
        t.process("中文".as_bytes());
        t.select(0, 1, true);
        t.select(0, 3, false);
        assert_eq!(t.selection_text(), "中文");
    }
    #[test]
    fn reaching_bottom_resumes_live_output() {
        let mut t = Terminal::new(3, 10, 100);
        t.process(b"one\r\ntwo\r\nthree\r\nfour");
        t.scroll(1);
        t.process(b"\r\nfive");
        t.scroll(-100);
        assert!(!t.paused);
        assert!(t.parser.screen().contents().contains("five"));
    }
    #[test]
    fn history_and_selection_do_not_move_when_output_arrives() {
        let mut t = Terminal::new(3, 10, 100);
        t.process(b"one\r\ntwo\r\nthree\r\nfour");
        t.scroll(1);
        t.select(0, 0, true);
        t.select(1, 2, false);
        let before = t.selection_text();
        t.process(b"\r\nfive\r\nsix");
        assert_eq!(t.selection_text(), before);
        let mut buffer = Buffer::empty(Rect::new(0, 0, 10, 3));
        View(&t, crate::theme::Theme::Dark, false).render(buffer.area, &mut buffer);
        assert!(buffer.get(0, 0).modifier.contains(Modifier::REVERSED));
        assert!(!buffer.get(9, 2).modifier.contains(Modifier::REVERSED));
        t.bottom();
        assert!(t.parser.screen().contents().contains("six"));
    }
    #[test]
    fn paste_never_appends_enter_and_alt_screen_is_preserved() {
        let mut t = Terminal::new(3, 10, 100);
        assert_eq!(t.paste("abc").unwrap(), b"abc");
        assert!(t.paste("a\nb").is_err());
        t.process(b"\x1b[?2004h\x1b[?1049h");
        assert!(t.parser.screen().alternate_screen());
        assert_eq!(t.paste("a\nb").unwrap(), b"\x1b[200~a\nb\x1b[201~");
        t.process(b"\x1b[?1049l");
        assert!(!t.parser.screen().alternate_screen());
    }
}
