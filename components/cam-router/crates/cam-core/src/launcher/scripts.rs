//! The remote endpoint executes one private script in the shared workspace.
//! Arguments and explicit environment are quoted as literals, never eval'd.
use super::{
    lsf::{self, Plan, Stage, Transport, ROCKY_MARKER},
    target_environment,
};
use crate::{
    adapter::Adapter,
    io_error, process,
    runtime::{Environment, Runtime},
    Error, Result,
};
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::{
    collections::BTreeSet,
    ffi::{OsStr, OsString},
    fs,
    io::Write,
    os::unix::fs::{DirBuilderExt, OpenOptionsExt},
    path::{Path, PathBuf},
    time::Duration,
};
fn quote(value: &str) -> String {
    shell_words::quote(value).into_owned()
}
fn line(argv: &[String]) -> String {
    argv.iter().map(|s| quote(s)).collect::<Vec<_>>().join(" ")
}
use crate::runtime::{command_line, quote_os};

struct PrivateDir(PathBuf);
impl PrivateDir {
    fn new(workdir: &Path, prefix: &str) -> Result<Self> {
        let path = workdir.join(format!("{prefix}{}", uuid::Uuid::new_v4().simple()));
        fs::DirBuilder::new()
            .mode(0o700)
            .create(&path)
            .map_err(|e| io_error(&path, e))?;
        Ok(Self(path))
    }
    fn write(&self, name: &str, body: impl AsRef<OsStr>) -> Result<PathBuf> {
        let path = self.0.join(name);
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o700)
            .open(&path)
            .map_err(|e| io_error(&path, e))?;
        for part in [b"#!/bin/sh\n".as_slice(), body.as_ref().as_bytes(), b"\n"] {
            file.write_all(part).map_err(|e| io_error(&path, e))?;
        }
        Ok(path)
    }
}
impl Drop for PrivateDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

pub fn rocky_check(probe: bool) -> String {
    format!("_camc_os=$(if [ -r /etc/os-release ]; then . /etc/os-release; printf '%s|%s' \"${{ID:-unknown}}\" \"${{VERSION_ID:-unknown}}\"; fi)\n_camc_libc=$(/usr/bin/getconf GNU_LIBC_VERSION 2>/dev/null || /bin/getconf GNU_LIBC_VERSION 2>/dev/null || :)\nif [ \"$_camc_os\" != 'rocky|8.9' ] || [ \"$_camc_libc\" != 'glibc 2.28' ]; then\n  printf '[launcher] environment: requires Rocky Linux 8.9 / glibc 2.28; found %s, %s\\n' \"${{_camc_os:-unknown}}\" \"${{_camc_libc:-unknown}}\" >&2\n  exit 125\nfi\nprintf '%s\\n' {}\nunset _camc_os _camc_libc\n",quote(if probe {ROCKY_MARKER} else {"[launcher] environment: Rocky Linux 8.9 / glibc 2.28"}))
}
pub async fn verify_environment(env: &Environment, workdir: &Path) -> bool {
    process::run_with(
        Path::new("/bin/sh"),
        &["-c".into(), rocky_check(true).into()],
        Some(env),
        Some(workdir),
        Duration::from_secs(5),
    )
    .await
    .map(|o| o.success && o.stdout.lines().any(|s| s == ROCKY_MARKER))
    .unwrap_or(false)
}
fn path_merge(extra: &OsStr) -> OsString {
    if extra.is_empty() {
        return OsString::new();
    }
    let mut result = OsString::from("_camc_path=${PATH:-/usr/bin:/bin}\n_camc_extra_path=");
    result.push(quote_os(extra));
    result.push("\n_camc_previous_ifs=$IFS\n_camc_restore_glob=''\ncase $- in *f*) ;; *) set -f; _camc_restore_glob=1 ;; esac\nIFS=:\nfor _camc_dir in $_camc_extra_path; do\n  case \"$_camc_dir\" in /*) ;; *) continue ;; esac\n  [ -d \"$_camc_dir\" ] || continue\n  case \":$_camc_path:\" in *\":$_camc_dir:\"*) ;; *) _camc_path=$_camc_path:$_camc_dir ;; esac\ndone\nIFS=$_camc_previous_ifs\nif [ -n \"$_camc_restore_glob\" ]; then set +f; fi\nPATH=$_camc_path; export PATH\nunset _camc_path _camc_extra_path _camc_dir _camc_previous_ifs _camc_restore_glob\n");
    result
}
fn resolution(
    tool: &OsStr,
    preferred: &Path,
    version: &[String],
    assignments: &[OsString],
) -> OsString {
    let mut body=OsString::from("_camc_tool=''\n_camc_unrunnable=0\n_camc_check_tool() {\n  _camc_candidate=$1\n  case \"$_camc_candidate\" in /*) ;; *) _camc_candidate=\"$PWD/$_camc_candidate\" ;; esac\n  [ -f \"$_camc_candidate\" ] && [ -x \"$_camc_candidate\" ] || return 1\n  if ");
    if version.is_empty() {
        body.push(":");
    } else {
        let mut check = vec![OsString::from("/usr/bin/env")];
        check.extend_from_slice(assignments);
        body.push(command_line(&check));
        body.push(" \"$_camc_candidate\" ");
        body.push(line(version));
    }
    body.push(" >/dev/null 2>&1; then _camc_tool=$_camc_candidate; return 0; fi\n  _camc_unrunnable=1\n  return 1\n}\nif [ -n ");
    let preferred = quote_os(preferred.as_os_str());
    body.push(&preferred);
    body.push(" ]; then _camc_check_tool ");
    body.push(&preferred);
    body.push(" || :; fi\nif [ -z \"$_camc_tool\" ] && [ -n ");
    body.push(quote_os(tool));
    body.push(" ]; then\n  _camc_candidate=$(command -v ");
    body.push(quote_os(tool));
    body.push(" 2>/dev/null || :)\n  if [ -n \"$_camc_candidate\" ] && [ \"$_camc_candidate\" != ");
    body.push(&preferred);
    body.push(" ]; then _camc_check_tool \"$_camc_candidate\" || :; fi\nfi\n");
    body
}

pub async fn probe(
    stage: &Stage,
    runtime: &Runtime,
    workdir: &Path,
    tool: &OsStr,
    preferred: &Path,
    version: &[String],
    require: bool,
) -> Option<cam_json::UnixPath> {
    let dir = PrivateDir::new(workdir, ".camc-native-probe-").ok()?;
    let env = target_environment(&runtime.env, None, &[]);
    let mut body = OsString::from("cd ");
    body.push(quote_os(workdir.as_os_str()));
    body.push(" || exit 125\n");
    if require {
        body.push(rocky_check(true));
    }
    body.push(path_merge(
        env.get("PATH")
            .map(|value| value.as_os_str())
            .unwrap_or(OsStr::new("")),
    ));
    body.push(resolution(tool, preferred, version, &[]));
    body.push("if [ -n \"$_camc_tool\" ]; then printf '\\000__CAMC_TARGET_TOOL__%s\\000' \"$_camc_tool\"; exit 0; fi\nexit 127\n");
    let path = dir.write("run", &body).ok()?;
    let argv = if stage.transport == Transport::Battach {
        stage
            .argv
            .iter()
            .map(|s| {
                if s == "{command}" {
                    path.as_os_str().to_owned()
                } else {
                    s.clone()
                }
            })
            .collect::<Vec<_>>()
    } else {
        let host = &stage.job.as_ref()?.host;
        let mut args = lsf::ssh_prefix(Path::new(&stage.argv[0]), host, false);
        let last = args.len() - 1;
        args[last] = command_line(&[OsStr::new("/bin/sh"), path.as_os_str()]);
        args
    };
    let output = process::run_with(
        Path::new(&argv[0]),
        &argv[1..],
        Some(&runtime.env),
        Some(workdir),
        Duration::from_secs(15),
    )
    .await
    .ok()?;
    if !output.success || (require && !output.stdout.lines().any(|s| s == ROCKY_MARKER)) {
        return None;
    }
    let marker = b"\0__CAMC_TARGET_TOOL__";
    let bytes = &output.stdout_bytes;
    let path = if let Some(offset) = bytes.windows(marker.len()).position(|p| p == marker) {
        let bytes = &bytes[offset + marker.len()..];
        let end = bytes.iter().position(|b| *b == 0)?;
        &bytes[..end]
    } else {
        // Historical test/adapter responses used one newline-terminated path.
        bytes
            .split(|b| *b == b'\n')
            .find_map(|line| line.strip_prefix(b"__CAMC_TARGET_TOOL__"))?
    };
    let path = PathBuf::from(OsString::from_vec(path.to_vec()));
    path.is_absolute().then(|| path.into())
}

pub struct TargetCommand<'a> {
    pub argv: &'a [OsString],
    pub name: &'a OsStr,
    pub preferred: &'a Path,
    pub version_args: &'a [String],
    pub workdir: &'a Path,
    pub bootstrap_dirs: &'a [PathBuf],
    pub env: &'a Environment,
    pub unset: &'a [String],
}
/// Kept alive for the foreground launch, then reclaims every private script.
/// Paths/scripts may contain explicit credentials and are never runtime metadata.
pub struct Artifact {
    pub command: Vec<OsString>,
    pub receipt: PathBuf,
    pub exit_status: PathBuf,
    directory: PrivateDir,
}
fn transport_name(transport: &Transport) -> &'static str {
    match transport {
        Transport::Battach => "battach",
        Transport::Ssh => "ssh",
        Transport::Qsub => "qsub",
        Transport::Custom => "custom",
        Transport::Direct => "direct",
    }
}
fn target_body(
    target: &TargetCommand<'_>,
    stage: &Stage,
    marker: &Path,
    receipt: &Path,
    require: bool,
) -> Result<OsString> {
    let index = Adapter::binary_index(target.argv)
        .ok_or_else(|| Error::InvalidInput("Tool command has no executable".into()))?;
    let assignments = if index > 0 {
        target.argv[1..index].to_vec()
    } else {
        Vec::new()
    };
    let mut body = OsString::from("umask 077\ncd ");
    body.push(quote_os(target.workdir.as_os_str()));
    body.push(" || exit 125\n");
    if require {
        body.push(rocky_check(false));
    }
    for name in target.unset.iter().filter(|s| crate::runtime::env_name(s)) {
        body.push(format!("unset {name}\n"));
    }
    for (name, value) in target.env {
        let name = name
            .to_str()
            .ok_or_else(|| Error::InvalidInput("Invalid target environment name".into()))?;
        if !crate::runtime::env_name(name) {
            return Err(Error::InvalidInput(
                "Invalid target environment name".into(),
            ));
        }
        if name != "PATH" {
            if value.as_bytes().contains(&0) {
                return Err(Error::InvalidInput(
                    "Target environment value contains NUL".into(),
                ));
            }
            body.push(format!("export {name}="));
            body.push(quote_os(value));
            body.push("\n");
        }
    }
    body.push(path_merge(
        target
            .env
            .get("PATH")
            .map(|value| value.as_os_str())
            .unwrap_or(OsStr::new("")),
    ));
    let directories = target.bootstrap_dirs.iter().collect::<BTreeSet<_>>();
    if !directories.is_empty() {
        let dirs = directories
            .iter()
            .map(|p| p.as_os_str())
            .collect::<Vec<_>>();
        body.push("mkdir -p -- ");
        body.push(command_line(&dirs));
        body.push(" && chmod 700 -- ");
        body.push(command_line(&dirs));
        body.push(" || exit 125\n");
    }
    let preferred = if stage.tool_path.is_empty() {
        target.preferred
    } else {
        stage.tool_path.as_path()
    };
    body.push(resolution(
        target.name,
        preferred,
        target.version_args,
        &assignments,
    ));
    body.push("if [ -z \"$_camc_tool\" ]; then\n  if [ \"$_camc_unrunnable\" -eq 1 ]; then echo 'camc: target tool failed its version check' >&2; exit 126; fi\n  echo 'camc: target tool was not found or is not executable' >&2; exit 127\nfi\n");
    body.push(format!(
        "printf '%s\\n' {} > ",
        quote(transport_name(&stage.transport))
    ));
    body.push(quote_os(receipt.as_os_str()));
    body.push(" || exit 125\n: > ");
    body.push(quote_os(marker.as_os_str()));
    body.push(" || exit 125\n");
    body.push("exec /usr/bin/env ");
    if !assignments.is_empty() {
        body.push(crate::runtime::command_line(&assignments));
        body.push(" ");
    }
    body.push("\"$_camc_tool\" ");
    body.push(crate::runtime::command_line(&target.argv[index + 1..]));
    body.push("\n");
    Ok(body)
}
fn substitute(argv: &[OsString], command: &OsStr) -> Vec<OsString> {
    if argv.iter().any(|s| s == "{command}") {
        argv.iter()
            .map(|s| {
                if s == "{command}" {
                    command.to_owned()
                } else {
                    s.clone()
                }
            })
            .collect()
    } else {
        let mut result = argv.to_vec();
        result.push(command.to_owned());
        result
    }
}
fn qsub_body(plan: &Plan, project: &str, workdir: &Path, target_path: &Path) -> Result<OsString> {
    let submit = plan.programs.qsub.as_ref()
        .ok_or_else(|| Error::InvalidInput("submission executable unavailable".into()))?;
    let mut body = OsString::from("cd ");
    body.push(quote_os(workdir.as_os_str()));
    body.push(" || return 125\n");
    body.push("case ${CAMC_LSF_QUEUE:-} in ''|*[!A-Za-z0-9_.-]*) echo 'camc: configure CAMC_LSF_QUEUE' >&2; return 125 ;; esac\n");
    if let Some(wrapper) = &plan.programs.project_wrapper {
        if project.is_empty() {
            body.push("_camc_project=$(");
            body.push(quote_os(wrapper.as_os_str()));
            body.push(" resolve_validate) || return 125\n");
        } else {
            body.push(format!("_camc_project={}\n", quote(project)));
        }
        body.push("case $_camc_project in ''|*[!A-Za-z0-9_.-]*) return 125 ;; esac\n");
        body.push(quote_os(wrapper.as_os_str()));
        body.push(" run \"$_camc_project\" ");
    }
    body.push(quote_os(submit.as_os_str()));
    body.push(" -q \"$CAMC_LSF_QUEUE\" -n 16 -R 'span[hosts=1] rusage[mem=131072]' -Is ");
    let shell = command_line(&[OsStr::new("/bin/sh"), target_path.as_os_str()]);
    body.push(quote_os(&shell));
    body.push("\n");
    Ok(body)
}

impl Artifact {
    pub fn build(plan: &Plan, target: &TargetCommand<'_>, exit_status: PathBuf) -> Result<Self> {
        if plan.stages.is_empty() {
            return Err(Error::InvalidInput("Remote plan contains no stages".into()));
        }
        let directory = PrivateDir::new(target.workdir, ".camc-native-launch-")?;
        let marker = directory.0.join("started");
        let mut receipt = exit_status.as_os_str().to_owned();
        receipt.push(".launcher");
        let receipt = PathBuf::from(receipt);
        let mut cleanup = vec![marker.clone()];
        let mut body = OsString::from("umask 077\n");
        for (index, stage) in plan.stages.iter().enumerate() {
            let path = directory.write(
                &format!("target-{index}"),
                target_body(target, stage, &marker, &receipt, plan.require_rocky89)?,
            )?;
            cleanup.push(path.clone());
            let transport = transport_name(&stage.transport);
            body.push(format!(
                "printf '%s\\n' {}\n",
                quote(&format!("[launcher] {transport}: starting"))
            ));
            let command = if stage.transport == Transport::Qsub && stage.argv.is_empty() {
                body.push("_camc_qsub() {\n");
                body.push(qsub_body(plan, &stage.project, target.workdir, &path)?);
                body.push("}\n");
                OsString::from("_camc_qsub")
            } else if stage.transport == Transport::Battach {
                command_line(&substitute(&stage.argv, path.as_os_str()))
            } else {
                let shell = command_line(&[OsStr::new("/bin/sh"), path.as_os_str()]);
                command_line(&substitute(&stage.argv, &shell))
            };
            body.push(command);
            body.push("\n_camc_rc=$?\nif [ -f ");
            body.push(quote_os(marker.as_os_str()));
            body.push(" ]; then\n  printf '%s\\n' \"$_camc_rc\" > ");
            body.push(quote_os(exit_status.as_os_str()));
            body.push(".tmp.$$ && mv -f ");
            body.push(quote_os(exit_status.as_os_str()));
            body.push(".tmp.$$ ");
            body.push(quote_os(exit_status.as_os_str()));
            body.push(format!("\n  exit \"$_camc_rc\"\nfi\nprintf '[launcher] {transport}: failed (exit %s); trying next\\n' \"$_camc_rc\"\n"));
        }
        body.push("printf '%s\\n' 'camc: no LSF launcher started the tool; local fallback disabled' >&2\nexit 125\n");
        cleanup.push(directory.0.join("run"));
        let mut rm = vec![OsString::from("/bin/rm"), "-f".into(), "--".into()];
        rm.extend(cleanup.iter().map(|p| p.as_os_str().to_owned()));
        let mut cleanup_line = command_line(&rm);
        cleanup_line.push("; ");
        cleanup_line.push(command_line(&[
            OsStr::new("/bin/rmdir"),
            OsStr::new("--"),
            directory.0.as_os_str(),
        ]));
        cleanup_line.push(" 2>/dev/null || :");
        let mut runner_body = OsString::from("trap ");
        runner_body.push(quote_os(&cleanup_line));
        runner_body.push(" EXIT\n");
        runner_body.push(body);
        let runner = directory.write("run", runner_body)?;
        Ok(Self {
            command: vec![runner.into_os_string()],
            receipt,
            exit_status,
            directory,
        })
    }
    pub fn started_transport(&self) -> Option<String> {
        fs::read_to_string(&self.receipt)
            .ok()
            .map(|s| s.trim().to_owned())
            .filter(|s| ["battach", "ssh", "qsub", "custom"].contains(&s.as_str()))
    }
    pub fn directory(&self) -> &Path {
        &self.directory.0
    }
}

#[cfg(test)]
mod byte_tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    #[test]
    fn target_script_exports_bytes_and_path_without_evaluating_payload() {
        let root = std::env::temp_dir().join(format!("camc-script-bytes-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&root).unwrap();
        let cleanup = PrivateDir(root.clone());
        let extra = root.join(OsStr::from_bytes(b"bin-\xff"));
        fs::create_dir(&extra).unwrap();
        let tool = root.join("byte-tool");
        fs::write(&tool,"#!/bin/sh\nprintf '%s' \"$BYTE_VALUE\" > \"$HOME/value\"\nprintf '%s' \"$PATH\" > \"$HOME/path\"\n").unwrap();
        fs::set_permissions(&tool, fs::Permissions::from_mode(0o700)).unwrap();
        let mut env = Environment::new();
        env.insert("HOME".into(), root.as_os_str().to_owned());
        env.insert(
            "PATH".into(),
            std::env::join_paths([Path::new("/usr/bin"), &extra]).unwrap(),
        );
        let mut payload = b"literal'\xff\n\n$(touch ".to_vec();
        payload.extend_from_slice(root.join("pwned").as_os_str().as_bytes());
        payload.extend_from_slice(b")\n");
        env.insert("BYTE_VALUE".into(), OsString::from_vec(payload.clone()));
        let stage = Stage {
            transport: Transport::Custom,
            argv: Vec::new(),
            project: String::new(),
            tool_path: tool.clone().into(),
            job: None,
        };
        let argv = vec![tool.as_os_str().to_owned()];
        let target = TargetCommand {
            argv: &argv,
            name: OsStr::new("byte-tool"),
            preferred: &tool,
            version_args: &[],
            workdir: &root,
            bootstrap_dirs: &[],
            env: &env,
            unset: &[],
        };
        let marker = root.join("started");
        let receipt = root.join("receipt");
        let body = target_body(&target, &stage, &marker, &receipt, false).unwrap();
        let script = cleanup.write("run", &body).unwrap();
        let status = std::process::Command::new("/bin/sh")
            .arg(script)
            .env_clear()
            .env("PATH", "/usr/bin:/bin")
            .status()
            .unwrap();
        assert!(status.success());
        assert_eq!(fs::read(root.join("value")).unwrap(), payload);
        let path = fs::read(root.join("path")).unwrap();
        assert!(path
            .windows(extra.as_os_str().as_bytes().len())
            .any(|part| part == extra.as_os_str().as_bytes()));
        assert!(!root.join("pwned").exists());
        assert!(marker.exists());
        assert_eq!(fs::read_to_string(receipt).unwrap(), "custom\n");
    }
    #[tokio::test]
    async fn probe_and_launch_share_exact_raw_paths_and_do_not_retry_after_tool_start() {
        let root = std::env::temp_dir().join(format!("camc-raw-remote-{}", uuid::Uuid::new_v4()));
        fs::create_dir(&root).unwrap();
        let _cleanup = PrivateDir(root.clone());
        let work = root.join(OsStr::from_bytes(b"work-\xff'\n"));
        fs::create_dir(&work).unwrap();
        let tool = root.join(OsStr::from_bytes(b"tool-\xff'\n"));
        fs::write(&tool,"#!/bin/sh\nif [ \"${1:-}\" = --version ]; then printf 'raw-tool 1.0\\n'; exit 0; fi\nprintf 'start\\n' >> \"$HOME/starts\"\nprintf '%s' \"$1\" > \"$HOME/argv\"\nprintf '%s' \"$BYTE_VALUE\" > \"$HOME/value\"\npwd -P > \"$HOME/cwd\"\nexit 7\n").unwrap();
        fs::set_permissions(&tool, fs::Permissions::from_mode(0o700)).unwrap();
        let attach = root.join("battach");
        fs::write(
            &attach,
            "#!/bin/sh\n[ \"$1\" = -L ] || exit 99\nexec /bin/sh \"$2\"\n",
        )
        .unwrap();
        fs::set_permissions(&attach, fs::Permissions::from_mode(0o700)).unwrap();
        let stage = Stage {
            transport: Transport::Battach,
            argv: vec![
                attach.as_os_str().to_owned(),
                "-L".into(),
                "{command}".into(),
                "77".into(),
            ],
            project: String::new(),
            tool_path: "".into(),
            job: None,
        };
        let mut env = Environment::new();
        env.insert("HOME".into(), root.as_os_str().to_owned());
        env.insert("PATH".into(), "/usr/bin:/bin".into());
        let runtime = Runtime::explicit(env.clone(), "/bin/sh".into());
        let resolved = probe(
            &stage,
            &runtime,
            &work,
            tool.file_name().unwrap(),
            &tool,
            &["--version".into()],
            false,
        )
        .await
        .unwrap();
        assert_eq!(resolved.as_os_str(), tool.as_os_str());
        let path_tool = root.join(OsStr::from_bytes(b"path-\xfe'"));
        std::os::unix::fs::symlink(&tool, &path_tool).unwrap();
        let mut path_env = env.clone();
        path_env.insert(
            "PATH".into(),
            std::env::join_paths([root.as_path(), Path::new("/usr/bin"), Path::new("/bin")])
                .unwrap(),
        );
        let path_runtime = Runtime::explicit(path_env, "/bin/sh".into());
        let via_path = probe(
            &stage,
            &path_runtime,
            &work,
            path_tool.file_name().unwrap(),
            &root.join("missing"),
            &["--version".into()],
            false,
        )
        .await
        .unwrap();
        assert_eq!(via_path.as_os_str(), path_tool.as_os_str());
        let stage = Stage {
            tool_path: resolved,
            ..stage
        };
        let arg = OsString::from_vec(b"arg'\xff\n$(false)".to_vec());
        let value = OsString::from_vec(b"value'\xff\n$(false)".to_vec());
        env.insert("BYTE_VALUE".into(), value.clone());
        let argv = vec![tool.as_os_str().to_owned(), arg.clone()];
        let dirs = vec![root.join(OsStr::from_bytes(b"bootstrap-\xff'"))];
        let target = TargetCommand {
            argv: &argv,
            name: tool.file_name().unwrap(),
            preferred: &tool,
            version_args: &["--version".into()],
            workdir: &work,
            bootstrap_dirs: &dirs,
            env: &env,
            unset: &[],
        };
        let plan = Plan {
            current: None,
            stages: vec![stage.clone(), stage],
            programs: lsf::Programs::default(),
            require_rocky89: false,
        };
        let status = root.join(OsStr::from_bytes(b"status-\xff'\n"));
        let artifact = Artifact::build(&plan, &target, status.clone()).unwrap();
        let out = process::run_with(
            Path::new(&artifact.command[0]),
            &artifact.command[1..],
            Some(&env),
            Some(&work),
            Duration::from_secs(5),
        )
        .await
        .unwrap();
        assert_eq!(out.code, Some(7));
        assert_eq!(fs::read(root.join("argv")).unwrap(), arg.as_bytes());
        assert_eq!(fs::read(root.join("value")).unwrap(), value.as_bytes());
        let mut expected = work.as_os_str().as_bytes().to_vec();
        expected.push(b'\n');
        assert_eq!(fs::read(root.join("cwd")).unwrap(), expected);
        assert_eq!(fs::read(root.join("starts")).unwrap(), b"start\n");
        assert_eq!(fs::read(&status).unwrap(), b"7\n");
        assert_eq!(artifact.started_transport().as_deref(), Some("battach"));
        assert!(dirs[0].is_dir());
    }
}
