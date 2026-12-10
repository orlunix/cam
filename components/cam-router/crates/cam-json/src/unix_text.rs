//! JSON strings can contain lone UTF-16 surrogates. Python uses DC80..DCFF
//! to carry otherwise undecodable Unix bytes. Keep them distinct from Unicode
//! replacement characters and from literal escape text; convert at OS boundaries.
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use serde_json::value::RawValue;
use std::{
    ffi::{OsStr, OsString},
    fmt::Write,
    io,
    os::unix::ffi::{OsStrExt, OsStringExt},
};

/// WTF-8 internally: ordinary Unicode is UTF-8, lone surrogates have their
/// three-byte spelling. Constructors enforce this invariant. Ordering matches
/// Python Unicode code-point order, including lone surrogates and astral text.
#[derive(Clone, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct UnixText(Vec<u8>);

fn invalid(message: &str) -> serde_json::Error {
    <serde_json::Error as serde::de::Error>::custom(message)
}

fn push_scalar(out: &mut Vec<u8>, scalar: u32) {
    if (0xd800..=0xdfff).contains(&scalar) {
        out.extend_from_slice(&[
            0xe0 | (scalar >> 12) as u8,
            0x80 | ((scalar >> 6) & 63) as u8,
            0x80 | (scalar & 63) as u8,
        ]);
    } else {
        let mut encoded = [0; 4];
        out.extend_from_slice(
            char::from_u32(scalar)
                .unwrap()
                .encode_utf8(&mut encoded)
                .as_bytes(),
        );
    }
}

fn scalar_at(bytes: &[u8], position: &mut usize) -> u32 {
    let first = bytes[*position];
    let length = match first {
        0..=0x7f => 1,
        0xc0..=0xdf => 2,
        0xe0..=0xef => 3,
        _ => 4,
    };
    let mut value = match length {
        1 => first as u32,
        2 => (first & 31) as u32,
        3 => (first & 15) as u32,
        _ => (first & 7) as u32,
    };
    for next in &bytes[*position + 1..*position + length] {
        value = (value << 6) | (next & 63) as u32;
    }
    *position += length;
    value
}

impl UnixText {
    pub fn from_os(value: &OsStr) -> Self {
        let mut result = Vec::with_capacity(value.len());
        let mut remaining = value.as_bytes();
        while !remaining.is_empty() {
            match std::str::from_utf8(remaining) {
                Ok(_) => {
                    result.extend_from_slice(remaining);
                    break;
                }
                Err(error) => {
                    let valid = error.valid_up_to();
                    result.extend_from_slice(&remaining[..valid]);
                    let invalid = error.error_len().unwrap_or(remaining.len() - valid);
                    for byte in &remaining[valid..valid + invalid] {
                        push_scalar(&mut result, 0xdc00 + *byte as u32);
                    }
                    remaining = &remaining[valid + invalid..];
                }
            }
        }
        Self(result)
    }

    pub fn as_str(&self) -> Option<&str> {
        std::str::from_utf8(&self.0).ok()
    }

    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    pub fn starts_with(&self, prefix: &Self) -> bool {
        self.0.starts_with(&prefix.0)
    }

    pub fn contains(&self, needle: &Self) -> bool {
        needle.is_empty() || self.0.windows(needle.0.len()).any(|part| part == needle.0)
    }

    /// Split at a Unicode separator without decoding surrogateescaped units.
    pub fn split(&self, separator: &str) -> Vec<Self> {
        if separator.is_empty() {
            return std::iter::once(Self::default())
                .chain(
                    self.codepoints()
                        .map(|point| Self::from_codepoints([point]).unwrap()),
                )
                .chain(std::iter::once(Self::default()))
                .collect();
        }
        let mut result = Vec::new();
        let mut remaining = self.0.as_slice();
        while let Some(index) = remaining
            .windows(separator.len())
            .position(|part| part == separator.as_bytes())
        {
            result.push(Self(remaining[..index].to_vec()));
            remaining = &remaining[index + separator.len()..];
        }
        result.push(Self(remaining.to_vec()));
        result
    }

    pub fn replace(&self, from: &str, to: &str) -> Self {
        let mut output = Self::default();
        for (index, part) in self.split(from).into_iter().enumerate() {
            if index > 0 {
                output.push_str(to);
            }
            output.push_text(&part);
        }
        output
    }

    pub fn push_str(&mut self, text: &str) {
        self.0.extend_from_slice(text.as_bytes());
    }

    pub fn push_text(&mut self, text: &Self) {
        self.0.extend_from_slice(&text.0);
    }

    /// Python-style character units, including lone surrogate code points.
    pub fn codepoints(&self) -> impl Iterator<Item = u32> + '_ {
        let mut at = 0;
        std::iter::from_fn(move || (at < self.0.len()).then(|| scalar_at(&self.0, &mut at)))
    }

    pub fn from_codepoints(points: impl IntoIterator<Item = u32>) -> Option<Self> {
        let mut result = Self::default();
        for point in points {
            if point > 0x10ffff {
                return None;
            }
            push_scalar(&mut result.0, point);
        }
        Some(result)
    }

    /// Lowercase Unicode runs, retaining surrogate code points as boundaries.
    /// Surrogateescaped Unix bytes must not turn into replacement characters.
    pub fn to_lowercase(&self) -> Self {
        if let Some(text) = self.as_str() {
            return text.to_lowercase().into();
        }
        let mut result = Self::default();
        let mut at = 0;
        let mut start = 0;
        while at < self.0.len() {
            let before = at;
            let scalar = scalar_at(&self.0, &mut at);
            if (0xd800..=0xdfff).contains(&scalar) {
                result.push_str(
                    &std::str::from_utf8(&self.0[start..before])
                        .unwrap()
                        .to_lowercase(),
                );
                result.0.extend_from_slice(&self.0[before..at]);
                start = at;
            }
        }
        result.push_str(
            &std::str::from_utf8(&self.0[start..])
                .unwrap()
                .to_lowercase(),
        );
        result
    }

    /// Python Unicode length, including one character per escaped Unix byte.
    pub fn char_count(&self) -> usize {
        self.codepoints().count()
    }

    /// Python's Unix surrogateescape policy. A JSON-only surrogate outside
    /// DC80..DCFF is preserved as JSON data but cannot silently become an OS path.
    pub fn to_os_string(&self) -> io::Result<OsString> {
        let mut result = Vec::with_capacity(self.0.len());
        let mut at = 0;
        while at < self.0.len() {
            let start = at;
            let scalar = scalar_at(&self.0, &mut at);
            if (0xdc80..=0xdcff).contains(&scalar) {
                result.push((scalar - 0xdc00) as u8);
            } else if (0xd800..=0xdfff).contains(&scalar) {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "JSON surrogate is not representable by Unix surrogateescape",
                ));
            } else {
                result.extend_from_slice(&self.0[start..at]);
            }
        }
        Ok(OsString::from_vec(result))
    }

    pub fn parse_json(text: &str) -> serde_json::Result<Self> {
        let raw: &RawValue = serde_json::from_str(text)?;
        Self::from_json_token(raw.get())
    }

    pub(crate) fn from_json_token(text: &str) -> serde_json::Result<Self> {
        let bytes = text.as_bytes();
        if bytes.first() != Some(&b'"') || bytes.last() != Some(&b'"') {
            return Err(invalid("expected a JSON string"));
        }
        let unit = |at| -> serde_json::Result<u32> {
            u32::from_str_radix(&text[at..at + 4], 16)
                .map_err(|_| invalid("invalid Unicode escape"))
        };
        let mut result = Vec::with_capacity(bytes.len());
        let mut at = 1;
        while at + 1 < bytes.len() {
            if bytes[at] != b'\\' {
                result.push(bytes[at]);
                at += 1;
                continue;
            }
            at += 1;
            let scalar = match bytes[at] {
                b'"' => '"' as u32,
                b'\\' => '\\' as u32,
                b'/' => '/' as u32,
                b'b' => 8,
                b'f' => 12,
                b'n' => 10,
                b'r' => 13,
                b't' => 9,
                b'u' => {
                    let high = unit(at + 1)?;
                    at += 4;
                    if (0xd800..=0xdbff).contains(&high)
                        && bytes.get(at + 1..at + 3) == Some(b"\\u")
                    {
                        let low = unit(at + 3)?;
                        if (0xdc00..=0xdfff).contains(&low) {
                            at += 6;
                            0x10000 + ((high - 0xd800) << 10) + low - 0xdc00
                        } else {
                            high
                        }
                    } else {
                        high
                    }
                }
                _ => return Err(invalid("invalid string escape")),
            };
            push_scalar(&mut result, scalar);
            at += 1;
        }
        Ok(Self(result))
    }

    /// No sentinels, hidden map keys, replacement characters or lossy decoding.
    pub fn to_json(&self) -> String {
        if let Some(text) = self.as_str() {
            return serde_json::to_string(text).unwrap();
        }
        let mut result = String::from("\"");
        let mut at = 0;
        while at < self.0.len() {
            let scalar = scalar_at(&self.0, &mut at);
            match scalar {
                34 => result.push_str("\\\""),
                92 => result.push_str("\\\\"),
                0..=31 | 0xd800..=0xdfff => write!(&mut result, "\\u{scalar:04x}").unwrap(),
                _ => result.push(char::from_u32(scalar).unwrap()),
            }
        }
        result.push('"');
        result
    }
}

impl From<&str> for UnixText {
    fn from(text: &str) -> Self {
        Self(text.as_bytes().to_vec())
    }
}
impl From<&UnixText> for UnixText {
    fn from(text: &UnixText) -> Self {
        text.clone()
    }
}
impl From<String> for UnixText {
    fn from(text: String) -> Self {
        Self(text.into_bytes())
    }
}
impl std::borrow::Borrow<[u8]> for UnixText {
    fn borrow(&self) -> &[u8] {
        &self.0
    }
}
impl From<&String> for UnixText {
    fn from(text: &String) -> Self {
        Self::from(text.as_str())
    }
}
impl Serialize for UnixText {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self.as_str() {
            Some(text) => serializer.serialize_str(text),
            None => RawValue::from_string(self.to_json())
                .map_err(serde::ser::Error::custom)?
                .serialize(serializer),
        }
    }
}
impl<'de> Deserialize<'de> for UnixText {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let raw = Box::<RawValue>::deserialize(deserializer)?;
        Self::from_json_token(raw.get()).map_err(serde::de::Error::custom)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn split_replace_and_search_keep_surrogate_units_and_empty_fields() {
        let input = UnixText::parse_json(r#""\udcc3,\udca9\n\n🦀,""#).unwrap();
        let parts = input.split(",");
        assert_eq!(parts.len(), 3);
        assert!(parts[2].is_empty());
        let joined = input.replace(",", "");
        assert_eq!(joined.char_count(), 5);
        assert!(!joined.contains(&"é".into()));
        assert!(joined.contains(&parts[0]));
        assert!(joined.contains(&UnixText::default()));
        assert_eq!(joined.split("\n\n").len(), 2);
        assert_eq!(joined.replace("", "x").char_count(), 11);
        assert_eq!(
            UnixText::from("é🦀").replace("", "x").as_str(),
            Some("xéx🦀x")
        );
    }

    #[test]
    fn lowercase_keeps_surrogates_and_unicode_context_at_their_boundaries() {
        for (original, lower) in [
            (r#""ΟΣ\udcffΟΣ""#, r#""ος\udcffος""#),
            (r#""A\ud800İ""#, r#""a\ud800i\u0307""#),
            (r#""Α\udcffΣΑ""#, r#""α\udcffσα""#),
            (r#""ABC\udcff𐐀""#, r#""abc\udcff𐐨""#),
        ] {
            let actual = UnixText::parse_json(original).unwrap().to_lowercase();
            assert_eq!(actual, UnixText::parse_json(lower).unwrap());
        }
        let prefix = UnixText::parse_json(r#""abc\udcff""#).unwrap();
        let value = UnixText::parse_json(r#""ABC\udcffTAIL""#)
            .unwrap()
            .to_lowercase();
        assert!(value.starts_with(&prefix));
        let mut line = UnixText::from("tag: ");
        line.push_text(&prefix);
        line.push_str("\n");
        assert_eq!(line.to_os_string().unwrap().as_bytes(), b"tag: abc\xff\n");
    }

    #[test]
    fn all_unix_byte_values_and_literal_escape_text_round_trip() {
        let values = (1..=255).collect::<Vec<u8>>();
        for bytes in [
            values.as_slice(),
            b"\\udcff",
            b"\xef\xbf\xbd",
            b"\xed\xa0\x80",
            b"\xf0\x9f",
        ] {
            let text = UnixText::from_os(OsStr::from_bytes(bytes));
            let encoded = text.to_json();
            let decoded = UnixText::parse_json(&encoded).unwrap();
            assert_eq!(decoded.to_os_string().unwrap().as_bytes(), bytes);
            assert_eq!(decoded, text);
        }
    }

    #[test]
    fn paired_and_lone_surrogates_remain_distinct() {
        assert_eq!(
            UnixText::parse_json(r#""a😀汉\udcff\ud800""#)
                .unwrap()
                .char_count(),
            5
        );
        assert_eq!(
            UnixText::parse_json(r#""\ud83d\ude00""#).unwrap().as_str(),
            Some("😀")
        );
        let lone = UnixText::parse_json(r#""\ud800x\udcff""#).unwrap();
        assert!(lone.to_os_string().is_err());
        assert_eq!(lone.to_json(), r#""\ud800x\udcff""#);
        assert_ne!(
            UnixText::parse_json(r#""\udcff""#).unwrap(),
            UnixText::from("�")
        );
    }

    #[test]
    fn raw_json_string_embeds_in_a_typed_serde_document() {
        #[derive(Serialize, Deserialize)]
        struct Record {
            value: UnixText,
        }
        let record = Record {
            value: UnixText::from_os(OsStr::from_bytes(b"before\xffafter")),
        };
        let json = serde_json::to_string(&record).unwrap();
        assert_eq!(json, r#"{"value":"before\udcffafter"}"#);
        let decoded: Record = serde_json::from_str(&json).unwrap();
        assert_eq!(decoded.value, record.value);
    }

    #[test]
    fn ordering_uses_unicode_code_points_not_utf16_code_units() {
        let values = [
            r#""\ud800""#,
            r#""\udcff""#,
            r#""\ue000""#,
            r#""\ud800\udc00""#,
        ];
        let decoded = values
            .iter()
            .map(|v| UnixText::parse_json(v).unwrap())
            .collect::<Vec<_>>();
        assert!(decoded.windows(2).all(|pair| pair[0] < pair[1]));
    }
}

impl PartialEq<str> for UnixText {
    fn eq(&self, other: &str) -> bool {
        self.as_str() == Some(other)
    }
}
impl PartialEq<&str> for UnixText {
    fn eq(&self, other: &&str) -> bool {
        self == *other
    }
}
impl PartialEq<String> for UnixText {
    fn eq(&self, other: &String) -> bool {
        self == other.as_str()
    }
}
