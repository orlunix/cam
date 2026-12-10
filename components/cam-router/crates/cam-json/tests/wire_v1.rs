use serde_json::Value;
#[test]
fn wire_numbers_and_literal_keys_match_the_original_serde_json_build() {
    let fixture: Value = cam_json::parse(include_bytes!("wire-v1-vectors.json")).unwrap();
    for case in fixture["cases"].as_array().unwrap() {
        let raw = case["raw"].as_str().unwrap();
        let actual =
            cam_json::parse_wire(raw.as_bytes()).and_then(|value| cam_json::wire_bytes(&value));
        if let Some(expected) = case["canonical"].as_str() {
            assert_eq!(actual.unwrap(), expected.as_bytes(), "{raw}");
        } else {
            assert!(actual.is_err(), "{raw}");
        }
    }
}
