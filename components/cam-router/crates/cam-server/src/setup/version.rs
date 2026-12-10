use super::{Context, Error, Result};
use serde_json::Value;
use std::{fmt, path::Path};
pub fn python_program(path: &Path) -> bool {
    use std::io::Read;
    let mut bytes = [0u8; 256];
    std::fs::File::open(path)
        .and_then(|mut file| file.read(&mut bytes))
        .ok()
        .map(|n| {
            bytes[..n]
                .split(|b| *b == b'\n')
                .next()
                .map(|line| {
                    line.starts_with(b"#!") && String::from_utf8_lossy(line).contains("python")
                })
                .unwrap_or(false)
        })
        .unwrap_or(false)
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord)]
pub struct Version(pub [u64; 3]);
impl Version {
    pub fn parse(text: &str) -> Result<Self> {
        let fields = text.split('.').collect::<Vec<_>>();
        if fields.len() != 3
            || fields
                .iter()
                .any(|s| s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()))
        {
            return Err(Error("invalid_version"));
        }
        Ok(Self([
            fields[0].parse().map_err(|_| Error("invalid_version"))?,
            fields[1].parse().map_err(|_| Error("invalid_version"))?,
            fields[2].parse().map_err(|_| Error("invalid_version"))?,
        ]))
    }
    pub fn zero(self) -> bool {
        self == Self::default()
    }
}
impl fmt::Display for Version {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}.{}.{}", self.0[0], self.0[1], self.0[2])
    }
}
pub async fn server(ctx: &Context, path: &Path) -> Version {
    checked_server(ctx, path).await.unwrap_or_default()
}
pub async fn checked_server(ctx: &Context, path: &Path) -> Result<Version> {
    match std::fs::symlink_metadata(path) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Version::default()),
        Err(_) => return Err(Error("server_version_unavailable")),
        Ok(_) => {}
    }
    let out = ctx.command(path, &["version"], 5).await
        .map_err(|_| Error("server_version_unavailable"))?;
    if !out.success {
        return Err(Error("server_version_unavailable"));
    }
    out.stdout
        .trim()
        .strip_prefix("cam-server ")
        .and_then(|s| Version::parse(s).ok())
        .ok_or(Error("server_version_unavailable"))
}
pub async fn cli(ctx: &Context, path: &Path) -> Result<Version> {
    match std::fs::symlink_metadata(path) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Version::default()),
        Err(_) => return Err(Error("camc_version_unavailable")),
        Ok(_) => {}
    }
    if let Ok(out) = ctx.command(path, &["version"], 8).await {
        if out.success {
            for line in out.stdout.lines() {
                if let Some(value) = line
                    .strip_prefix("camc v")
                    .and_then(|s| s.split_whitespace().next())
                    .and_then(|s| Version::parse(s).ok())
                {
                    return Ok(value);
                }
            }
        }
    }
    Err(Error("camc_version_unavailable"))
}
pub async fn sdk(ctx: &Context, backend: &Value, server: &Path) -> Version {
    if !backend.is_object() {
        return Version::default();
    }
    // The configured Python SDK can differ from the router's own native SDK.
    // Match server_setup.py and preserve the existing backend engine.
    if backend["module_path"].as_str().filter(|s| !s.is_empty()).is_some()
        || backend["python"].as_str().filter(|s| !s.is_empty()).is_some() {
        let package = Path::new(backend["module_path"].as_str().unwrap_or("")).join("camc_pkg");
        if !package.join("server_worker.py").is_file() {
            return Version::default();
        }
        return std::fs::read_to_string(package.join("__init__.py")).ok()
            .and_then(|text| text.lines().find_map(|line| line.strip_prefix("__version__ = \"")
                .and_then(|value| value.split_once('"'))
                .and_then(|(value, _)| Version::parse(value).ok())))
            .unwrap_or_default();
    }
    let program = backend["executable"]
        .as_str()
        .filter(|s| !s.is_empty())
        .map(Path::new)
        .unwrap_or(server);
    if let Ok(out) = ctx.command(program, &["version", "--json"], 5).await {
        if out.success {
            if let Some(version) = serde_json::from_str::<Value>(&out.stdout)
                .ok()
                .and_then(|v| {
                    v["sdk_version"]
                        .as_str()
                        .and_then(|s| Version::parse(s).ok())
                })
            {
                return version;
            }
        }
    }
    cli(ctx, program).await.unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn strict_versions_keep_numeric_ordering() {
        assert!(Version::parse("1.10.0").unwrap() > Version::parse("1.2.99").unwrap());
        for invalid in ["", "1.2", "v1.2.3", "1.2.3-rc", "1.2.3\n", "1..3", "1.2.-3"] {
            assert!(Version::parse(invalid).is_err(), "{invalid}");
        }
    }

    #[tokio::test]
    async fn unreadable_existing_cli_is_not_missing() {
        use std::os::unix::fs::{symlink, PermissionsExt};
        let home = std::env::temp_dir().join(format!("cam-version-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir(&home).unwrap();
        let ctx = Context { home: home.clone(), hostname: "fixture".into(), architecture: "x86_64".into(),
            env: cam_core::runtime::Environment::new(), cwd: home.clone() };
        let path = home.join("camc");
        assert!(cli(&ctx, &path).await.unwrap().zero());
        for text in ["#!/bin/sh\nexit 1\n", "#!/bin/sh\necho 'Python 3.12.2'\n", "#!/bin/sh\necho 'camc v1.2.228'; exit 1\n"] {
            std::fs::write(&path, text).unwrap();
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o700)).unwrap();
            assert_eq!(cli(&ctx, &path).await.unwrap_err().0, "camc_version_unavailable");
        }
        std::fs::remove_file(&path).unwrap();
        symlink(home.join("gone"), &path).unwrap();
        assert!(cli(&ctx, &path).await.is_err());
        std::fs::remove_dir_all(home).unwrap();
    }

    #[tokio::test]
    async fn python_sdk_version_comes_from_configured_package_not_router() {
        let home = std::env::temp_dir().join(format!("cam-sdk-version-{}", uuid::Uuid::new_v4().simple()));
        let package = home.join("sdk/camc_pkg");
        std::fs::create_dir_all(&package).unwrap();
        std::fs::write(package.join("server_worker.py"), "").unwrap();
        let ctx = Context {home:home.clone(),hostname:"fixture".into(),architecture:"x86_64".into(),
            env:cam_core::runtime::Environment::new(),cwd:home.clone()};
        let backend = serde_json::json!({"python":"/bin/python3","module_path":home.join("sdk")});
        for version in ["1.2.3", "99.0.0"] {
            std::fs::write(package.join("__init__.py"),format!("__version__ = \"{version}\"\n")).unwrap();
            assert_eq!(sdk(&ctx,&backend,&home.join("no-router")).await,Version::parse(version).unwrap());
        }
        std::fs::remove_file(package.join("server_worker.py")).unwrap();
        assert!(sdk(&ctx,&backend,&home.join("no-router")).await.zero());
        std::fs::remove_dir_all(home).unwrap();
    }

    #[tokio::test]
    async fn unknown_existing_server_version_is_an_error_not_an_install_request() {
        use std::os::unix::fs::PermissionsExt;
        let home = std::env::temp_dir().join(format!("cam-router-version-{}", uuid::Uuid::new_v4().simple()));
        std::fs::create_dir(&home).unwrap();
        let ctx = Context {home:home.clone(),hostname:"fixture".into(),architecture:"x86_64".into(),
            env:cam_core::runtime::Environment::new(),cwd:home.clone()};
        let path = home.join("cam-server");
        assert!(checked_server(&ctx,&path).await.unwrap().zero());
        for text in ["#!/bin/sh\necho unknown\n", "#!/bin/sh\necho 'cam-server 0.1.18'; exit 1\n"] {
            std::fs::write(&path,text).unwrap();
            std::fs::set_permissions(&path,std::fs::Permissions::from_mode(0o700)).unwrap();
            assert_eq!(checked_server(&ctx,&path).await.unwrap_err().0,"server_version_unavailable");
        }
        std::fs::remove_dir_all(home).unwrap();
    }
}
