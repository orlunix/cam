//! State retains arbitrary numbers and literal keys. Version-one wire decoding
//! retains the old IEEE number semantics; forwarding retains the original bytes.
//! Never deserialize an untrusted object directly into an arbitrary-precision
//! serde_json::Value: its reserved number-token key can turn an object into a
//! number. RawValue gives the syntax parser a separate object/string boundary.
use serde::{
    ser::{SerializeMap, SerializeSeq},
    Serialize, Serializer,
};
use serde_json::{value::RawValue, Map, Number, Value};

mod macros;
mod unix_path;
pub use unix_path::UnixPath;
mod unix_text;
pub use unix_text::UnixText;
mod unix_value;
pub use unix_value::UnixValue;

fn invalid(message: &str) -> serde_json::Error {
    <serde_json::Error as serde::de::Error>::custom(message)
}

#[derive(Clone, Copy)]
enum Mode {
    State,
    WireV1,
}

pub fn parse(bytes: &[u8]) -> serde_json::Result<Value> {
    decode(bytes, Mode::State)
}
pub fn parse_wire(bytes: &[u8]) -> serde_json::Result<Value> {
    decode(bytes, Mode::WireV1)
}
fn decode(bytes: &[u8], mode: Mode) -> serde_json::Result<Value> {
    let raw: &RawValue = serde_json::from_slice(bytes)?;
    value(raw, mode, 0)
}
fn value(raw: &RawValue, mode: Mode, depth: usize) -> serde_json::Result<Value> {
    if depth >= 128 {
        return Err(invalid("recursion limit exceeded"));
    }
    let text = raw.get();
    match text.as_bytes()[0] {
        b'{' => {
            let fields: std::collections::BTreeMap<String, &RawValue> = serde_json::from_str(text)?;
            let mut result = Map::new();
            for (key, raw) in fields {
                result.insert(key, value(raw, mode, depth + 1)?);
            }
            Ok(Value::Object(result))
        }
        b'[' => {
            let items: Vec<&RawValue> = serde_json::from_str(text)?;
            Ok(Value::Array(
                items
                    .iter()
                    .map(|raw| value(raw, mode, depth + 1))
                    .collect::<serde_json::Result<_>>()?,
            ))
        }
        b'-' | b'0'..=b'9' => {
            let number: Number = serde_json::from_str(text)?;
            if matches!(mode, Mode::State) {
                return Ok(Value::Number(number));
            }
            let integer = !text.contains(['.', 'e', 'E']);
            if integer && text != "-0" {
                if let Some(value) = number.as_i64() {
                    return Ok(Value::from(value));
                }
                if let Some(value) = number.as_u64() {
                    return Ok(Value::from(value));
                }
            }
            // Typed f64 deserialization follows serde_json's original numeric
            // parser, including its rounding. Number::as_f64 uses a different
            // parser under arbitrary_precision and is not a v1 decoder.
            let float: f64 = serde_json::from_str(text)?;
            Number::from_f64(float)
                .map(Value::Number)
                .ok_or_else(|| invalid("number out of range"))
        }
        _ => serde_json::from_str(text),
    }
}

/// Serialize already-decoded v1 numbers like the original serde_json build.
/// Decimal lexical spellings disappear during parse_wire, so equivalent
/// envelopes have the same digest across old/new servers. State uses ordinary
/// serialization and never applies this intentionally lossy wire-v1 policy.
pub fn wire_bytes(value: &Value) -> serde_json::Result<Vec<u8>> {
    serde_json::to_vec(&Wire(value))
}
struct Wire<'a>(&'a Value);
impl Serialize for Wire<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self.0 {
            Value::Object(fields) => {
                let mut map = serializer.serialize_map(Some(fields.len()))?;
                for (key, value) in fields {
                    map.serialize_entry(key, &Wire(value))?;
                }
                map.end()
            }
            Value::Array(items) => {
                let mut array = serializer.serialize_seq(Some(items.len()))?;
                for value in items {
                    array.serialize_element(&Wire(value))?;
                }
                array.end()
            }
            Value::Number(number) => {
                let text = number.to_string();
                if !text.contains(['.', 'e', 'E']) && text != "-0" {
                    if let Some(n) = number.as_i64() {
                        return serializer.serialize_i64(n);
                    }
                    if let Some(n) = number.as_u64() {
                        return serializer.serialize_u64(n);
                    }
                }
                let float = number
                    .as_f64()
                    .ok_or_else(|| serde::ser::Error::custom("number out of range"))?;
                serializer.serialize_f64(float)
            }
            value => value.serialize(serializer),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn state_keeps_literal_reserved_objects_and_unknown_large_integers() {
        let raw=br#"{"nested":{"$serde_json::private::Number":"not a number"},"n":1234567890123456789012345678901234567890,"raw":{"$serde_json::private::RawValue":"null"}}"#;
        let value = parse(raw).unwrap();
        assert!(value["nested"].is_object());
        assert_eq!(
            value["nested"]["$serde_json::private::Number"],
            "not a number"
        );
        assert_eq!(
            value["n"].to_string(),
            "1234567890123456789012345678901234567890"
        );
        assert_eq!(parse(&serde_json::to_vec(&value).unwrap()).unwrap(), value);
    }
    #[test]
    fn wire_normalizes_lexical_floats_without_changing_literal_objects() {
        let a =
            parse_wire(br#"{"x":1.00,"y":-0,"object":{"$serde_json::private::Number":"1.00"}}"#)
                .unwrap();
        let b =
            parse_wire(br#"{"x":1e0,"y":-0.0,"object":{"$serde_json::private::Number":"1.00"}}"#)
                .unwrap();
        assert_eq!(wire_bytes(&a).unwrap(), wire_bytes(&b).unwrap());
        assert!(a["object"].is_object());
        assert!(parse_wire(br#"{"x":1e400}"#).is_err());
        assert!(parse(br#"{"x":1e400}"#).is_ok());
    }
}
