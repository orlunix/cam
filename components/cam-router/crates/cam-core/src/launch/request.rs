//! Native and historical Python launch requests. Never report input values:
//! pending files may contain one-shot credentials and literal environment data.
use super::*;
use cam_json::{unix_json as json, UnixValue as Value};

fn optional(value: Option<&Value>) -> Value {
    value
        .filter(|v| !v.is_null() && v.as_str() != Some(""))
        .cloned()
        .unwrap_or(Value::Null)
}
fn default(value: Option<&Value>, fallback: Value) -> Value {
    value.filter(|v| !v.is_null()).cloned().unwrap_or(fallback)
}
fn unsupported(value: &Value) -> bool {
    !value.is_null() && value.as_str() != Some("")
}

pub(super) fn decode(value: Value) -> Result<Request> {
    let object = value
        .as_object()
        .ok_or_else(|| invalid("Invalid launch request"))?;
    let legacy = object.contains_key(b"_launch_id".as_slice());
    if legacy && object.contains_key(b"options".as_slice()) {
        return Err(invalid("Ambiguous launch request format"));
    }
    let options = if legacy {
        &value
    } else {
        value
            .get("options")
            .ok_or_else(|| invalid("Invalid native launch request"))?
    };
    if options.get("node").map(unsupported).unwrap_or(false) {
        return Err(invalid("Pending launch requests with remote-node options require their native migration; no tool started"));
    }
    let request = if legacy {
        let isolate = match options.get("isolate_tool_home") {
            None | Some(Value::Null) => Value::Null,
            Some(Value::Bool(value)) => json!(value),
            Some(value) if value.as_i64() == Some(0) => json!(false),
            Some(value) if value.as_i64() == Some(1) => json!(true),
            _ => return Err(invalid("Invalid launch isolation option")),
        };
        let tool = match options.get("tool") {
            None | Some(Value::Null) => json!("codex"),
            Some(Value::String(value)) if value.is_empty() => json!("codex"),
            Some(value) => value.clone(),
        };
        let mut mapped = json!({
            "tool":tool,"path":options.get("path"),"name":optional(options.get("name")),
            "prompt":default(options.get("prompt"),json!("")),
            "resume_session":optional(options.get("resume_session")),
            "system_prompt":optional(options.get("system_prompt")),"system_file":optional(options.get("system_file")),
            "tool_dir":optional(options.get("tool_dir")),"tool_env":default(options.get("tool_env"),json!([])),
            "tool_args":default(options.get("tool_args"),json!([])),"tool_launcher":options.get("tool_launcher"),
            "use_env_tool":default(options.get("use_env_tool"),json!(false)),"isolate_tool_home":isolate,
            "tags":default(options.get("tag").or_else(||options.get("tags")),json!([])),
            "auto_exit":default(options.get("auto_exit"),json!(false)),"auto_exit_enable":default(options.get("auto_exit_enable"),json!(false)),
            "reboot":default(options.get("_reboot").or_else(||options.get("reboot")),json!(false)),
            "api":optional(options.get("api")),"api_token":optional(options.get("api_token")),
            "no_default_api":default(options.get("no_default_api"),json!(false))
        });
        // Preserve explicit false/zero, but reject wrong-shaped option lists.
        for name in ["tool_env", "tool_args", "tags"] {
            if !mapped[name]
                .as_array()
                .map(|values| values.iter().all(Value::is_string))
                .unwrap_or(false)
            {
                return Err(invalid("Invalid launch argument or environment list"));
            }
        }
        let options: RunOptions = mapped
            .take()
            .into_typed()
            .map_err(|_| invalid("Invalid legacy launch options"))?;
        Request {
            options,
            launch_id: object
                .get(b"_launch_id".as_slice())
                .and_then(Value::as_str)
                .ok_or_else(|| invalid("Missing launch generation"))?
                .into(),
        }
    } else {
        value
            .into_typed()
            .map_err(|_| invalid("Invalid native launch request"))?
    };
    if !id_valid(&request.launch_id) {
        return Err(invalid("Invalid launch generation"));
    }
    request
        .options
        .validate()
        .map_err(|_| invalid("Invalid launch options"))?;
    Ok(request)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn unix_system_file_roundtrips_and_failed_replay_keeps_the_requested_path() {
        use std::os::unix::ffi::OsStrExt;
        let path = UnixPath::from(Path::new(std::ffi::OsStr::from_bytes(b"/tmp/persona-\xff")));
        let raw = json!({"_launch_id":"abc12345","path":"/tmp/work","tool":"claude","tool_launcher":"manual","system_file":path});
        let request = decode(raw).unwrap();
        assert_eq!(request.options.system_file.as_ref(), Some(&path));
        let encoded = Value::from_serialize(&request).unwrap();
        assert_eq!(
            decode(encoded).unwrap().options.system_file.as_ref(),
            Some(&path)
        );
        let mut record = AgentRecord::new(json!({"id":"abc12345","context_path":"/tmp/work","task":{
            "tool":"claude","name":"fixture","system_prompt":"","system_prompt_source":system_source(&path)
        }})).unwrap();
        assert_eq!(
            RunOptions::from_record(&record)
                .unwrap()
                .system_file
                .as_ref(),
            Some(&path)
        );
        let mut task = record.get("task").unwrap().clone();
        task["system_prompt"] = "stored text".into();
        record.merge_unix(json!({"task":task}).as_object().unwrap());
        assert!(RunOptions::from_record(&record)
            .unwrap()
            .system_file
            .is_none());
    }

    #[test]
    fn legacy_conversion_keeps_all_supported_options_and_masks_invalid_values() {
        let base = json!({"_launch_id":"abc12345","path":"/tmp/work space","tool":"claude","prompt":"literal\n中文",
            "name":"Legacy","tool_launcher":"manual","tool_env":["TOKEN=private-token"],"tool_args":["--extra 'literal value'"],
            "tag":["a","b"],"_reboot":true,"use_env_tool":true,"auto_exit":true,"auto_exit_enable":true,
            "system_file":"/tmp/persona","system_prompt":"fallback","tool_dir":"/tmp", "isolate_tool_home":1,
            "api":"fixture","api_token":"one-shot-secret","no_default_api":true,"resume_session":"saved-session","extension":{"preserve":true}});
        let request = decode(base.clone()).unwrap();
        assert_eq!(request.launch_id, "abc12345");
        assert_eq!(request.options.prompt, "literal\n中文");
        assert_eq!(
            request.options.resume_session.as_deref(),
            Some("saved-session")
        );
        assert_eq!(request.options.tags, vec!["a", "b"]);
        assert!(
            request.options.reboot
                && request.options.use_env_tool
                && request.options.auto_exit
                && request.options.auto_exit_enable
                && request.options.no_default_api
        );
        assert_eq!(request.options.isolate_tool_home, Some(true));
        assert_eq!(
            request.options.api_token.as_deref(),
            Some("one-shot-secret")
        );
        assert_eq!(
            request.options.system_file.as_deref(),
            Some(Path::new("/tmp/persona"))
        );
        for (key, value) in [
            ("isolate_tool_home", json!(7)),
            ("tool_env", json!(["TOKEN=private-token", 1])),
            ("path", json!(null)),
            ("api_token", json!(["one-shot-secret"])),
            ("tool_env", json!(["private-token name=value"])),
            ("resume_session", json!(["private-token"])),
        ] {
            let mut changed = base.clone();
            changed[key] = value;
            let error = decode(changed).err().unwrap().to_string();
            assert!(!error.contains("one-shot-secret") && !error.contains("private-token"));
        }
        for key in ["node"] {
            let mut changed = base.clone();
            changed[key] = json!("unsupported");
            assert!(decode(changed).is_err());
        }
        let mut changed = base;
        changed["options"] = json!({});
        assert!(decode(changed).is_err());
    }
}
