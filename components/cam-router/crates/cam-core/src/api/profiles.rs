//! Durable API policy, including migration of retired Kimi phase profiles.
use super::{
    invalid, json_bytes, metadata, object, ordered_keys, policy, string_or, text, truth, POLICY,
};
use crate::{file, io_error, paths::CamPaths, Result};
use serde_json::{json, Value};
use std::{collections::BTreeMap, fs, path::PathBuf};

const VERSION: &str = "1.0.5";
const LEGACY: [&str; 3] = ["kimi-k3-low", "kimi-k3-high", "kimi-k3-max"];
#[derive(Clone, Debug)]
pub struct Document {
    pub data: Value,
    order: Vec<String>,
    effort_order: BTreeMap<String, Vec<String>>,
}
#[derive(Clone, Debug, PartialEq)]
pub enum Selection {
    Login,
    Profile { name: String, source: &'static str },
}

impl Document {
    pub fn parse(bytes: &[u8]) -> Result<Self> {
        let data = cam_json::parse(bytes).map_err(|_| invalid("Invalid api-models.json"))?;
        if !data.is_object() {
            return Err(invalid("api-models.json must be a JSON object"));
        }
        let order = ordered_keys(bytes, &["apis"]);
        let effort_order = order
            .iter()
            .map(|name| {
                (
                    name.clone(),
                    ordered_keys(bytes, &["apis", name, "reasoning", "mapping", "codex"]),
                )
            })
            .collect();
        Ok(Self {
            data,
            order,
            effort_order,
        })
    }
    pub fn seed() -> Self {
        let data = policy()["seed"].clone();
        let order = ordered_keys(POLICY.as_bytes(), &["seed", "apis"]);
        let effort_order = order
            .iter()
            .map(|name| {
                (
                    name.clone(),
                    ordered_keys(
                        POLICY.as_bytes(),
                        &["seed", "apis", name, "reasoning", "mapping", "codex"],
                    ),
                )
            })
            .collect();
        Self {
            data,
            order,
            effort_order,
        }
    }
    pub fn api_keys(&self) -> Vec<String> {
        let mut result = self
            .order
            .iter()
            .filter(|name| self.data["apis"].get(*name).is_some())
            .cloned()
            .collect::<Vec<_>>();
        if let Some(apis) = self.data["apis"].as_object() {
            for name in apis.keys() {
                if !result.contains(name) {
                    result.push(name.clone());
                }
            }
        }
        result
    }
    pub(crate) fn use_api_order(&mut self, preferred: &[String]) {
        let mut keys = preferred
            .iter()
            .filter(|k| self.data["apis"].get(*k).is_some())
            .cloned()
            .collect::<Vec<_>>();
        for key in self.api_keys() {
            if !keys.contains(&key) {
                keys.push(key);
            }
        }
        self.order = keys;
    }
    pub fn effort_keys(&self, name: &str) -> Vec<String> {
        let mapping = &self.data["apis"][name]["reasoning"]["mapping"]["codex"];
        let mut result = Vec::new();
        if let Some(order) = self.effort_order.get(name) {
            for key in order {
                let key = key.trim().to_lowercase();
                if mapping.get(&key).is_some() && !result.contains(&key) {
                    result.push(key);
                }
            }
        }
        if let Some(mapping) = mapping.as_object() {
            for key in mapping.keys() {
                if !result.contains(key) {
                    result.push(key.clone());
                }
            }
        }
        result
    }
    pub fn rebuild_aliases(&mut self) {
        let mut aliases = serde_json::Map::new();
        for key in self.api_keys() {
            let entry = &self.data["apis"][&key];
            if !entry.is_object() {
                continue;
            }
            aliases.insert(key.clone(), json!(key));
            aliases.insert(key.to_lowercase(), json!(key));
            for field in ["aliases", "legacy_aliases"] {
                if let Some(rows) = entry[field].as_array() {
                    for alias in rows
                        .iter()
                        .filter_map(Value::as_str)
                        .filter(|s| !s.trim().is_empty())
                    {
                        aliases.insert(alias.into(), json!(key));
                        aliases.insert(alias.to_lowercase(), json!(key));
                    }
                }
            }
            if let Some(model) = entry["model"].as_str().filter(|s| !s.is_empty()) {
                aliases.insert(model.into(), json!(key));
            }
        }
        self.data["_aliases"] = Value::Object(aliases);
    }
    fn migrate_k3(&mut self) -> Result<()> {
        if !self.data["apis"].is_object() {
            return Ok(());
        }
        let mut legacy = BTreeMap::new();
        for name in LEGACY {
            if let Some(entry) = self.data["apis"]
                .as_object_mut()
                .unwrap()
                .remove(name)
                .filter(Value::is_object)
            {
                legacy.insert(name, entry);
            }
        }
        if legacy.is_empty() {
            return Ok(());
        }
        let current = &self.data["apis"]["kimi-k3"];
        if !current.is_object() {
            if let Some(order) = ["kimi-k3-max", "kimi-k3-high", "kimi-k3-low"]
                .iter()
                .find(|name| legacy.contains_key(**name))
                .and_then(|name| self.effort_order.get(*name))
                .cloned()
            {
                self.effort_order.insert("kimi-k3".into(), order);
            }
        }
        let mut current = if current.is_object() {
            current.clone()
        } else {
            ["kimi-k3-max", "kimi-k3-high", "kimi-k3-low"]
                .iter()
                .find_map(|name| legacy.get(name).cloned())
                .unwrap_or_else(|| json!({}))
        };
        for name in ["kimi-k3-max", "kimi-k3-high", "kimi-k3-low"] {
            if let Some(entry) = legacy.get(name) {
                if entry["enabled"] == true {
                    current["enabled"] = json!(true);
                }
                for key in ["provider", "model", "enabled_reason", "metadata"] {
                    if current[key].is_null() && !entry[key].is_null() {
                        current[key] = entry[key].clone();
                    }
                }
            }
        }
        let mut aliases = crate::adapter::strings(current.get("legacy_aliases"));
        aliases.extend(LEGACY.iter().map(|s| s.to_string()));
        aliases.extend(
            [
                "k3-low",
                "k3-high",
                "k3-max",
                "kimi-low",
                "kimi-high",
                "kimi-max",
            ]
            .iter()
            .map(|s| s.to_string()),
        );
        for entry in legacy.values() {
            aliases.extend(
                crate::adapter::strings(entry.get("aliases"))
                    .into_iter()
                    .filter(|s| !s.trim().is_empty()),
            );
            if let Some(clients) = entry["client_models"].as_object() {
                aliases.extend(
                    clients
                        .values()
                        .filter_map(Value::as_str)
                        .filter(|s| !s.trim().is_empty())
                        .map(str::to_owned),
                );
            }
        }
        aliases.sort();
        aliases.dedup();
        current["legacy_aliases"] = json!(aliases);
        if self.data["apis"].get("kimi-k3").is_none() {
            self.order.push("kimi-k3".into());
        }
        self.data["apis"]["kimi-k3"] = current;
        Ok(())
    }
    fn canonicalize(&mut self) {
        for field in ["defaults", "tool_supported_apis"] {
            if let Some(tools) = self.data.get_mut(field).and_then(Value::as_object_mut) {
                for names in tools.values_mut().filter(|v| v.is_array()) {
                    let mut rewritten = Vec::new();
                    for name in names.as_array().unwrap() {
                        let name = if name.as_str().map(|s| LEGACY.contains(&s)).unwrap_or(false) {
                            json!("kimi-k3")
                        } else {
                            name.clone()
                        };
                        if !rewritten.contains(&name) {
                            rewritten.push(name);
                        }
                    }
                    *names = json!(rewritten);
                }
            }
        }
    }
    pub fn refresh(&mut self) -> Result<()> {
        for key in ["default", "default_provider", "_templates"] {
            self.data.as_object_mut().unwrap().remove(key);
        }
        for field in ["providers", "apis"] {
            if let Some(value) = self.data.get(field) {
                if !value.is_object() {
                    return Err(invalid(format!(
                        "{field} in api-models.json must be an object"
                    )));
                }
            } else {
                self.data[field] = json!({});
            }
        }
        self.migrate_k3()?;
        self.canonicalize();
        let seed = &policy()["seed"];
        if !self.data["providers"]["inference-hub"].is_object() {
            self.data["providers"]["inference-hub"] = seed["providers"]["inference-hub"].clone();
        }
        for key in [
            "display_name",
            "auth_key",
            "env_names",
            "token_file",
            "base_url",
            "catalog_path",
        ] {
            if self.data["providers"]["inference-hub"].get(key).is_none() {
                self.data["providers"]["inference-hub"][key] =
                    policy()["existing_provider_defaults"][key].clone();
            }
        }
        for provider in self.data["providers"]
            .as_object_mut()
            .unwrap()
            .values_mut()
            .filter(|v| v.is_object())
        {
            for key in [
                "client_base_url",
                "upstream_protocol",
                "translator",
                "external_translator",
                "endpoints",
                "proxy",
                "proxy_port",
            ] {
                provider.as_object_mut().unwrap().remove(key);
            }
        }
        for name in crate::adapter::strings(policy().get("curated_order")) {
            if self.data["apis"].get(&name).is_none() {
                self.order.push(name.clone());
            }
            let entry = &mut self.data["apis"][&name];
            if !entry.is_object() {
                *entry = json!({});
            }
            let managed = &seed["apis"][&name];
            for field in ["provider", "enabled"] {
                if entry.get(field).is_none() {
                    entry[field] = managed[field].clone();
                }
            }
            for field in ["model", "aliases", "client_models", "tool_capabilities"] {
                entry[field] = managed[field].clone();
            }
            entry["available_endpoints"] = if entry.get("available_endpoints").is_none() {
                managed["available_endpoints"].clone()
            } else {
                json!(metadata::endpoints(&entry["available_endpoints"]))
            };
            let mut reasoning = metadata::reasoning(entry.get("reasoning"));
            if let Some(curated) = policy()["curated_codex_reasoning"].get(&name) {
                if reasoning["mapping"].get("codex").is_none() {
                    reasoning["mapping"]["codex"] = curated["mapping"].clone();
                    self.effort_order.insert(
                        name.clone(),
                        ordered_keys(
                            POLICY.as_bytes(),
                            &["curated_codex_reasoning", &name, "mapping"],
                        ),
                    );
                }
                object(&mut reasoning["default"])
                    .entry("codex")
                    .or_insert_with(|| curated["default"].clone());
            }
            entry["reasoning"] = reasoning;
            for field in [
                "url",
                "client_url",
                "upstream_protocol",
                "translator",
                "proxy",
                "proxy_port",
            ] {
                entry.as_object_mut().unwrap().remove(field);
            }
        }
        for field in [
            "tool_supported_endpoints",
            "tool_base_url_suf",
            "tool_supported_apis",
        ] {
            let target = object(&mut self.data[field]);
            for (key, value) in seed[field].as_object().unwrap() {
                target.entry(key.clone()).or_insert_with(|| value.clone());
            }
        }
        self.canonicalize();
        if !self.data["debug_api_proxy"].is_boolean() {
            self.data["debug_api_proxy"] = json!(false);
        }
        let current = self.data["version"].as_str().and_then(|s| {
            s.split('.')
                .map(|p| p.trim().parse::<u64>().ok())
                .collect::<Option<Vec<_>>>()
        });
        if current.map(|v| v < vec![1, 0, 5]).unwrap_or(true) {
            self.data["version"] = json!(VERSION);
        }
        self.rebuild_aliases();
        Ok(())
    }
    pub fn resolve(&self, name: &str) -> Result<String> {
        if name.is_empty() {
            return Err(invalid("--api name is required"));
        }
        if self.data["apis"].get(name).is_some() {
            return Ok(name.into());
        }
        let aliases = &self.data["_aliases"];
        let lower = name.to_lowercase();
        if let Some(key) = aliases
            .get(name)
            .or_else(|| aliases.get(&lower))
            .and_then(Value::as_str)
            .filter(|key| self.data["apis"].get(*key).is_some())
        {
            return Ok(key.into());
        }
        Err(invalid(format!(
            "unknown API {name:?} (not in api-models.json)"
        )))
    }
    pub fn tool_config(&self, tool: &str) -> Result<(Vec<String>, String)> {
        let endpoints = &self.data["tool_supported_endpoints"][tool];
        let suffix = &self.data["tool_base_url_suf"][tool];
        if !endpoints.is_array() || suffix.is_null() {
            return Err(invalid(format!("API tool {tool:?} is not configured")));
        }
        Ok((metadata::endpoints(endpoints), string_or(suffix, "")))
    }
    pub fn supports(&self, tool: &str, name: &str) -> Result<bool> {
        let allowed = match self.data["tool_supported_apis"][tool].as_array() {
            Some(rows) => rows,
            None => return Ok(false),
        };
        let mut permitted = Vec::new();
        for row in allowed {
            match self.resolve(row.as_str().unwrap_or("")) {
                Ok(name) => permitted.push(name),
                Err(_) => return Ok(false),
            }
        }
        if !permitted.iter().any(|s| s == name) {
            return Ok(false);
        }
        let (endpoints, _) = self.tool_config(tool)?;
        Ok(
            metadata::endpoints(&self.data["apis"][name]["available_endpoints"])
                .iter()
                .any(|endpoint| endpoints.contains(endpoint)),
        )
    }
    pub fn list(&self, all: bool) -> Result<Value> {
        let mut rows = Vec::new();
        if let Some(apis) = self.data["apis"].as_object() {
            for (name, entry) in apis {
                if !entry.is_object() || (!all && entry["enabled"] == false) {
                    continue;
                }
                let mut tools = Vec::new();
                if let Some(configured) = self.data["tool_supported_apis"].as_object() {
                    for tool in configured.keys() {
                        if self.supports(tool, name)? {
                            tools.push(tool.clone());
                        }
                    }
                }
                rows.push(json!({"name":name,"model":entry.get("model").cloned().unwrap_or(json!("")),"provider":entry.get("provider").cloned().unwrap_or(json!("")),"enabled":entry.get("enabled").cloned().unwrap_or(json!(true)),"aliases":if truth(&entry["aliases"]) {entry["aliases"].clone()} else {json!([])},"available_endpoints":metadata::endpoints(&entry["available_endpoints"]),"tools":tools}));
            }
        }
        Ok(json!(rows))
    }
    pub fn default_name(&self, tool: &str) -> Option<String> {
        if !["claude", "codex"].contains(&tool) {
            return None;
        }
        let value = self.data["defaults"][tool].as_array()?.first()?;
        if value.is_null() {
            return None;
        }
        let value = text(value).trim().to_owned();
        (!value.is_empty()).then_some(value)
    }
    pub fn defaults(&self) -> Result<Value> {
        let mut rows = Vec::new();
        for tool in ["claude", "codex"] {
            let names = self.data["defaults"][tool]
                .as_array()
                .cloned()
                .unwrap_or_default();
            if let Some(name) = self.default_name(tool) {
                let key = self.resolve(&name)?;
                let entry = &self.data["apis"][&key];
                rows.push(json!({"tool":tool,"api":key,"apis":names,"mode":"api","enabled":entry["enabled"]!=false,"reason":entry.get("enabled_reason").cloned().unwrap_or(Value::Null)}));
            } else {
                rows.push(json!({"tool":tool,"api":null,"apis":names,"mode":"login","enabled":null,"reason":null}));
            }
        }
        Ok(json!(rows))
    }
    pub fn select(
        &self,
        tool: &str,
        explicit: Option<&str>,
        no_default: bool,
    ) -> Result<Selection> {
        if let Some(name) = explicit.filter(|s| !s.is_empty()) {
            let name = name.trim();
            return Ok(if name.is_empty() {
                Selection::Login
            } else {
                Selection::Profile {
                    name: name.into(),
                    source: "cli",
                }
            });
        }
        if no_default {
            return Ok(Selection::Login);
        }
        match self.default_name(tool) {
            Some(name) => Ok(Selection::Profile {
                name: self.resolve(&name)?,
                source: "default",
            }),
            None => Ok(Selection::Login),
        }
    }
}

pub struct Store {
    path: PathBuf,
}
impl Store {
    pub fn new(paths: &CamPaths) -> Self {
        Self {
            path: paths.cam_dir.join("api-models.json"),
        }
    }
    pub fn load(&self) -> Result<Document> {
        match fs::read(&self.path) {
            Ok(bytes) => Document::parse(&bytes),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Document::seed()),
            Err(e) => Err(io_error(&self.path, e)),
        }
    }
    fn write(&self, doc: &mut Document) -> Result<()> {
        doc.rebuild_aliases();
        // The source writer uses sort_keys=True. Query order is retained in
        // memory for this operation, not in the serialized object.
        let mut bytes = json_bytes(&doc.data)?;
        bytes.push(b'\n');
        file::atomic_write(&self.path, &bytes)
    }
    pub fn ensure(&self) -> Result<Document> {
        // Read under the same lock as explicit default changes. Otherwise a
        // stale ensure/refresh could overwrite a concurrently selected API.
        let lock = file::lock(&file::sibling(&self.path, ".lock")).ok();
        let mut doc = self.load()?;
        doc.refresh()?;
        // Match login behavior on read-only API stores. Explicit mutations
        // below still return persistence errors to the caller.
        if lock.is_some() {
            let _ = self.write(&mut doc);
        }
        Ok(doc)
    }
    pub fn update<T>(&self, update: impl FnOnce(&mut Document) -> Result<T>) -> Result<T> {
        let _lock = file::lock(&file::sibling(&self.path, ".lock"))?;
        let mut doc = self.load()?;
        doc.refresh()?;
        let result = update(&mut doc)?;
        self.write(&mut doc)?;
        Ok(result)
    }
    pub fn set_default(&self, tool: &str, name: Option<&str>) -> Result<Option<String>> {
        if !["claude", "codex"].contains(&tool) {
            return Err(invalid(format!(
                "unsupported tool {tool:?} for default API (use: claude, codex)"
            )));
        }
        let _lock = file::lock(&file::sibling(&self.path, ".lock"))?;
        let mut doc = self.load()?;
        doc.refresh()?;
        let key = if let Some(name) = name {
            let key = doc.resolve(name)?;
            object(&mut doc.data["defaults"]).insert(tool.into(), json!([key]));
            Some(key)
        } else {
            if let Some(defaults) = doc.data.get_mut("defaults").and_then(Value::as_object_mut) {
                defaults.remove(tool);
            }
            None
        };
        self.write(&mut doc)?;
        Ok(key)
    }
}
