//! Provider catalog checks. Network I/O never holds the configuration lock.
use super::{
    http::{self, HttpClient},
    invalid, metadata,
    profiles::Store,
    string_or, text, token, truth,
};
use crate::{paths::CamPaths, Result};
use reqwest::header::{HeaderMap, HeaderValue, AUTHORIZATION};
use serde_json::{json, Value};
use std::{collections::BTreeSet, time::Duration};

pub fn catalog_url(provider: &Value) -> String {
    let path = provider
        .get("catalog_path")
        .map(text)
        .unwrap_or_else(|| "/models".into());
    let base = string_or(&provider["base_url"], "");
    if path.is_empty() || base.is_empty() {
        return String::new();
    }
    format!(
        "{}{}{path}",
        base.trim_end_matches('/'),
        if path.starts_with('/') { "" } else { "/" }
    )
}
pub async fn fetch_catalog(
    client: &HttpClient,
    provider: &Value,
    token: &token::Token,
) -> http::Result<BTreeSet<String>> {
    let url = catalog_url(provider);
    if url.is_empty() {
        return Ok(BTreeSet::new());
    }
    let mut headers = HeaderMap::new();
    headers.insert(
        AUTHORIZATION,
        HeaderValue::from_str(&format!("Bearer {}", token.expose()))
            .map_err(|_| http::Failure::InvalidHeader)?,
    );
    let data = client.json(&url, headers).await?;
    Ok(data["data"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|v| v.is_object() && truth(&v["id"]))
        .map(|v| text(&v["id"]))
        .collect())
}

pub async fn check<E: token::Variables + ?Sized>(paths: &CamPaths, env: &E) -> Result<Value> {
    let now = chrono::Utc::now().format("%Y-%m-%dT%H:%M:%SZ").to_string();
    check_at(paths, env, &now).await
}
pub async fn check_at<E: token::Variables + ?Sized>(
    paths: &CamPaths,
    env: &E,
    now: &str,
) -> Result<Value> {
    let store = Store::new(paths);
    let doc = store.ensure()?;
    let query_order = doc.api_keys();
    let providers = doc.data["providers"].as_object();
    let selected = providers.and_then(|p| {
        if p.contains_key("inference-hub") {
            Some("inference-hub".to_owned())
        } else {
            p.keys().next().cloned()
        }
    });
    let name = match selected {
        Some(name) => name,
        None => {
            return Ok(
                json!({"provider":null,"reachable":false,"token_source":"none","model_count":0,"apis":[],"error":"no API providers configured","catalog_skipped":true}),
            )
        }
    };
    let provider = doc.data["providers"][&name].clone();
    let names = crate::adapter::strings(provider.get("env_names"));
    let token = token::resolve(
        paths,
        env,
        &string_or(&provider["auth_key"], "inference_hub"),
        &names,
        None,
        provider["token_file"].as_str(),
        provider["token_key"].as_str(),
    )?;
    let mut result = json!({"provider":name,"reachable":false,"token_source":token.source,"model_count":0,"apis":[],"error":null,"catalog_skipped":false});
    if token.is_empty() {
        let names = if names.is_empty() {
            vec!["INFERENCE_HUB_TOKEN".into()]
        } else {
            names
        };
        result["error"] = json!(format!(
            "no token found; set one of {} in ~/.cam/token.env",
            names.join(", ")
        ));
        return Ok(result);
    }
    let client =
        HttpClient::catalog(Duration::from_secs(30)).map_err(|e| invalid(e.to_string()))?;
    let url = catalog_url(&provider);
    let ids = match fetch_catalog(
        &client.with_timeout(Duration::from_secs(5)),
        &provider,
        &token,
    )
    .await
    {
        Ok(ids) => ids,
        Err(error) => {
            result["error"] = json!(error.to_string());
            return Ok(result);
        }
    };
    result["reachable"] = json!(true);
    result["catalog_skipped"] = json!(url.is_empty());
    result["model_count"] = json!(ids.len());
    let cost_url = metadata::cost_map_url(&provider);
    let costs = if cost_url.is_empty() {
        json!({})
    } else {
        // Python metadata synchronization applies curated fallbacks on HTTP,
        // timeout, invalid JSON and non-object cost-map responses.
        client
            .json(&cost_url, HeaderMap::new())
            .await
            .ok()
            .filter(Value::is_object)
            .unwrap_or(json!({}))
    };
    store.update(|doc| {
        if doc.data["providers"][&name] != provider { return Err(invalid("API provider changed during synchronization; rerun api check")); }
        // Keep the source operation's read order and alias precedence while
        // taking values from the reload, so concurrent edits survive.
        doc.use_api_order(&query_order);
        let mut rows = Vec::new();
        for key in doc.api_keys() {
            let entry = &mut doc.data["apis"][&key];
            if !entry.is_object() || !truth(&entry["model"]) { continue; }
            if !url.is_empty() {
                let enabled = entry["model"].as_str().map(|m| ids.contains(m)).unwrap_or(false);
                entry["enabled"] = json!(enabled);
                entry["enabled_reason"] = json!(if enabled { "catalog" } else if ids.is_empty() { "catalog_skipped" } else { "id_not_on_key" });
            }
            let reason = if url.is_empty() { json!(string_or(&entry["enabled_reason"], "catalog_skipped")) } else { entry["enabled_reason"].clone() };
            rows.push(json!({"name":key,"model":entry["model"],"enabled":entry.get("enabled").cloned().unwrap_or(Value::Null),"reason":reason}));
        }
        if !ids.is_empty() { doc.data["_catalog"] = json!({"synced_at":now,"provider":name,"ids":ids}); }
        let updated = metadata::sync(doc, &provider, &costs, now);
        result["apis"] = json!(rows);
        result["metadata_updated"] = json!(updated);
        Ok(())
    })?;
    Ok(result)
}
