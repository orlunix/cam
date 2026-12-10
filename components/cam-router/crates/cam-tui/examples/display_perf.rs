//! Opt-in renderer measurement: cargo run --release -p cam-tui --example display_perf.
//! Compares the same populated VT screen with primary-pane contrast on/off.
use cam_tui::{terminal::{Terminal, View}, theme::Theme};
use ratatui::{buffer::Buffer, layout::Rect, widgets::Widget};
use std::{hint::black_box, time::Instant};

fn main() {
    let samples = std::env::args().nth(1).and_then(|s| s.parse::<usize>().ok()).unwrap_or(300).max(10);
    let mut results = Vec::new();
    for (cols, rows) in [(160, 45), (240, 70), (320, 90)] {
        for pattern in ["plain", "mixed", "ansi", "input"] {
            let mut model = Terminal::new(rows, cols, 0);
            let mut input = String::new();
            for y in 0..rows {
                input.push_str(&format!("\x1b[{};1H", y + 1));
                let styles = if pattern == "input" {
                    ["\x1b[0;40m", "\x1b[0;2;40m", "\x1b[0;48;5;235m", "\x1b[0;2;48;5;235m", "\x1b[0;37;40m", "\x1b[0m"]
                } else if pattern == "ansi" {
                    ["\x1b[0m", "\x1b[0;37m", "\x1b[0;2;37m", "\x1b[0;97m", "\x1b[0;2;97m", "\x1b[0;32m"]
                } else {
                    ["\x1b[0m", "\x1b[0;38;2;235;235;235m", "\x1b[0;2;38;2;235;235;235m",
                     "\x1b[0;38;5;245m", "\x1b[0;38;2;200;235;200m", "\x1b[0;38;2;120;120;120m"]
                };
                let mut x = 0;
                while x < cols {
                    let text = "/home/user/src/module.rs ";
                    input.push_str(if pattern == "plain" { styles[0] } else { styles[((x / 28 + y) as usize) % styles.len()] });
                    let n = (cols - x).min(text.len() as u16) as usize;
                    input.push_str(&text[..n]); x += n as u16;
                }
            }
            model.process(input.as_bytes());
            let area = Rect::new(0, 0, cols, rows);
            let modes = [(Theme::Auto, false), (Theme::Auto, true), (Theme::Light, false),
                         (Theme::Light, true), (Theme::Dark, false), (Theme::Dark, true)];
            let mut buffers: Vec<_> = modes.iter().map(|_| Buffer::empty(area)).collect();
            let mut times: Vec<Vec<f64>> = modes.iter().map(|_| Vec::new()).collect();
            for round in 0..samples + 30 {
                for offset in 0..modes.len() {
                    let i = (round + offset) % modes.len();
                    let (theme, guard) = modes[i];
                    let start = Instant::now();
                    View(black_box(&model), theme, guard).render(area, black_box(&mut buffers[i]));
                    black_box(&buffers[i]);
                    if round >= 30 { times[i].push(start.elapsed().as_secs_f64() * 1e6); }
                }
            }
            for (i, (theme, guard)) in modes.into_iter().enumerate() {
                times[i].sort_by(f64::total_cmp);
                let pct = |q: f64| times[i][((times[i].len() - 1) as f64 * q).round() as usize];
                results.push(serde_json::json!({"cols":cols,"rows":rows,"pattern":pattern,
                    "theme":format!("{theme:?}"),"contrast":guard,"samples":samples,
                    "median_us":pct(0.5),"p95_us":pct(0.95)}));
            }
        }
    }
    println!("{}", serde_json::to_string_pretty(&results).unwrap());
}
