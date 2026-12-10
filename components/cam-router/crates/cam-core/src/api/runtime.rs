//! API launch policy and private tool configuration. HTTP proxy startup is a
//! separate lifetime, and resolved credentials never enter serializable plans.
use super::{
    integer, invalid, metadata, policy, profiles::Document, routing, string_or, token::Token, truth,
};
use crate::{file, io_error, paths::CamPaths, runtime_home, Result};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs,
    path::{Component, Path, PathBuf},
};

pub fn claude_home(paths: &CamPaths) -> Result<PathBuf> {
    let home = paths.cam_dir.join("claude-api");
    let settings_path = home.join("settings.json");
    let config_path = home.join(".claude.json");
    if settings_path.is_file() && config_path.is_file() {
        return Ok(home);
    }
    file::ensure_parent(&settings_path)?;
    let mut settings = json!({"theme":"dark"});
    let mut config = json!({"numStartups":1,"customApiKeyResponses":{"approved":["sk-camc-local"],"rejected":[]},"tipsHistory":{"new-user-warmup":1}});
    let mut donors = fs::read_dir(&paths.cam_dir)
        .into_iter()
        .flatten()
        .filter_map(|e| e.ok())
        .filter(|e| e.file_name().to_string_lossy().starts_with("claude-"))
        .map(|e| e.path())
        .collect::<Vec<_>>();
    donors.sort();
    if let Some(donor) = donors.first() {
        if let Ok(bytes) = fs::read(donor.join("settings.json")) {
            if let Ok(value) = cam_json::parse(&bytes) {
                settings = value;
            }
        }
        if let Ok(bytes) = fs::read(donor.join(".claude.json")) {
            if let Ok(value) = cam_json::parse(&bytes) {
                let startup = if truth(&value["numStartups"]) {
                    integer(&value["numStartups"])
                } else {
                    Some(json!(1))
                };
                if let Some(startup) = startup {
                    config["numStartups"] = if startup.as_i64().map(|n| n < 1).unwrap_or(false) {
                        json!(1)
                    } else {
                        startup
                    };
                    if value["customApiKeyResponses"].is_object() {
                        let mut approved = value["customApiKeyResponses"]["approved"]
                            .as_array()
                            .cloned()
                            .unwrap_or_default();
                        if !approved.contains(&json!("sk-camc-local")) {
                            approved.push(json!("sk-camc-local"));
                        }
                        config["customApiKeyResponses"] = json!({"approved":approved,"rejected":value["customApiKeyResponses"]["rejected"].as_array().cloned().unwrap_or_default()});
                    }
                    if value["tipsHistory"].is_object() {
                        config["tipsHistory"] = value["tipsHistory"].clone();
                    }
                }
            }
        }
    }
    for (path, value) in [(&settings_path, &settings), (&config_path, &config)] {
        let mut bytes = super::json_bytes(value)?;
        bytes.push(b'\n');
        file::atomic_write(path, &bytes)?;
    }
    Ok(home)
}
pub fn resolve_enabled_plan(
    paths: &CamPaths,
    doc: &Document,
    tool: &str,
    requested: &str,
) -> Result<Value> {
    let name = validate_run(doc, tool, requested)?;
    let entry = &doc.data["apis"][&name];
    build_enabled_plan(paths, doc, tool, &name, entry)
}
pub fn validate_run(doc: &Document, tool: &str, requested: &str) -> Result<String> {
    let name = doc.resolve(requested)?;
    let entry = &doc.data["apis"][&name];
    if let Some(models) = entry["client_models"].as_object() {
        for (client, alias) in models {
            if alias.as_str() == Some(requested) && client != tool {
                return Err(invalid(format!(
                    "API {requested:?} is not supported for tool {tool:?}"
                )));
            }
        }
    }
    if !["claude", "codex"].contains(&tool) {
        return Err(invalid(
            "--api is currently only supported for Claude and Codex",
        ));
    }
    let curated = crate::adapter::strings(policy().get("curated_order"));
    if entry["allow_run"] != true && !curated.contains(&name) {
        return Err(invalid(format!(
            "API {name:?} is not supported for --api; custom providers require allow_run=true"
        )));
    }
    Ok(name)
}
fn build_enabled_plan(
    paths: &CamPaths,
    doc: &Document,
    tool: &str,
    name: &str,
    entry: &Value,
) -> Result<Value> {
    if entry["enabled"] == false {
        return Err(invalid(format!(
            "API {name:?} is disabled ({})",
            string_or(&entry["enabled_reason"], "disabled")
        )));
    }
    let provider_name = string_or(&entry["provider"], "");
    if provider_name.is_empty() {
        return Err(invalid(format!("API {name:?} has no provider")));
    }
    let provider = doc.data["providers"]
        .get(&provider_name)
        .ok_or_else(|| invalid(format!("unknown provider {provider_name:?}")))?;
    if !doc.supports(tool, name)? {
        return Err(invalid(format!(
            "API {name:?} is not supported for tool {tool:?}"
        )));
    }
    let (endpoints, suffix) = doc.tool_config(tool)?;
    let route = routing::plan(tool, provider, entry, Some(&json!(endpoints)), &suffix)?;
    let model = string_or(&entry["model"], name);
    let client_model = string_or(&entry["client_models"][tool], &model);
    let mut env = json!({"_API_USE_RESOLVED_TOKEN":"1"});
    if tool == "claude" {
        env["ANTHROPIC_BASE_URL"] =
            json!(string_or(&route["local_base_url"], "").trim_end_matches('/'));
        env["ANTHROPIC_MODEL"] = json!(client_model);
        env["CLAUDE_CONFIG_DIR"] = json!(claude_home(paths)?);
        env["ANTHROPIC_AUTH_TOKEN"] = json!("");
        let meta = metadata::resolve(doc, name, "")?;
        if let Some(rows) = metadata::claude_context(name, &meta)?.as_object() {
            env.as_object_mut().unwrap().extend(rows.clone());
        }
    } else {
        env["CAMC_CODEX_API_KEY"] = json!("");
    }
    Ok(
        json!({"name":name,"tool":tool,"provider":provider_name,"model":entry.get("model").cloned().unwrap_or(Value::Null),"client_model":client_model,"proxy_required":true,"mode":route["mode"],"local_base_url":route["local_base_url"],"tool_protocol":route["tool_protocol"],"api_endpoint":route["api_endpoint"],"available_endpoints":entry.get("available_endpoints").cloned().unwrap_or(json!([])),"base_url_suffix":route["base_url_suffix"],"upstream_base_url":string_or(&provider["base_url"],"").trim_end_matches('/'),"auth_key":string_or(&provider["auth_key"],"inference_hub"),"env_names":provider.get("env_names").filter(|v| truth(v)).cloned().unwrap_or(json!([])),"token_file":provider.get("token_file").cloned().unwrap_or(Value::Null),"token_key":provider.get("token_key").cloned().unwrap_or(Value::Null),"reasoning_mapping":entry["reasoning"]["mapping"].get("codex").filter(|v| truth(v)).cloned().unwrap_or(json!({})),"env":env}),
    )
}
pub fn apply_token(
    tool: &str,
    env: &BTreeMap<String, String>,
    token: &Token,
) -> BTreeMap<String, String> {
    let mut env = env.clone();
    env.remove("_API_USE_RESOLVED_TOKEN");
    match tool {
        "claude" => {
            env.remove("ANTHROPIC_API_KEY");
            env.insert("ANTHROPIC_AUTH_TOKEN".into(), token.expose().into());
        }
        "codex" => {
            env.insert("CAMC_CODEX_API_KEY".into(), token.expose().into());
        }
        _ => (),
    }
    env
}
pub fn without_codex_overrides(content: &str, provider: &str) -> String {
    let table = regex::Regex::new(r"^\[([^\]]+)\]\s*(?:#.*)?$").unwrap();
    let top = regex::Regex::new(r"^(model|model_provider|model_catalog_json)\s*=").unwrap();
    let provider = format!("model_providers.{provider}");
    let mut section = String::new();
    let mut result = String::new();
    for line in content.split_inclusive('\n') {
        let stripped = line.trim();
        if let Some(captures) = table.captures(stripped) {
            section = captures[1].trim().into();
        }
        if section == provider
            || section.starts_with(&format!("{provider}."))
            || (section.is_empty() && top.is_match(stripped))
        {
            continue;
        }
        result.push_str(line);
    }
    result
}
fn private_asset(home: &Path, name: &str) -> Result<PathBuf> {
    let path = Path::new(name);
    if name.is_empty()
        || path
            .components()
            .any(|p| !matches!(p, Component::Normal(_)))
    {
        return Err(invalid(
            "API configuration must stay inside the owned tool home",
        ));
    }
    let mut current = home.to_owned();
    for component in path.components() {
        current.push(component.as_os_str());
        if fs::symlink_metadata(&current)
            .map(|m| m.file_type().is_symlink())
            .unwrap_or(false)
        {
            return Err(invalid("API configuration must be a private snapshot"));
        }
    }
    Ok(current)
}
pub fn configure_codex(
    paths: &CamPaths,
    owner: &str,
    home_info: &Value,
    spec: &Value,
    doc: &Document,
    profile: &str,
    base_url: &str,
) -> Result<Value> {
    let home = runtime_home::owned_path(home_info, owner)?.ok_or_else(|| {
        invalid("this adapter's API configuration requires an isolated tool home")
    })?;
    let base_url = base_url.trim_end_matches('/');
    if base_url.is_empty() {
        return Err(invalid("Codex API runtime requires a proxy base URL"));
    }
    let name = doc.resolve(profile)?;
    let entry = &doc.data["apis"][&name];
    let model = string_or(&entry["model"], &name);
    let config_name = spec["config_file"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or("config.toml");
    let catalog_name = spec["catalog_file"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or("camc-model-catalog.json");
    let wire = spec["wire_api"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or("responses");
    let config = private_asset(&home, config_name)?;
    let catalog = private_asset(&home, catalog_name)?;
    let template=metadata::load_template(paths).ok_or_else(|| invalid("Codex model catalog template 'gpt-5.5' not found; run `codex` once to populate models_cache.json"))?;
    let models = metadata::catalog(doc, &name, &template, Some(wire), "")?;
    metadata::write_catalog(&catalog, &models)?;
    let existing = match fs::read_to_string(&config) {
        Ok(text) => text,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => String::new(),
        Err(error) => return Err(io_error(&config, error)),
    };
    let (marker, body) = if existing.starts_with("# camc-runtime-home:") {
        let (first, body) = existing.split_once('\n').unwrap_or((&existing, ""));
        (format!("{first}\n"), body)
    } else {
        (String::new(), existing.as_str())
    };
    let body = without_codex_overrides(body, "camc-ihub");
    let mut content = format!(
        "{marker}model = {}\nmodel_provider = \"camc-ihub\"\nmodel_catalog_json = {}\n\n",
        json!(model),
        json!(catalog.to_string_lossy())
    );
    if !body.trim().is_empty() {
        content.push_str(body.trim_end());
        content.push_str("\n\n");
    }
    content.push_str(&format!("[model_providers.camc-ihub]\nname = \"CAM Inference Hub\"\nbase_url = {}\nenv_key = \"CAMC_CODEX_API_KEY\"\nwire_api = {}\n",json!(base_url),json!(wire)));
    file::atomic_write(&config, content.as_bytes())?;
    Ok(json!({"format":"codex","config_file":config_name,"catalog_file":catalog_name}))
}
