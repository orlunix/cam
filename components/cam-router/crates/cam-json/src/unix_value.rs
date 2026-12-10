//! Lossless JSON data for Unix-facing state. Unlike serde_json::Value, string
//! values and object keys can retain Python's surrogateescaped filesystem bytes.
use crate::UnixText;
use serde::{
    ser::{SerializeMap, SerializeSeq},
    Deserialize, Deserializer, Serialize, Serializer,
};
use serde_json::{value::RawValue, Number, Value};
use std::collections::BTreeMap;

#[derive(Clone, Debug, PartialEq)]
pub enum UnixValue {
    Null,
    Bool(bool),
    Number(Number),
    String(UnixText),
    Array(Vec<UnixValue>),
    Object(BTreeMap<UnixText, UnixValue>),
}

fn invalid(message: &str) -> serde_json::Error {
    <serde_json::Error as serde::de::Error>::custom(message)
}

impl UnixValue {
    pub fn as_object(&self) -> Option<&BTreeMap<UnixText, Self>> {
        if let Self::Object(value) = self {
            Some(value)
        } else {
            None
        }
    }
    pub fn as_object_mut(&mut self) -> Option<&mut BTreeMap<UnixText, Self>> {
        if let Self::Object(value) = self {
            Some(value)
        } else {
            None
        }
    }
    pub fn as_array(&self) -> Option<&Vec<Self>> {
        if let Self::Array(value) = self {
            Some(value)
        } else {
            None
        }
    }
    pub fn as_array_mut(&mut self) -> Option<&mut Vec<Self>> {
        if let Self::Array(value) = self {
            Some(value)
        } else {
            None
        }
    }
    pub fn as_bool(&self) -> Option<bool> {
        if let Self::Bool(value) = self {
            Some(*value)
        } else {
            None
        }
    }
    pub fn as_i64(&self) -> Option<i64> {
        if let Self::Number(value) = self {
            value.as_i64()
        } else {
            None
        }
    }
    pub fn as_u64(&self) -> Option<u64> {
        if let Self::Number(value) = self {
            value.as_u64()
        } else {
            None
        }
    }
    pub fn as_f64(&self) -> Option<f64> {
        if let Self::Number(value) = self {
            value.as_f64()
        } else {
            None
        }
    }
    pub fn is_null(&self) -> bool {
        matches!(self, Self::Null)
    }
    pub fn is_object(&self) -> bool {
        matches!(self, Self::Object(_))
    }
    pub fn is_array(&self) -> bool {
        matches!(self, Self::Array(_))
    }
    pub fn is_string(&self) -> bool {
        matches!(self, Self::String(_))
    }
    pub fn is_number(&self) -> bool {
        matches!(self, Self::Number(_))
    }
    pub fn is_boolean(&self) -> bool {
        matches!(self, Self::Bool(_))
    }
    pub fn take(&mut self) -> Self {
        std::mem::take(self)
    }
    pub fn get_mut(&mut self, key: &str) -> Option<&mut Self> {
        self.as_object_mut()?.get_mut(key.as_bytes())
    }
    pub fn from_serialize(value: &impl Serialize) -> serde_json::Result<Self> {
        Self::parse(&serde_json::to_vec(value)?)
    }
    pub fn into_typed<T: serde::de::DeserializeOwned>(self) -> serde_json::Result<T> {
        serde_json::from_slice(&serde_json::to_vec(&self)?)
    }
    pub fn parse(bytes: &[u8]) -> serde_json::Result<Self> {
        // Validate syntax before walking raw tokens. RawValue deliberately
        // does not require decoded strings to be representable by Rust str.
        let raw: &RawValue = serde_json::from_slice(bytes)?;
        decode(raw.get(), 0)
    }

    pub fn as_text(&self) -> Option<&UnixText> {
        match self {
            Self::String(text) => Some(text),
            _ => None,
        }
    }

    pub fn as_str(&self) -> Option<&str> {
        self.as_text().and_then(UnixText::as_str)
    }

    pub fn get(&self, key: &str) -> Option<&Self> {
        match self {
            Self::Object(fields) => fields.get(&UnixText::from(key)),
            _ => None,
        }
    }

    pub fn to_json(&self) -> String {
        let mut result = String::new();
        self.write(&mut result);
        result
    }

    fn write(&self, out: &mut String) {
        match self {
            Self::Null => out.push_str("null"),
            Self::Bool(value) => out.push_str(if *value { "true" } else { "false" }),
            Self::Number(value) => out.push_str(&value.to_string()),
            Self::String(value) => out.push_str(&value.to_json()),
            Self::Array(items) => {
                out.push('[');
                for (index, item) in items.iter().enumerate() {
                    if index > 0 {
                        out.push(',');
                    }
                    item.write(out);
                }
                out.push(']');
            }
            Self::Object(fields) => {
                out.push('{');
                for (index, (key, value)) in fields.iter().enumerate() {
                    if index > 0 {
                        out.push(',');
                    }
                    out.push_str(&key.to_json());
                    out.push(':');
                    value.write(out);
                }
                out.push('}');
            }
        }
    }

    /// Explicit bridge for APIs whose contract only accepts Unicode strings.
    /// A byte string must never silently turn into a replacement character.
    pub fn into_unicode(self) -> serde_json::Result<Value> {
        Ok(match self {
            Self::Null => Value::Null,
            Self::Bool(value) => Value::Bool(value),
            Self::Number(value) => Value::Number(value),
            Self::String(text) => Value::String(
                text.as_str()
                    .ok_or_else(|| invalid("JSON string contains a lone surrogate"))?
                    .to_owned(),
            ),
            Self::Array(items) => Value::Array(
                items
                    .into_iter()
                    .map(Self::into_unicode)
                    .collect::<serde_json::Result<_>>()?,
            ),
            Self::Object(fields) => {
                let mut result = serde_json::Map::new();
                for (key, value) in fields {
                    let key = key
                        .as_str()
                        .ok_or_else(|| invalid("JSON key contains a lone surrogate"))?;
                    result.insert(key.to_owned(), value.into_unicode()?);
                }
                Value::Object(result)
            }
        })
    }
}

impl Default for UnixValue {
    fn default() -> Self {
        Self::Null
    }
}
impl std::fmt::Display for UnixValue {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(&self.to_json())
    }
}
impl std::ops::Index<&str> for UnixValue {
    type Output = Self;
    fn index(&self, key: &str) -> &Self {
        static NULL: UnixValue = UnixValue::Null;
        self.get(key).unwrap_or(&NULL)
    }
}
impl std::ops::IndexMut<&str> for UnixValue {
    fn index_mut(&mut self, key: &str) -> &mut Self {
        if self.is_null() {
            *self = Self::Object(BTreeMap::new());
        }
        self.as_object_mut()
            .expect("JSON object required for string indexing")
            .entry(key.into())
            .or_default()
    }
}
impl std::ops::Index<usize> for UnixValue {
    type Output = Self;
    fn index(&self, index: usize) -> &Self {
        static NULL: UnixValue = UnixValue::Null;
        self.as_array()
            .and_then(|values| values.get(index))
            .unwrap_or(&NULL)
    }
}
impl std::ops::IndexMut<usize> for UnixValue {
    fn index_mut(&mut self, index: usize) -> &mut Self {
        &mut self
            .as_array_mut()
            .expect("JSON array required for numeric indexing")[index]
    }
}
impl From<UnixText> for UnixValue {
    fn from(value: UnixText) -> Self {
        Self::String(value)
    }
}
impl From<String> for UnixValue {
    fn from(value: String) -> Self {
        Self::String(value.into())
    }
}
impl From<&str> for UnixValue {
    fn from(value: &str) -> Self {
        Self::String(value.into())
    }
}
impl From<bool> for UnixValue {
    fn from(value: bool) -> Self {
        Self::Bool(value)
    }
}
impl PartialEq<Value> for UnixValue {
    fn eq(&self, value: &Value) -> bool {
        self == &Self::from(value.clone())
    }
}
impl PartialEq<UnixValue> for Value {
    fn eq(&self, value: &UnixValue) -> bool {
        value == self
    }
}
impl PartialEq<str> for UnixValue {
    fn eq(&self, value: &str) -> bool {
        self.as_str() == Some(value)
    }
}
impl PartialEq<&str> for UnixValue {
    fn eq(&self, value: &&str) -> bool {
        self.as_str() == Some(*value)
    }
}
impl PartialEq<String> for UnixValue {
    fn eq(&self, value: &String) -> bool {
        self.as_str() == Some(value.as_str())
    }
}
impl PartialEq<bool> for UnixValue {
    fn eq(&self, value: &bool) -> bool {
        self.as_bool() == Some(*value)
    }
}

impl From<Value> for UnixValue {
    fn from(value: Value) -> Self {
        match value {
            Value::Null => Self::Null,
            Value::Bool(value) => Self::Bool(value),
            Value::Number(value) => Self::Number(value),
            Value::String(value) => Self::String(value.into()),
            Value::Array(items) => Self::Array(items.into_iter().map(Self::from).collect()),
            Value::Object(fields) => Self::Object(
                fields
                    .into_iter()
                    .map(|(key, value)| (key.into(), value.into()))
                    .collect(),
            ),
        }
    }
}

fn whitespace(text: &str, at: &mut usize) {
    while text
        .as_bytes()
        .get(*at)
        .map(|b| b.is_ascii_whitespace())
        .unwrap_or(false)
    {
        *at += 1;
    }
}

fn token<'a>(text: &'a str, at: &mut usize) -> serde_json::Result<&'a str> {
    whitespace(text, at);
    let mut stream = serde_json::Deserializer::from_str(&text[*at..]).into_iter::<&RawValue>();
    let raw = stream
        .next()
        .ok_or_else(|| invalid("expected JSON value"))??;
    *at += stream.byte_offset();
    Ok(raw.get())
}

fn decode(text: &str, depth: usize) -> serde_json::Result<UnixValue> {
    if depth >= 128 {
        return Err(invalid("recursion limit exceeded"));
    }
    Ok(match text.as_bytes()[0] {
        b'"' => UnixValue::String(UnixText::from_json_token(text)?),
        b'{' => {
            let mut fields = BTreeMap::new();
            let mut at = 1;
            whitespace(text, &mut at);
            while text.as_bytes()[at] != b'}' {
                let key = UnixText::from_json_token(token(text, &mut at)?)?;
                whitespace(text, &mut at);
                if text.as_bytes()[at] != b':' {
                    return Err(invalid("expected colon"));
                }
                at += 1;
                let value = decode(token(text, &mut at)?, depth + 1)?;
                fields.insert(key, value); // Python keeps the last duplicate key.
                whitespace(text, &mut at);
                if text.as_bytes()[at] == b'}' {
                    break;
                }
                if text.as_bytes()[at] != b',' {
                    return Err(invalid("expected comma"));
                }
                at += 1;
            }
            UnixValue::Object(fields)
        }
        b'[' => {
            let mut items = Vec::new();
            let mut at = 1;
            whitespace(text, &mut at);
            while text.as_bytes()[at] != b']' {
                items.push(decode(token(text, &mut at)?, depth + 1)?);
                whitespace(text, &mut at);
                if text.as_bytes()[at] == b']' {
                    break;
                }
                if text.as_bytes()[at] != b',' {
                    return Err(invalid("expected comma"));
                }
                at += 1;
            }
            UnixValue::Array(items)
        }
        b'n' => UnixValue::Null,
        b't' => UnixValue::Bool(true),
        b'f' => UnixValue::Bool(false),
        _ => UnixValue::Number(serde_json::from_str(text)?),
    })
}

impl Serialize for UnixValue {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Self::Null => serializer.serialize_unit(),
            Self::Bool(value) => serializer.serialize_bool(*value),
            Self::Number(value) => value.serialize(serializer),
            Self::String(value) => value.serialize(serializer),
            Self::Array(items) => {
                let mut sequence = serializer.serialize_seq(Some(items.len()))?;
                for item in items {
                    sequence.serialize_element(item)?;
                }
                sequence.end()
            }
            Self::Object(fields) if fields.keys().all(|key| key.as_str().is_some()) => {
                let mut map = serializer.serialize_map(Some(fields.len()))?;
                for (key, value) in fields {
                    map.serialize_entry(key.as_str().unwrap(), value)?;
                }
                map.end()
            }
            Self::Object(_) => RawValue::from_string(self.to_json())
                .map_err(serde::ser::Error::custom)?
                .serialize(serializer),
        }
    }
}
impl<'de> Deserialize<'de> for UnixValue {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let raw = Box::<RawValue>::deserialize(deserializer)?;
        decode(raw.get(), 0).map_err(serde::de::Error::custom)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn state_keeps_byte_keys_byte_values_and_literal_reserved_objects() {
        let raw=br#"{"id":"fixture","extension":{"\udcff":["\ud800","\udcff",{"$serde_json::private::Number":"not a number"}]},"n":1234567890123456789012345678901234567890}"#;
        let value = UnixValue::parse(raw).unwrap();
        assert_eq!(value.get("id").and_then(UnixValue::as_str), Some("fixture"));
        let mut updated = value.clone();
        if let UnixValue::Object(fields) = &mut updated {
            fields.insert("status".into(), UnixValue::String("alive".into()));
        }
        let round_trip = UnixValue::parse(updated.to_json().as_bytes()).unwrap();
        assert_eq!(round_trip.get("extension"), value.get("extension"));
        assert_eq!(round_trip.get("n"), value.get("n"));
        assert!(value.into_unicode().is_err());
    }

    #[test]
    fn valid_unicode_bridges_without_reinterpreting_reserved_keys() {
        let value=UnixValue::parse(br#"{"$serde_json::private::Number":"literal","items":[null,true,false,1.2,3e4,"\ud83d\ude00"]}"#).unwrap();
        let standard = value.clone().into_unicode().unwrap();
        assert_eq!(UnixValue::from(standard), value);
        assert!(matches!(value, UnixValue::Object(_)));
        let through_serde = serde_json::to_value(&value).unwrap();
        assert_eq!(through_serde["$serde_json::private::Number"], "literal");
    }

    #[test]
    fn invalid_syntax_is_rejected_and_last_duplicate_surrogate_key_wins() {
        for text in [
            "{",
            "{\"x\":}",
            "[1,]",
            "true false",
            "\"\\uZZZZ\"",
            "\"\\ud800",
        ] {
            assert!(UnixValue::parse(text.as_bytes()).is_err(), "{text}");
        }
        let value = UnixValue::parse(br#"{"\udcff":"old","\udcff":"new"}"#).unwrap();
        assert_eq!(value.to_json(), r#"{"\udcff":"new"}"#);
    }
}

// Match ordinary JSON ergonomics for numeric field comparisons in consumers.
macro_rules! numeric_comparisons {
    ($($t:ty),* $(,)?) => {$ (
        impl PartialEq<$t> for UnixValue {
            fn eq(&self, other: &$t) -> bool {
                match self {
                    UnixValue::Number(n) => serde_json::Value::Number(n.clone()) == *other,
                    _ => false,
                }
            }
        }
        impl PartialEq<UnixValue> for $t {
            fn eq(&self, other: &UnixValue) -> bool { other == self }
        }
    )*};
}
numeric_comparisons!(i8, i16, i32, i64, isize, u8, u16, u32, u64, usize, f32, f64);
