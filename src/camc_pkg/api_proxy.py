import argparse
from collections import deque
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
import fcntl
import hashlib
import http.client
import json
import os
import random
import re
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import urlsplit

API_MODELS_FILE = os.path.join(os.path.expanduser("~/.cam"), "api-models.json")
_DEBUG_CACHE = {"path": None, "signature": None, "enabled": False, "settings": {}}
_MAX_RESPONSE_CAPTURE = 4 * 1024 * 1024
_MAX_ERROR_INSPECT = 64 * 1024
_MAX_CONNECT_ATTEMPTS = 3
_UPSTREAM_CONNECT_TIMEOUT = 30.0
# Pi/OpenAI clients allow ten minutes for the first response. Large-context
# prefill and reasoning must not be cut short by the proxy's old 90s timeout.
_UPSTREAM_READ_TIMEOUT = 600.0
_HOP_HEADERS = frozenset((
    "connection", "content-length", "host", "keep-alive",
    "proxy-authenticate", "proxy-authorization", "te", "trailer",
    "transfer-encoding", "upgrade", "accept-encoding",
))
_NATIVE_PATHS = {
    "/messages": "messages",
    "/messages/count_tokens": "messages",
    "/responses": "responses",
    "/chat/completions": "completions",
}


def _is_retryable_internal_400(status, body):
    """Identify IH's transient generic internal 400, not schema errors."""
    if int(status or 0) != 400:
        return False
    text = bytes(body or b"").decode("utf-8", "replace").lower()
    return "invalid_argument" in text and "internal error occurred" in text


RETRY_STATUS_POLICIES = {
    408: {"max_elapsed": 8.0, "initial_delay": .5, "max_delay": 2.0},
    409: {"max_elapsed": 8.0, "initial_delay": .5, "max_delay": 2.0},
    429: {"max_elapsed": 300.0, "initial_delay": 1.0,
          "max_delay": 30.0},
    500: {"max_elapsed": 8.0, "initial_delay": .5, "max_delay": 2.0},
    502: {"max_elapsed": 8.0, "initial_delay": .5, "max_delay": 2.0},
    503: {"max_elapsed": 8.0, "initial_delay": .5, "max_delay": 2.0},
    504: {"max_elapsed": 8.0, "initial_delay": .5, "max_delay": 2.0},
    400: {"max_elapsed": 8.0, "initial_delay": 1.0,
          "max_delay": 2.0, "retry_if": _is_retryable_internal_400},
}

try:
    from http.server import ThreadingHTTPServer
except ImportError:
    # Python 3.6 ships HTTPServer but not ThreadingHTTPServer. CAMC supports
    # that runtime on older fleet hosts, so provide the identical stdlib mixin.
    class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
        daemon_threads = True


def upstream_request_path(upstream_url, request_path):
    """Join a client request to the upstream without duplicating ``/v1``."""
    upstream = urlsplit(str(upstream_url or ""))
    request = urlsplit(str(request_path or "/"))
    base = upstream.path.rstrip("/")
    path = request.path or "/"
    if base and (path == base or path.startswith(base + "/")):
        joined = path
    else:
        joined = base + (path if path.startswith("/") else "/" + path)
    if request.query:
        joined += "?" + request.query
    return joined or "/"


def upstream_request_headers(headers, body_length):
    """Build upstream headers with readable usage data for optional logging."""
    result = {key: value for key, value in headers.items()
              if key.lower() not in _HOP_HEADERS}
    result["Accept-Encoding"] = "identity"
    result["Content-Length"] = str(body_length)
    return result


def native_endpoint_for_path(request_path):
    """Return the native protocol name for one supported LLM path."""
    path = urlsplit(str(request_path or "/")).path.rstrip("/") or "/"
    if path.startswith("/v1/"):
        path = path[3:]
    return _NATIVE_PATHS.get(path)


def _retry_after_seconds(value, now=None):
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            dt = parsedate_to_datetime(str(value))
            return max(0.0, dt.timestamp() - (time.time() if now is None else now))
        except (TypeError, ValueError, OverflowError):
            return None


def request_upstream_with_retry(connect, method, path, body, headers,
                                policies=None, sleep=None,
                                monotonic=None,
                                jitter=None, on_retry=None,
                                prepare_response=None):
    """Open an upstream response, hiding only configured transient statuses."""
    policies = RETRY_STATUS_POLICIES if policies is None else policies
    sleep = sleep or time.sleep
    monotonic = monotonic or time.monotonic
    jitter = jitter or (lambda delay: random.uniform(delay * .8, delay * 1.2))
    started, attempts = monotonic(), 0
    while True:
        conn = None
        response = None
        try:
            conn = connect()
            stream_socket = getattr(conn, "sock", None)
            if stream_socket is not None:
                # Share the first-response budget across connection retries;
                # do not spend ten minutes again on each attempt.
                remaining = _UPSTREAM_READ_TIMEOUT - (monotonic() - started)
                if remaining <= 0:
                    raise socket.timeout("upstream response deadline exceeded")
                stream_socket.settimeout(remaining)
            conn.request(method, path, body, headers)
            response = conn.getresponse()
            if response.status == 200 and prepare_response:
                prepare_response(response)
            if stream_socket is not None and stream_socket.fileno() >= 0:
                stream_socket.settimeout(_UPSTREAM_READ_TIMEOUT)
        except (OSError, http.client.HTTPException):
            if response is not None:
                response.close()
            if conn:
                try:
                    conn.close()
                except (IOError, OSError):
                    pass
            attempts += 1
            delay = min(2.0, .5 * (2 ** (attempts - 1)))
            if (attempts >= _MAX_CONNECT_ATTEMPTS or delay >=
                    _UPSTREAM_READ_TIMEOUT - (monotonic() - started)):
                raise
            if on_retry:
                on_retry("connection", attempts, delay)
            sleep(delay)
            continue
        policy = policies.get(response.status)
        if not policy:
            return conn, response
        retry_if = policy.get("retry_if")
        if retry_if:
            try:
                inspected = response.read(_MAX_ERROR_INSPECT)
            except (IOError, OSError):
                inspected = b""
            response._camc_prefetched_body = inspected
            if not retry_if(response.status, inspected):
                return conn, response
        elapsed = monotonic() - started
        remaining = float(policy.get("max_elapsed", 0)) - elapsed
        base = min(float(policy.get("max_delay", 30)),
                   float(policy.get("initial_delay", 1)) * (2 ** attempts))
        retry_after = _retry_after_seconds(response.getheader("Retry-After"))
        if retry_after is not None:
            retry_after = min(retry_after, float(policy.get("max_delay", 30)))
        delay = max(.25, retry_after if retry_after is not None else jitter(base))
        if remaining <= 0 or delay > remaining:
            return conn, response
        response.read()
        conn.close()
        attempts += 1
        if on_retry:
            on_retry(response.status, attempts, delay)
        sleep(delay)


def read_upstream_response(response, size=65536):
    """Read a response while preserving the body inspected for retry."""
    prefetched = getattr(response, "_camc_prefetched_body", b"")
    if prefetched:
        chunk = prefetched[:size]
        remainder = prefetched[len(chunk):]
        if remainder:
            response._camc_prefetched_body = remainder
        else:
            try:
                del response._camc_prefetched_body
            except AttributeError:
                pass
        return chunk
    # HTTPResponse.read(size) waits for size bytes or EOF, even on SSE. read1
    # forwards whatever has arrived without waiting to fill a 64 KiB buffer.
    read = getattr(response, "read1", response.read)
    chunk = read(size)
    if not chunk and getattr(response, "length", None) not in (None, 0):
        raise http.client.IncompleteRead(b"", response.length)
    return chunk


def _cleanup_agent_runtime_home(agent, owner):
    """Clean an owned adapter overlay plus obsolete API-home state."""
    runtime = agent.get("runtime") if isinstance(agent, dict) else None
    storage = runtime.get("storage") if isinstance(runtime, dict) else None
    home_info = storage.get("overlay") if isinstance(storage, dict) else None
    if not isinstance(home_info, dict) and isinstance(runtime, dict):
        home_info = runtime.get("home")  # short-lived full-home WIP records
    if isinstance(home_info, dict):
        try:
            from camc_pkg.runtime_env import remove_agent_runtime_home
            remove_agent_runtime_home(home_info, owner_id=owner)
        except (IOError, OSError, ValueError):
            pass

    task = agent.get("task") if isinstance(agent, dict) else None
    tool = ((task or {}).get("tool") if isinstance(task, dict) else None) or (
        agent.get("tool") if isinstance(agent, dict) else None)
    if tool == "codex" and owner:
        try:
            from camc_pkg.api_resolver import remove_codex_api_config_dir
            remove_codex_api_config_dir(owner)
        except (IOError, OSError, ValueError):
            pass


# Kept as a private compatibility alias for older bundled callers.
_cleanup_agent_codex_home = _cleanup_agent_runtime_home


def stop_agent_api_proxy(agent, cleanup_home=True):
    """Terminate an owned proxy; overlay cleanup is lifecycle-owned.

    Monitor terminal paths call this only after tmux is gone and use the
    cleanup default.  CLI kill/rm explicitly defer cleanup until after their
    own tmux termination so open files cannot race recursive removal.
    """
    api = agent.get("api") if isinstance(agent, dict) else None
    owner = agent.get("id", "") if isinstance(agent, dict) else ""
    try:
        pid = int((api or {}).get("proxy_pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if pid > 0:
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as handle:
                cmdline = handle.read().decode("utf-8", "replace")
            marker = "--owner\x00%s\x00" % owner
            if "_api_proxy\x00" in cmdline and marker in cmdline:
                os.kill(pid, signal.SIGTERM)
        except (IOError, OSError):
            pass
    from camc_pkg.api_resolver import remove_target_api_config, request_target_api_stop
    request_target_api_stop(api, owner)
    remove_target_api_config(api, owner)
    if cleanup_home:
        _cleanup_agent_runtime_home(agent, owner)


def normalize_response_text_format(payload, tool, model):
    """Codex + DeepSeek V4 Pro only: supply its required text.format.

    Verified on Inference Hub, 2026-11-08: missing format returns HTTP 400.
    These are the current and legacy deployment IDs for that same model.
    See docs/testing/camc-api-proxy-compat-20261108.md. Never filter history.
    """
    if tool != "codex" or model not in (
            "provider/deepseek-ai/deepseek-v4-pro",
            "deepseek-v4-pro"):
        return False
    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, dict) or "format" in text:
        return False
    text["format"] = {"type": "text"}
    return True


def normalize_reasoning_effort(payload, mapping):
    """Map client effort names for Responses and Claude Messages payloads."""
    if not isinstance(payload, dict) or not isinstance(mapping, dict):
        return False
    normalized = False
    for field in ("reasoning", "output_config"):
        config = payload.get(field)
        if not isinstance(config, dict):
            continue
        effort = str(config.get("effort") or "").strip().lower()
        mapped = str(mapping.get(effort) or "").strip().lower()
        if not mapped or mapped == effort:
            continue
        config["effort"] = mapped
        normalized = True
    return normalized


def extract_usage(body):
    """Observe native usage without changing response bytes.

    Claude + any native Messages model: message_start carries input/cache
    counts; message_delta carries cumulative output counts. Merge, never sum
    these snapshots. Codex/Responses and Chat Completions also retain usage.
    """
    if not body:
        return {}
    objects = []
    try:
        objects.append(json.loads(bytes(body).decode("utf-8")))
    except (UnicodeDecodeError, ValueError):
        for raw in bytes(body).splitlines():
            if not raw.startswith(b"data:"):
                continue
            data = raw[5:].strip()
            if not data or data == b"[DONE]":
                continue
            try:
                objects.append(json.loads(data.decode("utf-8")))
            except (UnicodeDecodeError, ValueError):
                continue
    usage = {}
    for obj in objects:
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "error":
            return {}
        candidate = obj.get("usage")
        response = obj.get("response")
        if not isinstance(candidate, dict) and isinstance(response, dict):
            candidate = response.get("usage")
        message = obj.get("message")
        if not isinstance(candidate, dict) and isinstance(message, dict):
            candidate = message.get("usage")
        if isinstance(candidate, dict):
            for key, value in candidate.items():
                if isinstance(value, dict) and isinstance(usage.get(key), dict):
                    usage[key] = dict(usage[key], **value)
                else:
                    usage[key] = value
    return usage


def usage_log_shape(usage, complete=True):
    """Flatten only token counters for body- and credential-free logging."""
    if not isinstance(usage, dict):
        usage = {}
    fields = {"complete": int(bool(complete))}
    aliases = (
        ("input_tokens", ("input_tokens", "prompt_tokens")),
        ("output_tokens", ("output_tokens", "completion_tokens")),
        ("total_tokens", ("total_tokens",)),
        ("cache_read_input_tokens", ("cache_read_input_tokens",)),
        ("cache_creation_input_tokens", ("cache_creation_input_tokens",)),
    )
    for key, candidates in aliases:
        value = next((usage.get(name) for name in candidates
                      if isinstance(usage.get(name), (int, float)) and
                      not isinstance(usage.get(name), bool)), None)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            fields[key] = value
    details = (usage.get("input_tokens_details") or
               usage.get("prompt_tokens_details"))
    if isinstance(details, dict):
        value = details.get("cached_tokens")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            fields["cached_tokens"] = value
    return ",".join("%s=%s" % (key, fields[key]) for key in sorted(fields))


def proxy_settings():
    """Read live user settings once per file change, including debug/alerts."""
    try:
        stat = os.stat(API_MODELS_FILE)
        signature = (API_MODELS_FILE, stat.st_mtime, stat.st_size)
    except OSError:
        signature = (API_MODELS_FILE, None, None)
    if signature != (_DEBUG_CACHE["path"], _DEBUG_CACHE["signature"],
                     _DEBUG_CACHE.get("size")):
        enabled = False
        data = {}
        try:
            with open(API_MODELS_FILE, "r") as handle:
                data = json.load(handle)
                if not isinstance(data, dict):
                    data = {}
                enabled = data.get("debug_api_proxy") is True
        except (IOError, ValueError, AttributeError):
            pass
        _DEBUG_CACHE["path"] = API_MODELS_FILE
        _DEBUG_CACHE["signature"] = signature[1]
        _DEBUG_CACHE["size"] = signature[2]
        _DEBUG_CACHE["enabled"] = enabled
        _DEBUG_CACHE["settings"] = data
    return _DEBUG_CACHE["settings"]


def debug_log_file_for_owner(owner):
    """Return the fixed owner log path when JSON debug is enabled now."""
    proxy_settings()
    if not _DEBUG_CACHE["enabled"]:
        return ""
    safe_owner = re.sub(r"[^A-Za-z0-9_.-]", "_", str(owner or ""))
    return os.path.join(os.path.dirname(API_MODELS_FILE), "logs",
                        "api-proxy-%s.log" % safe_owner)


def write_proxy_log(log_file, transaction_id, event, method, request_path,
                    model, status, duration_ms, error_class, shape=""):
    """Append a deliberately body/token-free proxy transaction record."""
    if not log_file:
        return
    path = urlsplit(str(request_path or "/")).path or "/"
    safe_shape = re.sub(r"[^A-Za-z0-9_=,.-]", "_", str(shape or ""))
    line = ("%s tx=%s event=%s method=%s path=%s model=%s status=%s "
            "duration_ms=%d error=%s%s\n"
            % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               transaction_id, event, method, path, model, status,
               int(duration_ms), error_class or "-",
               (" shape=" + safe_shape) if safe_shape else ""))
    try:
        directory = os.path.dirname(log_file)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(log_file, "a") as handle:
            handle.write(line)
    except IOError:
        pass


def cache_token_counts(usage):
    """Return (cache reads, total input), or None when not reported.

    Native Claude Messages input excludes reads/writes; OpenAI input already
    includes cached tokens. Missing counters are unknown, never zero hits.
    """
    if not isinstance(usage, dict):
        return None
    def count(value):
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0
    inputs = usage.get("input_tokens", usage.get("prompt_tokens"))
    if not count(inputs):
        return None
    reads = usage.get("cache_read_input_tokens")
    writes = usage.get("cache_creation_input_tokens")
    if count(reads) and count(writes):
        return reads, inputs + reads + writes
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
    reads = details.get("cached_tokens") if isinstance(details, dict) else None
    if count(reads) and reads <= inputs:
        return reads, inputs
    return None


class CacheUsageMonitor(object):
    """API/tool/model rolling statistics shared by all proxy processes.

    No request/response mutation, process signals, or mail from status reads.
    SMTP runs in a bounded background thread, independently of API traffic.
    """

    def __init__(self, owner, tool, model, api_name="", provider=""):
        self.api_name = str(api_name or model)
        self.provider = str(provider)
        self.tool, self.model = str(tool), str(model)
        key = hashlib.sha256(json.dumps(
            [self.provider, self.api_name, self.tool, self.model],
            separators=(",", ":")).encode("utf-8")).hexdigest()
        self.path = os.path.join(os.path.dirname(API_MODELS_FILE), "logs",
                                 "api-cache-%s.json" % key)
        self.log_path = self.path[:-5] + ".log"
        self.lock = threading.Lock()
        self.samples = deque(maxlen=20)
        self.low_streak = 0
        self.mail = {"last_attempt_at": 0, "status": "not_sent"}
        self.snapshot = {}

    @contextmanager
    def _locked(self):
        # Shared Homes can have several proxies on different Linux hosts.
        # Reload under an OS lock so samples and email reservations cannot
        # overwrite each other. Never hold this lock during SMTP.
        with self.lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            fd = os.open(self.path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a+") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    self._load()
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _load(self):
        try:
            with open(self.path) as handle:
                old = json.load(handle)
            if (old.get("scope") == "api" and old.get("api") == self.api_name
                    and old.get("provider") == self.provider
                    and old.get("tool") == self.tool and old.get("model") == self.model):
                old_mail = old.get("email")
                if (isinstance(old_mail, dict) and
                        isinstance(old_mail.get("last_attempt_at"), (int, float))):
                    self.mail = dict(old_mail)
                samples = old.get("_samples") or []
                if isinstance(samples, list):
                    self.samples = deque(samples[-1000:], maxlen=max(3, min(
                        1000, int(old.get("window_requests") or 20))))
                self.low_streak = int(old.get("_low_streak") or 0)
                self.snapshot = old
        except (OSError, ValueError, AttributeError, TypeError):
            pass

    def _save(self, durable=False):
        directory = os.path.dirname(self.path)
        os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp-" + os.urandom(6).hex()
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(dict(self.snapshot, email=self.mail,
                               _samples=list(self.samples),
                               _low_streak=self.low_streak), handle)
                handle.write("\n")
                if durable:
                    handle.flush()
                    os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def observe(self, usage):
        policy = proxy_settings().get("cache_alert") or {}
        if not isinstance(policy, dict):
            policy = {}
        policy_error = False
        try:
            threshold = float(policy.get("min_hit_rate", 0.20))
            window = int(policy.get("window_requests", 20))
            minimum = int(policy.get("min_input_tokens", 50000))
            cooldown = float(policy.get("cooldown_seconds", 3600))
            if not (0 <= threshold <= 1 and 3 <= window <= 1000 and
                    minimum >= 0 and 60 <= cooldown <= 604800):
                raise ValueError("invalid cache alert policy")
        except (ValueError, TypeError, OverflowError):
            policy, threshold, window, minimum, cooldown = {}, .20, 20, 50000, 3600
            policy_error = True
        counts = cache_token_counts(usage)
        if counts is not None and counts[1] == 0:
            return
        with self._locked():
            if (self.samples.maxlen != window or
                    self.snapshot.get("threshold", threshold) != threshold):
                self.samples = deque(self.samples, maxlen=window)
                self.low_streak = 0
            self.samples.append(counts)
            known = [sample for sample in self.samples if sample is not None]
            reads = sum(sample[0] for sample in known)
            total = sum(sample[1] for sample in known)
            ratio = float(reads) / total if total else None
            state = ("invalid_policy" if policy_error else
                     "unknown" if len(known) < len(self.samples) else
                     "warming_up" if len(known) < window or total < minimum else
                     "low" if ratio is not None and ratio < threshold else "ok")
            self.low_streak = self.low_streak + 1 if state == "low" else 0
            now = time.time()
            previous = self.snapshot.get("state")
            self.snapshot = {
                "scope": "api", "api": self.api_name, "provider": self.provider,
                "tool": self.tool, "model": self.model,
                "updated_at": now, "state": state,
                "hit_rate": ratio if len(known) == len(self.samples) else None,
                "threshold": threshold,
                "cached_input_tokens": reads, "total_input_tokens": total,
                "window_requests": window, "observed_requests": len(self.samples),
                "known_requests": len(known), "unknown_requests": len(self.samples) - len(known),
                "alert_enabled": policy.get("enabled") is True,
            }
            if state != previous:
                write_proxy_log(self.log_path, "-", "cache_" + state, "-", "/",
                                self.model, "-", 0, "",
                                "tool=%s,api=%s,hit_rate=%s,threshold=%s" %
                                (self.tool, self.api_name, ratio, threshold))
            notify = (policy.get("enabled") is True and self.low_streak >= 3
                      and now - float(self.mail.get("last_attempt_at") or 0) >= cooldown)
            if notify and not policy.get("email_to"):
                self.mail["status"] = "not_configured"
                notify = False
            if notify:
                # Reserve before SMTP: unknown delivery outcomes must not cause
                # rapid retries, including across proxies and restarts.
                self.mail = {"last_attempt_at": now, "status": "pending"}
            self._save(durable=notify)
            if notify:
                worker = threading.Thread(target=self._notify,
                                          args=(dict(self.snapshot), dict(policy)))
                worker.daemon = True
                worker.start()

    def _notify(self, snapshot, policy):
        import getpass
        import smtplib
        from email.message import EmailMessage
        result = "accepted"
        try:
            recipient = str(policy.get("email_to") or "")
            if "@" not in recipient or any(c in recipient for c in "\r\n,"):
                raise ValueError("one email recipient is required")
            sender = str(policy.get("email_from") or
                         (getpass.getuser() + "@" + recipient.rsplit("@", 1)[1]))
            message = EmailMessage()
            message["From"], message["To"] = sender, recipient
            message["Subject"] = "[CAMC] Low API cache hit rate: %s" % self.api_name
            message.set_content(
                "API: %s\nProvider: %s\nTool: %s\nModel: %s\n"
                "Cache hit rate: %.2f%% (threshold %.2f%%)\n"
                "Window: %s requests; cached input: %s / total input: %s tokens\n"
                "Action: log and status warning only; API requests continue.\n"
                "Inspect: camc api status %s\n" %
                (self.api_name, self.provider, self.tool, self.model,
                 snapshot["hit_rate"] * 100, snapshot["threshold"] * 100,
                 snapshot["observed_requests"], snapshot["cached_input_tokens"],
                 snapshot["total_input_tokens"], self.api_name))
            with smtplib.SMTP(str(policy.get("smtp_host") or "example.com"),
                              int(policy.get("smtp_port") or 25), timeout=5) as relay:
                if relay.send_message(message):
                    result = "failed_or_unknown"
        except Exception as exc:
            result = "failed_or_unknown:" + exc.__class__.__name__
        with self._locked():
            if self.mail.get("last_attempt_at") != snapshot["updated_at"]:
                return
            self.mail["status"] = result
            try:
                self._save()
            except OSError:
                pass
            write_proxy_log(self.log_path, "-", "cache_email", "-", "/",
                            self.model, "-", 0, "", "result=" + result)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        return

    def do_GET(self):
        if urlsplit(self.path).path.rstrip("/") in ("/health", "/healthz"):
            raw = json.dumps({"ok": True, "status": "ok",
                              "route": "camc_proxy",
                              "mode": "native-endpoints-only"},
                             separators=(",", ":")).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self._forward()

    def do_POST(self):
        self._forward()

    def _forward(self):
        started = time.time()
        endpoint = native_endpoint_for_path(self.path)
        upstream_model = self.server.upstream_model
        reasoning_mapping = self.server.reasoning_mapping
        cache_monitor = self.server.cache_monitor
        available = self.server.available_endpoints
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            payload = None
        if self.server.model_routes:
            route = self.server.model_routes.get(payload.get("model")) if isinstance(payload, dict) else None
            if route is None:
                self.send_error(400, "Unknown or unavailable model")
                return
            upstream_model = route["model"]
            available = route.get("available_endpoints") or []
            reasoning_mapping = route.get("reasoning_mapping") or {}
            cache_monitor = self.server.model_monitors.get(upstream_model)

        if not endpoint or (available and endpoint not in available):
            raw = json.dumps({"error": {"type": "invalid_request_error",
                                        "message": "native endpoint unavailable; protocol conversion is disabled"}},
                             separators=(",", ":")).encode("utf-8")
            self.send_response(400 if endpoint else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        log_file = debug_log_file_for_owner(self.server.owner)
        with self.server.transaction_lock:
            self.server.transaction_count += 1
            transaction_id = str(self.server.transaction_count)
        write_proxy_log(log_file, transaction_id, "request",
                        self.command, self.path, upstream_model,
                        "-", 0, "")
        if isinstance(payload, dict):
            text_normalized = endpoint == "responses" and normalize_response_text_format(
                payload, self.server.tool, upstream_model)
            reasoning_normalized = normalize_reasoning_effort(
                payload, reasoning_mapping)
            if text_normalized:
                write_proxy_log(
                    log_file, transaction_id, "workaround", self.command,
                    self.path, upstream_model, "-", 0, "",
                    "tool=codex,fix=deepseek-v4-pro-text-format")
            model_changed = payload.get("model") != upstream_model
            payload["model"] = upstream_model
            if text_normalized or reasoning_normalized or model_changed:
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        target = urlsplit(self.server.upstream_url)
        conn_type = (http.client.HTTPSConnection if target.scheme == "https"
                     else http.client.HTTPConnection)
        phase = "upstream_connect"
        headers_sent = False
        forwarded = 0

        def connect():
            nonlocal phase
            phase = "upstream_connect"
            connection = conn_type(target.hostname, target.port,
                                   timeout=_UPSTREAM_CONNECT_TIMEOUT)
            try:
                connection.connect()
            except (OSError, http.client.HTTPException):
                connection.close()
                raise
            phase = "upstream_response"
            return connection

        def prepare_response(response):
            nonlocal phase
            phase = "upstream_body"
            # Keep an initial broken stream inside the bounded retry loop,
            # before committing downstream headers or any model output.
            response._camc_prefetched_body = read_upstream_response(response)

        headers = upstream_request_headers(self.headers, len(body))
        conn = None
        try:
            request_path = upstream_request_path(
                self.server.upstream_url, self.path)
            def on_retry(status, attempt, delay):
                write_proxy_log(
                    log_file, transaction_id, "retry", self.command,
                    self.path, upstream_model, status,
                    (time.time() - started) * 1000, "",
                    "attempt=%d,delay_ms=%d,phase=%s" %
                    (attempt, delay * 1000, phase))
            conn, response = request_upstream_with_retry(
                connect, self.command, request_path, body, headers,
                on_retry=on_retry, prepare_response=prepare_response)
            write_proxy_log(log_file, transaction_id, "response",
                            self.command, self.path,
                            upstream_model, response.status,
                            (time.time() - started) * 1000, "")
            try:
                phase = "downstream_headers"
                self.send_response(response.status)
                for key, value in response.getheaders():
                    if key.lower() in _HOP_HEADERS or key.lower() in ("server", "date"):
                        continue
                    self.send_header(key, value)
                # Preserve body framing so a truncated upstream response is
                # not mistaken for a successful close-delimited HTTP 200.
                body_allowed = response.status not in (204, 304)
                length = response.getheader("Content-Length")
                chunked = body_allowed and (response.chunked or length is None)
                if chunked:
                    self.send_header("Transfer-Encoding", "chunked")
                elif length is not None:
                    self.send_header("Content-Length", length)
                self.send_header("Connection", "close")
                self.end_headers()
                headers_sent = True
            except OSError:
                write_proxy_log(
                    log_file, transaction_id, "request_complete", self.command,
                    self.path, upstream_model, response.status,
                    (time.time() - started) * 1000, "ClientDisconnect",
                    usage_log_shape({}, complete=False))
                return
            captured = bytearray()
            complete = True
            phase = "upstream_body"
            while True:
                chunk = read_upstream_response(response, 65536)
                if not chunk:
                    break
                captured.extend(chunk)
                if len(captured) > _MAX_RESPONSE_CAPTURE:
                    del captured[:-_MAX_RESPONSE_CAPTURE]
                try:
                    wire = (("%x\r\n" % len(chunk)).encode("ascii") +
                            chunk + b"\r\n") if chunked else chunk
                    self.wfile.write(wire)
                    self.wfile.flush()
                    forwarded += len(chunk)
                except OSError:
                    complete = False
                    self.close_connection = True
                    break
            if complete and chunked:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            usage = extract_usage(bytes(captured))
            # Token counting is forwarded normally but has no inference cache
            # usage. Recording it would poison the window with unknown samples.
            inference = (self.command == "POST" and not urlsplit(
                self.path).path.rstrip("/").endswith("/count_tokens"))
            if (inference and response.status == 200 and complete
                    and cache_monitor):
                try:
                    cache_monitor.observe(usage)
                except Exception as exc:
                    write_proxy_log(log_file, transaction_id, "cache_stats_error",
                                    self.command, self.path, upstream_model,
                                    response.status, 0, exc.__class__.__name__)
            write_proxy_log(
                log_file, transaction_id, "request_complete", self.command,
                self.path, upstream_model, response.status,
                (time.time() - started) * 1000,
                "" if complete else "ClientDisconnect",
                usage_log_shape(usage, complete=complete))
        except Exception as exc:
            write_proxy_log(log_file, transaction_id, "error",
                            self.command, self.path,
                            upstream_model, "-",
                            (time.time() - started) * 1000,
                            exc.__class__.__name__,
                            "phase=%s,forwarded_bytes=%d" % (phase, forwarded))
            self.close_connection = True
            if not headers_sent:
                # Exhaustion is a real HTTP error, never a bare socket close.
                # Once output starts it cannot safely be replayed or replaced.
                timed_out = isinstance(exc, socket.timeout)
                raw = json.dumps({"type": "error", "error": {
                    "type": "timeout_error" if timed_out else "api_error",
                    "message": ("Upstream inference timed out" if timed_out else
                                "Upstream inference connection failed") +
                               " after bounded proxy retries"}},
                    separators=(",", ":")).encode("utf-8")
                try:
                    self.send_response(504 if timed_out else 502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass
        finally:
            if conn:
                conn.close()


def bind_server(port, upstream_url="", upstream_model="", alias="", owner="",
                reasoning_mapping=None, available_endpoints=None, tool="",
                api_name="", provider="", model_routes=None):
    server = ThreadingHTTPServer(("127.0.0.1", int(port)), _Handler)
    actual = int(server.server_address[1])
    if actual <= 0:
        server.server_close()
        raise RuntimeError("API proxy did not receive a port")
    server.upstream_url = str(upstream_url).rstrip("/")
    server.upstream_model = str(upstream_model)
    server.alias = str(alias)
    server.owner = str(owner or "")
    server.tool = str(tool or "")
    server.reasoning_mapping = dict(reasoning_mapping or {})
    server.available_endpoints = frozenset(
        ("completions", "messages", "responses")
        if available_endpoints is None else available_endpoints)
    server.model_routes = dict(model_routes or {})
    server.model_monitors = {}
    for route in server.model_routes.values():
        model = route["model"]
        if model not in server.model_monitors:
            server.model_monitors[model] = (CacheUsageMonitor(
                owner, tool, model, route["name"], provider) if owner else None)
    server.transaction_count = 0
    server.transaction_lock = threading.Lock()
    server.cache_monitor = (CacheUsageMonitor(owner, tool, upstream_model,
                                             api_name, provider)
                            if owner else None)
    return server


def run_api_proxy(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--upstream-url", required=True)
    parser.add_argument("--upstream-model", required=True)
    parser.add_argument("--alias", required=True)
    parser.add_argument("--owner", default="")
    parser.add_argument("--tool", default="")
    parser.add_argument("--api-name", default="")
    parser.add_argument("--provider", default="")
    parser.add_argument("--available-endpoints", default="")
    parser.add_argument("--reasoning-map", default="{}")
    parser.add_argument("--model-routes", default="{}")
    args = parser.parse_args(argv)
    # The proxy belongs to the agent record, not to the short-lived `run`
    # invocation that launched it. A terminal/session teardown must not take
    # the proxy down before `rm` can stop it by its recorded owner PID.
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        reasoning_mapping = json.loads(args.reasoning_map)
    except ValueError:
        reasoning_mapping = {}
    try:
        available_endpoints = (json.loads(args.available_endpoints)
                               if args.available_endpoints else None)
    except ValueError:
        available_endpoints = None
    server = bind_server(args.port, args.upstream_url, args.upstream_model,
                         args.alias, args.owner, reasoning_mapping,
                         available_endpoints, args.tool, args.api_name, args.provider,
                         json.loads(args.model_routes))
    print(server.server_address[1], flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


def run_target_api_tool(argv=None):
    """Load private API credentials and run the tool, optionally with a proxy."""
    parser = argparse.ArgumentParser()
    parser.add_argument("config")
    parser.add_argument("--started-path", default="")
    parser.add_argument("--started-status-path", default="")
    parser.add_argument("--transport", default="")
    # Launcher options precede --; every subsequent argument belongs to tool.
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments in (["--help"], ["-h"]):
        parser.print_help()
        return 0
    if "--" not in arguments:
        parser.error("tool command after -- is required")
    boundary = arguments.index("--")
    args = parser.parse_args(arguments[:boundary])
    tool_argv = arguments[boundary + 1:]
    if not tool_argv:
        parser.error("tool command is empty")
    server, worker, child = None, None, None
    cancelled = threading.Event()
    watcher = None
    handlers = {}
    receipt = {}
    runtime_file = ""

    def save_receipt():
        if not runtime_file:
            return
        tmp = runtime_file + ".tmp-%s" % os.getpid()
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(receipt, handle)
            os.replace(tmp, runtime_file)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    def watch_owner():
        while not cancelled.wait(.5):
            if os.path.exists(runtime_file + ".stop"):
                os.kill(os.getpid(), signal.SIGTERM)
                return

    try:
        fd = os.open(args.config, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd) as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                raise ValueError("API launch configuration must be private and owned")
            data = json.loads(handle.read(1024 * 1024))
        plan = data["api"]
        tool = plan["tool"]
        if tool not in ("claude", "codex", "pi"):
            raise ValueError("unsupported API tool")
        env = dict(os.environ)
        env.update(data.get("env") or {})
        use_proxy = plan.get("proxy_required") is not False
        from camc_pkg.api_routing import apply_base_url_suffix
        url = apply_base_url_suffix(plan["upstream_base_url"],
                                    plan.get("base_url_suffix") or "")
        if use_proxy:
            server = bind_server(
                0, plan["upstream_base_url"], plan["model"],
                plan.get("client_model") or plan["model"], data["owner"],
                plan.get("reasoning_mapping"), plan.get("available_endpoints"),
                tool, plan.get("name") or "", plan.get("provider") or "",
                plan.get("model_routes"))
            server.daemon_threads = True
            worker = threading.Thread(target=server.serve_forever,
                                      kwargs={"poll_interval": .1})
            worker.daemon = True
            worker.start()
            url = "http://127.0.0.1:%d%s" % (
                server.server_address[1], plan.get("base_url_suffix") or "")
        if tool == "claude":
            env.pop("ANTHROPIC_API_KEY", None)
            env["ANTHROPIC_BASE_URL"] = url
        elif tool == "pi":
            from camc_pkg.api_resolver import _write_pi_api_config
            _write_pi_api_config(env["PI_CODING_AGENT_DIR"], url, plan)
        else:
            override = "model_providers.%s.base_url=%s" % (
                data["codex_provider"], json.dumps(url))
            tool_argv[1:1] = ["-c", override]
        runtime_file = data["runtime_file"]
        receipt = {"owner": data["owner"], "api": plan.get("name"),
                   "model": plan["model"], "tool": tool,
                   "hostname": socket.gethostname(), "runner_pid": os.getpid(),
                   "mode": "proxy" if use_proxy else "direct", "state": "starting"}
        if use_proxy:
            receipt.update(proxy_pid=os.getpid(), proxy_port=server.server_address[1])
        save_receipt()
        for signum in (signal.SIGHUP, signal.SIGTERM):
            handlers[signum] = signal.signal(signum, terminate)
        # Ctrl-C belongs to the interactive tool. A caught handler resets to
        # SIG_DFL on child exec; SIG_IGN would incorrectly survive that exec.
        handlers[signal.SIGINT] = signal.signal(signal.SIGINT, lambda *_args: None)
        if os.path.exists(runtime_file + ".stop"):
            return 125
        watcher = threading.Thread(target=watch_owner)
        watcher.daemon = True
        watcher.start()
        # Mark only after proxy preparation succeeds. Once exec is attempted,
        # failure is final rather than risking duplicate tools on fallback.
        if args.started_status_path:
            with open(args.started_status_path, "w") as handle:
                handle.write(args.transport + "\n")
        if args.started_path:
            with open(args.started_path, "w"):
                pass
        print("[api] %s ready on %s" % ("proxy (loopback)" if use_proxy else "direct",
                                             socket.gethostname()), flush=True)
        child = subprocess.Popen(tool_argv, env=env, close_fds=True)
        os.unlink(args.config)
        receipt.update(state="running", tool_pid=child.pid)
        save_receipt()
        code = child.wait()
        receipt.update(state="stopped", exit_code=code)
        return code if code >= 0 else 128 - code
    except Exception as exc:
        print("[api] target startup failed: %s" % exc.__class__.__name__, file=sys.stderr)
        return 125
    finally:
        cancelled.set()
        if watcher is not None:
            watcher.join(timeout=1)
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            receipt.update(state="stopped", exit_code=child.returncode)
        elif child is None and receipt:
            receipt.update(state="failed", exit_code=125)
        if server is not None:
            if worker is not None:
                server.shutdown()
            server.server_close()
        try:
            save_receipt()
        except OSError:
            pass
        for signum, previous in handlers.items():
            signal.signal(signum, previous)
