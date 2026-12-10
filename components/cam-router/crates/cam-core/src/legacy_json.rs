//! Python json.dumps(sort_keys=True) compatibility for status cache hashes.
//! JSON presentation can use serde; the public status hash must also retain
//! Python's spaces, ASCII escaping and shortest-float exponent spelling.
use serde_json::Value;
use std::fmt::Write;

pub fn encode(value: &impl serde::Serialize) -> String {
    let value = cam_json::UnixValue::from_serialize(value).expect("JSON value");
    let mut output = String::new();
    write_unix_value(&value, &mut output);
    output
}
/// Python's sorted JSON with ensure_ascii=False, used by existing SDK digests.
pub fn encode_unicode(value: &Value) -> String {
    fn render(v: &Value, out: &mut String) {
        match v {
            Value::String(s) => out.push_str(&serde_json::to_string(s).unwrap()),
            Value::Array(values) => {
                out.push('[');
                for (i, v) in values.iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    render(v, out);
                }
                out.push(']');
            }
            Value::Object(values) => {
                out.push('{');
                let mut rows = values.iter().collect::<Vec<_>>();
                rows.sort_by_key(|(k, _)| *k);
                for (i, (k, v)) in rows.into_iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    out.push_str(&serde_json::to_string(k).unwrap());
                    out.push_str(": ");
                    render(v, out);
                }
                out.push('}');
            }
            _ => write_value(v, out),
        }
    }
    let mut out = String::new();
    render(value, &mut out);
    out
}

/// json.dumps(indent=2, sort_keys=True), used by the archive agent snapshot.
pub fn pretty_sorted(value: &impl serde::Serialize) -> String {
    use cam_json::{UnixText, UnixValue as V};
    fn render(value: &V, depth: usize, output: &mut String) {
        let (open, close, entries): (char, char, Vec<(Option<&UnixText>, &V)>) = match value {
            V::Array(values) => ('[', ']', values.iter().map(|v| (None, v)).collect()),
            V::Object(values) => ('{', '}', values.iter().map(|(k, v)| (Some(k), v)).collect()),
            _ => {
                write_unix_value(value, output);
                return;
            }
        };
        output.push(open);
        if !entries.is_empty() {
            output.push('\n');
            for (index, (key, value)) in entries.iter().enumerate() {
                output.push_str(&"  ".repeat(depth + 1));
                if let Some(key) = key {
                    write_unix_string(key, output);
                    output.push_str(": ");
                }
                render(value, depth + 1, output);
                if index + 1 < entries.len() {
                    output.push(',');
                }
                output.push('\n');
            }
            output.push_str(&"  ".repeat(depth));
        }
        output.push(close);
    }
    let value = cam_json::UnixValue::from_serialize(value).expect("JSON value");
    let mut output = String::new();
    render(&value, 0, &mut output);
    output
}

use serde::{
    de::{MapAccess, Visitor},
    Deserialize, Deserializer,
};
use serde_json::value::RawValue;
struct Pairs<'a>(Vec<(String, &'a RawValue)>);
impl<'de> Deserialize<'de> for Pairs<'de> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Ordered;
        impl<'de> Visitor<'de> for Ordered {
            type Value = Pairs<'de>;
            fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str("JSON object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut rows = Vec::new();
                while let Some(key) = map.next_key::<String>()? {
                    rows.push((key, map.next_value::<&'de RawValue>()?));
                }
                Ok(Pairs(rows))
            }
        }
        deserializer.deserialize_map(Ordered)
    }
}
pub(crate) fn raw_at<'a>(bytes: &'a [u8], path: &[&str]) -> Option<&'a RawValue> {
    let mut current = serde_json::from_slice::<&RawValue>(bytes).ok()?;
    for name in path {
        current = serde_json::from_str::<Pairs<'_>>(current.get())
            .ok()?
            .0
            .into_iter()
            .rev()
            .find(|(key, _)| key == name)?
            .1;
    }
    Some(current)
}
pub(crate) fn ordered_keys(bytes: &[u8], path: &[&str]) -> Vec<String> {
    let read = || -> Option<Vec<String>> {
        let current = raw_at(bytes, path)?;
        let mut names = Vec::new();
        for (name, _) in serde_json::from_str::<Pairs<'_>>(current.get()).ok()?.0 {
            if !names.contains(&name) {
                names.push(name);
            }
        }
        Some(names)
    };
    read().unwrap_or_default()
}

pub fn status_hash(value: &impl serde::Serialize) -> String {
    format!("{:x}", md5::compute(encode(value)))[..8].into()
}

fn write_value(value: &Value, output: &mut String) {
    match value {
        Value::Null => output.push_str("null"),
        Value::Bool(true) => output.push_str("true"),
        Value::Bool(false) => output.push_str("false"),
        Value::String(value) => write_string(value, output),
        Value::Number(value) => {
            let text = value.to_string();
            if text.contains(['.', 'e', 'E']) {
                output.push_str(&python_float(text.parse().unwrap_or(f64::INFINITY)));
            } else {
                output.push_str(if text == "-0" { "0" } else { &text });
            }
        }
        Value::Array(values) => {
            output.push('[');
            for (index, value) in values.iter().enumerate() {
                if index != 0 {
                    output.push_str(", ");
                }
                write_value(value, output);
            }
            output.push(']');
        }
        Value::Object(values) => {
            output.push('{');
            let mut sorted: Vec<_> = values.iter().collect();
            sorted.sort_by_key(|(key, _)| *key);
            for (index, (key, value)) in sorted.into_iter().enumerate() {
                if index != 0 {
                    output.push_str(", ");
                }
                write_string(key, output);
                output.push_str(": ");
                write_value(value, output);
            }
            output.push('}');
        }
    }
}

fn write_string(value: &str, output: &mut String) {
    output.push('"');
    for character in value.chars() {
        match character {
            '"' => output.push_str("\\\""),
            '\\' => output.push_str("\\\\"),
            '\n' => output.push_str("\\n"),
            '\r' => output.push_str("\\r"),
            '\t' => output.push_str("\\t"),
            '\u{8}' => output.push_str("\\b"),
            '\u{c}' => output.push_str("\\f"),
            c if (' '..='~').contains(&c) => output.push(c),
            c => {
                let mut buffer = [0u16; 2];
                for unit in c.encode_utf16(&mut buffer) {
                    write!(output, "\\u{unit:04x}").unwrap();
                }
            }
        }
    }
    output.push('"');
}

fn python_float(value: f64) -> String {
    if value.is_nan() {
        return "NaN".into();
    }
    if value.is_infinite() {
        return if value.is_sign_negative() {
            "-Infinity"
        } else {
            "Infinity"
        }
        .into();
    }
    if value == 0.0 {
        return if value.is_sign_negative() {
            "-0.0"
        } else {
            "0.0"
        }
        .into();
    }
    let sign = if value.is_sign_negative() { "-" } else { "" };
    let text = serde_json::Number::from_f64(value.abs())
        .unwrap()
        .to_string();
    let (mantissa, exponent) = text
        .split_once(['e', 'E'])
        .map(|(m, e)| (m, e.parse::<i32>().unwrap()))
        .unwrap_or((&text, 0));
    let decimal = mantissa.find('.').unwrap_or(mantissa.len()) as i32;
    let digits: String = mantissa.chars().filter(|c| *c != '.').collect();
    let leading = digits.len() - digits.trim_start_matches('0').len();
    let digits = digits.trim_start_matches('0').trim_end_matches('0');
    let exponent = decimal + exponent - leading as i32 - 1;
    if !(-4..16).contains(&exponent) {
        let mut mantissa = digits[..1].to_owned();
        if digits.len() > 1 {
            mantissa.push('.');
            mantissa.push_str(&digits[1..]);
        }
        format!(
            "{sign}{mantissa}e{}{:02}",
            if exponent < 0 { '-' } else { '+' },
            exponent.unsigned_abs()
        )
    } else if exponent < 0 {
        format!("{sign}0.{}{digits}", "0".repeat((-exponent - 1) as usize))
    } else {
        let position = exponent as usize + 1;
        if position >= digits.len() {
            format!("{sign}{digits}{}.0", "0".repeat(position - digits.len()))
        } else {
            format!("{sign}{}.{}", &digits[..position], &digits[position..])
        }
    }
}

fn write_unix_value(value: &cam_json::UnixValue, output: &mut String) {
    use cam_json::UnixValue as V;
    match value {
        V::Null => output.push_str("null"),
        V::Bool(v) => output.push_str(if *v { "true" } else { "false" }),
        V::Number(n) => write_value(&Value::Number(n.clone()), output),
        V::String(v) => write_unix_string(v, output),
        V::Array(items) => {
            output.push('[');
            for (i, v) in items.iter().enumerate() {
                if i > 0 {
                    output.push_str(", ");
                }
                write_unix_value(v, output);
            }
            output.push(']');
        }
        V::Object(fields) => {
            output.push('{');
            for (i, (k, v)) in fields.iter().enumerate() {
                if i > 0 {
                    output.push_str(", ");
                }
                write_unix_string(k, output);
                output.push_str(": ");
                write_unix_value(v, output);
            }
            output.push('}');
        }
    }
}

fn write_unix_string(value: &cam_json::UnixText, output: &mut String) {
    // to_json has already escaped quotes, controls and lone surrogates.
    // Escape only remaining Unicode scalar values for Python ensure_ascii.
    for ch in value.to_json().chars() {
        if ch.is_ascii() && ch != '\u{7f}' {
            output.push(ch);
        } else {
            for unit in ch.encode_utf16(&mut [0u16; 2]) {
                write!(output, "\\u{unit:04x}").unwrap();
            }
        }
    }
}
