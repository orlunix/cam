"""Background monitor loop (~1s poll cycle).

Pure screen-based, tool-agnostic design:
  1. Capture screen -> detect state/confirm/idle
  2. Auto-confirm: TOML [[confirm]] rule match -> send response
  3. Idle: screen hash stable 60s + prompt visible -> idle
  4. Auto-exit: idle + not attached + auto_exit enabled -> kill

No probe mechanism. The only characters the monitor sends are
auto-confirm responses driven by adapter TOML rules. The previous
"stuck fallback" that injected a bare "1" when the screen froze with
no prompt visible was removed on 2026-06-10 — see
``docs/legacy/monitor-auto-confirm-v1.md`` for the archived rationale.

Auxiliary screen signals (optional, from TOML config):
  busy_pattern: "ing…" style → definitely busy, reset idle
  done_pattern: "ed for Xs" style → task done, fast-track idle with prompt

Logging levels:
  DEBUG  - every cycle decision (hash, idle_for, why skipped, screen tail)
  INFO   - state changes, auto-confirm, idle, auto-exit
  WARNING- unexpected situations
  ERROR  - crashes, session errors

Refactor note: the per-tick logic lives in ``camc_pkg.monitor_features``
as a coarse-grained 3-phase pipeline (before_confirm → confirm →
after_confirm). This loop captures the screen, builds a MonitorSnapshot,
calls each registered+enabled feature's phase hooks in order, and
applies the returned action dicts (send_input, send_key, store_update,
event, log, halt_cycle). A halt_cycle from the confirm phase skips the
after_confirm phase entirely. Health-check and auto-exit stay inline.
"""

import errno
import hashlib
import logging
import os
import signal
import sys
import time

from camc_pkg import LOGS_DIR, log
from camc_pkg.tool_launcher import record_uses_tool_launcher, launcher_start_pending
from camc_pkg.utils import _now_iso
from camc_pkg.adapters import _load_config, _load_boot_config
from camc_pkg.storage import AgentStore, EventStore
from camc_pkg.transport import (
    capture_tmux, tmux_session_exists, tmux_send_input, tmux_send_key,
    tmux_kill_session, tmux_is_attached, insert_prompt,
    tmux_cursor_flag,
)
from camc_pkg.detection import is_ready_for_input, is_ready_for_boot
from camc_pkg.monitor_features import (
    MonitorSnapshot, MonitorRuntime, build_features,
)
from camc_pkg.owner_messages import OwnerMessageRelay


def stop_agent_api_proxy(agent, cleanup_home=True):
    from camc_pkg.api_proxy import stop_agent_api_proxy as _api_proxy_stop
    return _api_proxy_stop(agent, cleanup_home=cleanup_home)


_AUTO_CONFIRM_REFRESH_SECONDS = 10.0
_MONITOR_STORAGE_ERRORS = frozenset((errno.ESTALE, errno.ENOLCK, errno.EIO,
                                    errno.ETIMEDOUT))


def _screen_tail(output, n=3):
    """Last n non-empty lines of screen output, for logging."""
    lines = [l.strip() for l in output.rstrip("\n").split("\n") if l.strip()]
    return " | ".join(lines[-n:]) if lines else "(empty)"


# ANSI CSI (`ESC[...letter`) + OSC (`ESC]...BEL`). Sequences arriving with
# stray bytes will fall through and be stripped by the printable-ASCII /
# CJK pass below — this regex covers the structured cases only.
import re as _re
_ANSI_RE = _re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07")
# [0-9]+ — strictly ASCII. We MUST NOT use ``\d`` here: Python's
# ``\d`` is Unicode-aware and would also strip e.g. fullwidth digits
# (０-９, U+FF10..U+FF19), Arabic-Indic digits, and other decimal
# digit codepoints. The user spec keeps non-ASCII characters
# (Chinese/CJK and anything else printable) in hash1; only the
# Western 0-9 run gets removed.
_DIGITS_RE = _re.compile(r"[0-9]+")


def _normalize_screen(text):
    """Return a stable, content-only view of a tmux capture.

    Keeps only printable ASCII (space..tilde) and CJK characters
    (CJK Unified Ideographs / Extension A, CJK Symbols and
    Punctuation, halfwidth+fullwidth forms). Preserves ``\\n`` and
    ``\\t`` so line / column structure survives for hash comparison.

    Strips:
      * the trailing status-bar line (Claude's `? for shortcuts` ↔
        `esc to interrupt` flicker — same trim the legacy hash did);
      * ANSI CSI/OSC escape sequences;
      * everything else (control chars, emoji, box-drawing, dingbats,
        sparklines, all other Unicode blocks).

    Python 3.6+, stdlib only. UTF-8 throughout.
    """
    if not text:
        return ""
    body = text.rsplit("\n", 1)[0] if "\n" in text else text
    body = _ANSI_RE.sub("", body)
    out = []
    append = out.append
    for ch in body:
        if ch == "\n" or ch == "\t":
            append(ch)
            continue
        cp = ord(ch)
        if 0x20 <= cp <= 0x7e:
            append(ch)
            continue
        if (0x4e00 <= cp <= 0x9fff or       # CJK Unified Ideographs
            0x3400 <= cp <= 0x4dbf or       # CJK Extension A
            0x3000 <= cp <= 0x303f or       # CJK Symbols and Punctuation
            0xff00 <= cp <= 0xffef):        # Halfwidth + Fullwidth Forms
            append(ch)
    return "".join(out)


def _strip_ascii_digits(text):
    """Remove ASCII digit runs. CJK digits (一二三 / 零) are untouched
    because they are not in 0-9; they stay in the hash so genuine
    Chinese-language progress text is not flattened."""
    return _DIGITS_RE.sub("", text)


def _content_hash(text):
    """Short stable MD5 hex digest used as a screen-content fingerprint."""
    return hashlib.md5(text.encode("utf-8")).hexdigest()[:8]


def _make_prompt_observer(config, boot_config=None):
    """Build the shared prompt observation callback for ``insert_prompt``."""
    def observe(session_id):
        output = capture_tmux(session_id, lines=128) or ""
        cursor_flag = tmux_cursor_flag(session_id)
        cursor_flag_supported = bool(
            getattr(config, "cursor_flag_support", True))
        if boot_config is not None:
            cursor_flag_supported = cursor_flag_supported and bool(
                getattr(boot_config, "cursor_flag_support", True))
        normalized = _normalize_screen(output)
        hash0 = _content_hash(normalized)
        hash1 = _content_hash(_strip_ascii_digits(normalized))
        # BootPromptFeature already gates its action on the configured
        # stability window.  The wrapper itself needs the current cursor
        # signal, not a zero-age stability check that would reject every
        # visible cursor line.
        if config is None:
            ready = bool(output.strip()) and cursor_flag == 1
        elif boot_config is not None:
            ready = is_ready_for_boot(
                output, boot_config, config, stable_for=None,
                cursor_flag=cursor_flag)
        else:
            ready = is_ready_for_input(
                output, config, stable_for=None,
                cursor_flag=cursor_flag)
        return {"ready": bool(ready), "cursor_flag": cursor_flag,
                "cursor_flag_supported": cursor_flag_supported,
                "hash0": hash0, "hash1": hash1}
    return observe


def _apply_action(action, *, session, agent_id, store, events_fn,
                  runtime=None, config=None, boot_config=None):
    """Apply a single step action dict to the real world. Returns
    (halt_cycle, sleep_seconds). halt_cycle=True means the loop must
    stop running further steps in this cycle and skip the inline
    stuck-fallback / auto-exit blocks (matching the original
    ``time.sleep(confirm_sleep); continue`` semantics)."""
    kind = action.get("kind")
    if kind == "log":
        getattr(log, action.get("level", "debug"))(action.get("msg", ""))
    elif kind == "send_input":
        tmux_send_input(session, action["text"],
                        send_enter=action.get("send_enter", True))
    elif kind == "submit_input":
        active_config = config or getattr(runtime, "config", None)
        active_boot_config = boot_config or getattr(runtime, "boot_config", None)
        observer = _make_prompt_observer(
            active_config, active_boot_config if action.get("boot_prompt") else None)
        result = insert_prompt(
            session, action["text"], observe_fn=observer,
            submit_delay=action.get("submit_delay", 0.5),
            ready_timeout=action.get("ready_timeout", 10.0))
        if not result.get("ok"):
            log.warning("Prompt insertion failed phase=%s reason=%s",
                        result.get("phase"), result.get("reason"))
            return False, 0.0
        if runtime is not None and action.get("boot_prompt"):
            log.info("Boot: prompt injected (%d chars)" % len(action["text"]))
            runtime.boot_prompt_sent = True
            runtime.in_initializing = False
            runtime.left_initializing = True
            store.update(agent_id, state="running", phase="started",
                         expected_launch_id=getattr(runtime, "launch_id", None))
            events_fn("boot_ready", {
                "prompt_sent": True,
                "phase": result.get("phase"),
            })
    elif kind == "send_key":
        tmux_send_key(session, action["key"])
    elif kind == "sleep":
        time.sleep(float(action.get("seconds", 0) or 0))
    elif kind == "store_update":
        fields = dict(action.get("fields", {}))
        if fields.get("status") == "dead":
            fields["completed_at"] = _now_iso()
        store.update(agent_id, expected_launch_id=getattr(runtime, "launch_id", None), **fields)
    elif kind == "event":
        events_fn(action["name"], action.get("detail"))
    elif kind == "halt_cycle":
        return True, float(action.get("sleep", 0) or 0)
    return False, 0.0


def _task_prompt(agent):
    task = agent.get("task")
    if isinstance(task, dict):
        return task.get("prompt") or ""
    return agent.get("prompt") or ""


def _task_tool(agent):
    task = agent.get("task")
    return task.get("tool") if isinstance(task, dict) else agent.get("tool")


def _refresh_boot_runtime(runtime, store, agent_id, boot_config):
    rec = store.get(agent_id) or {}
    runtime.in_initializing = rec.get("phase") == "initializing"
    runtime.feature_state["waiting_for_launcher"] = False
    if runtime.in_initializing:
        task = rec.get("task") or {}
        runtime.boot_prompt = ("" if task.get("prompt_in_command") or
                               task.get("requested_tool") else
                               _task_prompt(rec))
        launcher = ((rec.get("runtime") or {}).get("launcher") or {})
        launch_status = launcher.get("launch_status_file")
        if launch_status and not runtime.feature_state.get("launcher_started"):
            # The target records a transport after resolution, immediately
            # before exec. Queue time is not tool startup time.
            boot_wait = (boot_config.startup_wait if boot_config
                         else runtime.config.startup_wait)
            runtime.boot_deadline = time.time() + boot_wait
            if not launcher_start_pending(rec):
                runtime.feature_state["launcher_started"] = True
            else:
                runtime.feature_state["waiting_for_launcher"] = True
        if not runtime.boot_deadline:
            boot_wait = (boot_config.startup_wait if boot_config
                         else runtime.config.startup_wait)
            runtime.boot_deadline = time.time() + boot_wait


def _refresh_auto_confirm(features, store, agent_id, state, now):
    if now < state["next_check"]:
        return
    state["next_check"] = now + _AUTO_CONFIRM_REFRESH_SECONDS
    path = getattr(store, "_path", None)
    try:
        mtime = os.stat(path).st_mtime if path else None
    except OSError:
        mtime = None
    if state["loaded"] and state["mtime"] == mtime:
        # A target receipt can change without rewriting agents.json. Inspect
        # only cached launcher metadata until local fallback changes policy.
        metadata = state.get("launcher_metadata")
        cached = {"runtime": {"launcher": metadata} if metadata is not None else {}}
        if state.get("uses_launcher") == record_uses_tool_launcher(cached):
            return
    record = store.get(agent_id) or {}
    task = record.get("task") if isinstance(record, dict) else None
    value = (task.get("auto_confirm") if isinstance(task, dict)
             else record.get("auto_confirm"))
    uses_launcher = record_uses_tool_launcher(record)
    enabled = False if uses_launcher else (
        value if isinstance(value, bool) else True)
    for feature in features:
        if feature.name == "auto_confirm":
            feature.enabled = enabled
    state.update(mtime=mtime, loaded=True, uses_launcher=uses_launcher,
                 launcher_metadata=(record.get("runtime") or {}).get("launcher"))


def _consume_custom_launch_exit(store, agent_id, events_fn):
    """Persist a custom tool's terminal exit without touching its tmux shell."""
    rec = store.get(agent_id) or {}
    runtime = rec.get("runtime") if isinstance(rec, dict) else None
    observed = runtime.get("observed_tool") if isinstance(runtime, dict) else None
    if observed:
        from camc_pkg.cli import _live_tool_identity
        identity = _live_tool_identity(observed["pid"], observed["tool"])
        if identity == (observed["pid"], observed["start_time"]):
            return False  # An old launch receipt cannot stop this live tool.
        try:
            with open("/proc/%d/stat" % observed["pid"]) as stream:
                fields = stream.read().rsplit(")", 1)[1].split()
            if fields[0] not in ("Z", "X") and fields[19] == observed["start_time"]:
                return False  # Unreadable argv is not evidence of exit.
        except FileNotFoundError:
            pass
        except (OSError, ValueError, IndexError):
            return False
        changed = []
        def stop_observed(records):
            for current in records:
                if (current["id"] == agent_id and current.get("status") == "alive"
                        and current.get("launch_id") == rec.get("launch_id")
                        and (current.get("runtime") or {}).get("observed_tool") == observed):
                    current.update(status="dead", state="stopped", phase=None,
                                   completed_at=_now_iso(),
                                   exit_reason="Observed tool process exited (tmux retained)")
                    changed.append(True)
                    break
            return records
        store._modify(stop_observed)
        if changed:
            events_fn("tool_exit", {"reason": "observed tool process exited"})
        return bool(changed)
    custom = runtime.get("custom_launch") if isinstance(runtime, dict) else None
    status_path = custom.get("exit_status_path") if isinstance(custom, dict) else None
    if not status_path or not os.path.isfile(status_path):
        return False
    try:
        with open(status_path, "r") as f:
            code = int(f.read().strip())
    except (OSError, ValueError):
        log.warning("Ignoring invalid custom launch status: %s", status_path)
        return False
    try:
        os.unlink(status_path)
    except OSError:
        pass
    failed = code != 0 or rec.get("phase") == "initializing"
    reason = ("Tool exited before startup readiness (code %d)" % code
              if rec.get("phase") == "initializing" else
              "Tool exited with code %d (tmux retained)" % code)
    store.update(agent_id,
                 expected_launch_id=rec.get("launch_id"),
                 status="dead", state="failed" if failed else "stopped",
                 exit_reason=reason,
                 completed_at=_now_iso())
    events_fn("tool_exit", {"code": code, "failed": failed})
    return True


def run_monitor_loop(session, agent_id, config, store, pid_path=None, events=None,
                     boot_config=None, stop_requested=None, expected_tool=None):
    if pid_path:
        with open(pid_path, "w") as f:
            f.write(str(os.getpid()))

    stop_requested = stop_requested if stop_requested is not None else [False]
    signal.signal(signal.SIGTERM, lambda s, f: stop_requested.__setitem__(0, True))

    def _event(etype, detail=None):
        if events:
            events.append(agent_id, etype, detail)

    _event("monitor_start")
    log.info("Config: confirm_cooldown=%.1f confirm_sleep=%.1f health_check=%.1f",
             config.confirm_cooldown, config.confirm_sleep, config.health_check_interval)

    # Build the per-tick feature pipeline once. Stuck-fallback /
    # auto-exit / health-check are NOT in the pipeline yet — they
    # remain inline below per the v1 scope.
    runtime = MonitorRuntime(agent_id, config, now=time.time())
    runtime.store = store
    runtime.launch_id = (store.get(agent_id) or {}).get("launch_id")
    monitored_tool = expected_tool or _task_tool(store.get(agent_id) or {})
    reload_tool = False
    runtime.boot_config = boot_config
    runtime.prompt_after_launch = bool(config.prompt_after_launch)
    boot_wait = (boot_config.startup_wait if boot_config else config.startup_wait)
    runtime.boot_deadline = time.time() + boot_wait
    runtime.last_health = runtime.last_change
    features = build_features()
    auto_confirm_state = {"next_check": 0.0, "mtime": None, "loaded": False}
    prev_output = ""
    _refresh_boot_runtime(runtime, store, agent_id, boot_config)
    message_relay = None
    try:
        from camc_pkg.cli import _launch_worker_command
        message_relay = OwnerMessageRelay(
            store.get(agent_id) or {}, _launch_worker_command(agent_id)[:-2])
    except (OSError, ValueError, TypeError, KeyError) as exc:
        log.warning("Owner messaging unavailable: %s", exc)

    def _run_phase(snap, phase_name):
        """Apply the given phase hook on every enabled feature, in
        ``order`` ascending. Returns (halted, sleep_seconds) — halted
        signals the driver to skip remaining phases for this cycle."""
        for feat in features:
            if not feat.enabled:
                continue
            hook = getattr(feat, phase_name, None)
            if hook is None:
                continue
            for action in hook(snap, runtime):
                halt, slp = _apply_action(
                    action,
                    session=session, agent_id=agent_id,
                    store=store, events_fn=_event, runtime=runtime,
                    config=config, boot_config=boot_config,
                )
                if halt:
                    return True, slp
        return False, 0.0

    try:
        while not stop_requested[0]:
            current = store.get(agent_id)
            if not current:
                log.info("Monitor stopping: agent record removed")
                return
            if current.get("status") != "alive":
                log.info("Monitor stopping: agent status=%s", current.get("status"))
                return
            if current.get("launch_id") != runtime.launch_id:
                log.info("Monitor stopping: launch changed from %s to %s",
                         runtime.launch_id, current.get("launch_id"))
                return
            if _task_tool(current) != monitored_tool:
                log.info("Monitor reloading: pane tool changed")
                reload_tool = True
                return "tool_changed"
            now = time.time()
            if message_relay is not None:
                try:
                    message_relay.tick()
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    log.warning("Owner messaging tick failed: %s", exc)
            runtime.cycle += 1
            cycle = runtime.cycle
            _refresh_auto_confirm(features, store, agent_id,
                                  auto_confirm_state, now)
            _refresh_boot_runtime(runtime, store, agent_id, boot_config)
            if _consume_custom_launch_exit(store, agent_id, _event):
                log.info("Custom tool exit recorded; tmux session retained")
                return

            # --- 1. Health check (every 15s) ---
            if now - runtime.last_health >= config.health_check_interval:
                runtime.last_health = now
                alive = tmux_session_exists(session)
                log.debug("[%d] Health check: session=%s alive=%s", cycle, session, alive)
                if not alive:
                    # Retry to avoid transient false positives (tmux server hiccup,
                    # heavy load, etc.).  A single failed check previously caused
                    # agents to be incorrectly marked completed.
                    confirmed_dead = True
                    for retry in range(3):
                        time.sleep(2)
                        if tmux_session_exists(session):
                            log.info("Session reappeared on retry %d — false alarm", retry + 1)
                            confirmed_dead = False
                            break
                    if not confirmed_dead:
                        continue
                    from camc_pkg.transport import _find_tmux_socket, _tmux_server_pid_for_socket
                    sock = _find_tmux_socket(session)
                    if sock and _tmux_server_pid_for_socket(sock):
                        log.warning("Tmux query failed but server remains alive; retaining agent state")
                        continue
                    reason = "Tmux session disappeared without a tool exit receipt"
                    store.update(agent_id, expected_launch_id=runtime.launch_id,
                                 status="dead", state="failed",
                                 exit_reason=reason, completed_at=_now_iso())
                    agent_rec = store.get(agent_id)
                    if agent_rec and agent_rec.get("launch_id") == runtime.launch_id:
                        stop_agent_api_proxy(agent_rec)
                    _event("tool_exit", {"status": "dead", "state": "failed", "reason": reason})
                    return

            # --- 2. Capture screen ---
            output = capture_tmux(session, lines=128)
            if output.strip():
                prev_output = output

            # Content hashes:
            #   hash0 = normalized screen (printable ASCII + CJK,
            #           status-bar line stripped, ANSI/control stripped).
            #           This is the canonical idle signal.
            #   hash1 = hash0 with ASCII digits removed. If hash1 is
            #           stable while hash0 keeps changing, only numbers
            #           are churning (timer / progress / spinner): the
            #           agent is still working, NOT idle. Used as a
            #           diagnostic and a guard against numeric churn
            #           starving idle detection.
            normalized = _normalize_screen(output)
            h0 = _content_hash(normalized)
            h1 = _content_hash(_strip_ascii_digits(normalized))
            prev_h_for_log = runtime.prev_hash
            changed = h0 != runtime.prev_hash
            runtime.prev_hash = h0
            # Per-tick hash1 churn tracking (separate from hash0's
            # runtime.last_change which drives the idle decision).
            if h1 != getattr(runtime, "prev_hash1", ""):
                runtime.last_change_hash1 = now
            runtime.prev_hash1 = h1
            idle_for_hash1 = now - getattr(
                runtime, "last_change_hash1", now)

            if not output.strip():
                log.debug("[%d] Empty screen, skipping", cycle)
                time.sleep(1)
                continue

            # Native tmux cursor state is separate from captured text.  A
            # failed/unsupported query returns None and all key injection
            # paths fail closed until the next cycle can classify it.
            cursor_flag = tmux_cursor_flag(session)

            # Compute auxiliary screen signals + tail_lines for the snapshot.
            tail_lines = [l for l in output.rstrip("\n").split("\n") if l.strip()][-5:]
            tail_text = "\n".join(tail_lines)
            screen_busy = (config.busy_pattern and
                           bool(config.busy_pattern.search(tail_text)))
            screen_done = (config.done_pattern and
                           bool(config.done_pattern.search(tail_text)))
            bare_prompt = any(
                l.strip() in ("❯", ">", "›")  # ❯  >  ›
                for l in tail_lines
            )
            prompt_visible = (
                is_ready_for_boot(output, boot_config, config,
                                  cursor_flag=cursor_flag)
                if runtime.in_initializing
                else is_ready_for_input(output, config,
                                        cursor_flag=cursor_flag))
            idle_for = now - runtime.last_change
            runtime.prev_output = prev_output

            snap = MonitorSnapshot(
                output=output, hash=h0, prev_hash=prev_h_for_log,
                changed=changed, now=now, cycle=cycle,
                prompt_visible=prompt_visible,
                screen_busy=bool(screen_busy),
                screen_done=bool(screen_done),
                bare_prompt=bare_prompt,
                tail_lines=tail_lines, idle_for=idle_for,
                hash0=h0, hash1=h1,
                idle_for_hash1=idle_for_hash1,
                cursor_flag=cursor_flag,
            )

            # Periodic debug summary (every 30 cycles ≈ 30s)
            if cycle % 30 == 0:
                log.debug(
                    "[%d] h0=%s h1=%s changed=%s idle_for=%.0fs "
                    "idle_for_h1=%.0fs prompt=%s state=%s "
                    "has_worked=%s idle_confirmed=%s",
                    cycle, h0, h1, changed, idle_for, idle_for_hash1,
                    prompt_visible, runtime.current_state,
                    runtime.has_worked, runtime.idle_confirmed)
                log.debug("[%d] screen: %s", cycle, _screen_tail(output))

            # --- Feature pipeline: 3 phases per cycle ---
            # Phase A (before_confirm): busy/done signals.
            # Phase B (confirm):        auto-confirm rules. May halt.
            # Phase C (after_confirm):  state detect, output change, idle.
            # A halt from any earlier phase skips later phases for this
            # cycle, matching the legacy `time.sleep(...); continue`.
            halted, halt_sleep = _run_phase(snap, "before_confirm")
            if not halted:
                halted, halt_sleep = _run_phase(snap, "confirm")
            if not halted:
                halted, halt_sleep = _run_phase(snap, "after_confirm")
            if halted:
                if halt_sleep > 0:
                    time.sleep(halt_sleep)
                continue

            # --- 6b. (Removed 2026-06-10) Legacy stuck fallback ---
            # The previous code sent a hardcoded "1" into the pane when
            # the screen had been frozen for >=120s and no prompt was
            # visible. That nudge was not driven by any TOML rule and
            # has been removed as part of the TOML-only auto-confirm
            # simplification. See docs/legacy/monitor-auto-confirm-v1.md.
            # Tools that need a nudge in this state should declare it
            # as a TOML [[confirm]] rule instead.

            # --- 7. Auto-exit ---
            if runtime.idle_confirmed:
                attached = tmux_is_attached(session)
                if attached:
                    log.debug("[%d] Idle but user attached, waiting", cycle)
                else:
                    agent_rec = store.get(agent_id)
                    ae = None
                    aee = False  # auto_exit_enable — safety arm, default False
                    if agent_rec:
                        t = agent_rec.get("task")
                        if isinstance(t, dict):
                            ae = t.get("auto_exit")
                            aee = bool(t.get("auto_exit_enable", False))
                        else:
                            ae = agent_rec.get("auto_exit")
                            aee = bool(agent_rec.get("auto_exit_enable", False))
                    if ae is None:
                        ae = getattr(config, "auto_exit", False)
                    # Two-key safety: auto_exit alone is treated as a no-op
                    # unless the agent record also has auto_exit_enable=True.
                    # The idle detector is heuristic (prompt visible + hash
                    # stable 60s); "thinking for a minute" and "done" look
                    # identical on screen, and the false-positive cost is
                    # lost work. The arming flag is intentionally hidden
                    # (only power-users who understand the trade-off should
                    # reach for it) — keep this log at DEBUG so we don't
                    # advertise it.
                    if ae and not aee:
                        log.debug("[%d] idle + auto_exit set, but not armed", cycle)
                        time.sleep(1)
                        continue
                    if ae:
                        exit_action = getattr(config, "exit_action", "kill_session")
                        log.info("Auto-exit: action=%s (idle_for=%.0fs)", exit_action, idle_for)
                        if exit_action == "kill_session":
                            tmux_kill_session(session)
                        elif exit_action == "send_exit":
                            tmux_send_input(session, getattr(config, "exit_command", "/exit"), send_enter=True)
                            for _ in range(10):
                                time.sleep(1)
                                if not tmux_session_exists(session):
                                    break
                            else:
                                tmux_kill_session(session)
                        store.update(agent_id, expected_launch_id=runtime.launch_id, status="dead", state="stopped",
                                     exit_reason="Task completed (auto-exit)",
                                     completed_at=_now_iso())
                        agent_rec = store.get(agent_id)
                        if agent_rec and agent_rec.get("launch_id") == runtime.launch_id:
                            stop_agent_api_proxy(
                                agent_rec,
                                cleanup_home=not tmux_session_exists(session))
                        _event("tool_exit", {"status": "dead", "state": "stopped", "reason": "auto-exit"})
                        return
                    else:
                        log.debug("[%d] Idle but auto_exit disabled", cycle)

            time.sleep(1)
    finally:
        if message_relay is not None:
            try:
                message_relay.close()
            except (OSError, ValueError) as exc:
                log.warning("Owner messaging shutdown failed: %s", exc)
        if stop_requested[0]:
            log.info("Monitor stopping: received SIGTERM")
        if pid_path and not reload_tool:
            _remove_own_monitor_pid(pid_path)


def _remove_own_monitor_pid(pid_path):
    try:
        with open(pid_path) as stream:
            own_pid = stream.read().strip() == str(os.getpid())
        if own_pid:
            os.unlink(pid_path)
    except OSError:
        pass


def _run_monitor(agent_id):
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
    except OSError:
        pass
    log_path = os.path.join(LOGS_DIR, "monitor-%s.log" % agent_id)
    for h in logging.root.handlers[:]:
        logging.root.removeHandler(h)
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s [monitor] %(levelname)s %(message)s",
        filename=log_path,
    )
    from camc_pkg import __version__, __build__
    log.info("Monitor starting for agent %s (pid=%d) camc=%s (%s)",
             agent_id, os.getpid(), __version__, __build__ or "dev")

    # A failed NFS/JSON read must reach the retry loop, never look like a
    # successfully read registry in which the agent has been removed.
    store = AgentStore(strict_reads=True)
    events = EventStore()
    from camc_pkg import PIDS_DIR
    try:
        os.makedirs(PIDS_DIR, exist_ok=True)
    except OSError:
        pass
    pid_path = os.path.join(PIDS_DIR, "%s.pid" % agent_id)

    launch_id = None
    bound_launch = False
    stop_requested = [False]
    signal.signal(signal.SIGTERM, lambda s, f: stop_requested.__setitem__(0, True))
    max_restarts = 5
    attempt = storage_failures = 0
    while True:
        if stop_requested[0]:
            break
        running_since = time.monotonic()
        try:
            agent = store.get(agent_id)
            if not agent:
                log.info("Monitor stopping: agent record removed")
                break
            if agent.get("status") != "alive":
                log.info("Monitor stopping: agent status=%s", agent.get("status"))
                break
            if bound_launch and agent.get("launch_id") != launch_id:
                log.info("Monitor stopping: launch changed from %s to %s",
                         launch_id, agent.get("launch_id"))
                break
            launch_id = agent.get("launch_id")
            bound_launch = True
            _t = agent.get("task")
            _tool = _t.get("tool", "claude") if isinstance(_t, dict) else agent.get("tool", "claude")
            _session = agent.get("tmux_session") or agent.get("session", "")
            _path = agent.get("context_path") or agent.get("path", "")
            config = _load_config(_tool)
            boot_config = _load_boot_config(_tool)
            log.info("Tool=%s session=%s path=%s", _tool, _session, _path)
            log.info("Confirm rules: %s", [(p.pattern, r, e) for p, r, e in config.confirm_rules])
            if boot_config:
                log.info("Boot rules: %s", [(p.pattern, r, e) for p, r, e in boot_config.confirm_rules])
            result = run_monitor_loop(_session, agent_id, config, store, pid_path=pid_path,
                             events=events, boot_config=boot_config,
                             stop_requested=stop_requested, expected_tool=_tool)
            if result == "tool_changed":
                continue
            break
        except Exception as e:
            stable = time.monotonic() - running_since >= 60
            registry_missing = (isinstance(e, OSError) and e.errno == errno.ENOENT
                                and getattr(e, "filename", None) == store._path)
            if (isinstance(e, OSError) and
                    (e.errno in _MONITOR_STORAGE_ERRORS or registry_missing)):
                # A shared filesystem outage is not a broken monitor. Retain
                # ownership, back off, and re-open storage until it recovers or
                # SIGTERM arrives. Never turn six scattered NFS faults into a
                # lifetime limit on an otherwise healthy agent's monitor.
                storage_failures = 1 if stable else storage_failures + 1
                delay = min(30, 5 * storage_failures)
                log.warning("Monitor storage unavailable (errno=%s); retrying in %ds",
                            e.errno, delay)
            else:
                if stable:
                    attempt = 0
                log.error("Monitor crashed (failure %d/%d): %s", attempt + 1,
                          max_restarts + 1, e, exc_info=True)
                if attempt >= max_restarts:
                    log.error("Max restarts reached, giving up")
                    if bound_launch:
                        try:
                            store.update(agent_id, expected_launch_id=launch_id,
                                         monitor_error="Monitor exhausted restart attempts", pid=None)
                        except (OSError, ValueError):
                            log.error("Could not persist monitor failure: registry unavailable",
                                      exc_info=True)
                    break
                attempt += 1
                delay = 5 * attempt
            for _ in range(delay):
                if stop_requested[0]:
                    break
                time.sleep(1)
            log.info("Restarting monitor...")

    if stop_requested[0]:
        log.info("Monitor stopping: received SIGTERM")
    _remove_own_monitor_pid(pid_path)
    log.info("Monitor finished for agent %s", agent_id)
