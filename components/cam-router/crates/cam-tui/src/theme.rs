//! UI-only preferences; older Client daemons never need to parse this file.
use cam_protocol::Result;
use ratatui::style::Color;
use serde::{Deserialize, Serialize};
use std::path::Path;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Theme {
    #[default]
    Auto,
    Dark,
    Light,
}

#[derive(Clone, Copy)]
pub struct Palette {
    pub background: Color,
    pub panel: Color,
    pub text: Color,
    pub muted: Color,
    pub hint: Color,
    pub accent: Color,
    pub on_accent: Color,
    pub key: Color,
    pub warning: Color,
    pub error: Color,
    pub selected: Color,
    pub input: Color,
    pub chat_input: Color,
    pub own_message: Color,
    pub other_message: Color,
}

impl Theme {
    pub fn label(self) -> &'static str {
        match self {
            Self::Auto => "Auto",
            Self::Dark => "Dark",
            Self::Light => "Light",
        }
    }

    pub fn palette(self) -> Palette {
        match self {
            Self::Auto => Palette {
                background: Color::Reset,
                panel: Color::Reset,
                text: Color::Reset,
                muted: Color::Reset,
                hint: Color::DarkGray,
                accent: Color::Cyan,
                on_accent: Color::Black,
                key: Color::Cyan,
                warning: Color::Yellow,
                error: Color::Red,
                selected: Color::Reset,
                input: Color::Reset,
                chat_input: Color::Reset,
                own_message: Color::Reset,
                other_message: Color::Reset,
            },
            Self::Dark => Palette {
                background: Color::Rgb(30, 30, 30),
                panel: Color::Rgb(37, 37, 38),
                text: Color::Rgb(224, 230, 240),
                muted: Color::Rgb(156, 167, 187),
                hint: Color::Rgb(175, 175, 175),
                accent: Color::Rgb(115, 211, 190),
                on_accent: Color::Rgb(0, 0, 0),
                key: Color::Rgb(138, 217, 232),
                warning: Color::Rgb(228, 201, 124),
                error: Color::Rgb(248, 148, 148),
                selected: Color::Rgb(38, 53, 62),
                input: Color::Rgb(36, 43, 55),
                chat_input: Color::Rgb(45, 62, 71),
                own_message: Color::Rgb(28, 48, 41),
                other_message: Color::Rgb(28, 46, 72),
            },
            Self::Light => Palette {
                background: Color::Rgb(255, 248, 231),
                panel: Color::Rgb(246, 239, 221),
                text: Color::Rgb(28, 35, 45),
                muted: Color::Rgb(78, 87, 102),
                hint: Color::Rgb(88, 99, 115),
                accent: Color::Rgb(0, 103, 86),
                on_accent: Color::Rgb(255, 255, 255),
                key: Color::Rgb(0, 95, 130),
                warning: Color::Rgb(135, 88, 0),
                error: Color::Rgb(177, 40, 56),
                selected: Color::Rgb(229, 228, 205),
                input: Color::Rgb(241, 234, 216),
                chat_input: Color::Rgb(235, 229, 206),
                own_message: Color::Rgb(225, 242, 232),
                other_message: Color::Rgb(225, 235, 249),
            },
        }
    }
}

#[derive(Serialize, Deserialize)]
#[serde(default)]
pub struct Preferences {
    pub theme: Theme,
    pub keyboard_shortcuts: bool,
}

impl Default for Preferences {
    fn default() -> Self {
        Self { theme: Theme::Auto, keyboard_shortcuts: true }
    }
}

impl Preferences {
    pub fn load(path: &Path) -> Result<Self> {
        if !path.try_exists()? {
            return Ok(Self::default());
        }
        Ok(serde_json::from_slice(&cam_server::config::private_read(path)?)?)
    }

    pub fn save(&self, path: &Path) -> Result<()> {
        // Retain preferences written by newer clients or optional UI features.
        let mut value: serde_json::Value = if path.try_exists()? {
            serde_json::from_slice(&cam_server::config::private_read(path)?)?
        } else { serde_json::json!({}) };
        let object = value.as_object_mut().ok_or_else(|| cam_protocol::error("UI preferences must be a JSON object"))?;
        object.insert("theme".into(), serde_json::to_value(self.theme)?);
        object.insert("keyboard_shortcuts".into(), serde_json::json!(self.keyboard_shortcuts));
        crate::config::save_json(path, &value)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn preference_is_private_and_does_not_change_legacy_client_configuration() {
        let dir = std::env::temp_dir().join(format!("cam-theme-{}", cam_protocol::id()));
        cam_server::config::private_dir(&dir, true).unwrap();
        let path = dir.join("ui-preferences.json");
        assert_eq!(Preferences::load(&path).unwrap().theme, Theme::Auto);
        assert!(!path.exists());
        let config = crate::config::Config { runtime_dir: dir.clone(), ..Default::default() };
        let client_path = dir.join("client.json");
        config.save(&client_path).unwrap();
        let before = std::fs::read(&client_path).unwrap();
        Preferences { theme: Theme::Light, ..Default::default() }.save(&path).unwrap();
        assert_eq!(Preferences::load(&path).unwrap().theme, Theme::Light);
        assert_eq!(std::fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        assert_eq!(std::fs::read(&client_path).unwrap(), before);
        assert_eq!(crate::config::Config::load(&client_path).unwrap().runtime_dir, dir);
        std::fs::write(&path, br#"{"theme":"invalid"}"#).unwrap();
        assert!(Preferences::load(&path).is_err());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn old_preferences_enable_shortcuts_and_updates_preserve_other_fields() {
        let dir = std::env::temp_dir().join(format!("cam-shortcuts-{}", cam_protocol::id()));
        let path = dir.join("ui-preferences.json");
        assert!(Preferences::load(&path).unwrap().keyboard_shortcuts);
        crate::config::save_json(&path, &serde_json::json!({"theme":"light","future_setting":42})).unwrap();
        let mut preferences = Preferences::load(&path).unwrap();
        assert!(preferences.keyboard_shortcuts);
        preferences.keyboard_shortcuts = false;
        preferences.save(&path).unwrap();
        let saved: serde_json::Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        assert_eq!(saved["future_setting"], 42);
        assert_eq!(saved["theme"], "light");
        assert_eq!(saved["keyboard_shortcuts"], false);
        assert_eq!(std::fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn both_palettes_keep_all_chrome_text_readable_on_every_surface() {
        fn luminance(color: Color) -> f64 {
            let Color::Rgb(r,g,b) = color else { panic!("chrome colors must use explicit RGB") };
            let channel = |c: u8| {
                let v = c as f64 / 255.0;
                if v <= 0.04045 { v / 12.92 } else { ((v + 0.055) / 1.055).powf(2.4) }
            };
            0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)
        }
        let contrast = |fg: Color, bg: Color| {
            let (a,b) = (luminance(fg),luminance(bg));
            (a.max(b)+0.05)/(a.min(b)+0.05)
        };
        for theme in [Theme::Dark,Theme::Light] {
            let p = theme.palette();
            for bg in [p.background,p.panel,p.selected,p.input,p.chat_input,p.own_message,p.other_message] {
                for fg in [p.text,p.muted,p.hint,p.accent,p.key,p.warning,p.error] {
                    assert!(contrast(fg,bg) >= 4.5, "{theme:?}: unreadable {fg:?} on {bg:?}");
                }
            }
            assert!(contrast(p.on_accent,p.accent) >= 4.5);
        }
    }
}
