"""CLI commands and main entry point (argparse)."""

import argparse
import hashlib
import json
import logging
import os
import re
import select
import shlex
import signal
import shutil
import subprocess
import sys
import time
import socket as _sock
from uuid import uuid4, uuid5, NAMESPACE_DNS as _UUID_NS
from pathlib import Path

from camc_pkg import __build__
from camc_pkg.ov_host import agent_identity_environment, ov_host_description
from camc_pkg.skills import list_skills, install_manifest_skills, install_home_skills
from camc_pkg.tool_launcher import (
    auto_allocation_has_resources,
    auto_allocation_has_capacity,
    build_auto_launcher_command,
    build_battach_launcher_command,
    build_launcher_command,
    build_private_launcher_command,
    build_resolved_tool_command,
    default_tool_launcher,
    detect_current_autorun_allocation,
    launcher_requires_rocky89,
    verify_launcher_environment,
    inspect_tool_launcher,
    launcher_target_environment,
    launcher_start_pending,
    launcher_status,
    launcher_target_binary,
    named_tool_launcher,
    parse_tool_launcher,
    record_uses_tool_launcher,
    resolve_local_target_tool_path,
    replace_launcher_target_binary,
    resolve_named_tool_launcher,
    run_shell_allocation_launcher,
    run_allocation_tool,
    without_launcher_auto_permission,
)


def run_api_proxy(argv=None):
    from camc_pkg.api_proxy import run_api_proxy as _api_proxy_run
    return _api_proxy_run(argv)


def run_target_api_tool(argv=None):
    from camc_pkg.api_proxy import run_target_api_tool as _api_tool_run
    return _api_tool_run(argv)


_PHASE1_STORAGE_RELPATHS = (
    "logs",
    "archives",
    os.path.join("cron", "logs"),
    os.path.join("cron", "archive"),
)


def _mkdir_p(path):
    try:
        os.makedirs(path)
    except OSError:
        if not os.path.isdir(path):
            raise


_TOOL_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TOOL_ENV_REF_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


def _apply_tool_env(runtime, entries):
    """Apply literal repeatable NAME=VALUE overrides to one runtime."""
    keys = []
    for entry in entries or []:
        if "=" not in entry:
            raise ValueError("--tool-env must use NAME=VALUE: %s" % entry)
        name, value = entry.split("=", 1)
        if not _TOOL_ENV_NAME_RE.match(name):
            raise ValueError("invalid --tool-env name: %s" % name)
        if "\x00" in value:
            raise ValueError("--tool-env value may not contain NUL: %s" % name)
        value = _TOOL_ENV_REF_RE.sub(
            lambda match: runtime.env.get(match.group(1) or match.group(2), ""),
            value)
        runtime.env[name] = value
        if name == "PATH":
            runtime.path = value
        keys.append(name)
    return keys


def _parse_tool_args(entries):
    """Parse repeatable shell-like argument strings into literal argv."""
    argv = []
    for entry in entries or []:
        try:
            argv.extend(shlex.split(entry, posix=True))
        except ValueError as e:
            raise ValueError("invalid --tool-args: %s" % e)
    if any("\x00" in arg for arg in argv):
        raise ValueError("--tool-args may not contain NUL")
    return argv


def _is_writable_dir(path):
    try:
        _mkdir_p(path)
        probe = os.path.join(path, ".camc-write-test-%d" % os.getpid())
        with open(probe, "w") as f:
            f.write("ok")
        try:
            os.unlink(probe)
        except OSError:
            pass
        return True
    except Exception:
        return False


def _find_phase1_storage_root():
    """Return an external data root for Phase 1 storage, or None.

    CAMC_DATA_DIR is the explicit override. If unset, detect common
    scratch roots. All failures are non-fatal: this runs at camc
    startup and must never block the user's command.
    """
    explicit = os.environ.get("CAMC_DATA_DIR")
    if explicit:
        root = os.path.expanduser(explicit)
        return root if _is_writable_dir(root) else None

    user = os.environ.get("USER", "")
    if not user:
        return None

    # Try NIS auto.home first. This is best-effort only.
    try:
        out = subprocess.check_output(
            ["ypcat", "-k", "auto.home"], timeout=5,
            stderr=subprocess.DEVNULL
        ).decode("utf-8", errors="replace")
        for line in out.splitlines():
            if line.startswith("scratch.%s" % user):
                candidate = "/home/%s" % line.split()[0]
                if _is_writable_dir(candidate):
                    return candidate
    except Exception:
        pass

    for suffix in ("_gpu", "", "_gpu_1", "_gpu_2"):
        candidate = "/home/user%s%s" % (user, suffix)
        if os.path.isdir(candidate) and _is_writable_dir(candidate):
            return candidate
    return None


def _copy_tree_contents(src, dst):
    """Copy src directory contents into dst. Raise on any copy error."""
    _mkdir_p(dst)
    for root, dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        target_root = dst if rel == "." else os.path.join(dst, rel)
        _mkdir_p(target_root)
        for d in dirs:
            source_dir = os.path.join(root, d)
            if os.path.islink(source_dir):
                continue
            _mkdir_p(os.path.join(target_root, d))
        for name in files:
            source_file = os.path.join(root, name)
            target_file = os.path.join(target_root, name)
            if os.path.isdir(source_file):
                continue
            shutil.copy2(source_file, target_file)


def _relocate_camc_dir_best_effort(relpath, root):
    """Best-effort symlink relocation for one ~/.cam subdirectory.

    Safety rules:
      * missing source: no-op
      * existing symlink: no-op
      * copy must succeed before source is renamed
      * if symlink creation fails after rename, restore the original
      * all exceptions are swallowed by caller
    """
    src = os.path.join(os.path.expanduser("~"), ".cam", relpath)
    if os.path.islink(src) or not os.path.isdir(src):
        return False
    dst = os.path.join(root, ".cam", relpath)
    try:
        if os.path.realpath(src) == os.path.realpath(dst):
            return False
    except Exception:
        pass

    _copy_tree_contents(src, dst)

    tmp = "%s.old.%d" % (src, os.getpid())
    os.rename(src, tmp)
    try:
        os.symlink(dst, src)
    except Exception:
        try:
            os.rename(tmp, src)
        except Exception:
            pass
        return False
    try:
        shutil.rmtree(tmp)
    except Exception:
        pass
    log.info("Moved camc %s to external storage: %s", relpath, dst)
    return True


def _ensure_phase1_storage():
    """Phase 1 home-quota protection.

    Move only heavy, non-critical runtime directories out of ~/.cam and
    symlink them back. This is intentionally best-effort: if discovery,
    copy, rename, symlink, or cleanup fails, camc continues exactly as
    before. Small metadata/config stays in ~/.cam.
    """
    root = _find_phase1_storage_root()
    if not root:
        return
    for relpath in _PHASE1_STORAGE_RELPATHS:
        try:
            _relocate_camc_dir_best_effort(relpath, root)
        except Exception:
            # Never let storage relocation break camc startup.
            pass


def _ensure_logs_on_scratch():
    """Backward-compatible entry point for Phase 1 storage relocation."""
    try:
        _ensure_phase1_storage()
    except Exception:
        # Never let home-quota protection break camc startup.
        pass


def _gen_agent_id():
    """Generate an 8-char agent ID from hostname + time + random."""
    raw = "%s-%s-%s" % (_sock.gethostname(), time.time(), uuid4().hex[:8])
    return uuid5(_UUID_NS, raw).hex[:8]

from camc_pkg import __version__, CAM_DIR, CONFIGS_DIR, CONTEXT_FILE, LOGS_DIR, PIDS_DIR, SOCKETS_DIR, log
from camc_pkg.utils import _now_iso, _time_ago, _load_default_context, _build_command, _kill_monitor, _run
from camc_pkg.adapters import (_EMBEDDED_CONFIGS, _load_config,
                               install_default_configs, install_default_boot_configs)
from camc_pkg.storage import AgentStore, EventStore
from camc_pkg.transport import (
    _find_tmux_socket, capture_tmux, tmux_session_exists,
    tmux_send_input, tmux_send_key, tmux_kill_session, create_tmux_session,
    tmux_rename_session, tmux_submit_input, tmux_stop_agent_pane,
)
from camc_pkg.system_prompt import (
    target_file, write_block, strip_block, load_prompt_text,
)
from camc_pkg.monitor import (
    _run_monitor, _normalize_screen, _content_hash, _strip_ascii_digits,
)
# Cron module: bare names (no `as` aliases). build_camc.py strips this
# import line during bundling; the names then live at the top level of
# the single-file build because the bundler inlines cron.py before
# cli.py. Aliased imports would not survive the strip — `as <alias>`
# names simply vanish from the bundled namespace. Keep bare names and
# rely on the fact that cron.py exports unique identifiers (no clash
# with anything else in cli.py).
from camc_pkg.cron import (
    CronConfig, CronStore, CronJobStore,
    DuplicateJobName, CorruptCronJSON, CorruptCronConfig,
    AmbiguousJobKey, tick, cron_run,
    ensure_cron_scheduler, run_cron_scheduler, has_local_cron_work,
    cron_scheduler_present,
    parse_every, parse_daily, parse_at, parse_in,
    build_job, DEFAULT_TIMEOUT_SECONDS,
    _archive_job, _append_runs, _emit_event, _hostname, _same_host,
)
from camc_pkg.formatters import (
    print_table, print_panel, print_detail, print_success, print_error, print_warning,
    print_info, styled_status, styled_state, _c, _HAS_RICH,
)

# Resolve the camc script path for spawning monitor subprocesses.
# When running as single-file build, sys.argv[0] is the script itself.
# When running as `python -m camc_pkg`, we fall back to `-m camc_pkg`.
_CAMC_SCRIPT = os.path.abspath(sys.argv[0]) if os.path.isfile(sys.argv[0]) else None


def _agent_tool(agent):
    task = agent.get("task")
    if isinstance(task, dict) and task.get("tool"):
        return task.get("tool")
    return agent.get("tool", "")


def _launcher_progress(message):
    print("[launcher] %s" % message, flush=True)


def cmd_env(args):
    """F-08: read-only diagnostic for the effective runtime env + tool
    readiness. NEVER modifies anything; safe to invoke on production
    hosts. Used by tests + by humans debugging "tmux says command not
    found" vs "PATH looks fine in my shell" disagreements."""
    from camc_pkg.runtime_env import (
        build_runtime_env, check_tool_readiness, resolve_tool,
        resolve_tool_with_source)
    tool = getattr(args, "tool", None) or "claude"
    config = _load_config(tool)
    tool_binary = config.command[0] if config.command else None
    # context.json is metadata only; it must not implicitly alter
    # standalone camc runtime env. Default runtime env comes from the
    # user's login shell unless an explicit future runtime profile is
    # requested.
    env_setup = None
    runtime = build_runtime_env(env_setup=env_setup)
    adapter_readiness = getattr(config, "readiness", None)
    readiness = check_tool_readiness(runtime, tool, tool_binary,
                                     readiness=adapter_readiness)

    if getattr(args, "json", False):
        out = {
            "tool":             tool,
            "tool_binary":      tool_binary,
            "env_setup":        env_setup,
            "source":           runtime.source,
            "shell":            runtime.shell,
            "path":             runtime.path,
            "warnings":         runtime.warnings,
            "issues":           [{"level": l, "message": m} for l, m in readiness["issues"]],
            "resolved":         readiness["resolved"],
            "readiness_source": readiness.get("readiness_source", "fallback"),
        }
        print(json.dumps(out, indent=2))
        return

    print("Effective env source: %s" % runtime.source)
    print("Readiness source:     %s" % readiness.get("readiness_source", "fallback"))
    print("Login shell:          %s" % (runtime.shell or "(unknown)"))
    print("PATH:                 %s" % runtime.path)
    if runtime.warnings:
        print("Warnings from env capture:")
        for w in runtime.warnings:
            print("  - %s" % w)
    print("Resolved:")
    print("  tmux: %s" % readiness["resolved"].get("tmux", "(not found)"))
    print("  %s:   %s" % (tool, readiness["resolved"].get("tool", "(not found)")))
    if readiness["issues"]:
        print("Readiness issues:")
        for level, msg in readiness["issues"]:
            print("  [%s] %s" % (level.upper(), msg))
    else:
        print("Readiness: OK")


def cmd_init(args):
    """Interactive setup wizard."""
    print("camc v%s — Coding Agent Manager (standalone)" % __version__)
    print()

    # 1. Check tmux
    print("Checking dependencies...")
    tmux_path = shutil.which("tmux")
    if tmux_path:
        print_success("tmux: %s" % tmux_path)
    else:
        print_error("tmux: NOT FOUND (required)")
        print("  Install: apt install tmux / brew install tmux")
        sys.exit(1)

    # Check available tools
    for tool_name in ("claude", "codex", "cursor-agent", "pi", "devin"):
        path = shutil.which(tool_name)
        if path:
            print_success("%s: %s" % (tool_name, path))
        else:
            print("  · %s: not found" % tool_name)

    # 2. Create directories
    print()
    print("Setting up directories...")
    for d in (CAM_DIR, CONFIGS_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    print("  Config: %s" % CAM_DIR)

    # 3. Write adapter configs (templates for [[confirm]] customization).
    # install_default_configs() writes one TOML per supported tool,
    # skipping any file the user has already edited. With --force it
    # rewrites them from the current embedded TOML snapshot.
    print()
    print("Writing adapter configs...")
    results = install_default_configs(force=getattr(args, "force", False))
    for filename, status in results.items():
        if status == "skipped_exists":
            print("  · %s: exists (use --force to overwrite)" % filename)
        elif status in ("created", "overwritten"):
            print_success(filename)
        else:
            print_error("%s: %s" % (filename, status))

    print()
    print("Writing boot configs...")
    boot_results = install_default_boot_configs(force=getattr(args, "force", False))
    for filename, status in boot_results.items():
        if status == "skipped_exists":
            print("  · %s: exists (use --force to overwrite)" % filename)
        elif status in ("created", "overwritten"):
            print_success(filename)
        else:
            print_error("%s: %s" % (filename, status))

    # 4. Create context.json template
    _load_default_context()
    print()
    print("  Context template: %s" % CONTEXT_FILE)

    # 5. Done
    print()
    print("Setup complete!")
    print()
    print("Quick start:")
    print("  camc run \"fix the tests\"          # Launch a Codex agent")
    print("  camc run                           # Codex interactive mode")
    print("  camc run -t claude \"fix tests\"   # Explicit Claude agent")
    print("  camc list                          # Show all agents")
    print("  camc logs <id> -f                  # Follow output")
    print("  camc attach <id>                   # Attach to tmux")
    print("  camc stop <id>                     # Stop an agent")


def _want_json(args):
    """Check if --json flag is set."""
    return getattr(args, "json", False)


def _tf(agent, field, default=""):
    """Get a task sub-field from agent record (supports both old flat and new nested format)."""
    t = agent.get("task")
    if isinstance(t, dict):
        return t.get(field, default)
    return agent.get(field, default)


_SENTINEL = object()


def _sf(agent, field, default=""):
    """Get a session-related field, handling legacy field names."""
    # Unified field names first, then legacy fallbacks
    _LEGACY = {"tmux_session": "session", "context_path": "path", "pid": "monitor_pid"}
    v = agent.get(field, _SENTINEL)
    if v is not _SENTINEL:
        return v
    legacy = _LEGACY.get(field)
    if legacy:
        return agent.get(legacy, default)
    return default


# ---------------------------------------------------------------------------
# Activity timestamps (F-07, P0 dynamic-only variant).
#
# Goal: surface a useful "last activity" timestamp for `camc list` /
# `camc --json list` without writing anything to agents.json.
#
# Strategy:
#   - For a LIVE local tmux session, query `tmux display-message -p
#     -F '#{session_activity}'` for the session's last-activity epoch.
#     tmux's session-activity tracks input AND output, so the value is
#     genuinely "last time something happened in this pane".
#   - For a dead session, missing tmux, or any query failure: fall back
#     to max(completed_at, started_at) — what we'd show anyway.
#   - Nothing is persisted. agents.json is not written. No monitor
#     writes, no send/key writes, no msg-inject writes.
#
# Cost: one tmux RPC per agent at list time. For a typical `camc list`
# (<50 agents on a host) this is well under 100ms total and runs only
# when the user explicitly asks. We do not cache; the staleness of
# `camc --json list` would dwarf any savings.
# ---------------------------------------------------------------------------

_TMUX_ACTIVITY_FMT = "#{session_activity}"


def _max_ts(*values):
    """Max ISO-8601 string, ignoring None/empty. ISO 8601 sorts lexicographically."""
    best = ""
    for v in values:
        if not v:
            continue
        s = str(v)
        if s > best:
            best = s
    return best or None


def _epoch_to_iso(epoch):
    """Convert tmux's epoch-seconds (string or int) to camc's ISO-8601
    UTC stamp. Returns None on any parse failure."""
    if epoch is None:
        return None
    try:
        n = int(str(epoch).strip())
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    try:
        from datetime import datetime, timezone
        return datetime.fromtimestamp(n, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _tmux_session_activity_iso(session):
    """Query tmux for the session's last-activity epoch and return an
    ISO-8601 UTC string. Returns None if the session is missing, the
    tmux binary fails, or the format expansion isn't a usable integer."""
    if not session:
        return None
    try:
        from camc_pkg.transport import _tmux_bin_for_session
        bin_path = _tmux_bin_for_session(session)
    except Exception:
        bin_path = None
    if not bin_path:
        # No live server bound — caller will use the static fallback.
        return None
    try:
        sock_path = _find_tmux_socket(session)
    except Exception:
        sock_path = None
    cmd = [bin_path]
    if sock_path:
        cmd += ["-S", sock_path]
    cmd += ["display-message", "-p", "-t", session, "-F", _TMUX_ACTIVITY_FMT]
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=2)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return None
    return _epoch_to_iso(out.decode("utf-8", "replace").strip())


def _compute_updated_at(rec):
    """Dynamic updated_at for `camc list`. Prefers live tmux session
    activity (covers both input AND output for the duration of the
    session) only on its owning host. Falls back to max(completed_at,
    started_at) for another host, a missing session or a failed query.
    Records without a hostname retain the legacy local behavior."""
    if not isinstance(rec, dict):
        return None
    # An LSF tool can list its owner's records over TCP, but its local
    # tmux sockets cannot supply activity for sessions on that owner.
    if _is_same_host(rec.get("hostname"), _sock.gethostname()):
        session = _sf(rec, "tmux_session")
        live_ts = _tmux_session_activity_iso(session)
        if live_ts:
            return live_ts
    return _max_ts(rec.get("completed_at"), rec.get("started_at"))


def _sort_agents_by_updated_at(agents, recency_fn=None):
    """Sort `agents` for `camc list`: tag-group ascending, then
    updated_at DESCENDING within each group, stably.

    Implementation: two-pass stable sort. Pass 1 sorts by recency
    descending (reverse=True), Pass 2 sorts by tag-group ascending
    — Python's sorted() is stable so the recency order is preserved
    inside each (tag-present, first-tag) bucket. This avoids the
    older chr(127)+s[::-1] trick, which does NOT actually produce
    descending order for ISO 8601 strings (reversed-string lex sort
    of '09:00' vs '07:00' depends on the digit positions and is
    unpredictable).

    `recency_fn(a)` returns the dynamic updated_at string for agent
    `a` ("" for no recency). Defaults to `_compute_updated_at(a) or
    ""` — pass an explicit closure to share a precomputed cache so
    the tmux RPC fires once per agent for the whole pipeline (sort
    + JSON emit + table render)."""
    if recency_fn is None:
        recency_fn = lambda a: _compute_updated_at(a) or ""
    # Pass 1: recency descending. Empty recency sorts AFTER non-empty
    # because reverse=True orders larger strings first; the empty
    # string is the smallest possible value, so it lands at the tail.
    by_recency = sorted(agents, key=recency_fn, reverse=True)
    # Pass 2: tag-group ascending. Ties preserve pass-1 order.
    def _group_key(a):
        tags = _tf(a, "tags")
        tags = tags if isinstance(tags, list) else []
        first_tag = tags[0].lower() if tags else ""
        return (0 if tags else 1, first_tag)
    return sorted(by_recency, key=_group_key)


def _agent_to_cam_json(a, _updated_at_override=None):
    """Convert agent dict to cam-compatible JSON format.

    With the unified schema, new-format records are already cam-compatible.
    This function handles both legacy (flat fields) and new (nested task) formats.

    `_updated_at_override` is the F-07 escape hatch: cmd_list precomputes
    the dynamic updated_at once per agent and passes it in here so the
    JSON emit path does NOT issue a second tmux RPC. Callers outside
    the list pipeline (cmd_status, etc.) pass nothing and fall back to
    a fresh _compute_updated_at(a) at JSON-emit time.
    """
    # Handle nested task (new format) vs flat fields (legacy)
    task = a.get("task")
    if isinstance(task, dict):
        task_out = dict(task)
    else:
        task_out = {
            "name": a.get("name") or "",
            "tool": a.get("tool", ""),
            "prompt": a.get("prompt", ""),
            "auto_confirm": True,
            "auto_exit": a.get("auto_exit", False),
        }
    # Ensure tags is always present (backward compat)
    if "tags" not in task_out:
        task_out["tags"] = []

    # Session name: unified = tmux_session, legacy = session
    session = a.get("tmux_session") or a.get("session", "")
    sock = a.get("tmux_socket") or (_find_tmux_socket(session) if session else None)

    # Transport: unified has transport_type, legacy derives from context
    transport = a.get("transport_type")
    if not transport:
        context = a.get("context") or {}
        ctx_host = context.get("host") if isinstance(context, dict) else None
        transport = "ssh" if ctx_host and ctx_host not in ("localhost", "127.0.0.1") else "local"

    # Context name: unified has context_name, legacy derives from context dict
    ctx_name = a.get("context_name")
    if not ctx_name:
        context = a.get("context") or {}
        ctx_name = context.get("name", "") if isinstance(context, dict) else ""

    return {
        "id": a.get("id", ""),
        "session_id": a.get("session_id", ""),
        "task": task_out,
        "context_id": a.get("context_id", ""),
        "context_name": ctx_name,
        "context_path": a.get("context_path") or a.get("path", ""),
        "transport_type": transport,
        "status": a.get("status", ""),
        "phase": a.get("phase"),
        "state": a.get("state", ""),
        "tmux_session": session,
        "tmux_socket": sock or "",
        "pid": a.get("pid") if a.get("pid") is not None else a.get("monitor_pid"),
        "hostname": a.get("hostname", ""),
        "started_at": a.get("started_at"),
        "completed_at": a.get("completed_at"),
        # F-07 P0: updated_at is computed dynamically — NOT persisted.
        # For live tmux sessions this is the tmux session-activity
        # epoch; for dead sessions it falls back to max(completed_at,
        # started_at). cmd_list passes a precomputed value via
        # _updated_at_override to avoid a duplicate tmux RPC.
        "updated_at": _updated_at_override if _updated_at_override is not None
                      else _compute_updated_at(a),
        "exit_reason": a.get("exit_reason"),
        "retry_count": a.get("retry_count", 0),
        "cost_estimate": a.get("cost_estimate"),
        "files_changed": a.get("files_changed", []),
    }


_TOOL_HINTS = {
    "claude": "npm install -g @anthropic-ai/claude-code",
    "codex": "npm install -g @openai/codex",
}


def _preflight(tool, tool_binary, workdir, env_setup=None, runtime=None,
               adapter_readiness=None, use_env_tool=False, tool_dir=None,
               tool_launcher=None):
    """Tool readiness (via runtime_env) + local writable-dir checks.

    Returns ``(issues, resolved)`` — a list of (level, message) tuples
    AND a dict {"tmux": "/abs/path", "tool": "/abs/path"} populated by
    the readiness check. cmd_run threads `resolved["tmux"]` and the
    runtime's env into `create_tmux_session()` so detection and launch
    share one effective environment.

    `runtime`: a pre-built `RuntimeEnv` (preferred — keeps the SAME
    effective env between this preflight and the subsequent tmux
    launch). When None, we build one on the fly so legacy callers
    keep working without code changes.
    `adapter_readiness`: the adapter's TOML-sourced readiness dict
    (``AdapterConfig.readiness``). When provided, the readiness check
    prefers it over the hardcoded ``_TOOL_SPECS`` fallback so each
    tool's auth/version policy lives in its own TOML.
    """
    from camc_pkg.runtime_env import build_runtime_env, check_tool_readiness

    if runtime is None:
        runtime = build_runtime_env(env_setup=env_setup)
    readiness_kwargs = {
        "readiness": adapter_readiness,
        "use_env_tool": use_env_tool,
    }
    if tool_dir:
        readiness_kwargs["tool_dir"] = tool_dir
    if tool_launcher:
        launcher_name = tool_launcher[0]
        readiness = check_tool_readiness(
            runtime, launcher_name, launcher_name, readiness={})
        launcher_resolution = readiness["resolved"].get("tool_resolution") or {}
        launcher_bin = launcher_resolution.get("bin")
        if (not launcher_bin or
                launcher_resolution.get("source") == "unresolved"):
            readiness["issues"].append((
                "error", "launcher executable %r not found in effective PATH"
                % launcher_name))
        readiness["resolved"]["launcher"] = launcher_bin or ""
        readiness["resolved"]["launcher_resolution"] = launcher_resolution
        readiness["resolved"]["tool"] = tool_binary or tool
        readiness["resolved"]["tool_resolution"] = {
            "tool": tool,
            "bin": tool_binary or tool,
            "source": "target-environment",
            "warnings": [],
        }
    else:
        readiness = check_tool_readiness(runtime, tool, tool_binary,
                                         **readiness_kwargs)
    issues = list(readiness["issues"])

    # workdir accessible
    try:
        os.makedirs(workdir, exist_ok=True)
        if not os.access(workdir, os.R_OK):
            issues.append(("error", "Working directory not readable: %s" % workdir))
    except OSError as e:
        issues.append(("error", "Cannot create working directory %s: %s" % (workdir, e)))

    # writable dirs (sockets, logs, agents.json append)
    for label, path in (("socket dir", SOCKETS_DIR), ("log dir", LOGS_DIR)):
        try:
            os.makedirs(path, exist_ok=True)
            probe = os.path.join(path, ".preflight-test")
            open(probe, "w").close()
            os.remove(probe)
        except OSError as e:
            issues.append(("warn", "%s not writable (%s): %s" % (label, path, e)))
    try:
        os.makedirs(CAM_DIR, exist_ok=True)
        open(os.path.join(CAM_DIR, "agents.json"), "a").close()
    except OSError as e:
        issues.append(("warn", "agents.json not writable: %s" % e))

    return issues, readiness.get("resolved", {})


def _stop_api_proxy(proc):
    if not proc:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _start_api_proxy(api_plan, owner_id, port=0):
    """Start one loopback API proxy and return its process and port."""
    command = ([ _CAMC_SCRIPT, "_api_proxy"]
               if _CAMC_SCRIPT and os.access(_CAMC_SCRIPT, os.X_OK)
               else [sys.executable, "-m", "camc_pkg", "_api_proxy"])
    command += [
        "--port", str(int(port or 0)),
        "--upstream-url", api_plan.get("upstream_base_url") or "",
        "--upstream-model", api_plan.get("model") or "",
        "--alias", api_plan.get("client_model") or "",
        "--owner", owner_id,
        "--tool", api_plan.get("tool") or "",
        "--api-name", api_plan.get("name") or "",
        "--provider", api_plan.get("provider") or "",
        "--available-endpoints", json.dumps(
            api_plan.get("available_endpoints") or [], separators=(",", ":")),
        "--model-routes", json.dumps(api_plan.get("model_routes") or {}, separators=(",", ":")),
        "--reasoning-map", json.dumps(
            api_plan.get("reasoning_mapping") or {}, separators=(",", ":")),
    ]
    proc = subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, universal_newlines=True, bufsize=1,
        close_fds=True, start_new_session=True)
    line = ""
    if proc.stdout:
        try:
            readable, _writable, _errors = select.select(
                # A busy 2-CPU VNC host can need 12s just to load the proxy.
                # This is a readiness ceiling; a ready child returns at once.
                [proc.stdout], [], [], 60.0)
        except (AttributeError, OSError, TypeError, ValueError):
            # Test doubles and unusual file objects may not expose a selectable
            # descriptor.  Real proxy subprocess pipes always take this path.
            readable = [proc.stdout]
        if not readable:
            close_stdout = getattr(proc.stdout, "close", None)
            if close_stdout:
                close_stdout()
            _stop_api_proxy(proc)
            raise RuntimeError("API proxy startup timed out")
        line = proc.stdout.readline()
    if proc.stdout:
        close_stdout = getattr(proc.stdout, "close", None)
        if close_stdout:
            close_stdout()
    try:
        port = int((line or "").strip())
    except (TypeError, ValueError):
        _stop_api_proxy(proc)
        raise RuntimeError("API proxy failed to report a port")
    if port <= 0:
        _stop_api_proxy(proc)
        raise RuntimeError("API proxy returned an invalid port")
    api_plan["proxy_port"] = port
    api_plan["proxy_pid"] = proc.pid
    api_plan["proxy_base_url"] = "http://127.0.0.1:%d" % port
    return proc, port


def _codex_api_model_override(api_plan):
    """Keep an API run's selected model above project-local Codex config."""
    model = str((api_plan or {}).get("model") or "").strip()
    return ["-c", "model=%s" % json.dumps(model)] if model else []


def _stop_agent_api_proxy(agent, cleanup_home=True):
    from camc_pkg.api_proxy import stop_agent_api_proxy
    stop_agent_api_proxy(agent, cleanup_home=cleanup_home)


def _cleanup_agent_runtime_overlay(agent):
    """Remove only agent-owned overlay state after its tool has terminated."""
    runtime_record = (agent or {}).get("runtime") or {}
    storage = runtime_record.get("storage") or {}
    overlay = storage.get("overlay") if isinstance(storage, dict) else None
    # Compatibility with records created by the short-lived full-home WIP.
    if not isinstance(overlay, dict):
        overlay = runtime_record.get("home")
    if not isinstance(overlay, dict):
        return False
    try:
        from camc_pkg.runtime_env import remove_agent_runtime_home
        return remove_agent_runtime_home(
            overlay, owner_id=str((agent or {}).get("id") or ""))
    except Exception:
        return False


def _launch_request_path(agent_id):
    return os.path.join(PIDS_DIR, "%s.launch.json" % agent_id)


def _remove_launch_request(agent_id):
    try:
        os.unlink(_launch_request_path(agent_id))
    except OSError:
        pass


def _read_launch_request(agent_id):
    import stat
    fd = os.open(_launch_request_path(agent_id), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("Unsafe launch request permissions")
        return json.load(stream)


def _write_launch_request(agent_id, values):
    path = _launch_request_path(agent_id)
    temporary = path + "." + uuid4().hex
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(values, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _launch_worker_command(agent_id):
    command = ([sys.executable, _CAMC_SCRIPT]
               if _CAMC_SCRIPT and os.path.basename(_CAMC_SCRIPT) != "__main__.py" else
               [sys.executable, "-m", "camc_pkg"])
    return command + ["_launch_worker", agent_id]


def _launcher_command(agent_id):
    """Leave a repeatable public command in the pane's shell history."""
    return _launch_worker_command(agent_id)[:-2] + ["launcher", "--agent", agent_id]


def _launcher_request_waiting(agent):
    runtime = agent.get("runtime") or {}
    if (agent.get("status") != "alive" or agent.get("phase") != "initializing"
            or not runtime.get("preparing") or runtime.get("worker_pid")):
        return False
    try:
        values = _read_launch_request(agent["id"])
        return (values.get("_launch_id") == agent.get("launch_id")
                and values.get("tool_launcher") != "manual")
    except (OSError, ValueError):
        return False


def _launcher_in_pane_zero(agent):
    # A retained shell can inherit another tool's CAMC_* identity. Recovery
    # must identify the actual tmux pane, not the tool that created it.
    sender = _msg_sender_identity(tmux_only=True)
    if not sender or sender.get("sender_id") != agent["id"]:
        return False
    from camc_pkg.transport import _tmux_base
    rc, pane = _run(_tmux_base(agent["tmux_session"]) + [
        "display-message", "-p", "-t", os.environ.get("TMUX_PANE", ""),
        "#{window_index}.#{pane_index}"], timeout=5)
    return not rc and pane.strip() == "0.0"


def _manual_launcher_waiting(agent):
    if (agent.get("status") != "alive" or agent.get("phase") != "initializing"
            or (agent.get("runtime") or {}).get("manual_launcher") != "waiting"):
        return False
    try:
        values = _read_launch_request(agent["id"])
        return (values.get("tool_launcher") == "manual" and
                values.get("_launch_id") == agent.get("launch_id"))
    except (OSError, ValueError):
        return False


def _launcher_agent(args):
    reference = getattr(args, "agent", None)
    if not reference:
        sender = _msg_sender_identity(tmux_only=True)
        reference = sender.get("sender_id") if sender else None
    agent = AgentStore().get(reference) if reference else None
    if not agent:
        raise ValueError("Run inside an agent pane or supply --agent ID")
    if not agent.get("hostname") or not _is_same_host(agent["hostname"], _sock.gethostname()):
        raise ValueError("Run launcher commands on the agent's owning Node")
    return agent


def _launcher_retryable(agent):
    return (agent.get("status") == "dead" and agent.get("state") in ("failed", "stopped")
            and not os.path.lexists(_launch_request_path(agent["id"]))
            and not _launch_worker_alive((agent.get("runtime") or {}).get("worker_pid"), agent["id"]))


def _launcher_empty_shell(agent, inside):
    """Prove pane 0 has only its shell and, inside it, this launcher command."""
    from camc_pkg.transport import _tmux_base
    session = agent["tmux_session"]
    rc, output = _run(_tmux_base(session) + ["display-message", "-p", "-t",
                     session + ":0.0", "#{pane_pid} #{pane_dead}"], timeout=5)
    fields = output.split()
    if rc or len(fields) != 2 or not fields[0].isdigit() or fields[1] != "0":
        return False
    root = int(fields[0])
    if not any(_live_tool_identity(root, shell) for shell in
               ("sh", "bash", "tcsh", "csh", "zsh", "fish", "dash", "ksh")):
        return False
    chain = []
    pid = os.getpid() if inside else root
    try:
        while pid != root and len(chain) < 16:
            if os.stat("/proc/%d" % pid).st_uid != os.getuid():
                return False
            with open("/proc/%d/stat" % pid) as stream:
                parent = int(stream.read().rsplit(")", 1)[1].split()[1])
            chain.append((parent, pid))
            pid = parent
        if pid != root:
            return False
        checks = chain + [(os.getpid(), None)] if inside else [(root, None)]
        for parent, child in checks:
            with open("/proc/%d/task/%d/children" % (parent, parent)) as stream:
                children = stream.read().split()
            if children != ([str(child)] if child else []):
                return False
        return True
    except (OSError, ValueError, IndexError):
        return False


def _launcher_inspection(agent):
    custom = (agent.get("runtime") or {}).get("custom_launch") or {}
    env = dict(os.environ)
    _apply_tool_env(argparse.Namespace(env=env, path=env.get("PATH", "")),
                    custom.get("tool_env") or [])
    tool = _tf(agent, "requested_tool") or _tf(agent, "tool", "codex")
    return inspect_tool_launcher(tool, _sf(agent, "context_path"), env)


def cmd_launcher(args):
    """Start or restore the existing agent in pane 0 with its saved policy."""
    try:
        agent = _launcher_agent(args)
        if getattr(args, "launcher_action", None) == "inspect":
            tool = _tf(agent, "requested_tool") or _tf(agent, "tool", "codex")
            result = {"agent": agent["id"], "name": _tf(agent, "name"), "tool": tool,
                      "path": _sf(agent, "context_path"), "phase": agent.get("phase"),
                      "status": agent.get("status"), "state": agent.get("state"),
                      "manual_waiting": _manual_launcher_waiting(agent)}
            result["steps"] = _launcher_inspection(agent)
            if _want_json(args):
                print(json.dumps(result, indent=2))
            else:
                print("Agent: %s (%s)\nTool:  %s\nPath:  %s" %
                      (result["name"], result["agent"], tool, result["path"]))
                print("Status: %s/%s%s" % (result["status"], result["state"],
                      "/" + result["phase"] if result["phase"] else ""))
                for name, step in result["steps"].items():
                    detail = ("; ".join("job %s on %s" % (j["job_id"], j["host"])
                                        for j in step.get("jobs", [])) or
                              ", ".join(step.get("hosts", [])) or
                              (step.get("allocation") or {}).get("job_id") or
                              step.get("queue") or "")
                    print("%-8s %-12s %s" % (name, step["status"], detail))
                print("battach tool probe and SSH connection: not checked")
                print("qsub project: %s" % result["steps"]["qsub"]["project_status"])
                for skipped in result["steps"]["battach"].get("skipped_jobs", []):
                    print("battach skipped job %s: %s; requires Rocky Linux 8.9 / glibc 2.28" %
                          (skipped["job_id"], skipped["application"]))
                if result["manual_waiting"] or _launcher_retryable(agent):
                    print("\nRestore this tool in pane 0: camc launcher\n"
                          "Saved settings and launcher choice are reused.")
                else:
                    print("\nInspection only while the tool is active. "
                          "Stop the tool before restoring pane 0.")
            return
        if getattr(args, "launcher_action", None) is not None:
            raise ValueError("Use camc launcher to restore pane 0, or camc launcher inspect")
        inside = _launcher_in_pane_zero(agent)
        if not inside and not getattr(args, "agent", None):
            raise ValueError("Run launcher in pane 0; otherwise supply --agent ID")
        if not tmux_session_exists(agent["tmux_session"]):
            raise ValueError("Agent tmux is unavailable")
        if not inside:
            from camc_pkg.transport import _tmux_base
            rc, command = _run(_tmux_base(agent["tmux_session"]) + [
                "display-message", "-p", "-t", agent["tmux_session"] + ":0.0",
                "#{pane_current_command}"], timeout=5)
            if rc or os.path.basename(command.strip()) not in (
                    "sh", "bash", "csh", "tcsh", "zsh", "fish", "dash", "ksh"):
                raise ValueError("Pane 0 is busy; wait for its shell before restoring the tool")
        accepted, recovered, initial, selected = [], [], [], []
        def select_step(records):
            for current in records:
                if current["id"] != agent["id"]:
                    continue
                if current.get("launch_id") != agent.get("launch_id"):
                    raise ValueError("Agent launch changed; inspect it again before restoring")
                if inside and _launcher_request_waiting(current):
                    if not _launcher_empty_shell(current, inside):
                        raise ValueError("Pane 0 is not a verified empty shell; no tool started")
                    # First launch keeps the original launcher/options. The
                    # same history command becomes recovery after tool exit.
                    initial.append(True)
                    accepted.append(current.get("launch_id"))
                    break
                if _manual_launcher_waiting(current):
                    values = _read_launch_request(agent["id"])
                    saved = ((current.get("runtime") or {}).get("custom_launch") or {}).get("tool_launcher")
                    values["tool_launcher"] = saved if saved != "manual" else None
                elif _launcher_retryable(current):
                    if not _launcher_empty_shell(current, inside):
                        raise ValueError("Pane 0 is not a verified empty shell; no tool started")
                    values = vars(_restart_run_args(current, argparse.Namespace()))
                    values["_launch_id"] = uuid4().hex
                    recovered.append(dict(current))
                else:
                    raise ValueError("Agent has an active or unresolved launch; inspect it before restoring")
                if values["tool_launcher"] == "manual":
                    values["tool_launcher"] = None
                choice = str(values["tool_launcher"] if values["tool_launcher"] is not None
                             else default_tool_launcher()).strip()
                mode = choice if choice in ("auto", "none") else "custom"
                selected.append(mode)
                values.pop("_launcher_selection", None)
                _write_launch_request(agent["id"], values)
                if recovered:
                    runtime = dict(current.get("runtime") or {})
                    runtime.update(preparing=True, worker_pid=None,
                                   launcher_mode=mode)
                    current.update(status="alive", state="running", phase="initializing", pid=None,
                                   launch_id=values["_launch_id"], exit_reason=None, completed_at=None,
                                   runtime=runtime)
                current["runtime"]["launcher_mode"] = mode
                current["runtime"]["custom_launch"] = dict(
                    current["runtime"].get("custom_launch") or {},
                    tool_launcher=values["tool_launcher"])
                current["runtime"]["manual_launcher"] = "starting"
                current["started_at"] = _now_iso()
                accepted.append(current.get("launch_id"))
                break
            return records
        AgentStore()._modify(select_step)
        if not accepted:
            raise ValueError("Agent disappeared; no tool started")
        if recovered:
            _kill_monitor(recovered[0])
            _stop_agent_api_proxy(recovered[0], cleanup_home=False)
            print("[launcher] retained pane: starting a fresh tool session", flush=True)
        if not initial:
            print("[launcher] " + {"auto": "auto: self -> battach -> ssh -> qsub -> local",
                  "none": "local: reusing saved launch settings",
                  "custom": "custom: reusing saved launcher"}[selected[0]], flush=True)
        if inside:
            # Give heal the same verifiable argv identity as automatic startup.
            os.execv(sys.executable, _launch_worker_command(agent["id"]))
        # Use the existing shell so failed preparation and tool exit retain
        # pane 0, exactly like ordinary run/reboot startup injection.
        from camc_pkg.transport import _tmux_base, _tmux_paste_startup_command
        base = _tmux_base(agent["tmux_session"])
        command = " ".join(shlex.quote(v) for v in _launcher_command(agent["id"]))
        dispatched = _tmux_paste_startup_command(
            base[0], _find_tmux_socket(agent["tmux_session"]),
            agent["tmux_session"] + ":0.0", command)
        if dispatched:
            dispatched = tmux_send_key(agent["tmux_session"], "Enter")
        if not dispatched:
            def restore_selection(records):
                for current in records:
                    if (current["id"] == agent["id"] and current.get("status") == "alive"
                            and current.get("launch_id") == accepted[0]
                            and (current.get("runtime") or {}).get("manual_launcher") == "starting"):
                        values = _read_launch_request(agent["id"])
                        values.pop("_launcher_selection", None)
                        values["tool_launcher"] = "manual"
                        _write_launch_request(agent["id"], values)
                        current["runtime"]["manual_launcher"] = "waiting"
                return records
            AgentStore()._modify(restore_selection)
            raise ValueError("Could not dispatch launcher worker; inspect the pane before retrying")
        print("Restoring %s in pane 0; follow startup there." % agent["id"])
    except (OSError, ValueError) as exc:
        print_error(str(exc))
        raise SystemExit(2)


def cmd_run(args, agent_id=None):
    launcher = getattr(args, "tool_launcher", None)
    if launcher is None:
        launcher = default_tool_launcher()
    try:
        if not named_tool_launcher(launcher):
            parse_tool_launcher(launcher)
        parsed_tool_args = _parse_tool_args(getattr(args, "tool_args", None))
    except ValueError as exc:
        print_error(str(exc))
        raise SystemExit(1)
    # Create the terminal first. All existing preparation policies run
    # unchanged in its foreground worker, including local launches.
    from camc_pkg.transport import TMUX_BIN, ensure_camc_tmux_config
    workdir = os.path.abspath(args.path)
    os.makedirs(workdir, exist_ok=True)
    os.makedirs(PIDS_DIR, exist_ok=True)
    agent_id = agent_id or _gen_agent_id()
    session = "cam-%s" % agent_id
    values = vars(args).copy()
    # None means an environment-dependent default, not a cached auto/none.
    values["tool_launcher"] = getattr(args, "tool_launcher", None)
    values["path"] = workdir
    if values.get("system_file"):
        # The worker starts in workdir; relative inputs belong to the caller.
        values["system_file"] = os.path.abspath(os.path.expanduser(values["system_file"]))
    values["_launch_id"] = uuid4().hex
    request = _launch_request_path(agent_id)
    fd = os.open(request, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(values, stream)
    store = AgentStore()
    record = {
        "id": agent_id, "launch_id": values["_launch_id"], "task": {
            "name": getattr(args, "name", None) or os.path.basename(workdir),
            "tool": getattr(args, "tool", None) or "codex",
            "prompt": getattr(args, "prompt", "") or "", "auto_confirm": False,
        },
        "context_path": workdir, "hostname": _sock.gethostname(),
        "status": "alive", "state": "running", "phase": "initializing",
        "tmux_session": session, "tmux_bin": TMUX_BIN,
        "tmux_socket": "%s/%s.sock" % (SOCKETS_DIR, session),
        "started_at": _now_iso(), "pid": None,
        "runtime": {"preparing": True},
    }
    # Retain restart settings even if preparation fails before publication.
    # Persist user launch settings so reboot can reproduce this launch.
    record["runtime"].update(
        launcher_mode=(str(launcher).strip() if str(launcher).strip() in ("auto", "manual", "q16g", "q128g") else
                       "custom" if parse_tool_launcher(launcher) else "none"),
        custom_launch={
            "tool_dir": getattr(args, "tool_dir", None) or "",
            "tool_env_keys": [entry.split("=", 1)[0]
                              for entry in getattr(args, "tool_env", None) or []],
            "tool_args": parsed_tool_args,
            "tool_args_explicit": bool(getattr(args, "tool_args", None)),
            "tool_env": list(getattr(args, "tool_env", None) or []),
            "tool_launcher": values["tool_launcher"],
            "autorun": getattr(args, "autorun", None),
            "proxy": bool(getattr(args, "proxy", False)),
            "use_env_tool": bool(getattr(args, "use_env_tool", False)),
        },
        storage={"isolate_tool_home": getattr(args, "isolate_tool_home", None)},
    )
    for field, option in (("tags", "tag"), ("system_prompt", "system_prompt"),
                          ("auto_exit", "auto_exit"), ("auto_exit_enable", "auto_exit_enable")):
        record["task"][field] = getattr(args, option, None)
    if getattr(args, "api", None):
        record["api"] = {"name": args.api,
                         "mode": "proxy" if getattr(args, "proxy", False) else "direct"}
    command = _launcher_command(agent_id)
    if str(launcher).strip() == "manual":
        record["runtime"]["manual_launcher"] = "waiting"
        command = _launch_worker_command(agent_id)[:-2] + ["launcher", "inspect", "--agent", agent_id]
    try:
        store.save(record)
        if not create_tmux_session(
                session, command, workdir, inherit_env=True,
                env=os.environ.copy(), tmux_bin=TMUX_BIN,
                tmux_config=ensure_camc_tmux_config()):
            raise RuntimeError("Failed to create tmux session")
    except Exception:
        _remove_launch_request(agent_id)
        store.update(agent_id, expected_launch_id=record.get("launch_id"),
                     status="dead", state="failed", runtime=dict(record["runtime"], preparing=False),
                     exit_reason="Failed to create tmux session", completed_at=_now_iso())
        print_error("Failed to create tmux session for '%s'" % session)
        raise SystemExit(1)
    print("  ID: %s  Tool: %s  Session: %s" % (
        agent_id, record["task"]["tool"], session))
    print("  Name: %s" % record["task"]["name"])
    print("  Path: %s" % workdir)
    print("  Waiting in pane 0; run camc launcher to start the tool."
          if str(launcher).strip() == "manual" else
          "  Preparing in tmux; attach to follow launcher progress.")
    print("  Attach: camc attach %s" % agent_id)


def _launch_worker_alive(pid, agent_id):
    """Verify the process identity, avoiding recycled PIDs during heal."""
    try:
        with open("/proc/%d/cmdline" % int(pid), "rb") as stream:
            args = stream.read().split(b"\0")
        return b"_launch_worker" in args and agent_id.encode("ascii") in args
    except (OSError, ValueError, TypeError):
        return False


def _run_foreground_tool(agent_id, launch):
    # Keep Ctrl-C tool-owned while supervising startup in this same pane.
    previous_sigint = signal.signal(signal.SIGINT, lambda _signum, _frame: None)
    proc = None
    store = AgentStore()
    initial = store.get(agent_id) or {}
    launch_id = initial.get("launch_id")
    waiting = bool(((initial.get("runtime") or {}).get("launcher") or {}).get(
        "launch_status_file"))

    def start_custom_tool():
        store.update(agent_id, expected_launch_id=launch_id,
                     state="running", phase="started")
        if launch.get("prompt"):
            time.sleep(launch["startup_wait"])
            tmux_send_input("cam-%s" % agent_id, launch["prompt"], send_enter=True)

    try:
        proc = subprocess.Popen(launch["command"], cwd=launch["workdir"], env=launch["env"])
        if not launch.get("known_tool", False) and not waiting:
            start_custom_tool()
        deadline = time.monotonic() + launch.get("startup_timeout", 600.0)
        while proc.poll() is None:
            record = store.get(agent_id) or {}
            if record.get("launch_id") != launch_id or record.get("status") != "alive":
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                return 1
            if waiting:
                if launcher_start_pending(record):
                    # The detached pane owns qsub for as long as it queues.
                    # Queue time consumes neither startup deadline.
                    time.sleep(2.0)
                    continue
                waiting = False
                deadline = time.monotonic() + launch.get("startup_timeout", 600.0)
                if not launch.get("known_tool", False):
                    start_custom_tool()
                    continue
            if record.get("phase") == "started":
                return proc.wait()  # Startup is supervised; no registry polling while working.
            if record.get("phase") == "initializing" and time.monotonic() >= deadline:
                store.update(agent_id, expected_launch_id=launch_id,
                             status="dead", state="failed", completed_at=_now_iso(),
                             exit_reason="Launcher/tool did not become ready within %.0fs" % launch.get("startup_timeout", 600.0))
                continue
            time.sleep(.2)
        code = proc.wait()
        record = store.get(agent_id) or {}
        if (record.get("phase") == "initializing" and waiting
                and not launch.get("known_tool", False)
                and not launcher_start_pending(record)):
            # A short custom program can exec and finish between queue polls.
            # Its receipt proves launch; never paste into the shell after exit.
            store.update(agent_id, expected_launch_id=launch_id,
                         state="running", phase="started")
            return code
        if record.get("phase") == "initializing":
            store.update(agent_id, expected_launch_id=launch_id,
                         status="dead", state="failed", completed_at=_now_iso(),
                         exit_reason="Tool exited before startup readiness (code %s)" % code)
            return code or 1
        return code
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        signal.signal(signal.SIGINT, previous_sigint)


def _run_launch_worker(agent_id):
    """Prepare and run in the existing pane; never create another tmux."""
    if not re.match(r"^[0-9a-f]{8}$", agent_id):
        raise ValueError("Invalid launch request ID")
    store = AgentStore()
    launch = {}
    values = {}
    owns_request = False
    code = 1
    launch_id = (store.get(agent_id) or {}).get("launch_id")
    try:
        try:
            values = _read_launch_request(agent_id)
        except FileNotFoundError:
            # Older releases put this internal command in shell history.
            # An explicit rerun from its retained pane 0 uses public recovery;
            # calls elsewhere remain unable to resurrect a consumed request.
            current = store.get(agent_id)
            if current and _launcher_in_pane_zero(current):
                cmd_launcher(argparse.Namespace(agent=agent_id, launcher_action=None))
                code = 0
                return 0  # Successful in-pane recovery execs the new worker.
            print_error("No pending launch request. In the retained shell use: "
                        "camc launcher")
            return 1
        launch_id = values.get("_launch_id")
        claimed = []
        def claim_request(records):
            for record in records:
                if record["id"] != agent_id:
                    continue
                if (record.get("status") != "alive" or record.get("launch_id") != launch_id or
                        _read_launch_request(agent_id).get("_launch_id") != launch_id):
                    break
                if values.get("tool_launcher") == "manual" and (
                        not values.get("_launcher_selection") or
                        (record.get("runtime") or {}).get("manual_launcher") != "starting"):
                    break
                os.unlink(_launch_request_path(agent_id))
                record["runtime"] = dict(record.get("runtime") or {}, worker_pid=os.getpid())
                claimed.append(True)
                break
            return records
        store._modify(claim_request)
        if not claimed:
            return 1
        owns_request = True
        print("[launch] shell ready; preparing environment and tool", flush=True)
        _cmd_run_prepared(argparse.Namespace(**values), agent_id, launch)
        record = store.get(agent_id)
        if (not record or record.get("status") != "alive"
                or record.get("launch_id") != launch_id):
            return 1
        print("[launch] starting tool", flush=True)
        code = _run_foreground_tool(agent_id, launch)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    except KeyboardInterrupt:
        code = 130
    except ValueError:
        # An invalid *pending* request is a startup failure. A duplicate
        # worker with no request must never stop an already-running tool.
        current = store.get(agent_id) or {}
        try:
            info = os.lstat(_launch_request_path(agent_id))
            if (current.get("phase") == "initializing" and
                    (current.get("runtime") or {}).get("preparing") and
                    info.st_uid == os.getuid()):
                owns_request = True
        except OSError:
            pass
        print_error("Unsafe or invalid launch request; tmux shell retained")
    except Exception:
        # Arguments and environment may contain secrets. Keep failure
        # diagnostics structural; specific preflight errors print above.
        print_error("Launch preparation failed; tmux shell retained")
    finally:
        record = store.get(agent_id)
        owns_record = owns_request and record and record.get("launch_id") == launch_id
        retry = []
        if (owns_record and values.get("_launcher_selection") and code and
                not launch.get("command") and record.get("status") == "alive"):
            def restore_manual(records):
                for current in records:
                    if (current["id"] == agent_id and current.get("launch_id") == launch_id
                            and current.get("status") == "alive"):
                        pending = dict(values)
                        pending.pop("_launcher_selection", None)
                        _write_launch_request(agent_id, pending)
                        current["runtime"] = dict(current.get("runtime") or {},
                            manual_launcher="waiting", preparing=True, worker_pid=None)
                        retry.append(True)
                        break
                return records
            store._modify(restore_manual)
        if owns_record and not retry:
            _remove_launch_request(agent_id)
        if owns_record:
            _kill_monitor(record)
            _stop_agent_api_proxy(record, cleanup_home=False)
        if owns_record and not retry and record.get("status") == "alive":
            runtime = dict(record.get("runtime") or {})
            runtime["preparing"] = False
            store.update(agent_id, expected_launch_id=launch_id,
                         status="dead", state="stopped" if code == 0 else "failed",
                         runtime=runtime,
                         completed_at=_now_iso(),
                         exit_reason="Launch/tool exited with code %s" % code)
        if retry:
            print("[launcher] preparation failed; retry with camc launcher",
                  flush=True)
        elif code:
            print("[launch] exited with code %s; tmux shell retained. Restart with "
                  "camc launcher" % code,
                  flush=True)
        else:
            print("[launch] tool exited; tmux shell retained. Restart with "
                  "camc launcher",
                  flush=True)
        if launch.get("api_proxy"):
            _stop_api_proxy(launch["api_proxy"])
        if launch.get("target_api"):
            from camc_pkg.api_resolver import remove_target_api_config
            remove_target_api_config(launch["target_api"], agent_id)
        if launch.get("private_api_script_dir"):
            shutil.rmtree(launch["private_api_script_dir"], ignore_errors=True)
    return code


def _cmd_run_prepared(args, agent_id, launch):
    tool = getattr(args, "tool", None) or "codex"
    known_tool = tool in ("claude", "codex", "cursor", "pi", "devin")
    prompt = getattr(args, "prompt", "") or ""
    workdir = os.path.abspath(args.path)
    requested_tool_launcher = getattr(args, "tool_launcher", None)
    requested_tool_dir = getattr(args, "tool_dir", None)
    api_plan = None
    api_name = None
    api_source = "login"
    try:
        requested_tool_args = _parse_tool_args(getattr(args, "tool_args", None))
        tool_options = {
            "tool_launcher": requested_tool_launcher,
            "tool_dir": requested_tool_dir,
            "tool_args": requested_tool_args,
            "tool_args_explicit": bool(getattr(args, "tool_args", None)),
            "tool_env": list(getattr(args, "tool_env", None) or []),
        }
        if getattr(args, "api", None) or not getattr(args, "no_default_api", False):
            from camc_pkg.api_store import resolve_run_api_name
            api_name, api_source = resolve_run_api_name(
                tool, cli_api=getattr(args, "api", None),
                no_default_api=bool(getattr(args, "no_default_api", False)))
        if getattr(args, "proxy", False) and not api_name:
            raise ValueError("--proxy requires an API profile (--api or a configured default)")
        if api_name:
            from camc_pkg.api_resolver import resolve_run_plan
            from camc_pkg.api_tool_adapter import merge_api_tool_options
            api_plan = resolve_run_plan(tool, api_name, proxy=bool(getattr(args, "proxy", False)))
            tool_options = merge_api_tool_options(
                api_plan.get("tool_overrides") or {}, tool_options)
    except ValueError as exc:
        print_error(str(exc))
        sys.exit(1)
    raw_tool_launcher = tool_options["tool_launcher"]
    manual_selection = getattr(args, "_launcher_selection", None)
    if manual_selection:
        raw_tool_launcher = "none" if manual_selection["method"] == "local" else "auto"
    if raw_tool_launcher is None:
        raw_tool_launcher = default_tool_launcher()
    launcher_preset = named_tool_launcher(raw_tool_launcher)
    launcher_metadata = {}
    battach_target_binary = ""
    try:
        tool_launcher = ([] if launcher_preset else
                         parse_tool_launcher(raw_tool_launcher))
    except ValueError as e:
        print_error(str(e))
        sys.exit(1)
    raw_tool_dir = tool_options["tool_dir"]
    tool_dir = None
    if raw_tool_dir:
        if not os.path.isabs(raw_tool_dir):
            print_error("--tool-dir must be an absolute directory: %s" % raw_tool_dir)
            sys.exit(1)
        tool_dir = os.path.abspath(os.path.expanduser(raw_tool_dir))
        if not os.path.isdir(tool_dir):
            print_error("--tool-dir is not a directory: %s" % tool_dir)
            sys.exit(1)
    tool_args = tool_options["tool_args"]
    os.makedirs(workdir, exist_ok=True)
    config = _load_config(tool)
    isolate_tool_home = getattr(args, "isolate_tool_home", None)
    effective_isolation = (
        bool(getattr(config, "isolate_tool_home", False))
        if isolate_tool_home is None else bool(isolate_tool_home))
    if effective_isolation and not getattr(config, "runtime", None):
        print_error(
            "tool-home isolation is not supported by the '%s' adapter" % tool)
        sys.exit(2)
    # Load context for agent metadata only. context.env_setup must not
    # implicitly change every standalone camc run. If runtime setup is
    # needed, it must be explicit (future --env-profile / --env-setup).
    context = _load_default_context()
    env_setup = None

    # F-08: build the effective runtime env ONCE, share it across
    # preflight + tmux launch so PATH-related checks can't pass at
    # preflight and then fail in tmux (or vice versa).
    from camc_pkg.runtime_env import build_runtime_env, managed_thread_pool_environment
    runtime = build_runtime_env(env_setup=env_setup)
    print("[launch] environment ready; running preflight", flush=True)
    runtime.env.pop('CAMC_SERVER_CONNECTION', None)
    current_allocation = None
    require_rocky89 = bool(launcher_preset and launcher_requires_rocky89(runtime.env))
    api_proxy_proc = None
    if (launcher_preset and launcher_preset[0] == "auto" and
            (not manual_selection or manual_selection["method"] == "self")):
        _launcher_progress("self: checking current autorun allocation")
        # The login-shell environment normally preserves LSF variables, but
        # use the original process environment as a fallback for LSB_JOBID.
        allocation_env = dict(os.environ)
        allocation_env.update(runtime.env)
        current_allocation = detect_current_autorun_allocation(
            allocation_env)
        if (current_allocation and require_rocky89 and not manual_selection and
                not auto_allocation_has_resources(current_allocation)):
            _launcher_progress("self: current job below 16 cores / 128GB; trying larger allocation")
            current_allocation = None
        if current_allocation and not manual_selection and not auto_allocation_has_capacity(current_allocation):
            _launcher_progress("self: current job full (16/16); trying another allocation")
            current_allocation = None
        if (current_allocation and require_rocky89 and
                not verify_launcher_environment(allocation_env, current_allocation)):
            _launcher_progress("self: requires Rocky Linux 8.9 / glibc 2.28; current environment rejected")
            current_allocation = None
        if current_allocation:
            _launcher_progress("self: selected job %s on %s" % (
                current_allocation.get("job_id"), current_allocation.get("host")))
            launcher_preset = None
            tool_launcher = []
        else:
            if manual_selection:
                print_error("self requires a verified current autorun allocation; no fallback attempted")
                sys.exit(2)
            _launcher_progress("self: not in a verified autorun allocation; trying battach")
    if api_name:
        from camc_pkg.api_resolver import apply_resolved_token
        from camc_pkg.api_token import resolve_token
        token, token_src = resolve_token(
            api_plan.get("auth_key"),
            api_plan.get("env_names") or [],
            cli_token=getattr(args, "api_token", None),
            token_file=api_plan.get("token_file"),
            token_key=api_plan.get("token_key"),
        )
        if not token:
            env_names = api_plan.get("env_names") or ["INFERENCE_HUB_TOKEN"]
            print_error(
                "No API token for provider %s (set %s in ~/.cam/token.env)"
                % (api_plan.get("provider"), " or ".join(env_names[:3]))
            )
            sys.exit(1)
        if api_plan.get("env", {}).get("_API_USE_RESOLVED_TOKEN") == "1":
            api_plan["env"] = apply_resolved_token(
                tool, api_plan.get("env") or {}, token)
        if tool == "claude":
            runtime.env.pop("ANTHROPIC_API_KEY", None)
        for key, val in (api_plan.get("env") or {}).items():
            if val == "":
                runtime.env.pop(key, None)
            else:
                runtime.env[key] = val
        src_bits = []
        if api_source == "default":
            src_bits.append("default")
        if token:
            src_bits.append("token: %s" % token_src)
        print_info("API %s via %s (%s)" % (
            api_plan.get("name"),
            api_plan.get("mode"),
            ", ".join(src_bits) if src_bits else "none"))
    try:
        tool_env_keys = _apply_tool_env(runtime, tool_options["tool_env"])
    except ValueError as e:
        print_error(str(e))
        sys.exit(1)
    thread_environment = managed_thread_pool_environment(tool, runtime.env)
    runtime.env.update(thread_environment)
    adapter_readiness = getattr(config, "readiness", None)
    use_env_tool = bool(getattr(args, "use_env_tool", False))
    tool_binary = config.command[0] if config.command else None
    target_tool_binary = launcher_target_binary(config.command)
    target_tool_path_hint = ""
    target_tool_version_args = None
    if launcher_preset or tool_launcher:
        target_tool_path_hint = resolve_local_target_tool_path(
            tool, target_tool_binary, runtime.env, tool_dir=tool_dir,
            configured_binary=(adapter_readiness or {}).get("binary"),
            use_env_tool=use_env_tool)
        if isinstance(adapter_readiness, dict):
            target_tool_version_args = adapter_readiness.get("version_args")
    if launcher_preset:
        try:
            selection_kwargs = {"selection": manual_selection} if manual_selection else {}
            tool_launcher, launcher_metadata, launcher_notices = (
                resolve_named_tool_launcher(
                    launcher_preset, tool, workdir, runtime.env,
                    target_tool=target_tool_binary,
                    target_tool_path=target_tool_path_hint,
                    target_tool_version_args=target_tool_version_args,
                    progress=_launcher_progress, **selection_kwargs))
            if manual_selection:
                launcher_metadata.update(preset="manual", fallback=False)
        except ValueError as exc:
            print_error(str(exc))
            sys.exit(2)
        if not tool_launcher:
            if (not manual_selection and
                    launcher_metadata.get("transport") == "local"):
                launcher_preset = None
            else:
                print_error("launcher did not prepare a target")
                sys.exit(2)
        if launcher_metadata.get("transport") in ("battach", "ssh"):
            battach_target_binary = str(
                launcher_metadata.pop("_target_tool_path", "") or "")
            if (launcher_metadata.get("transport") == "battach" and
                    not os.path.isabs(battach_target_binary)):
                print_error(
                    "battach probe did not return an absolute target tool path")
                sys.exit(2)
    launcher_command_index = None
    if tool_launcher:
        launcher_command_index = (
            tool_launcher.index("{command}")
            if "{command}" in tool_launcher else len(tool_launcher))
    # F-08 (adapter-owned): prefer the adapter's [readiness] block
    # over runtime_env's hardcoded _TOOL_SPECS fallback. None when
    # the adapter doesn't declare [readiness] — fallback kicks in.
    preflight_kwargs = {
        "env_setup": env_setup,
        "runtime": runtime,
        "adapter_readiness": adapter_readiness,
        "use_env_tool": use_env_tool,
    }
    if tool_dir:
        preflight_kwargs["tool_dir"] = tool_dir
    if tool_launcher:
        preflight_kwargs["tool_launcher"] = tool_launcher
    preflight_tool_binary = (target_tool_binary
                             if tool_launcher else tool_binary)
    issues, resolved = _preflight(tool, preflight_tool_binary, workdir,
                                  **preflight_kwargs)
    has_error = False
    for level, msg in issues:
        if level == "error":
            print_error(msg)
            has_error = True
        else:
            print_warning(msg)
    if has_error:
        sys.exit(1)

    session = "cam-%s" % agent_id
    runtime_storage_info = None
    session_storage_info = None
    custom_launch_enabled = bool(
        tool_dir or tool_env_keys or tool_args or tool_launcher)
    # A previous remote tool can report its exit after reboot. Keep both its
    # exit receipt and launcher-start marker separate from this generation.
    launch_id = getattr(args, "_launch_id", None)
    status_id = "%s.%s" % (agent_id, launch_id) if launch_id else agent_id
    exit_status_path = (os.path.join(PIDS_DIR, "%s.tool-exit" % status_id)
                        if custom_launch_enabled else "")

    # Per-agent system prompt: write to CLAUDE.md / AGENTS.md before
    # launch. The tool auto-loads it via its normal mechanism. See
    # docs/system-prompt-feature.md.
    sp_text = ""
    sp_file_path = ""
    sp_source = ""
    sp_arg = getattr(args, "system_prompt", None)
    sp_file_arg = getattr(args, "system_file", None)
    if sp_arg or sp_file_arg:
        try:
            sp_text = load_prompt_text(sp_arg, sp_file_arg)
        except (IOError, OSError) as e:
            print_error("--system-file: %s" % e)
            sys.exit(1)
        if sp_text:
            sp_file_path = target_file(tool, workdir)
            if not sp_file_path:
                print_warning("No system-prompt file mapping for tool '%s'; skipping injection" % tool)
            else:
                try:
                    write_block(sp_file_path, agent_id, sp_text)
                    sp_source = "file:%s" % sp_file_arg if sp_file_arg else "inline"
                    print_info("System prompt written to %s" % sp_file_path)
                except Exception as e:
                    print_warning("Failed to write system prompt: %s" % e)
                    sp_file_path = ""

    resume_session = getattr(args, "resume_session", None)

    # Guard: refuse to resume a session if another Claude is still using it.
    # Two Claude processes on the same session corrupt the same .jsonl file.
    if resume_session and tool == "claude":
        in_use = _find_session_in_use(resume_session)
        if in_use:
            print_error("Cannot resume: session %s is still in use by PID(s) %s" %
                        (resume_session, ", ".join(str(p) for p in in_use)))
            print_error("Run 'camc exit <id>' on the existing agent first.")
            sys.exit(1)

    # Session ID tracking: deterministic UUID from agent ID (Claude only).
    # When resuming, we don't mint a new one — Claude reuses the resumed session.
    session_uuid = ""
    if tool == "claude":
        if resume_session:
            session_uuid = resume_session
        else:
            session_uuid = (str(uuid4()) if getattr(args, "_reboot", False) else
                            "%s-0000-0000-0000-000000000000" % agent_id)

    launch_cmd = without_launcher_auto_permission(
        _build_command(config, prompt, workdir))
    # Explicit/default local execution retains native permission policy.
    # Launcher-managed paths add adapter-owned autorun once; user args stay last.
    autorun = getattr(args, "autorun", None)
    if autorun is None:
        autorun = raw_tool_launcher != "none"
    if autorun:
        autorun_args = getattr(config, "launcher_autorun_args", [])
        # Devin's permission flag takes a value. A user-supplied mode owns
        # the complete pair; never append a stray "dangerous" argument.
        if tool == "devin" and any(arg == "--permission-mode" or
                                  arg.startswith("--permission-mode=")
                                  for arg in launch_cmd + tool_args):
            autorun_args = []
        launch_cmd += [arg for arg in autorun_args
                       if arg not in launch_cmd and arg not in tool_args]

    if tool == "codex" and api_plan:
        launch_cmd += _codex_api_model_override(api_plan)
    if tool == "pi" and api_plan:
        from camc_pkg.api_resolver import PI_API_PROVIDER
        from camc_pkg.runtime_env import _expand_runtime_home_path
        launch_cmd += ["--provider", PI_API_PROVIDER, "--model", api_plan["model"]]
        # API settings are disposable; conversation history must survive
        # reboot/removal of that owned overlay and remain importable by Pi.
        shared_pi = (getattr(config, "runtime", None) or {}).get(
            "shared_home") or "~/.pi/agent"
        session_dir = runtime.env.get("PI_CODING_AGENT_SESSION_DIR") or os.path.join(
            _expand_runtime_home_path(shared_pi, runtime), "sessions")
        launch_cmd += ["--session-dir", session_dir]
    if tool == "devin" and resume_session:
        launch_cmd += ["--resume", resume_session]

    if tool == "pi" and resume_session:
        launch_cmd += ["--session", resume_session]

    # Inject --session-id or --resume into Claude launch command
    if tool == "claude":
        if resume_session:
            launch_cmd += ["--resume", resume_session]
        elif session_uuid:
            launch_cmd += ["--session-id", session_uuid]
    launch_cmd += tool_args
    prompt_in_command = bool(
        prompt and tool in ("codex", "claude", "cursor", "pi") and
        getattr(config, "prompt_after_launch", False))
    if prompt_in_command:
        # These CLIs accept an initial interactive prompt as positional argv.
        # Native and launcher PTYs must not depend on a later pasted Enter.
        launch_cmd.append(prompt)
    # Keep the submit-host command separate from a remote probe's executable.
    # The final auto fallback must resolve locally, using the full local env.
    local_launch_cmd = list(launch_cmd)
    if battach_target_binary:
        launch_cmd = replace_launcher_target_binary(
            launch_cmd, battach_target_binary)


    # 2026-06-23 fleet hotfix (NARROW): rewrite launch_cmd to use the
    # ABSOLUTE executable path that readiness just resolved. This
    # eliminates the "works in preflight, fails in launch" PATH
    # discrepancy without changing the default startup mode.
    #
    # Shape of resolved (from runtime_env.check_tool_readiness):
    #   resolved["tool"]  -> str | None   (absolute selected-tool path)
    #
    # Cases:
    #   codex:  launch_cmd == ["codex", "-c", "projects={...trusted...}"]
    #     -> replace launch_cmd[0] with the resolved absolute path
    #   claude: launch_cmd == ["env", "CLAUDE_CODE_DISABLE_MOUSE=1",
    #                          "CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1",
    #                          "claude"]
    #     -> walk past env-wrapper prefix tokens ('env' + KEY=VAL
    #        assignments) and replace the first executable name.
    #   cursor: launch_cmd[0] == "cursor-agent"
    #     -> replace launch_cmd[0] if it matches the expected tool
    #        binary name; otherwise leave alone.
    #
    # Preserves env prefixes (so CLAUDE_CODE_DISABLE_MOUSE still
    # reaches the wrapped tool) and tool-flag tails verbatim.
    resolved_bin = (resolved or {}).get("tool")
    if (not tool_launcher and resolved_bin and os.path.isabs(resolved_bin)
            and launch_cmd):
        _expected_basename = os.path.basename(resolved_bin)
        # Walk past `env` + `KEY=VAL` prefix tokens to find the tool
        # invocation. The first token that is neither 'env' nor a
        # KEY=VAL assignment is the executable slot.
        _i = 0
        if launch_cmd[0] == "env":
            _i = 1
            while _i < len(launch_cmd) and ("=" in launch_cmd[_i]
                                            and not launch_cmd[_i].startswith("-")):
                _i += 1
        if _i < len(launch_cmd):
            _tok = launch_cmd[_i]
            # 2026-06-23 fleet hardening: also accept tool-alias names
            # (cursor's CLI binary is named ``cursor-agent`` in newer
            # packages and ``agent`` in older ones). Without the alias
            # list, a cursor adapter using ``["agent", ...]`` would
            # not get rewritten to the absolute ``cursor-agent`` path.
            try:
                from camc_pkg.runtime_env import _PATH_TOOL_ALIASES as _alias_map
                _aliases = _alias_map.get(tool, (tool,))
            except Exception:
                _aliases = (tool,)
            if _tok == _expected_basename or _tok == tool or _tok in _aliases:
                launch_cmd = list(launch_cmd)  # don't mutate adapter's list
                launch_cmd[_i] = resolved_bin
                log.info(
                    "Resolved %s binary: %s -> %s (slot %d in launch_cmd)",
                    tool, _tok, resolved_bin, _i,
                )
    # Ensure dirs exist
    for d in (LOGS_DIR, PIDS_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    # Prefer current HOME skills, with the selected tool's project fallback.
    # Skills are an enhancement — a failed install must never block launch.
    try:
        install_manifest_skills(workdir, config_dir=config.config_dir)
    except Exception as e:
        log.warning("skill install skipped: %s", e)
    print("Starting %s agent %s..." % (tool, agent_id))
    # Keep the binary pinned to the server created before preparation.
    from camc_pkg.transport import TMUX_BIN, ensure_camc_tmux_config
    resolved_tmux = resolved.get("tmux") or TMUX_BIN
    existing = AgentStore().get(agent_id) or {}
    resolved_tmux = existing.get("tmux_bin") or resolved_tmux
    # 2026-06-23 fleet hardening: ensure ~/.cam/configs/tmux.conf
    # exists so the new tmux server starts with camc's config rather
    # than the user's ~/.tmux.conf. Pass the resolved path through
    # so the agent record's runtime manifest can capture it.
    try:
        camc_tmux_config = ensure_camc_tmux_config()
    except Exception as e:
        log.warning("ensure_camc_tmux_config failed: %s", e)
        camc_tmux_config = ""

    proxy_url = (api_plan or {}).get("local_base_url") or ""
    target_api_prefix = None
    if api_plan and tool_launcher:
        from camc_pkg.api_resolver import prepare_target_api_config
        runtime_file = exit_status_path + ".api.json"
        launch_config = prepare_target_api_config(
            api_plan, runtime.env, agent_id, runtime_file)
        launch["target_api"] = {"launch_config": launch_config}
        api_plan.update(runtime_file=runtime_file, launch_config=launch_config,
                        proxy_location="target" if api_plan.get("proxy_required") else None)
        target_api_prefix = (
            [os.path.realpath(_CAMC_SCRIPT), "_api_tool", launch_config]
            if _CAMC_SCRIPT and os.access(_CAMC_SCRIPT, os.X_OK)
            else [sys.executable, "-m", "camc_pkg", "_api_tool", launch_config])
        # Codex's isolated config needs a URL during preparation. The target
        # runner overrides this placeholder with its own dynamically bound URL.
        if api_plan.get("proxy_required"):
            proxy_url = "http://127.0.0.1:1" + (api_plan.get("base_url_suffix") or "")
            print_info("API proxy will start beside the tool on the launcher target")
        else:
            print_info("API direct connection on the launcher target")
    elif api_plan and api_plan.get("proxy_required"):
        try:
            api_proxy_proc, proxy_port = _start_api_proxy(api_plan, agent_id)
            launch["api_proxy"] = api_proxy_proc
            proxy_base = api_plan.get("proxy_base_url") or ""
            proxy_url = proxy_base + (api_plan.get("base_url_suffix") or "")
            if tool == "claude":
                runtime.env["ANTHROPIC_BASE_URL"] = proxy_url
            print_info("API proxy listening on %d" % proxy_port)
        except Exception as e:
            _stop_api_proxy(api_proxy_proc)
            print_error("API proxy failed: %s" % e)
            sys.exit(1)

    # Adapter-owned shared-vs-local policy and optional overlay selection.
    if getattr(config, "runtime", None):
        try:
            from camc_pkg.runtime_env import configure_agent_runtime_home
            runtime_storage_info = configure_agent_runtime_home(
                agent_id, config, runtime, api_plan=api_plan,
                api_base_url=proxy_url,
                isolate_tool_home=isolate_tool_home,
                **({"launcher": True} if tool_launcher or current_allocation else {}))
            if runtime_storage_info:
                print_info("Runtime home: %s" %
                           runtime_storage_info["shared_home"])
        except Exception as e:
            _stop_api_proxy(api_proxy_proc)
            print_error("Runtime storage bootstrap failed: %s" % e)
            sys.exit(1)
    if getattr(config, "session_storage", None):
        try:
            from camc_pkg.runtime_env import configure_agent_session_storage
            session_storage_info = configure_agent_session_storage(
                agent_id, config, runtime, explicit_keys=tool_env_keys)
        except Exception as e:
            _stop_api_proxy(api_proxy_proc)
            print_error("Session storage bootstrap failed: %s" % e)
            sys.exit(1)
    # Apply after login-shell capture and tool-env overrides, immediately
    # before launch, for both local and current-allocation execution.
    for name in ("NO_COLOR", "NODE_DISABLE_COLORS"):
        runtime.env.pop(name, None)
    # Recompute after inherited/tool environment and runtime-home setup. A
    # child agent must not inherit its parent's CAM address. Remote tools keep
    # their tmux-owning Node here, rather than the allocation/SSH hostname.
    runtime.env.update(agent_identity_environment(agent_id, _sock.gethostname()))
    for key in ("CAMC_MESSAGE_MAILBOX", "CAMC_AGENT_LAUNCH_ID", "CAMC_MESSAGE_WORKER"):
        runtime.env.pop(key, None)
    message_mailbox = None
    if getattr(args, "_launch_id", None):
        runtime.env["CAMC_AGENT_LAUNCH_ID"] = args._launch_id
    if (tool_launcher or current_allocation) and getattr(args, "_launch_id", None):
        from camc_pkg.owner_messages import prepare_owner_message_mailbox
        message_mailbox = prepare_owner_message_mailbox(
            agent_id, args._launch_id, _sock.gethostname())
        runtime.env.update(CAMC_MESSAGE_MAILBOX=message_mailbox,
                           CAMC_AGENT_LAUNCH_ID=args._launch_id)
    battach_script_dir = ""
    auto_launch_script = False
    if tool_launcher:
        launcher_bin = (resolved or {}).get("launcher")
        if launcher_bin and os.path.isabs(launcher_bin):
            tool_launcher = list(tool_launcher)
            tool_launcher[0] = launcher_bin
        launcher_command_kwargs = {
            "bootstrap_dirs": (runtime_storage_info or {}).get(
                "bootstrap_dirs") or [],
            "target_env": launcher_target_environment(
                runtime.env, runtime_storage_info,
                explicit_keys=tool_env_keys + list(thread_environment) +
                (session_storage_info or {}).get("environment_keys", [])),
            # battach can reintroduce color suppression from the existing
            # allocation even though the local tmux environment is clean.
            "target_unset": ["NO_COLOR", "NODE_DISABLE_COLORS", 'CAMC_SERVER_CONNECTION', 'CAM_SERVER_SOCKET'] + list(
                (getattr(config, "runtime", None) or {}).get(
                    "clear_environment") or []),
        }
        from camc_pkg.server_client import launcher_server_environment
        launcher_command_kwargs['target_env'].update(launcher_server_environment())
        if target_api_prefix:
            launcher_command_kwargs["tool_exec_prefix"] = target_api_prefix
        try:
            if launcher_preset and require_rocky89:
                launcher_metadata["require_rocky89"] = True
            if "_auto_plan" in launcher_metadata:
                launch_cmd, battach_script_dir = build_auto_launcher_command(
                    tool_launcher, launcher_metadata, launch_cmd,
                    workdir, target_tool_binary,
                    preferred_tool_path=target_tool_path_hint,
                    version_args=target_tool_version_args,
                    exit_status_path=exit_status_path or None,
                    local_tool_argv=local_launch_cmd,
                    allocation_worker=_launch_worker_command(agent_id)[:-2] + ["_allocation_launch"],
                    allocation_exec=_launch_worker_command(agent_id)[:-2] + ["_allocation_exec"],
                    **launcher_command_kwargs)
                launcher_metadata.pop("_auto_plan", None)
                launcher_metadata["fallback_order"] = ([
                    "direct", "battach", "ssh", "qsub", "local"]
                    if launcher_metadata.get("_allow_local_fallback", True) else ["qsub", "battach"])
                if exit_status_path:
                    launcher_metadata["launch_status_file"] = (
                        exit_status_path + ".launcher")
                auto_launch_script = True
            elif launcher_metadata.get("transport") == "battach":
                launch_cmd, battach_script_dir = (
                    build_battach_launcher_command(
                        tool_launcher, launch_cmd, workdir,
                        exit_status_path=exit_status_path or None,
                        require_rocky89=require_rocky89,
                        **launcher_command_kwargs))
                if exit_status_path:
                    launcher_metadata["launch_status_file"] = exit_status_path + ".launcher"
            else:
                launch_status = exit_status_path + ".launcher" if exit_status_path else ""
                resolved_tool_command = build_resolved_tool_command(
                    launch_cmd, target_tool_binary, workdir,
                    preferred_tool_path=target_tool_path_hint,
                    version_args=target_tool_version_args,
                    tool_exec_prefix=target_api_prefix,
                    require_rocky89=require_rocky89,
                    started_status_path=launch_status,
                    started_transport=launcher_metadata.get("transport") or "custom")
                plain_kwargs = {key: value for key, value in launcher_command_kwargs.items()
                                if key != "tool_exec_prefix"}
                if target_api_prefix:
                    launch_cmd, private_dir = build_private_launcher_command(
                        tool_launcher, resolved_tool_command, workdir, **plain_kwargs)
                    launch["private_api_script_dir"] = private_dir
                else:
                    launch_cmd = build_launcher_command(
                        tool_launcher, resolved_tool_command, **plain_kwargs)
                if launch_status:
                    launcher_metadata["launch_status_file"] = launch_status
        except (IOError, OSError, ValueError) as exc:
            _stop_api_proxy(api_proxy_proc)
            overlay_info = (runtime_storage_info or {}).get("overlay")
            if overlay_info:
                try:
                    from camc_pkg.runtime_env import remove_agent_runtime_home
                    remove_agent_runtime_home(overlay_info, owner_id=agent_id)
                except Exception:
                    pass
            print_error("Failed to prepare tool launch command: %s" % exc)
            sys.exit(1)
    if current_allocation:
        launch_cmd = (_launch_worker_command(agent_id)[:-2] +
                      ["_allocation_exec", current_allocation["job_id"], "--"] + list(launch_cmd))
    launch.update(command=launch_cmd, workdir=workdir, env=runtime.env,
                  known_tool=known_tool, startup_timeout=max(600.0, config.startup_wait))
    if not known_tool and prompt:
        launch.update(prompt=prompt, startup_wait=config.startup_wait)

    # Snapshot the tmux binary + version that actually started this server.
    # tmux client/server protocol requires matching versions, so subsequent
    # capture/send/kill on this session must use the same binary. Record at
    # creation time — resolution order later: record → /proc/exe → fallback.
    tmux_bin_used = resolved_tmux
    tmux_ver_used = ""
    try:
        tmux_ver_used = subprocess.check_output(
            [tmux_bin_used, "-V"], stderr=subprocess.STDOUT, timeout=2,
            env=runtime.env,
        ).decode(errors="replace").strip()
    except Exception:
        pass

    name = getattr(args, "name", None) or os.path.basename(workdir) or "%s-%s" % (tool, uuid4().hex[:6])
    auto_exit = getattr(args, "auto_exit", False) if known_tool else False
    auto_exit_enable = getattr(args, "auto_exit_enable", False) if known_tool else False
    ctx_name = context.get("name", "") if isinstance(context, dict) else ""
    ctx_host = context.get("host") if isinstance(context, dict) else None
    transport = "ssh" if ctx_host and ctx_host not in ("localhost", "127.0.0.1") else "local"
    tags = getattr(args, "tag", None) or []
    store = AgentStore()
    started_at = _now_iso()
    agent_rec = {
        "id": agent_id,
        "session_id": session_uuid,
        "launch_id": getattr(args, "_launch_id", None),
        "task": {"name": name or "", "tool": tool if known_tool else "others",
                 "prompt": prompt,
                 # The monitor guards remote targets separately. Auto retains
                 # local confirmation policy for its final none fallback.
                 "auto_confirm": bool(
                     known_tool and
                     not current_allocation and
                     ((not tool_launcher and
                       launcher_metadata.get("preset") != "auto") or
                      launcher_metadata.get("transport") == "local" or
                      "local" in (launcher_metadata.get("fallback_order") or []))),
                 "auto_exit": auto_exit,
                 "auto_exit_enable": auto_exit_enable,
                 "tags": tags,
                 "system_prompt": sp_text,
                 "system_prompt_file": sp_file_path,
                 "system_prompt_source": sp_source},
        "context_id": "",
        "context_name": ctx_name,
        "context_path": workdir,
        "transport_type": transport,
        "status": "alive",
        "state": "running", "phase": "initializing",
        "tmux_session": session,
        "tmux_socket": "",
        "tmux_bin": tmux_bin_used,
        "tmux_version": tmux_ver_used,
        "pid": None,
        "hostname": _sock.gethostname(),
        "started_at": started_at, "completed_at": None, "exit_reason": None,
        "retry_count": 0, "cost_estimate": None, "files_changed": [],
    }
    if tool == "codex":
        agent_rec["session_binding"] = "pending"
    if not known_tool:
        agent_rec["task"]["requested_tool"] = tool
    if api_plan:
        agent_rec["api"] = {
            "name": api_plan.get("name"),
            "provider": api_plan.get("provider"),
            "model": api_plan.get("model"),
            "mode": api_plan.get("mode"),
            "route": api_plan.get("route"),
            "base_url": api_plan.get("local_base_url"),
            "client_model": api_plan.get("client_model"),
            "proxy_port": api_plan.get("proxy_port"),
            "proxy_pid": api_plan.get("proxy_pid"),
            "model_parameters": api_plan.get("model_parameters"),
            "model_parameter_adapter": api_plan.get("model_parameter_adapter"),
        }
        if target_api_prefix:
            agent_rec["api"].update(
                proxy_location=api_plan.get("proxy_location"), runtime_file=api_plan["runtime_file"],
                launch_config=api_plan["launch_config"])

    # 2026-06-23 fleet hardening: stash a structured runtime manifest
    # alongside the legacy top-level fields so later send/capture/
    # attach (and remote diagnostic tools) can read the resolved tmux
    # + tool + python facts the launch actually used. Legacy
    # tmux_bin / tmux_version / tmux_socket above are preserved for
    # back-compat with existing readers.
    _tool_resolution = (resolved or {}).get("tool_resolution") or {}
    _python_version = "%d.%d.%d" % (
        sys.version_info[0], sys.version_info[1], sys.version_info[2])
    agent_rec["runtime"] = {
        "schema": "camc-runtime/1",
        "worker_pid": (existing.get("runtime") or {}).get("worker_pid"),
        "python": {"bin": sys.executable, "version": _python_version},
        "tmux": {
            "bin":         tmux_bin_used,
            "version":     tmux_ver_used,
            "socket":      "%s/%s.sock" % (SOCKETS_DIR, session),
            "config":      camc_tmux_config,
            "config_mode": "camc-default" if camc_tmux_config else "system-default",
            "source":      (resolved or {}).get("tmux_source", "unknown"),
        },
        "tool": {
            "name":     tool,
            "bin":      _tool_resolution.get("bin") or (resolved or {}).get("tool", ""),
            "version":  "",
            "source":   _tool_resolution.get("source", "unknown"),
            "warnings": list(_tool_resolution.get("warnings", []) or []),
        },
        "custom_launch": {
            "tool_dir": requested_tool_dir or "",
            "tool_env_keys": [entry.split("=", 1)[0]
                              for entry in getattr(args, "tool_env", None) or []],
            "tool_args": requested_tool_args,
            "tool_args_explicit": bool(getattr(args, "tool_args", None)),
            "tool_env": list(getattr(args, "tool_env", None) or []),
            "tool_launcher": "manual" if manual_selection else requested_tool_launcher,
            "autorun": getattr(args, "autorun", None),
            "proxy": bool(getattr(args, "proxy", False)),
            "use_env_tool": use_env_tool,
            "exit_status_path": exit_status_path,
        },
        "shell": {
            "mode": "tmux-default-shell",
            "note": ("launcher receives one POSIX-quoted target command argv"
                     if tool_launcher else
                     "launch argv uses absolute tool path"),
        },
    }
    if message_mailbox:
        agent_rec["runtime"]["message_mailbox"] = message_mailbox
    if current_allocation:
        agent_rec["runtime"]["launch_mode"] = "current_autorun_allocation"
        agent_rec["runtime"]["allocation"] = dict(current_allocation)
    if tool_launcher:
        # Resolved transport metadata is structural; user-supplied launch
        # settings are persisted separately in custom_launch for reboot.
        agent_rec["runtime"]["launcher"] = {
            "executable": (resolved or {}).get("launcher", ""),
            "target_tool": target_tool_binary or tool,
            "argv_count": len(tool_launcher),
            "command_index": launcher_command_index,
        }
        if launcher_metadata:
            agent_rec["runtime"]["launcher"].update(launcher_metadata)
    elif launcher_metadata.get("transport") == "local":
        agent_rec["runtime"]["launcher"] = dict(launcher_metadata)
    if runtime_storage_info:
        agent_rec["runtime"]["storage"] = runtime_storage_info
    if session_storage_info:
        agent_rec["runtime"]["sessions"] = session_storage_info
    agent_rec["runtime"]["launcher_mode"] = (
        "manual" if manual_selection else
        str(raw_tool_launcher).strip() if named_tool_launcher(raw_tool_launcher) else
        "custom" if parse_tool_launcher(raw_tool_launcher) else "none")
    if prompt_in_command:
        agent_rec["task"]["prompt_in_command"] = True
    # Update only an existing, still-running request under the store
    # lock. A concurrent stop/rm must never resurrect the agent.
    accepted = []
    def publish(agents):
        for index, existing in enumerate(agents):
            if (existing["id"] == agent_id and existing.get("status") == "alive"
                    and existing.get("launch_id") == getattr(args, "_launch_id", None)):
                agents[index] = agent_rec
                accepted.append(True)
                break
        return agents
    store._modify(publish)
    if not accepted:
        _stop_api_proxy(api_proxy_proc)
        current = store.get(agent_id)
        if not current or current.get("launch_id") == getattr(args, "_launch_id", None):
            _cleanup_agent_runtime_overlay(agent_rec)
        raise SystemExit(130)
    if tool == "codex":
        _spawn_codex_session_binder(agent_id, session, workdir, started_at)

    # Spawn background monitor (boot + tool TOML during initializing).
    try:
        proc = subprocess.Popen(
            [sys.executable, _CAMC_SCRIPT, "_monitor", agent_id] if _CAMC_SCRIPT else [sys.executable, "-m", "camc_pkg", "_monitor", agent_id],
            stdout=subprocess.DEVNULL,
            stderr=open(os.path.join(LOGS_DIR, "monitor-%s.stderr" % agent_id), "a"),
            start_new_session=True)
        store.update(agent_id, pid=proc.pid)
    except Exception as e:
        print_warning("Monitor failed to start: %s" % e)
        print_warning("Agent is running but auto-confirm/idle detection won't work")
        print_warning("Check: camc logs %s -f" % agent_id)

    tool_label = tool if known_tool else "others (%s)" % tool
    print("  ID: %s  Tool: %s  Session: %s" % (agent_id, tool_label, session))
    if name:
        print("  Name: %s" % name)
    print("  Path: %s" % workdir)
    if prompt:
        print("  Prompt: %s" % (prompt[:60] + "..." if len(prompt) > 60 else prompt))
    else:
        print("  Prompt: (interactive)")
    if auto_exit:
        print("  Auto-exit: ON")
    print()
    print("  Attach: camc attach %s" % agent_id)
    print("  Logs:   camc logs %s -f" % agent_id)


def _fmt_size(nbytes):
    """Format bytes as human-readable size."""
    for unit in ("B", "KB", "MB", "GB"):
        if nbytes < 1024:
            return "%.0f %s" % (nbytes, unit) if unit == "B" else "%.1f %s" % (nbytes, unit)
        nbytes /= 1024.0
    return "%.1f TB" % nbytes


def _iso_from_ts(ts):
    """Convert a Unix timestamp to ISO 8601 string."""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_same_host(a_hostname, my_hostname):
    """Compare hostnames tolerating FQDN vs short name differences."""
    if not a_hostname or not my_hostname:
        return True  # assume local if unknown
    if a_hostname == my_hostname:
        return True
    # Compare short hostname (before first dot)
    return a_hostname.split(".")[0] == my_hostname.split(".")[0]


def cmd_list(args):
    # Existing node-sync clients use plain `--json list` as a local inventory.
    # Fleet discovery must remain opt-in, even when a Server is available.
    if getattr(args, "local_only", False) or not getattr(args, "fleet_all", False):
        if os.environ.get('CAMC_SERVER_CONNECTION'):
            from camc_pkg.server_client import (cam_server_socket, CamServerConnection,
                                              cam_server_connection_config)
            endpoint = cam_server_socket()
            try:
                with CamServerConnection(endpoint, 5):
                    return _cmd_list_local(args, hostname=cam_server_connection_config(endpoint)['host'])
            except (OSError, ValueError) as exc:
                print_error('Owner CAM Server unavailable: %s' % exc)
                raise SystemExit(2)
        return _cmd_list_local(args)
    from camc_pkg.server_client import cam_server_socket
    endpoint = cam_server_socket()
    if endpoint and not getattr(args, "local_only", False):
        from camc_pkg.fleet_listing import list_agents
        return list_agents(args, endpoint)
    return _cmd_list_local(args)


def _cmd_list_local(args, hostname=None):
    my_hostname = hostname or _sock.gethostname()
    store = AgentStore()
    agents = store.list()

    # In shared-disk clusters, filter to agents belonging to this host.
    # Agents without a hostname field are assumed to be local (pre-upgrade).
    agents = [a for a in agents if _is_same_host(a.get("hostname"), my_hostname)]

    if not agents:
        if _want_json(args):
            print("[]")
        else:
            print("No agents.")
        return

    # Apply filters
    status_filter = getattr(args, "status", None)
    if status_filter:
        agents = [a for a in agents if a.get("status") == status_filter]

    tag_filter = getattr(args, "tag", None)
    if tag_filter:
        agents = [a for a in agents
                  if tag_filter in (_tf(a, "tags") if isinstance(_tf(a, "tags"), list) else [])]

    # F-07: precompute dynamic updated_at ONCE per agent, then sort /
    # JSON-emit / render-table all consult the same cache. This caps
    # tmux RPCs at N (one per agent) rather than ~3N (one per call
    # site). The closure captures `recency_cache` so the sort, JSON
    # path, and table cell all see the same precomputed value.
    recency_cache = {id(a): (_compute_updated_at(a) or "") for a in agents}
    def _recency(a):
        return recency_cache.get(id(a), "")

    # Sort: tagged agents first (by tags[0] alpha), then untagged.
    # Within each group, by updated_at DESCENDING. Implementation
    # detail in _sort_agents_by_updated_at — see its docstring for
    # why the old chr(127)+s[::-1] trick is replaced by a two-pass
    # stable sort.
    agents = _sort_agents_by_updated_at(agents, _recency)

    # Limit
    last_n = 0 if getattr(args, "fleet_all", False) else getattr(args, "last", 50)
    if last_n > 0:
        agents = agents[:last_n]

    # JSON output — cam-compatible format.
    if _want_json(args):
        print(json.dumps(
            [_agent_to_cam_json(a, _updated_at_override=_recency(a) or None)
             for a in agents],
            indent=2))
        return

    any_tags = any(isinstance(_tf(a, "tags"), list) and _tf(a, "tags") for a in agents)
    display_rows = []
    for a in agents:
        tags = _tf(a, "tags")
        tag_str = ",".join(tags) if isinstance(tags, list) else ""
        display = {
            "id": a.get("id", "?")[:8],
            "name": _tf(a, "name") or "",
            "tag": tag_str,
            "tool": _tf(a, "tool", "?"),
            "status": a.get("status", "?"),
            "state": ("running/initializing" if a.get("phase") == "initializing"
                      else a.get("state") or "-"),
            "node": (a.get("hostname") or my_hostname).split(".", 1)[0],
            "updated": _time_ago(_recency(a) or None),
        }
        display_rows.append(display)

    rows = []
    for display in display_rows:
        row = [display["id"], display["name"]]
        if any_tags:
            row.append(display["tag"][:20])
        row += [
            display["tool"],
            styled_status(display["status"]),
            styled_state(None if display["state"] == "-" else display["state"]),
            display["node"], display["updated"],
        ]
        rows.append(row)
    if any_tags:
        headers = ["ID", "NAME", "TAG", "TOOL", "STATUS", "STATE", "NODE", "UPDATED"]
        col_styles = {0: "dim", 1: "bold", 2: "cyan", 4: None, 7: "dim"}
        col_max_widths = {0: 8, 1: 32, 2: 20, 3: 10, 4: 12, 5: 10, 6: 32, 7: 12}
    else:
        headers = ["ID", "NAME", "TOOL", "STATUS", "STATE", "NODE", "UPDATED"]
        col_styles = {0: "dim", 1: "bold", 3: None, 6: "dim"}
        col_max_widths = {0: 8, 1: 32, 2: 10, 3: 12, 4: 10, 5: 32, 6: 12}
    print_table(headers, rows, title="Agents", col_styles=col_styles,
                no_truncate_cols={1, 6 if any_tags else 5},
                col_max_widths=col_max_widths)


def cmd_logs(args):
    store = AgentStore()
    a = store.get(args.id)
    if not a:
        sys.stderr.write("Error: agent '%s' not found\n" % args.id); sys.exit(1)
    tail_n = getattr(args, "tail", 50) or 50
    session = _sf(a, "tmux_session")
    if args.follow:
        prev = ""
        try:
            while True:
                out = capture_tmux(session, lines=max(tail_n, 200))
                if out != prev:
                    os.system("clear"); print(out); prev = out
                if not tmux_session_exists(session):
                    print("\n--- session ended ---"); break
                time.sleep(1)
        except KeyboardInterrupt:
            pass
    else:
        out = capture_tmux(session, lines=tail_n)
        print(out or ("(session not found)" if not tmux_session_exists(session) else "(no output)"))


def cmd_stop(args):
    """Stop pane 0's program and retain the tmux session with an empty shell."""
    store = AgentStore()
    a = store.get(args.id)
    if not a:
        sys.stderr.write("Error: agent '%s' not found\n" % args.id); sys.exit(1)
    session = _sf(a, "tmux_session")
    try:
        if session and (_find_tmux_socket(session) or tmux_session_exists(session)):
            tmux_stop_agent_pane(session)
    except Exception:
        print_error("Failed to stop pane 0; agent was not marked stopped")
        raise SystemExit(1)
    # Preparation may have published its final record while stop was running.
    current = store.get(a["id"])
    if current:
        _kill_monitor(current)
        _stop_agent_api_proxy(current, cleanup_home=False)
        runtime = dict(current.get("runtime") or {})
        runtime["preparing"] = False
        store.update(a["id"], status="dead", state="stopped", runtime=runtime,
                     exit_reason="Pane 0 stopped by user", completed_at=_now_iso())
    _remove_launch_request(a["id"])
    print("Stopped agent %s (pane 0 reset; tmux retained if present)" % a["id"])


def cmd_exit(args):
    """Gracefully ask the tool (Claude) to /exit. Leaves tmux alive so you can resume."""
    store = AgentStore()
    a = store.get(args.id)
    if not a:
        sys.stderr.write("Error: agent '%s' not found\n" % args.id); sys.exit(1)
    session = _sf(a, "tmux_session")
    if (a.get("runtime") or {}).get("preparing"):
        return cmd_stop(args)
    if not session or not tmux_session_exists(session):
        print_error("tmux session not found for agent %s" % a["id"])
        sys.exit(1)
    print_info("Sending graceful exit to agent %s..." % a["id"])
    clean = graceful_exit(session, tool=_tf(a, "tool", "claude"))
    _kill_monitor(a)
    _stop_agent_api_proxy(a, cleanup_home=False)
    store.update(a["id"], status="dead", state="stopped",
                 exit_reason="Exited cleanly" if clean else "Exited (process killed)",
                 completed_at=_now_iso())
    if clean:
        print_success("Agent %s exited cleanly (tmux session still alive)" % a["id"])
    else:
        print_warning("Agent %s did not exit cleanly; process was killed (tmux alive)" % a["id"])


def cmd_kill(args):
    """Force kill a running agent (tears down entire tmux session)."""
    store = AgentStore()
    a = store.get(args.id)
    if not a:
        sys.stderr.write("Error: agent '%s' not found\n" % args.id); sys.exit(1)
    _kill_monitor(a)
    _stop_agent_api_proxy(a, cleanup_home=False)
    session = _sf(a, "tmux_session")
    tmux_kill_session(session)
    if session and tmux_session_exists(session):
        print_warning("tmux session is still alive; preserving runtime overlay")
        return
    _cleanup_agent_runtime_overlay(a)
    _remove_launch_request(a["id"])
    store.update(a["id"], status="dead", state="killed", exit_reason="Force killed by user", completed_at=_now_iso())
    print("Killed agent %s" % a["id"])


def cmd_update(args):
    """Update agent properties (name, auto_confirm)."""
    store = AgentStore()
    a = store.get(args.id)
    if not a:
        sys.stderr.write("Error: agent '%s' not found\n" % args.id); sys.exit(1)

    changed = False
    task = a.get("task")
    if not isinstance(task, dict):
        # Legacy flat format — wrap into task
        task = {"name": a.get("name", ""), "tool": a.get("tool", "claude"),
                "prompt": a.get("prompt", ""), "auto_confirm": a.get("auto_confirm", True),
                "auto_exit": a.get("auto_exit", False)}

    if args.name is not None:
        task["name"] = args.name
        print_info("Updated name to: %s" % args.name)
        changed = True
    if args.auto_confirm is not None:
        uses_launcher = record_uses_tool_launcher(a)
        task["auto_confirm"] = bool(args.auto_confirm and not uses_launcher)
        if args.auto_confirm and uses_launcher:
            print_warning(
                "auto_confirm remains disabled for tool-launcher agents")
        else:
            print_info("Updated auto_confirm to: %s" % args.auto_confirm)
        changed = True

    # Tag operations
    tags = task.get("tags", [])
    if not isinstance(tags, list):
        tags = []
    add_tags = getattr(args, "tag", None) or []
    rm_tags = getattr(args, "untag", None) or []
    for t in add_tags:
        if t not in tags:
            tags.append(t)
            print_info("Added tag: %s" % t)
            changed = True
    for t in rm_tags:
        if t in tags:
            tags.remove(t)
            print_info("Removed tag: %s" % t)
            changed = True
    task["tags"] = tags

    if not changed:
        print_error("Nothing to update. Use --name, --auto-confirm, --tag, or --untag.")
        sys.exit(1)

    a["task"] = task
    store.save(a)
    print_success("Agent %s updated" % a["id"])


def cmd_add(args):
    if not tmux_session_exists(args.session):
        sys.stderr.write("Error: tmux session '%s' not found\n" % args.session); sys.exit(1)
    store = AgentStore()

    # Check if an agent with this tmux_session already exists — reuse it
    # instead of creating a duplicate. This preserves name/prompt/task info
    # when re-adopting sessions (e.g. after NFS wipe or heal recovery).
    existing = None
    for a in store.list():
        if _sf(a, "tmux_session") == args.session:
            existing = a
            break

    if existing:
        agent_id = existing["id"]
        # Reactivate: set running, clear completion fields, update hostname
        store.update(agent_id, status="alive", state="idle", phase="started",
                     completed_at=None, exit_reason=None,
                     hostname=_sock.gethostname())
        # Update name if --name provided
        if getattr(args, "name", None):
            task = existing.get("task", {})
            if isinstance(task, dict):
                task["name"] = args.name
                store.update(agent_id, task=task)
        print("Re-adopted '%s' as agent %s" % (args.session, agent_id))
    else:
        agent_id = _gen_agent_id()
        context = _load_default_context()
        ctx_name = context.get("name", "") if isinstance(context, dict) else ""
        name = getattr(args, "name", None) or ""
        cwd = os.getcwd()
        # Capture Claude session UUID before any subsequent fallback logic
        # (used by archive and explicit resume).
        claude_pid = _find_claude_pid(args.session)
        session_uuid = _find_session_id(
            agent_id, claude_pid, workdir=cwd, tmux_session=args.session,
        ) or ""
        store.save({
            "id": agent_id,
            "session_id": session_uuid,
            "task": {"name": name, "tool": args.tool, "prompt": "(adopted)",
                     "auto_confirm": True, "auto_exit": False},
            "context_id": "",
            "context_name": ctx_name,
            "context_path": cwd,
            "transport_type": "local",
            "status": "alive",
            "state": None,
            "tmux_session": args.session,
            "tmux_socket": "",
            "pid": None,
            "hostname": _sock.gethostname(),
            "started_at": _now_iso(), "completed_at": None, "exit_reason": None,
            "retry_count": 0, "cost_estimate": None, "files_changed": [],
        })
        print("Adopted '%s' as agent %s (tool=%s)" % (args.session, agent_id, args.tool))
        if session_uuid:
            print("  Session ID: %s" % session_uuid)

    # Spawn monitor (if not already running)
    existing_pid = (existing or {}).get("pid")
    if existing_pid:
        try:
            os.kill(existing_pid, 0)
            print("  Monitor already running (PID %d)" % existing_pid)
            return
        except OSError:
            pass
    try:
        proc = subprocess.Popen(
            [sys.executable, _CAMC_SCRIPT, "_monitor", agent_id] if _CAMC_SCRIPT else [sys.executable, "-m", "camc_pkg", "_monitor", agent_id],
            stdout=subprocess.DEVNULL,
            stderr=open(os.path.join(LOGS_DIR, "monitor-%s.stderr" % agent_id), "a"),
            start_new_session=True)
        store.update(agent_id, pid=proc.pid)
    except Exception:
        pass


def _jsonl_summary(jsonl_bytes):
    """Compute a full summary from a session.jsonl bytes blob.

    Returns {"turns": [...], "totals": {...}, "tool_calls": [...],
             "files_changed": {...}, "last_assistant_text": str,
             "line_count": N}.

    Each turn:
        {
          "idx": 1-based,
          "line": 1-indexed line number of the user record in jsonl,
          "ts": iso timestamp (first timestamp in the turn),
          "end_ts": iso timestamp of the last assistant message in the turn,
          "prompt": first 400 chars of the user text,
          "reply":  first 300 chars of the first assistant text,
          "tools":  [tool_name, ...] unique, in first-use order,
          "files":  files touched via Edit/Write tool_use (unique),
        }

    tool_calls: a flat list of every tool_use with its target. Each entry:
        {"turn": int, "line": int, "tool": str, "target": str,
         "ok": bool, "error": str|None}
      target is a short, human-readable description of the input (file path,
      bash command, etc.). `ok` + `error` come from the matching tool_result
      record paired by toolUseID.

    files_changed: {file_path: {"edits": int, "writes": int, "turns": [idx,…]}}
      Aggregated across the whole session.

    last_assistant_text: the last assistant message whose content had any
      text (not just tool_use). This is Claude's final narrative reply
      before the session ended — the natural "what did the agent conclude"
      to surface in archive summaries.

    Skips tool_result synthetic "user" records and system-wrapper prompts —
    only real human user turns land in `turns`.
    """
    import json as _json
    turns = []
    current = None
    tool_calls = []
    tool_use_by_id = {}   # toolUseID → tool_calls[] index, for pairing results
    files_changed = {}    # path → {"edits": int, "writes": int, "turns": set}
    last_assistant_text = ""
    # Per-turn "last text block": the final text the assistant produced in the
    # turn, overwritten as new text blocks arrive. Used downstream to extract
    # a summary paragraph.
    current_last_text = ""

    def _last_paragraph(text):
        """Return the last non-empty paragraph (split on \\n\\n)."""
        if not text:
            return ""
        paras = [p.strip() for p in text.split("\n\n") if p.strip()]
        return paras[-1] if paras else ""

    def _short_target(tool, inp):
        """One-line human-readable summary of a tool_use input."""
        if not isinstance(inp, dict):
            return ""
        if tool == "Bash":
            return (inp.get("command") or "").strip().splitlines()[0][:120]
        if tool in ("Edit", "Write", "Read"):
            return inp.get("file_path") or inp.get("path") or ""
        if tool == "Glob":
            return inp.get("pattern") or ""
        if tool == "Grep":
            return "%s%s" % (
                inp.get("pattern") or "",
                "  [in %s]" % inp.get("path") if inp.get("path") else "",
            )[:120]
        if tool in ("WebFetch", "WebSearch"):
            return inp.get("url") or inp.get("query") or ""
        if tool == "Task":
            return (inp.get("description") or inp.get("prompt") or "")[:120]
        if tool == "TodoWrite":
            todos = inp.get("todos") or []
            return "%d items" % len(todos) if isinstance(todos, list) else ""
        # Fallback: first string value
        for v in inp.values():
            if isinstance(v, str):
                return v[:120]
        return ""

    def _error_from_tool_result(c):
        """Extract first line of error payload from a tool_result. Only
        returns a string when the caller already knows is_error is True —
        text-keyword heuristics falsely flag legitimate Read/Grep output
        that happens to mention 'error' anywhere."""
        res = c.get("content")
        if isinstance(res, str):
            s = res.strip()
            return s.splitlines()[0][:160] if s else None
        if isinstance(res, list):
            for x in res:
                if isinstance(x, dict) and x.get("type") == "text":
                    t = (x.get("text") or "").strip()
                    if t:
                        return t.splitlines()[0][:160]
        return None

    for i, line in enumerate(jsonl_bytes.splitlines(), 1):
        try:
            o = _json.loads(line)
        except Exception:
            continue
        msg = o.get("message") if isinstance(o.get("message"), dict) else {}
        ts = o.get("timestamp") or (msg.get("timestamp") if isinstance(msg, dict) else None) or ""
        ttype = o.get("type", "")

        if ttype == "user" and not o.get("isMeta") and msg.get("role") == "user":
            content = msg.get("content", "")
            # Tool-result synthetic user turn: pair results back to their calls
            if isinstance(content, list) and all(
                isinstance(c, dict) and c.get("type") == "tool_result" for c in content
            ):
                for c in content:
                    tuid = c.get("tool_use_id") or c.get("toolUseId")
                    if not tuid:
                        continue
                    idx = tool_use_by_id.get(tuid)
                    if idx is None:
                        continue
                    is_error = bool(c.get("is_error"))
                    err = _error_from_tool_result(c) if is_error else None
                    tool_calls[idx]["ok"] = not is_error
                    tool_calls[idx]["error"] = err
                continue
            # Real user prompt
            text = content if isinstance(content, str) else ""
            if not text and isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "text":
                        text = c.get("text", "")
                        break
            stripped = text.lstrip()
            if stripped.startswith("<local-command-") or stripped.startswith("<command-"):
                continue
            if current is not None:
                # Closing-out previous turn: stamp its summary_paragraph.
                current["summary_paragraph"] = _last_paragraph(current_last_text)
                turns.append(current)
            current = {
                "idx": len(turns) + 1,
                "line": i,
                "ts": ts,
                "end_ts": ts,
                "prompt": text[:400],
                "reply": "",
                "tools": [],
                "files": [],
                "summary_paragraph": "",
            }
            current_last_text = ""
        elif ttype == "assistant" and current is not None:
            content = msg.get("content", [])
            if not isinstance(content, list):
                continue
            turn_idx = current["idx"]
            for c in content:
                if not isinstance(c, dict):
                    continue
                ct = c.get("type")
                if ct == "tool_use":
                    tool = c.get("name", "?")
                    if tool not in current["tools"]:
                        current["tools"].append(tool)
                    inp = c.get("input") or {}
                    target = _short_target(tool, inp)
                    entry = {
                        "turn": turn_idx,
                        "line": i,
                        "tool": tool,
                        "target": target,
                        "ok": None,
                        "error": None,
                    }
                    tuid = c.get("id")
                    if tuid:
                        tool_use_by_id[tuid] = len(tool_calls)
                    tool_calls.append(entry)
                    if tool in ("Edit", "Write"):
                        fp = inp.get("file_path") or inp.get("path")
                        if fp:
                            if fp not in current["files"]:
                                current["files"].append(fp)
                            rec = files_changed.setdefault(
                                fp, {"edits": 0, "writes": 0, "turns": []}
                            )
                            if tool == "Edit":
                                rec["edits"] += 1
                            else:
                                rec["writes"] += 1
                            if turn_idx not in rec["turns"]:
                                rec["turns"].append(turn_idx)
                elif ct == "text":
                    txt = c.get("text") or ""
                    if txt.strip():
                        if not current["reply"]:
                            current["reply"] = txt[:300]
                        last_assistant_text = txt  # keeps overwriting → last wins (whole session)
                        current_last_text = txt    # same, scoped to current turn
            if ts:
                current["end_ts"] = ts
    if current is not None:
        current["summary_paragraph"] = _last_paragraph(current_last_text)
        turns.append(current)

    totals = {
        "prompts": len(turns),
        "tool_uses": len(tool_calls),
        "first_ts": turns[0]["ts"] if turns else None,
        "last_ts": turns[-1]["end_ts"] if turns else None,
    }
    return {
        "turns": turns,
        "totals": totals,
        "tool_calls": tool_calls,
        "files_changed": files_changed,
        "last_assistant_text": last_assistant_text,
        "line_count": len(jsonl_bytes.splitlines()),
    }


def cmd_archive(args):
    """Bundle one agent's full history into a tar.gz for long-term storage.

    Layout of the archive (schema v1):
        MANIFEST.json         — provenance + what the bundle contains
        agent.json            — the agent record from agents.json
        events.jsonl          — events for this agent, filtered from EventStore
        monitor.log           — monitor log (if present)
        monitor.stderr        — monitor stderr (if present)
        capture.txt           — best-effort tmux capture-pane (only if alive)
        claude/session.jsonl  — authoritative transcript from ~/.claude/projects/
        claude/session-dir/   — per-session subdir (subagents, tool-results)
        codex/session.jsonl   — validated Codex rollout transcript

    For older agents whose session_id was never tracked (or is the synthetic
    <aid>-0000-… placeholder), we run the same 4-layer extractor `camc heal`
    uses (cmdline → /proc/fd → project subdir → jsonl). When a real session_id
    is recovered we persist it back into agents.json so the next archive operation
    can skip the search. If the extractor falls through to the synthetic form
    we accept it (it's the actual session UUID for camc-run agents).
    """
    import gzip
    import hashlib
    import io
    import json as _json
    import tarfile

    store = AgentStore()
    a = store.get(args.id)
    if not a:
        sys.stderr.write("Error: agent '%s' not found\n" % args.id); sys.exit(1)

    aid = a["id"]
    name = _tf(a, "name") or aid
    tool = _tf(a.get("task", {}), "tool")
    session = _sf(a, "tmux_session", "")
    workdir = _sf(a, "context_path", "")

    # --- Resolve session_id (heal-style extraction for old agents) -----------
    sid = (a.get("session_id") or "").strip()
    synthetic_form = "%s-0000-0000-0000-000000000000" % aid
    override_sid = getattr(args, "session_id", None)
    if override_sid:
        sid = override_sid
        log.info("Archive %s: using --session-id override %s", aid, sid)
    elif tool == "claude" and (not sid or sid == synthetic_form):
        # Live Claude pid if the tmux session is still around
        claude_pid = _find_claude_pid(session) if session and tmux_session_exists(session) else None
        found = _find_session_id(aid, claude_pid, workdir=workdir, tmux_session=session)
        if found:
            sid = found
            if not a.get("session_id"):
                store.update(aid, session_id=sid)
                log.info("Archive %s: backfilled session_id = %s", aid, sid)
        else:
            print_warning("Could not determine session_id; archive will omit Claude transcript")
    elif tool == "codex" and (not sid or not _sf(a, "session_path")):
        print_warning("Codex session is not bound; archive will omit Codex transcript")

    # --- Pick output location ------------------------------------------------
    out_dir = getattr(args, "output", None) or os.path.join(CAM_DIR, "archives")
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        # Existing directories are the normal repeated-archive path. Some
        # installations keep this as a symlink into scratch; repair only an
        # explicit dangling symlink by creating its resolved target.
        if os.path.islink(out_dir) and not os.path.exists(out_dir):
            target_dir = os.path.realpath(out_dir)
            try:
                os.makedirs(target_dir, exist_ok=True)
            except OSError:
                pass
        if not os.path.isdir(out_dir):
            print_error("Cannot create archive dir %s: %s" % (out_dir, e))
            sys.exit(1)

    # Filename: <aid>-<sid[:8]>-<timestamp>-<safe-name>.tar.gz
    # Keep sid + timestamp so we never overwrite an earlier snapshot (each
    # archive is an immutable point-in-time capture); append the name so
    # `camc archive summary <name>` can resolve by filename substring.
    from datetime import datetime, timezone
    import re as _re
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    sid_tag = (sid[:8] if sid else "nosid")
    safe_name = _re.sub(r"[^A-Za-z0-9._-]", "-", name) if name else "unnamed"
    out_path = os.path.join(
        out_dir, "%s-%s-%s-%s.tar.gz" % (aid, sid_tag, ts, safe_name)
    )

    # --- Collect artefacts ---------------------------------------------------
    manifest = {
        "schema": "camc-archive/1",
        "agent_id": aid,
        "agent_name": name,
        "session_id": sid or None,
        "hostname": _sock.gethostname(),
        "camc_version": __version__,
        "created_at": _now_iso(),
        "files": [],  # filled below
    }
    members: list[tuple[str, bytes]] = []  # (arcname, bytes)

    def _add(arcname: str, data: bytes) -> None:
        members.append((arcname, data))
        manifest["files"].append({
            "path": arcname,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })

    # agent.json
    _add("agent.json",
         _json.dumps(a, indent=2, sort_keys=True).encode("utf-8"))

    # events.jsonl (filter)
    try:
        ev_lines: list[str] = []
        for ev in EventStore().read(agent_id=aid, limit=10_000_000):
            ev_lines.append(_json.dumps(ev, separators=(",", ":")))
        if ev_lines:
            _add("events.jsonl", ("\n".join(ev_lines) + "\n").encode("utf-8"))
    except Exception as e:
        log.warning("events read failed: %s", e)

    # monitor logs
    for base in ("monitor-%s.log", "monitor-%s.stderr"):
        p = os.path.join(LOGS_DIR, base % aid)
        if os.path.isfile(p):
            try:
                with open(p, "rb") as f:
                    _add(base % aid, f.read())
            except OSError:
                pass

    # live pane capture (best-effort)
    if session and tmux_session_exists(session):
        try:
            cap = capture_tmux(session, lines=10_000)
            if cap:
                _add("capture.txt", cap.encode("utf-8", errors="replace"))
        except Exception as e:
            log.warning("capture failed: %s", e)

    # Tool transcript — the main prize
    jsonl_bytes = None
    jsonl_source_path = None
    if tool == "claude" and sid and workdir:
        claude_dir = None
        for proj in _project_dirs_for_workdir(workdir):
            if os.path.isdir(proj):
                claude_dir = proj
                break
        if claude_dir is None:
            print_warning("No ~/.claude/projects/ dir for %s — skipping Claude transcript" % workdir)
        else:
            jsonl = os.path.join(claude_dir, "%s.jsonl" % sid)
            if os.path.isfile(jsonl):
                try:
                    with open(jsonl, "rb") as f:
                        jsonl_bytes = f.read()
                    jsonl_source_path = jsonl
                    _add("claude/session.jsonl", jsonl_bytes)
                except OSError as e:
                    log.warning("read %s: %s", jsonl, e)
            else:
                print_warning("No transcript at %s — Claude may have never written one" % jsonl)
            # Per-session subdir (subagents, tool-results, etc.)
            subdir = os.path.join(claude_dir, sid)
            if os.path.isdir(subdir):
                for root, _dirs, files in os.walk(subdir):
                    for fn in files:
                        full = os.path.join(root, fn)
                        rel = os.path.relpath(full, subdir)
                        try:
                            with open(full, "rb") as f:
                                _add(os.path.join("claude/session-dir", rel), f.read())
                        except OSError:
                            pass

    elif tool == "codex" and sid and workdir:
        codex_path = _sf(a, "session_path")
        validated = _codex_rollout_metadata(
            codex_path, workdir, expected_id=sid,
        ) if codex_path else None
        if not validated:
            print_warning("Codex rollout binding is invalid; skipping Codex transcript")
        else:
            try:
                with open(codex_path, "rb") as f:
                    jsonl_bytes = f.read()
                jsonl_source_path = codex_path
                _add("codex/session.jsonl", jsonl_bytes)
            except OSError as e:
                log.warning("read %s: %s", codex_path, e)

    # summary.json — pre-computed per-prompt view for fast `archive summary`
    # (avoids re-parsing the full jsonl every time the user lists turns).
    if jsonl_bytes and tool == "claude":
        try:
            summary = _jsonl_summary(jsonl_bytes)
            # Record the live source path for `archive paths` / `info` later.
            summary["source_jsonl"] = jsonl_source_path
            _add("summary.json",
                 _json.dumps(summary, indent=2).encode("utf-8"))
        except Exception as e:
            log.warning("summary build failed: %s", e)

    # MANIFEST last so it reflects everything
    manifest_bytes = _json.dumps(manifest, indent=2).encode("utf-8")

    # --- Write the tarball ---------------------------------------------------
    tmp_path = out_path + ".partial"
    try:
        with gzip.open(tmp_path, "wb", compresslevel=6) as gz:
            with tarfile.open(fileobj=gz, mode="w") as tar:
                def _add_member(arcname: str, data: bytes) -> None:
                    info = tarfile.TarInfo(name=arcname)
                    info.size = len(data)
                    info.mtime = int(time.time())
                    info.mode = 0o644
                    tar.addfile(info, io.BytesIO(data))
                _add_member("MANIFEST.json", manifest_bytes)
                for arcname, data in members:
                    _add_member(arcname, data)
        os.replace(tmp_path, out_path)
    except Exception as e:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        print_error("Failed to write archive: %s" % e)
        sys.exit(1)

    size = os.path.getsize(out_path)
    print_success("Archived agent %s (%s) → %s" % (aid, name, out_path))
    print("  session_id: %s" % (sid or "(not found)"))
    print("  files:      %d" % len(members))
    print("  size:       %s" % _fmt_size(size))


# ---------------------------------------------------------------------------
# Archive read-side: list / info / summary / show / paths / grep
# ---------------------------------------------------------------------------


_ARCHIVES_DIR = os.path.join(CAM_DIR, "archives")


def _archives_dir():
    return os.environ.get("CAMC_ARCHIVES_DIR") or _ARCHIVES_DIR


def _list_archive_files():
    d = _archives_dir()
    if not os.path.isdir(d):
        return []
    return sorted(
        os.path.join(d, f)
        for f in os.listdir(d)
        if f.endswith(".tar.gz")
    )


def _resolve_archive(ref):
    """Accept an agent id prefix, agent name, archive filename, or path.
    Return the newest matching .tar.gz, or None.

    Filename layout is <aid>-<safe-name>.tar.gz, so a substring match on
    the basename catches both id prefixes and name fragments without
    having to open each tarball's MANIFEST.
    """
    # Direct path (absolute or relative)
    if os.path.isfile(ref):
        return ref
    d = _archives_dir()
    direct = os.path.join(d, ref)
    if os.path.isfile(direct):
        return direct
    archives = _list_archive_files()
    # Prefix on basename (matches id-first filenames)
    matches = [p for p in archives if os.path.basename(p).startswith(ref)]
    if not matches:
        # Substring on basename: catches names like `teadev` that come
        # after the id (e.g. 5d4d9f71-teadev.tar.gz).
        matches = [p for p in archives if ref in os.path.basename(p)]
    if not matches:
        return None
    matches.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return matches[0]


def _read_archive_member(archive_path, arcname):
    """Extract one member from a tar.gz into bytes, or None if missing."""
    import gzip as _gzip
    import tarfile as _tar
    try:
        with _gzip.open(archive_path, "rb") as gz:
            with _tar.open(fileobj=gz, mode="r") as tar:
                try:
                    m = tar.getmember(arcname)
                except KeyError:
                    return None
                f = tar.extractfile(m)
                return f.read() if f else None
    except (OSError, _tar.TarError):
        return None


def _load_archive_meta(archive_path):
    """Return (manifest_dict, summary_dict) — both may be None if missing."""
    import json as _json
    mf_raw = _read_archive_member(archive_path, "MANIFEST.json")
    sm_raw = _read_archive_member(archive_path, "summary.json")
    mf = _json.loads(mf_raw) if mf_raw else None
    sm = _json.loads(sm_raw) if sm_raw else None
    return mf, sm


def _fmt_dur_iso(a, b):
    """Human-readable duration between two ISO timestamps, tolerant to
    timezone suffixes. Returns '?' if anything's off."""
    if not a or not b:
        return "?"
    try:
        from datetime import datetime
        def _p(s):
            s = s.replace("Z", "+00:00")
            return datetime.fromisoformat(s)
        d = (_p(b) - _p(a)).total_seconds()
        if d < 60:
            return "%ds" % int(d)
        if d < 3600:
            return "%dm" % int(d / 60)
        if d < 86400:
            return "%dh" % int(d / 3600)
        return "%dd" % int(d / 86400)
    except Exception:
        return "?"


def _trunc(s, n):
    if s is None:
        s = ""
    s = s.replace("\n", " ").strip()
    return (s[: n - 1] + "…") if len(s) > n else s


def cmd_archive_list(args):
    """List archives in ~/.cam/archives/ as a table."""
    archives = _list_archive_files()
    if not archives:
        print("No archives in %s" % _archives_dir())
        return
    rows = []
    for p in archives:
        mf, sm = _load_archive_meta(p)
        if mf is None:
            continue
        turns = (sm or {}).get("totals", {}).get("prompts", 0) if sm else 0
        tools = (sm or {}).get("totals", {}).get("tool_uses", 0) if sm else 0
        rows.append({
            "file": os.path.basename(p),
            "id": mf.get("agent_id", ""),
            "name": mf.get("agent_name", ""),
            "sid": (mf.get("session_id") or "")[:8],
            "created": (mf.get("created_at") or "")[:19].replace("T", " "),
            "turns": turns,
            "tools": tools,
            "size": os.path.getsize(p),
        })
    rows.sort(key=lambda r: r["created"], reverse=True)

    if getattr(args, "json", False):
        print(_json_dump(rows))
        return

    headers = ["ID", "NAME", "SID", "CREATED", "TURNS", "TOOLS", "SIZE"]
    table = []
    for r in rows:
        table.append([
            r["id"],
            _trunc(r["name"], 16),
            r["sid"],
            r["created"],
            str(r["turns"]),
            str(r["tools"]),
            _fmt_size(r["size"]),
        ])
    print_table(headers, table, title="Archives (%s)" % _archives_dir())
    total = sum(r["size"] for r in rows)
    tt = sum(r["turns"] for r in rows)
    tu = sum(r["tools"] for r in rows)
    print("  total: %d archive(s), %s — %d prompts, %d tool uses"
          % (len(rows), _fmt_size(total), tt, tu))


def cmd_archive_info(args):
    """Print archive header, file list, and (if present) JSONL record-type breakdown."""
    path = _resolve_archive(args.ref)
    if not path:
        sys.stderr.write("Error: archive '%s' not found in %s\n" % (args.ref, _archives_dir()))
        sys.exit(1)
    mf, sm = _load_archive_meta(path)
    if mf is None:
        sys.stderr.write("Error: MANIFEST.json missing inside %s\n" % path)
        sys.exit(1)
    totals = (sm or {}).get("totals", {}) if sm else {}

    print("archive info: %s" % os.path.basename(path))
    print()
    print("  AGENT")
    print("    id         %s" % mf.get("agent_id", ""))
    print("    name       %s" % mf.get("agent_name", ""))
    print("    session    %s" % (mf.get("session_id") or "(none)"))
    print()
    print("  LOCATION")
    print("    archive    %s" % path)
    if sm and sm.get("source_jsonl"):
        src = sm["source_jsonl"]
        alive = os.path.isfile(src)
        print("    source     %s" % src)
        print("               (%s)" % ("still on disk" if alive else "no longer on disk"))
    print()
    print("  PROVENANCE")
    print("    host       %s" % mf.get("hostname", ""))
    print("    created    %s" % mf.get("created_at", ""))
    print("    camc       v%s" % mf.get("camc_version", "?"))
    print("    size       %s" % _fmt_size(os.path.getsize(path)))
    print("    files      %d" % len(mf.get("files", [])))
    print()
    if totals:
        dur = _fmt_dur_iso(totals.get("first_ts"), totals.get("last_ts"))
        print("  SESSION")
        print("    prompts    %d" % totals.get("prompts", 0))
        print("    tool uses  %d" % totals.get("tool_uses", 0))
        print("    started    %s" % (totals.get("first_ts") or "?"))
        print("    last msg   %s   (%s active)" % (totals.get("last_ts") or "?", dur))
        print()
    print("  FILES")
    for x in mf.get("files", []):
        print("    %-48s  %s" % (x["path"], _fmt_size(x["size"])))

    # SESSION SUMMARY: last assistant message with text content. This is the
    # agent's final narrative reply — the natural "what did it conclude" you
    # want to surface alongside the file manifest.
    last_text = (sm or {}).get("last_assistant_text", "") if sm else ""
    if last_text.strip():
        print()
        print("  SESSION SUMMARY  (last assistant text)")
        for para in last_text.splitlines():
            print("    " + para)


def cmd_archive_summary(args):
    """Per-prompt table for one archive (replaces older sectioned view).

    Reads summary.json embedded in the tarball at archive time. Filters:
      --search SUBSTR         match against prompt text
      --tool A,B              only turns whose tools include any of these
      --limit N               last N prompts (0 = all, default 10)
      --json                  full payload as JSON
    """
    path = _resolve_archive(args.ref)
    if not path:
        sys.stderr.write("Error: archive '%s' not found\n" % args.ref)
        sys.exit(1)
    mf, sm = _load_archive_meta(path)
    if not sm:
        sys.stderr.write("Error: %s has no summary.json (probably built by an older camc)\n"
                         % os.path.basename(path))
        sys.exit(1)

    turns = sm.get("turns", [])
    search = getattr(args, "search", None)
    if search:
        needle = search.lower()
        turns = [t for t in turns if needle in (t.get("prompt", "") or "").lower()]
    tool_filter = getattr(args, "tool", None)
    if tool_filter:
        want = set(s.strip() for s in tool_filter.split(",") if s.strip())
        turns = [t for t in turns if want & set(t.get("tools", []))]
    limit = getattr(args, "limit", 10) or 10
    if limit and limit > 0:
        turns = turns[-limit:]

    if getattr(args, "json", False):
        print(_json_dump({"archive": os.path.basename(path), "turns": turns}))
        return

    header = "%s (%s)   sid %s   %d prompts" % (
        (mf or {}).get("agent_name", ""),
        (mf or {}).get("agent_id", ""),
        ((mf or {}).get("session_id") or "")[:8],
        sm.get("totals", {}).get("prompts", 0),
    )
    print(header)
    src = sm.get("source_jsonl", "")
    alive = src and os.path.isfile(src)
    print("  archive:  %s" % path)
    if src:
        print("  source:   %s   (%s)" % (src, "live on disk" if alive else "no longer on disk"))
    print()
    rows = []
    for t in turns:
        when = (t.get("ts") or "")[:16].replace("T", " ")
        # SUMMARY: last paragraph of the final assistant text block in the
        # turn. Capped at 48 chars for table-legibility; empty if the turn
        # had no narrative reply (pure tool-use, or still-running).
        summary = _trunc(t.get("summary_paragraph", "") or "", 48)
        rows.append([
            str(t.get("idx", "")),
            when,
            _trunc(t.get("prompt", ""), 40),
            _trunc(",".join(t.get("tools", [])), 18),
            _fmt_dur_iso(t.get("ts"), t.get("end_ts")),
            "L%d" % t.get("line", 0),
            summary,
        ])
    print_table(
        ["#", "WHEN", "PROMPT", "TOOLS", "DUR", "LINE", "SUMMARY"],
        rows, title=None,
    )
    total = sm.get("totals", {}).get("prompts", 0)
    if len(turns) < total:
        print("  (showing %d of %d \u2014 pass --limit N or --limit 0 for all)"
              % (len(turns), total))


def cmd_archive_show(args):
    """Dump the full conversation in Q0/A0/Q1/A1/… order.

    No filtering or turn selection — this is the "cat the whole transcript
    in reading order" command. Pipe to less, or redirect to a file:
      camc archive show teadev | less
      camc archive show teadev > teadev-conversation.txt
    """
    import json as _json
    path = _resolve_archive(args.ref)
    if not path:
        sys.stderr.write("Error: archive '%s' not found\n" % args.ref)
        sys.exit(1)
    mf, sm = _load_archive_meta(path)
    if not sm:
        sys.stderr.write("Error: %s has no summary.json\n" % os.path.basename(path))
        sys.exit(1)
    jsonl = _read_archive_member(path, "claude/session.jsonl")
    if jsonl is None:
        sys.stderr.write("Error: no claude/session.jsonl in %s\n" % path)
        sys.exit(1)
    lines = jsonl.splitlines()
    turns = sm.get("turns") or []
    if not turns:
        print("(no turns in this archive)")
        return

    if getattr(args, "json", False):
        # Dump every record in the jsonl, one per line. Not filtered — the
        # user can `jq .` it downstream.
        for raw in lines:
            print(raw.decode("utf-8", errors="replace"))
        return

    def _short_target(name, inp):
        """One-line summary of a tool_use input. Matches archive summary."""
        if not isinstance(inp, dict):
            return ""
        if name == "Bash":
            cmd = (inp.get("command") or "").strip()
            return cmd.splitlines()[0] if cmd else ""
        if name in ("Edit", "Write", "Read"):
            return inp.get("file_path") or inp.get("path") or ""
        if name in ("Glob", "Grep"):
            return inp.get("pattern") or ""
        if name in ("WebFetch", "WebSearch"):
            return inp.get("url") or inp.get("query") or ""
        if name == "Task":
            return (inp.get("description") or inp.get("prompt") or "")
        for v in inp.values():
            if isinstance(v, str):
                return v
        return ""

    # Pair tool_result to tool_use by id. Trust ONLY the is_error flag on
    # the tool_result — text-based keyword heuristics are too loose (a
    # Read of a README that mentions "error" anywhere would false-trip).
    tool_status = {}  # tool_use_id → (ok: bool, err: str|None)
    for raw in lines:
        try:
            o = _json.loads(raw)
        except Exception:
            continue
        if o.get("type") != "user":
            continue
        msg = o.get("message") if isinstance(o.get("message"), dict) else {}
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for c in content:
            if not isinstance(c, dict) or c.get("type") != "tool_result":
                continue
            tuid = c.get("tool_use_id") or c.get("toolUseId")
            if not tuid:
                continue
            is_err = bool(c.get("is_error"))
            err_text = None
            if is_err:
                # Extract the first meaningful line of the error payload.
                res = c.get("content")
                if isinstance(res, str):
                    err_text = res.strip().splitlines()[0][:200] if res.strip() else None
                elif isinstance(res, list):
                    for x in res:
                        if isinstance(x, dict) and x.get("type") == "text":
                            t = (x.get("text") or "").strip()
                            if t:
                                err_text = t.splitlines()[0][:200]
                                break
            tool_status[tuid] = (not is_err, err_text)

    # Header
    agent_name = (mf or {}).get("agent_name", "")
    agent_id = (mf or {}).get("agent_id", "")
    totals = sm.get("totals") or {}
    first_ts = (totals.get("first_ts") or "")[:10]
    last_ts = (totals.get("last_ts") or "")[:10]
    print("=== %s (%s) · %d turns · %s → %s ===" % (
        agent_name, agent_id, len(turns), first_ts, last_ts,
    ))
    print()

    for t in turns:
        idx = (t.get("idx") or 1) - 1  # 0-based Q0/A0 per user's format
        ts = (t.get("ts") or "")[:16].replace("T", " ")
        line_no = t.get("line") or 0

        # Find range of this turn in the jsonl
        next_line = None
        for nt in turns:
            if nt.get("line", 0) > line_no:
                next_line = nt["line"]
                break
        end = (next_line - 1) if next_line else len(lines)

        # Walk records in source order, label as Q then A
        printed_q = False
        a_header_printed = False
        for i in range(line_no - 1, min(end, len(lines))):
            try:
                o = _json.loads(lines[i])
            except Exception:
                continue
            ttype = o.get("type", "")
            msg = o.get("message") if isinstance(o.get("message"), dict) else {}

            if ttype == "user" and not o.get("isMeta") and msg.get("role") == "user":
                content = msg.get("content")
                # Skip tool_result synthetic user turns inside this span
                if isinstance(content, list) and all(
                    isinstance(c, dict) and c.get("type") == "tool_result"
                    for c in content
                ):
                    continue
                if printed_q:
                    continue  # only one Q per turn
                text = content if isinstance(content, str) else ""
                if not text and isinstance(content, list):
                    for c in content:
                        if isinstance(c, dict) and c.get("type") == "text":
                            text = c.get("text", "")
                            break
                stripped = text.lstrip()
                if stripped.startswith("<local-command-") or stripped.startswith("<command-"):
                    continue
                print("## Q%d  %s  L%d" % (idx, ts, i + 1))
                print(text.rstrip())
                print()
                printed_q = True

            elif ttype == "assistant":
                content = msg.get("content", [])
                if not isinstance(content, list):
                    continue
                rec_ts = (o.get("timestamp")
                          or (msg.get("timestamp") if isinstance(msg, dict) else "")
                          or "")[:19].replace("T", " ")
                if not a_header_printed:
                    print("## A%d  %s" % (idx, rec_ts))
                    a_header_printed = True
                # Emit content items in source order so text and tool calls
                # interleave the way Claude actually produced them.
                for c in content:
                    if not isinstance(c, dict):
                        continue
                    ct = c.get("type")
                    if ct == "text":
                        txt = c.get("text") or ""
                        if txt.strip():
                            print(txt.rstrip())
                            print()
                    elif ct == "tool_use":
                        name = c.get("name", "?")
                        inp = c.get("input") or {}
                        target = _short_target(name, inp)
                        tuid = c.get("id")
                        ok, err = tool_status.get(tuid or "", (None, None))
                        marker = "✗" if err else "▸"
                        print("  %s %s(%s)" % (
                            marker, name, _trunc(str(target), 120),
                        ))
                        if err:
                            print("      └─ %s" % _trunc(err, 120))

        # Spacer between turns
        print()


def _json_dump(obj):
    import json as _json
    return _json.dumps(obj, indent=2, default=str)


def cmd_archive_dispatch(args):
    """Entry point for the `camc archive …` multiplexer."""
    sub = getattr(args, "archive_cmd", None)
    if sub == "list":
        cmd_archive_list(args)
    elif sub == "info":
        cmd_archive_info(args)
    elif sub == "summary":
        cmd_archive_summary(args)
    elif sub == "show":
        cmd_archive_show(args)
    elif sub == "create":
        cmd_archive(args)
    else:
        sys.stderr.write(
            "Usage:\n"
            "  camc archive <id|name>             create an archive\n"
            "  camc archive list                  list all archives\n"
            "  camc archive info <id|name>        header + last assistant text\n"
            "  camc archive summary <id|name>     per-prompt table\n"
            "  camc archive show <id|name>        dump full conversation (Q/A order)\n"
        )
        sys.exit(1)


def cmd_rm(args):
    """Remove an agent record, tear down tmux, delete the socket.

    Archive is opt-in via --archive. The default is OFF because workflows
    tend to spawn many short-lived agents and auto-archiving every one
    produces a lot of tarball noise. For agents you care about, either
    pass --archive, or run `camc archive <id>` explicitly before rm.
    --kill is a deprecated no-op: tmux is always killed on rm.
    """
    store = AgentStore()
    a = store.get(args.id)
    if not a:
        sys.stderr.write("Error: agent '%s' not found\n" % args.id); sys.exit(1)
    # Archive first, while the record + logs + (maybe) tmux are still alive.
    # Failing to archive should not block the rm — print a warning and carry on.
    if getattr(args, "archive", False):
        try:
            archive_args = argparse.Namespace(
                id=a["id"], output=None, session_id=None,
            )
            cmd_archive(archive_args)
        except SystemExit:
            print_warning("Archive step failed; proceeding with rm anyway.")
        except Exception as e:
            print_warning("Archive step raised %s; proceeding with rm anyway." % e)
    _kill_monitor(a)
    _stop_agent_api_proxy(a, cleanup_home=False)
    session = _sf(a, "tmux_session")
    if session:
        tmux_kill_session(session)
    if session and tmux_session_exists(session):
        print_warning("tmux session is still alive; preserving agent record and runtime overlay")
        return
    # Strip the system_prompt block we injected at run-time, if any.
    task_rec = a.get("task") or {}
    sp_file_path = task_rec.get("system_prompt_file") or ""
    if sp_file_path:
        try:
            if strip_block(sp_file_path, a["id"]):
                print_info("System prompt block removed from %s" % sp_file_path)
        except Exception as e:
            print_warning("Failed to strip system prompt block: %s" % e)
    if session:
        # tmux usually removes its socket when the server exits, but on some
        # filesystems (NFS) the file lingers. Unlink explicitly — but only
        # after confirming no tmux server is still bound to that path. If
        # kill didn't actually take (permissions, stuck server), leaving
        # the socket is safer than orphaning a zombie.
        from camc_pkg.transport import _tmux_server_pid_for_socket
        sock_path = _find_tmux_socket(session)
        if sock_path:
            pid = _tmux_server_pid_for_socket(sock_path)
            if pid:
                log.warning(
                    "rm %s: tmux server pid=%d still bound to %s; "
                    "leaving socket (kill %d manually to free)",
                    a["id"], pid, sock_path, pid)
            else:
                try:
                    os.unlink(sock_path)
                except OSError:
                    pass
    # Owned overlays can contain files still open by the tool. Reclaim them
    # only after the tmux/tool process is gone; shared host-local targets are
    # deliberately retained for other agents on this host.
    _cleanup_agent_runtime_overlay(a)
    _remove_launch_request(a["id"])
    store.remove(a["id"])
    print("Removed agent %s" % a["id"])


def cmd_prune(args):
    """Drift-fix by default; --orphans also deletes orphan records + files.

    Default: preserve recorded tool states, including retained empty shells.
    Nothing is deleted.

    --orphans: additionally delete records whose tmux session is dead
    (delegates to cmd_rm for consistent cleanup: kill_monitor, unlink
    socket with zombie guard, remove record). Also sweeps stale files
    (monitor-<id>.log/.stderr, <id>.pid, dangling cam-*.sock) whose
    agent ID or session name isn't in agents.json.

    --dry-run: print actions without touching anything. Composable with
    --orphans.

    Note: this command does NOT kill tmux servers that aren't in
    agents.json (the old "zombie" case). Pattern-match killing of
    cam-* processes is too risky. The unlink guards in cmd_rm and
    cmd_heal prevent new zombies; clean up residual ones manually.
    """
    do_orphans = getattr(args, "orphans", False)
    dry = getattr(args, "dry_run", False)

    store = AgentStore()
    agents = store.list()

    orphan_removed = 0
    files_cleaned = 0

    known_ids = set()
    known_sessions = set()

    for a in agents:
        known_ids.add(a["id"])
        s = _sf(a, "tmux_session")
        if s:
            known_sessions.add(s)

        if a.get("status") == "alive":
            continue
        session = _sf(a, "tmux_session")
        alive = bool(session and tmux_session_exists(session))
        if alive:
            continue  # A retained tmux shell does not revive a stopped tool.
        if do_orphans:
            if dry:
                print("would remove orphan record %s (tmux dead)" % a["id"])
            else:
                try:
                    cmd_rm(argparse.Namespace(id=a["id"], archive=False))
                except SystemExit:
                    pass
            orphan_removed += 1

    if do_orphans:
        # Stale file sweep: monitor logs/stderr, pid files, unreferenced sockets.
        for base in (LOGS_DIR, PIDS_DIR):
            if not os.path.isdir(base):
                continue
            for fname in os.listdir(base):
                aid = None
                if fname.startswith("monitor-") and (
                        fname.endswith(".log") or fname.endswith(".stderr")):
                    aid = fname[len("monitor-"):].rsplit(".", 1)[0]
                elif fname.endswith(".pid"):
                    aid = fname[:-4]
                if aid and aid not in known_ids:
                    p = os.path.join(base, fname)
                    if dry:
                        print("would remove stale %s" % p)
                    else:
                        try:
                            os.unlink(p)
                        except OSError:
                            pass
                    files_cleaned += 1

        if os.path.isdir(SOCKETS_DIR):
            for fname in os.listdir(SOCKETS_DIR):
                if not fname.endswith(".sock"):
                    continue
                sess = fname[:-5]
                if sess in known_sessions:
                    continue
                sock_path = os.path.join(SOCKETS_DIR, fname)
                # Don't unlink if a tmux server is still bound to it.
                from camc_pkg.transport import _tmux_server_pid_for_socket
                if _tmux_server_pid_for_socket(sock_path):
                    continue
                if dry:
                    print("would remove stale socket %s" % sock_path)
                else:
                    try:
                        os.unlink(sock_path)
                    except OSError:
                        pass
                files_cleaned += 1

    parts = []
    if do_orphans:
        parts.append("removed %d orphan%s" % (
            orphan_removed, "s" if orphan_removed != 1 else ""))
        parts.append("cleaned %d stale file%s" % (
            files_cleaned, "s" if files_cleaned != 1 else ""))
    if not parts:
        parts.append("nothing to do")
    prefix = "[dry-run] " if dry else ""
    print(prefix + "; ".join(parts))


def _find_session_in_use(session_id):
    """Return PIDs of any running claude process that has session_id as an arg.

    Used to prevent resuming a Claude session that another process still owns —
    two writers on the same .jsonl session file will corrupt it.

    Match is strict: session_id must appear as a standalone argv entry (i.e.
    the value side of `--session-id SID` / `--resume SID`), not as a substring.
    This avoids false positives on shell wrappers that source files under
    ~/.claude/ or happen to have the SID embedded in a larger eval string.
    """
    pids = []
    if not session_id:
        return pids
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open("/proc/%s/cmdline" % entry, "rb") as f:
                    raw = f.read().decode("utf-8", errors="replace")
            except (OSError, IOError):
                continue
            parts = [p for p in raw.split("\x00") if p]
            if not parts:
                continue
            # Session ID must be a standalone argv entry (the value of
            # --session-id or --resume), not a substring of a larger arg.
            if session_id not in parts:
                continue
            # And argv[0] must actually look like a claude launch — either
            # the binary basename is "claude", or it's a node/python wrapper
            # whose argv[1] ends in "claude".
            exe_base = os.path.basename(parts[0]).lower()
            looks_like_claude = (
                exe_base == "claude"
                or (len(parts) > 1 and os.path.basename(parts[1]).lower().endswith("claude"))
            )
            if not looks_like_claude:
                continue
            try:
                pids.append(int(entry))
            except ValueError:
                pass
    except OSError:
        pass
    return pids


_UUID_RE_STR = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_CODEX_ROLLOUT_RE = re.compile(
    r"^rollout-.+-(%s)\.jsonl$" % _UUID_RE_STR,
)
_CODEX_BIND_ATTEMPTS = 120  # 30 seconds at the fixed 250 ms poll interval


def _proc_env(pid):
    """Return a process environment mapping, or an empty mapping on failure."""
    if not pid:
        return {}
    try:
        with open("/proc/%s/environ" % pid, "rb") as f:
            entries = f.read().split(b"\0")
    except OSError:
        return {}
    env = {}
    for entry in entries:
        try:
            key, value = entry.decode("utf-8", errors="surrogateescape").split("=", 1)
        except ValueError:
            continue
        env[key] = value
    return env


def _parse_iso_timestamp(value):
    """Parse an ISO-8601 timestamp to UTC, returning None for malformed input."""
    if not isinstance(value, str) or not value:
        return None
    try:
        from datetime import datetime, timezone
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+0000"
        else:
            text = re.sub(r"([+-]\d\d):(\d\d)$", r"\1\2", text)
        text = re.sub(r"(\.\d{6})\d+(?=[+-]\d{4}$)", r"\1", text)
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
            try:
                return datetime.strptime(text, fmt).astimezone(timezone.utc)
            except ValueError:
                pass
        return None
    except (TypeError, ValueError):
        return None


def _codex_rollout_metadata(path, expected_workdir, expected_id=None,
                            started_at=None):
    """Return a validated Codex rollout UUID, or None without guessing.

    The caller is responsible for proving process ownership of ``path``.  This
    helper only validates the filename and first ``session_meta`` record.
    """
    match = _CODEX_ROLLOUT_RE.match(os.path.basename(path))
    if not match:
        return None
    file_id = match.group(1)
    if expected_id and file_id != expected_id:
        return None
    try:
        with open(path, "rb") as f:
            first = f.readline()
        record = json.loads(first.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, TypeError):
        return None
    payload = record.get("payload") if isinstance(record, dict) else None
    if record.get("type") != "session_meta" or not isinstance(payload, dict):
        return None
    if payload.get("session_id") != file_id:
        return None
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or os.path.realpath(cwd) != os.path.realpath(expected_workdir):
        return None
    if started_at:
        created = _parse_iso_timestamp(payload.get("timestamp") or record.get("timestamp"))
        started = _parse_iso_timestamp(started_at)
        if not created or not started or created < started:
            return None
    return file_id


def _validated_codex_rollout(pid, workdir, started_at):
    """Return ``(session_id, path)`` for one rollout opened by this PID.

    This deliberately does not search Codex's session directory: an open file
    descriptor is the process-level evidence that prevents same-workdir or
    concurrent-launch sessions from being confused with this agent.
    """
    if not pid or not workdir:
        return None
    env = _proc_env(pid)
    home = env.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    sessions_root = os.path.realpath(os.path.join(home, "sessions"))
    fd_dir = "/proc/%s/fd" % pid
    candidates = set()
    try:
        fds = os.listdir(fd_dir)
    except OSError:
        return None
    for fd in fds:
        try:
            target = os.readlink(os.path.join(fd_dir, fd))
        except OSError:
            continue
        if target.endswith(" (deleted)"):
            continue
        path = os.path.realpath(target)
        try:
            if os.path.commonpath((sessions_root, path)) != sessions_root:
                continue
        except ValueError:
            continue
        session_id = _codex_rollout_metadata(path, workdir, started_at=started_at)
        if session_id:
            candidates.add((session_id, path))
    if len(candidates) != 1:
        return None
    return next(iter(candidates))


def _proc_children(pid):
    """Return direct child PIDs using the host's process table."""
    try:
        proc = subprocess.run(
            ["pgrep", "-P", str(pid)], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode not in (0, 1):
        return []
    out = []
    for value in proc.stdout.decode("ascii", errors="ignore").split():
        try:
            out.append(int(value))
        except ValueError:
            pass
    return out


def _is_codex_process(pid):
    """Return whether the executable/wrapper argv identifies Codex."""
    try:
        with open("/proc/%s/cmdline" % pid, "rb") as f:
            argv = [part.decode("utf-8", errors="replace")
                    for part in f.read().split(b"\0") if part]
    except OSError:
        return False
    return any("codex" in os.path.basename(part).lower() for part in argv[:3])


def _find_codex_pids_for_session(session):
    """Return Codex PIDs descended from this exact tmux pane, if any."""
    if not session:
        return []
    socket = _find_tmux_socket(session)
    if not socket:
        return []
    try:
        from camc_pkg.transport import _tmux_bin_for_session
        tmux = _tmux_bin_for_session(session) or "tmux"
        rc, out = _run(
            [tmux, "-u", "-S", socket, "list-panes", "-t", session,
             "-F", "#{pane_pid}"],
            timeout=5,
        )
    except Exception:
        return []
    if rc != 0:
        return []
    pending = []
    for value in (out or "").split():
        try:
            pending.append((int(value), 0))
        except ValueError:
            pass
    seen, codex_pids = set(), []
    while pending and len(seen) < 64:
        pid, depth = pending.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        if _is_codex_process(pid):
            codex_pids.append(pid)
        if depth < 8:
            pending.extend((child, depth + 1) for child in _proc_children(pid))
    return codex_pids


def _bind_codex_session_once(agent_id, tmux_session, workdir, started_at,
                              store=None):
    """Bind one Codex agent only when PID-level evidence is unique.

    The second record read makes a delayed binder harmless if the agent was
    removed or replaced while its process tree was being inspected.
    """
    store = store or AgentStore()
    agent = store.get(agent_id)
    if not agent or _tf(agent.get("task", {}), "tool") != "codex":
        return False
    if (_sf(agent, "tmux_session") != tmux_session
            or _sf(agent, "context_path") != workdir
            or _sf(agent, "started_at") != started_at):
        return False
    candidates = set()
    for pid in _find_codex_pids_for_session(tmux_session):
        found = _validated_codex_rollout(pid, workdir, started_at)
        if found:
            candidates.add(found)
    if len(candidates) != 1:
        return False
    session_id, session_path = next(iter(candidates))
    current = store.get(agent_id)
    if (not current or _tf(current.get("task", {}), "tool") != "codex"
            or _sf(current, "tmux_session") != tmux_session
            or _sf(current, "context_path") != workdir
            or _sf(current, "started_at") != started_at):
        return False
    store.update(agent_id, session_id=session_id, session_path=session_path,
                 session_binding="bound")
    return True


def _run_codex_session_binder(agent_id, tmux_session, workdir, started_at):
    """Bounded detached worker for a newly created Codex agent."""
    store = AgentStore()
    for attempt in range(_CODEX_BIND_ATTEMPTS):
        if _bind_codex_session_once(agent_id, tmux_session, workdir,
                                    started_at, store=store):
            return 0
        if attempt < _CODEX_BIND_ATTEMPTS - 1:
            time.sleep(0.25)
    current = store.get(agent_id)
    if (current and _tf(current.get("task", {}), "tool") == "codex"
            and _sf(current, "tmux_session") == tmux_session
            and _sf(current, "context_path") == workdir
            and _sf(current, "started_at") == started_at
            and not current.get("session_id")):
        store.update(agent_id, session_binding="unavailable")
    return 1


def _spawn_codex_session_binder(agent_id, tmux_session, workdir, started_at):
    """Start a one-shot binder without adding launch-path latency."""
    command = ([sys.executable, _CAMC_SCRIPT]
               if _CAMC_SCRIPT and os.path.basename(_CAMC_SCRIPT) != "__main__.py"
               else [sys.executable, "-m", "camc_pkg"])
    try:
        subprocess.Popen(
            command + ["_bind_codex_session", agent_id, tmux_session,
                       workdir, started_at],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True,
        )
    except OSError as e:
        log.warning("Codex session binder could not start for %s: %s", agent_id, e)


def _extract_session_from_cmdline(claude_pid):
    """Layer 1a: read --session-id / --resume argument from Claude's cmdline.

    Most reliable per-process signal — cmdline is set at exec time and cannot
    change. camc always passes one of these flags to Claude, so any Claude
    process we manage will expose its session UUID here.
    Returns UUID string or None.
    """
    import re
    if not claude_pid:
        return None
    try:
        with open("/proc/%s/cmdline" % claude_pid, "rb") as f:
            raw = f.read().decode("utf-8", errors="replace")
    except (OSError, IOError):
        return None
    parts = [p for p in raw.split("\x00") if p]
    pat = re.compile(r"^" + _UUID_RE_STR + r"$")
    for i, p in enumerate(parts):
        # `--session-id=UUID` / `--resume=UUID`
        if p.startswith("--session-id=") or p.startswith("--resume="):
            val = p.split("=", 1)[1]
            if pat.match(val):
                return val
        # `--session-id UUID` / `--resume UUID`
        if p in ("--session-id", "--resume") and i + 1 < len(parts):
            val = parts[i + 1]
            if pat.match(val):
                return val
    return None


def _extract_session_from_fd(claude_pid):
    """Layer 1b: read Claude's open file descriptors for a session UUID.

    Claude Code v2.1.114+ keeps ~/.claude/tasks/<uuid>/.lock open. Extract the
    uuid from any fd target matching that pattern. Linux-only (/proc/*/fd).
    Returns UUID string or None.
    """
    import re
    if not claude_pid:
        return None
    fd_dir = "/proc/%s/fd" % claude_pid
    try:
        entries = os.listdir(fd_dir)
    except OSError:
        return None
    pat = re.compile(r"\.claude/tasks/(" + _UUID_RE_STR + r")")
    for fd in entries:
        try:
            target = os.readlink(os.path.join(fd_dir, fd))
        except OSError:
            continue
        m = pat.search(target)
        if m:
            return m.group(1)
    return None


def _project_dirs_for_workdir(workdir):
    """Candidate ~/.claude/projects/<encoded>/ dirs for a given workdir.

    Claude's canonical encoding replaces every '/', '.', and '_' with '-'
    (e.g. /workspace/user/test → -home-scratch-user-gpu-1-test).
    Older sessions used more conservative encodings that kept dots and/or
    underscores, so we also try those variants so heal/archive can find
    pre-existing project dirs.
    """
    wd = workdir.strip("/")
    # Ordered from most-aggressive (current) to most-conservative (legacy).
    variants = [
        wd.replace("/", "-").replace(".", "-").replace("_", "-"),  # canonical
        wd.replace("/", "-").replace(".", "-"),                    # dots only
        wd.replace("/", "-"),                                      # dashes only
    ]
    base = os.path.join(os.path.expanduser("~"), ".claude", "projects")
    seen, out = set(), []
    for enc in variants:
        path = os.path.join(base, "-" + enc)
        if path not in seen:
            seen.add(path)
            out.append(path)
    return out


def _get_tmux_pane_cwd(session):
    """Return the live working directory of the tmux pane, or None.

    Agents often `cd` during execution, so the pane's current path diverges
    from the context_path recorded when the agent was created. This live
    value is what Claude uses to pick its ~/.claude/projects/<enc>/ dir.
    """
    if not session:
        return None
    sock = _find_tmux_socket(session)
    if not sock:
        return None
    try:
        rc, out = _run(
            ["tmux", "-S", sock, "display-message", "-t", session,
             "-p", "#{pane_current_path}"],
            timeout=5,
        )
    except Exception:
        return None
    if rc != 0:
        return None
    cwd = (out or "").strip()
    return cwd or None


def _extract_session_from_project_dir(workdir):
    """Layer 2: most-recently-modified <uuid>/ subdir under the project dir.

    Each live Claude session creates ~/.claude/projects/<enc>/<uuid>/ (with
    subagents/, tool-results/). Returns newest UUID or None.
    """
    import re
    pat = re.compile(r"^" + _UUID_RE_STR + r"$")
    best = None  # (mtime, uuid)
    for proj_dir in _project_dirs_for_workdir(workdir):
        if not os.path.isdir(proj_dir):
            continue
        try:
            entries = os.listdir(proj_dir)
        except OSError:
            continue
        for entry in entries:
            if entry == "memory" or not pat.match(entry):
                continue
            full = os.path.join(proj_dir, entry)
            if not os.path.isdir(full):
                continue
            try:
                mtime = os.path.getmtime(full)
            except OSError:
                continue
            if best is None or mtime > best[0]:
                best = (mtime, entry)
    return best[1] if best else None


def _extract_session_from_jsonl(workdir):
    """Layer 3: newest .jsonl file under the project dir (legacy fallback)."""
    best = None  # (mtime, uuid)
    for proj_dir in _project_dirs_for_workdir(workdir):
        if not os.path.isdir(proj_dir):
            continue
        try:
            entries = os.listdir(proj_dir)
        except OSError:
            continue
        for f in entries:
            if not f.endswith(".jsonl"):
                continue
            full = os.path.join(proj_dir, f)
            try:
                mtime = os.path.getmtime(full)
            except OSError:
                continue
            uid = f[:-6]  # strip .jsonl
            if best is None or mtime > best[0]:
                best = (mtime, uid)
    return best[1] if best else None


def _find_session_id_pid(claude_pid):
    """Return a PID-authoritative session UUID, or None.

    Only uses signals that identify *this specific* Claude process — cmdline
    args and open fds. Never falls back to workdir-based guessing (which
    collides when multiple agents share a cwd). Use this when the alternative
    to "no answer" is "potentially wrong answer" — e.g. backfilling session
    IDs for many agents in heal.
    """
    if not claude_pid:
        return None
    return (
        _extract_session_from_cmdline(claude_pid)
        or _extract_session_from_fd(claude_pid)
    )


def _find_session_id(agent_id, claude_pid, workdir=None, tmux_session=None):
    """Find the Claude session UUID for an adopted/resumed agent.

    Layered fallback. PID-based signals come first (authoritative for the
    specific Claude process). Workdir-based signals are attempted last and
    should be treated as best-effort guesses — two agents sharing a workdir
    will appear identical to these layers.

      1a. /proc/<pid>/cmdline — --session-id / --resume arg
      1b. /proc/<pid>/fd — ~/.claude/tasks/<uuid>/.lock
      2.  ~/.claude/projects/<enc>/<uuid>/ subdirectory (newest mtime)
      3.  ~/.claude/projects/<enc>/<uuid>.jsonl (newest mtime)
      4.  synthesize deterministic UUID from agent_id
    """
    sid = _find_session_id_pid(claude_pid)
    if sid:
        return sid

    # Gather candidate workdirs. Pane CWD is tried first because Claude
    # often cd's into a sub-project after launch and writes its session file
    # under the *new* workdir's project dir, not the one we recorded.
    workdirs = []
    pane_cwd = _get_tmux_pane_cwd(tmux_session) if tmux_session else None
    if pane_cwd:
        workdirs.append(pane_cwd)
    if workdir and workdir not in workdirs:
        workdirs.append(workdir)

    # Layer 2: project subdir
    for wd in workdirs:
        sid = _extract_session_from_project_dir(wd)
        if sid:
            return sid

    # Layer 3: jsonl
    for wd in workdirs:
        sid = _extract_session_from_jsonl(wd)
        if sid:
            return sid

    # Layer 4: synthetic last resort
    if agent_id:
        return "%s-0000-0000-0000-000000000000" % agent_id
    return None


def _find_claude_pid(session):
    """Find the Claude process PID inside a tmux session. Returns int or None."""
    sock = _find_tmux_socket(session)
    if not sock:
        return None
    try:
        rc, out = _run(["tmux", "-S", sock, "list-panes", "-t", session, "-F", "#{pane_pid}"])
        if rc != 0 or not out.strip():
            return None
        pane_pid = out.strip()
        result = subprocess.run(
            ["pgrep", "-P", pane_pid], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=3)
        for child in result.stdout.decode().split():
            child = child.strip()
            if not child:
                continue
            try:
                with open("/proc/%s/comm" % child) as f:
                    if "claude" in f.read().lower():
                        return int(child)
            except Exception:
                pass
    except Exception:
        pass
    return None


def graceful_exit(session, timeout=15, tool="claude"):
    """Safely exit a supported coding agent in a tmux session.

    Sequence:
      1. Esc x3 (interrupt sub-agents / tool calls)
      2. Ctrl+C (interrupt generating response)
      3. Wait, verify idle (❯ prompt on screen)
      4. /exit (clean exit)
      5. If still alive → kill Claude process (not tmux)
    Returns True if exited cleanly, False if had to kill process.
    Does NOT kill the tmux session. Does NOT touch agents.json.
    """
    # Step 1: Esc x3 — interrupt any sub-agent / tool call
    for _ in range(3):
        tmux_send_key(session, "Escape")
        time.sleep(0.5)

    # Step 2: Ctrl+C — interrupt generating response
    tmux_send_key(session, "C-c")
    time.sleep(2)

    # Step 3: Verify idle — check for ❯ prompt
    output = capture_tmux(session)
    lines = output.strip().splitlines() if output else []
    last_lines = "\n".join(lines[-5:]) if lines else ""
    if "❯" not in last_lines:
        # Not idle yet, wait a bit more
        time.sleep(3)

    def agent_pids():
        if tool == "codex":
            return _find_codex_pids_for_session(session)
        pid = _find_claude_pid(session)
        return [pid] if pid else []

    # Step 4: /exit
    tmux_send_input(session, "/exit", send_enter=True)
    for _ in range(10):
        time.sleep(1)
        if not agent_pids():
            return True

    # Step 5: Kill agent processes (not tmux)
    pids = agent_pids()
    if pids:
        try:
            for pid in pids:
                os.kill(pid, 9)
            time.sleep(1)
        except Exception:
            pass
        if not agent_pids():
            return False  # killed, not clean exit

    return False


def _reboot_agent_reference(args):
    """Infer only the verified current agent; never choose a recent record."""
    ref = getattr(args, "id", None)
    if ref:
        return ref
    identity = _msg_sender_identity(tmux_only=bool(
        os.environ.get("TMUX") or os.environ.get("TMUX_PANE")))
    agent = AgentStore().get(identity["sender_id"]) if identity else None
    if not agent:
        print_error("Cannot identify the current agent; specify its ID or NODE:ID")
        raise SystemExit(2)
    host = agent.get("hostname")
    ref = ("%s:%s" % (host.split(".", 1)[0], agent["id"]) if host and
           not _is_same_host(host, _sock.gethostname()) else agent["id"])
    args.id = ref
    return ref


def _queue_self_reboot(args, agent):
    if (getattr(args, "_reboot_detached", False) or
            not (os.environ.get("TMUX") or os.environ.get("TMUX_PANE") or
                 (os.environ.get("CAMC_AGENT_ID") and os.environ.get("CAMC_AGENT_LAUNCH_ID")))):
        return False
    identity = _msg_sender_identity(tmux_only=bool(
        os.environ.get("TMUX") or os.environ.get("TMUX_PANE")))
    if not identity or identity.get("sender_id") != agent["id"]:
        return False
    # Killing our own pane also kills this CLI. A detached worker must own
    # the complete restart; pass options over a pipe, never in process argv.
    os.makedirs(LOGS_DIR, mode=0o700, exist_ok=True)
    path = os.path.join(LOGS_DIR, "reboot-%s.log" % agent["id"])
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "ab") as log_file:
        proc = subprocess.Popen(
            _launch_worker_command(agent["id"])[:-2] + ["_reboot_worker"],
            stdin=subprocess.PIPE, stdout=log_file, stderr=subprocess.STDOUT,
            close_fds=True, start_new_session=True)
        with proc.stdin:
            values = dict(vars(args), _expected_reboot_launch_id=agent.get("launch_id"))
            proc.stdin.write(json.dumps(values).encode("utf-8"))
    print("Reboot queued for %s; logs: %s" % (agent["id"], path))
    return True


def _run_reboot_worker():
    values = json.loads(sys.stdin.read(1024 * 1024 + 1))
    args = argparse.Namespace(**values)
    args._reboot_detached = True
    cmd_migrate(args)
    return 0


def _restart_run_args(agent, args):
    """Rebuild a fresh launch from saved settings, shared by reboot and retry."""
    runtime = agent.get("runtime") or {}
    custom = runtime.get("custom_launch") or {}
    launcher = getattr(args, "tool_launcher", None)
    if launcher is None:
        launcher = custom.get("tool_launcher")
    if launcher is None:
        if runtime.get("launcher_mode") in ("auto", "manual", "none", "q16g", "q128g"):
            launcher = runtime["launcher_mode"]
        if runtime.get("launcher_mode") == "custom":
            print_error("reboot requires the custom --tool-launcher prefix again")
            raise SystemExit(2)
    try:
        if not named_tool_launcher(launcher):
            parse_tool_launcher(launcher)
    except ValueError as exc:
        print_error(str(exc))
        raise SystemExit(2)
    overrides = getattr(args, "tool_env", None) or []
    override_keys = {entry.split("=", 1)[0] for entry in overrides}
    tool_env = [entry for entry in custom.get("tool_env", [])
                if entry.split("=", 1)[0] not in override_keys] + overrides
    try:
        _apply_tool_env(argparse.Namespace(env={}, path=""), tool_env)
        tool_args = getattr(args, "tool_args", None)
        if tool_args is None:
            saved_args = custom.get("tool_args") or []
            tool_args = ([" ".join(shlex.quote(arg) for arg in saved_args)]
                         if saved_args or custom.get("tool_args_explicit") else None)
        _parse_tool_args(tool_args)
    except ValueError as exc:
        print_error(str(exc))
        raise SystemExit(2)
    supplied = {entry.split("=", 1)[0] for entry in tool_env if "=" in entry}
    if set(custom.get("tool_env_keys") or []) - supplied:
        print_error("reboot requires the original --tool-env overrides again (values are not stored)")
        raise SystemExit(2)
    tool = _tf(agent, "requested_tool") or _tf(agent, "tool", "codex")
    api_name = getattr(args, "api", None)
    if getattr(args, "no_default_api", False):
        if api_name is not None:
            print_error("Use --api or --no-default-api, not both")
            raise SystemExit(2)
    elif api_name is None:
        api_name = (agent.get("api") or {}).get("name")
    saved_api = agent.get("api") or {}
    saved_proxy = custom.get("proxy", saved_api.get("mode") == "proxy" or bool(
        saved_api.get("proxy_port") or saved_api.get("proxy_location")))
    proxy = getattr(args, "proxy", None)
    if proxy is None:
        proxy = saved_proxy
    return argparse.Namespace(
        tool=tool, path=_sf(agent, "context_path") or os.getcwd(),
        name=_tf(agent, "name") or agent["id"], prompt="",
        tag=_tf(agent, "tags") or [], tool_launcher=launcher,
        autorun=(custom.get("autorun") if getattr(args, "autorun", None) is None
                 else args.autorun),
        tool_dir=getattr(args, "tool_dir", None) or custom.get("tool_dir") or None,
        tool_env=tool_env, tool_args=tool_args,
        use_env_tool=(custom.get("use_env_tool", False)
                      if getattr(args, "use_env_tool", None) is None else args.use_env_tool),
        isolate_tool_home=(runtime.get("storage") or {}).get("isolate_tool_home"),
        api=api_name, no_default_api=not bool(api_name),
        proxy=bool(api_name and proxy),
        system_prompt=_tf(agent, "system_prompt") or None,
        auto_exit=bool(_tf(agent, "auto_exit", False)),
        auto_exit_enable=bool(_tf(agent, "auto_exit_enable", False)),
        _reboot=True,
    )


def cmd_migrate(args):
    """Recreate this agent's tmux and start a fresh tool session with its ID."""
    store = AgentStore()
    agent = store.get(_reboot_agent_reference(args))
    if not agent:
        print_error("Agent '%s' not found" % args.id)
        raise SystemExit(1)
    if (hasattr(args, "_expected_reboot_launch_id") and
            agent.get("launch_id") != args._expected_reboot_launch_id):
        print_error("Agent launch changed before reboot; the newer launch was retained")
        raise SystemExit(2)
    if getattr(args, "to", None):
        print_error("Use --tool-launcher for remote reboot; --to is not supported")
        raise SystemExit(2)
    run_args = _restart_run_args(agent, args)
    if getattr(args, "api", None) is not None:
        # Reject an invalid profile/tool combination before destroying the
        # current session. The worker prepares a fresh direct/proxy connection.
        from camc_pkg.api_resolver import resolve_run_plan
        try:
            resolve_run_plan(run_args.tool, run_args.api, proxy=bool(run_args.proxy))
        except ValueError as exc:
            print_error(str(exc))
            raise SystemExit(2)
    if _queue_self_reboot(args, agent):
        return
    runtime = agent.get("runtime") or {}
    session = _sf(agent, "tmux_session")
    if session and tmux_session_exists(session):
        if not tmux_kill_session(session):
            print_error("Failed to destroy old tmux; reboot aborted")
            raise SystemExit(1)
        # kill-session is asynchronous. Wait for the old session to disappear
        # before creating the new one with the same name/socket.
        deadline = time.monotonic() + 3
        while tmux_session_exists(session):
            if time.monotonic() >= deadline:
                print_error("Old tmux is still alive; reboot aborted")
                raise SystemExit(1)
            time.sleep(.05)
    current = store.get(agent["id"]) or agent
    _kill_monitor(current)
    _stop_agent_api_proxy(current, cleanup_home=False)
    store.update(agent["id"], status="dead", state="stopped", pid=None,
                 runtime=dict(runtime, preparing=False))
    _remove_launch_request(agent["id"])
    cmd_run(run_args, agent_id=agent["id"])


def cmd_attach(args):
    store = AgentStore()
    agent_id = getattr(args, "id", None)
    if not agent_id:
        # No ID given — attach to most recent running agent
        agents = store.list()
        running = [a for a in agents if a.get("status") == "alive"]
        running.sort(key=lambda x: x.get("started_at", ""), reverse=True)
        if not running:
            sys.stderr.write("Error: no running agents\n"); sys.exit(1)
        a = running[0]
        print("Attaching to most recent: %s (%s)" % (_tf(a, "name") or a["id"], a["id"]))
    else:
        from camc_pkg.server_client import _cam_local_agent, cam_server_socket
        from camc_pkg.remote import ssh_attach, choose_attach_target
        try:
            if ':' in agent_id:
                a = store.get(agent_id)  # Preserve existing literal local names.
            else:
                try:
                    a = _cam_local_agent(store, agent_id)
                except ValueError as exc:
                    if not getattr(exc, 'candidates', None):
                        raise
                    a = store.get(choose_attach_target(exc.candidates)['agent_id'])
            if not a and (':' in agent_id or cam_server_socket()):
                ssh_attach(agent_id, getattr(args, 'client_config', None))
                return
        except (OSError, ValueError) as exc:
            print_error(str(exc))
            raise SystemExit(2)
        if not a:
            sys.stderr.write("Error: agent '%s' not found\n" % agent_id); sys.exit(1)
    session = _sf(a, "tmux_session")
    sock = _find_tmux_socket(session)
    # If the session is unreachable — socket missing, or socket present but
    # the tmux server behind it is dead — say so instead of handing a bare
    # `tmux attach` to the default socket (which just prints "no sessions"
    # with no hint why).
    if not tmux_session_exists(session):
        aid = a.get("id", "")
        reason = "stale tmux socket (server not running)" if sock \
            else "tmux session '%s' not found" % session
        sys.stderr.write(
            "Error: agent '%s' — %s.\n"
            "  Run 'camc heal' to clean up, or 'camc rm %s' to remove the record.\n"
            % (aid, reason, aid))
        sys.exit(1)
    if sock:
        # Attach with the SAME binary that started the server (record →
        # /proc/exe → env). A bare PATH tmux mismatches on upgraded
        # boxes — e.g. after tmux 3.5a lands, attaching a 2.7 server
        # with a 3.5a client fails the protocol handshake.
        try:
            from camc_pkg.transport import _tmux_bin_for_session
            tmux_bin = _tmux_bin_for_session(session) or "tmux"
        except Exception:
            tmux_bin = "tmux"
        os.execvp(tmux_bin, [tmux_bin, "-u", "-S", sock, "attach", "-t", session])
    else:
        os.execvp("tmux", ["tmux", "attach", "-t", session])


def cmd_status(args):
    """Show detailed agent status / machine-readable JSON status."""
    store = AgentStore()
    filter_id = getattr(args, "agent_id", None) or getattr(args, "id", None)
    agents = store.list()
    if filter_id:
        agents = [a for a in agents if a.get("id", "").startswith(filter_id)]

    req_hash = getattr(args, "hash", None)
    if req_hash:
        agents = [dict(a, launcher=launcher_status(a)) for a in agents]
        # Machine-readable mode with hash-based conditional response
        raw = json.dumps(agents, sort_keys=True)
        h = hashlib.md5(raw.encode()).hexdigest()[:8]
        if req_hash == h:
            print(json.dumps({"unchanged": True, "hash": h}))
        else:
            print(json.dumps({"agents": agents, "hash": h}))
        return

    if not agents:
        sys.stderr.write("Error: agent '%s' not found\n" % filter_id if filter_id else "No agents.\n")
        sys.exit(1 if filter_id else 0)

    # Single agent detail view (like cam status)
    if filter_id and len(agents) == 1:
        a = agents[0]
        if _want_json(args):
            print(json.dumps(dict(_agent_to_cam_json(a), launcher=launcher_status(a)), indent=2))
            return
        prompt = _tf(a, "prompt") or ""
        prompt_display = prompt[:80] + "..." if len(prompt) > 80 else prompt or "(interactive)"
        # Session ID info
        sid = a.get("session_id", "")
        session_file_info = None
        if sid:
            # Build session file path: ~/.claude/projects/<dir-slug>/<session>.jsonl
            ctx_path = _sf(a, "context_path", "")
            if ctx_path:
                slug = ctx_path.replace("/", "-").lstrip("-")
                sf_path = os.path.expanduser("~/.claude/projects/%s/%s.jsonl" % (slug, sid))
                if os.path.exists(sf_path):
                    sz = os.path.getsize(sf_path)
                    mtime = os.path.getmtime(sf_path)
                    session_file_info = "%s (%s, %s)" % (
                        sf_path, _fmt_size(sz), _time_ago(_iso_from_ts(mtime)))
                else:
                    session_file_info = "%s (not found)" % sf_path

        sp_text = _tf(a, "system_prompt") or ""
        sp_display = None
        if sp_text:
            sp_summary = sp_text.replace("\n", " ")
            sp_display = (sp_summary[:200] + "...") if len(sp_summary) > 200 else sp_summary
        launcher = launcher_status(a)
        pairs = [
            ("ID", a.get("id", "?")),
            ("Name", _tf(a, "name")),
            ("Tool", _tf(a, "tool", "?")),
            ("Status", a.get("status", "?")),
            ("State", a.get("state") or "-"),
            ("Phase", a.get("phase") or "-"),
            ("Launcher", launcher["mode"]),
            ("Launch via", launcher["transport"]),
            ("Node", launcher["launch_host"]),
            ("Exec host", launcher.get("host") or "unknown"),
            ("LSF job", launcher.get("job_id") or "-"),
            ("Allocation", ("new shell via qsub" if launcher.get("created") else "reused shell")
             if launcher.get("allocation") == "standalone-shell" else None),
            ("Queue", launcher.get("queue") or "-"),
            ("Virtual queue", launcher.get("virtual_queue") or "-"),
            ("Submit host", launcher.get("submit_host") or "unknown"),
            ("Service class", launcher.get("service_class") or "-"),
            ("Path", _sf(a, "context_path", "?")),
            ("Session", _sf(a, "tmux_session", "?")),
            ("Session ID", sid or None),
            ("Session File", session_file_info),
            ("Started", a.get("started_at") or "-"),
            ("Completed", a.get("completed_at")),
            ("Exit", a.get("exit_reason")),
            ("Prompt", prompt_display),
            ("System", sp_display),
            ("Auto-exit", "ON" if _tf(a, "auto_exit") else None),
        ]
        print_detail(pairs, title="Agent: %s" % a.get("id", "?"), border_style="green")
        return

    # Multiple agents — JSON dump
    if _want_json(args):
        print(json.dumps([dict(_agent_to_cam_json(a), launcher=launcher_status(a))
                          for a in agents], indent=2))
    else:
        agents = [dict(a, launcher=launcher_status(a)) for a in agents]
        raw = json.dumps(agents, sort_keys=True)
        h = hashlib.md5(raw.encode()).hexdigest()[:8]
        print(json.dumps({"agents": agents, "hash": h}))


def _find_monitor_pids(agent_id):
    """Enumerate local processes that look like ``camc _monitor <agent_id>``.

    Returns a list of ``(pid, etimes)`` tuples. ``etimes`` is the
    elapsed seconds since the process started (lower = newer); None if
    unavailable. Best-effort: returns ``[]`` on any subprocess / parse
    failure rather than raising. The current process is excluded so
    ``cmd_heal`` cannot mistake itself for a stale monitor.

    Matching uses ``_monitor <agent_id>`` as a token boundary to avoid
    false positives from agent ids that share a substring with another
    id (8-hex ids are short and substring collisions, while rare, do
    happen).
    """
    if not agent_id:
        return []
    import re as _re
    pat = _re.compile(r"_monitor\s+%s(?:\b|$)" % _re.escape(agent_id))
    my_pid = os.getpid()

    def _parse_extended(text):
        out = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split(None, 2)
            if len(parts) < 3:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            try:
                et = int(parts[1])
            except ValueError:
                et = None
            cmd = parts[2]
            if "grep" in cmd:
                continue
            if pid == my_pid:
                continue
            if pat.search(cmd):
                out.append((pid, et))
        return out

    def _parse_aux(text):
        out = []
        for line in text.splitlines():
            if "grep" in line:
                continue
            if "_monitor" not in line or agent_id not in line:
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                pid = int(parts[1])
            except ValueError:
                continue
            if pid == my_pid:
                continue
            if pat.search(line):
                out.append((pid, None))
        return out

    try:
        text = subprocess.check_output(
            ["ps", "-eo", "pid=,etimes=,command="],
            stderr=subprocess.DEVNULL).decode("utf-8", errors="replace")
        return _parse_extended(text)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        text = subprocess.check_output(
            ["ps", "aux"], stderr=subprocess.DEVNULL).decode(
                "utf-8", errors="replace")
        return _parse_aux(text)
    except (OSError, subprocess.SubprocessError):
        return []


def _cleanup_duplicate_monitors(agent_id, record_pid, pidfile_pid,
                                 _find=None, _kill=None):
    """If multiple local monitor processes exist for ``agent_id``, keep
    exactly one and SIGTERM the older extras.

    Keeper preference (first match wins):
      1. ``record_pid`` (agent record) if among the live monitor pids.
      2. ``pidfile_pid`` (``~/.cam/pids/<id>.pid`` etc.) if among them.
      3. Newest monitor — smallest ``etimes``. When ``etimes`` is
         unavailable we fall back to the highest PID (a rough proxy
         for "started most recently" within one PID cycle).

    Returns ``(kept_pid, killed_pids)``. With zero or one monitor the
    second element is ``[]``. ``_find`` / ``_kill`` are injectable for
    tests; defaults call this module's helpers / ``os.kill``.
    """
    find = _find or _find_monitor_pids
    kill = _kill or os.kill
    pids = find(agent_id)
    if not pids:
        return None, []
    if len(pids) == 1:
        return pids[0][0], []
    pid_set = set(p for p, _ in pids)
    keep = None
    if record_pid and record_pid in pid_set:
        keep = record_pid
    elif pidfile_pid and pidfile_pid in pid_set:
        keep = pidfile_pid
    else:
        # Sort: known etimes ascending (smaller = newer), unknown last.
        # PID descending tie-breaker. The chosen keeper is index 0.
        _SENTINEL = 10 ** 12
        def _key(item):
            p, et = item
            return ((et if et is not None else _SENTINEL), -p)
        keep = sorted(pids, key=_key)[0][0]
    killed = []
    for p, _ in pids:
        if p == keep:
            continue
        try:
            kill(p, 15)  # SIGTERM only — per spec
            killed.append(p)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    return keep, killed


def _kill_all_monitors():
    """Kill all monitor processes on this machine (old and new)."""
    killed = 0
    try:
        # Find all monitor processes: camc _monitor, cam-client.py _monitor_bg
        out = subprocess.check_output(
            ["ps", "aux"], stderr=subprocess.DEVNULL
        ).decode("utf-8", errors="replace")
        for line in out.splitlines():
            if ("_monitor" in line or "monitor_bg" in line) and "grep" not in line:
                parts = line.split()
                if len(parts) >= 2:
                    try:
                        pid = int(parts[1])
                        if pid != os.getpid():
                            os.kill(pid, 15)  # SIGTERM
                            killed += 1
                    except (ValueError, ProcessLookupError, PermissionError):
                        pass
    except Exception:
        pass
    return killed


def _monitor_pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False


def _restart_local_monitors():
    """Restart one verified local monitor at a time without duplicates."""
    store = AgentStore()
    hostname = _sock.gethostname()
    restarted = failed = skipped = 0
    for agent in store.list():
        aid = agent.get("id")
        session = _sf(agent, "tmux_session")
        if (agent.get("status") != "alive" or not aid or not session
                or (agent.get("runtime") or {}).get("preparing")
                or (agent.get("hostname")
                    and not _is_same_host(agent["hostname"], hostname))
                or not tmux_session_exists(session)):
            skipped += 1
            continue

        pids = [pid for pid, _ in _find_monitor_pids(aid)]
        record_pid = _sf(agent, "pid", None)
        if record_pid and record_pid not in pids and _monitor_pid_alive(record_pid):
            print("  %s: restart skipped (monitor PID %s not verified)" %
                  (aid, record_pid))
            failed += 1
            continue
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        deadline = time.time() + 3.0
        live = [pid for pid in pids if _monitor_pid_alive(pid)]
        while live and time.time() < deadline:
            time.sleep(0.05)
            live = [pid for pid in live if _monitor_pid_alive(pid)]
        for pid in live:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        kill_deadline = time.time() + 1.0
        while live and time.time() < kill_deadline:
            time.sleep(0.05)
            live = [pid for pid in live if _monitor_pid_alive(pid)]
        if live:
            print("  %s: restart failed (old monitor still alive)" % aid)
            failed += 1
            continue
        try:
            proc = subprocess.Popen(
                [sys.executable, _CAMC_SCRIPT, "_monitor", aid] if _CAMC_SCRIPT else [sys.executable, "-m", "camc_pkg", "_monitor", aid],
                stdout=subprocess.DEVNULL,
                stderr=open(os.path.join(LOGS_DIR, "monitor-%s.stderr" % aid), "a"),
                start_new_session=True)
            if not _monitor_pid_alive(proc.pid):
                raise RuntimeError("new monitor exited immediately")
            store.update(aid, pid=proc.pid)
            print("  %s: restarted monitor (PID %d)" % (aid, proc.pid))
            restarted += 1
        except Exception as e:
            print("  %s: restart failed: %s" % (aid, e))
            failed += 1
    return restarted, failed, skipped


def _live_tool_identity(pid, tool):
    """Return a PID/start-time identity only for an owned, live tool process."""
    try:
        root = "/proc/%d" % int(pid)
        if os.stat(root).st_uid != os.getuid():
            return None
        with open(root + "/stat") as stream:
            fields = stream.read().rsplit(")", 1)[1].split()
        if fields[0] in ("Z", "X"):
            return None
        with open(root + "/cmdline", "rb") as stream:
            argv = [p.decode("utf-8", errors="replace")
                    for p in stream.read().split(b"\0") if p]
        if not argv:
            return None
        names = {tool, "cursor-agent" if tool == "cursor" else tool}
        executable = os.path.basename(argv[0])
        if tool in ("sh", "bash", "tcsh", "csh", "zsh", "fish", "dash", "ksh"):
            executable = executable.lstrip("-")  # Login shells use argv[0] such as -bash.
        matched = executable in names
        # Inspect the script position, never arbitrary prompt/shell arguments.
        if len(argv) > 1 and (executable in ("node", "nodejs", "bun")
                              or executable.startswith("python")):
            script = argv[1]
            matched = os.path.basename(script) in names
            packages = {"codex": "@openai/codex/", "claude": "@anthropic-ai/claude-code/",
                        "cursor": "cursor-agent/", "pi": "pi-coding-agent/"}
            matched = matched or (packages.get(tool, "\0") in script
                                  and script.endswith((".js", ".mjs", ".cjs")))
        return (int(pid), fields[19]) if matched else None
    except (OSError, ValueError, IndexError):
        return None


def _find_live_agent_tool(agent):
    """Return (tool, identity), ('', empty-shell identity), or None (unknown)."""
    from camc_pkg.transport import _tmux_base
    session = _sf(agent, "tmux_session")
    tool = os.path.basename(_tf(agent, "requested_tool") or _tf(agent, "tool", ""))
    if not session or not tool:
        return None
    rc, output = _run(_tmux_base(session) + ["display-message", "-p", "-t",
                     session + ":0.0", "#{pane_pid} #{pane_dead}"], timeout=5)
    values = output.split()
    if rc or len(values) != 2 or values[1] != "0" or not values[0].isdigit():
        return None
    tools = list(dict.fromkeys([tool, "claude", "codex", "cursor", "pi", "devin"]))
    pending, seen, found = [int(values[0])], set(), []
    while pending and len(seen) < 128:
        pid = pending.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        for candidate in tools:
            identity = _live_tool_identity(pid, candidate)
            if identity:
                found.append((candidate, identity))
                break  # Do not mistake this tool's subagents/ACP worker for it.
        else:
            pending.extend(_proc_children(pid))
    if pending or len(found) > 1:
        return None  # Ambiguous/incomplete trees cannot change the registry.
    if found:
        return found[0]
    # Only a verified childless shell is evidence of an empty retained pane.
    # Failure to query processes, or a transport child, remains inconclusive.
    root = int(values[0])
    for shell in ("sh", "bash", "tcsh", "csh", "zsh", "fish", "dash"):
        identity = _live_tool_identity(root, shell)
        if identity:
            try:
                with open("/proc/%d/task/%d/children" % (root, root)) as stream:
                    if not stream.read().strip():
                        return "", (shell, identity)
            except OSError:
                pass
            break
    return None


def _heal_live_agent_states(store, hostname, dry_run=False):
    """Reconcile stale terminal/activity states using actual local tool evidence."""
    from camc_pkg.detection import is_ready_for_input
    from camc_pkg.transport import tmux_cursor_flag
    repaired = []
    for agent in store.list():
        host = agent.get("hostname")
        if host and not _is_same_host(host, hostname):
            continue
        if agent.get("phase") == "initializing":
            continue  # The launch worker/boot monitor still owns readiness.
        found = _find_live_agent_tool(agent)
        if not found:
            continue
        tool, identity = found
        empty = not tool
        previous_tool = os.path.basename(
            _tf(agent, "requested_tool") or _tf(agent, "tool", ""))
        tool_changed = bool(previous_tool and tool and previous_tool != tool)
        if empty:
            if agent.get("status") == "dead":
                continue
            tool, identity = identity
        session = _sf(agent, "tmux_session")
        status, state = ("dead", "failed") if empty else ("alive", "running")
        if not empty and tool in ("claude", "codex", "cursor", "pi", "devin"):
            config = _load_config(tool)
            output = capture_tmux(session, lines=128)
            tail = "\n".join(output.splitlines()[-5:])
            busy = config.busy_pattern and config.busy_pattern.search(tail)
            if not busy and is_ready_for_input(
                    output, config, cursor_flag=tmux_cursor_flag(session)):
                state = "idle"
        if ((agent.get("status"), agent.get("state"), agent.get("phase")) == (
                "alive", state, "started") and not agent.get("completed_at")
                and not agent.get("exit_reason") and not tool_changed):
            continue
        if dry_run:
            repaired.append(agent["id"])
            print("  %s: would repair to %s/%s (local process verified)" %
                  (agent["id"], status, state))
            continue
        changed = []
        def repair(records):
            for current in records:
                if current["id"] != agent["id"]:
                    continue
                # A concurrent stop/reboot wins over this delayed observation.
                keys = ("launch_id", "status", "state", "completed_at", "exit_reason",
                        "tmux_session", "started_at", "task", "tool", "requested_tool")
                if any(current.get(k) != agent.get(k) for k in keys):
                    break
                if _live_tool_identity(identity[0], tool) != identity:
                    break
                if tool_changed and _find_live_agent_tool(current) != (tool, identity):
                    break  # The process must still belong to this pane.
                if empty:
                    try:
                        with open("/proc/%d/task/%d/children" % (identity[0], identity[0])) as stream:
                            if stream.read().strip():
                                break
                    except OSError:
                        break
                if current.get("status") == "dead" and not tool_changed:
                    receipt = ((current.get("runtime") or {}).get("custom_launch") or {}).get("exit_status_path")
                    if receipt:
                        try:
                            os.unlink(receipt)  # A live tool disproves this old exit receipt.
                        except FileNotFoundError:
                            pass
                        except OSError:
                            break
                current.update(status=status, state=state, phase=None if empty else "started",
                               completed_at=_now_iso() if empty else None,
                               exit_reason="No tool process remains in pane 0 (heal)" if empty else None,
                               monitor_error=None)
                current["runtime"] = dict(current.get("runtime") or {}, preparing=False)
                if tool_changed:
                    runtime = current["runtime"]
                    old_custom = runtime.get("custom_launch") or {}
                    runtime["observed_tool"] = {
                        "tool": tool, "pid": identity[0], "start_time": identity[1],
                        "previous_tool": previous_tool,
                        "previous_session_id": current.get("session_id"),
                        "previous_exit_status_path": old_custom.get("exit_status_path"),
                        "observed_at": _now_iso(),
                    }
                    # These belong to the retired launch, not the native tool
                    # now verified under the local pane. Never reuse its API,
                    # qsub receipt, flags or tool-home settings for monitoring.
                    for key in ("allocation", "launch_mode", "storage", "sessions", "home",
                                "message_mailbox", "manual_launcher", "worker_pid"):
                        runtime.pop(key, None)
                    runtime["tool"] = {"name": tool, "source": "heal"}
                    runtime["launcher_mode"] = "none"
                    runtime["launcher"] = {"transport": "local", "host": hostname}
                    runtime["custom_launch"] = {"tool_launcher": "none"}
                    task = current.get("task")
                    if isinstance(task, dict):
                        current["task"] = dict(task, tool=tool)
                        current["task"].pop("requested_tool", None)
                    else:
                        current["tool"] = tool
                        current.pop("requested_tool", None)
                    current.pop("api", None)
                    current.pop("session_binding", None)
                    current["session_id"] = ""
                    current["transport_type"] = "local"
                changed.append(current["id"])
                break
            return records
        store._modify(repair)
        if changed:
            repaired.extend(changed)
            print("  %s (%s): %s verified -> %s/%s" % (
                _tf(agent, "name") or agent["id"], agent["id"],
                "empty shell" if empty else "live tool", status, state))
    return repaired


def _do_heal(restart_cron=False):
    """Repair running-agent monitors and maintain local runtime records."""
    my_hostname = _sock.gethostname()
    store = AgentStore()
    _heal_live_agent_states(store, my_hostname)
    agents = store.list()

    # A live tmux can be the empty shell retained after stop/tool exit.
    # Terminal records without verified live tools remain terminal.
    running = [a for a in agents if a.get("status") == "alive"]
    if not running:
        print("No running agents.")

    healed = 0
    ok = 0
    skipped = 0
    for a in running:
        if _manual_launcher_waiting(a):
            skipped += 1
            continue  # No monitor/boot deadline until the user chooses a step.
        if (a.get("runtime") or {}).get("preparing"):
            worker = (a.get("runtime") or {}).get("worker_pid")
            started = _parse_iso_timestamp(a.get("started_at"))
            age = time.time() - started.timestamp() if started else 31
            if a.get("hostname") and not _is_same_host(a["hostname"], my_hostname):
                skipped += 1
                continue
            if (worker and _launch_worker_alive(worker, a["id"])) or (not worker and age < 30):
                skipped += 1
                continue
            store.update(a["id"], expected_launch_id=a.get("launch_id"),
                         status="dead", state="failed", completed_at=_now_iso(),
                         exit_reason="Launch worker disappeared before tool startup",
                         runtime=dict(a.get("runtime") or {}, preparing=False))
            continue
        agent_host = a.get("hostname")
        if not agent_host:
            # Unknown hostname — check if tmux session exists locally.
            # If yes, claim it for this host. If no, skip (don't mark dead).
            session = _sf(a, "tmux_session")
            if session and tmux_session_exists(session):
                store.update(a["id"], hostname=my_hostname)
                a["hostname"] = my_hostname
                agent_host = my_hostname
            else:
                aid = a["id"]
                name = _tf(a, "name") or aid
                print("  %s (%s): skipped (no hostname, session not local)" % (name, aid))
                skipped += 1
                continue
        if not _is_same_host(agent_host, my_hostname):
            skipped += 1
            continue
        aid = a["id"]
        name = _tf(a, "name") or aid
        session = _sf(a, "tmux_session")

        # transport_type reflects how the agent was deployed (e.g. "ssh" when
        # created via cam server), not where tmux lives. The real gate is
        # tmux_session_exists — if the session is alive here, we own it.
        # Check if tmux session is alive — double-check to avoid false negatives
        # (cron environment may cause transient tmux failures)
        session_alive = tmux_session_exists(session)
        if not session_alive:
            # Retry once with a small delay to handle race conditions
            time.sleep(0.5)
            session_alive = tmux_session_exists(session)
        if not session_alive:
            # Session is not on this host. If transport_type says ssh, this
            # is expected — the real session lives elsewhere and that
            # machine's camc will heal it. Skip without marking dead.
            transport = a.get("transport_type", "local")
            if transport != "local":
                print("  %s (%s): skipped (remote/%s)" % (name, aid, transport))
                skipped += 1
                continue
            # Unlink the dead session's socket too. Otherwise `camc attach`
            # on this agent would find the stale .sock, hand it to tmux,
            # and tmux would silently say "no sessions". The agent record
            # stays around so the user can see history / run `camc rm`;
            # only the dangling socket is removed.
            #
            # GUARD: if a tmux server process is still bound to this socket
            # (we got here because tmux_session_exists said False, but that
            # can false-negative on transient timeouts / NFS stalls), DO
            # NOT unlink. Orphaning a running server turns it into a zombie
            # nobody can ever reach. Log loudly so the user can kill it.
            from camc_pkg.transport import _tmux_server_pid_for_socket
            sock_path = _find_tmux_socket(session)
            if sock_path:
                pid = _tmux_server_pid_for_socket(sock_path)
                if pid:
                    log.warning(
                        "heal %s: tmux_session_exists said dead but tmux server "
                        "pid=%d still bound to %s — NOT unlinking "
                        "(investigate and kill %d if truly dead)",
                        aid, pid, sock_path, pid)
                    continue
                else:
                    try:
                        os.unlink(sock_path)
                    except OSError:
                        pass
            store.update(aid, expected_launch_id=a.get("launch_id"),
                         status="dead", state="failed", exit_reason="Tmux session disappeared (heal)",
                         completed_at=_now_iso())
            print("  %s (%s): session dead, marked failed" % (name, aid))
            continue

        # Duplicate-monitor sweep. Multiple `camc _monitor <aid>`
        # processes can accumulate when the restart path raced an
        # already-alive monitor (e.g. an earlier heal that mis-detected
        # the live one). Keep exactly one and SIGTERM the rest before
        # the alive-check below — otherwise the alive-check would see
        # any one of the duplicates and report `ok` while the others
        # keep racing on the tmux pane.
        from camc_pkg import PIDS_DIR
        record_pid = _sf(a, "pid", None)
        pidfile_pid = None
        for _pp in (os.path.join(PIDS_DIR, "%s.pid" % aid),
                    "/tmp/camc-%s.pid" % aid):
            if os.path.exists(_pp):
                try:
                    with open(_pp) as _pf:
                        pidfile_pid = int(_pf.read().strip())
                    break
                except (ValueError, OSError):
                    pass
        kept_pid, killed_pids = _cleanup_duplicate_monitors(
            aid, record_pid, pidfile_pid)
        if killed_pids:
            print("  %s (%s): duplicate monitors cleaned (kept PID %d, killed %s)"
                  % (name, aid, kept_pid,
                     ", ".join(str(p) for p in killed_pids)))
        # Adopt the kept pid whenever one was found — even when no
        # duplicates were killed (len(pids)==1). Otherwise a single
        # live BUT untracked monitor (stale/missing record_pid + no
        # pidfile) would slip past the alive-check below and heal
        # would spawn a NEW monitor, creating exactly the duplicate
        # state we are trying to avoid. Silent store.update — the
        # `duplicate monitors cleaned` line above is reserved for the
        # case where something was actually killed.
        if kept_pid and kept_pid != record_pid:
            store.update(aid, pid=kept_pid)
            record_pid = kept_pid
            a["pid"] = kept_pid

        # Only an identity-verified monitor counts as healthy.
        monitor_alive = kept_pid is not None
        if monitor_alive:
            print("  %s (%s): ok" % (name, aid))
            ok += 1
            continue

        # Restart monitor
        try:
            proc = subprocess.Popen(
                [sys.executable, _CAMC_SCRIPT, "_monitor", aid] if _CAMC_SCRIPT else [sys.executable, "-m", "camc_pkg", "_monitor", aid],
                stdout=subprocess.DEVNULL,
                stderr=open(os.path.join(LOGS_DIR, "monitor-%s.stderr" % aid), "a"),
                start_new_session=True)
            store.update(aid, pid=proc.pid)
            print("  %s (%s): restarted (PID %d)" % (name, aid, proc.pid))
            healed += 1
        except Exception as e:
            print("  %s (%s): restart failed: %s" % (name, aid, e))

    local_count = len(running) - skipped
    failed = local_count - ok - healed
    msg = "Heal: %d healthy, %d restarted" % (ok, healed)
    if failed:
        msg += ", %d failed" % failed
    if skipped:
        msg += " (%d skipped, other host)" % skipped
    print(msg)

    # --- Phase 2.5: Backfill session_id for running local agents -------------
    # Repair missing or incorrectly inferred session IDs for history/archive.
    # Only live-process evidence can distinguish agents sharing a workdir.
    # When that evidence is unavailable, retain the recorded value.
    backfilled = 0
    corrected = 0
    bf_skipped_no_claude = 0
    for a in running:
        agent_host = a.get("hostname")
        if agent_host and not _is_same_host(agent_host, my_hostname):
            continue
        # Don't filter by transport_type — on NFS-shared agents.json clusters,
        # the record's transport_type may say "ssh" even though tmux runs
        # locally on this host. The real gate is tmux_session_exists.
        aid = a["id"]
        old_sid = a.get("session_id", "") or ""
        session = _sf(a, "tmux_session")
        if not session or not tmux_session_exists(session):
            continue
        claude_pid = _find_claude_pid(session)
        if not claude_pid:
            synthetic = old_sid == "%s-0000-0000-0000-000000000000" % aid
            if not old_sid or synthetic:
                bf_skipped_no_claude += 1
            continue
        # Cmdline is live truth — prefer it over anything we have stored.
        found = _find_session_id_pid(claude_pid)
        if not found or found == old_sid:
            continue
        store.update(aid, session_id=found)
        name = _tf(a, "name") or aid
        if old_sid:
            log.info("Corrected session_id for %s (%s): %s → %s",
                     name, aid, old_sid, found)
            corrected += 1
        else:
            log.info("Backfilled session_id for %s (%s): %s", name, aid, found)
            backfilled += 1
    if backfilled:
        print("Backfilled session_id for %d agent(s)" % backfilled)
    if corrected:
        print("Corrected wrong session_id on %d agent(s)" % corrected)
    if bf_skipped_no_claude:
        print("Backfill: %d agent(s) skipped (no live Claude process)" %
              bf_skipped_no_claude)

    # --- Session file check (warning only) ---
    # Re-read running list so the check sees the session_ids we just backfilled.
    running_recheck = [r for r in store.list() if r.get("status") == "alive"]
    for a in running_recheck:
        sid = a.get("session_id", "")
        if not sid:
            continue
        ctx_path = _sf(a, "context_path", "")
        if not ctx_path:
            continue
        # Project-dir encoding matches _project_dirs_for_workdir: canonical
        # '/ . _ → -' form. Previously used only '/ → -', which gave false
        # "session file missing" warnings for every path containing dots or
        # underscores (e.g. /workspace/user/...).
        name = _tf(a, "name") or a["id"]
        proj_dirs = _project_dirs_for_workdir(ctx_path)
        for proj_dir in proj_dirs:
            sf_path = os.path.join(proj_dir, "%s.jsonl" % sid)
            if os.path.exists(sf_path):
                break
        else:
            log.warning("Session file missing for %s (%s): %s", name, a["id"],
                        os.path.join(proj_dirs[0], "%s.jsonl" % sid))

    # --- Phase 3: Adopt orphan tmux sessions not in agents.json ---
    # Scan socket directories for cam-* sessions that have no agent record.
    # This catches agents created by cam server (SQLite) or other transports
    # whose monitors died — they'd otherwise be invisible to heal.
    #
    # Multiple agents in the same workdir is a legitimate pattern (parallel
    # work on the same project), so we do NOT dedup by workdir — only by
    # tmux session name. What we do enforce is that each agent record gets
    # a unique display name; when basename(cwd) collides, we append the
    # agent ID suffix ("falcon" → "falcon-852159c6").
    known_sessions = set()
    known_names = set()
    for a in store.list():
        s = _sf(a, "tmux_session")
        if s:
            known_sessions.add(s)
        name = _tf(a, "name") or ""
        if name:
            known_names.add(name)

    orphan_dirs = [
        SOCKETS_DIR,  # /tmp/cam-sockets
        "/tmp/cam-agent-sockets",
        os.path.expanduser("~/.local/share/cam/sockets"),
    ]
    adopted = 0
    stale_cleaned = 0
    for sock_dir in orphan_dirs:
        try:
            entries = os.listdir(sock_dir)
        except OSError:
            continue
        for fname in entries:
            if not fname.startswith("cam-") or not fname.endswith(".sock"):
                continue
            session = fname[:-5]  # strip .sock → "cam-abc12345"
            sock_full = os.path.join(sock_dir, fname)
            try:
                if os.stat(sock_full).st_uid != os.getuid():
                    continue
            except OSError:
                continue
            # A socket is stale whenever tmux has no live server behind it,
            # regardless of whether an agent record still points at it. BUT
            # `tmux_session_exists` can false-negative on transient errors
            # (ssh to remote socket timeout, NFS stall, permission glitch).
            # Double-check with a process scan: if any tmux server argv
            # references this exact socket path, it IS alive, socket is NOT
            # stale, do NOT unlink. Previously we orphaned running servers
            # this way — they'd keep running as zombies with no reachable
            # filesystem endpoint.
            if not tmux_session_exists(session):
                from camc_pkg.transport import _tmux_server_pid_for_socket
                live_pid = _tmux_server_pid_for_socket(sock_full)
                if live_pid:
                    log.warning(
                        "heal orphan-scan: tmux_session_exists said dead for %s "
                        "but server pid=%d is bound to %s — NOT unlinking",
                        session, live_pid, sock_full)
                    continue
                try:
                    os.unlink(sock_full)
                    stale_cleaned += 1
                except OSError:
                    pass
                continue
            # Live session with an existing agent record → skip orphan adopt.
            if session in known_sessions:
                continue
            # Shared /tmp directories can contain another HOME's sessions.
            # Adopt only sessions belonging to this registry's user home.
            rc, home = _run(["tmux", "-S", sock_full,
                             "show-environment", "HOME"], timeout=5)
            if rc or home.strip() != "HOME=" + os.path.expanduser("~"):
                continue
            # Extract agent ID from session name (cam-{id})
            aid = session[4:]  # strip "cam-"
            if not aid:
                continue
            # Prevent duplicate adoption (same session in multiple socket dirs)
            known_sessions.add(session)
            # Try to figure out the working directory from tmux
            cwd = ""
            try:
                sock_path = os.path.join(sock_dir, fname)
                rc, out = _run(["tmux", "-S", sock_path,
                                "display-message", "-t", session, "-p", "#{pane_current_path}"],
                               timeout=5)
                if rc == 0 and out.strip():
                    cwd = out.strip()
            except Exception:
                pass
            # Default tool to claude (most common agent type)
            tool = "claude"
            # Give the adopted agent a name unique within the store: start
            # with basename(cwd); if that collides with an existing name,
            # append the agent-id suffix (e.g. falcon → falcon-852159c6).
            # Multiple orphans sharing a workdir is OK; they just each get a
            # unique display name.
            base_name = os.path.basename(cwd) if cwd else "orphan-%s" % aid[:4]
            agent_name = base_name
            if agent_name in known_names:
                agent_name = "%s-%s" % (base_name, aid[:8])
                # Extremely unlikely, but if that's ALSO taken, keep the
                # suffixed name regardless — the agent id guarantees uniqueness.
            known_names.add(agent_name)
            # Try to recover the Claude session UUID from the running process.
            # Bind the exact transcript for archive and explicit resume,
            # even when multiple agents share a working directory.
            claude_pid = _find_claude_pid(session)
            session_uuid = _find_session_id(
                aid, claude_pid, workdir=cwd, tmux_session=session,
            ) or ""
            store.save({
                "id": aid,
                "session_id": session_uuid,
                "task": {"name": agent_name, "tool": tool, "prompt": "",
                         "auto_confirm": True, "auto_exit": False},
                "context_id": "",
                "context_name": "",
                "context_path": cwd,
                "transport_type": "local",
                "status": "alive",
                "state": "running", "phase": "initializing",
                "tmux_session": session,
                "tmux_socket": "",
                "pid": None,
                "hostname": my_hostname,
                "started_at": _now_iso(), "completed_at": None, "exit_reason": None,
                "retry_count": 0, "cost_estimate": None, "files_changed": [],
            })
            if session_uuid:
                log.info("Adopted %s with session_id=%s", aid, session_uuid)
            # Spawn monitor for the adopted agent
            try:
                proc = subprocess.Popen(
                    [sys.executable, _CAMC_SCRIPT, "_monitor", aid] if _CAMC_SCRIPT else [sys.executable, "-m", "camc_pkg", "_monitor", aid],
                    stdout=subprocess.DEVNULL,
                    stderr=open(os.path.join(LOGS_DIR, "monitor-%s.stderr" % aid), "a"),
                    start_new_session=True)
                store.update(aid, pid=proc.pid)
                print("  %s (%s): adopted orphan session, monitor PID %d" % (agent_name, aid, proc.pid))
            except Exception as e:
                print("  %s (%s): adopted but monitor failed: %s" % (agent_name, aid, e))
            adopted += 1
    if adopted:
        print("Adopted %d orphan session(s)" % adopted)
    if stale_cleaned:
        print("Cleaned %d stale socket(s)" % stale_cleaned)

    # Maintenance: rotate old events (30 days)
    try:
        removed = EventStore().rotate(max_age_days=30)
        if removed:
            print("Events: rotated %d old entries" % removed)
    except Exception:
        pass

    # Cleanup legacy /tmp/camc-*.log files (Phase 2 consolidation)
    try:
        for f in os.listdir("/tmp"):
            if f.startswith("camc-") and f.endswith(".log"):
                p = os.path.join("/tmp", f)
                try:
                    if os.path.getsize(p) == 0:
                        os.unlink(p)
                except OSError:
                    pass
    except OSError:
        pass

    # Node scheduler repair is intentionally independent of system crontab.
    try:
        if has_local_cron_work() or (restart_cron and cron_scheduler_present()):
            result = ensure_cron_scheduler(wait=True, restart=restart_cron)
            if result.get("status") == "failed":
                print("Cron: scheduler repair failed: %s" % result.get("error", "unknown"))
    except Exception as e:
        log.warning("cron: scheduler heal hook failed: %s", e)


def _refresh_embedded_skills_for_local_agents(agents):
    """Force bundled skills into every locally accessible agent workspace."""
    hostname = _sock.gethostname()
    refreshed = 0
    for agent in agents:
        if agent.get("hostname") and not _is_same_host(agent["hostname"], hostname):
            continue
        workdir = agent.get("context_path") or ""
        if not workdir or not os.path.isdir(workdir):
            continue
        try:
            install_manifest_skills(
                workdir, force=True,
                config_dir=_load_config(_tf(agent, "tool", "claude")).config_dir)
            refreshed += 1
        except Exception as e:
            log.warning("heal: skills refresh failed for %s: %s", agent.get("id"), e)
    return refreshed


def _refresh_embedded_skills_after_heal():
    refreshed = _refresh_embedded_skills_for_local_agents(AgentStore().list())
    if refreshed:
        print("Heal: refreshed bundled skills in %d agent workspace(s)" % refreshed)


def cmd_upgrade(args):
    """Upgrade camc: kill old monitors, refresh configs, re-install skills, heal."""
    killed = _kill_all_monitors()
    print("Upgrade: killed %d old monitor process(es)" % killed)
    if killed:
        time.sleep(0.5)  # let processes die

    # Ensure each supported tool has a customization template at
    # ~/.cam/configs/<tool>.toml. Missing-file only — never
    # overwrites a user-edited file on the upgrade path (init's
    # --force is the only way to do that, by design). Lets users
    # land custom [[confirm]] rules after a binary upgrade without
    # re-running `camc init`.
    try:
        cfg_results = install_default_configs(force=False)
        created = [f for f, s in cfg_results.items() if s == "created"]
        if created:
            print("Upgrade: created adapter config template(s): %s"
                  % ", ".join(sorted(created)))
    except Exception as e:
        log.warning("upgrade: install_default_configs failed: %s", e)

    store = AgentStore()
    agents = store.list()

    # Fix unnamed agents: use basename of context_path
    # Detect duplicates and append ID prefix to disambiguate
    unnamed = []
    for a in agents:
        t = a.get("task")
        name = t.get("name", "") if isinstance(t, dict) else a.get("name", "")
        if not name:
            unnamed.append(a)
    if unnamed:
        name_counts = {}
        for a in unnamed:
            base = os.path.basename((a.get("context_path") or "").rstrip("/")) or "agent"
            name_counts.setdefault(base, []).append(a["id"])
        fixed = 0
        for a in unnamed:
            base = os.path.basename((a.get("context_path") or "").rstrip("/")) or "agent"
            new_name = "%s-%s" % (base, a["id"][:4]) if len(name_counts[base]) > 1 else base
            t = a.get("task")
            if isinstance(t, dict):
                t["name"] = new_name
            else:
                a["name"] = new_name
            store.save(a)
            fixed += 1
        print("Upgrade: named %d unnamed agent(s)" % fixed)

    _do_heal()
    _refresh_embedded_skills_after_heal()


def _legacy_agents_backup(store):
    """Copy the active store before an explicit legacy migration."""
    source = getattr(store, "_path", None)
    if not source or not os.path.isfile(source):
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    base = source + ".legacy-" + stamp
    destination = base
    suffix = 1
    while os.path.exists(destination):
        suffix += 1
        destination = "%s-%d" % (base, suffix)
    shutil.copy2(source, destination)
    return Path(destination)


def _migrate_legacy_agents(store):
    """Replace verified ``session`` records with current-schema records.

    This is intentionally separate from normal heal: it does not start,
    stop, or restart monitors. Current-schema records are not modified.
    """
    candidates = [a for a in store.list()
                  if isinstance(a, dict) and a.get("session")
                  and not a.get("tmux_session")]
    if not candidates:
        return 0, 0, None
    if not any(tmux_session_exists(str(a["session"]).strip())
               for a in candidates):
        return 0, len(candidates), None
    backup = _legacy_agents_backup(store)
    if not backup:
        print("Legacy migration skipped: could not back up agents.json")
        return 0, len(candidates), None

    migrated = [0]
    skipped = [0]

    def _replace(agents):
        known_ids = set(str(a.get("id", "")) for a in agents
                        if isinstance(a, dict))
        for index, agent in enumerate(agents):
            if (not isinstance(agent, dict) or not agent.get("session")
                    or agent.get("tmux_session")):
                continue
            old_session = str(agent["session"]).strip()
            if not old_session or not tmux_session_exists(old_session):
                skipped[0] += 1
                continue
            agent_id = ""
            for _ in range(32):
                candidate_id = uuid4().hex[:8]
                if candidate_id not in known_ids:
                    agent_id = candidate_id
                    known_ids.add(candidate_id)
                    break
            if not agent_id:
                skipped[0] += 1
                continue
            new_session = "cam-%s-m" % agent_id
            if tmux_session_exists(new_session):
                skipped[0] += 1
                continue
            if not tmux_rename_session(old_session, new_session):
                skipped[0] += 1
                continue
            record = _agent_to_cam_json(agent)
            record["id"] = agent_id
            record["tmux_session"] = new_session
            record["tmux_socket"] = _find_tmux_socket(new_session) or ""
            for key in ("tmux_bin", "tmux_version"):
                if agent.get(key):
                    record[key] = agent[key]
            agents[index] = record
            migrated[0] += 1
        return agents

    store._modify(_replace)
    return migrated[0], skipped[0], backup


def cmd_heal(args):
    """Check running agents and restart dead monitor daemons."""
    if getattr(args, "tmux", False):
        from camc_pkg.transport import ensure_camc_tmux_config
        config = ensure_camc_tmux_config()
        reloaded = failed = skipped = 0
        hostname = _sock.gethostname()
        for agent in AgentStore().list():
            agent_host = agent.get("hostname")
            socket = agent.get("tmux_socket")
            if ((agent_host and not _is_same_host(agent_host, hostname))
                    or not socket):
                skipped += 1
                continue
            tmux_bin = agent.get("tmux_bin") or "tmux"
            try:
                result = subprocess.run(
                    [tmux_bin, "-S", socket, "source-file", config],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=3)
                if result.returncode == 0:
                    reloaded += 1
                else:
                    failed += 1
            except (OSError, subprocess.TimeoutExpired):
                failed += 1
        print("Tmux: refreshed %s; %d server(s) reloaded, %d failed, %d skipped" %
              (config, reloaded, failed, skipped))
        return
    if getattr(args, "restart", False):
        restarted, failed, skipped = _restart_local_monitors()
        print("Monitor restart: %d restarted, %d failed, %d skipped" %
              (restarted, failed, skipped))
        _do_heal(restart_cron=True)
        _refresh_embedded_skills_after_heal()
        return
    if getattr(args, "upgrade", False):
        print("Note: 'heal --upgrade' is deprecated, use 'camc upgrade'")
        return cmd_upgrade(args)
    if getattr(args, "agents", False):
        migrated, skipped, backup = _migrate_legacy_agents(AgentStore())
        if backup:
            print("Legacy agents backup: %s" % backup)
        print("Legacy agent migration: %d migrated, %d skipped" %
              (migrated, skipped))
        return
    _do_heal()
    _refresh_embedded_skills_after_heal()


def cmd_history(args):
    """Show event history for an agent."""
    events = EventStore()
    agent_id = getattr(args, "id", None)
    since = getattr(args, "since", None)
    limit = getattr(args, "limit", 100) or 100
    entries = events.read(agent_id=agent_id, since=since, limit=limit)

    if not entries:
        if _want_json(args):
            print("[]")
        else:
            print("No events%s." % (" for %s" % agent_id if agent_id else ""))
        return

    if _want_json(args):
        print(json.dumps(entries, indent=2))
        return

    # Human-readable table
    _evt_colors = {
        "state_change": "cyan", "auto_confirm": "yellow",
        "tool_exit": "green", "monitor_start": "blue",
    }
    headers = ["AGENT", "TIME", "EVENT", "DETAIL"]
    rows = []
    for ev in entries:
        etype = ev.get("type", "?")
        detail = ev.get("detail", {})
        if etype == "state_change":
            detail_str = "%s -> %s" % (detail.get("from", "?"), detail.get("to", "?"))
        elif etype == "auto_confirm":
            resp = detail.get("response", "")
            detail_str = "response=%r" % resp if resp else "(enter)"
        elif etype == "tool_exit":
            detail_str = "%s: %s" % (detail.get("state", "dead"), detail.get("reason", "?"))
        else:
            detail_str = json.dumps(detail) if detail else ""
        ts = ev.get("ts", "")[:19].replace("T", " ")
        rows.append([
            ev.get("agent_id", "?")[:8], ts,
            _c(etype, _evt_colors.get(etype)), detail_str,
        ])
    print_table(headers, rows, title="Events")


# ===========================================================================
# Inter-agent messaging — `camc msg send`
# ===========================================================================
#
# Block-and-wait protocol: inject "[MSG#<id>]: <text>" into target's pane,
# poll its tmux capture, extract everything after the marker, wait until
# the response hash is stable for 2 captures and the tmux turn-complete
# signal fires (empty prompt + done verb + status bar idle), print the
# response on stdout, exit 0. Algorithm cribbed from TeaSpirit's
# block_renderer (Python TeaSpirit assistant mode); simplified because our
# anchor is a deterministic uuid marker, not a fuzzy prompt match.

_MSG_PROMPT_CHARS = "❯›>"
# TUI-only prompt chars that are safe to strip as a *prefix* (not just
# bare). `❯` (Claude) and `›` (codex) are not used in markdown; codex
# in particular rotates placeholder text after the prompt char ("›
# Summarize recent commits", "› Improve documentation in @filename"),
# which would otherwise never stabilize. ASCII `>` is excluded — it's
# the markdown blockquote char and must NOT be prefix-stripped.
_MSG_TUI_PROMPT_PREFIXES = "❯›"
_MSG_LEDGER_PATH = os.path.expanduser("~/.cam/messages.jsonl")
# Universal busy-tail regex: any of these in the visible tail means
# the agent is mid-tool / mid-thought even if a partial answer is
# stable above. Tool-agnostic — works for any TUI with a busy
# indicator. Adapter busy_pattern (when known) is checked separately
# as an additional negative-only guard.
_MSG_GENERIC_BUSY_RE = re.compile(
    # Strong signals that almost never appear in regular content:
    r"esc to interrupt"
    # Spinner glyphs (braille + circles) used by every TUI we know of:
    r"|⠋|⠙|⠹|⠸|⠼|⠴|⠦|⠧|⠇|⠏|◐|◓|◑|◒"
    # Generic progress words are too common in real replies ("working
    # tree", "thinking model"). Only treat them as busy when they look
    # like a TUI progress label with an ellipsis or elapsed timer.
    r"|(?:^|\n)\s*[^\n]{0,40}\b(?:Generating|Thinking|Working|Cooking|"
    r"Brewing|Cogitating|Sautéing|Crunching|Smooshing|Compiling|"
    r"Churning|Distilling)(?:…|\.{3}|\s+\(\d+s)",
    re.IGNORECASE,
)
_MSG_HRULE_RE = re.compile(r"^[─━═-]{4,}$")
# Status-bar shape: indented (2+ leading spaces) "model · /path"-style line
# at the very bottom of the input box. Anchored on:
#   - leading whitespace (TUI footers are indented; reply content is not)
#   - " · " separator (middle dot)
#   - path-like trailing token (~, /, or .) — distinguishes from math/product
#     lines like "F = m · a" or "5 · 3 = 15" that legitimately appear in reply.
_MSG_STATUS_BAR_RE = re.compile(r"^\s{2,}\S+(?:\s\S+)*\s·\s[~/.]\S*\s*$")


def _msg_ledger_append(record):
    """Append a JSON record to ~/.cam/messages.jsonl (best-effort)."""
    record.setdefault("ts", _now_iso())
    try:
        os.makedirs(os.path.dirname(_MSG_LEDGER_PATH), exist_ok=True)
        with open(_MSG_LEDGER_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _msg_ledger_iter(msg_id=None):
    """Yield ledger records, optionally filtered by msg_id."""
    if not os.path.exists(_MSG_LEDGER_PATH):
        return
    try:
        with open(_MSG_LEDGER_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if msg_id and rec.get("msg_id") != msg_id:
                    continue
                yield rec
    except OSError:
        pass


def cmd_msg(args):
    """Inter-agent messaging dispatch."""
    sub = getattr(args, "msg_cmd", None)
    if sub == "send":
        cmd_msg_send(args)
    elif sub == "show":
        cmd_msg_show(args)
    elif sub == "list":
        cmd_msg_list(args)
    elif sub == "wait":
        cmd_msg_wait(args)
    elif sub == "reply":
        cmd_msg_reply(args)
    elif sub == "read":
        cmd_msg_read(args)
    else:
        sys.stderr.write(
            "usage: camc msg {send,wait,reply,read,show,list} ...\n"
            "  send <to> --text \"...\" [--no-wait] [--expect-reply]\n"
            "                                       send (block, or async with --no-wait;\n"
            "                                       --expect-reply tells receiver to use msg reply)\n"
            "  wait <msg_id> [--timeout N]          wait for reply to existing send\n"
            "  reply <msg_id> --text \"...\"          append a turn to a thread (V0 mailbox)\n"
            "  read [<msg_id>] [--next] [--mark] [--all] [--for L] [--json]\n"
            "                                       inbox listing / replay thread / next-unread\n"
            "  show <msg_id>                        show ledger history for a message\n"
            "  list [--for <to>]                    list recent messages\n"
        )
        sys.exit(1)


def cmd_msg_show(args):
    """Print all ledger entries for a given msg_id."""
    args.msg_id = _msg_resolve_reference(args.msg_id)
    found = False
    for rec in _msg_ledger_iter(msg_id=args.msg_id):
        sys.stdout.write(json.dumps(rec, ensure_ascii=False) + "\n")
        found = True
    if not found:
        sys.stderr.write("camc msg: no ledger entries for '%s'\n" % args.msg_id)
        sys.exit(1)


def cmd_msg_list(args):
    """List recent messages (last `--limit`, optionally filtered by `--for`).

    The `--for <to>` filter binds at the FIRST record that has a `to`
    field (the `sent` record). If no record for a msg_id matches, the
    whole conversation is suppressed — including its `delivered`,
    `replied`, and `timeout` follow-ups, which lack a `to` field on
    their own.
    """
    limit = max(int(getattr(args, "limit", 50) or 50), 1)
    only_to = getattr(args, "to", None)
    records = list(_msg_ledger_iter())
    # Pass 1: compute which msg_ids match the --for filter (if any).
    matching_ids = None
    if only_to:
        matching_ids = set()
        for rec in records:
            if rec.get("to") == only_to and rec.get("msg_id"):
                matching_ids.add(rec["msg_id"])
    # Pass 2: fold each msg_id's records into one row, keep order seen.
    seen = {}
    order = []
    for rec in records:
        mid = rec.get("msg_id")
        if not mid:
            continue
        if matching_ids is not None and mid not in matching_ids:
            continue
        if mid not in seen:
            order.append(mid)
        seen[mid] = {**seen.get(mid, {}), **rec}
    rows = [seen[m] for m in order[-limit:]]
    if not rows:
        sys.stderr.write("camc msg: ledger empty\n")
        return
    from camc_pkg.server_client import cam_message_ids, cam_short_message_id
    ids = cam_message_ids(records)
    for r in rows:
        sys.stdout.write("%s  %s  to=%s  status=%s  text=%s\n" % (
            (r.get("ts") or "")[:19],
            cam_short_message_id(r.get("msg_id", "?"), ids),
            r.get("to", "?"),
            r.get("status", "?"),
            (r.get("text") or "")[:60].replace("\n", " "),
        ))


def _msg_resolve_reference(reference):
    from camc_pkg.server_client import cam_resolve_message_id
    try:
        return cam_resolve_message_id(reference)
    except (OSError, ValueError) as exc:
        sys.stderr.write("camc msg: %s\n" % exc)
        raise SystemExit(1)


def _msg_resolve_session(to_arg):
    """Resolve target name/id/short-id → (target_record_or_None, session_or_None, tool_busy).

    Used by both blocking send and async wait. tool_busy is the adapter's
    optional negative-only busy_pattern, used to suppress false-success
    while the agent is mid-generation.
    """
    store = AgentStore()
    target = store.get(to_arg)
    if target:
        session = _sf(target, "tmux_session")
    else:
        session = to_arg
    tool = _agent_tool(target) if target else ""
    tool_busy = None
    if tool:
        try:
            cfg = _load_config(tool)
            tool_busy = getattr(cfg, "busy_pattern", None)
        except SystemExit:
            tool_busy = None
        except Exception:
            tool_busy = None
    return target, session, tool_busy


_MSG_SUBMIT_DELAY_DEFAULT = 0.5


def _msg_submit_delay(target):
    """Return the target adapter's Enter delay, with a safe default."""
    tool = _agent_tool(target) if target else ""
    if tool:
        try:
            delay = float(getattr(_load_config(tool),
                                  "prompt_submit_delay", 0.0) or 0.0)
            if delay > 0:
                return delay
        except (SystemExit, ValueError, TypeError, OSError):
            pass
    return _MSG_SUBMIT_DELAY_DEFAULT


def _read_custom_launch_exit(path):
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _msg_clean_header_value(value):
    """Keep protocol metadata on one bracketed line."""
    return (str(value or "")
            .replace("\r", " ")
            .replace("\n", " ")
            .replace("]", ")")
            .strip())


def _msg_sender_identity(tmux_only=False):
    """Resolve a live local launch identity, then this process's tmux pane.

    `camc msg send` is usually invoked from inside an agent's Bash tool.
    In that case tmux provides TMUX/TMUX_PANE, and agents.json maps the
    current tmux session back to a stable camc agent id/name. If the
    command is run from a normal shell, return None and keep the wire
    payload unchanged apart from the msg marker.
    """
    if not tmux_only and (os.environ.get("CAMC_MESSAGE_WORKER") == "1" or
            (os.environ.get("CAMC_AGENT_ID") and os.environ.get("CAMC_AGENT_LAUNCH_ID"))):
        # Direct tools may lack TMUX after environment preparation. Owner
        # workers also re-check their launch against this Node's registry.
        agent = AgentStore().get(os.environ.get("CAMC_AGENT_ID", ""))
        import socket
        identity_host = socket.gethostname()
        if os.environ.get('CAMC_SERVER_CONNECTION'):
            from camc_pkg.server_client import cam_server_connection_config, cam_server_socket
            identity_host = cam_server_connection_config(cam_server_socket())['host']
        if (not agent or not _is_same_host(agent.get("hostname"), identity_host) or
                agent.get("status") != "alive" or
                agent.get("launch_id") != os.environ.get("CAMC_AGENT_LAUNCH_ID") or
                os.environ.get("CAMC_AGENT_ADDRESS") !=
                "%s:%s" % (agent.get("hostname"), agent.get("id"))):
            if os.environ.get("CAMC_MESSAGE_WORKER") == "1":
                raise ValueError("owner message sender no longer belongs to this launch")
            return None
        return {"sender_id": agent["id"],
                "sender_name": _msg_clean_header_value(_tf(agent, "name", "") or agent["id"]),
                "sender_tmux_session": _msg_clean_header_value(agent.get("tmux_session", ""))}
    tmux_env = os.environ.get("TMUX", "")
    pane = os.environ.get("TMUX_PANE", "")
    if not tmux_env and not pane:
        return None
    sock = tmux_env.split(",", 1)[0] if tmux_env else ""
    try:
        from camc_pkg.transport import TMUX_BIN
        args = [TMUX_BIN, "-u"]
        if sock:
            args += ["-S", sock]
        args += ["display-message", "-p"]
        if pane:
            args += ["-t", pane]
        args.append("#{session_name}")
        rc, out = _run(args, timeout=2)
        if rc != 0 or not out.strip():
            return None
        session = out.strip().splitlines()[-1].strip()
    except Exception:
        return None

    try:
        agent = AgentStore().get(session)
    except Exception:
        agent = None
    if not agent:
        return None
    agent_id = _msg_clean_header_value(agent.get("id", ""))
    agent_name = _msg_clean_header_value(_tf(agent, "name", "") or agent_id)
    if not agent_id and not agent_name:
        return None
    return {
        "sender_id": agent_id,
        "sender_name": agent_name,
        "sender_tmux_session": _msg_clean_header_value(
            _sf(agent, "tmux_session", session) or session),
    }


def _msg_sender_prefix(sender):
    if not sender:
        return ""
    name = _msg_clean_header_value(sender.get("sender_name", ""))
    agent_id = _msg_clean_header_value(sender.get("sender_id", ""))
    if name and agent_id:
        return "[from:%s#%s]" % (name, agent_id)
    if name:
        return "[from:%s]" % name
    if agent_id:
        return "[from:#%s]" % agent_id
    return ""


def _msg_target_identity(to_arg):
    """Resolve the target agent identity from a name / short-id / full-id.

    Returns {target_id, target_name, target_tmux_session} when the target
    resolves to a known agent record. Returns None when the input is a
    raw tmux session name with no matching agent (so the wire payload
    omits the [to ...] block rather than inventing values).
    """
    if not to_arg:
        return None
    try:
        agent = AgentStore().get(to_arg)
    except Exception:
        agent = None
    if not agent:
        return None
    target_id = _msg_clean_header_value(agent.get("id", ""))
    target_name = _msg_clean_header_value(_tf(agent, "name", "") or target_id)
    if not target_id and not target_name:
        return None
    return {
        "target_id": target_id,
        "target_name": target_name,
        "target_tmux_session": _msg_clean_header_value(
            _sf(agent, "tmux_session", "") or ""),
    }


def _msg_target_prefix(target):
    if not target:
        return ""
    name = _msg_clean_header_value(target.get("target_name", ""))
    agent_id = _msg_clean_header_value(target.get("target_id", ""))
    if name and agent_id:
        return "[to:%s#%s]" % (name, agent_id)
    if name:
        return "[to:%s]" % name
    if agent_id:
        return "[to:#%s]" % agent_id
    return ""


_MSG_REPLY_INSTRUCTION = (
    '\n\n[Reply via: camc msg reply %s -t "<your final answer>"]'
)


def _msg_submit_notification(session, payload, msg_id, target=None,
                             submit_delay=_MSG_SUBMIT_DELAY_DEFAULT):
    """Submit one wire payload and arm the owning monitor's guarded retry."""
    if not tmux_submit_input(session, payload, submit_delay=submit_delay,
                             send_input_fn=tmux_send_input,
                             send_key_fn=tmux_send_key, sleep_fn=time.sleep):
        return False
    # The TUI may accept the paste without consuming Enter. Both sends and
    # replies need the same bounded, screen-guarded monitor fallback. Raw
    # tmux sessions have no owning monitor and get no background retry.
    if target and target.get("target_id"):
        try:
            post_output = capture_tmux(session)
            post_normalized = _normalize_screen(post_output or "")
            post_hash0 = _content_hash(post_normalized)
            post_hash1 = _content_hash(_strip_ascii_digits(post_normalized))
            submitted_at = time.time()
            AgentStore().update(
                target.get("target_id"),
                screen_fallback={
                    "kind": "message", "msg_id": msg_id,
                    "session": session, "created_at": submitted_at,
                    "baseline_at": submitted_at,
                    "baseline_hash0": post_hash0,
                    "baseline_hash1": post_hash1,
                    "attempts": 0,
                },
            )
        except Exception:
            pass
    return True


def _msg_inject(session, to_label, text, timeout_s,
                expect_reply=False, reply_to=None,
                submit_delay=_MSG_SUBMIT_DELAY_DEFAULT, message_id=None, sender=None,
                thread_id=None, reference_ids=None):
    """Inject [camc msg#<id>]: marker into pane. Logs ledger sent/delivered.

    Returns (msg_id, ok). On delivery failure, logs deliver_failed and
    returns ok=False; caller decides the user-facing exit behavior.

    Wire format:
      [camc msg#<id>]: [from:<name>#<id>][to:<name>#<id>][reply_to:<id>] <text>
    Each attribution block is omitted independently when the corresponding
    identity can't be resolved. When blocks resolve they sit adjacent
    (no inter-block space). When at least one resolves there is exactly
    one space before the user text. When none resolve, the payload
    reduces to the bare anchor form `[camc msg#<id>]: <text>`.
    Display references are eight hex characters normally and extend on
    collisions. Durable IDs remain complete; waiting also accepts old markers.

    If `expect_reply` is True, the wire payload also appends a
    receiver-facing instruction line telling the agent to finish via
    `camc msg reply <msg_id> -t "..."` rather than chatting back. The
    sent ledger record records `expect_reply: true` so `camc msg wait`
    can switch to ledger-polling instead of pane-scrape.

    If `reply_to=<original_msg_id>` is set, the wire includes a
    `[reply_to:<id>]` correlation block and the sent record records
    `reply_to`. NOTE: V0 mailbox/thread `camc msg reply` no longer uses
    this — replies reuse the same [camc msg#<thread>] anchor instead of
    minting a new id. The kwarg is kept for legacy callers / forward
    compat with non-thread inter-process correlation.
    """
    msg_id = message_id or uuid4().hex
    ledger_id = thread_id or msg_id
    from camc_pkg.server_client import cam_message_ids, cam_short_message_id
    ids = set(cam_message_ids() if reference_ids is None else reference_ids)
    ids.update(value for value in (msg_id, ledger_id, reply_to) if value)
    display_id = cam_short_message_id(ledger_id, ids)
    existing_turn = next((turn for turn in _msg_thread_turns(ledger_id)
                          if turn.get("message_id") == msg_id), None) if thread_id else None
    seq = (existing_turn["seq"] if existing_turn else
           _msg_thread_seq(ledger_id) + 1) if thread_id else 1
    if sender is None:
        sender = _msg_sender_identity()
    target = _msg_target_identity(to_label)
    prefix = _msg_sender_prefix(sender) + _msg_target_prefix(target)
    if reply_to:
        prefix += "[reply_to:%s]" % _msg_clean_header_value(cam_short_message_id(reply_to, ids))
    body = text
    if expect_reply:
        body = body + (_MSG_REPLY_INSTRUCTION % cam_short_message_id(msg_id, ids))
    wire_text = (prefix + " " + body) if prefix else body
    payload = "[camc msg#%s]: %s" % (display_id, wire_text)
    sent_record = {
        "msg_id": ledger_id, "to": to_label, "tmux_session": session,
        "text": text, "status": "sent", "timeout_s": timeout_s,
    }
    if thread_id:
        sent_record["message_id"] = msg_id
    if sender:
        sent_record.update(sender)
    if target:
        sent_record.update(target)
    if expect_reply:
        sent_record["expect_reply"] = True
    if reply_to:
        sent_record["reply_to"] = reply_to
    _msg_ledger_append(sent_record)

    # V0 thread/mailbox: append a turn + delivery to the recipient
    # mailbox. These are append-only and source-of-truth for `camc msg
    # read`; the legacy sent/delivered status records above are kept for
    # backward compatibility with `wait`/`show`/`list`.
    from_id = (sender or {}).get("sender_id", "") if sender else ""
    from_name = (sender or {}).get("sender_name", "") if sender else ""
    to_id = (target or {}).get("target_id", "") if target else ""
    to_name = (target or {}).get("target_name", "") if target else ""
    mailbox_id = _msg_mailbox_id_for_target(target, session, to_label)
    turn_record = {
        "record": "turn", "schema": _MSG_SCHEMA,
        "msg_id": ledger_id, "seq": seq, "kind": "message",
        "from_id": from_id, "from_name": from_name,
        "to_id": to_id, "to_name": to_name,
        "text": text,
    }
    if thread_id:
        turn_record.update(message_id=msg_id, reply_to=reply_to)
    if not existing_turn:
        _msg_ledger_append(turn_record)
    _msg_ledger_append({
        "record": "delivery", "schema": _MSG_SCHEMA,
        "msg_id": ledger_id, "seq": seq,
        "mailbox_id": mailbox_id,
        "to_id": to_id, "to_name": to_name,
    })

    if not _msg_submit_notification(session, payload, ledger_id, target,
                                    submit_delay=submit_delay):
        _msg_ledger_append({"msg_id": ledger_id, "status": "deliver_failed"})
        return (msg_id, False)
    _msg_ledger_append({"msg_id": ledger_id, "status": "delivered"})
    return (msg_id, True)


def _msg_wait_loop(session, msg_id, timeout_s, tool_busy=None,
                   poll=5.0, stable_for=4):
    """Poll the target pane until the reply for msg_id stabilises.

    Returns (reply_text, status):
      ("...", "replied")          stable reply found
      (None, "reply_not_stable")  timeout after the marker was at least once seen
      (None, "no_marker")         timeout without ever seeing the marker
    """
    from camc_pkg.server_client import cam_message_ids, cam_message_references
    ids = cam_message_ids() if re.fullmatch(r'[0-9a-fA-F]{9,128}', msg_id) else set()
    references = cam_message_references(msg_id, ids)
    anchor = re.compile(r"\[camc msg#(?:%s)\]:" %
                        "|".join(re.escape(value) for value in references))
    deadline = time.time() + timeout_s
    last_hash, stable_count, saw_marker_ever = None, 0, False
    last_reply_text = None
    last_screen_hash, screen_stable_count = None, 0
    full_capture_mode = False
    tried_initial_full_capture = False

    def _screen_static_enough(screen_text):
        nonlocal last_screen_hash, screen_stable_count
        screen_h = hashlib.md5((screen_text or "").encode("utf-8")).hexdigest()
        if screen_h == last_screen_hash:
            screen_stable_count += 1
        else:
            screen_stable_count, last_screen_hash = 0, screen_h
        return screen_stable_count >= stable_for

    while time.time() < deadline:
        cap = capture_tmux(session, lines=0 if full_capture_mode else 500)
        if not cap:
            if saw_marker_ever and last_reply_text and _screen_static_enough(cap):
                return (last_reply_text, "replied")
            time.sleep(poll); continue

        # Per-tick gate (re-verified, NOT memoized): the marker MUST be
        # in the current capture. If it scrolled off (very long reply
        # past the 500-line window), fall back to full scrollback capture
        # and stay there for this wait. This preserves the fast path for
        # normal replies while allowing long tool-heavy replies to settle.
        if not anchor.search(cap):
            should_try_full = saw_marker_ever or not tried_initial_full_capture
            if (not full_capture_mode) and should_try_full:
                tried_initial_full_capture = True
                full_cap = capture_tmux(session, lines=0)
                if full_cap and anchor.search(full_cap):
                    full_capture_mode = True
                    cap = full_cap
                else:
                    cap_for_static = full_cap or cap
                    if (saw_marker_ever and last_reply_text
                            and _screen_static_enough(cap_for_static)):
                        return (last_reply_text, "replied")
                    stable_count, last_hash = 0, None
                    time.sleep(poll); continue
            else:
                if (saw_marker_ever and last_reply_text
                        and _screen_static_enough(cap)):
                    return (last_reply_text, "replied")
                stable_count, last_hash = 0, None
                time.sleep(poll); continue
        saw_marker_ever = True
        last_screen_hash, screen_stable_count = None, 0

        # Extract reply: lines after the marker line.
        lines = cap.splitlines()
        idx = -1
        for i, ln in enumerate(lines):
            if anchor.search(ln):
                idx = i; break
        body = lines[idx + 1:]

        # Universal footer trim — drop only well-known TUI ornaments so
        # the hash tracks reply content. Tightened from "starts with
        # prompt char" to "EXACTLY a prompt char", which preserves
        # legitimate markdown blockquote (`> quote`) and codex
        # placeholder content. Status-bar regex requires both leading
        # indent AND a path-like suffix, which preserves math/product
        # lines (`F = m · a`, `5 · 3 = 15`).
        while body:
            raw = body[-1]
            t = raw.strip()
            if (not t
                or t in _MSG_PROMPT_CHARS                    # bare ❯ / › / >  (exact)
                or (t and t[0] in _MSG_TUI_PROMPT_PREFIXES)  # ❯/› + content (TUI placeholder)
                or "for shortcuts" in t
                or "esc to interrupt" in t
                or "context left" in t
                or "Press enter to continue" in t
                or _MSG_STATUS_BAR_RE.match(raw)             # "  model · ~/path"
                or _MSG_HRULE_RE.match(t)):                  # ─/━/═/-{4,}
                body.pop(); continue
            break
        text_out = "\n".join(body).rstrip()
        if not text_out:
            time.sleep(poll); continue
        last_reply_text = text_out

        # Generic busy-tail: any of these in the visible tail means the
        # agent is mid-tool-call / mid-thought, even if a static partial
        # reply is shown above. Block success.
        tail = "\n".join(lines[-40:])
        if _MSG_GENERIC_BUSY_RE.search(tail):
            stable_count, last_hash = 0, None
            time.sleep(poll); continue
        if tool_busy is not None and tool_busy.search(tail):
            stable_count, last_hash = 0, None
            time.sleep(poll); continue

        # Stability is tracked on the TRIMMED reply text. Status-bar
        # redraws no longer reset the count, but real reply changes do.
        h = hashlib.md5(text_out.encode("utf-8")).hexdigest()
        if h == last_hash:
            stable_count += 1
        else:
            stable_count, last_hash = 0, h

        if stable_count >= stable_for:
            return (text_out, "replied")
        time.sleep(poll)

    return (None, "reply_not_stable" if saw_marker_ever else "no_marker")


def _msg_find_replied(msg_id):
    """Scan ledger for a 'replied' record for msg_id. Return reply text or None."""
    for rec in _msg_ledger_iter(msg_id=msg_id):
        if rec.get("status") == "replied":
            return rec.get("reply", "")
    return None


# -- V0 mailbox/thread (camc-msg/1) ----------------------------------------
#
# msg_id is the THREAD id. seq increments under the same msg_id for each
# new turn (send=1, reply=2, follow-up=3, …). Existing status records
# (sent/delivered/replied/timeout) stay alongside the new record types so
# legacy `wait`/`show`/`list` keep working.

_MSG_SCHEMA = "camc-msg/1"


def _msg_thread_seq(msg_id):
    """Return the highest existing turn seq for msg_id (0 if no turn record)."""
    high = 0
    for rec in _msg_ledger_iter(msg_id=msg_id):
        if rec.get("record") == "turn":
            try:
                s = int(rec.get("seq", 0))
            except (TypeError, ValueError):
                s = 0
            if s > high:
                high = s
    return high


def _msg_thread_turns(msg_id):
    """Return all turn records for msg_id, sorted by seq ascending."""
    turns = [rec for rec in _msg_ledger_iter(msg_id=msg_id)
             if rec.get("record") == "turn"]
    turns.sort(key=lambda r: int(r.get("seq", 0) or 0))
    return turns


def _msg_mailbox_id_for_target(target_record, session, to_label):
    """Pick a mailbox_id for a delivery, preferring stable identifiers.

    Preference: agent:<id> > session:<tmux_session> > label:<arg-or-name>.
    """
    if target_record:
        tid = target_record.get("target_id") or ""
        if tid:
            return "agent:%s" % tid
    if session:
        return "session:%s" % session
    return "label:%s" % (to_label or "unknown")


def _msg_current_mailbox_candidates():
    """Return mailbox_id candidates for the CURRENT process / agent.

    Reuses _msg_sender_identity (TMUX env → agents.json). When no identity
    can be inferred (running from a normal shell), returns []; the caller
    decides whether to ask for `--for <mailbox>` explicitly.
    """
    sender = _msg_sender_identity()
    if not sender:
        return []
    cands = []
    sid = sender.get("sender_id") or ""
    sess = sender.get("sender_tmux_session") or ""
    name = sender.get("sender_name") or ""
    if sid:
        cands.append("agent:%s" % sid)
    if sess:
        cands.append("session:%s" % sess)
    if name:
        cands.append("label:%s" % name)
    return cands


def _msg_resolve_mailbox(label):
    """Turn an explicit `--for <label>` arg into a list of mailbox_id candidates.

    Tries to resolve the label as an agent (id prefix / name) first; falls
    back to interpreting the raw label as both a session name and a free
    label so the caller can match deliveries addressed via any of those.
    """
    if not label:
        return []
    cands = []
    try:
        agent = AgentStore().get(label)
    except Exception:
        agent = None
    if agent:
        aid = (agent.get("id") or "").strip()
        sess = (_sf(agent, "tmux_session", "") or "").strip()
        name = (_tf(agent, "name", "") or aid).strip()
        if aid:
            cands.append("agent:%s" % aid)
        if sess:
            cands.append("session:%s" % sess)
        if name:
            cands.append("label:%s" % name)
    else:
        # AgentStore couldn't resolve — caller may have passed a raw
        # agent_id, tmux session name, or free label. Cover all three so
        # deliveries written via any of those keys still match.
        cands.append("agent:%s" % label)
        cands.append("session:%s" % label)
        cands.append("label:%s" % label)
    return cands


def _msg_inbox(mailbox_candidates, include_read=False):
    """Walk the ledger once and return [(delivery, turn, is_read), …] for mailbox.

    Default: unread only. With include_read=True: every delivery for the
    mailbox. Sorted oldest-first by delivery ts (insertion order is a fine
    fallback when ts is missing).
    """
    if not mailbox_candidates:
        return []
    cand_set = set(mailbox_candidates)
    deliveries = []
    reads = set()
    turns_by_key = {}
    for rec in _msg_ledger_iter():
        rt = rec.get("record")
        if rt == "delivery" and rec.get("mailbox_id") in cand_set:
            deliveries.append(rec)
        elif rt == "read" and rec.get("mailbox_id") in cand_set:
            reads.add((rec.get("msg_id"), rec.get("seq"), rec.get("mailbox_id")))
        elif rt == "turn":
            turns_by_key[(rec.get("msg_id"), rec.get("seq"))] = rec
    out = []
    for d in deliveries:
        key = (d.get("msg_id"), d.get("seq"), d.get("mailbox_id"))
        is_read = key in reads
        if include_read or not is_read:
            turn = turns_by_key.get((d.get("msg_id"), d.get("seq")))
            out.append((d, turn, is_read))
    out.sort(key=lambda t: t[0].get("ts") or "")
    return out


def _msg_mark_read(msg_id, seq, mailbox_id):
    """Append a read record (idempotent at the wire level — duplicates are OK)."""
    _msg_ledger_append({
        "record": "read", "schema": _MSG_SCHEMA,
        "msg_id": msg_id, "seq": seq, "mailbox_id": mailbox_id,
    })


def _msg_other_side_recipient(msg_id, current_sender):
    """Determine the recipient (id, name, optional session) for the next reply.

    Rule: pick the OTHER party of the highest-seq turn record (NOT just
    insertion order — out-of-order ledger appends would otherwise route
    to the wrong party). If the current agent is the `from` of that turn,
    recipient is its `to`; otherwise recipient is its `from` (the common
    case — we received that turn and are replying to its sender). Falls
    back to the original sent record's `sender_*` fields when no turn
    records exist (legacy ledger), so we keep working on threads that
    pre-date the V0 schema.
    """
    turns = _msg_thread_turns(msg_id)  # sorted ascending by seq
    last_turn = turns[-1] if turns else None
    if last_turn is None:
        sent = _msg_find_sent(msg_id)
        if not sent:
            return None
        return {
            "id": sent.get("sender_id") or "",
            "name": sent.get("sender_name") or "",
            "session": sent.get("sender_tmux_session") or "",
        }
    cur_id = (current_sender or {}).get("sender_id") or ""
    cur_name = (current_sender or {}).get("sender_name") or ""
    is_from = (
        (cur_id and cur_id == last_turn.get("from_id"))
        or (cur_name and cur_name == last_turn.get("from_name"))
    )
    if is_from:
        return {
            "id": last_turn.get("to_id") or "",
            "name": last_turn.get("to_name") or "",
            "session": "",
        }
    return {
        "id": last_turn.get("from_id") or "",
        "name": last_turn.get("from_name") or "",
        "session": "",
    }


def _msg_find_sent(msg_id):
    """Return the full 'sent' ledger record for msg_id, or None."""
    for rec in _msg_ledger_iter(msg_id=msg_id):
        if rec.get("status") == "sent":
            return rec
    return None


def _msg_wait_ledger(msg_id, timeout_s, poll=2.0):
    """Poll the ledger for a `replied` record on msg_id (Phase 1 async).

    Returns (reply_text, status):
      ("...", "replied")              recorded by `camc msg reply`
      (None, "reply_not_recorded")    timeout: receiver never ran reply

    Used when the original sent record has expect_reply=true. Cheaper
    and more deterministic than pane-scrape because the receiver agent
    explicitly commits the reply via `camc msg reply <id>` rather than
    leaving us to mine its UI.
    """
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        existing = _msg_find_replied(msg_id)
        if existing is not None:
            return (existing, "replied")
        time.sleep(poll)
    return (None, "reply_not_recorded")


def _msg_finalize_wait(to_label, msg_id, timeout_s, reply, status):
    """Append final ledger record, print user-facing output, exit.

    Shared between blocking `send` and async `wait` paths so the
    success/timeout surface stays identical (only the entry point differs).
    On reply, the `replied` record is appended only if not already
    present — protects against a parallel `wait` race or accidental
    double-finalize.

    V0 mailbox/thread: pane-scraped replies must also be recorded as a
    turn(seq=N+1) + delivery so `camc msg read <msg_id>` can replay the
    full thread. Derive from/to from the original sent record (original
    target → original sender), and skip if a reply turn already exists.
    """
    if status == "replied":
        if _msg_find_replied(msg_id) is None:
            _msg_ledger_append({
                "msg_id": msg_id, "status": "replied", "reply": reply,
            })
        # V0 thread: append a reply turn + delivery to original sender's
        # mailbox iff one isn't there yet. The sent record carries the
        # original sender_*/target_* metadata we need to flip the from/to.
        sent = _msg_find_sent(msg_id)
        if sent is not None:
            existing_seqs = {
                r.get("seq") for r in _msg_ledger_iter(msg_id=msg_id)
                if r.get("record") == "turn"
            }
            # Only add a reply turn if seq=1 was the only thing recorded.
            # If a downstream `camc msg reply` already wrote seq=2+, we
            # do not want to double-append a synthetic pane-scrape turn.
            if existing_seqs == {1} or not existing_seqs:
                next_seq = (max(existing_seqs) + 1) if existing_seqs else 2
                # original target → from (us, the responder)
                # original sender → to (recipient of the pane reply)
                from_id = sent.get("target_id", "") or ""
                from_name = sent.get("target_name", "") or ""
                to_id = sent.get("sender_id", "") or ""
                to_name = sent.get("sender_name", "") or ""
                if to_id:
                    mailbox_id = "agent:%s" % to_id
                elif sent.get("sender_tmux_session"):
                    mailbox_id = "session:%s" % sent.get("sender_tmux_session")
                elif to_name:
                    mailbox_id = "label:%s" % to_name
                else:
                    mailbox_id = "label:unknown"
                _msg_ledger_append({
                    "record": "turn", "schema": _MSG_SCHEMA,
                    "msg_id": msg_id, "seq": next_seq, "kind": "message",
                    "from_id": from_id, "from_name": from_name,
                    "to_id": to_id, "to_name": to_name,
                    "text": reply,
                })
                _msg_ledger_append({
                    "record": "delivery", "schema": _MSG_SCHEMA,
                    "msg_id": msg_id, "seq": next_seq,
                    "mailbox_id": mailbox_id,
                    "to_id": to_id, "to_name": to_name,
                })
        sys.stdout.write(reply + "\n")
        sys.stdout.flush()
        sys.exit(0)
    why = (
        "reply not stable" if status == "reply_not_stable"
        else "no reply recorded" if status == "reply_not_recorded"
        else "no marker seen"
    )
    _msg_ledger_append({
        "msg_id": msg_id, "status": "timeout", "reason": why,
        "elapsed_s": timeout_s,
    })
    from camc_pkg.server_client import cam_message_ids, cam_short_message_id
    display_id = cam_short_message_id(msg_id, cam_message_ids())
    sys.stdout.write(
        "[camc msg#%s] timed out after %ds (%s on '%s').\n"
        "  Check status later:  camc msg show %s\n"
        "  Recent messages:     camc msg list\n"
        "  Peek target's pane:  camc capture %s\n"
        % (display_id, timeout_s, why, to_label, display_id, to_label)
    )
    sys.stdout.flush()
    sys.exit(1)


def cmd_msg_send(args):
    """Send a message to another agent.

    Default mode blocks until the reply is stable, then prints reply on
    stdout and exits 0. With --no-wait, returns immediately after
    delivery, printing MSG_ID=<8hex> + STATUS=sent. The async caller
    then uses `camc msg wait <msg_id>` to retrieve the reply later.

    With --expect-reply, the wire payload appends a receiver-facing
    instruction telling the agent to finish the round-trip via `camc
    msg reply <msg_id>`; the sent record gets `expect_reply: true`,
    and any subsequent `camc msg wait` switches to ledger-polling
    instead of pane-scrape. Combines with --no-wait (Phase 1 async
    "fire-and-later"); without --no-wait, we send + block on ledger.
    """
    text = args.text
    timeout = max(int(getattr(args, "timeout", 600) or 600), 5)
    no_wait = bool(getattr(args, "no_wait", False))
    expect_reply = bool(getattr(args, "expect_reply", False))
    from camc_pkg.server_client import cam_message_ids, cam_short_message_id
    ids = cam_message_ids()

    target, session, tool_busy = _msg_resolve_session(args.to)
    if not session:
        sys.stderr.write("camc msg: target '%s' has no tmux session\n" % args.to)
        sys.exit(1)

    msg_id, ok = _msg_inject(session, args.to, text, timeout,
                             expect_reply=expect_reply,
                             submit_delay=_msg_submit_delay(target), reference_ids=ids)
    if not ok:
        sys.stderr.write("camc msg: failed to deliver to '%s'\n" % args.to)
        sys.exit(1)

    if no_wait:
        # Async: only "delivered to tmux pane", NOT "received/read by target".
        # Caller picks up reply later via `camc msg wait <msg_id>`.
        out = "MSG_ID=%s\nSTATUS=sent\n" % cam_short_message_id(msg_id, ids)
        if expect_reply:
            out += "EXPECT_REPLY=yes\n"
        sys.stdout.write(out)
        sys.stdout.flush()
        sys.exit(0)

    # Blocking: ledger-poll for expect_reply, pane-scrape otherwise.
    if expect_reply:
        reply, status = _msg_wait_ledger(msg_id, timeout)
    else:
        reply, status = _msg_wait_loop(session, msg_id, timeout,
                                       tool_busy=tool_busy)
    _msg_finalize_wait(args.to, msg_id, timeout, reply, status)


def cmd_msg_wait(args):
    """Wait for a reply to a previously-sent message id.

    If the ledger already has a 'replied' record for this id, prints
    that reply and exits 0 immediately. Otherwise: when the original
    sent record has `expect_reply: true`, polls the LEDGER for a
    `replied` record (Phase 1 async); otherwise scrapes the recorded
    tmux session pane until the reply stabilises or timeout.
    """
    args.msg_id = _msg_resolve_reference(args.msg_id)
    from camc_pkg.server_client import cam_server_wait
    server_exit = cam_server_wait(args)
    if server_exit is not None:
        raise SystemExit(server_exit)
    msg_id = args.msg_id
    timeout = max(int(getattr(args, "timeout", 600) or 600), 5)

    existing = _msg_find_replied(msg_id)
    if existing is not None:
        sys.stdout.write(existing + "\n")
        sys.stdout.flush()
        sys.exit(0)

    sent_record = _msg_find_sent(msg_id)
    if not sent_record:
        sys.stderr.write(
            "camc msg: no sent record for '%s' — nothing to wait on\n" % msg_id)
        sys.exit(1)
    to_label = sent_record.get("to") or msg_id
    expect_reply = bool(sent_record.get("expect_reply"))

    if expect_reply:
        reply, status = _msg_wait_ledger(msg_id, timeout)
    else:
        session = sent_record.get("tmux_session")
        if not session:
            sys.stderr.write(
                "camc msg: no tmux session in sent record for '%s'\n" % msg_id)
            sys.exit(1)
        # Refresh tool_busy from current registry if target still resolvable.
        _, _, tool_busy = _msg_resolve_session(to_label)
        reply, status = _msg_wait_loop(session, msg_id, timeout, tool_busy=tool_busy)

    _msg_finalize_wait(to_label, msg_id, timeout, reply, status)


def cmd_msg_reply(args):
    """Reply to a thread under msg_id — append seq=N+1 turn + delivery.

    V0 mailbox/thread semantics:
      - msg_id is the THREAD id; replies do NOT mint a new logical id.
      - Compute next_seq = max(turn.seq for msg_id) + 1.
      - Recipient is the OTHER party of the most recent turn (falls back
        to the original sent record's sender_* for legacy ledgers that
        pre-date the V0 schema).
      - Append turn(seq=N+1) and delivery records — these are the
        source of truth for `camc msg read`.
      - For first reply only, also append legacy status=replied so
        existing `wait` keeps working. Subsequent replies just append
        another turn — no idempotency block.
      - Best-effort tmux notification reuses the SAME [camc msg#<id>]
        thread marker (no new logical id, no `reply_to:` block).
    """
    args.msg_id = _msg_resolve_reference(args.msg_id)
    from camc_pkg.server_client import cam_server_reply, cam_message_ids, cam_short_message_id
    server_exit = cam_server_reply(args)
    if server_exit is not None:
        raise SystemExit(server_exit)
    orig_msg_id = args.msg_id
    text = args.text
    ids = cam_message_ids()

    sent_record = _msg_find_sent(orig_msg_id)
    has_turn = any(r.get("record") == "turn"
                   for r in _msg_ledger_iter(msg_id=orig_msg_id))
    if not sent_record and not has_turn:
        sys.stderr.write(
            "camc msg: no sent record for '%s' — nothing to reply to\n"
            % orig_msg_id)
        sys.exit(1)

    current_sender = _msg_sender_identity()
    from_id = (current_sender or {}).get("sender_id", "")
    from_name = (current_sender or {}).get("sender_name", "")

    recipient = _msg_other_side_recipient(orig_msg_id, current_sender) or {}
    to_id = recipient.get("id", "")
    to_name = recipient.get("name", "")

    next_seq = _msg_thread_seq(orig_msg_id) + 1

    # Resolve recipient to a session for the best-effort wire injection.
    # Preference: id > session > name (stable → human-readable). First
    # candidate that yields a session wins.
    recipient_session = None
    recipient_agent = None
    target_for_inject = None
    for label in (recipient.get("id"),
                  recipient.get("session"),
                  recipient.get("name")):
        if not label:
            continue
        resolved_agent, sess, _ = _msg_resolve_session(label)
        if sess:
            recipient_session = sess
            recipient_agent = resolved_agent
            target_for_inject = _msg_target_identity(label)
            break

    # Build mailbox_id for the delivery record. Same preference order.
    if to_id:
        mailbox_id = "agent:%s" % to_id
    elif recipient_session:
        mailbox_id = "session:%s" % recipient_session
    elif to_name:
        mailbox_id = "label:%s" % to_name
    else:
        mailbox_id = "label:unknown"

    # 1) Source-of-truth records for `camc msg read`.
    _msg_ledger_append({
        "record": "turn", "schema": _MSG_SCHEMA,
        "msg_id": orig_msg_id, "seq": next_seq, "kind": "message",
        "from_id": from_id, "from_name": from_name,
        "to_id": to_id, "to_name": to_name,
        "text": text,
    })
    _msg_ledger_append({
        "record": "delivery", "schema": _MSG_SCHEMA,
        "msg_id": orig_msg_id, "seq": next_seq,
        "mailbox_id": mailbox_id,
        "to_id": to_id, "to_name": to_name,
    })

    # 2) Legacy first-reply compat: `wait` looks for status=replied.
    #    Subsequent replies do NOT add another replied record.
    is_first_reply = _msg_find_replied(orig_msg_id) is None
    if is_first_reply:
        _msg_ledger_append({
            "msg_id": orig_msg_id, "status": "replied", "reply": text,
        })

    # 3) Best-effort wire notification: SAME thread msg_id (no new id,
    #    no [reply_to:…] block — the marker IS the thread). Failure is
    #    non-fatal because the mailbox already has the message.
    if recipient_session:
        prefix = (_msg_sender_prefix(current_sender)
                  + _msg_target_prefix(target_for_inject))
        wire_text = (prefix + " " + text) if prefix else text
        payload = "[camc msg#%s]: %s" % (cam_short_message_id(orig_msg_id, ids), wire_text)
        try:
            notified = _msg_submit_notification(
                recipient_session, payload, orig_msg_id, target_for_inject,
                submit_delay=_msg_submit_delay(recipient_agent))
        except Exception:
            notified = False
        if not notified:
            sys.stderr.write(
                "camc msg: reply saved to mailbox; terminal notification failed\n")

    sys.stdout.write(
        "REPLIED_TO=%s\nSEQ=%d\nMAILBOX=%s\n"
        % (cam_short_message_id(orig_msg_id, ids), next_seq, mailbox_id)
    )
    sys.stdout.flush()
    sys.exit(0)


def cmd_msg_read(args):
    """Inbox / thread replay / next-unread for V0 mailbox.

    Forms:
      camc msg read                      list unread for current mailbox
      camc msg read --all                include read messages in listing
      camc msg read --next [--mark]      print body of oldest unread
      camc msg read <msg_id> [--mark]    replay full thread, oldest first
      camc msg read --for <label>        explicit mailbox (id/name/session)
      camc msg read --json               stable JSON for tests
    """
    json_out = bool(getattr(args, "json_out", False))
    mark = bool(getattr(args, "mark", False))
    next_msg = bool(getattr(args, "next_msg", False))
    all_msgs = bool(getattr(args, "all_msgs", False))
    msg_id_arg = getattr(args, "msg_id", None)
    if msg_id_arg:
        msg_id_arg = _msg_resolve_reference(msg_id_arg)
    for_label = getattr(args, "for_label", None)

    # Resolve mailbox candidates lazily — pure thread replay (msg_id given,
    # no --mark) does NOT require a mailbox identity, so humans/scripts
    # outside tmux can `camc msg read <msg_id>` without --for. Only inbox
    # listing, --next, and --mark need a mailbox.
    if for_label:
        cands = _msg_resolve_mailbox(for_label)
    else:
        cands = _msg_current_mailbox_candidates()

    needs_mailbox = (not msg_id_arg) or mark
    if needs_mailbox and not cands:
        sys.stderr.write(
            "camc msg: no mailbox identity for current process; "
            "specify --for <agent>\n")
        sys.exit(1)

    # ---- thread replay (msg_id given) -----------------------------------
    if msg_id_arg:
        turns = _msg_thread_turns(msg_id_arg)
        if not turns:
            sys.stderr.write("camc msg: no thread for '%s'\n" % msg_id_arg)
            sys.exit(1)
        if json_out:
            sys.stdout.write(json.dumps([
                {"msg_id": t.get("msg_id"), "seq": t.get("seq"),
                 "from_id": t.get("from_id", ""),
                 "from_name": t.get("from_name", ""),
                 "to_id": t.get("to_id", ""),
                 "to_name": t.get("to_name", ""),
                 "text": t.get("text", ""),
                 "ts": t.get("ts", "")}
                for t in turns
            ], ensure_ascii=False) + "\n")
        else:
            for t in turns:
                fl = t.get("from_name") or t.get("from_id") or "?"
                tl = t.get("to_name") or t.get("to_id") or "?"
                sys.stdout.write("--- seq=%s %s -> %s [%s] ---\n%s\n\n"
                                 % (t.get("seq", "?"), fl, tl,
                                    (t.get("ts") or "")[:19],
                                    t.get("text", "")))
        if mark:
            cand_set = set(cands)
            already = set()
            for rec in _msg_ledger_iter(msg_id=msg_id_arg):
                if (rec.get("record") == "read"
                        and rec.get("mailbox_id") in cand_set):
                    already.add((rec.get("seq"), rec.get("mailbox_id")))
            for rec in _msg_ledger_iter(msg_id=msg_id_arg):
                if (rec.get("record") == "delivery"
                        and rec.get("mailbox_id") in cand_set):
                    key = (rec.get("seq"), rec.get("mailbox_id"))
                    if key not in already:
                        _msg_mark_read(msg_id_arg, rec.get("seq"),
                                       rec.get("mailbox_id"))
                        already.add(key)
        sys.stdout.flush()
        sys.exit(0)

    # ---- inbox listing / --next ----------------------------------------
    inbox = _msg_inbox(cands, include_read=all_msgs)
    if not json_out:
        from camc_pkg.server_client import cam_message_ids, cam_short_message_id
        ids = cam_message_ids()

    if next_msg:
        unread = [(d, t) for d, t, is_read in inbox if not is_read]
        if not unread:
            sys.stderr.write("camc msg: no unread messages\n")
            sys.exit(1)
        d, t = unread[0]
        text = (t or {}).get("text", "")
        from_label = ((t or {}).get("from_name")
                      or (t or {}).get("from_id") or "")
        if json_out:
            sys.stdout.write(json.dumps({
                "msg_id": d.get("msg_id"), "seq": d.get("seq"),
                "from_id": (t or {}).get("from_id", ""),
                "from_name": (t or {}).get("from_name", ""),
                "text": text, "ts": (t or {}).get("ts", ""),
            }, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(
                "MSG_ID=%s\nSEQ=%s\nFROM=%s\nTS=%s\nTEXT=\n%s\n"
                % (cam_short_message_id(d.get("msg_id"), ids), d.get("seq"), from_label,
                   (t or {}).get("ts") or "", text)
            )
        if mark:
            _msg_mark_read(d.get("msg_id"), d.get("seq"),
                           d.get("mailbox_id"))
        sys.stdout.flush()
        sys.exit(0)

    # plain listing (with or without --all)
    if json_out:
        sys.stdout.write(json.dumps([
            {"msg_id": d.get("msg_id"), "seq": d.get("seq"),
             "from_id": (t or {}).get("from_id", ""),
             "from_name": (t or {}).get("from_name", ""),
             "ts": (t or {}).get("ts") or "",
             "preview": ((t or {}).get("text", "") or "").replace("\n", " ")[:80],
             "read": is_read}
            for d, t, is_read in inbox
        ], ensure_ascii=False) + "\n")
    else:
        if not inbox:
            sys.stdout.write("(inbox empty)\n")
        else:
            width = max([9] + [len(cam_short_message_id(d.get("msg_id") or "", ids))
                               for d, _, _ in inbox])
            sys.stdout.write("%-1s  %-*s  %-4s  %-19s  %-25s  %s\n"
                             % ("R", width, "MSG_ID", "SEQ", "TS", "FROM", "PREVIEW"))
            for d, t, is_read in inbox:
                marker = "*" if is_read else " "
                preview = ((t or {}).get("text", "") or "").splitlines()
                preview = (preview[0] if preview else "")[:50]
                from_label = ((t or {}).get("from_name")
                              or (t or {}).get("from_id") or "")[:25]
                sys.stdout.write("%-1s  %-*s  %-4s  %-19s  %-25s  %s\n" % (
                    marker, width, cam_short_message_id(d.get("msg_id") or "", ids),
                    d.get("seq", ""),
                    ((t or {}).get("ts") or "")[:19],
                    from_label, preview,
                ))
    # --mark applies to whichever output mode (json or plain): mark every
    # currently-unread item we just listed.
    if mark:
        for d, _, is_read in inbox:
            if not is_read:
                _msg_mark_read(d.get("msg_id"), d.get("seq"),
                               d.get("mailbox_id"))
    sys.stdout.flush()
    sys.exit(0)


# ===========================================================================
# Cron (P0)
# ===========================================================================

def _cmd_cron_add_loop(args):
    """Persist a loop into ~/.cam/loops/<owner>/agent.loop.json."""
    from camc_pkg.cron_loop import (
        LoopStore, build_loop, resolve_owner,
        OwnerNotFound, DuplicateLoopName, CorruptLoopFile, _agent_field,
    )

    # Validation per spec: --loop requires --owner, --prompt[-file],
    # --name, exactly one schedule. Rejects --shell and -- argv.
    if not args.name:
        sys.stderr.write("camc cron add --loop: --name is required\n"); sys.exit(1)
    if not args.owner:
        sys.stderr.write("camc cron add --loop: --owner is required\n"); sys.exit(1)
    if args.shell_cmd or (args.cmd_argv and any(t != "--" for t in args.cmd_argv)):
        sys.stderr.write(
            "camc cron add --loop: --shell and `-- COMMAND...` are not "
            "allowed in loop mode (loops send prompt text only)\n")
        sys.exit(1)
    prompt_text = args.prompt or ""
    if args.prompt_file:
        if args.prompt:
            sys.stderr.write(
                "camc cron add --loop: --prompt and --prompt-file are "
                "mutually exclusive\n")
            sys.exit(1)
        try:
            with open(os.path.expanduser(args.prompt_file), "r") as f:
                prompt_text = f.read()
        except OSError as e:
            sys.stderr.write(
                "camc cron add --loop: --prompt-file unreadable: %s\n" % e)
            sys.exit(1)
    if not prompt_text.strip():
        sys.stderr.write(
            "camc cron add --loop: --prompt or --prompt-file is required\n")
        sys.exit(1)

    try:
        if args.every:
            schedule = parse_every(args.every)
        elif args.daily:
            schedule = parse_daily(args.daily)
        elif args.at_time:
            schedule = parse_at(args.at_time)
        elif args.in_dur:
            schedule = parse_in(args.in_dur)
        else:
            sys.stderr.write(
                "camc cron add --loop: one schedule preset is required\n")
            sys.exit(1)
    except ValueError as e:
        sys.stderr.write("camc cron add --loop: %s\n" % e); sys.exit(1)

    try:
        owner = resolve_owner(args.owner)
    except OwnerNotFound as e:
        sys.stderr.write("camc cron add --loop: %s\n" % e); sys.exit(1)

    loop = build_loop(
        args.name, schedule, prompt_text, owner,
        max_attempts=args.max_attempts,
    )
    owner_id = owner.get("id") or ""
    owner_name = _agent_field(owner, "name") or ""
    tmux_session = _agent_field(owner, "tmux_session") or ""
    store = LoopStore(owner_id, owner_name=owner_name,
                      tmux_session=tmux_session)
    try:
        store.add(loop)
    except DuplicateLoopName:
        sys.stderr.write(
            "camc cron add --loop: a loop named '%s' already exists for "
            "owner '%s'\n" % (args.name, owner_id))
        sys.exit(1)
    except CorruptLoopFile as e:
        sys.stderr.write(
            "camc cron add --loop: loop file corrupt, refused: %s\n" % e)
        sys.exit(1)
    sys.stdout.write(
        "added agent loop %s (%s)\nowner: %s (%s)\nexecutor: host-tick\n"
        % (loop["name"], loop["id"], owner_name or "(unnamed)", owner_id))
    if _same_host(owner.get("hostname") or "", _hostname()):
        ensure_cron_scheduler(wait=False)
    sys.exit(0)


def _cmd_cron_list_loop(args):
    """List loops for one owner. Emits the stable JSON envelope
    Desktop parses as ``loopParsed.loops``."""
    from camc_pkg.cron_loop import (
        LoopStore, resolve_owner, OwnerNotFound, CorruptLoopFile,
        _agent_field,
    )
    if not args.owner:
        sys.stderr.write("camc cron list --loop: --owner is required\n"); sys.exit(1)
    try:
        owner = resolve_owner(args.owner)
    except OwnerNotFound as e:
        # Mirror Desktop's expected shape so renderer can show "no loops"
        # rather than crash on the error envelope.
        if getattr(args, "json_out", False):
            sys.stdout.write(json.dumps(
                {"agent_id": args.owner, "count": 0, "loops": [],
                 "error": str(e)}) + "\n")
            sys.exit(1)
        sys.stderr.write("camc cron list --loop: %s\n" % e); sys.exit(1)
    owner_id = owner.get("id") or ""
    owner_name = _agent_field(owner, "name") or ""
    store = LoopStore(owner_id, owner_name=owner_name)
    try:
        envelope = store.load()
    except CorruptLoopFile as e:
        sys.stderr.write(
            "camc cron list --loop: loop file corrupt: %s\n" % e)
        sys.exit(1)
    loops = envelope.get("loops", [])
    if loops and _same_host(owner.get("hostname") or "", _hostname()):
        ensure_cron_scheduler(wait=False)
    if getattr(args, "json_out", False):
        # Project the stored schema into the Desktop-stable shape:
        # top-level id/name/owner/enabled/schedule/prompt/next_due_at/
        # last_status/last_due_at/last_run_id. Keep the rich nested
        # blocks (action, policy, state) too so future Desktop reads
        # can still introspect — this is an additive projection, not
        # a replacement. ``last_run_id`` is exposed as the most
        # recent ``msg_id`` returned by ``camc msg send`` because that
        # is the run identifier the loop produces; ``null`` when the
        # loop has never fired.
        projected = []
        for L in loops:
            sched = L.get("schedule") or {}
            action = L.get("action") or {}
            st = L.get("state") or {}
            projected.append({
                "id": L.get("id"),
                "name": L.get("name"),
                "owner": L.get("owner"),
                "enabled": bool(L.get("enabled", True)),
                "schedule": sched,
                "prompt": action.get("text", ""),
                "next_due_at": sched.get("next_due_at"),
                "last_status": st.get("last_status"),
                "last_due_at": st.get("last_due_at"),
                "last_run_id": st.get("last_msg_id"),
                # Nested blocks kept for forward-compat.
                "action": action,
                "policy": L.get("policy"),
                "state": st,
            })
        sys.stdout.write(json.dumps({
            "agent_id": owner_id,
            "agent_name": owner_name,
            "count": len(projected),
            "loops": projected,
        }, ensure_ascii=False) + "\n")
        sys.exit(0)
    if not loops:
        sys.stdout.write("No agent loops for %s.\n" % (owner_name or owner_id))
        sys.exit(0)
    sys.stdout.write("%-9s  %-20s  %-15s  %-3s  %-19s  %-9s  %s\n" % (
        "ID", "NAME", "SCHED", "EN", "NEXT", "LAST", "MSG"))
    for L in loops:
        sched = L.get("schedule") or {}
        kind = sched.get("type", "?")
        if kind == "interval":
            n = int(sched.get("every_seconds") or 0)
            sched_str = (
                "every %dh" % (n // 3600) if n and n % 3600 == 0
                else "every %dm" % (n // 60) if n else "interval"
            )
        elif kind == "daily":
            sched_str = "daily %s" % (sched.get("time") or "??:??")
        elif kind == "once":
            sched_str = "once @ %s" % (sched.get("run_at") or "?")
        else:
            sched_str = kind
        st = L.get("state") or {}
        sys.stdout.write("%-9s  %-20s  %-15s  %-3s  %-19s  %-9s  %s\n" % (
            (L.get("id") or "")[:9],
            (L.get("name") or "")[:20],
            sched_str[:15],
            "y" if L.get("enabled", True) else "n",
            (sched.get("next_due_at") or "-")[:19],
            (st.get("last_status") or "-")[:9],
            (st.get("last_msg_id") or "-"),
        ))
    sys.exit(0)


def _cmd_cron_rm_loop(args):
    from camc_pkg.cron_loop import (
        LoopStore, resolve_owner, OwnerNotFound, CorruptLoopFile,
        AmbiguousLoopKey, _agent_field,
    )
    if not args.owner:
        sys.stderr.write("camc cron rm --loop: --owner is required\n"); sys.exit(1)
    if not args.id_or_name:
        sys.stderr.write(
            "camc cron rm --loop: <id-or-name> is required\n"); sys.exit(1)
    try:
        owner = resolve_owner(args.owner)
    except OwnerNotFound as e:
        sys.stderr.write("camc cron rm --loop: %s\n" % e); sys.exit(1)
    owner_id = owner.get("id") or ""
    owner_name = _agent_field(owner, "name") or ""
    store = LoopStore(owner_id, owner_name=owner_name)
    try:
        removed = store.remove(args.id_or_name)
    except CorruptLoopFile as e:
        sys.stderr.write(
            "camc cron rm --loop: loop file corrupt, refused: %s\n" % e)
        sys.exit(1)
    except AmbiguousLoopKey as e:
        sys.stderr.write(
            "camc cron rm --loop: ambiguous prefix %r — %s\n"
            % (e.key, ", ".join(e.matches)))
        sys.exit(1)
    if not removed:
        sys.stderr.write(
            "camc cron rm --loop: no loop matched '%s' for owner '%s'\n"
            % (args.id_or_name, owner_id))
        sys.exit(1)
    archive_path = store.archive(removed, "manual_remove")
    from camc_pkg.cron_loop import append_loop_run
    append_loop_run(owner_id, {
        "event": "loop_removed",
        "loop_id": removed.get("id"),
        "loop_name": removed.get("name"),
        "archive_path": archive_path or "",
    })
    sys.stdout.write(
        "removed agent loop %s (%s) for owner %s\n"
        % (removed.get("name"), removed.get("id"), owner_id))
    sys.exit(0)


def cmd_api(args):
    """API profile dispatch: list / status / check / default."""
    sub = getattr(args, "api_cmd", None)
    if sub == "list":
        cmd_api_list(args)
    elif sub == "status":
        cmd_api_status(args)
    elif sub == "check":
        cmd_api_check(args)
    elif sub == "default":
        cmd_api_default(args)
    else:
        sys.stderr.write(
            "usage: camc api {list,status,check,default} ...\n"
            "  list [--all]              list configured APIs\n"
            "  status [NAME] [--tool TOOL] cache usage and email alert status\n"
            "  check                     ping provider and refresh enabled flags\n"
            "  default {set,clear,show}  per-tool default API (empty = login)\n"
        )
        sys.exit(1)


def cmd_api_list(args):
    from camc_pkg.api_store import ensure_ready, list_apis
    data = ensure_ready()
    rows = list_apis(data, show_all=bool(getattr(args, "all", False)))
    if _want_json(args):
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No APIs configured (edit ~/.cam/api-models.json)")
        return
    for row in rows:
        aliases = row.get("aliases") or []
        alias_s = (" aliases=%s" % ",".join(aliases)) if aliases else ""
        endpoints = row.get("available_endpoints") or []
        endpoint_s = (" endpoints=%s" % ",".join(endpoints)) if endpoints else ""
        tools = row.get("tools") or []
        tool_s = (" tools=%s" % ",".join(tools)) if tools else ""
        en = "enabled" if row.get("enabled") is not False else "disabled"
        print("%-18s %-40s %s%s%s%s" % (
            row.get("name"), row.get("model"), en, alias_s, endpoint_s, tool_s))


def cmd_api_status(args):
    """Read API usage snapshots without touching agent state or sending mail."""
    from camc_pkg.api_store import api_cache_status, load_api_models, resolve_api_name
    name = getattr(args, "name", None)
    if name:
        try:
            name = resolve_api_name(load_api_models(), name)
        except (OSError, ValueError) as exc:
            print_error(str(exc))
            sys.exit(1)
    rows = api_cache_status(name, getattr(args, "tool", None))
    if _want_json(args):
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No API cache usage reported yet (collected by new API proxies).")
        return
    print("%-22s %-7s %-9s %-14s %-8s %-10s %s" % (
        "API", "TOOL", "CACHE", "STATUS", "MIN", "REQUESTS", "EMAIL / UPDATED"))
    for row in rows:
        ratio = row.get("hit_rate")
        print("%-22s %-7s %-9s %-14s %-8s %-10s %s / %s" % (
            row["api"], row.get("tool") or "-",
            "unknown" if ratio is None else "%.1f%%" % (ratio * 100),
            row.get("state") or "-", "%.1f%%" % (row.get("threshold", 0) * 100),
            "%s/%s" % (row.get("observed_requests", 0), row.get("window_requests", 0)),
            (row.get("email") or {}).get("status", "not_sent"),
            _time_ago(_iso_from_ts(row.get("updated_at") or 0))))
        print("  model=%s provider=%s" % (row.get("model") or "-", row.get("provider") or "-"))


def cmd_api_check(args):
    from camc_pkg.api_store import check_provider, ensure_ready
    data = ensure_ready()
    try:
        result = check_provider(data, provider_id=getattr(args, "provider", None))
    except ValueError as exc:
        print_error(str(exc))
        raise SystemExit(2)
    if _want_json(args):
        print(json.dumps(result, indent=2))
        if result.get("error") and not result.get("reachable"):
            sys.exit(1)
        return
    if result.get("error") and not result.get("reachable"):
        print_error(result.get("error"))
        sys.exit(1)
    print("Provider %s: reachable (%d models, token=%s, metadata=%d apis)" % (
        result.get("provider"), result.get("model_count"), result.get("token_source"),
        result.get("metadata_updated") or 0))
    if result.get("metadata_error"):
        print("  metadata sync: partial (%s)" % result.get("metadata_error"))
    for row in result.get("apis") or []:
        flag = "ok" if row.get("enabled") else "off"
        print("  %-18s %s (%s)" % (row.get("name"), flag, row.get("reason")))


def cmd_api_default(args):
    sub = getattr(args, "default_cmd", None)
    if sub == "set":
        cmd_api_default_set(args)
    elif sub == "clear":
        cmd_api_default_clear(args)
    elif sub == "show":
        cmd_api_default_show(args)
    else:
        sys.stderr.write(
            "usage: camc api default {set,clear,show} ...\n"
            "  set NAME --tool {claude,codex,pi}\n"
            "  clear --tool {claude,codex,pi}\n"
            "  show\n"
        )
        sys.exit(1)


def cmd_api_default_set(args):
    from camc_pkg.api_store import ensure_ready, set_tool_default_api
    tool = getattr(args, "tool", None) or "claude"
    name = getattr(args, "name", None)
    if not name:
        print_error("API name is required")
        sys.exit(1)
    data = ensure_ready()
    try:
        key = set_tool_default_api(data, tool, name)
    except ValueError as e:
        print_error(str(e))
        sys.exit(1)
    print("Default API for %s set to %s" % (tool, key))


def cmd_api_default_clear(args):
    from camc_pkg.api_store import ensure_ready, clear_tool_default_api
    tool = getattr(args, "tool", None)
    if not tool:
        print_error("--tool is required (claude, codex or pi)")
        sys.exit(1)
    data = ensure_ready()
    try:
        clear_tool_default_api(data, tool)
    except ValueError as e:
        print_error(str(e))
        sys.exit(1)
    print("Default API cleared for %s (login path)" % tool)


def cmd_api_default_show(args):
    from camc_pkg.api_store import ensure_ready, list_tool_default_apis
    data = ensure_ready()
    rows = list_tool_default_apis(data)
    if _want_json(args):
        print(json.dumps(rows, indent=2))
        return
    for row in rows:
        if row.get("mode") == "login":
            print("%-8s (login)" % row.get("tool"))
            continue
        flag = "enabled" if row.get("enabled") else "disabled"
        choices = row.get("apis") or []
        choice_text = " choices=%s" % ",".join(choices[1:]) if len(choices) > 1 else ""
        print("%-8s %s (%s, %s)" % (
            row.get("tool"), row.get("api"), flag,
            (row.get("reason") or "unknown") + choice_text))


def cmd_cron(args):
    """Cron dispatch: add / rm / list / tick / run."""
    sub = getattr(args, "cron_cmd", None)
    if sub == "add":
        cmd_cron_add(args)
    elif sub == "rm":
        cmd_cron_rm(args)
    elif sub == "list":
        cmd_cron_list(args)
    elif sub == "tick":
        cmd_cron_tick(args)
    elif sub == "run":
        cmd_cron_run(args)
    else:
        sys.stderr.write(
            "usage: camc cron {add,rm,list,tick,run} ...\n"
            "  add --name NAME (--every DUR | --daily HH:MM | --at TIME | --in DUR)\n"
            "      [--ttl-days N | --expires-at T | --no-expire] [--max-attempts N]\n"
            "      [--timeout S] [--cwd P] [--host H] (--shell \"CMD\" | -- COMMAND...)\n"
            "  rm <id-or-name>\n"
            "  list [--json]                 read-only listing of active jobs\n"
            "  tick   (system entrypoint; invoked by crontab)\n"
            "  run <run_id>   (internal worker; invoked by tick)\n"
        )
        sys.exit(1)


def cmd_cron_add(args):
    """Build a job from cli args, persist, then ensure the tick crontab block."""
    # Loop mode short-circuit: persists into ~/.cam/loops/<owner>/agent.loop.json
    # rather than the host cron jobs.d/ registry. Same scheduler tick
    # services both, so we still ensure the tick block at the end.
    if getattr(args, "loop", False):
        _cmd_cron_add_loop(args)
        return

    # Reject loop-only flags on host-job path so the surfaces don't blur.
    if getattr(args, "owner", None) or getattr(args, "prompt", None) \
            or getattr(args, "prompt_file", None):
        sys.stderr.write(
            "camc cron add: --owner / --prompt / --prompt-file require --loop\n")
        sys.exit(1)

    # Resolve schedule preset
    try:
        if args.every:
            schedule = parse_every(args.every)
        elif args.daily:
            schedule = parse_daily(args.daily)
        elif args.at_time:
            schedule = parse_at(args.at_time)
        elif args.in_dur:
            schedule = parse_in(args.in_dur)
        else:
            sys.stderr.write("camc cron add: a schedule preset is required\n")
            sys.exit(1)
    except ValueError as e:
        sys.stderr.write("camc cron add: %s\n" % e)
        sys.exit(1)

    # Resolve command — exactly one of argv (from after --) or --shell.
    # argparse.REMAINDER may include the literal `--` separator as the
    # first token. Strip ONLY that leading separator; later `--` tokens
    # are part of the user's argv and must be preserved verbatim
    # (e.g. `cron add ... -- prog -- flag` → ["prog", "--", "flag"]).
    #
    # The dest is `cmd_argv`, NOT `command`, because the top-level
    # subparsers use dest="command" and an argparse positional named
    # `command` would clobber it on `camc cron add` invocations.
    raw_argv = list(getattr(args, "cmd_argv", None) or [])
    if raw_argv and raw_argv[0] == "--":
        raw_argv = raw_argv[1:]
    argv = raw_argv
    if args.shell_cmd and argv:
        sys.stderr.write(
            "camc cron add: --shell is mutually exclusive with -- COMMAND...\n")
        sys.exit(1)
    if not args.shell_cmd and not argv:
        sys.stderr.write(
            "camc cron add: a command is required — pass `-- argv...` or --shell\n")
        sys.exit(1)
    cwd = os.path.abspath(args.cwd) if args.cwd else os.getcwd()
    timeout = args.timeout if args.timeout is not None else DEFAULT_TIMEOUT_SECONDS
    if argv:
        command = {"argv": argv, "cwd": cwd, "timeout_seconds": int(timeout)}
    else:
        command = {"shell": args.shell_cmd, "cwd": cwd,
                   "timeout_seconds": int(timeout)}

    # Build + persist
    CronConfig().ensure()
    try:
        job = build_job(
            args.name, schedule, command,
            ttl_days=args.ttl_days,
            expires_at=args.expires_at,
            no_expire=args.no_expire,
            max_attempts=args.max_attempts,
            host=args.host,
        )
    except ValueError as e:
        sys.stderr.write("camc cron add: %s\n" % e)
        sys.exit(1)
    try:
        CronJobStore().add(job)
    except DuplicateJobName:
        sys.stderr.write(
            "camc cron add: a job named '%s' already exists\n" % args.name)
        sys.exit(1)
    except CorruptCronJSON as e:
        sys.stderr.write(
            "camc cron add: cron registry is corrupt and was NOT modified (%s).\n"
            "  Inspect manually before adding new jobs.\n" % e)
        sys.exit(1)

    sys.stdout.write("added cron job %s (%s)\n" % (job["name"], job["id"]))

    if _same_host(job.get("host") or "", _hostname()):
        ensure_cron_scheduler(wait=False)
    sys.exit(0)


def cmd_cron_rm(args):
    """Remove + archive a job. Remove the tick block when no enabled jobs remain."""
    if getattr(args, "loop", False):
        _cmd_cron_rm_loop(args)
        return
    try:
        removed = CronJobStore().remove(args.id_or_name)
    except CorruptCronJSON as e:
        sys.stderr.write(
            "camc cron rm: cron registry is corrupt and was NOT modified (%s).\n" % e)
        sys.exit(1)
    except AmbiguousJobKey as e:
        sys.stderr.write(
            "camc cron rm: ambiguous job key %r — %s.\n"
            "  Re-run with a longer prefix or the exact name.\n"
            % (e.key, ", ".join(e.matches)))
        sys.exit(1)
    if not removed:
        sys.stderr.write("camc cron rm: no job matched '%s'\n" % args.id_or_name)
        sys.exit(1)
    archive_path = _archive_job(removed, "manual_remove")
    _append_runs({
        "event": "job_removed", "job_id": removed.get("id"),
        "job_name": removed.get("name"),
        "archive_path": archive_path or "",
    })
    _emit_event("cron_job_recycled", job_id=removed.get("id"),
                     reason="manual_remove")
    sys.stdout.write(
        "removed cron job %s (%s)\n" % (removed.get("name"), removed.get("id")))
    sys.exit(0)


def cmd_cron_tick(args):
    """System entrypoint: one scheduler step. Always exits 0 unless internal error."""
    result = tick()
    # Tick is invoked by the OS cron daemon — keep stdout sparse.
    n = result.get("queued") or result.get("ran") or 0
    if n:
        sys.stdout.write("cron tick: queued %d job(s)\n" % n)
    sys.exit(0)


def cmd_cron_run(args):
    """Internal worker: execute one previously queued run."""
    rid = getattr(args, "run_id", None)
    if not rid:
        sys.stderr.write("camc cron run: run_id is required\n")
        sys.exit(2)
    result = cron_run(rid)
    status = result.get("status")
    if status == "succeeded":
        sys.exit(0)
    if status in ("run_failed", "run_timed_out", "missing",
                  "no_job", "no_command"):
        sys.exit(1)
    # already_started / terminal / skipped_host → exit 0 quietly
    sys.exit(0)


def cmd_cron_list(args):
    """Read-only listing of active cron jobs.

    Does NOT install/remove the crontab block, does NOT tick, and does
    NOT mutate jobs.json / runs.jsonl / archive. Fails closed
    (exit 1, stderr) when jobs.json exists but is corrupt — silent
    "empty" output would mask the failure.
    """
    if getattr(args, "loop", False):
        _cmd_cron_list_loop(args)
        return
    json_out = bool(getattr(args, "json_out", False))

    store = CronJobStore()
    store.migrate_legacy_if_present()
    if store.is_corrupt():
        bad = store.corrupt_files()
        sys.stderr.write(
            "camc cron list: corrupt job file(s) — refusing to list.\n"
            "  Inspect: %s\n" % ", ".join(bad))
        sys.exit(1)

    jobs = list(store.jobs())
    if any(j.get("enabled", True) and j.get("host")
           and _same_host(j.get("host"), _hostname()) for j in jobs):
        ensure_cron_scheduler(wait=False)

    def _sched_str(j):
        s = j.get("schedule") or {}
        t = s.get("type", "?")
        if t == "interval":
            n = int(s.get("every_seconds") or 0)
            if n and n % 3600 == 0:
                return "every %dh" % (n // 3600)
            if n:
                return "every %dm" % (n // 60)
            return "interval"
        if t == "daily":
            return "daily %s" % (s.get("time") or "??:??")
        if t == "once":
            return "once @ %s" % (s.get("run_at") or "?")
        return t

    if json_out:
        out = {
            "count": len(jobs),
            "jobs": [
                {
                    "id": j.get("id"),
                    "name": j.get("name"),
                    "enabled": bool(j.get("enabled", True)),
                    "kind": j.get("kind"),
                    "schedule": j.get("schedule"),
                    "host": j.get("host"),
                    "expires_at": (j.get("policy") or {}).get("expires_at"),
                    "max_attempts": (j.get("policy") or {}).get("max_attempts"),
                    "attempts": (j.get("state") or {}).get("attempts", 0),
                    "last_status": (j.get("state") or {}).get("last_status"),
                    "last_due_at": (j.get("state") or {}).get("last_due_at"),
                    "last_run_id": (j.get("state") or {}).get("last_run_id"),
                }
                for j in jobs
            ],
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        sys.exit(0)

    if not jobs:
        sys.stdout.write("No cron jobs.\n")
        sys.exit(0)

    header = ("%-9s  %-20s  %-18s  %-3s  %-15s  %-19s  %-7s  %s\n" % (
        "ID", "NAME", "SCHED", "EN", "HOST", "EXPIRES", "ATT/MAX", "LAST"))
    sys.stdout.write(header)
    for j in jobs:
        policy = j.get("policy") or {}
        st = j.get("state") or {}
        sys.stdout.write("%-9s  %-20s  %-18s  %-3s  %-15s  %-19s  %-7s  %s\n" % (
            (j.get("id") or "")[:9],
            (j.get("name") or "")[:20],
            _sched_str(j)[:18],
            "y" if j.get("enabled", True) else "n",
            (j.get("host") or "")[:15],
            (policy.get("expires_at") or "-")[:19],
            "%s/%s" % (st.get("attempts", 0), policy.get("max_attempts", "?")),
            st.get("last_status") or "-",
        ))
    sys.exit(0)


# ===========================================================================
# Local CAM Server lifecycle
# ===========================================================================

def cmd_server(args):
    from camc_pkg.server_setup import main as _server_setup_main
    argv = [getattr(args, "server_action", None) or "start"]
    if getattr(args, "bundle", None):
        argv.extend(["--bundle", args.bundle])
    if getattr(args, "server_config", None):
        argv.extend(["--config", args.server_config])
    if getattr(args, 'server_tcp', None) is not None:
        argv.append('--tcp' if args.server_tcp else '--no-tcp')
    if getattr(args, 'tcp_port', None) is not None:
        argv.extend(['--tcp-port', str(args.tcp_port)])
    if _want_json(args):
        argv.append("--json")
    sys.exit(_server_setup_main(argv))


def cmd_client_control(args):
    from camc_pkg.client_control import client_control
    try:
        result, code = client_control(args)
        if _want_json(args):
            print(json.dumps(result, indent=2))
        elif isinstance(result, list):
            print_table(['NAME', 'HOST', 'STATE'], [[n['name'], n['host'],
                        'connected' if n['ready'] else 'disconnected'] for n in result], title='Nodes')
        else:
            for node in result['nodes']:
                if node['state'] == 'ready':
                    print('%s: connected; %s agents synced' % (node['name'], node['agents_synced']))
                else:
                    print_error('%s: %s' % (node['name'], node['error']))
        raise SystemExit(code)
    except (OSError, ValueError) as exc:
        print_error(str(exc))
        raise SystemExit(2)


def cmd_version(args):
    from camc_pkg.fast_version import early_version_main
    early_version_main(["version"], version=__version__, build=__build__,
                       config_names=_EMBEDDED_CONFIGS)


def cmd_skills(args):
    """List bundled skills or install them into the user's HOME."""
    sub = getattr(args, "skills_cmd", None)
    if sub == "list":
        cmd_skills_list(args)
    elif sub == "install":
        results = install_home_skills(getattr(args, 'tool', None), getattr(args, 'force', False))
        if _want_json(args):
            print(json.dumps(results, indent=2))
        else:
            for tool, statuses in sorted(results.items()):
                for name, status in sorted(statuses.items()):
                    print('%s/%s: %s' % (tool, name, status))
        if any(status.startswith('error:') for statuses in results.values() for status in statuses.values()):
            sys.exit(2)
    else:
        sys.stderr.write("usage: camc skills {list,install}\n")
        sys.exit(1)


def cmd_skills_list(args):
    rows = list_skills()
    if _want_json(args):
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No embedded skills.")
        return
    for row in rows:
        manifest = "✓" if row["in_manifest"] else "-"
        desc = row["description"]
        if len(desc) > 72:
            desc = desc[:69] + "..."
        print("%-20s  %-8s  %s" % (row["name"], manifest, desc))


def cmd_capture(args):
    """Capture tmux screen output for an agent."""
    if not args.id:
        print("capture requires an agent id", file=sys.stderr)
        sys.exit(2)

    store = AgentStore()
    a = store.get(args.id)
    if a:
        session = _sf(a, "tmux_session")
    else:
        # Not in agents.json — treat id as a tmux session name directly.
        # This allows cam server to capture sessions it created via SSHTransport.
        session = args.id
    if not session:
        print("Agent has no tmux session", file=sys.stderr)
        sys.exit(1)
    # Default is full scrollback (capture-pane -S -). Pass --lines N to
    # truncate to the last N lines. Tmux's history-limit (default 2000)
    # caps the real amount either way; long runs drop off the top.
    lines = getattr(args, "lines", 0) or 0
    fmt = (getattr(args, "format", None) or "plain").lower()
    if fmt not in ("plain", "ansi"):
        print("--format must be plain or ansi", file=sys.stderr)
        sys.exit(2)
    output = capture_tmux(session, lines=lines, preserve_ansi=(fmt == "ansi"))
    if _want_json(args):
        import hashlib
        h = hashlib.md5(output.encode()).hexdigest()[:8]
        print(json.dumps({"content": output, "hash": h, "format": fmt}, indent=2))
    else:
        sys.stdout.write(output)


def _send_text_from_args(args):
    """Resolve camc send input from argv without shell quoting."""
    sources = int(args.text is not None) + int(bool(getattr(args, "file", None))) + int(bool(getattr(args, "stdin", False)))
    if sources != 1:
        print("Provide exactly one of --text, --file, or --stdin", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "file", None):
        try:
            with open(args.file, "r", encoding="utf-8") as f:
                return f.read()
        except OSError as e:
            print("Unable to read --file: %s" % e, file=sys.stderr)
            sys.exit(1)
    if getattr(args, "stdin", False):
        return sys.stdin.read()
    return args.text


def cmd_send(args):
    """Send text input to an agent's tmux session."""
    text = _send_text_from_args(args)
    store = AgentStore()
    a = store.get(args.id)
    if a:
        session = _sf(a, "tmux_session")
    else:
        session = args.id
    if not session:
        print("Agent has no tmux session", file=sys.stderr)
        sys.exit(1)
    send_enter = not getattr(args, "no_enter", False)
    if not tmux_send_input(session, text, send_enter=send_enter):
        print("Failed to send input", file=sys.stderr)
        sys.exit(1)
    print("Sent.")


def cmd_key(args):
    """Send a special key to an agent's tmux session."""
    store = AgentStore()
    a = store.get(args.id)
    if a:
        session = _sf(a, "tmux_session")
    else:
        session = args.id
    if not session:
        print("Agent has no tmux session", file=sys.stderr)
        sys.exit(1)
    try:
        if not tmux_send_key(session, args.key):
            raise RuntimeError("tmux_send_key returned false")
        print("Sent key: %s" % args.key)
    except Exception as e:
        print("Failed to send key: %s" % e, file=sys.stderr)
        sys.exit(1)


# ===========================================================================
# Main
# ===========================================================================

def _format_option_suggestion(option_strings):
    long_opts = [opt for opt in option_strings if opt.startswith("--")]
    short_opts = [
        opt for opt in option_strings
        if opt.startswith("-") and not opt.startswith("--")
    ]
    suggestions = long_opts[:1] + short_opts[:1]
    if len(suggestions) == 1:
        return "'%s'" % suggestions[0]
    return "'%s' or '%s'" % (suggestions[0], suggestions[1])


class CamArgumentParser(argparse.ArgumentParser):
    """argparse with a guard for single-dash long-option typos."""

    def _single_dash_long_option_typos(self):
        typos = {}
        for action in getattr(self, "_actions", []):
            long_opts = [
                opt for opt in getattr(action, "option_strings", [])
                if opt.startswith("--") and len(opt) > 2
            ]
            if long_opts and getattr(action, "help", None) != argparse.SUPPRESS:
                typo = "-" + long_opts[0][2:]
                typos.setdefault(typo, list(action.option_strings))
        return typos

    def _parse_optional(self, arg_string):
        if arg_string and arg_string.startswith("-") and not arg_string.startswith("--"):
            key = arg_string.split("=", 1)[0]
            typos = self._single_dash_long_option_typos()
            if key in typos:
                self.error(
                    "unknown option '%s' (did you mean %s?)" %
                    (key, _format_option_suggestion(typos[key]))
                )
        return argparse.ArgumentParser._parse_optional(self, arg_string)


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "_reboot_worker":
        sys.exit(_run_reboot_worker())
    if len(sys.argv) == 3 and sys.argv[1] == "_launch_worker":
        sys.exit(_run_launch_worker(sys.argv[2]))
    if len(sys.argv) == 3 and sys.argv[1] == "_allocation_launch":
        sys.exit(run_shell_allocation_launcher(sys.argv[2]))
    if len(sys.argv) >= 5 and sys.argv[1] == "_allocation_exec" and sys.argv[3] == "--":
        sys.exit(run_allocation_tool(sys.argv[2], sys.argv[4:]))
    p = CamArgumentParser(
        prog="camc",
        description="CAM Client — Standalone coding agent manager. PM2 for AI coding agents.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
examples:
  camc run -n myfix "fix lint errors" Launch agent with a name
  camc list                           List all agents
  camc a myfix                        Attach by name (a = attach)
  camc a 3                            Attach by index (1-based)
  camc run                            Launch codex interactively
  camc run -t claude "add tests"      Launch claude with a prompt
  camc stop myfix                     Gracefully stop by name
  camc logs myfix -f                  Follow agent output
  camc kill abc1                      Force kill an agent
  camc status abc1                    Show detailed agent status
  camc add my-session --tool claude   Adopt existing tmux session
  camc rm abc1 --kill                 Remove and kill agent
  camc history abc1                   Show event history for agent
  camc capture myfix --lines 50       Capture agent screen output
  camc send myfix --text "hello"      Send text to agent
  camc key abc1 --key C-c             Send special key to agent
  camc heal                           Restart dead monitors
  camc version                        Show version info""")
    p.add_argument("--json", action="store_true", help="Output as JSON")
    p.add_argument("--verbose", "-v", action="store_true", help="Verbose output (debug logging)")
    sub = p.add_subparsers(dest="command", parser_class=CamArgumentParser)

    ov_p = sub.add_parser("ov-host", help="Print the versioned OV host description (JSON, read-only)")
    ov_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    # init
    init_p = sub.add_parser("init", help="First-time setup")
    init_p.add_argument("--force", "-f", action="store_true", help="Overwrite existing configs")

    # env (F-08): read-only runtime/tool readiness diagnostic
    env_p = sub.add_parser("env", help="Diagnose effective runtime env + tool readiness (read-only)")
    env_sub = env_p.add_subparsers(dest="env_action", parser_class=CamArgumentParser)
    env_check = env_sub.add_parser("check", help="Check effective env + tool readiness")
    env_check.add_argument("--tool", "-t", default="claude",
                           help="Tool to check readiness for (claude/codex/cursor/pi/devin)")
    env_check.add_argument("--json", action="store_true",
                           help="Emit a JSON envelope instead of human text")

    launcher_p = sub.add_parser("launcher", help="Start or restore this agent's tool in pane 0 using its saved launcher")
    launcher_p.add_argument("--agent", default=None, help="Local agent ID/name; inferred inside its pane")
    launcher_sub = launcher_p.add_subparsers(dest="launcher_action", parser_class=CamArgumentParser)
    launcher_inspect = launcher_sub.add_parser("inspect", help="Read allocation/project metadata without connecting or launching")
    launcher_inspect.add_argument("--agent", default=argparse.SUPPRESS, help="Local agent ID/name; inferred inside its pane")
    launcher_inspect.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    # run
    r = sub.add_parser("run", help="Start a coding agent on a task",
                       description="Create tmux first, then prepare and launch in its pane. "
                       "Local tools retain native permissions; launchers default to autorun. "
                       "Successful return means the session was created; attach or capture "
                       "to follow preparation and launcher progress.")
    r.add_argument("prompt", nargs="?", default="", help="Task prompt (empty for interactive mode)")
    r.add_argument("--tool", "-t", default="codex", help="Tool command (claude, codex, cursor, pi, devin, or other PATH executable) [default: codex]")
    r.add_argument("--path", "-p", default=os.getcwd(), help="Working directory")
    r.add_argument("--name", "-n", default=None, help="Human-readable name")
    r.add_argument("--node", default=None, metavar="NODE",
                   help="Create the agent on this Node through the local CAM Server")
    r.add_argument("--auto-exit", "-a", action="store_true", help="Auto-exit on completion")
    # Hidden safety arm for --auto-exit. Without this, --auto-exit is a no-op
    # in the monitor. Intentionally undocumented (argparse.SUPPRESS) — the
    # idle detector is heuristic and the false-positive cost is lost work,
    # so only callers who understand the risk should reach for this.
    r.add_argument("--auto-exit-enable", dest="auto_exit_enable",
                   action="store_true", help=argparse.SUPPRESS)
    r.add_argument("--tag", action="append", default=[], help="Add tag (repeatable)")
    r.add_argument("--resume", dest="resume_session", default=None,
                   metavar="SESSION_ID",
                   help="Resume a Claude/Devin session by ID or a Pi session by file path/ID")
    r.add_argument("--use-env-tool", dest="use_env_tool", action="store_true",
                   help="Advanced: skip golden tool paths (claude/codex/cursor/pi/devin stable+latest) and resolve from runtime PATH only. Useful for testing dev builds.")
    r.add_argument("--tool-dir", default=None, metavar="DIR",
                   help="Absolute directory searched first for the requested tool executable")
    r.add_argument("--tool-env", action="append", default=[], metavar="NAME=VALUE",
                   help="Per-agent environment override (repeatable; supports $NAME expansion)")
    r.add_argument("--tool-args", action="append", default=[], metavar="ARGS",
                   help="Extra shell-like argv string for the tool (repeatable; use --tool-args=... when it starts with '-')")
    r.add_argument("--tool-launcher", "--tl", default=None,
                   metavar="LAUNCHER",
                   help=("Launcher (default: none, local execution on every "
                         "host; explicitly selected auto checks the current "
                         "autorun allocation, attaches to a suitable existing "
                         "job via battach, then SSH and qsub, then local). "
                         "LSF use requires FARM approval during the pause "
                         "through 2027-01-04. Use none for local execution "
                         "or provide a custom argv "
                         "prefix (camc appends the tool command). "
                         "q16g/q128g select the named queue without local fallback. "
                         "Use manual to leave pane 0 waiting for camc launcher."))
    r.add_argument(
        "--isolate-tool-home", dest="isolate_tool_home",
        type=int, choices=(0, 1), default=None, metavar="{0,1}",
        help=("Override tool-home isolation for this run: 1 isolates the "
              "home, 0 uses the adapter's shared home (default: adapter policy)"))
    r.add_argument("--system-prompt", dest="system_prompt", default=None,
                   help="Inline system prompt; injected into CLAUDE.md/AGENTS.md in workdir before launch")
    r.add_argument("--system-file", dest="system_file", default=None,
                   help="Path to a file whose contents become the system prompt (overrides --system-prompt)")
    r.add_argument("--api", default=None, metavar="NAME",
                   help="API profile from ~/.cam/api-models.json (e.g. deepseek-v4-pro)")
    r.add_argument("--no-default-api", dest="no_default_api", action="store_true",
                   help="Skip per-tool default API; use normal OAuth/login")
    r.add_argument("--api-token", dest="api_token", default=None,
                   help="One-off bearer token (default: ~/.cam/token.env)")

    # list
    ls = sub.add_parser("list", aliases=["ls"], help="List this node's agents (use --all for the fleet)")
    ls.add_argument("--status", choices=("alive", "dead"), default=None, help="Filter by lifecycle")
    ls.add_argument("--tag", default=None, help="Filter by tag")
    ls.add_argument("--last", "-n", type=int, default=50, help="Show last N agents per local/remote group (0: unlimited) [default: 50]")
    ls.add_argument("--all", "-a", dest="fleet_all", action="store_true",
                    help="Show all reachable agents without a row limit (legacy bridge when no CAM Server)")
    ls.add_argument("--local", dest="local_only", action="store_true", help="List this machine only")

    # logs
    l = sub.add_parser("logs", help="View agent output logs")
    l.add_argument("id", help="Agent ID (prefix match)")
    l.add_argument("-f", "--follow", action="store_true", help="Follow output")
    l.add_argument("--tail", "-n", type=int, default=50, help="Last N lines [default: 50]")

    # exit — graceful /exit, tmux stays alive
    ex = sub.add_parser("exit", help="Gracefully exit Claude (tmux stays alive, can be resumed)")
    ex.add_argument("id", help="Agent ID")

    # stop — reset the agent pane, tmux stays alive
    s = sub.add_parser("stop", help="Stop pane 0 and keep tmux with an empty shell")
    s.add_argument("id", help="Agent ID")

    # kill — nuke tmux session
    k = sub.add_parser("kill", help="Force kill agent and tear down tmux session")
    k.add_argument("id", help="Agent ID")

    # update
    up = sub.add_parser("update", help="Update agent properties")
    up.add_argument("id", help="Agent ID")
    up.add_argument("--name", default=None, help="Set agent name")
    up.add_argument("--auto-confirm", dest="auto_confirm", default=None,
                    type=lambda v: v.lower() in ("true", "1", "yes"), help="Enable/disable auto-confirm")
    up.add_argument("--tag", action="append", default=[], help="Add tag (repeatable)")
    up.add_argument("--untag", action="append", default=[], help="Remove tag (repeatable)")

    # add
    a = sub.add_parser("add", help="Adopt existing tmux session")
    a.add_argument("session", help="tmux session name")
    a.add_argument("--tool", "-t", default="claude", help="Tool type")
    a.add_argument("--name", "-n", default=None, help="Human-readable name")

    # rm
    rm = sub.add_parser("rm", help="Remove a single agent (kills tmux; archive off by default)")
    rm.add_argument("id", help="Agent ID")
    rm.add_argument("--archive", dest="archive", action="store_true",
                    default=False, help="Archive history before removing")
    rm.add_argument("--kill", "-k", action="store_true",
                    help="[deprecated, no-op] tmux is always killed now")

    # archive — dual-mode: `camc archive <id>` creates a new archive;
    #                       `camc archive <subcommand> …` inspects existing ones.
    ar = sub.add_parser(
        "archive",
        help="Archive one agent's history OR list/inspect existing archives",
    )
    # metavar hides the full choice list (which would otherwise include
    # the internal `create` subcommand) from the usage line.
    ar_sub = ar.add_subparsers(
        dest="archive_cmd", metavar="{list,info,summary,show}",
        parser_class=CamArgumentParser)

    # camc archive list
    ar_list = ar_sub.add_parser("list", help="List all archives as a table")
    ar_list.add_argument("--json", action="store_true", help="JSON output")

    # camc archive info <ref>
    ar_info = ar_sub.add_parser("info", help="Show header + file manifest + last assistant text")
    ar_info.add_argument("ref", help="Agent id prefix, agent name, or archive path")

    # camc archive summary <ref> — per-prompt table with LINE column
    ar_sum = ar_sub.add_parser(
        "summary",
        help="Per-prompt table for one archive (with LINE + SUMMARY columns)",
    )
    ar_sum.add_argument("ref", help="Agent id prefix, agent name, or archive path")
    ar_sum.add_argument("--limit", "-n", type=int, default=10,
                        help="Max prompts to show (0 = all, default 10)")
    ar_sum.add_argument("--search", default=None,
                        help="Substring filter on prompt text")
    ar_sum.add_argument("--tool", default=None,
                        help="Comma-separated tool filter; only show turns using one of them")
    ar_sum.add_argument("--json", action="store_true",
                        help="Emit the full payload as JSON")

    # camc archive show <ref> — dump the whole conversation, Q0/A0/Q1/A1/...
    ar_show = ar_sub.add_parser(
        "show",
        help="Dump the full conversation in Q/A order (pipe to less or redirect)",
    )
    ar_show.add_argument("ref", help="Agent id prefix, agent name, or archive path")
    ar_show.add_argument("--json", action="store_true",
                         help="Emit raw jsonl records instead of pretty-print")

    # camc archive create <id> — the default path when `camc archive <id>`
    # is invoked (argv pre-processor injects `create`). Users only ever see
    # the naked `camc archive <id>` form, so hide `create` from --help.
    # Note: `help=argparse.SUPPRESS` on a subparser still prints the
    # literal "==SUPPRESS==" in current Python (known arg-parse bug), so
    # we also pop it from the subparsers action's choices-list manually.
    ar_create = ar_sub.add_parser("create", help=argparse.SUPPRESS)
    ar_create.add_argument("id", help="Agent ID")
    ar_create.add_argument("--output", "-o", default=None,
                           help="Output directory (default: ~/.cam/archives/)")
    ar_create.add_argument("--session-id", dest="session_id", default=None,
                           help="Override session_id (skip auto-recovery)")
    # Hide 'create' from the parent parser's subcommand listing.
    for _act in list(ar_sub._choices_actions):
        if _act.dest == "create":
            ar_sub._choices_actions.remove(_act)

    # prune
    prune_p = sub.add_parser("prune", help="Drift-fix (default); --orphans also removes records whose tmux is dead")
    prune_p.add_argument("--orphans", action="store_true", help="Also remove orphan records (tmux dead) + stale files")
    prune_p.add_argument("--dry-run", action="store_true", help="Print what would change without acting")

    # reboot / migrate
    rb = sub.add_parser("reboot", help="Restart any tool in a new tmux with the same agent ID")
    rb.add_argument("id", nargs="?", default=None, help="Agent ID or name; defaults to the verified current agent")
    rb.add_argument("--to", default=None, help=argparse.SUPPRESS)
    rb.add_argument("--tool-launcher", "--tl", default=None,
                    help="auto, manual, none, q16g, q128g, or a custom launcher prefix; omitted values retain the saved launcher. LSF use requires FARM approval through 2027-01-04.")
    rb.add_argument("--tool-env", action="append", default=[], metavar="NAME=VALUE",
                    help="Override saved environment values by name; other values are retained")
    mig_a = sub.add_parser("migrate", help="Alias for reboot: start a fresh tool session")
    mig_a.add_argument("id", nargs="?", default=None, help="Agent ID or name; defaults to the verified current agent")
    mig_a.add_argument("--to", default=None, help=argparse.SUPPRESS)
    mig_a.add_argument("--tool-launcher", "--tl", default=None,
                       help="Same launcher policy as reboot")
    mig_a.add_argument("--tool-env", action="append", default=[], metavar="NAME=VALUE",
                       help="Override saved environment values by name")

    for reboot_parser in (rb, mig_a):
        api_options = reboot_parser.add_mutually_exclusive_group()
        api_options.add_argument("--api", default=argparse.SUPPRESS, metavar="NAME",
                                 help="Switch to this API profile; otherwise retain the saved API/login choice")
        api_options.add_argument("--no-default-api", action="store_true", default=argparse.SUPPRESS,
                                 help="Switch to normal OAuth/login, ignoring the saved API and per-tool default")
        reboot_parser.add_argument("--tool-dir", default=None, metavar="DIR",
                                   help="Override the saved tool directory")
        reboot_parser.add_argument("--tool-args", action="append", default=None,
                                   help="Replace saved tool arguments (repeatable; empty string clears)")
        reboot_parser.add_argument("--use-env-tool", action="store_true", default=None,
                                   help="Resolve from PATH instead of golden tool paths")

    for launch_parser in (r, rb, mig_a):
        proxy_options = launch_parser.add_mutually_exclusive_group()
        proxy_options.add_argument("--proxy", action="store_true", default=None,
                                   help="Use the CAMC API proxy (new API runs default to direct)")
        proxy_options.add_argument("--no-proxy", dest="proxy", action="store_false", default=None,
                                   help="Connect directly to the API provider; overrides saved proxy mode")
        autorun_options = launch_parser.add_mutually_exclusive_group()
        autorun_options.add_argument("--autorun", action="store_true", default=None,
                                     help="Request the tool's native autorun flags, including locally; managed tool restrictions still apply")
        autorun_options.add_argument("--no-autorun", dest="autorun", action="store_false", default=None,
                                     help="Do not inject native autorun flags; overrides a saved autorun choice on reboot")

    # attach
    at = sub.add_parser("attach", help="Attach to an agent's TMUX session (interactive)")
    at.add_argument("id", nargs="?", default=None, help="Local agent number/name/ID, or NODE:AGENT via saved SSH")
    at.add_argument("--client-config", help="CAM Client node configuration for remote attach (default: this host's config)")

    # status
    st = sub.add_parser("status", help="Show detailed agent status")
    st.add_argument("agent_id", nargs="?", default=None, help="Agent ID (full or short)")
    st.add_argument("--hash", default=None, help="Return unchanged if hash matches (automation)")

    # history
    hi = sub.add_parser("history", help="Show event history")
    hi.add_argument("id", nargs="?", default=None, help="Agent ID (prefix match, omit for all)")
    hi.add_argument("--since", default=None, help="Only events after timestamp (ISO 8601)")
    hi.add_argument("--limit", "-n", type=int, default=100, help="Max events to show [default: 100]")

    # capture
    cap = sub.add_parser("capture", help="Capture agent tmux screen output")
    cap.add_argument("id", help="Agent ID (prefix match)")
    cap.add_argument("--lines", "-n", type=int, default=0,
                     help="Tail last N lines (default: 0 = full scrollback)")
    cap.add_argument("--no-fast-path", action="store_true",
                     help="Disable the shell fast path for this capture")
    cap.add_argument("--format", choices=("plain", "ansi"), default="plain",
                     help="plain (default, ANSI stripped) or ansi (preserve SGR style escapes)")

    # send
    snd = sub.add_parser("send", help="Send text input to agent tmux session")
    snd.add_argument("id", help="Agent ID (prefix match)")
    snd.add_argument("--text", "-t", help="Text to send")
    snd.add_argument("--file", "-f", help="Read UTF-8 text to send from a file")
    snd.add_argument("--stdin", action="store_true", help="Read UTF-8 text to send from stdin")
    snd.add_argument("--no-enter", action="store_true", help="Don't send Enter after text")
    snd.add_argument("--no-fast-path", action="store_true",
                     help="Disable the shell fast path for this send")

    # key
    ky = sub.add_parser("key", help="Send a special key to agent tmux session")
    ky.add_argument("id", help="Agent ID (prefix match)")
    ky.add_argument("--key", "-k", required=True, help="Key to send (e.g. C-c, Enter, Escape)")

    # heal
    msg_p = sub.add_parser("msg", help="Inter-agent messaging (send + block on reply)")
    msg_sub = msg_p.add_subparsers(
        dest="msg_cmd", parser_class=CamArgumentParser)
    msg_send = msg_sub.add_parser("send", help="Send to <to>; default blocks for reply, --no-wait returns immediately")
    msg_send.add_argument("to", help="Target agent name or ID")
    msg_send.add_argument("--text", "-t", required=True, help="Message text")
    msg_send.add_argument("--timeout", type=int, default=600,
                          help="Seconds to wait for stable reply [default: 600 = 10min]")
    msg_send.add_argument("--no-wait", dest="no_wait", action="store_true",
                          help="Inject and return immediately; reply retrieved later via `camc msg wait <msg_id>`")
    msg_send.add_argument("--expect-reply", dest="expect_reply", action="store_true",
                          help="Append `camc msg reply <msg_id>` instruction to the wire payload; later `wait` polls the ledger instead of pane-scrape")
    msg_wait = msg_sub.add_parser("wait", help="Wait for reply to a previously-sent message id")
    msg_wait.add_argument("msg_id", help="Message id (8-hex from `camc msg send --no-wait`)")
    msg_wait.add_argument("--timeout", type=int, default=600,
                          help="Seconds to wait for stable reply [default: 600 = 10min]")
    msg_reply = msg_sub.add_parser("reply", help="Reply to a previously-received message id (appends a thread turn)")
    msg_reply.add_argument("msg_id", help="Thread id you are replying to (preserved as the same logical id)")
    msg_reply.add_argument("--text", "-t", required=True, help="Reply text")
    msg_reply.add_argument("--timeout", type=int, default=600,
                           help="Seconds to wait for the notification message to deliver [default: 600]")
    msg_read = msg_sub.add_parser("read", help="Inbox: list unread / replay thread / read --next")
    msg_read.add_argument("msg_id", nargs="?", default=None,
                          help="Thread id to replay (omit for inbox listing)")
    msg_read.add_argument("--next", dest="next_msg", action="store_true",
                          help="Print body of oldest unread for current mailbox")
    msg_read.add_argument("--mark", action="store_true",
                          help="Append read records for the messages just listed/printed")
    msg_read.add_argument("--all", dest="all_msgs", action="store_true",
                          help="Include already-read messages in the inbox listing")
    msg_read.add_argument("--for", dest="for_label", default=None,
                          help="Explicit mailbox label (agent name/id, tmux session, or raw label)")
    msg_read.add_argument("--json", dest="json_out", action="store_true",
                          help="Emit stable JSON for tests/automation")
    msg_show = msg_sub.add_parser("show", help="Show ledger history for a message id")
    msg_show.add_argument("msg_id", help="Message id (8-hex from `camc msg send`)")
    msg_list = msg_sub.add_parser("list", help="List recent messages from the ledger")
    msg_list.add_argument("--for", "--to", dest="to", default=None,
                          help="Filter: only messages sent to this agent")
    msg_list.add_argument("--limit", "-n", type=int, default=50,
                          help="Show last N messages [default: 50]")

    heal_p = sub.add_parser("heal", help="Check running agents and restart dead monitor daemons")
    heal_modes = heal_p.add_mutually_exclusive_group()
    heal_modes.add_argument("--monitor", action="store_true", help="Check agents and restart dead monitors (default)")
    heal_modes.add_argument("--restart", action="store_true", help="Restart each local agent monitor, then run monitor heal")
    heal_modes.add_argument("--upgrade", action="store_true", help=argparse.SUPPRESS)
    heal_modes.add_argument("--agents", action="store_true", help="Migrate verified legacy agent records without touching monitors")
    heal_modes.add_argument("--tmux", action="store_true", help="Refresh CAMC-managed tmux configuration only")

    # upgrade — full camc upgrade
    sub.add_parser("upgrade", help=argparse.SUPPRESS)
    for _act in list(sub._choices_actions):
        if _act.dest == "upgrade":
            sub._choices_actions.remove(_act)

    # api — Inference Hub / custom API profiles
    api_p = sub.add_parser("api", help="API profiles, usage and defaults")
    api_sub = api_p.add_subparsers(dest="api_cmd", parser_class=CamArgumentParser)
    ap_ls = api_sub.add_parser("list", help="List configured APIs")
    ap_ls.add_argument("--all", action="store_true", help="Include disabled APIs")
    ap_status = api_sub.add_parser("status", help="Cache usage and email alert status per API/tool/model")
    ap_status.add_argument("name", nargs="?", help="API profile name or alias (default: all reported APIs)")
    ap_status.add_argument("--tool", "-t", choices=["claude", "codex", "cursor", "pi"])
    ap_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                           help="Output as JSON")
    api_check = api_sub.add_parser("check", help="Ping provider and refresh enabled flags")
    api_check.add_argument("--provider", help="Provider ID to check (default: inference-hub or first configured)")
    ap_def = api_sub.add_parser("default", help="Per-tool default API profile")
    ap_def_sub = ap_def.add_subparsers(dest="default_cmd", parser_class=CamArgumentParser)
    ap_def_set = ap_def_sub.add_parser("set", help="Set default API for a tool")
    ap_def_set.add_argument("name", help="API profile name (e.g. deepseek-v4-pro)")
    ap_def_set.add_argument("--tool", "-t", required=True, choices=["claude", "codex", "pi"],
                            help="Tool to configure (empty default uses the tool's own provider/login)")
    ap_def_clear = ap_def_sub.add_parser("clear", help="Clear default API (use login)")
    ap_def_clear.add_argument("--tool", "-t", required=True, choices=["claude", "codex", "pi"])
    ap_def_show = ap_def_sub.add_parser("show", help="Show per-tool default API settings")
    ap_def_show.add_argument("--json", action="store_true", help="Output as JSON")
    # cron — scheduled jobs (P0)
    cron_p = sub.add_parser("cron", help="Scheduled jobs and agent loops")
    cron_sub = cron_p.add_subparsers(dest="cron_cmd", parser_class=CamArgumentParser)
    cadd = cron_sub.add_parser("add", help="Add a scheduled job")
    cadd.add_argument("--name", required=True, help="Unique job name")
    # Loop mode (CAM-DESK-CRON-010): persists into ~/.cam/loops/<owner>/
    # instead of the host cron registry. Sends prompt text to owner via
    # `camc msg send`. See docs/camc-agent-loop-spec.md.
    cadd.add_argument("--loop", action="store_true",
                      help="Persist as a per-agent prompt loop (not a host cron job)")
    cadd.add_argument("--owner", default=None,
                      help="Owner agent id/name (required with --loop)")
    cadd.add_argument("--prompt", default=None,
                      help="Prompt text to send each fire (loop mode)")
    cadd.add_argument("--prompt-file", dest="prompt_file", default=None,
                      help="Read prompt from file (loop mode)")
    sched_grp = cadd.add_mutually_exclusive_group(required=True)
    sched_grp.add_argument("--every", default=None,
                           help="Interval (e.g. 30m, 2h)")
    sched_grp.add_argument("--daily", default=None,
                           help="Daily local time HH:MM")
    sched_grp.add_argument("--at", dest="at_time", default=None,
                           help="Absolute ISO timestamp for one-time job")
    sched_grp.add_argument("--in", dest="in_dur", default=None,
                           help="Delay from now (e.g. 45m) for one-time job")
    cadd.add_argument("--ttl-days", dest="ttl_days", type=int, default=None,
                      help="Recycle after N days [default: config / 7]")
    cadd.add_argument("--expires-at", dest="expires_at", default=None,
                      help="Recycle at an absolute ISO timestamp")
    cadd.add_argument("--no-expire", dest="no_expire", action="store_true",
                      help="Job never auto-expires")
    cadd.add_argument("--max-attempts", dest="max_attempts", type=int, default=None,
                      help="Recycle after N failed attempts [default: config / 3]")
    cadd.add_argument("--timeout", dest="timeout", type=int, default=None,
                      help="Per-attempt timeout in seconds [default: 60]")
    cadd.add_argument("--cwd", default=None,
                      help="Command working directory [default: current dir]")
    cadd.add_argument("--host", default=None,
                      help="Execution host (or 'any') [default: current hostname]")
    cadd.add_argument("--shell", dest="shell_cmd", default=None,
                      help="Shell command (mutually exclusive with -- COMMAND...)")
    # Positional dest is `cmd_argv` (NOT `command`) to avoid clobbering
    # the top-level subparsers' `dest='command'` when this subparser is
    # selected — that collision turned `args.command` into a list of
    # argv tokens and crashed `args.command in cmds` in main().
    cadd.add_argument("cmd_argv", nargs=argparse.REMAINDER,
                      help="argv after `--` (preferred). Mutually exclusive with --shell.")
    crm = cron_sub.add_parser("rm", help="Remove (and archive) a scheduled job")
    crm.add_argument("id_or_name", help="Job id, id prefix, or exact name")
    crm.add_argument("--loop", action="store_true",
                     help="Operate on the owner's agent loop file instead of host cron")
    crm.add_argument("--owner", default=None,
                     help="Owner agent id/name (required with --loop)")
    clist = cron_sub.add_parser("list",
                                help="List active cron jobs (repairs local scheduler if needed)")
    clist.add_argument("--json", dest="json_out", action="store_true",
                       help="Emit machine-readable JSON instead of a table")
    clist.add_argument("--loop", action="store_true",
                       help="List per-agent loops (requires --owner)")
    clist.add_argument("--owner", default=None,
                       help="Owner agent id/name (required with --loop)")
    cron_sub.add_parser("tick",
                        help="(internal) execute one scheduler pass")
    crun = cron_sub.add_parser(
        "run", help="(internal) execute one previously queued run by id")
    crun.add_argument("run_id", help="run id from runs.jsonl (e.g. r9f31a2c0)")

    # server — shared Python 3.6 installation/startup policy
    server_p = sub.add_parser("server", help="Start, inspect or stop this user's local CAM Server")
    server_p.add_argument("server_action", nargs="?", default="start",
                          choices=["start", "status", "stop", "restart", "update"], help="Default: start")
    server_p.add_argument("--bundle", help="Matching CAM Server release bundle (first installation)")
    server_p.add_argument("--config", dest="server_config", help="Optional Server configuration path")
    tcp_group = server_p.add_mutually_exclusive_group()
    tcp_group.add_argument('--tcp', dest='server_tcp', action='store_true', default=None,
                           help='Enable managed mutual-TLS access on 0.0.0.0')
    tcp_group.add_argument('--no-tcp', dest='server_tcp', action='store_false',
                           help='Disable TCP; retain Unix socket access')
    server_p.add_argument('--tcp-port', type=int, help='High TCP port (0 selects and saves one)')
    server_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                          help="Credential-free JSON result")

    # Node management starts/reuses the existing Client daemon internally.
    node_p = sub.add_parser('node', help='Add/list/sync Nodes (no TUI required)')
    node_sub = node_p.add_subparsers(dest='node_action')
    for action in ('add', 'list', 'sync'):
        entry = node_sub.add_parser(action, help={'add': 'Add, connect and sync a saved SSH Node',
            'list': 'List saved Nodes', 'sync': 'Prepare/reconnect and sync one or all saved Nodes'}[action])
        entry.add_argument('--client-config', help='Existing CAM Client configuration (default: this host)')
        entry.add_argument('--clientd', help='cam-clientd executable for startup')
        entry.add_argument('--json', action='store_true', default=argparse.SUPPRESS)
        if action == 'add':
            entry.add_argument('host', help='SSH hostname or SSH config alias')
            entry.add_argument('--name', help='Optional short Node name')
            entry.add_argument('--port', type=int, default=22)
            entry.add_argument('--user', help='Optional SSH username')
            entry.add_argument('--key', help='Optional local private-key path; never key contents')
        elif action == 'sync':
            entry.add_argument('node', nargs='?', help='Saved name/hostname/ID (default: all configured Nodes)')
    # version
    sub.add_parser("version", help="Show version")

    # skills — official embedded skill management
    sk = sub.add_parser("skills", help="Manage official embedded skills")
    sk_sub = sk.add_subparsers(
        dest="skills_cmd", parser_class=CamArgumentParser,
        metavar="{list,install}")
    sk_sub.add_parser("list", help="List available official skills")
    ski = sk_sub.add_parser('install', help='Install official skills into HOME for all supported tools')
    ski.add_argument('--tool', choices=['claude', 'codex', 'cursor', 'pi', 'devin'], help='Only install for this tool')
    ski.add_argument('--force', action='store_true', help='Replace existing official skill copies, including customized ones')
    ski.add_argument('--json', action='store_true', default=argparse.SUPPRESS)

    if len(sys.argv) >= 2 and sys.argv[1] == "_api_proxy":
        sys.exit(run_api_proxy(sys.argv[2:]))
    if len(sys.argv) >= 2 and sys.argv[1] == "_api_tool":
        sys.exit(run_target_api_tool(sys.argv[2:]))

    # Hidden _monitor subcommand
    if len(sys.argv) >= 3 and sys.argv[1] == "_monitor":
        _run_monitor(sys.argv[2])
        return

    if len(sys.argv) >= 3 and sys.argv[1] == "_cron_scheduler":
        sys.exit(run_cron_scheduler(sys.argv[2]))

    if len(sys.argv) == 6 and sys.argv[1] == "_bind_codex_session":
        sys.exit(_run_codex_session_binder(*sys.argv[2:]))

    # Command aliases (expand before argparse sees them)
    _aliases = {"a": "attach", "ls": "list"}
    if len(sys.argv) > 1 and sys.argv[1] in _aliases:
        sys.argv[1] = _aliases[sys.argv[1]]

    # Use the same entry-Server selection as direct SDK/CLI connection callers.
    # Resolve before the legacy inbox adapter so a recovered owner uses Server
    # messaging. Explicit endpoint settings take precedence over recovery.
    from camc_pkg.server_client import resolve_server_endpoint
    if '--help' not in sys.argv and '-h' not in sys.argv:
        resolve_server_endpoint()

    # A remotely launched tool uses its tmux owner's messaging context; its
    # container may not see that Node's socket and must not impersonate it
    # through a different Server. Normal local CLI behavior stays unchanged.
    from camc_pkg.owner_messages import owner_message_route
    _owner_exit = owner_message_route(p, sys.argv[1:])
    if _owner_exit is not None:
        sys.exit(_owner_exit)

    # The new local Server protocol takes precedence only when its endpoint
    # is configured. Local AgentStore hits still use the existing commands.
    from camc_pkg.server_client import cam_server_route
    _server_exit = cam_server_route(p, sys.argv[1:])
    if _server_exit is not None:
        sys.exit(_server_exit)

    # Fleet bridge (docs/desktop/bridge-protocol-v1.md): --hub-drain is the
    # host's outbox-drain hook; route() applies local-first semantics and
    # ferries remote traffic through ~/.cam/camb/ when a bridge host serves
    # this node. Both must run before argparse: the ferry packs argv
    # verbatim (and packs nothing when dispatch stays local).
    if len(sys.argv) >= 2 and sys.argv[1] == "--hub-drain":
        from camc_pkg.bridge import hub_drain as _hub_drain
        _bid = ""
        _rest = sys.argv[2:]
        for _i, _a in enumerate(_rest):
            if _a == "--bridge-id" and _i + 1 < len(_rest):
                _bid = _rest[_i + 1]
            elif _a.startswith("--bridge-id="):
                _bid = _a.split("=", 1)[1]
        sys.exit(_hub_drain(_bid))
    from camc_pkg.bridge import route as _bridge_route, submit as _bridge_submit
    _ferry_argv = _bridge_route(sys.argv[1:])
    if _ferry_argv is not None:
        sys.exit(_bridge_submit(_ferry_argv))

    # Dual-mode `archive`: if no inspect-subcommand is given, inject
    # `create` so `camc archive <id>` routes to the builder while
    # `camc archive list/info/…` route to the readers.
    _archive_subs = {"list", "info", "summary", "show", "create"}
    if (len(sys.argv) > 2 and sys.argv[1] == "archive"
            and sys.argv[2] not in _archive_subs
            and not sys.argv[2].startswith("-")):
        # Naked `camc archive <id>` form — route to the hidden `create`
        # subparser. If argv has no extra token (just `camc archive`) we
        # let argparse's subparser group print its normal usage/help
        # instead of triggering a misleading "create needs id" error.
        sys.argv.insert(2, "create")

    sub.metavar = "{%s}" % ",".join(
        name for name in sub.choices if name != "upgrade")
    args = p.parse_args()
    # Enable debug logging if --verbose
    if getattr(args, "verbose", False):
        logging.getLogger("camc").setLevel(logging.DEBUG)

    # Already-relocated storage needs no scratch discovery (and no ypcat).
    if args.command not in ("ov-host", "server", "node") and not (args.command == "launcher" and args.launcher_action == "inspect") and not (
            os.path.islink(CAM_DIR) or os.path.islink(LOGS_DIR)):
        try:
            _ensure_logs_on_scratch()
        except Exception:
            pass

    cmds = {
        "ov-host": lambda _args: print(json.dumps(ov_host_description(), indent=2)),
        "env": cmd_env,
        "init": cmd_init,
        "run": cmd_run,
        "launcher": cmd_launcher,
        "list": cmd_list, "ls": cmd_list,
        "logs": cmd_logs,
        "exit": cmd_exit,
        "stop": cmd_stop,
        "kill": cmd_kill,
        "update": cmd_update,
        "add": cmd_add,
        "rm": cmd_rm,
        "archive": cmd_archive_dispatch,
        "prune": cmd_prune,
        "reboot": cmd_migrate,
        "migrate": cmd_migrate,
        "attach": cmd_attach, "a": cmd_attach,
        "status": cmd_status,
        "history": cmd_history,
        "capture": cmd_capture,
        "send": cmd_send,
        "key": cmd_key,
        "msg": cmd_msg,
        "heal": cmd_heal,
        "upgrade": cmd_upgrade,
        "cron": cmd_cron,
        "server": cmd_server,
        "node": cmd_client_control,
        "version": cmd_version,
        "skills": cmd_skills,
        "api": cmd_api,
    }
    if args.command in cmds:
        cmds[args.command](args)
    else:
        p.print_help()
        sys.exit(1)
