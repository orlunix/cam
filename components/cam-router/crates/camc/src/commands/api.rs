use crate::{
    grammar,
    output::{self, Failure},
};
use cam_core::{api::profiles::Store, paths::CamPaths};
use clap::ArgMatches;
use serde_json::Value;
fn fail(error: impl std::fmt::Display) -> Failure {
    Failure::new(1, error.to_string())
}
fn text(value: &Value) -> String {
    match value {
        Value::String(s) => s.clone(),
        Value::Null => "None".into(),
        _ => value.to_string(),
    }
}
fn joined(value: &Value) -> String {
    cam_core::adapter::strings(Some(value)).join(",")
}

pub async fn api(args: &ArgMatches, paths: &CamPaths, json: bool) -> Result<(), Failure> {
    let contract = grammar::contract();
    let spec = contract
        .parser
        .commands
        .iter()
        .find(|s| s.name == "api")
        .unwrap();
    let value = Value::Object(
        grammar::namespace(spec, args).map_err(|error| Failure::new(2, error.to_string()))?,
    );
    // The legacy nested show parser owns its --json default, including when
    // it overrides a root --json. Keep both accepted forms compatible.
    let json = value.get("json").and_then(Value::as_bool).unwrap_or(json);
    let store = Store::new(paths);
    match value["api_cmd"].as_str() {
        Some("list") => {
            let rows = store
                .ensure()
                .map_err(fail)?
                .list(value["all"].as_bool().unwrap_or(false))
                .map_err(fail)?;
            if json {
                return output::print_json(&rows);
            }
            if rows.as_array().unwrap().is_empty() {
                return output::write("No APIs configured (edit ~/.cam/api-models.json)\n");
            }
            for row in rows.as_array().unwrap() {
                let mut suffix = String::new();
                for (field, label) in [
                    ("aliases", "aliases"),
                    ("available_endpoints", "endpoints"),
                    ("tools", "tools"),
                ] {
                    let items = joined(&row[field]);
                    if !items.is_empty() {
                        suffix.push_str(&format!(" {label}={items}"));
                    }
                }
                output::write(&format!(
                    "{:<18} {:<40} {}{suffix}\n",
                    text(&row["name"]),
                    text(&row["model"]),
                    if row["enabled"] == false {
                        "disabled"
                    } else {
                        "enabled"
                    }
                ))?;
            }
            Ok(())
        }
        Some("default") => match value["default_cmd"].as_str() {
            Some("set") => {
                let tool = value["tool"].as_str().unwrap_or("claude");
                let name = value["name"]
                    .as_str()
                    .ok_or_else(|| fail("API name is required"))?;
                let key = store.set_default(tool, Some(name)).map_err(fail)?.unwrap();
                output::write(&format!("Default API for {tool} set to {key}\n"))
            }
            Some("clear") => {
                let tool = value["tool"]
                    .as_str()
                    .ok_or_else(|| fail("--tool is required (claude or codex)"))?;
                store.set_default(tool, None).map_err(fail)?;
                output::write(&format!("Default API cleared for {tool} (login path)\n"))
            }
            Some("show") => {
                let rows = store.ensure().map_err(fail)?.defaults().map_err(fail)?;
                if json {
                    return output::print_json(&rows);
                }
                for row in rows.as_array().unwrap() {
                    let tool = row["tool"].as_str().unwrap();
                    if row["mode"] == "login" {
                        output::write(&format!("{tool:<8} (login)\n"))?;
                        continue;
                    }
                    let choices = cam_core::adapter::strings(row.get("apis"));
                    let choices = if choices.len() > 1 {
                        format!(" choices={}", choices[1..].join(","))
                    } else {
                        String::new()
                    };
                    let reason = row["reason"]
                        .as_str()
                        .filter(|s| !s.is_empty())
                        .unwrap_or("unknown");
                    output::write(&format!(
                        "{tool:<8} {} ({}, {reason}{choices})\n",
                        text(&row["api"]),
                        if row["enabled"] == true {
                            "enabled"
                        } else {
                            "disabled"
                        }
                    ))?;
                }
                Ok(())
            }
            _ => Err(fail("usage: camc api default {set,clear,show} ...")),
        },
        Some("check") => {
            let env = cam_core::api::token::ProcessVariables::inherited();
            let result = cam_core::api::catalog::check(paths, &env)
                .await
                .map_err(fail)?;
            let failed = !result["error"].is_null() && result["reachable"] != true;
            if json {
                output::print_json(&result)?;
                return if failed {
                    Err(Failure::new(1, ""))
                } else {
                    Ok(())
                };
            }
            if failed {
                return Err(fail(text(&result["error"])));
            }
            output::write(&format!(
                "Provider {}: reachable ({} models, token={}, metadata={} apis)\n",
                text(&result["provider"]),
                text(&result["model_count"]),
                text(&result["token_source"]),
                result["metadata_updated"].as_u64().unwrap_or(0)
            ))?;
            if let Some(error) = result.get("metadata_error") {
                output::write(&format!("  metadata sync: partial ({})\n", text(error)))?;
            }
            for row in result["apis"].as_array().into_iter().flatten() {
                output::write(&format!(
                    "  {:<18} {} ({})\n",
                    text(&row["name"]),
                    if cam_core::record::json_truthy(&row["enabled"]) {
                        "ok"
                    } else {
                        "off"
                    },
                    text(&row["reason"])
                ))?;
            }
            Ok(())
        }
        _ => Err(fail("usage: camc api {list,check,default} ...")),
    }
}
