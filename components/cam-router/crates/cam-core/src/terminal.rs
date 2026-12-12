use crate::paths::CamPaths;
use crate::process;
use crate::record::AgentRecord;
use crate::store::AgentStore;
use crate::{Error, Result};
use std::ffi::{OsStr, OsString};
use std::fs;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::MetadataExt;
use std::path::{Component, Path, PathBuf};
use std::time::Duration;

/// A refused local connection proves a leftover socket has no listener. Check
/// inode/ctime again before unlinking; successful/unknown probes retain it.
pub async fn unlink_stale_socket(path: &Path) -> Result<bool> {
    use std::os::unix::fs::FileTypeExt;
    let before = match fs::symlink_metadata(path) {
        Ok(info) => info,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(crate::io_error(path, error)),
    };
    if !before.file_type().is_socket() || before.uid() != unsafe { libc::getuid() } {
        return Ok(false);
    }
    // bind() precedes listen(): ECONNREFUSED can describe a new server.
    if socket_bound(path) != Some(false) {
        return Ok(false);
    }
    match tokio::time::timeout(
        Duration::from_secs(1),
        tokio::net::UnixStream::connect(path),
    )
    .await
    {
        Ok(Err(error)) if error.kind() == std::io::ErrorKind::ConnectionRefused => (),
        _ => return Ok(false),
    }
    let after = match fs::symlink_metadata(path) {
        Ok(info) => info,
        Err(_) => return Ok(false),
    };
    if (
        before.dev(),
        before.ino(),
        before.ctime(),
        before.ctime_nsec(),
    ) != (after.dev(), after.ino(), after.ctime(), after.ctime_nsec())
        || !after.file_type().is_socket()
        || after.uid() != before.uid()
        || socket_bound(path) != Some(false)
    {
        return Ok(false);
    }
    match fs::remove_file(path) {
        Ok(()) => Ok(true),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(crate::io_error(path, error)),
    }
}

fn socket_bound(path: &Path) -> Option<bool> {
    let contents = fs::read_to_string("/proc/net/unix").ok()?;
    Some(contents.lines().skip(1).any(|line| {
        let bytes = line.as_bytes();
        let mut offset = 0;
        for _ in 0..7 {
            while bytes
                .get(offset)
                .map(u8::is_ascii_whitespace)
                .unwrap_or(false)
            {
                offset += 1;
            }
            while bytes
                .get(offset)
                .map(|b| !b.is_ascii_whitespace())
                .unwrap_or(false)
            {
                offset += 1;
            }
        }
        while bytes
            .get(offset)
            .map(u8::is_ascii_whitespace)
            .unwrap_or(false)
        {
            offset += 1;
        }
        &bytes[offset..] == path.as_os_str().as_bytes()
    }))
}

#[derive(Clone, Debug)]
pub struct Tmux {
    pub program: PathBuf,
    pub socket: Option<PathBuf>,
    pub session: String,
}

fn check_session(session: &str) -> Result<()> {
    if session.is_empty()
        || session.contains('\0')
        || Path::new(session).components().count() != 1
        || !matches!(
            Path::new(session).components().next(),
            Some(Component::Normal(_))
        )
    {
        return Err(Error::InvalidInput("Invalid tmux session name".into()));
    }
    Ok(())
}

pub(crate) struct RenamedSession {
    previous: Tmux,
    current: Tmux,
    alias: Option<(PathBuf, u64, u64)>,
}
impl RenamedSession {
    pub fn socket(&self) -> Option<&Path> {
        self.alias
            .as_ref()
            .map(|(path, _, _)| path.as_path())
            .or(self.current.socket.as_deref())
    }
    pub async fn rollback(&self) -> Result<()> {
        // Cleanup must work even after the initiating operation was cancelled.
        let (_sender, receiver) = tokio::sync::watch::channel(false);
        process::with_cancellation(receiver, self.current.rename_to(&self.previous.session))
            .await?;
        if let Some((path, device, inode)) = &self.alias {
            if fs::symlink_metadata(path)
                .map(|m| m.dev() == *device && m.ino() == *inode && m.file_type().is_symlink())
                .unwrap_or(false)
            {
                fs::remove_file(path).map_err(|error| crate::io_error(path, error))?;
            }
        }
        Ok(())
    }
}

impl Tmux {
    pub fn resolve(
        store: &AgentStore,
        paths: &CamPaths,
        session: &str,
        fallback: PathBuf,
    ) -> Result<Self> {
        let record = store.get(session)?;
        Self::for_record(record.as_ref(), paths, session, fallback)
    }

    pub fn for_record(
        record: Option<&AgentRecord>,
        paths: &CamPaths,
        session: &str,
        fallback: PathBuf,
    ) -> Result<Self> {
        check_session(session)?;
        let socket = record
            .and_then(|record| record.text("tmux_socket"))
            .filter(|path| !path.is_empty())
            .map(PathBuf::from)
            .filter(|path| path.exists())
            .or_else(|| {
                paths
                    .socket_dirs
                    .iter()
                    .map(|dir| dir.join(format!("{session}.sock")))
                    .find(|path| path.exists())
            });
        let stored = record
            .and_then(|a| a.text("tmux_bin"))
            .map(PathBuf::from)
            .filter(|path| path.exists());
        let program = stored
            .or_else(|| socket.as_ref().and_then(|sock| owning_binary(sock)))
            .unwrap_or(fallback);
        // Keep resolution read-only for now: probing a terminal must never
        // overwrite a concurrently rebooted record with an old whole-record save.
        Ok(Self {
            program,
            socket,
            session: session.into(),
        })
    }

    fn base(&self) -> Vec<OsString> {
        match &self.socket {
            Some(socket) => vec!["-u".into(), "-S".into(), socket.as_os_str().to_owned()],
            None => Vec::new(),
        }
    }

    async fn rename_to(&self, name: &str) -> Result<()> {
        let id = self
            .exact_session_id()
            .await?
            .ok_or_else(|| Error::InvalidInput("Exact tmux session not found".into()))?;
        let mut args = self.base();
        args.extend([
            "rename-session".into(),
            "-t".into(),
            id.clone().into(),
            name.into(),
        ]);
        let result = process::run(&self.program, &args, Duration::from_secs(3)).await;
        let expected = Tmux {
            session: name.into(),
            ..self.clone()
        };
        // tmux 2.7 can apply the rename, then fail with "no current client".
        // Verify the same session ID's actual name even after command failure.
        let (_sender, receiver) = tokio::sync::watch::channel(false);
        if process::with_cancellation(receiver, expected.exact_session_id())
            .await?
            .as_deref()
            == Some(id.as_str())
        {
            return Ok(());
        }
        match result {
            Err(error) => Err(error),
            Ok(output) => Err(Error::CommandFailed {
                program: self.program.clone(),
                code: output.code,
                stderr: format!("tmux rename could not be verified: {}", output.stderr),
            }),
        }
    }

    /// Preserve the old private socket (the server remains bound there) and
    /// create a sibling alias for normal lookups under the renamed session.
    pub(crate) async fn rename(&self, name: &str) -> Result<RenamedSession> {
        check_session(name)?;
        let alias = self
            .socket
            .as_ref()
            .map(|socket| socket.with_file_name(format!("{name}.sock")));
        if let Some(alias) = &alias {
            match fs::symlink_metadata(alias) {
                Ok(_) => {
                    return Err(Error::InvalidInput(
                        "Renamed socket alias already exists".into(),
                    ))
                }
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => (),
                Err(error) => return Err(crate::io_error(alias, error)),
            }
        }
        // Resolve an exact name to its server-local ID, avoiding prefix matches.
        self.rename_to(name).await?;
        let mut renamed = RenamedSession {
            previous: self.clone(),
            current: Tmux {
                session: name.into(),
                ..self.clone()
            },
            alias: None,
        };
        if let (Some(socket), Some(alias)) = (&self.socket, alias) {
            let target = socket.file_name().unwrap();
            if let Err(error) = std::os::unix::fs::symlink(target, &alias) {
                let rollback = renamed.rollback().await;
                return Err(Error::InvalidInput(format!(
                    "Cannot create renamed socket alias: {error}; rollback: {rollback:?}"
                )));
            }
            let metadata = match fs::symlink_metadata(&alias) {
                Ok(metadata) => metadata,
                Err(error) => {
                    renamed.rollback().await?;
                    return Err(crate::io_error(&alias, error));
                }
            };
            renamed.alias = Some((alias, metadata.dev(), metadata.ino()));
        }
        Ok(renamed)
    }

    fn target(&self) -> String {
        format!("{}:0.0", self.session)
    }

    pub async fn activity(&self) -> Result<Option<i64>> {
        let mut args = self.base();
        args.extend([
            "display-message".into(),
            "-p".into(),
            "-t".into(),
            self.session.clone().into(),
            "-F".into(),
            "#{session_activity}".into(),
        ]);
        let output = process::checked(&self.program, &args, Duration::from_secs(2)).await?;
        Ok(output
            .stdout
            .trim()
            .parse::<i64>()
            .ok()
            .filter(|epoch| *epoch > 0))
    }

    pub async fn exists(&self) -> bool {
        self.probe_session().await.unwrap_or(false)
    }

    pub(crate) async fn probe_exact(&self) -> Result<bool> {
        self.exact_session_id().await.map(|id| id.is_some())
    }

    async fn session_probe(&self, args: &[OsString], timeout: Duration) -> Result<process::Output> {
        for attempt in 0..3 {
            let output = process::run(&self.program, args, timeout).await?;
            // tmux 2.7 can drop a connection or lose its current target while
            // shutting down. Confirm absence with another bounded read.
            if attempt < 2
                && output.code == Some(1)
                && ["lost server", "no current target"]
                    .iter()
                    .any(|message| output.stderr.to_lowercase().contains(message))
            {
                tokio::time::sleep(Duration::from_millis(50)).await;
                continue;
            }
            return Ok(output);
        }
        unreachable!()
    }

    async fn exact_session_id(&self) -> Result<Option<String>> {
        let mut args = self.base();
        args.extend([
            "list-sessions".into(),
            "-F".into(),
            "#{session_id}\t#{session_name}".into(),
        ]);
        let output = self.session_probe(&args, Duration::from_secs(3)).await?;
        if output.success {
            return Ok(output
                .stdout
                .lines()
                .filter_map(|line| line.split_once('\t'))
                .find(|(id, name)| {
                    *name == self.session
                        && id
                            .strip_prefix('$')
                            .map(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
                            .unwrap_or(false)
                })
                .map(|(id, _)| id.to_owned()));
        }
        let error = output.stderr.to_lowercase();
        if output.code == Some(1)
            && [
                "no server running",
                "no sessions",
                "connection refused",
                "no such file or directory",
            ]
            .iter()
            .any(|s| error.contains(s))
        {
            return Ok(None);
        }
        Err(Error::CommandFailed {
            program: self.program.clone(),
            code: output.code,
            stderr: output.stderr,
        })
    }

    /// Distinguish a positively absent session from an unusable tmux command.
    pub async fn probe_session(&self) -> Result<bool> {
        let mut args = self.base();
        args.extend([
            "has-session".into(),
            "-t".into(),
            self.session.clone().into(),
        ]);
        let output = self.session_probe(&args, Duration::from_secs(15)).await?;
        if output.success {
            return Ok(true);
        }
        let error = output.stderr.to_lowercase();
        if output.code == Some(1)
            && [
                "no server running",
                "no sessions",
                "can't find session",
                "connection refused",
                "no such file or directory",
            ]
            .iter()
            .any(|message| error.contains(message))
        {
            return Ok(false);
        }
        Err(Error::CommandFailed {
            program: self.program.clone(),
            code: output.code,
            stderr: output.stderr,
        })
    }

    pub fn attach_command(&self) -> std::process::Command {
        let mut command = std::process::Command::new(&self.program);
        command
            .args(self.base())
            .args(["attach", "-t", &self.session]);
        command
    }

    /// Create the user's interactive shell first. The worker command is pasted
    /// afterwards, so all environment/launcher preparation happens in pane 0.
    pub async fn create_shell(
        &self,
        workdir: &Path,
        env: &crate::runtime::Environment,
        config: &Path,
        command: &[String],
    ) -> Result<()> {
        let mut args = vec!["-u".into(), "-f".into(), config.as_os_str().to_owned()];
        if let Some(socket) = &self.socket {
            args.extend(["-S".into(), socket.as_os_str().to_owned()]);
        }
        args.extend(
            [
                "new-session",
                "-d",
                "-x",
                "220",
                "-y",
                "50",
                "-s",
                &self.session,
                "-c",
            ]
            .map(OsString::from),
        );
        args.push(workdir.as_os_str().to_owned());
        let output = process::run_with(
            &self.program,
            &args,
            Some(env),
            Some(workdir),
            Duration::from_secs(10),
        )
        .await?;
        if !output.success {
            return Err(Error::InvalidInput("Failed to create tmux shell".into()));
        }
        if command.is_empty() {
            return Ok(());
        }
        self.start_command(command).await
    }

    /// Paste a CLI worker command into the existing shell, retaining its pane.
    pub async fn start_command(&self, command: &[String]) -> Result<()> {
        let line = command
            .iter()
            .map(|s| shell_words::quote(s).into_owned())
            .collect::<Vec<_>>()
            .join(" ");
        // tmux's startup paste uses a buffer: some older SITE-A builds have
        // dropped sessions on literal send-keys during shell startup.
        let buffer = format!("camc-start-{}", uuid::Uuid::new_v4().simple());
        let mut set = self.base();
        set.extend([
            "set-buffer".into(),
            "-b".into(),
            buffer.clone().into(),
            "--".into(),
            line.clone().into(),
        ]);
        let set = process::run(&self.program, &set, Duration::from_secs(5)).await?;
        if set.success {
            let mut paste = self.base();
            paste.extend([
                "paste-buffer".into(),
                "-d".into(),
                "-b".into(),
                buffer.into(),
                "-t".into(),
                self.target().into(),
            ]);
            process::checked(&self.program, &paste, Duration::from_secs(5)).await?;
        } else {
            self.literal(OsStr::new(&line)).await?;
        }
        tokio::time::sleep(Duration::from_millis(150)).await;
        self.key("Enter").await
    }

    pub async fn pane_info(&self, target: Option<&str>, format: &str) -> Result<String> {
        let mut args = self.base();
        args.extend(["display-message".into(), "-p".into()]);
        if let Some(target) = target {
            args.extend(["-t".into(), target.into()]);
        }
        args.push(format.into());
        Ok(
            process::checked(&self.program, &args, Duration::from_secs(5))
                .await?
                .stdout
                .trim()
                .into(),
        )
    }

    pub async fn stop_pane(&self, shell: &Path) -> Result<()> {
        let mut args = self.base();
        args.extend([
            "respawn-pane".into(),
            "-k".into(),
            "-t".into(),
            self.target().into(),
            format!("{} -i", shell_words::quote(&shell.to_string_lossy())).into(),
        ]);
        process::checked(&self.program, &args, Duration::from_secs(10)).await?;
        Ok(())
    }

    pub async fn kill(&self) -> Result<()> {
        if !self.probe_session().await? {
            return Ok(());
        }
        let mut args = self.base();
        args.extend([
            "kill-session".into(),
            "-t".into(),
            self.session.clone().into(),
        ]);
        if let Err(error) = process::checked(&self.program, &args, Duration::from_secs(10)).await {
            if self.probe_session().await? {
                return Err(error);
            }
            return Ok(());
        }
        let deadline = tokio::time::Instant::now() + Duration::from_secs(3);
        while self.probe_session().await? {
            if tokio::time::Instant::now() >= deadline {
                return Err(Error::InvalidInput(
                    "Old tmux is still alive; record and runtime retained".into(),
                ));
            }
            process::check_cancelled()?;
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        Ok(())
    }

    pub async fn cursor_flag(&self) -> Result<Option<u8>> {
        let mut args = self.base();
        args.extend([
            "display-message".into(),
            "-p".into(),
            "-t".into(),
            self.target().into(),
            "#{cursor_flag}".into(),
        ]);
        let value = process::checked(&self.program, &args, Duration::from_secs(2))
            .await?
            .stdout
            .trim()
            .parse::<u8>()
            .ok();
        Ok(value.filter(|v| *v < 2))
    }

    pub async fn pane_process(&self) -> Result<Option<u32>> {
        let mut args = self.base();
        args.extend([
            "display-message".into(),
            "-p".into(),
            "-t".into(),
            self.target().into(),
            "#{pane_pid} #{pane_dead}".into(),
        ]);
        let output = process::checked(&self.program, &args, Duration::from_secs(5)).await?;
        let fields = output.stdout.split_whitespace().collect::<Vec<_>>();
        Ok(if fields.len() == 2 && fields[1] == "0" {
            fields[0].parse().ok()
        } else {
            None
        })
    }
    pub async fn attached(&self) -> Result<bool> {
        let mut args = self.base();
        args.extend([
            "display-message".into(),
            "-p".into(),
            "-t".into(),
            self.session.clone().into(),
            "#{session_attached}".into(),
        ]);
        let output = process::checked(&self.program, &args, Duration::from_secs(3)).await?;
        Ok(output.stdout.trim().parse::<u32>().unwrap_or(0) > 0)
    }
    pub fn server_process_alive(&self) -> bool {
        self.socket
            .as_ref()
            .and_then(|s| owning_binary(s))
            .is_some()
    }

    pub async fn capture(&self, lines: i64, preserve_ansi: bool) -> Result<String> {
        let timeout = Duration::from_secs(if lines <= 0 { 60 } else { 15 });
        let mut args = self.base();
        let capture_index = args.len();
        args.extend(["capture-pane", "-p", "-J"].map(OsString::from));
        if preserve_ansi {
            args.push("-e".into());
        }
        args.extend([
            "-t".into(),
            self.target().into(),
            "-S".into(),
            if lines <= 0 {
                "-".into()
            } else {
                format!("-{lines}").into()
            },
        ]);
        let mut output = process::run(&self.program, &args, timeout).await?.stdout;
        if output.trim().chars().count() < 20 {
            args.insert(capture_index + 1, "-a".into());
            if let Ok(alt) = process::run(&self.program, &args, timeout).await {
                if alt.stdout.trim().chars().count() > output.trim().chars().count() {
                    output = alt.stdout;
                }
            }
        }
        if !preserve_ansi {
            output = strip_ansi(&output);
        }
        Ok(output.trim_end().into())
    }

    pub async fn send(&self, text: &str, enter: bool) -> Result<()> {
        self.send_os(OsStr::new(text), enter).await
    }

    pub async fn send_os(&self, text: &OsStr, enter: bool) -> Result<()> {
        let bytes = text.as_bytes();
        if !text.is_empty() {
            let multiline = bytes.contains(&b'\n');
            if multiline {
                self.literal(OsStr::new("\x1b[200~")).await?;
            }
            // Bound command size without splitting a valid UTF-8 character.
            // Invalid Unix bytes remain literal bytes, as with Python argv.
            let mut remaining = bytes;
            while !remaining.is_empty() {
                let mut end = remaining.len().min(8192);
                if end < remaining.len() {
                    let mut start = end;
                    while start > 0 && end - start < 3 && remaining[start - 1] & 0xc0 == 0x80 {
                        start -= 1;
                    }
                    if start > 0 {
                        start -= 1;
                        if let Err(error) = std::str::from_utf8(&remaining[start..end]) {
                            if error.error_len().is_none() && error.valid_up_to() == 0 {
                                end = start;
                            }
                        }
                    }
                }
                self.literal(OsStr::from_bytes(&remaining[..end])).await?;
                remaining = &remaining[end..];
            }
            if multiline {
                self.literal(OsStr::new("\x1b[201~")).await?;
            }
        }
        if enter {
            if !text.is_empty() {
                let delay = (cam_json::UnixText::from_os(text).char_count() as f64 / 50000.0
                    + 0.15)
                    .clamp(0.15, 2.0);
                tokio::time::sleep(Duration::from_secs_f64(delay)).await;
            }
            self.key("Enter").await?;
        }
        Ok(())
    }

    async fn literal(&self, text: &OsStr) -> Result<()> {
        let mut args = self.base();
        args.extend([
            "send-keys".into(),
            "-t".into(),
            self.target().into(),
            "-l".into(),
            "--".into(),
            text.into(),
        ]);
        process::checked(&self.program, &args, Duration::from_secs(15)).await?;
        Ok(())
    }

    pub async fn key(&self, key: &str) -> Result<()> {
        let mut args = self.base();
        args.extend([
            "send-keys".into(),
            "-t".into(),
            self.target().into(),
            key.into(),
        ]);
        process::checked(&self.program, &args, Duration::from_secs(15)).await?;
        Ok(())
    }
}

fn owning_binary(socket: &Path) -> Option<PathBuf> {
    let entries = fs::read_dir("/proc").ok()?;
    for entry in entries.flatten() {
        if entry
            .file_name()
            .to_str()
            .and_then(|s| s.parse::<u32>().ok())
            .is_none()
        {
            continue;
        }
        let root = entry.path();
        let owner = match root.metadata() {
            Ok(metadata) => metadata.uid(),
            Err(_) => continue,
        };
        if owner != unsafe { libc::getuid() } {
            continue;
        }
        let argv = match fs::read(root.join("cmdline")) {
            Ok(argv) => argv,
            Err(_) => continue,
        };
        if !argv
            .split(|b| *b == 0)
            .any(|arg| arg == socket.as_os_str().as_bytes())
        {
            continue;
        }
        let exe = match fs::read_link(root.join("exe")) {
            Ok(exe) => exe,
            Err(_) => continue,
        };
        if exe
            .file_name()
            .map(|n| n.as_bytes().starts_with(b"tmux"))
            .unwrap_or(false)
            && exe.exists()
        {
            return Some(exe);
        }
    }
    None
}

/// Same escape families as camc_pkg.utils.strip_ansi, without a runtime regex
/// compiler or consuming ordinary UTF-8. Malformed sequences retain their text.
pub fn strip_ansi(text: &str) -> String {
    String::from_utf8(strip_ansi_units(text.as_bytes()))
        .expect("only complete ASCII escape sequences were removed")
}

pub(crate) fn strip_ansi_units<T: Copy + Into<u32>>(bytes: &[T]) -> Vec<T> {
    let code = |index: usize| -> u32 { bytes[index].into() };
    let mut output = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        if code(index) == 0x1b && index + 1 < bytes.len() {
            let mut end = index + 2;
            match code(index + 1) {
                0x5b => {
                    while end < bytes.len() && matches!(code(end), 0x30..=0x39 | 0x3b | 0x3f) {
                        end += 1;
                    }
                    while end < bytes.len() && (0x20..=0x2f).contains(&code(end)) {
                        end += 1;
                    }
                    if end < bytes.len() && (0x40..=0x7e).contains(&code(end)) {
                        index = end + 1;
                        continue;
                    }
                }
                0x5d => {
                    if let Some(bell) = bytes[end..].iter().position(|b| (*b).into() == 7u32) {
                        index = end + bell + 1;
                        continue;
                    }
                }
                0x28 | 0x29 => {
                    if end < bytes.len() && matches!(code(end), 0x41 | 0x42 | 0x30..=0x32) {
                        index = end + 1;
                        continue;
                    }
                }
                _ => (),
            }
            if (0x40..=0x5f).contains(&code(index + 1)) {
                index += 2;
                continue;
            }
        }
        output.push(bytes[index]);
        index += 1;
    }
    output
}
