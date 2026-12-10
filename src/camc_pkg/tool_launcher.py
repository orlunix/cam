"""Replaceable tool-launcher policy and command construction.

This module owns every launcher-specific decision: raw template parsing,
named presets, LSF discovery/ranking, LSF attachment probing, qsub fallback, target
command quoting, API compatibility, and launcher-record detection.  CLI and
monitor code should contain integration hooks only.
"""

import os
import re
import shlex
import shutil
import socket
import subprocess
import tempfile


_NAMED_TOOL_LAUNCHER_RE = re.compile(r"^(auto|q16g|q128g|c[1-9][0-9]*g(?:16|32|64|128))$")
_REMOVED_NAMED_TOOL_LAUNCHER_RE = re.compile(
    r"^(?:qsub-4g|ssh-auto(?::[0-9]+)?)$")
_AUTORUN_SHELLS = frozenset(("bash", "csh", "sh", "tcsh", "zsh"))
_TOOL_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PROJECT_WRAPPER_BINARIES = ()
_BJOBS_FORMAT = (
    "jobid stat service_class interactive exec_host proj_name "
    "job_name command job_description delimiter='|'")
_ROCKY89_MARKER = "__CAMC_TARGET_ENV__rocky|8.9|glibc 2.28"
_AUTO_ALLOCATION_QUEUE = ""
_AUTO_ALLOCATION_CORES = 16
_AUTO_ALLOCATION_MEMORY_MB = 128 * 1024
_AUTO_ALLOCATION_MAX_AGENTS = 16
_LAUNCH_DETAIL_FIELDS = (
    "transport", "host", "job_id", "queue", "virtual_queue", "submit_host",
    "service_class", "project", "cores", "memory_mb", "allocation", "created",
)


def _autorun_service_class():
    return os.environ.get("CAMC_LSF_SERVICE_CLASS", "autorun")


def _launch_details(metadata):
    # Never copy commands, environment, tokens or private script paths.
    if not isinstance(metadata, dict):
        return {}
    return {key: metadata[key] for key in _LAUNCH_DETAIL_FIELDS
            if isinstance(metadata.get(key), (str, int, bool))}


def _read_launch_receipt(path):
    import json
    try:
        with open(path) as stream:
            value = json.loads(stream.read(16385))
        return _launch_details(value) if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _target_host_receipt_lines(path):
    """Record the executing kernel's hostname once, without blocking launch."""
    if not path:
        return []
    quoted = shlex.quote(str(path) + ".host")
    return [
        "(umask 077; _camc_host=$(/bin/uname -n) || exit 0; "
        "case \"$_camc_host\" in ''|*[!a-zA-Z0-9._-]*) exit 0 ;; esac; "
        "printf '%%s\\n' \"$_camc_host\" > %s.tmp.$$ && "
        "mv -f %s.tmp.$$ %s) 2>/dev/null || :" % (quoted, quoted, quoted),
    ]


def launcher_status(record):
    """Describe recorded launch facts without subprocesses or scheduler queries."""
    runtime = record.get("runtime")
    runtime = runtime if isinstance(runtime, dict) else {}
    launcher = runtime.get("launcher")
    launcher = launcher if isinstance(launcher, dict) else {}
    mode = runtime.get("launcher_mode") or launcher.get("preset") or "unknown"
    details = _launch_details(launcher)
    if runtime.get("launch_mode") == "current_autorun_allocation":
        details = _launch_details(runtime.get("allocation") or {})
        details["transport"] = "direct"
    path = launcher.get("launch_status_file")
    if isinstance(path, str) and path:
        # This receipt belongs to this launch generation, and names the stage
        # that reached the tool, rather than the first candidate in the plan.
        receipt = _read_launch_receipt(path + ".json")
        try:
            with open(path) as stream:
                transport = stream.read(32).strip()
        except OSError:
            transport = ""
        if receipt and receipt.get("transport") == transport:
            details = receipt
        elif transport and (transport != details.get("transport") or
                            launcher.get("fallback_order")):
            details = {"transport": transport}
        if (details.get("allocation") == "standalone-shell" or
                (not receipt and transport == "battach" and
                 launcher.get("transport") == "qsub")):
            allocation_path = (path[:-len(".launcher")] if path.endswith(".launcher")
                               else path) + ".allocation"
            details.update(_read_launch_receipt(allocation_path))
        if transport:
            try:
                with open(path + ".host") as stream:
                    host = stream.read(256).strip()
                if re.match(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,252}\Z", host):
                    details["host"] = host
            except (OSError, UnicodeError):
                pass
    transport = details.get("transport") or ("local" if mode == "none" else "unknown")
    # SSH is a host shell, not membership in the candidate LSF job. Local
    # fallback likewise must not inherit the failed remote stage's job/queue.
    if transport in ("local", "ssh"):
        details = {key: value for key, value in details.items()
                   if key in ("transport", "host")}
    if transport == "local":
        details["host"] = record.get("hostname") or "unknown"
    details.update(mode=mode, transport=transport,
                   launch_host=record.get("hostname") or "unknown")
    return details


def _allocation_resources(output):
    """Read granted cores and the per-job memory limit from unwrapped LSF text."""
    text = str(output or "")
    cores = re.search(r"\b(\d+)\s+Processors?\s+Requested\b", text)
    memory = re.search(r"\bMEMLIMIT\s*\n\s*(\d+(?:\.\d+)?)\s*([KMG])\b", text)
    return {"cores": int(cores.group(1)) if cores else 0,
            "memory_mb": (int(float(memory.group(1)) *
                {"K": 1.0 / 1024, "M": 1, "G": 1024}[memory.group(2)])
                if memory else 0)}


def auto_allocation_has_resources(allocation):
    return (int(allocation.get("cores") or 0) >= _AUTO_ALLOCATION_CORES and
            int(allocation.get("memory_mb") or 0) >= _AUTO_ALLOCATION_MEMORY_MB)


def _allocation_slots_directory(job_id):
    # HOME can be a tool override. Use the account's shared home so all
    # management nodes and container namespaces enforce the same job limit.
    import pwd
    if not str(job_id).isdigit():
        raise ValueError("invalid allocation job id")
    return os.path.join(pwd.getpwuid(os.getuid()).pw_dir,
                        ".cam", "allocation-slots", str(job_id))


def _allocation_slot_count(job_id):
    root = _allocation_slots_directory(job_id)
    return sum(os.path.lexists(os.path.join(root, "slot-%02d" % n))
               for n in range(_AUTO_ALLOCATION_MAX_AGENTS))


def auto_allocation_has_capacity(allocation):
    return _allocation_slot_count(allocation["job_id"]) < _AUTO_ALLOCATION_MAX_AGENTS


def _claim_allocation_slot(job_id):
    """NFS mkdir is atomic across nodes; no NFS lock service is needed.

    Abandoned claims are deliberately retained. An expired timer or a lost
    transport does not prove that the remote native tool has exited.
    """
    import json
    import stat
    from uuid import uuid4
    root = _allocation_slots_directory(job_id)
    for directory in (os.path.dirname(root), root):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(directory)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or
                info.st_mode & 0o077):
            raise ValueError("unsafe allocation slot directory")
    for n in range(_AUTO_ALLOCATION_MAX_AGENTS):
        path = os.path.join(root, "slot-%02d" % n)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            continue
        owner = {"token": uuid4().hex, "host": socket.gethostname(),
                 "pid": os.getpid(), "agent_id": os.environ.get("CAMC_AGENT_ID", ""),
                 "launch_id": os.environ.get("CAMC_AGENT_LAUNCH_ID", "")}
        try:
            fd = os.open(os.path.join(path, "owner.json"),
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump(owner, stream)
        except BaseException:
            # Keep an incomplete claim occupied rather than risk overbooking.
            raise
        return path, owner["token"]
    return None


def _release_allocation_slot(claim):
    import json
    path, token = claim
    with open(os.path.join(path, "owner.json")) as stream:
        if json.load(stream).get("token") != token:
            raise ValueError("allocation slot owner changed")
    os.unlink(os.path.join(path, "owner.json"))
    os.rmdir(path)


def run_allocation_tool(job_id, argv):
    """Hold a slot until the actual tool exits, independently of transport.

    SIGKILL leaves a conservative occupied slot. Ordinary signals are
    forwarded and reaped before releasing capacity; a disconnect never
    releases a slot while its native tool is still alive.
    """
    import signal
    child = None
    claim = None
    previous = {}
    pending_signals = []
    try:
        if not argv:
            raise ValueError("allocation tool command is missing")
        claim = _claim_allocation_slot(job_id)
        if claim is None:
            print("[launcher] allocation: job %s full (16/16); trying next allocation" % job_id,
                  flush=True)
            return 75
        def forward(signum, _frame):
            # The foreground PTY sends Ctrl-C to both supervisor and native
            # tool in the same process group. Forwarding it a second time
            # can turn one cancel into a tool exit.
            if signum == signal.SIGINT and os.isatty(0):
                return
            if child is not None and child.poll() is None:
                child.send_signal(signum)
            elif child is None:
                pending_signals.append(signum)
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous[signum] = signal.signal(signum, forward)
        child = subprocess.Popen(argv)
        for signum in pending_signals:
            if child.poll() is None:
                child.send_signal(signum)
        result = child.wait()
        return result if result >= 0 else 128 - result
    except (ValueError, OSError) as exc:
        print("[launcher] allocation: %s" % exc, flush=True)
        return 125
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        if claim is not None and (child is None or child.poll() is not None):
            _release_allocation_slot(claim)


def _auto_qsub_options(preset="auto", env=None):
    config = os.environ if env is None else env
    resource = re.match(r"^c([1-9][0-9]*)g(16|32|64|128)$", preset)
    cores = int(resource.group(1)) if resource else (1 if preset == "q16g" else _AUTO_ALLOCATION_CORES)
    memory = int(resource.group(2)) if resource else (16 if preset == "q16g" else 128)
    queue = config.get("CAMC_LSF_QUEUE_%dG" % memory) or config.get("CAMC_LSF_QUEUE", "")
    if not re.match(r"^[A-Za-z0-9_.-]+$", queue):
        raise ValueError("set CAMC_LSF_QUEUE before submitting an allocation")
    argv = ["-q", queue, "-n", str(cores), "-R", "span[hosts=1] rusage[mem=%d]" % (memory * 1024)]
    service_class = config.get("CAMC_LSF_SERVICE_CLASS", "")
    if service_class:
        if not re.match(r"^[A-Za-z0-9_.-]+$", service_class):
            raise ValueError("invalid CAMC_LSF_SERVICE_CLASS")
        argv += ["-sla", service_class]
    argv += shlex.split(config.get("CAMC_LSF_EXTRA_ARGS", ""))
    return argv + ["-Is"]

def parse_tool_launcher(value):
    """Parse a custom launcher prefix and enforce its argv contract."""
    text = str(value or "").strip()
    if _REMOVED_NAMED_TOOL_LAUNCHER_RE.match(text):
        raise ValueError(
            "--tool-launcher %s is no longer a preset; use auto or a "
            "custom launcher prefix" % text)
    if value is None or text == "none":
        return []
    try:
        argv = shlex.split(text, posix=True)
    except ValueError as exc:
        raise ValueError("--tool-launcher: %s" % exc)
    if not argv:
        raise ValueError("--tool-launcher must not be empty")
    placeholders = [item for item in argv if item == "{command}"]
    embedded = [item for item in argv
                if "{command}" in item and item != "{command}"]
    if len(placeholders) > 1 or embedded:
        raise ValueError(
            "--tool-launcher may contain at most one standalone "
            "{command} argv element")
    return argv


def named_tool_launcher(value):
    """Return ``(preset, "")`` for a supported named launcher."""
    text = str(value or "").strip()
    if not text or "{command}" in text:
        return None
    match = _NAMED_TOOL_LAUNCHER_RE.match(text)
    if not match:
        return None
    return text, ""


def record_uses_tool_launcher(record):
    """Keep remote confirmation disabled until a verified local fallback."""
    runtime = record.get("runtime") if isinstance(record, dict) else None
    if not isinstance(runtime, dict) or "launcher" not in runtime:
        return False
    launcher = runtime.get("launcher") or {}
    if not isinstance(launcher, dict):
        return True
    if launcher.get("transport") == "local":
        return False
    path = launcher.get("launch_status_file")
    if path:
        try:
            with open(path) as stream:
                if stream.read(32).strip() == "local":
                    return False
        except (IOError, OSError):
            pass
    return True


def launcher_start_pending(record):
    """Wait for a target-side receipt, independently of queue duration."""
    launcher = ((record.get("runtime") or {}).get("launcher") or {})
    path = launcher.get("launch_status_file")
    if not path:
        return False
    try:
        with open(path) as stream:
            started = stream.read(32).strip()
    except (IOError, OSError):
        return True
    return started not in ("battach", "ssh", "qsub", "local", "custom")


def launcher_target_environment(runtime_env, storage_info=None, explicit_keys=None):
    """Send supported context and only caller-explicit extra environment."""
    result = {}
    # An existing LSF allocation retains the environment of its original
    # submitter. Its TERM is not necessarily the terminal attached now.
    for name in ("TERM", "COLORTERM"):
        if (runtime_env or {}).get(name):
            result[name] = str(runtime_env[name])
    for name in ("CAMC_AGENT_ID", "CAMC_AGENT_ADDRESS", "CAMC_AGENT_LAUNCH_ID",
                 "CAMC_MESSAGE_MAILBOX"):
        if (runtime_env or {}).get(name):
            result[name] = str(runtime_env[name])
    paths = []
    for path in str((runtime_env or {}).get("PATH") or "").split(os.pathsep):
        if (os.path.isabs(path) and "/tmp/arg0/" not in path and
                not path.endswith("/tmp/arg0") and path not in paths):
            paths.append(path)
    for path in ("/opt/cluster/bin", "/home/user/bin", "/opt/lsf/bin"):
        if path not in paths:
            paths.append(path)
    result["PATH"] = os.pathsep.join(paths)
    storage = storage_info if isinstance(storage_info, dict) else {}
    name = str(storage.get("environment") or "")
    if name and _TOOL_ENV_NAME_RE.match(name):
        result[name] = str((runtime_env or {}).get(name) or "")
    # --tool-env is an intentional override, distinct from copying the
    # submit host's ambient credentials/loader environment. PATH continues
    # through the allocation-preserving merge above.
    for name in explicit_keys or []:
        if (name != "PATH" and _TOOL_ENV_NAME_RE.match(name) and
                name in (runtime_env or {})):
            result[name] = str(runtime_env[name])
    return result


def _target_path_lines(extra_path):
    """Preserve allocation PATH; append only target-visible directories."""
    if not extra_path:
        return []
    return [
        "_camc_path=${PATH:-/usr/bin:/bin}",
        "_camc_extra_path=%s" % shlex.quote(str(extra_path)),
        "_camc_previous_ifs=$IFS",
        "_camc_restore_glob=''",
        "case $- in *f*) ;; *) set -f; _camc_restore_glob=1 ;; esac",
        "IFS=:",
        "for _camc_dir in $_camc_extra_path; do",
        "  case \"$_camc_dir\" in /*) ;; *) continue ;; esac",
        "  [ -d \"$_camc_dir\" ] || continue",
        "  case \":$_camc_path:\" in *\":$_camc_dir:\"*) ;; "
        "*) _camc_path=$_camc_path:$_camc_dir ;; esac",
        "done",
        "IFS=$_camc_previous_ifs",
        "if [ -n \"$_camc_restore_glob\" ]; then set +f; fi",
        "PATH=$_camc_path; export PATH",
        "unset _camc_path _camc_extra_path _camc_dir _camc_previous_ifs _camc_restore_glob",
    ]


def _launcher_binary(env, names):
    """Resolve one site command without depending on the caller's bash PATH."""
    for name in names:
        if os.path.isabs(name):
            if os.path.isfile(name) and os.access(name, os.X_OK):
                return name
            continue
        resolved = shutil.which(name, path=(env or {}).get("PATH"))
        if resolved:
            return resolved
    return ""


def default_tool_launcher(env=None):
    """Choose local launch without discovery, queries, or subprocesses.

    Remote scheduling is always an explicit operator choice.
    """
    return "none"


def launcher_requires_rocky89(env):
    """An optional site policy; portable launches do not require one OS build."""
    return str((env or {}).get("CAMC_LAUNCHER_REQUIRE_ROCKY89", "")).lower() in ("1", "true", "yes")

def _rocky89_check_lines(probe=False):
    """Check the actual target namespace, without trusting submit-host hints."""
    return [
        "_camc_os=$(if [ -r /etc/os-release ]; then "
        ". /etc/os-release; printf '%s|%s' \"${ID:-unknown}\" \"${VERSION_ID:-unknown}\"; fi)",
        "_camc_libc=$(/usr/bin/getconf GNU_LIBC_VERSION 2>/dev/null || "
        "/bin/getconf GNU_LIBC_VERSION 2>/dev/null || :)",
        "if [ \"$_camc_os\" != 'rocky|8.9' ] || [ \"$_camc_libc\" != 'glibc 2.28' ]; then",
        "  printf '[launcher] environment: requires Rocky Linux 8.9 / glibc 2.28; found %s, %s\\n' "
        "\"${_camc_os:-unknown}\" \"${_camc_libc:-unknown}\" >&2",
        "  exit 125",
        "fi",
        "printf '%s\\n' %s" % ("%s", shlex.quote(_ROCKY89_MARKER if probe else
            "[launcher] environment: Rocky Linux 8.9 / glibc 2.28")),
        "unset _camc_os _camc_libc",
    ]


def verify_launcher_environment(env, allocation=None):
    """Return whether this process's real namespace passes the configured policy."""
    if allocation and _legacy_container(allocation):
        return False
    rc, output, _ = _launcher_process(
        ["/bin/sh", "-c", "\n".join(_rocky89_check_lines(probe=True))],
        env=env, timeout=5)
    return rc == 0 and _ROCKY89_MARKER in output.splitlines()


def _legacy_container(candidate):
    return bool(re.search(r"(?:^|[\s,])legacy-container(?:$|[\s,])",
                          str(candidate.get("application") or ""), re.IGNORECASE))


def _launcher_process(argv, env=None, cwd=None, timeout=10, tty=False):
    """Run one bounded launcher-discovery command; return ``(rc,out,err)``."""
    terminal = ()
    try:
        stdin = subprocess.DEVNULL
        if tty:
            # battach exits on stdin EOF. /dev/null can therefore return 0
            # before the remote probe runs or produces its result. Keep an
            # idle PTY open for the bounded probe, just like the real pane.
            import pty
            terminal = pty.openpty()
            stdin = terminal[1]
        result = subprocess.run(
            argv, cwd=cwd, env=env, timeout=timeout,
            stdin=stdin, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, universal_newlines=True)
        return result.returncode, result.stdout or "", result.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as exc:
        return 127, "", str(exc)
    finally:
        for fd in terminal:
            os.close(fd)


def _job_description_value(description, name):
    match = re.search(
        r"(?:^|\s)%s=([^\s]+)" % re.escape(str(name)),
        str(description or ""))
    return match.group(1).rstrip(">") if match else ""


def _reusable_shell_allocation(command):
    """Only reuse a shell whose lifetime is independent of an agent frontend.

    ``sh /path/to/target`` and ``bash -c TOOL`` are tool jobs, even though
    their executable is a shell. Unknown commands deliberately fail closed.
    Explicit user-selected launchers are not subject to this auto policy.
    """
    try:
        argv = shlex.split(str(command or ""), posix=True)
    except ValueError:
        return False
    if not argv or os.path.basename(argv[0]) not in _AUTORUN_SHELLS:
        return False
    return all(arg == "--login" or re.match(r"^-[ilf]+$", arg)
               for arg in argv[1:])


def _parse_autorun_jobs(output, selected_tool, current_project="",
                        reusable_only=False, progress=None):
    """Parse and rank safe user-owned autorun LSF attachment candidates."""
    candidates = []
    for raw in str(output or "").splitlines():
        fields = raw.rstrip("\n").split("|", 8)
        if len(fields) != 9:
            continue
        (job_id, status, service_class, interactive, host, project,
         job_name, command, description) = [item.strip() for item in fields]
        if (not job_id.isdigit() or status != "RUN" or
                service_class != _autorun_service_class() or interactive != "Y" or
                not host or host == "-"):
            continue
        # Parallel jobs report e.g. "16*host". SSH needs the real hostname;
        # a multi-host job is not this launcher's single-host shell pool.
        execution_host = re.match(r"^(?:[0-9]+\*)?([A-Za-z0-9][A-Za-z0-9_.-]*)$", host)
        if not execution_host:
            continue
        host = execution_host.group(1)
        # Filter before host deduplication: a newer tool job must not hide
        # an independent shell allocation on the same execution host.
        if reusable_only and not _reusable_shell_allocation(command):
            if progress:
                progress("battach: job %s is not a standalone shell allocation; skipped" % job_id)
            continue
        command_name = ""
        try:
            command_argv = shlex.split(command, posix=True)
            if command_argv:
                command_name = os.path.basename(command_argv[0]).lower()
        except ValueError:
            pass
        job_name_base = os.path.basename(job_name).lower()
        generic_shell = (command_name in _AUTORUN_SHELLS and
                         job_name_base in _AUTORUN_SHELLS)
        ai_tool = _job_description_value(description, "CAM_TOOL")
        virtual_queue = _job_description_value(
            description, "CAM_JOB_QUEUE")
        preferred_queue = (
            virtual_queue.startswith("o_pri_interactive_cpu_") or
            ("interactive" in virtual_queue and
             "regress" not in virtual_queue))
        score = (
            int(bool(current_project) and project == current_project),
            int(bool(ai_tool) and ai_tool.lower() == str(selected_tool).lower()),
            int(generic_shell),
            int(preferred_queue),
            int(job_id),
        )
        candidates.append({
            "job_id": job_id,
            "host": host,
            "project": project,
            "job_name": job_name,
            "command": command,
            "ai_tool": ai_tool,
            "virtual_queue": virtual_queue,
            "score": score,
        })
    # Automatic reuse prefers the newest job ID, regardless of project/tool
    # affinity. Keep every independent allocation so full/failed jobs fall
    # through to older candidates. Explicit selections retain their ranking.
    if reusable_only:
        candidates.sort(key=lambda item: int(item["job_id"]), reverse=True)
    else:
        candidates.sort(key=lambda item: item["score"], reverse=True)
    # Capacity belongs to a job, not a hostname: two independent allocations
    # can run on one host, and the newest one may already be full.
    return candidates


def _long_job_execution_host(output):
    """LSF uses Dispatched to for some interactive RUN jobs.

    Read actual event lines and prefer the latest dispatch after a requeue.
    Inline occurrences in descriptions/commands are not execution evidence.
    """
    hosts = re.findall(
        r"^[ \t]*(?:[^<>\r\n]*:[ \t]*)?"
        r"(?:Started\s+on|Dispatched\s+to)(?:\s+\d+\s+Hosts/Processors)?"
        r"\s*<([^>\r\n]+)>",
        str(output or ""), re.IGNORECASE | re.MULTILINE)
    return hosts[-1].strip() if hosts else ""


def _verify_autorun_job_long(output, candidate, expected_user=""):
    """Recheck one candidate against unwrapped ``bjobs -l -UF`` metadata."""
    text = str(output or "")
    required = (
        "Job <%s>" % candidate["job_id"],
        "Service Class <%s>" % _autorun_service_class(),
        "Status <RUN>",
        "Interactive",
    )
    if not all(token in text for token in required):
        return False
    if (_normalized_lsf_host(_long_job_execution_host(text)) !=
            _normalized_lsf_host(candidate["host"])):
        return False
    user = str(expected_user or "")
    return not user or user.isdigit() or "User <%s>" % user in text


def _long_job_field(output, name):
    name_pattern = r"\s+".join(
        re.escape(part) for part in str(name).split())
    match = re.search(r"\b%s\s*<([^>]+)>" % name_pattern,
                      str(output or ""), re.IGNORECASE)
    return match.group(1).strip() if match else ""


def _current_username(env):
    try:
        import pwd
        name = pwd.getpwuid(os.getuid()).pw_name
        if name:
            return str(name)
    except (ImportError, KeyError, OSError):
        pass
    for key in ("USER", "LOGNAME"):
        name = str((env or {}).get(key) or "").strip()
        if name and not name.isdigit():
            return name
    return ""


def _normalized_lsf_host(value):
    host = str(value or "").strip().strip("<>")
    host = re.sub(r"^\d+\*", "", host)
    host = host.split()[0] if host else ""
    return host.rstrip(".").split(".", 1)[0].lower()


def detect_current_autorun_allocation(env=None, local_host=None,
                                      current_user=None):
    """Return safe metadata when this process is inside its RUN autorun job.

    ``LSB_JOBID`` is only a hint. The job record must still prove ownership,
    RUN state, autorun service class, interactive mode, and execution on this
    host. Failure to query or verify the record deliberately returns None so
    callers can use their ordinary launcher path.
    """
    effective_env = dict(env or {})
    job_id = str(effective_env.get("LSB_JOBID") or "").strip()
    if not job_id.isdigit():
        return None

    bjobs = _launcher_binary(effective_env, (
        "/opt/lsf/bin/bjobs", "bjobs"))
    if not bjobs:
        return None
    expected_user = str(current_user or _current_username(effective_env)).strip()
    if not expected_user:
        return None
    expected_host = _normalized_lsf_host(local_host or socket.gethostname())
    if not expected_host:
        return None

    rc, output, _stderr = _launcher_process(
        [bjobs, "-l", "-UF", job_id], env=effective_env, timeout=10)
    if rc:
        return None

    record_job_id = _long_job_field(output, "Job")
    user = _long_job_field(output, "User")
    service_class = _long_job_field(output, "Service Class")
    status = _long_job_field(output, "Status")
    host = _long_job_execution_host(output)
    text = str(output or "")
    description_start = re.search(
        r"\bJob\s+Description\s*<", text, re.IGNORECASE)
    summary = text[:description_start.start()] if description_start else text
    if (record_job_id != job_id or user != expected_user or
            service_class != _autorun_service_class() or status != "RUN" or
            not re.search(
                r"\bInteractive\s+pseudo-terminal\s+shell\s+mode\b",
                summary, re.IGNORECASE) or
            _normalized_lsf_host(host) != expected_host):
        return None

    description = str(output or "")
    result = {
        "job_id": job_id,
        "service_class": service_class,
        "host": _normalized_lsf_host(host),
        "project": _long_job_field(output, "Project"),
        "queue": _long_job_field(output, "Queue"),
        "virtual_queue": _job_description_value(
            description, "CAM_JOB_QUEUE"),
    }
    application = _long_job_field(output, "Application")
    if application:
        result["application"] = application
    result.update(_allocation_resources(output))
    submit_host = _long_job_field(output, "Submitted from host")
    if submit_host:
        result["submit_host"] = submit_host
    return result


def _project_wrapper_binary(env):
    command = str((env or {}).get("CAMC_PROJECT_WRAPPER") or "")
    return _launcher_binary(env, (command,)) if command else ""


def _resolve_launcher_project(workdir, env, project_wrapper_bin):
    project = str((env or {}).get("CAMC_LSF_PROJECT") or "")
    if project:
        if not re.match(r"^[A-Za-z0-9_.-]+$", project):
            raise ValueError("invalid CAMC_LSF_PROJECT")
        return project
    if not project_wrapper_bin:
        return ""
    rc, stdout, stderr = _launcher_process(
        [project_wrapper_bin, "resolve_validate"], env=env, cwd=workdir, timeout=10)
    project = next((line.strip() for line in reversed(stdout.splitlines()) if line.strip()), "")
    if rc or not re.match(r"^[A-Za-z0-9_.-]+$", project):
        raise ValueError("launcher project resolution failed: %s" % (stderr or "project unavailable"))
    return project


def _resolve_or_save_launcher_project(workdir, env, project_wrapper_bin):
    # Project registration is an operator action, never an implicit write.
    return _resolve_launcher_project(workdir, env, project_wrapper_bin)


def _qsub_launcher(workdir, env, preset="auto"):
    project_wrapper = _project_wrapper_binary(env)
    qsub = _launcher_binary(env, ((env or {}).get("CAMC_LSF_SUBMIT_BIN", "bsub"), "qsub"))
    if not qsub:
        raise ValueError("%s launcher requires qsub" % preset)
    project = _resolve_or_save_launcher_project(workdir, env, project_wrapper)
    prefix = [project_wrapper, "run", project, qsub] if project_wrapper else [qsub]
    return (prefix + _auto_qsub_options(preset, env=env) + ["{command}",
    ], {
        "preset": preset,
        "transport": "qsub",
        "project": project,
        "fallback": preset == "auto",
        "_auto_plan": [],
        "_allocation_preset": preset,
        "_allow_local_fallback": preset == "auto",
        "require_rocky89": launcher_requires_rocky89(env),
    }, ["%s: submitting a new qsub allocation for project %s" %
        (preset, project)])


def _private_script(workdir, prefix, body):
    """Write an executable, owner-only script under the shared workdir."""
    root = os.path.abspath(workdir)
    directory = tempfile.mkdtemp(prefix=prefix, dir=root)
    path = os.path.join(directory, "run")
    try:
        with open(path, "w") as script:
            script.write("#!/bin/sh\n")
            script.write(body)
            if not body.endswith("\n"):
                script.write("\n")
        os.chmod(path, 0o700)
        return directory, path
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def _shell_allocation_job(bjobs, job_id, env, workdir, requirements=None):
    """Return verified RUN metadata; keep a genuine PEND job pending."""
    import time
    # qsub can report its job ID before the queried LSF view exposes the row.
    # Retry that short visibility race without submitting another allocation.
    for attempt in range(3):
        rc, output, error = _launcher_process(
            [bjobs, "-noheader", "-o", _BJOBS_FORMAT, "-u",
             _current_username(env), job_id], env=env, cwd=workdir, timeout=10)
        if rc:
            raise ValueError("shell allocation query failed: %s" %
                             (error or output or rc))
        rows = [line.split("|", 8) for line in output.splitlines()
                if line.split("|", 1)[0].strip() == job_id]
        if rows or attempt == 2:
            break
        time.sleep(.5)
    if len(rows) != 1 or len(rows[0]) != 9:
        raise ValueError("shell allocation query did not return one job record")
    fields = rows[0]
    if fields[1].strip() == "PEND":
        return None
    candidates = _parse_autorun_jobs(output, "", reusable_only=True)
    candidate = next((c for c in candidates if c["job_id"] == job_id), None)
    if candidate is None:
        raise ValueError("shell allocation is not a RUN autorun shell")
    rc, output, _error = _launcher_process(
        [bjobs, "-l", "-UF", job_id], env=env, cwd=workdir, timeout=10)
    if rc or not _verify_autorun_job_long(
            output, candidate, expected_user=_current_username(env)):
        raise ValueError("shell allocation ownership/host verification failed")
    if _legacy_container({"application": _long_job_field(output, "Application")}):
        raise ValueError("shell allocation uses an unsupported container")
    candidate.update(_allocation_resources(output))
    candidate.update(queue=_long_job_field(output, "Queue"),
                     submit_host=_long_job_field(output, "Submitted from host"),
                     service_class=_autorun_service_class())
    required_cores, required_memory = requirements or (_AUTO_ALLOCATION_CORES, _AUTO_ALLOCATION_MEMORY_MB)
    if candidate["cores"] < required_cores or candidate["memory_mb"] < required_memory:
        raise ValueError("shell allocation requires at least %s cores / %sMB" %
                         (required_cores, required_memory))
    return candidate


def _shell_allocation_runtime_directory():
    # TMPDIR can be on NFS. The keeper's socket/lock must be host-local.
    return os.path.join("/tmp", "camc-allocations-%s" % os.getuid())


def _ensure_background_shell(qsub_argv, bjobs, tmux, env, workdir, pool_index=0):
    """Keep one independent interactive shell per local namespace/project.

    The detached tmux server owns qsub's PTY, so closing an agent pane or
    exiting an attached tool does not close the allocation's stdin. The
    lock and socket are host-local, never NFS sockets/locks. A pending
    submission is reused rather than duplicated by concurrent launches.
    """
    import fcntl
    import hashlib
    import stat
    import time
    queue = qsub_argv[qsub_argv.index("-q") + 1] if "-q" in qsub_argv else _AUTO_ALLOCATION_QUEUE
    cores = int(qsub_argv[qsub_argv.index("-n") + 1]) if "-n" in qsub_argv else _AUTO_ALLOCATION_CORES
    memory = re.search(r"_(16|32|64|128)G(?:_|$)", queue)
    requirements = (cores, int(memory.group(1)) * 1024 if memory else _AUTO_ALLOCATION_MEMORY_MB)
    root = _shell_allocation_runtime_directory()
    try:
        os.mkdir(root, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("unsafe shell allocation runtime directory")
    key = hashlib.sha256((str(pool_index) + "\0" + "\0".join(qsub_argv)).encode("utf-8")).hexdigest()[:16]
    lock_path = os.path.join(root, key + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        lock_info = os.fstat(fd)
        if lock_info.st_uid != os.getuid() or not stat.S_ISREG(lock_info.st_mode):
            raise ValueError("unsafe shell allocation lock")
        fcntl.flock(fd, fcntl.LOCK_EX)
        config = os.path.join(root, key + ".tmux.conf")
        with open(config, "w") as stream:
            stream.write("set-option -g remain-on-exit on\nset-option -g history-limit 2000\n")
        os.chmod(config, 0o600)
        base = [tmux, "-S", os.path.join(root, key + ".sock"), "-f", config]
        rc, _out, _err = _launcher_process(
            base + ["has-session", "-t", "shell"], env=env, timeout=5)
        if not rc:
            _rc, dead, _error = _launcher_process(
                base + ["display-message", "-p", "-t", "shell:0.0", "#{pane_dead}"],
                env=env, timeout=5)
            if not _rc and dead.strip() == "1":
                _rc, pane, _error = _launcher_process(
                    base + ["capture-pane", "-p", "-J", "-t", "shell:0.0", "-S", "-100"],
                    env=env, timeout=5)
                jobs = re.findall(r"Job <(\d+)>", pane)
                if jobs:
                    status_rc, status, status_error = _launcher_process(
                        [bjobs, "-noheader", "-o", "stat", jobs[-1]],
                        env=env, cwd=workdir, timeout=10)
                    gone = status_rc and re.search(r"(?:not found|No matching job)", status_error + status)
                    if status.strip() not in ("DONE", "EXIT") and not gone:
                        raise ValueError("shell keeper exited; allocation outcome needs inspection")
                elif _rc:
                    raise ValueError("could not inspect the exited shell keeper")
                rc, _out, _error = _launcher_process(base + ["kill-server"], env=env, timeout=5)
                if rc:
                    raise ValueError("could not replace the exited shell keeper")
                rc = 1
        created = bool(rc)
        if rc:
            clean_env = dict(env)
            for name in list(clean_env):
                if (name in ("TMUX", "TMUX_PANE", "LSB_JOBID", "LSB_JOBINDEX",
                             "CAMC_MESSAGE_MAILBOX", "CAMC_MESSAGE_WORKER") or
                        name.startswith("CAMC_AGENT_")):
                    clean_env.pop(name, None)
            command = "exec " + " ".join(shlex.quote(a) for a in qsub_argv)
            rc, _out, error = _launcher_process(
                base + ["new-session", "-d", "-s", "shell", "-x", "120", "-y", "32",
                        "-c", workdir, command], env=clean_env, timeout=10)
            if rc:
                raise ValueError("background shell submission could not start: %s" % error)
            print("[launcher] allocation: requesting %s cores / %sGB independent shell" %
                  (cores, requirements[1] // 1024), flush=True)
        else:
            print("[launcher] allocation: reusing background shell request", flush=True)
        # Only creation is serialized. All waiting agent panes may observe
        # this same pending request without blocking one another's logs.
        fcntl.flock(fd, fcntl.LOCK_UN)
        submission_deadline = time.monotonic() + 180
        last = ""
        while True:
            rc, pane, error = _launcher_process(
                base + ["capture-pane", "-p", "-J", "-t", "shell:0.0", "-S", "-100"],
                env=env, timeout=5)
            if rc:
                raise ValueError("background shell keeper unavailable: %s" % error)
            jobs = re.findall(r"Job <(\d+)>", pane)
            if jobs:
                job_id = jobs[-1]
                candidate = _shell_allocation_job(bjobs, job_id, env, workdir, requirements)
                if candidate:
                    print("[launcher] allocation: job %s RUN on %s; attaching" %
                          (job_id, candidate["host"]), flush=True)
                    return candidate, created
                message = "job %s pending; waiting for dispatch" % job_id
                if message != last:
                    print("[launcher] allocation: " + message, flush=True)
                    last = message
            else:
                throttled = "Pending job threshold reached" in pane
                if throttled and last != "admission":
                    print("[launcher] allocation: scheduler admission limit; waiting for retry", flush=True)
                    last = "admission"
                rc, dead, _error = _launcher_process(
                    base + ["display-message", "-p", "-t", "shell:0.0", "#{pane_dead}"],
                    env=env, timeout=5)
                if rc or dead.strip() == "1":
                    raise ValueError("background shell submission exited before a job was created")
                if not throttled and time.monotonic() >= submission_deadline:
                    raise ValueError("shell submission still waiting; background request retained")
            time.sleep(3)
    finally:
        os.close(fd)


def run_shell_allocation_launcher(config_path):
    """Internal launcher worker: qsub a shell, then battach the tool once."""
    import json
    with open(config_path) as stream:
        config = json.load(stream)
    env = dict(os.environ)
    workdir = config["workdir"]
    try:
        battach = _launcher_binary(env, ("/opt/lsf/bin/battach", "battach"))
        bjobs = _launcher_binary(env, ("/opt/lsf/bin/bjobs", "bjobs"))
        tmux = _launcher_binary(env, ("/bin/tmux", "tmux"))
        if not battach or not bjobs or not tmux:
            raise ValueError("background shell requires battach, bjobs and tmux")
        project_wrapper, qsub = config["project_wrapper"], config["qsub"]
        project = config.get("project") or _resolve_or_save_launcher_project(
            workdir, env, project_wrapper)
        qsub_argv = (([project_wrapper, "run", project, qsub] if project_wrapper else [qsub]) +
                     _auto_qsub_options(config.get("preset", "auto"), env=env) + ["/bin/sh -i"])
        for pool_index in range(64):
            candidate, created = _ensure_background_shell(
                qsub_argv, bjobs, tmux, env, workdir, pool_index)
            if _allocation_slot_count(candidate["job_id"]) >= _AUTO_ALLOCATION_MAX_AGENTS:
                print("[launcher] allocation: job %s full (16/16); checking next pool" %
                      candidate["job_id"], flush=True)
                continue
            receipt = config.get("receipt")
            if receipt:
                details = _launch_details(candidate)
                details.update(
                    transport="battach", allocation="standalone-shell",
                    submit_host=candidate.get("submit_host") or
                        (socket.gethostname() if created else ""),
                    virtual_queue=candidate.get("virtual_queue") or
                        qsub_argv[qsub_argv.index("-q") + 1],
                    cores=candidate.get("cores"), memory_mb=candidate.get("memory_mb"),
                    max_agents=_AUTO_ALLOCATION_MAX_AGENTS, created=created)
                with open(receipt, "w") as stream:
                    json.dump(details, stream)
                os.chmod(receipt, 0o600)
            target = config["target"]
            guard_dir = ""
            try:
                if config.get("exec_worker"):
                    guard_dir, target = _private_script(workdir, ".camc-slot-",
                        "exec " + " ".join(shlex.quote(a) for a in
                        config["exec_worker"] + [candidate["job_id"], "--", "/bin/sh", target]))
                print("[launcher] battach: starting tool in job %s (%s/16 occupied)" %
                      (candidate["job_id"], _allocation_slot_count(candidate["job_id"])), flush=True)
                rc = subprocess.call([battach, "-L", target, candidate["job_id"]],
                                     env=env, cwd=workdir)
            finally:
                if guard_dir:
                    shutil.rmtree(guard_dir, ignore_errors=True)
            # Capacity can fill between the check and target-side atomic
            # claim. Retry only before the original target actually started.
            if rc != 75 or not config.get("exec_worker") or os.path.exists(config.get("started_path") or ""):
                return rc
        raise ValueError("allocation pool exhausted")
    except (ValueError, OSError) as exc:
        print("[launcher] allocation: %s" % exc, flush=True)
        return 125
    except KeyboardInterrupt:
        return 130


def resolve_local_target_tool_path(selected_tool, target_tool, env,
                                   tool_dir=None, configured_binary=None,
                                   use_env_tool=False):
    """Best-effort local absolute path to try in a remote launch target.

    A remote allocation may have a different PATH and filesystem view, so
    failure to resolve locally is not fatal. The target-side probe still
    resolves and validates the command before it starts.
    """
    from camc_pkg.runtime_env import (
        _PATH_TOOL_ALIASES, _is_executable_file, resolve_tool,
        resolve_tool_with_source)

    class _RuntimeView(object):
        def __init__(self, runtime_env):
            self.env = runtime_env

    runtime = _RuntimeView(env or {})
    names = []
    for name in (target_tool, configured_binary):
        value = str(name or "").strip()
        if value and value not in names:
            names.append(value)
    for alias in _PATH_TOOL_ALIASES.get(selected_tool, (selected_tool,)):
        if alias and alias not in names:
            names.append(alias)

    if tool_dir:
        for name in names:
            candidate = os.path.join(tool_dir, os.path.basename(name))
            if _is_executable_file(candidate):
                return candidate
        resolved = resolve_tool_with_source(
            runtime, selected_tool, use_env_tool=use_env_tool,
            tool_dir=tool_dir)
        if resolved.get("source") == "tool-dir" and resolved.get("bin"):
            return resolved["bin"]

    if not use_env_tool:
        for name in names:
            if os.path.isabs(name) and _is_executable_file(name):
                return name

    # Keep explicit adapter aliases, then use the same golden-before-PATH
    # policy as a local launch. Looking up the standard alias on PATH first
    # silently selected personal/shared npm installations for remote tools.
    aliases = _PATH_TOOL_ALIASES.get(selected_tool, (selected_tool,))
    for name in names:
        if not name or os.path.isabs(name) or name in aliases:
            continue
        path = resolve_tool(runtime, name)
        if path and _is_executable_file(path):
            return path

    resolved = resolve_tool_with_source(
        runtime, selected_tool, use_env_tool=use_env_tool)
    path = resolved.get("bin")
    if path and resolved.get("source") == "golden":
        # Bind this launch to the selected release rather than following a
        # moving latest link again when the queued command eventually runs.
        path = os.path.realpath(path)
    return path if path and os.path.isabs(path) else ""


def _target_tool_resolution_lines(target_tool, preferred_tool_path="",
                                  version_args=None, env_assignments=None):
    """Return POSIX shell statements that choose a runnable absolute path."""
    quoted_tool = shlex.quote(str(target_tool or ""))
    quoted_preferred = shlex.quote(str(preferred_tool_path or ""))
    version_args = (["--version"] if version_args is None else
                    [str(item) for item in version_args])
    env_values = [str(item) for item in (env_assignments or [])]
    probe_prefix = ["/usr/bin/env"] if env_values else []
    probe_command = (" ".join(
        probe_prefix + [shlex.quote(item) for item in env_values] +
        ['"$_camc_candidate"'] +
        [shlex.quote(item) for item in version_args])
        if version_args else ":")
    return [
        "_camc_tool=''",
        "_camc_unrunnable=0",
        "_camc_check_tool() {",
        "  _camc_candidate=$1",
        "  case \"$_camc_candidate\" in /*) ;; *) "
        "_camc_candidate=\"$PWD/$_camc_candidate\" ;; esac",
        "  [ -f \"$_camc_candidate\" ] && [ -x \"$_camc_candidate\" ] "
        "|| return 1",
        "  if %s >/dev/null 2>&1; then" % probe_command,
        "    _camc_tool=$_camc_candidate",
        "    return 0",
        "  fi",
        "  _camc_unrunnable=1",
        "  return 1",
        "}",
        "if [ -n %s ]; then _camc_check_tool %s || :; fi" %
        (quoted_preferred, quoted_preferred),
        "if [ -z \"$_camc_tool\" ] && [ -n %s ]; then" % quoted_tool,
        "  _camc_candidate=$(command -v %s 2>/dev/null || :)" % quoted_tool,
        "  if [ -n \"$_camc_candidate\" ] && "
        "[ \"$_camc_candidate\" != %s ]; then" % quoted_preferred,
        "    _camc_check_tool \"$_camc_candidate\" || :",
        "  fi",
        "fi",
    ]


def _target_tool_probe_script(target_tool, workdir, selected_tool="",
                              preferred_tool_path="", version_args=None,
                              target_path="", require_rocky89=False,
                              thread_environment=None):
    """Resolve and smoke-test a tool inside an LSF job before selecting it."""
    quoted_workdir = shlex.quote(os.path.abspath(workdir))
    lines = ["cd %s || exit 125" % quoted_workdir]
    if require_rocky89:
        lines.extend(_rocky89_check_lines(probe=True))
    from camc_pkg.runtime_env import managed_thread_pool_environment
    for name, value in sorted(managed_thread_pool_environment(
            selected_tool, thread_environment).items()):
        lines.append("%s=%s; export %s" % (name, shlex.quote(value), name))
    lines.extend(_target_path_lines(target_path))
    lines.extend(_target_tool_resolution_lines(
        target_tool, preferred_tool_path, version_args))
    lines.extend((
        "if [ -n \"$_camc_tool\" ]; then",
        "  printf '__CAMC_TARGET_TOOL__%s\\n' \"$_camc_tool\"",
        "  exit 0",
        "fi",
        "if [ \"$_camc_unrunnable\" -eq 1 ]; then",
        "  printf '%s\\n' __CAMC_TARGET_TOOL_UNRUNNABLE__ >&2",
        "  exit 126",
        "fi",
        "printf '%s\\n' __CAMC_TARGET_TOOL_MISSING__ >&2",
        "exit 127",
    ))
    return "\n".join(lines) + "\n"


def build_resolved_tool_command(tool_argv, target_tool, workdir,
                                preferred_tool_path="", version_args=None,
                                started_path="", started_transport="",
                                started_status_path="", require_rocky89=False,
                                tool_exec_prefix=None, started_metadata=None):
    """Build a target-side resolve/verify/exec command for non-battach paths.

    This is used by qsub and raw launch templates, where a target-side probe
    cannot run until the final allocation/host has started. It resolves the
    preferred local absolute path first, then the target's PATH, validates the
    selected executable with the adapter version command, and execs that same
    absolute path with the original tool arguments.
    """
    command = list(tool_argv or [])
    index = 1 if command and command[0] == "env" else 0
    env_assignments = []
    if index:
        while (index < len(command) and "=" in command[index]
               and not command[index].startswith("-")):
            env_assignments.append(command[index])
            index += 1
    if index >= len(command):
        raise ValueError("tool command does not contain an executable")
    tool_args = command[index + 1:]
    version_args = (["--version"] if version_args is None else
                    [str(item) for item in version_args])
    lines = ["cd %s || exit 125" % shlex.quote(os.path.abspath(workdir))]
    if require_rocky89:
        lines.extend(_rocky89_check_lines())
    lines.extend(_target_tool_resolution_lines(
        target_tool, preferred_tool_path, version_args, env_assignments))
    lines.extend((
        "if [ -z \"$_camc_tool\" ]; then",
        "  if [ \"$_camc_unrunnable\" -eq 1 ]; then",
        "    echo 'camc: target tool exists but failed its version check' >&2",
        "    exit 126",
        "  fi",
        "  echo 'camc: target tool was not found or is not executable' >&2",
        "  exit 127",
        "fi",
    ))
    exec_prefix = "exec"
    if env_assignments:
        exec_prefix += " /usr/bin/env " + " ".join(
            shlex.quote(item) for item in env_assignments)
    prefix = list(tool_exec_prefix or [])
    if prefix:
        prefix += ["--started-path", started_path,
                   "--started-status-path", started_status_path,
                   "--transport", started_transport, "--"]
    exec_args = [exec_prefix] + [shlex.quote(str(item)) for item in prefix] + ['"$_camc_tool"'] + [
        shlex.quote(str(item)) for item in tool_args]
    if started_status_path and started_metadata is not None:
        import json
        path = shlex.quote(started_status_path + ".json")
        data = shlex.quote(json.dumps(_launch_details(started_metadata)))
        lines.append("(umask 077; printf '%%s\\n' %s > %s.tmp.$$ && "
                     "mv -f %s.tmp.$$ %s) || :" % (data, path, path, path))
    lines.extend(_target_host_receipt_lines(started_status_path))
    if started_status_path and not prefix:
        lines.append("printf '%%s\\n' %s > %s || exit 125" % (
            shlex.quote(started_transport),
            shlex.quote(started_status_path)))
    if started_path and not prefix:
        lines.append(": > %s || exit 125" % shlex.quote(started_path))
    lines.append(" ".join(exec_args))
    return ["/bin/sh", "-c", "\n".join(lines) + "\n"]


def _target_tool_from_probe(stdout):
    marker = "__CAMC_TARGET_TOOL__"
    for line in str(stdout or "").splitlines():
        if line.startswith(marker):
            path = line[len(marker):].strip()
            if os.path.isabs(path) and "\n" not in path and "\r" not in path:
                return path
    return ""


def _ssh_launcher_prefix(ssh, host, tty=True):
    return [ssh, "-tt" if tty else "-T", "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=5", "-o", "ConnectionAttempts=1", host]


def _auto_remaining_plan(candidates, battach, ssh, project_wrapper, qsub,
                         current_project, first_battach=0, first_ssh=0):
    """Keep fallbacks private; SSH is an independent host transport."""
    plan = []
    if battach:
        for candidate in candidates[first_battach:]:
            if project_wrapper and _legacy_container(candidate):
                continue
            plan.append(dict(_launch_details(candidate), transport="battach", argv=[
                battach, "-L", "{command}", candidate["job_id"]]))
    if ssh:
        for candidate in candidates[first_ssh:]:
            plan.append(dict(_launch_details(candidate), transport="ssh", argv=
                         _ssh_launcher_prefix(ssh, candidate["host"]) +
                         ["{command}"]))
    if qsub:
        plan.append({"transport": "qsub", "project_wrapper": project_wrapper,
                     "qsub": qsub, "project": current_project})
    return plan


def resolve_named_tool_launcher(preset_info, selected_tool, workdir, env,
                                target_tool=None, target_tool_path="",
                                target_tool_version_args=None, progress=None,
                                selection=None):
    """Resolve a named launcher to argv plus secret-free metadata/notices."""
    preset = preset_info[0]
    if preset in ("q16g", "q128g") or re.match(r"^c[1-9][0-9]*g(16|32|64|128)$", preset):
        return _qsub_launcher(workdir, env, preset=preset)
    if preset != "auto":
        raise ValueError("unsupported named tool launcher: %s" % preset)
    report = progress or (lambda message: None)
    selection = selection or {}
    method = selection.get("method")
    if method not in (None, "battach", "ssh", "qsub"):
        raise ValueError("unsupported manual launcher step")
    if method == "qsub":
        launcher, metadata, notices = _qsub_launcher(workdir, env, preset="manual")
        metadata["fallback"] = False
        return launcher, metadata, notices

    bjobs = _launcher_binary(env, ("/opt/lsf/bin/bjobs", "bjobs"))
    battach = _launcher_binary(
        env, ("/opt/lsf/bin/battach", "battach"))
    ssh = _launcher_binary(env, ("/bin/ssh", "ssh"))
    qsub = _launcher_binary(env, ((env or {}).get("CAMC_LSF_SUBMIT_BIN", "bsub"), "qsub"))
    project_wrapper = _project_wrapper_binary(env)
    require_rocky89 = launcher_requires_rocky89(env)
    current_project = ""
    notices = []
    discovery_failure = ""
    target_tool = str(target_tool or selected_tool)
    if project_wrapper:
        try:
            current_project = _resolve_launcher_project(
                workdir, env, project_wrapper)
        except ValueError as exc:
            notices.append(str(exc))

    candidates = []
    user = ""
    report("battach: checking reusable autorun jobs")
    if bjobs:
        user = (_current_username(env) if method else
                str((env or {}).get("USER") or (env or {}).get("LOGNAME") or ""))
        if not user:
            try:
                import pwd
                user = pwd.getpwuid(os.getuid()).pw_name
            except (ImportError, KeyError):
                user = str(os.getuid())
        argv = [bjobs, "-noheader", "-o", _BJOBS_FORMAT, "-u", user]
        rc, stdout, stderr = _launcher_process(
            argv, env=env, cwd=workdir, timeout=15)
        if rc:
            report("battach: job query failed (exit %s)" % rc)
            discovery_failure = (stderr or stdout or
                                 "exit %d" % rc).strip()[:200]
            notices.append("%s: bjobs discovery failed: %s" %
                           (preset, discovery_failure))
        else:
            if method == "battach":
                # Filter before host deduplication so an explicitly selected
                # older job on the same host is not discarded by ranking.
                stdout = "\n".join(line for line in stdout.splitlines()
                                   if line.split("|", 1)[0].strip() == selection["job_id"])
            candidates = _parse_autorun_jobs(
                stdout, selected_tool, current_project=current_project,
                reusable_only=not bool(method), progress=report)
            if method == "ssh":
                candidates = [c for c in candidates if _normalized_lsf_host(c["host"]) ==
                              _normalized_lsf_host(selection["host"])]
            report("battach: bjobs found %d autorun candidate(s)" % len(candidates))
    else:
        report("battach: bjobs unavailable")
        notices.append("%s: bjobs not found" % preset)

    verified = []
    for candidate in candidates:
        long_rc, long_stdout, _long_stderr = _launcher_process(
            [bjobs, "-l", "-UF", candidate["job_id"]],
            env=env, cwd=workdir, timeout=10)
        if (long_rc or not _verify_autorun_job_long(
                long_stdout, candidate, expected_user=user)):
            notices.append(
                "%s: job %s metadata/EXEC_HOST changed; skipping" %
                (preset, candidate["job_id"]))
            report("battach: job %s failed LSF metadata/host verification; skipped" % candidate["job_id"])
            continue
        candidate["application"] = _long_job_field(long_stdout, "Application")
        candidate.update(queue=_long_job_field(long_stdout, "Queue"),
                         submit_host=_long_job_field(long_stdout, "Submitted from host"),
                         service_class=_autorun_service_class())
        candidate.update(_allocation_resources(long_stdout))
        if not method and not auto_allocation_has_resources(candidate):
            report("battach: job %s below 16 cores / 128GB; skipped" % candidate["job_id"])
            continue
        if not method and _allocation_slot_count(candidate["job_id"]) >= _AUTO_ALLOCATION_MAX_AGENTS:
            report("battach: job %s full (16/16); skipped" % candidate["job_id"])
            continue
        verified.append(candidate)

    preferred_tool_path = target_tool_path
    if not verified:
        report("%s: no verified target; no fallback" % method if method else
               "battach: no verified autorun job; trying ssh")
    if verified and not battach and method != "ssh":
        report("battach: executable unavailable; no fallback" if method else
               "battach: executable unavailable; trying ssh")
        notices.append("%s: battach not found" % preset)
    if battach and method != "ssh":
        for candidate_index, candidate in enumerate(verified):
            if require_rocky89 and _legacy_container(candidate):
                report("battach: job %s uses legacy-container; requires Rocky Linux 8.9; skipped" % candidate["job_id"])
                continue
            report("battach: probing job %s on %s" %
                   (candidate["job_id"], candidate["host"]))
            probe_dir = ""
            try:
                probe_dir, probe_path = _private_script(
                    workdir, ".camc-battach-probe-",
                    _target_tool_probe_script(
                        target_tool, workdir, selected_tool=selected_tool,
                        preferred_tool_path=preferred_tool_path,
                        version_args=target_tool_version_args,
                        target_path=launcher_target_environment(env)["PATH"],
                        require_rocky89=require_rocky89,
                        thread_environment=env))
                rc, stdout, stderr = _launcher_process(
                    [battach, "-L", probe_path, candidate["job_id"]],
                    env=env, cwd=workdir, timeout=15, tty=True)
            except (IOError, OSError) as exc:
                rc, stdout, stderr = 1, "", str(exc)
            finally:
                if probe_dir:
                    shutil.rmtree(probe_dir, ignore_errors=True)
            target_tool_path = _target_tool_from_probe(stdout)
            probe_diagnostics = "%s\n%s" % (stdout or "", stderr or "")
            if (rc == 0 and target_tool_path and
                    (not require_rocky89 or _ROCKY89_MARKER in stdout.splitlines())):
                report("battach: selected job %s on %s" %
                       (candidate["job_id"], candidate["host"]))
                notices.append(
                    "%s: using job %s on %s (%s)" %
                    (preset, candidate["job_id"], candidate["host"],
                     candidate["virtual_queue"] or "virtual queue unknown"))
                return ([battach, "-L", "{command}", candidate["job_id"]], {
                    **_launch_details(candidate),
                    "preset": "manual" if method else preset,
                    "transport": "battach",
                    "job_id": candidate["job_id"],
                    "host": candidate["host"],
                    "project": candidate["project"],
                    "virtual_queue": candidate["virtual_queue"],
                    "fallback": candidate != candidates[0] if not method else False,
                    "require_rocky89": require_rocky89,
                    **({"_auto_plan": _auto_remaining_plan(
                        verified, battach, ssh, project_wrapper, qsub,
                        current_project, first_battach=candidate_index + 1)} if not method else {}),
                    # Consumed by cmd_run to pin launch to the executable
                    # resolved inside this same LSF job context. The CLI
                    # removes this private field before persistence.
                    "_target_tool_path": target_tool_path,
                }, notices)
            report("battach: job %s probe failed (exit %s); %s" %
                   (candidate["job_id"], rc, "no fallback" if method else "continuing"))
            if ("__CAMC_TARGET_TOOL_MISSING__" in probe_diagnostics or
                    "__CAMC_TARGET_TOOL_UNRUNNABLE__" in probe_diagnostics):
                if "__CAMC_TARGET_TOOL_UNRUNNABLE__" in probe_diagnostics:
                    reason = ("target tool %s could not start in the LSF job "
                              "environment" % selected_tool)
                else:
                    reason = ("target tool %s is not executable in the LSF job "
                              "environment" % target_tool)
                notices.append(
                    "%s: job %s host %s skipped: %s" %
                    (preset, candidate["job_id"], candidate["host"], reason))
            else:
                detail = (stderr or stdout or "").strip()[:200]
                notices.append(
                    "%s: job %s host %s unavailable%s" %
                    (preset, candidate["job_id"], candidate["host"],
                     (": " + detail) if detail else ""))
    if ssh and method != "battach":
        for candidate_index, candidate in enumerate(verified):
            report("ssh: probing %s" % candidate["host"])
            probe_body = _target_tool_probe_script(
                target_tool, workdir, selected_tool=selected_tool,
                preferred_tool_path=preferred_tool_path,
                version_args=target_tool_version_args,
                target_path=launcher_target_environment(env)["PATH"],
                require_rocky89=require_rocky89,
                thread_environment=env)
            # ssh passes its command through the user's login shell. tcsh
            # cannot safely parse a multiline POSIX script inside quotes.
            # The shared workdir is also used for the actual target script.
            probe_dir = ""
            try:
                probe_dir, probe_path = _private_script(
                    workdir, ".camc-ssh-probe-", probe_body)
                probe_command = "/bin/sh %s" % shlex.quote(probe_path)
                rc, stdout, stderr = _launcher_process(
                    _ssh_launcher_prefix(ssh, candidate["host"], tty=False) +
                    [probe_command], env=env, cwd=workdir, timeout=15)
            except (IOError, OSError):
                rc, stdout, stderr = 125, "", "could not create SSH probe"
            finally:
                if probe_dir:
                    shutil.rmtree(probe_dir, ignore_errors=True)
            resolved_path = _target_tool_from_probe(stdout)
            if (rc == 0 and resolved_path and
                    (not require_rocky89 or _ROCKY89_MARKER in stdout.splitlines())):
                report("ssh: selected %s (host shell)" % candidate["host"])
                notices.append("%s: using SSH host %s (job %s); "
                               "host shell, not an allocation attachment" %
                               ("manual" if method else "auto", candidate["host"], candidate["job_id"]))
                return (_ssh_launcher_prefix(ssh, candidate["host"]) +
                        ["{command}"], {
                            "preset": "manual" if method else "auto", "transport": "ssh",
                            "job_id": candidate["job_id"],
                            "host": candidate["host"], "fallback": not bool(method),
                            "require_rocky89": require_rocky89,
                            "_target_tool_path": resolved_path,
                            **({"_auto_plan": _auto_remaining_plan(
                                verified, "", ssh, project_wrapper, qsub,
                                current_project, first_ssh=candidate_index + 1)} if not method else {}),
                        }, notices)
            report("ssh: %s probe failed (exit %s); %s" %
                   (candidate["host"], rc, "no fallback" if method else "continuing"))
            notices.append("auto: SSH host %s unavailable: %s" %
                           (candidate["host"],
                            (stderr or stdout or "exit %s" % rc).strip()[:200]))
    if method:
        raise ValueError("manual %s step could not verify and prepare the selected target; no fallback attempted" % method)
    if preset == "auto":
        report("ssh: no usable target; trying qsub")
        report("qsub: checking executable and project")
        try:
            launcher, metadata, qsub_notices = _qsub_launcher(
                workdir, env, preset=preset)
            metadata["_auto_plan"] = []
            report("qsub: prepared; submission will run in tmux")
            return launcher, metadata, notices + qsub_notices
        except ValueError as exc:
            detail = str(exc)
            reason = ("submission not configured" if "CAMC_LSF_QUEUE" in detail else
                      "submission executable unavailable" if "requires qsub" in detail else
                      "project setup failed")
            report("qsub: %s; trying local" % reason)
            report("local: selected (none)")
            return [], {"preset": "auto", "transport": "local",
                        "fallback": True,
                        "fallback_order": ["direct", "battach", "ssh", "qsub", "local"]}, notices
    raise ValueError("unsupported named tool launcher: %s" % preset)


def inspect_tool_launcher(selected_tool, workdir, env):
    """Read LSF/project metadata only; never attach, submit, save or run a tool."""
    allocation = detect_current_autorun_allocation(env)
    binaries = {name: _launcher_binary(env, paths) for name, paths in (
        ("bjobs", ("/opt/lsf/bin/bjobs", "bjobs")),
        ("battach", ("/opt/lsf/bin/battach", "battach")),
        ("ssh", ("/bin/ssh", "ssh")),
        ("qsub", ((env or {}).get("CAMC_LSF_SUBMIT_BIN", "bsub"), "qsub")),
        ("project_wrapper", (((env or {}).get("CAMC_PROJECT_WRAPPER") or ""),)))}
    project, project_status = "", "unavailable"
    if binaries["project_wrapper"]:
        try:
            project = _resolve_launcher_project(workdir, env, binaries["project_wrapper"])
            project_status = "verified"
        except ValueError:
            project_status = "not resolved; project setup may be required on use qsub"
    jobs, query_status = [], "bjobs unavailable"
    if binaries["bjobs"]:
        user = _current_username(env)
        if user:
            rc, output, _ = _launcher_process(
                [binaries["bjobs"], "-noheader", "-o", _BJOBS_FORMAT, "-u", user],
                env=env, cwd=workdir, timeout=15)
            query_status = "verified" if not rc else "bjobs query failed"
            if not rc:
                for candidate in _parse_autorun_jobs(
                        output, selected_tool, project, reusable_only=True):
                    rc, text, _ = _launcher_process(
                        [binaries["bjobs"], "-l", "-UF", candidate["job_id"]],
                        env=env, cwd=workdir, timeout=10)
                    if not rc and _verify_autorun_job_long(text, candidate, user):
                        job = {k: candidate[k] for k in
                               ("job_id", "host", "project", "virtual_queue")}
                        job["application"] = _long_job_field(text, "Application")
                        job.update(_allocation_resources(text))
                        job["occupied"] = _allocation_slot_count(job["job_id"])
                        if auto_allocation_has_resources(job) and job["occupied"] < _AUTO_ALLOCATION_MAX_AGENTS:
                            jobs.append(job)
    require_rocky89 = launcher_requires_rocky89(env)
    battach_jobs = [j for j in jobs if not (require_rocky89 and _legacy_container(j))]
    if allocation and require_rocky89 and not verify_launcher_environment(env, allocation):
        allocation = None
    return {
        "self": {"status": "verified" if allocation else "unavailable",
                 "allocation": allocation},
        "battach": {"status": "eligible" if binaries["battach"] and battach_jobs else "unavailable",
                    "jobs": battach_jobs, "query_status": query_status,
                    "skipped_jobs": [j for j in jobs if j not in battach_jobs],
                    "probe": "not checked"},
        "ssh": {"status": "not checked" if binaries["ssh"] and jobs else "unavailable",
                "hosts": sorted(set(j["host"] for j in jobs))},
        "qsub": {"status": "available" if binaries["qsub"] and (env or {}).get("CAMC_LSF_QUEUE") else "unavailable",
                 "queue": (env or {}).get("CAMC_LSF_QUEUE", ""), "service_class": (env or {}).get("CAMC_LSF_SERVICE_CLASS", ""),
                 "cores": _AUTO_ALLOCATION_CORES, "memory_mb": _AUTO_ALLOCATION_MEMORY_MB,
                 "max_agents": _AUTO_ALLOCATION_MAX_AGENTS,
                 "environment": "configured target runtime" if require_rocky89 else "portable",
                 "project": project, "project_status": project_status},
        "local": {"status": "not checked", "explicit_only": True},
    }


def build_launcher_command(launcher_argv, tool_argv, bootstrap_dirs=None,
                           target_env=None, target_unset=None,
                           exec_command=True):
    """Append the safely quoted target command to a launcher prefix.

    A single standalone ``{command}`` remains supported for compatibility
    with older custom launcher templates and for internal launchers.
    """
    exec_argv = ["env"]
    for name in sorted(set(str(item) for item in (target_unset or [])
                           if _TOOL_ENV_NAME_RE.match(str(item)))):
        exec_argv += ["-u", name]
    for name in sorted((target_env or {})):
        if not _TOOL_ENV_NAME_RE.match(str(name)):
            raise ValueError("invalid launcher target environment name: %s" % name)
        if name != "PATH":
            exec_argv.append("%s=%s" % (name, str(target_env[name])))
    if len(exec_argv) == 1:
        exec_argv = []
    tool_argv = list(tool_argv)
    path_lines = _target_path_lines((target_env or {}).get("PATH"))
    if path_lines and tool_argv[:2] == ["/bin/sh", "-c"] and len(tool_argv) == 3:
        tool_argv[2] = "\n".join(path_lines + [tool_argv[2]])
        path_lines = []
    tool_command = " ".join(
        shlex.quote(str(item)) for item in exec_argv + list(tool_argv))
    directories = sorted(set(str(path) for path in (bootstrap_dirs or [])
                             if path))
    if directories:
        quoted = " ".join(shlex.quote(path) for path in directories)
        command_prefix = "exec " if exec_command else ""
        command = ("umask 077 && mkdir -p -- %s && chmod 700 -- %s && %s%s"
                   % (quoted, quoted, command_prefix, tool_command))
    else:
        command = tool_command
    if path_lines:
        command = "\n".join(path_lines + [command])
    if "{command}" in launcher_argv:
        return [command if item == "{command}" else item
                for item in launcher_argv]
    return list(launcher_argv) + [command]


def build_battach_launcher_command(launcher_argv, tool_argv, workdir,
                                   bootstrap_dirs=None, target_env=None,
                                   target_unset=None,
                                   exit_status_path=None, require_rocky89=False,
                                   tool_exec_prefix=None):
    """Build a private one-shot executable for ``battach -L``.

    LSF's ``battach -L`` accepts an executable path rather than argv. A
    mode-0700 script in the shared workdir bridges that interface without
    relying on a login shell or a reconstructed PATH. The tmux pane runs the
    battach command directly. The script unlinks itself in the attached job
    before starting the tool and can record the tool's exit status on shared
    storage for camc's monitor.
    """
    placeholders = [i for i, item in enumerate(launcher_argv)
                    if item == "{command}"]
    if (len(placeholders) != 1 or placeholders[0] == 0 or
            launcher_argv[placeholders[0] - 1] != "-L"):
        raise ValueError("battach launcher must use -L {command}")

    root = os.path.abspath(workdir)
    if tool_exec_prefix:
        target = launcher_target_binary(tool_argv)
        tool_argv = build_resolved_tool_command(
            tool_argv, target, workdir, preferred_tool_path=target,
            tool_exec_prefix=tool_exec_prefix, started_transport="battach",
            started_status_path=(exit_status_path + ".launcher" if exit_status_path else ""))
    command = build_launcher_command(
        ["{command}"], tool_argv, bootstrap_dirs=bootstrap_dirs,
        target_env=target_env, target_unset=target_unset,
        exec_command=not bool(exit_status_path))[0]
    directory = tempfile.mkdtemp(
        prefix=".camc-battach-launch-", dir=root)
    script_path = os.path.join(directory, "run")
    script_lines = [
        "#!/bin/sh",
        "/bin/rm -f -- \"$0\" || exit 126",
        "/bin/rmdir -- %s 2>/dev/null || :" % shlex.quote(directory),
        "cd %s || exit 125" % shlex.quote(root),
    ]
    if require_rocky89:
        script_lines.extend(_rocky89_check_lines())
    if exit_status_path:
        script_lines.extend(_target_host_receipt_lines(str(exit_status_path) + ".launcher"))
        if not tool_exec_prefix:
            script_lines.append("printf '%%s\\n' battach > %s || exit 125" %
                                shlex.quote(str(exit_status_path) + ".launcher"))
    script_lines.append(command)
    if exit_status_path:
        quoted_status = shlex.quote(str(exit_status_path))
        script_lines.extend((
            "_camc_rc=$?",
            "printf '%%s\\n' \"$_camc_rc\" > %s.tmp.$$ && "
            "mv -f %s.tmp.$$ %s" % (
                quoted_status, quoted_status, quoted_status),
            "exit \"$_camc_rc\"",
        ))
    script_lines.append("")
    script_body = "\n".join(script_lines)
    try:
        with open(script_path, "w") as script:
            script.write(script_body)
        os.chmod(script_path, 0o700)
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise

    actual_launcher = list(launcher_argv)
    actual_launcher[placeholders[0]] = script_path
    return actual_launcher, directory


def build_private_launcher_command(launcher_argv, tool_argv, workdir, **kwargs):
    """Keep multiline target preparation out of remote login-shell parsing."""
    body = build_launcher_command(["{command}"], tool_argv, **kwargs)[0]
    directory, script = _private_script(workdir, ".camc-api-target-", body)
    return build_launcher_command(launcher_argv, ["/bin/sh", script]), directory


def build_auto_launcher_command(launcher_argv, metadata, remote_tool_argv,
                                workdir, target_tool,
                                preferred_tool_path="", version_args=None,
                                bootstrap_dirs=None, target_env=None,
                                target_unset=None, exit_status_path=None,
                                local_tool_argv=None, tool_exec_prefix=None,
                                allocation_worker=None, allocation_exec=None):
    """Try transports on the submit host until a target starts the tool.

    A private shared marker distinguishes connection/submission failures from
    an agent that actually started and subsequently exited. Only the former
    advance the chain. No SSH is involved in the battach stages.
    """
    directory = tempfile.mkdtemp(prefix=".camc-auto-launch-", dir=workdir)
    marker = os.path.join(directory, "started")
    files = [marker]
    lines = ["#!/bin/sh", "umask 077"]
    primary_tool_path = launcher_target_binary(remote_tool_argv)
    stages = [{**_launch_details(metadata), "transport": metadata["transport"], "argv": launcher_argv,
               "job_id": metadata.get("job_id"),
               "tool_path": (primary_tool_path
                             if os.path.isabs(primary_tool_path) else
                             preferred_tool_path)}]
    stages.extend(metadata.get("_auto_plan") or [])
    if metadata.get("_allow_local_fallback", True):
        stages.append({"transport": "local"})
    local_tool_argv = (list(local_tool_argv) if local_tool_argv is not None
                       else list(remote_tool_argv))

    def write_script(name, body):
        path = os.path.join(directory, name)
        with open(path, "w") as script:
            script.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, 0o700)
        files.append(path)
        return path

    def record_exit():
        if not exit_status_path:
            return []
        quoted = shlex.quote(exit_status_path)
        return ["printf '%%s\\n' \"$_camc_rc\" > %s.tmp.$$ && "
                "mv -f %s.tmp.$$ %s" % (quoted, quoted, quoted)]

    try:
        for index, stage in enumerate(stages):
            transport = stage["transport"]
            local = transport == "local"
            shell_allocation = bool(
                transport == "qsub" and allocation_worker)
            tool_argv = local_tool_argv if local else remote_tool_argv
            local_binary = launcher_target_binary(local_tool_argv)
            tool_path = ((preferred_tool_path or local_binary) if local else
                         (stage.get("tool_path") or preferred_tool_path))
            started_metadata = _launch_details(stage)
            if local:
                started_metadata["host"] = socket.gethostname()
            if shell_allocation:
                started_metadata.update(transport="battach", allocation="standalone-shell")
            target_command = build_resolved_tool_command(
                tool_argv, target_tool, workdir,
                preferred_tool_path=tool_path, version_args=version_args,
                started_path=marker, started_transport="battach" if shell_allocation else transport,
                started_status_path=(exit_status_path + ".launcher"
                                     if exit_status_path else ""),
                started_metadata=started_metadata,
                require_rocky89=not local and bool(metadata.get("require_rocky89")),
                tool_exec_prefix=tool_exec_prefix)
            if allocation_exec and not local and not shell_allocation and stage.get("job_id"):
                target_command = list(allocation_exec) + [stage["job_id"], "--"] + target_command
            target_body = build_launcher_command(
                ["{command}"], target_command,
                bootstrap_dirs=bootstrap_dirs, target_env=None if local else target_env,
                target_unset=target_unset)[0]
            target_path = write_script("target-%d" % index, target_body)
            if local:
                launch_line = "/bin/sh %s" % shlex.quote(target_path)
            elif transport == "battach":
                command = [target_path if item == "{command}" else item
                           for item in stage["argv"]]
                launch_line = " ".join(shlex.quote(item) for item in command)
            elif shell_allocation:
                import json
                argv = stage.get("argv") or []
                settings = {
                    "project_wrapper": (argv[0] if argv[1:2] == ["run"] else "") if argv else stage.get("project_wrapper", ""),
                    "qsub": (argv[3] if argv[1:2] == ["run"] else argv[0]) if argv else stage["qsub"],
                    "project": (argv[2] if argv[1:2] == ["run"] else "") if argv else stage.get("project", ""),
                    "workdir": workdir, "target": target_path,
                    "preset": metadata.get("_allocation_preset", "auto"),
                    "receipt": exit_status_path + ".allocation" if exit_status_path else "",
                    "exec_worker": allocation_exec,
                    "started_path": marker,
                }
                config_path = os.path.join(directory, "allocation-%s.json" % index)
                with open(config_path, "w") as stream:
                    json.dump(settings, stream)
                os.chmod(config_path, 0o600)
                files.append(config_path)
                launch_line = " ".join(shlex.quote(item) for item in
                                       list(allocation_worker) + [config_path])
            elif stage.get("argv"):
                command = build_launcher_command(
                    stage["argv"], ["/bin/sh", target_path])
                launch_line = " ".join(shlex.quote(item) for item in command)
            else:
                prefix = ([stage["project_wrapper"], "run", stage.get("project") or "", stage["qsub"]]
                          if stage.get("project_wrapper") else [stage["qsub"]])
                try:
                    argv = prefix + _auto_qsub_options() + ["/bin/sh %s" % shlex.quote(target_path)]
                    launch_line = " ".join(shlex.quote(item) for item in argv)
                except ValueError:
                    launch_line = "(echo '[launcher] submission is not configured' >&2; exit 125)"
            lines.append("printf '%s\\n' %s" % (
                "%s", shlex.quote("[launcher] %s: starting" % transport)))
            lines.append(launch_line)
            lines.append("_camc_rc=$?")
            lines.append("if [ -f %s ]; then" % shlex.quote(marker))
            if exit_status_path:
                lines.append("if [ ! -s %s ]; then printf '%s\\n' %s > %s; fi" % (
                    shlex.quote(exit_status_path + ".launcher"),
                    "%s", shlex.quote(transport),
                    shlex.quote(exit_status_path + ".launcher")))
            lines.extend(record_exit())
            lines.extend(["exit \"$_camc_rc\"", "fi"])
            lines.append("printf '[launcher] %s: failed (exit %%s)%s\\n' \"$_camc_rc\"" %
                         (transport, "" if local else "; trying next"))
        lines.extend(record_exit())
        lines.append("exit \"$_camc_rc\"")
        runner = os.path.join(directory, "run")
        files.append(runner)
        cleanup = "/bin/rm -f -- %s; /bin/rmdir -- %s 2>/dev/null || :" % (
            " ".join(shlex.quote(path) for path in files),
            shlex.quote(directory))
        lines.insert(2, "trap %s EXIT" % shlex.quote(cleanup))
        write_script("run", "\n".join(lines[1:]))
        return [runner], directory
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise


def launcher_target_binary(command):
    """Return the target-side executable name from an adapter command."""
    index = 0
    if command and command[0] == "env":
        index = 1
        while (index < len(command) and "=" in command[index]
               and not command[index].startswith("-")):
            index += 1
    return command[index] if index < len(command) else ""


def replace_launcher_target_binary(command, target_binary):
    """Return a copy of adapter argv with its executable slot replaced."""
    result = list(command or [])
    index = 0
    if result and result[0] == "env":
        index = 1
        while (index < len(result) and "=" in result[index]
               and not result[index].startswith("-")):
            index += 1
    if index < len(result) and target_binary:
        result[index] = str(target_binary)
    return result


def without_launcher_auto_permission(command):
    """Remove Claude's legacy auto mode before adding native autorun."""
    result = list(command)
    for index in range(len(result) - 1):
        if result[index:index + 2] == ["--permission-mode", "auto"]:
            del result[index:index + 2]
            break
    return result
