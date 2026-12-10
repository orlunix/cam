use crate::{
    info, process,
    runtime::{Environment, Runtime},
    Error, Result,
};
use serde::Serialize;
use serde_json::{json, Value};
use std::{
    collections::BTreeSet,
    path::{Path, PathBuf},
    time::Duration,
};

pub const JOB_FORMAT: &str="jobid stat service_class interactive exec_host proj_name job_name command job_description delimiter='|'";
pub const ROCKY_MARKER: &str = "__CAMC_TARGET_ENV__rocky|8.9|glibc 2.28";
#[derive(Clone, Debug, Default)]
pub struct Programs {
    pub bjobs: Option<PathBuf>,
    pub battach: Option<PathBuf>,
    pub ssh: Option<PathBuf>,
    pub qsub: Option<PathBuf>,
    pub project_wrapper: Option<PathBuf>,
}
fn binary(env: &Environment, names: &[&str]) -> Option<PathBuf> {
    let path = env
        .get("PATH")
        .map(|value| value.as_os_str())
        .unwrap_or(std::ffi::OsStr::new(""));
    names
        .iter()
        .find_map(|name| process::executable_in_path(name.as_ref(), path.as_ref()))
        .and_then(|p| crate::runtime::absolute(&p).ok())
}
impl Programs {
    pub fn discover(env: &Environment) -> Self {
        Self {
            bjobs: binary(env, &["/opt/lsf/bin/bjobs", "bjobs"]),
            battach: binary(env, &["/opt/lsf/bin/battach", "battach"]),
            ssh: binary(env, &["/bin/ssh", "ssh"]),
            qsub: binary(env, &[env.get_str("CAMC_LSF_SUBMIT_BIN").unwrap_or("bsub"), "qsub"]),
            project_wrapper: env.get_str("CAMC_PROJECT_WRAPPER")
                .filter(|s| !s.is_empty()).and_then(|name| binary(env, &[name])),
        }
    }
}
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum Transport {
    Direct,
    Battach,
    Ssh,
    Qsub,
    Custom,
}
#[derive(Clone, Debug, Serialize)]
pub struct Allocation {
    pub job_id: String,
    pub host: String,
    pub project: String,
    pub queue: String,
    pub virtual_queue: String,
    pub application: String,
    pub service_class: String,
}
#[derive(Clone, Debug, Serialize)]
pub struct Candidate {
    pub job_id: String,
    pub host: String,
    pub project: String,
    pub job_name: String,
    pub command: String,
    pub ai_tool: String,
    pub virtual_queue: String,
    pub application: String,
    score: (bool, bool, bool, bool, u64),
}
#[derive(Clone, Debug)]
pub struct Stage {
    pub transport: Transport,
    pub argv: Vec<std::ffi::OsString>,
    pub project: String,
    pub tool_path: cam_json::UnixPath,
    pub job: Option<Candidate>,
}
#[derive(Clone, Debug)]
pub struct Plan {
    pub current: Option<Allocation>,
    pub stages: Vec<Stage>,
    pub programs: Programs,
    pub require_rocky89: bool,
}
fn invalid(message: &str) -> Error {
    Error::InvalidInput(message.into())
}
fn desc_value(description: &str, key: &str) -> String {
    regex::Regex::new(&format!(r"(?:^|\s){}=([^\s]+)", regex::escape(key)))
        .unwrap()
        .captures(description)
        .map(|m| m[1].trim_end_matches('>').into())
        .unwrap_or_default()
}
pub fn normalized_host(value: &str) -> String {
    let value = value.trim().trim_matches(&['<', '>'][..]);
    let value = regex::Regex::new(r"^\d+\*").unwrap().replace(value, "");
    value
        .split_whitespace()
        .next()
        .unwrap_or("")
        .trim_end_matches('.')
        .split('.')
        .next()
        .unwrap_or("")
        .to_lowercase()
}
fn field(text: &str, name: &str) -> String {
    let name = name
        .split_whitespace()
        .map(regex::escape)
        .collect::<Vec<_>>()
        .join(r"\s+");
    regex::RegexBuilder::new(&format!(r"\b{name}\s*<([^>]+)>"))
        .case_insensitive(true)
        .build()
        .unwrap()
        .captures(text)
        .map(|m| m[1].trim().into())
        .unwrap_or_default()
}
pub fn execution_host(text: &str) -> String {
    let regex=regex::RegexBuilder::new(r"^[ \t]*(?:[^<>\r\n]*:[ \t]*)?(?:Started\s+on(?:\s+\d+\s+Hosts/Processors)?|Dispatched\s+to)\s*<([^>\r\n]+)>").case_insensitive(true).multi_line(true).build().unwrap();
    regex
        .captures_iter(text)
        .last()
        .map(|m| m[1].trim().into())
        .unwrap_or_default()
}
fn summary(text: &str) -> &str {
    regex::RegexBuilder::new(r"\bJob\s+Description\s*<")
        .case_insensitive(true)
        .build()
        .unwrap()
        .find(text)
        .map(|m| &text[..m.start()])
        .unwrap_or(text)
}
pub fn verify_job(
    text: &str,
    id: &str,
    host: &str,
    user: &str,
    current: bool,
) -> Option<Allocation> {
    let header = summary(text);
    if user.is_empty()
        || field(header, "Job") != id
        || field(header, "User") != user
        || field(header, "Status") != "RUN"
        || field(header, "Service Class") != "autorun"
        || normalized_host(&execution_host(text)) != normalized_host(host)
    {
        return None;
    }
    let interactive = if current {
        r"\bInteractive\s+pseudo-terminal\s+shell\s+mode\b"
    } else {
        r"\bInteractive\b"
    };
    if !regex::RegexBuilder::new(interactive)
        .case_insensitive(true)
        .build()
        .unwrap()
        .is_match(header)
    {
        return None;
    }
    Some(Allocation {
        job_id: id.into(),
        host: normalized_host(&execution_host(text)),
        project: field(header, "Project"),
        queue: field(header, "Queue"),
        virtual_queue: desc_value(text, "CAM_JOB_QUEUE"),
        application: field(header, "Application"),
        service_class: "autorun".into(),
    })
}
pub fn parse_jobs(output: &str, tool: &str, project: &str) -> Vec<Candidate> {
    let mut candidates = Vec::new();
    for line in output.lines() {
        let parts = line.splitn(9, '|').map(str::trim).collect::<Vec<_>>();
        if parts.len() != 9
            || parts[1] != "RUN"
            || parts[2] != "autorun"
            || parts[3] != "Y"
            || parts[4].is_empty()
            || parts[4] == "-"
        {
            continue;
        }
        let job = match parts[0].parse::<u64>() {
            Ok(id) if parts[0].bytes().all(|b| b.is_ascii_digit()) => id,
            _ => continue,
        };
        let command = crate::runtime::split_words(parts[7])
            .ok()
            .and_then(|v| v.into_iter().next())
            .unwrap_or_default();
        let base = |value: &str| {
            Path::new(value)
                .file_name()
                .unwrap_or_default()
                .to_string_lossy()
                .to_lowercase()
        };
        let shells = ["bash", "csh", "sh", "tcsh", "zsh"];
        let shell =
            shells.contains(&base(&command).as_str()) && shells.contains(&base(parts[6]).as_str());
        let ai = desc_value(parts[8], "CAM_TOOL");
        let queue = desc_value(parts[8], "CAM_JOB_QUEUE");
        let preferred = queue.starts_with("interactive_")
            || (queue.contains("interactive") && !queue.contains("regress"));
        candidates.push(Candidate {
            job_id: parts[0].into(),
            host: parts[4].into(),
            project: parts[5].into(),
            job_name: parts[6].into(),
            command: parts[7].into(),
            ai_tool: ai.clone(),
            virtual_queue: queue,
            application: String::new(),
            score: (
                !project.is_empty() && parts[5] == project,
                !ai.is_empty() && ai.eq_ignore_ascii_case(tool),
                shell,
                preferred,
                job,
            ),
        });
    }
    candidates.sort_by(|a, b| b.score.cmp(&a.score));
    // Attachment is allocation-specific: jobs on one host can use different
    // containers. Never discard a usable job before long-form verification.
    let mut jobs = BTreeSet::new();
    candidates.retain(|c| jobs.insert(c.job_id.clone()));
    candidates
}
pub(crate) async fn command(
    program: &Path,
    args: &[String],
    env: &Environment,
    cwd: &Path,
    seconds: u64,
) -> Result<process::Output> {
    process::run_with(
        program,
        &args.iter().map(Into::into).collect::<Vec<_>>(),
        Some(env),
        Some(cwd),
        Duration::from_secs(seconds),
    )
    .await
}
/// Prefer UID-backed account data. Host id supplies NSS for static musl on
/// LDAP machines; an ambient USER/LOGNAME alone is not ownership evidence.
pub async fn current_user(env: &Environment, cwd: &Path) -> Option<String> {
    let mut entry: libc::passwd = unsafe { std::mem::zeroed() };
    let mut found = std::ptr::null_mut();
    let mut buffer = vec![0u8; 65536];
    if unsafe {
        libc::getpwuid_r(
            libc::getuid(),
            &mut entry,
            buffer.as_mut_ptr().cast(),
            buffer.len(),
            &mut found,
        )
    } == 0
        && !found.is_null()
        && !entry.pw_name.is_null()
    {
        let name = unsafe { std::ffi::CStr::from_ptr(entry.pw_name) }
            .to_string_lossy()
            .into_owned();
        if !name.is_empty() {
            return Some(name);
        }
    }
    let id = binary(env, &["/usr/bin/id", "/bin/id"])?;
    let output = command(&id, &["-un".into()], env, cwd, 3).await.ok()?;
    let name = output.stdout.trim();
    (output.success && !name.is_empty() && !name.chars().any(char::is_whitespace))
        .then(|| name.into())
}
pub async fn detect_current(
    programs: &Programs,
    env: &Environment,
    host: &str,
    user: &str,
    cwd: &Path,
) -> Option<Allocation> {
    let id = env.get_str("LSB_JOBID")?.trim();
    if id.is_empty() || !id.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let result = command(
        programs.bjobs.as_ref()?,
        &["-l".into(), "-UF".into(), id.into()],
        env,
        cwd,
        10,
    )
    .await
    .ok()?;
    if !result.success {
        return None;
    }
    verify_job(&result.stdout, id, host, user, true)
}
pub fn legacy_container(application: &str) -> bool {
    regex::RegexBuilder::new(r"(?:^|[\s,])legacy-container(?:$|[\s,])")
        .case_insensitive(true)
        .build()
        .unwrap()
        .is_match(application)
}

async fn verified_current(
    runtime: &Runtime,
    allocation_env: &Environment,
    programs: &Programs,
    workdir: &Path,
    user: &str,
    host: &str,
    report: &mut dyn FnMut(&str),
) -> Option<Allocation> {
    report("self: checking current autorun allocation");
    let current = detect_current(programs, allocation_env, host, user, workdir).await?;
    if requires_runtime(&runtime.env)
        && (legacy_container(&current.application)
            || !super::scripts::verify_environment(&runtime.env, workdir).await)
    {
        report("self: requires Rocky Linux 8.9 / glibc 2.28; current environment rejected");
        return None;
    }
    report(&format!(
        "self: selected job {} on {}",
        current.job_id, current.host
    ));
    Some(current)
}

impl Plan {
    /// API clients can reach a loopback proxy only locally or in this verified
    /// current allocation. Never prepare battach/SSH/qsub before rejecting it.
    pub async fn for_api(
        runtime: &Runtime,
        allocation_env: &Environment,
        programs: Programs,
        workdir: &Path,
        selection: super::Selection,
        report: &mut dyn FnMut(&str),
    ) -> Result<Self> {
        if selection == super::Selection::Local {
            return Ok(Self {
                current: None,
                stages: Vec::new(),
                programs,
                require_rocky89: false,
            });
        }
        if selection == super::Selection::Auto {
            if let Some(user) = current_user(&runtime.env, workdir).await {
                if let Some(current) = verified_current(
                    runtime,
                    allocation_env,
                    &programs,
                    workdir,
                    &user,
                    &info::hostname()?,
                    report,
                )
                .await
                {
                    return Ok(Self {
                        current: Some(current),
                        stages: Vec::new(),
                        require_rocky89: requires_runtime(&runtime.env),
                        programs,
                    });
                }
            }
        }
        Err(invalid("--tool-launcher is not compatible with an API profile: the per-agent proxy listens on this host only; use --tool-launcher none for local API runs or --no-default-api for remote launchers"))
    }
    pub fn is_remote(&self) -> bool {
        !self.stages.is_empty()
    }
    pub fn autorun(&self) -> bool {
        self.current.is_some() || self.is_remote()
    }
    pub fn metadata(&self) -> Option<Value> {
        if let Some(current) = &self.current {
            return Some(
                json!({"preset":"auto","transport":"direct","current_allocation":current,"job_id":current.job_id,"host":current.host,"project":current.project,"service_class":"autorun","fallback":false}),
            );
        }
        let first = self.stages.first()?;
        if first.transport == Transport::Custom {
            return Some(json!({"preset":"custom","transport":"custom","fallback":false}));
        }
        Some(
            json!({"preset":if first.transport==Transport::Custom {"custom"} else {"auto"},"transport":first.transport,"job_id":first.job.as_ref().map(|j| &j.job_id),"host":first.job.as_ref().map(|j| &j.host),"project":first.project,"fallback":first.transport!=Transport::Battach,"require_rocky89":self.require_rocky89,"fallback_order":["direct","battach","ssh","qsub"]}),
        )
    }
    pub async fn auto(
        runtime: &Runtime,
        allocation_env: &Environment,
        programs: Programs,
        workdir: &Path,
        tool: &str,
        target: &std::ffi::OsStr,
        preferred: &Path,
        version: &[String],
        report: &mut dyn FnMut(&str),
    ) -> Result<Self> {
        process::check_cancelled()?;
        let user = current_user(&runtime.env, workdir)
            .await
            .ok_or_else(|| invalid("Cannot verify current account for LSF"))?;
        Self::auto_for_user(
            runtime,
            allocation_env,
            programs,
            workdir,
            tool,
            target,
            preferred,
            version,
            &user,
            &info::hostname()?,
            report,
        )
        .await
    }
    pub async fn auto_for_user(
        runtime: &Runtime,
        allocation_env: &Environment,
        programs: Programs,
        workdir: &Path,
        tool: &str,
        target: &std::ffi::OsStr,
        preferred: &Path,
        version: &[String],
        user: &str,
        host: &str,
        report: &mut dyn FnMut(&str),
    ) -> Result<Self> {
        let require = requires_runtime(&runtime.env);
        if let Some(current) = verified_current(
            runtime,
            allocation_env,
            &programs,
            workdir,
            user,
            host,
            report,
        )
        .await
        {
            return Ok(Self {
                current: Some(current),
                stages: Vec::new(),
                programs,
                require_rocky89: require,
            });
        }
        report("self: not in a verified autorun allocation; trying battach");
        let project = if let Some(nv) = &programs.project_wrapper {
            resolve_project(nv, &runtime.env, workdir)
                .await
                .ok()
                .map(|v| v.0)
                .unwrap_or_default()
        } else {
            String::new()
        };
        report("battach: checking reusable autorun jobs");
        let (verified, _) = query_jobs(
            &programs,
            &runtime.env,
            workdir,
            tool,
            &project,
            user,
            report,
        )
        .await?;
        let mut stages = Vec::new();
        if let Some(battach) = &programs.battach {
            for candidate in &verified {
                if require && legacy_container(&candidate.application) {
                    report(&format!(
                        "battach: job {} uses legacy-container; skipped",
                        candidate.job_id
                    ));
                    continue;
                }
                stages.push(Stage {
                    transport: Transport::Battach,
                    argv: vec![
                        battach.as_os_str().to_owned(),
                        "-L".into(),
                        "{command}".into(),
                        candidate.job_id.clone().into(),
                    ],
                    project: candidate.project.clone(),
                    tool_path: "".into(),
                    job: Some(candidate.clone()),
                });
            }
        }
        if let Some(ssh) = &programs.ssh {
            let mut hosts = BTreeSet::new();
            for candidate in &verified {
                if !hosts.insert(normalized_host(&candidate.host)) {
                    continue;
                }
                stages.push(Stage {
                    transport: Transport::Ssh,
                    argv: ssh_prefix(ssh, &candidate.host, true),
                    project: candidate.project.clone(),
                    tool_path: "".into(),
                    job: Some(candidate.clone()),
                });
            }
        }
        // Probe all attachment targets before the independent SSH targets.
        while let Some(stage) = stages.first().cloned() {
            process::check_cancelled()?;
            let transport = if stage.transport == Transport::Battach {
                "battach"
            } else {
                "ssh"
            };
            let job = stage.job.as_ref().unwrap();
            report(&if stage.transport == Transport::Ssh {
                format!("ssh: probing {} (host shell)", job.host)
            } else {
                format!("battach: probing job {} on {}", job.job_id, job.host)
            });
            if let Some(path) = super::scripts::probe(
                &stage, runtime, workdir, target, preferred, version, require,
            )
            .await
            {
                stages[0].tool_path = path;
                report(&format!(
                    "{transport}: selected {}{}",
                    job.host,
                    if stage.transport == Transport::Ssh {
                        " (host shell)"
                    } else {
                        ""
                    }
                ));
                break;
            }
            report(&format!("{transport}: probe failed; continuing"));
            stages.remove(0);
        }
        if programs.qsub.is_some() && runtime.env.get_str("CAMC_LSF_QUEUE").filter(|s| !s.is_empty()).is_some() {
            if stages.is_empty() {
                report("ssh: no usable target; trying qsub");
            }
            let mut qsub = Stage {
                transport: Transport::Qsub,
                argv: Vec::new(),
                project,
                tool_path: "".into(),
                job: None,
            };
            if stages.is_empty() {
                report("qsub: checking executable and project");
                if let Some(wrapper) = &programs.project_wrapper {
                    qsub.project = resolve_or_save_project(wrapper, &runtime.env, workdir).await?;
                }
                report("qsub: prepared; submission will run in tmux");
            }
            stages.push(qsub);
        }
        if stages.is_empty() {
            return Err(invalid("Auto could not prepare an LSF launcher; use --tool-launcher none for local execution"));
        }
        Ok(Self {
            current: None,
            stages,
            programs,
            require_rocky89: require,
        })
    }
}
/// Metadata verification is shared by inspect and auto. Transport/tool probes
/// remain exclusively in auto after these candidates have been verified.
pub(super) async fn query_jobs(
    programs: &Programs,
    env: &Environment,
    workdir: &Path,
    tool: &str,
    project: &str,
    user: &str,
    report: &mut dyn FnMut(&str),
) -> Result<(Vec<Candidate>, &'static str)> {
    process::check_cancelled()?;
    let bjobs = match &programs.bjobs {
        Some(program) => program,
        None => {
            report("battach: bjobs unavailable");
            return Ok((Vec::new(), "bjobs unavailable"));
        }
    };
    let output = command(
        bjobs,
        &[
            "-noheader".into(),
            "-o".into(),
            JOB_FORMAT.into(),
            "-u".into(),
            user.into(),
        ],
        env,
        workdir,
        15,
    )
    .await;
    let output = match output {
        Ok(output) if output.success => output,
        _ => {
            process::check_cancelled()?;
            report("battach: job query failed; trying other launchers");
            return Ok((Vec::new(), "bjobs query failed"));
        }
    };
    let candidates = parse_jobs(&output.stdout, tool, project);
    report(&format!(
        "battach: bjobs found {} autorun candidate(s)",
        candidates.len()
    ));
    let mut verified = Vec::new();
    for mut candidate in candidates {
        process::check_cancelled()?;
        if let Ok(output) = command(
            bjobs,
            &["-l".into(), "-UF".into(), candidate.job_id.clone()],
            env,
            workdir,
            10,
        )
        .await
        {
            if output.success {
                if let Some(allocation) = verify_job(
                    &output.stdout,
                    &candidate.job_id,
                    &candidate.host,
                    user,
                    false,
                ) {
                    candidate.application = allocation.application;
                    verified.push(candidate);
                    continue;
                }
            }
        }
        report(&format!(
            "battach: job {} failed LSF metadata/host verification; skipped",
            candidate.job_id
        ));
    }
    Ok((verified, "verified"))
}

pub fn ssh_prefix(ssh: &Path, host: &str, tty: bool) -> Vec<std::ffi::OsString> {
    vec![
        ssh.as_os_str().to_owned(),
        if tty { "-tt" } else { "-T" }.into(),
        "-o".into(),
        "BatchMode=yes".into(),
        "-o".into(),
        "ConnectTimeout=5".into(),
        "-o".into(),
        "ConnectionAttempts=1".into(),
        host.into(),
        "{command}".into(),
    ]
}
pub(super) async fn resolve_project(
    nv: &Path,
    env: &Environment,
    workdir: &Path,
) -> Result<(String, bool)> {
    let output = command(nv, &["resolve_validate".into()], env, workdir, 10).await?;
    let project = output
        .stdout
        .lines()
        .rev()
        .map(str::trim)
        .find(|s| !s.is_empty())
        .unwrap_or("");
    if output.success
        && !project.is_empty()
        && project
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
    {
        return Ok((project.into(), false));
    }
    let diagnostic = format!("{}\n{}", output.stdout, output.stderr);
    let empty = regex::RegexBuilder::new(r#"project_name\s*:\s*(?:''|"")"#)
        .case_insensitive(true)
        .build()
        .unwrap()
        .is_match(&diagnostic)
        && diagnostic
            .to_lowercase()
            .contains("unregisteredprojectnameexception");
    if empty {
        Ok((String::new(), true))
    } else {
        Err(invalid("Auto launcher project resolution failed"))
    }
}
async fn resolve_or_save_project(wrapper: &Path, env: &Environment, workdir: &Path) -> Result<String> {
    let (project, empty) = resolve_project(wrapper, env, workdir).await?;
    if empty { Err(invalid("Configure a launcher project before submitting")) } else { Ok(project) }
}

pub(super) fn requires_runtime(env: &Environment) -> bool {
    matches!(env.get_str("CAMC_LAUNCHER_REQUIRE_ROCKY89"), Some("1" | "true" | "yes"))
}
