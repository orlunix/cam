//! OS SSH adapter for legacy tunnel control. Remote command paths are quoted;
//! native executables run directly, without an assumed remote Python or bash.
use super::{daemon::Daemon, invalid, Context};
use crate::{io_error, process, Result};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    ffi::OsString,
    fs,
    path::{Path, PathBuf},
    process::Stdio,
    time::Duration,
};
use tokio::io::AsyncWriteExt;

pub fn target(machine: &Value) -> Result<String> {
    let host = machine["host"]
        .as_str()
        .filter(|s| {
            !s.is_empty()
                && !s.starts_with('-')
                && !s.chars().any(|c| c.is_whitespace() || c == '\0')
        })
        .ok_or_else(|| invalid("SSH machine has an invalid host"))?;
    Ok(match machine["user"].as_str().filter(|s| !s.is_empty()) {
        Some(user)
            if !user.starts_with('-') && !user.chars().any(|c| c.is_whitespace() || c == '\0') =>
        {
            format!("{user}@{host}")
        }
        Some(_) => return Err(invalid("invalid SSH user")),
        None => host.into(),
    })
}
pub fn control_path(context: &Context, machine: &Value) -> PathBuf {
    let key = serde_json::to_vec(&serde_json::json!([
        machine["name"],
        machine["user"],
        machine["host"],
        machine["port"]
    ]))
    .unwrap();
    let hash = format!("{:x}", Sha256::digest(key));
    context.node_dir().join(format!("ssh-{}", &hash[..12]))
}
pub fn options(context: &Context, machine: &Value, forward: bool) -> Result<Vec<OsString>> {
    let mut args = Vec::new();
    if let Some(port) = machine.get("port").filter(|v| !v.is_null() && **v != 0) {
        let port = port
            .as_u64()
            .and_then(|n| u16::try_from(n).ok())
            .or_else(|| port.as_str()?.parse::<u16>().ok())
            .filter(|n| *n > 0)
            .ok_or_else(|| invalid("invalid SSH port"))?;
        args.extend(["-p".into(), port.to_string().into()]);
    }
    if let Some(key) = machine["key_file"].as_str().filter(|s| !s.is_empty()) {
        args.extend([
            "-i".into(),
            crate::server_client::expand(key, &context.paths).into_os_string(),
        ]);
    }
    for option in [
        "ConnectTimeout=10".into(),
        "StrictHostKeyChecking=no".into(),
        format!("ControlPath={}", control_path(context, machine).display()),
        format!("ControlMaster={}", if forward { "yes" } else { "no" }),
        "ControlPersist=no".into(),
        "BatchMode=yes".into(),
    ] {
        args.extend(["-o".into(), option.into()]);
    }
    if forward {
        for option in [
            "ServerAliveInterval=30",
            "ServerAliveCountMax=3",
            "ExitOnForwardFailure=yes",
        ] {
            args.extend(["-o".into(), option.into()]);
        }
    }
    Ok(args)
}
pub fn forward_args(
    context: &Context,
    machine: &Value,
    local: u16,
    remote: u16,
) -> Result<Vec<OsString>> {
    let mut args = vec![
        "-N".into(),
        "-T".into(),
        "-L".into(),
        format!("127.0.0.1:{local}:127.0.0.1:{remote}").into(),
    ];
    args.extend(options(context, machine, true)?);
    args.push(target(machine)?.into());
    Ok(args)
}
pub fn remote_path(path: &str) -> String {
    if path == "~" {
        "\"$HOME\"".into()
    } else if let Some(path) = path.strip_prefix("~/") {
        format!("\"$HOME\"/{}", shell_words::quote(path))
    } else {
        shell_words::quote(if path.is_empty() { "." } else { path }).into_owned()
    }
}
pub fn remote_home(machine: &Value) -> String {
    machine["remote_home"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or("~")
        .into()
}
pub fn camc_path(machine: &Value) -> String {
    machine["camc_path"]
        .as_str()
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .unwrap_or_else(|| format!("{}/.cam/camc", remote_home(machine).trim_end_matches('/')))
}
pub fn serve_command(machine: &Value) -> String {
    let home = remote_path(&remote_home(machine));
    let path = camc_path(machine);
    let path = if !path.starts_with('/') && !path.starts_with('~') && !path.contains('/') {
        format!("./{path}")
    } else {
        path
    };
    let path = remote_path(&path);
    let script = format!("export HOME={home}; exec {path} tunnel serve --ensure");
    format!("/bin/sh -c {}", shell_words::quote(&script))
}
impl Daemon {
    pub fn ssh_program(&self) -> Result<PathBuf> {
        process::executable_in_path(
            "ssh".as_ref(),
            self.context
                .env
                .get("PATH")
                .map(OsString::from)
                .unwrap_or_default()
                .as_os_str(),
        )
        .ok_or_else(|| invalid("ssh executable is unavailable"))
    }
    pub async fn ssh_run(
        &self,
        machine: &Value,
        command: &str,
        seconds: u64,
    ) -> Result<process::Output> {
        let mut args = options(&self.context, machine, false)?;
        args.push(target(machine)?.into());
        args.push(command.into());
        let mut env = self.context.env.clone();
        env.insert(
            "HOME".into(),
            self.context.paths.home.as_os_str().to_owned(),
        );
        process::run_with(
            &self.ssh_program()?,
            &args,
            Some(&env),
            None,
            Duration::from_secs(seconds),
        )
        .await
    }
    async fn upload(
        &self,
        machine: &Value,
        source: &Path,
        destination: &str,
        executable: bool,
    ) -> Result<()> {
        let bytes = fs::read(source).map_err(|e| io_error(source, e))?;
        let destination = remote_path(destination);
        let suffix = uuid::Uuid::new_v4().simple().to_string();
        let expected = bytes.len();
        let script=format!("umask 077; dest={destination}; mkdir -p \"$(dirname \"$dest\")\" || exit 1; tmp=\"$dest.camc-{suffix}\"; trap 'rm -f -- \"$tmp\"' EXIT HUP INT TERM; cat >\"$tmp\" && test \"$(wc -c <\"$tmp\")\" -eq {expected} && chmod {} \"$tmp\" && mv -f -- \"$tmp\" \"$dest\"",if executable {"755"} else {"600"});
        let remote = format!("/bin/sh -c {}", shell_words::quote(&script));
        let mut args = options(&self.context, machine, false)?;
        args.push("-T".into());
        args.push(target(machine)?.into());
        args.push(remote.into());
        let program = self.ssh_program()?;
        let mut command = tokio::process::Command::new(&program);
        command
            .args(args)
            .env_clear()
            .envs(&self.context.env)
            .env("HOME", &self.context.paths.home)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        let mut child = command.spawn().map_err(|e| io_error(&program, e))?;
        let mut stdin = child.stdin.take().unwrap();
        let task = async {
            let input = async move {
                stdin.write_all(&bytes).await?;
                drop(stdin);
                Ok::<(), std::io::Error>(())
            };
            let ((), output) = tokio::try_join!(input, child.wait_with_output())
                .map_err(|e| io_error(&program, e))?;
            if !output.status.success() {
                return Err(invalid("native remote file sync failed"));
            }
            Ok(())
        };
        tokio::time::timeout(Duration::from_secs(60), task)
            .await
            .map_err(|_| invalid("native remote file sync timed out"))?
    }
    /// The existing keeper syncs once after a failed ensure. Never copy an x86
    /// executable to another architecture or substitute installed Python.
    pub async fn sync_remote(&self, machine: &Value) -> Result<()> {
        let arch = self.ssh_run(machine, "uname -m", 10).await?;
        let remote = arch.stdout.trim();
        let local = std::env::consts::ARCH;
        let matches = match local {
            "aarch64" => matches!(remote, "aarch64" | "arm64"),
            "x86_64" => matches!(remote, "x86_64" | "amd64"),
            "riscv64" => remote == "riscv64",
            other => remote == other,
        };
        if !arch.success || !matches {
            return Err(invalid("remote architecture needs its matching native camc artifact; nothing was overwritten"));
        }
        self.upload(machine, &self.executable, &camc_path(machine), true)
            .await?;
        let configs = self.context.paths.cam_dir.join("configs");
        for path in super::files(&configs)
            .into_iter()
            .filter(|p| p.extension().and_then(|s| s.to_str()) == Some("toml") && p.is_file())
        {
            let basename = path
                .file_name()
                .unwrap()
                .to_str()
                .ok_or_else(|| invalid("config filename is not UTF-8"))?;
            let destination = format!(
                "{}/.cam/configs/{basename}",
                remote_home(machine).trim_end_matches('/')
            );
            self.upload(machine, &path, &destination, false).await?;
        }
        Ok(())
    }
}
