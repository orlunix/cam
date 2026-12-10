//! Verify a release completely before publishing any managed entry.
use super::{files, version, Context, Error, Request, Result, Version};
use serde_json::json;
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeSet,
    fs::{self, OpenOptions},
    io::{Cursor, Read, Write},
    os::unix::fs::OpenOptionsExt,
    path::{Component, Path, PathBuf},
};

const MAX_BUNDLE: u64 = 32 * 1024 * 1024;
struct Staging(PathBuf);
impl Drop for Staging {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
pub async fn install(
    ctx: &Context,
    req: &Request,
    root: &Path,
    upload: Option<&[u8]>,
) -> Result<PathBuf> {
    let size = req
        .size
        .filter(|s| *s > 0 && *s <= MAX_BUNDLE)
        .ok_or(Error("invalid_bundle"))?;
    let data = if let Some(path) = &req.bundle {
        let mut data = Vec::new();
        fs::File::open(path)?
            .take(size + 1)
            .read_to_end(&mut data)?;
        data
    } else {
        upload.ok_or(Error("bundle_checksum"))?.to_vec()
    };
    if data.len() as u64 != size
        || req.sha256.as_deref() != Some(&format!("{:x}", Sha256::digest(&data)))
    {
        return Err(Error("bundle_checksum"));
    }
    let target = req
        .target
        .as_deref()
        .ok_or(Error("unsupported_architecture"))?;
    if target != ctx.target() {
        return Err(Error("unsupported_architecture"));
    }
    let releases = root.join("releases").join(target);
    files::private_dir(&releases)?;
    let release = releases.join(format!(
        "v{}-{}",
        req.version,
        &req.sha256.as_ref().unwrap()[..12]
    ));
    let staging = Staging(releases.join(format!(".upload-{}", uuid::Uuid::new_v4().simple())));
    files::private_dir(&staging.0)?;
    let mut archive = tar::Archive::new(Cursor::new(&data));
    let mut names = BTreeSet::new();
    let mut total = 0u64;
    for entry in archive.entries().map_err(|_| Error("invalid_bundle"))? {
        let mut entry = entry.map_err(|_| Error("invalid_bundle"))?;
        let path = entry
            .path()
            .map_err(|_| Error("invalid_bundle"))?
            .into_owned();
        let name = path.to_str().ok_or(Error("invalid_bundle"))?.to_owned();
        let length = entry.size();
        total = total.checked_add(length).ok_or(Error("invalid_bundle"))?;
        if !entry.header().entry_type().is_file()
            || path
                .components()
                .any(|part| !matches!(part, Component::Normal(_)))
            || !matches!(name.as_str(), "cam-server" | "camc") && !name.starts_with("sdk/")
            || !names.insert(name.clone())
            || names.len() > 2048
            || total > 64 * 1024 * 1024
        {
            return Err(Error("invalid_bundle"));
        }
        let destination = staging.0.join(&path);
        files::private_dir(destination.parent().unwrap())?;
        let mut output = OpenOptions::new()
            .create_new(true)
            .write(true)
            .mode(if matches!(name.as_str(), "cam-server" | "camc") {
                0o700
            } else {
                0o600
            })
            .open(&destination)?;
        let copied = std::io::copy(&mut entry, &mut output)?;
        if copied != length {
            return Err(Error("invalid_bundle"));
        }
    }
    if version::server(ctx, &staging.0.join("cam-server")).await != Version::parse(&req.version)? {
        return Err(Error("bundle_version"));
    }
    if let Some(value) = &req.camc_version {
        let camc = staging.0.join("camc");
        if version::cli(ctx, &camc).await? != Version::parse(value)? {
            return Err(Error("bundle_camc_version"));
        }
        if let Some(expected) = &req.camc_sha256 {
            if format!("{:x}", Sha256::digest(fs::read(&camc)?)) != *expected {
                return Err(Error("bundle_camc_checksum"));
            }
        }
    }
    if let Some(value) = &req.sdk_version {
        let backend = json!({"executable":staging.0.join("camc")});
        if version::sdk(ctx, &backend, &staging.0.join("cam-server")).await < Version::parse(value)?
        {
            return Err(Error("bundle_sdk_version"));
        }
    }
    if files::exists(&release) {
        files::private_dir(&release)?;
        for name in &names {
            let path = release.join(name);
            let info = fs::symlink_metadata(&path).map_err(|_| Error("release_conflict"))?;
            if !info.is_file() || fs::read(&path)? != fs::read(staging.0.join(name))? {
                return Err(Error("release_conflict"));
            }
        }
    } else {
        fs::rename(&staging.0, &release)?;
    }
    let mut manifest = serde_json::to_value(req)?;
    manifest.as_object_mut().unwrap().retain(|k, _| {
        [
            "version",
            "target",
            "size",
            "sha256",
            "camc_version",
            "sdk_version",
            "camc_sha256",
            "server_sha256",
            "camc_engine",
        ]
        .contains(&k.as_str())
    });
    for (name, bytes) in [
        ("cam-server.bundle", data),
        ("cam-server.bundle.json", serde_json::to_vec(&manifest)?),
    ] {
        let path = release.join(name);
        if !files::exists(&path) {
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(path)?;
            file.write_all(&bytes)?;
        }
    }
    Ok(release)
}

#[cfg(test)]
mod tests {
    use super::*;
    struct Fixture(PathBuf);
    impl Fixture {
        fn new() -> Self {
            let path = std::env::temp_dir().join(format!(
                "cam-native-bundle-{}",
                uuid::Uuid::new_v4().simple()
            ));
            files::private_dir(&path).unwrap();
            Self(path)
        }
        fn context(&self) -> Context {
            let mut env = cam_core::runtime::Environment::new();
            env.insert("PATH".into(), "/usr/bin:/bin".into());
            Context {
                home: self.0.clone(),
                hostname: "fixture".into(),
                architecture: std::env::consts::ARCH.into(),
                env,
                cwd: self.0.clone(),
            }
        }
        fn request(&self, data: &[u8]) -> Request {
            Request {
                mode: "install".into(),
                version: crate::VERSION.into(),
                target: Some(self.context().target()),
                size: Some(data.len() as u64),
                sha256: Some(format!("{:x}", Sha256::digest(data))),
                camc_version: Some("1.2.199".into()),
                sdk_version: Some("1.2.199".into()),
                ..Default::default()
            }
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    fn archive(entries: &[(&str, &[u8], tar::EntryType)]) -> Vec<u8> {
        let mut output = tar::Builder::new(Vec::new());
        for (name, data, kind) in entries {
            let mut header = tar::Header::new_gnu();
            header.set_size(data.len() as u64);
            header.set_mode(0o700);
            header.set_entry_type(*kind);
            header.as_mut_bytes()[..name.len()].copy_from_slice(name.as_bytes());
            header.set_cksum();
            output.append(&header, *data).unwrap();
        }
        output.into_inner().unwrap()
    }
    fn valid() -> Vec<u8> {
        let server = format!("#!/bin/sh\necho 'cam-server {}'\n", crate::VERSION);
        archive(&[
            ("cam-server", server.as_bytes(), tar::EntryType::Regular),
            (
                "camc",
                b"#!/bin/sh\necho 'camc v1.2.199'\n",
                tar::EntryType::Regular,
            ),
        ])
    }
    #[tokio::test]
    async fn native_release_reuse_keeps_unlisted_cache_and_detects_changed_members() {
        let f = Fixture::new();
        let data = valid();
        let req = f.request(&data);
        let release = install(&f.context(), &req, &f.0, Some(&data))
            .await
            .unwrap();
        fs::write(release.join("generated-cache"), "keep").unwrap();
        assert_eq!(
            install(&f.context(), &req, &f.0, Some(&data))
                .await
                .unwrap(),
            release
        );
        assert_eq!(
            fs::read_to_string(release.join("generated-cache")).unwrap(),
            "keep"
        );
        fs::write(release.join("camc"), "changed").unwrap();
        assert_eq!(
            install(&f.context(), &req, &f.0, Some(&data))
                .await
                .unwrap_err()
                .0,
            "release_conflict"
        );
    }
    #[tokio::test]
    async fn incomplete_wrong_architecture_and_unsafe_tar_never_publish_a_release() {
        let f = Fixture::new();
        let data = valid();
        let req = f.request(&data);
        assert_eq!(
            install(&f.context(), &req, &f.0, Some(&data[..data.len() - 1]))
                .await
                .unwrap_err()
                .0,
            "bundle_checksum"
        );
        let mut wrong = req.clone();
        wrong.target = Some("wrong-linux-musl".into());
        assert_eq!(
            install(&f.context(), &wrong, &f.0, Some(&data))
                .await
                .unwrap_err()
                .0,
            "unsupported_architecture"
        );
        for entries in [
            vec![("../outside", b"bad".as_slice(), tar::EntryType::Regular)],
            vec![("cam-server", b"".as_slice(), tar::EntryType::Symlink)],
            vec![
                ("camc", b"one".as_slice(), tar::EntryType::Regular),
                ("camc", b"two".as_slice(), tar::EntryType::Regular),
            ],
        ] {
            let data = archive(&entries);
            let req = f.request(&data);
            assert_eq!(
                install(&f.context(), &req, &f.0, Some(&data))
                    .await
                    .unwrap_err()
                    .0,
                "invalid_bundle"
            );
        }
        assert!(!f.0.join("releases/outside").exists());
        assert!(
            fs::read_dir(f.0.join("releases").join(f.context().target()))
                .unwrap()
                .next()
                .is_none()
        );
    }
}
