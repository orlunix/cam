//! Input: JSON array of raw JSON strings. Output: the original decoder's
//! canonical JSON strings, with null for rejected inputs. Kept out of the main
//! workspace so Cargo cannot unify its features with the native engine.
use std::io::Read;
fn main() {
    let mut input=String::new();std::io::stdin().read_to_string(&mut input).unwrap();
    let cases:Vec<String>=serde_json::from_str(&input).unwrap();
    let results=cases.iter().map(|raw| serde_json::from_str::<serde_json::Value>(raw).ok().map(|v| serde_json::to_string(&v).unwrap())).collect::<Vec<_>>();
    println!("{}",serde_json::to_string(&results).unwrap());
}
