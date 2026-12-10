//! Generation-bound lifecycle intents expire if their publishing CLI vanishes.
use crate::{
    process_identity::{self, Identity},
    record::AgentRecord,
    store::AgentStore,
    Result,
};
use serde_json::{json, Value};
fn now() -> i64 {
    chrono::Utc::now().timestamp()
}
pub(crate) fn intent(record: &AgentRecord, token: &str, action: &str) -> Result<Value> {
    Ok(
        json!({"token":token,"action":action,"generation":record.text("launch_id"),
        "owner":process_identity::current()?,"expires":now()+60}),
    )
}
pub(crate) fn active(record: &AgentRecord) -> bool {
    record
        .get("runtime")
        .map(|runtime| {
            let operation = &runtime["operation"];
            operation["generation"].as_str() == record.text("launch_id")
                && operation["expires"]
                    .as_i64()
                    .map(|expires| expires > now())
                    .unwrap_or(false)
                && operation["owner"]
                    .clone()
                    .into_typed::<Identity>()
                    .map(|owner| owner.alive())
                    .unwrap_or(false)
        })
        .unwrap_or(false)
}
pub(crate) fn present(record: &AgentRecord) -> bool {
    record
        .get("runtime")
        .map(|r| r["operation"].is_object())
        .unwrap_or(false)
}
pub(crate) fn clear_stale(store: &AgentStore, observed: &AgentRecord) -> Result<()> {
    store.transaction(|records| {
        if let Some(record) = records
            .iter_mut()
            .find(|r| r.id() == observed.id() && r.text("launch_id") == observed.text("launch_id"))
        {
            if !active(record) {
                let mut runtime = record
                    .get("runtime")
                    .cloned()
                    .unwrap_or_else(|| (json!({})).into());
                if let Some(runtime) = runtime.as_object_mut() {
                    runtime.remove(b"operation".as_slice());
                }
                record.merge_unix(
                    cam_json::unix_json!({"runtime":runtime})
                        .as_object()
                        .unwrap(),
                );
            }
        }
        Ok(())
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn intents_require_current_generation_live_birth_and_an_unexpired_deadline() {
        let mut record = AgentRecord::new(json!({"id":"abc12345","launch_id":"first"})).unwrap();
        assert!(!active(&record));
        let intent = intent(&record, "token", "exit").unwrap();
        record.merge_unix(
            cam_json::unix_json!({"runtime":{"operation":intent}})
                .as_object()
                .unwrap(),
        );
        assert!(active(&record));
        for patch in [
            json!({"generation":"other"}),
            json!({"expires":0}),
            json!({"owner":{"pid":std::process::id(),"start_ticks":0}}),
        ] {
            let mut intent = record.get("runtime").unwrap()["operation"].clone();
            intent.as_object_mut().unwrap().extend(
                patch
                    .as_object()
                    .unwrap()
                    .iter()
                    .map(|(k, v)| (k.into(), v.clone().into())),
            );
            let mut changed = record.clone();
            changed.merge_unix(
                cam_json::unix_json!({"runtime":{"operation":intent}})
                    .as_object()
                    .unwrap(),
            );
            assert!(!active(&changed));
        }
    }
    #[test]
    fn stale_cleanup_preserves_extensions_and_never_clears_a_new_live_intent() {
        let path =
            std::env::temp_dir().join(format!("cam-operation-{}.json", uuid::Uuid::new_v4()));
        let store = AgentStore::new(&path);
        let old=AgentRecord::new(json!({"id":"abc12345","launch_id":"old","runtime":{"operation":{"token":"old"},"future":[1,2]}})).unwrap();
        store.save(old.clone()).unwrap();
        clear_stale(&store, &old).unwrap();
        let record = store.get("abc12345").unwrap().unwrap();
        assert!(!present(&record));
        assert_eq!(record.get("runtime").unwrap()["future"], json!([1, 2]));
        let mut new = record.clone();
        new.merge_unix(
            cam_json::unix_json!({"launch_id":"new"})
                .as_object()
                .unwrap(),
        );
        let new_intent = intent(&new, "new", "stop").unwrap();
        new.merge_unix(
            cam_json::unix_json!({"runtime":{"operation":new_intent}})
                .as_object()
                .unwrap(),
        );
        store.save(new.clone()).unwrap();
        clear_stale(&store, &old).unwrap();
        assert_eq!(store.get("abc12345").unwrap().unwrap(), new);
        clear_stale(&store, &new).unwrap();
        assert!(active(&store.get("abc12345").unwrap().unwrap()));
        std::fs::remove_file(&path).unwrap();
        let _ = std::fs::remove_file(crate::file::sibling(&path, ".lock"));
    }
}
