//! Managed API selection and tool preparation. Secrets stay in this in-memory
//! object; only an allowlisted metadata projection may enter agents.json.
use super::{
    catalog, invalid,
    profiles::{Document, Store},
    runtime as api_runtime, string_or, token,
};
use crate::{adapter::Adapter, paths::CamPaths, process, runtime::Runtime, runtime_home, Result};
use serde_json::{json, Value};

pub struct Requested {
    pub name: String,
    pub source: &'static str,
}
pub fn requested(
    doc: &Document,
    tool: &str,
    explicit: Option<&str>,
    no_default: bool,
) -> Option<Requested> {
    if let Some(name) = explicit.filter(|s| !s.is_empty()) {
        return (!name.trim().is_empty()).then(|| Requested {
            name: name.trim().into(),
            source: "cli",
        });
    }
    if no_default {
        return None;
    }
    doc.default_name(tool).map(|name| Requested {
        name,
        source: "default",
    })
}

pub struct Resolved {
    pub plan: Value,
    pub source: &'static str,
    token: token::Token,
    doc: Document,
}
impl Resolved {
    pub async fn resolve<E: token::Variables + ?Sized>(
        paths: &CamPaths,
        tool: &str,
        requested: &Requested,
        env: &E,
        cli_token: Option<&str>,
    ) -> Result<Self> {
        let store = Store::new(paths);
        // The source resolver rereads the sorted store after API-name selection.
        let mut doc = store.ensure()?;
        let key = doc.resolve(&requested.name)?;
        api_runtime::validate_run(
            &doc,
            tool,
            if requested.source == "default" {
                &key
            } else {
                &requested.name
            },
        )?;
        if doc.data["apis"][&key]["enabled"] == false {
            let mut cancel = process::cancellation_receiver();
            tokio::select! {
                _ = catalog::check(paths, env) => {},
                _ = process::wait_cancelled(&mut cancel) => return Err(invalid("Launch cancelled")),
            }
            process::check_cancelled()?;
            doc = store.ensure()?;
            if requested.source == "default" && doc.data["apis"][&key]["enabled"] == false {
                return Err(invalid(format!(
                    "Default API {key:?} for tool {tool:?} is disabled ({}). Run: camc api check",
                    string_or(&doc.data["apis"][&key]["enabled_reason"], "disabled")
                )));
            }
        }
        let name = if requested.source == "default" {
            &key
        } else {
            &requested.name
        };
        let plan = api_runtime::resolve_enabled_plan(paths, &doc, tool, name)?;
        let names = crate::adapter::strings(plan.get("env_names"));
        let token = token::resolve(
            paths,
            env,
            &string_or(&plan["auth_key"], "inference_hub"),
            &names,
            cli_token,
            plan["token_file"].as_str(),
            plan["token_key"].as_str(),
        )?;
        if token.is_empty() {
            let names = if names.is_empty() {
                vec!["INFERENCE_HUB_TOKEN".into()]
            } else {
                names
            };
            return Err(invalid(format!(
                "No API token for provider {} (set {} in ~/.cam/token.env)",
                string_or(&plan["provider"], ""),
                names.into_iter().take(3).collect::<Vec<_>>().join(" or ")
            )));
        }
        Ok(Self {
            plan,
            source: requested.source,
            token,
            doc,
        })
    }
    pub fn apply_environment(&self, tool: &str, runtime: &mut Runtime) {
        let overrides = self.plan["env"]
            .as_object()
            .into_iter()
            .flatten()
            .filter_map(|(k, v)| v.as_str().map(|v| (k.clone(), v.to_owned())))
            .collect();
        for (key, value) in api_runtime::apply_token(tool, &overrides, &self.token) {
            if value.is_empty() {
                runtime.env.remove(&key);
            } else {
                runtime.env.insert(key, value.into());
            }
        }
    }
    pub fn metadata(&self) -> Value {
        let mut metadata = json!({"selection_source":self.source,"token_source":self.token.source});
        for field in ["name", "provider", "model", "mode", "route", "client_model"] {
            metadata[field] = self.plan.get(field).cloned().unwrap_or(Value::Null);
        }
        metadata["base_url"] = self.plan["local_base_url"].clone();
        metadata
    }
    pub fn validate_home(&self, adapter: &Adapter, isolate: Option<bool>) -> Result<()> {
        let format = adapter.data["runtime"]["overlay"]["config_format"]
            .as_str()
            .unwrap_or("");
        if !["", "codex"].contains(&format) {
            return Err(invalid("unsupported runtime-home API format"));
        }
        if !adapter.data["runtime"]["overlay"]["config_format"]
            .as_str()
            .unwrap_or("")
            .is_empty()
            && !isolate.unwrap_or_else(|| adapter.boolean("adapter", "isolate_tool_home", false))
        {
            return Err(invalid(
                "this adapter's API configuration requires an isolated tool home",
            ));
        }
        Ok(())
    }
    pub fn configure_home(
        &self,
        paths: &CamPaths,
        id: &str,
        adapter: &Adapter,
        storage: &mut Option<Value>,
        base_url: &str,
    ) -> Result<()> {
        let spec = &adapter.data["runtime"]["overlay"];
        match spec["config_format"].as_str().unwrap_or("") {
            "" => Ok(()),
            "codex" => {
                let overlay = storage
                    .as_mut()
                    .and_then(|s| s.get_mut("overlay"))
                    .ok_or_else(|| {
                        invalid("this adapter's API configuration requires an isolated tool home")
                    })?;
                match api_runtime::configure_codex(
                    paths,
                    id,
                    overlay,
                    spec,
                    &self.doc,
                    &string_or(&self.plan["name"], ""),
                    base_url,
                ) {
                    Ok(info) => {
                        overlay["api_config"] = info;
                        Ok(())
                    }
                    Err(error) => {
                        let _ = runtime_home::remove(overlay, id);
                        Err(error)
                    }
                }
            }
            _ => Err(invalid("unsupported runtime-home API format")),
        }
    }
}
