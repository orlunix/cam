use cam_core::{
    process,
    runtime::{Environment, Runtime},
};
use std::{
    ffi::{OsStr, OsString},
    fs,
    os::unix::{
        ffi::{OsStrExt, OsStringExt},
        fs::PermissionsExt,
    },
    path::PathBuf,
    time::Duration,
};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        let root = std::env::temp_dir().join(format!("camc-unix-env-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&root).unwrap();
        fs::set_permissions(&root, fs::Permissions::from_mode(0o700)).unwrap();
        Self(root)
    }
    fn env(&self) -> Environment {
        Environment::from_os([
            ("HOME".into(), self.0.as_os_str().to_owned()),
            ("PATH".into(), "/usr/bin:/bin".into()),
            (
                "BYTE_VALUE".into(),
                OsString::from_vec(b"literal\xff\n".to_vec()),
            ),
        ])
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn environment_json_retains_bytes_without_replacing_unicode_or_escape_text() {
    let fixture = Fixture::new();
    let mut env = fixture.env();
    env.insert("LITERAL".into(), "\\udcff".into());
    env.insert("UNICODE".into(), "�".into());
    let json = serde_json::to_string(&env).unwrap();
    let restored: Environment = serde_json::from_str(&json).unwrap();
    assert_eq!(restored, env);
    let valid: Environment = serde_json::from_value(serde_json::json!({"A":"B"})).unwrap();
    assert_eq!(valid.get_str("A"), Some("B"));
}

#[test]
fn credential_selection_rejects_selected_binary_values_without_changing_precedence() {
    let fixture = Fixture::new();
    let paths = cam_core::paths::CamPaths::from_home(&fixture.0);
    fs::create_dir(&paths.cam_dir).unwrap();
    fs::write(
        paths.cam_dir.join("token.env"),
        "OPENAI_API_KEY=file-token\n",
    )
    .unwrap();
    let resolve = |env: &Environment, cli: Option<&str>| {
        cam_core::api::token::resolve(
            &paths,
            env,
            "OPENAI_API_KEY",
            &["OPENAI_API_KEY".into()],
            cli,
            None,
            None,
        )
    };
    let mut env = fixture.env();
    // An unrelated opaque variable must neither panic nor affect credentials.
    env.insert("OPENAI_API_KEY".into(), "env-token".into());
    let token = resolve(&env, None).unwrap();
    assert_eq!(token.expose(), "env-token");
    assert_eq!(token.source, "env:OPENAI_API_KEY");

    // A selected opaque value must not silently fall back to another token.
    env.insert(
        "OPENAI_API_KEY".into(),
        OsString::from_vec(b"private-credential-\xff".to_vec()),
    );
    let error = resolve(&env, None).unwrap_err().to_string();
    assert!(error.contains("OPENAI_API_KEY"));
    assert!(error.contains("not UTF-8"));
    assert!(!error.contains("private-credential"));
    let token = resolve(&env, Some("cli-token")).unwrap();
    assert_eq!(token.expose(), "cli-token");
    assert_eq!(token.source, "cli");

    // Empty values retain file fallback; normalized aliases retain lookup order.
    env.insert("OPENAI_API_KEY".into(), "  ".into());
    assert_eq!(resolve(&env, None).unwrap().expose(), "file-token");
    env.remove("OPENAI_API_KEY");
    env.insert("openai-api-key".into(), "alias-token".into());
    assert_eq!(resolve(&env, None).unwrap().expose(), "alias-token");
    env.insert(
        "openai-api-key".into(),
        OsString::from_vec(b"private-alias-\xff".to_vec()),
    );
    assert!(resolve(&env, None).is_err());
}

#[tokio::test]
async fn subprocess_environment_and_stdout_keep_every_original_byte() {
    let fixture = Fixture::new();
    let env = fixture.env();
    let result = process::run_with(
        "/bin/sh".as_ref(),
        &["-c".into(), "printf '%s' \"$BYTE_VALUE\"".into()],
        Some(&env),
        None,
        Duration::from_secs(3),
    )
    .await
    .unwrap();
    assert!(result.success);
    assert_eq!(result.stdout_bytes, b"literal\xff\n");
}

#[tokio::test]
async fn login_capture_and_current_environment_fallback_preserve_bytes() {
    let fixture = Fixture::new();
    let dumper = fixture.0.join("dump");
    fs::write(
        &dumper,
        "#!/bin/sh\nprintf '__CAMC_NATIVE_ENV_V1__\\000'\nexec /usr/bin/env -0\n",
    )
    .unwrap();
    fs::set_permissions(&dumper, fs::Permissions::from_mode(0o700)).unwrap();
    let inherited = fixture.env();
    let captured = Runtime::capture(
        inherited.clone(),
        Some("/bin/sh".into()),
        None,
        &dumper,
        Duration::from_secs(3),
    )
    .await;
    assert_eq!(captured.source, "login_shell");
    assert_eq!(
        captured.env.get("BYTE_VALUE").unwrap().as_bytes(),
        b"literal\xff\n"
    );
    let fallback = Runtime::capture(
        inherited,
        Some("/bin/sh".into()),
        None,
        &fixture.0.join("missing"),
        Duration::from_secs(3),
    )
    .await;
    assert_eq!(fallback.source, "current_env_fallback");
    assert_eq!(
        fallback.env.get("BYTE_VALUE").unwrap().as_bytes(),
        b"literal\xff\n"
    );
}

#[test]
fn raw_overrides_and_variable_expansion_are_literal_and_ordered() {
    let fixture = Fixture::new();
    let mut runtime = Runtime::explicit(fixture.env(), "/bin/sh".into());
    runtime
        .apply_overrides_os(&[
            OsString::from_vec(b"A=\xfe${BYTE_VALUE}$(false)".to_vec()),
            "B=$A:${UNSET}".into(),
        ])
        .unwrap();
    assert_eq!(
        runtime.env.get("A").unwrap().as_bytes(),
        b"\xfeliteral\xff\n$(false)"
    );
    assert_eq!(
        runtime.env.get("B").unwrap().as_bytes(),
        b"\xfeliteral\xff\n$(false):"
    );
    assert!(runtime
        .apply_overrides_os(&[OsString::from_vec(b"A=x\0y".to_vec())])
        .is_err());
}

#[test]
fn path_resolution_and_server_socket_expansion_use_os_paths() {
    let fixture = Fixture::new();
    let directory = fixture.0.join(OsStr::from_bytes(b"bin-\xff"));
    fs::create_dir(&directory).unwrap();
    let binary = directory.join("fixture-tool");
    fs::write(&binary, "#!/bin/sh\nexit 0\n").unwrap();
    fs::set_permissions(&binary, fs::Permissions::from_mode(0o700)).unwrap();
    let mut env = fixture.env();
    env.insert("PATH".into(), directory.as_os_str().to_owned());
    let runtime = Runtime::explicit(env, "/bin/sh".into());
    assert_eq!(runtime.resolve("fixture-tool"), Some(binary));
    let paths = cam_core::paths::CamPaths::from_home(&fixture.0);
    assert_eq!(
        cam_core::server_client::expand_os(OsStr::from_bytes(b"~/socket-\xff"), &paths),
        fixture.0.join(OsStr::from_bytes(b"socket-\xff"))
    );
}
