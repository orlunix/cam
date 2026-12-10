"""Runtime compatibility contracts for the API proxy launcher."""

import builtins
import copy
import http.client
import io
import json
import os
import select
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from camc_pkg import api_proxy, cli
from pathlib import Path


def test_api_proxy_has_no_inline_stripped_package_import():
    source = Path("src/camc_pkg/api_proxy.py").read_text()

    assert "from camc_pkg import CAM_DIR" not in source


def test_proxy_does_not_duplicate_upstream_v1_prefix():
    assert api_proxy.upstream_request_path(
        "https://inference-api.example.com/v1", "/v1/responses") == "/v1/responses"


def test_proxy_recognizes_only_native_llm_endpoint_paths():
    assert api_proxy.native_endpoint_for_path("/v1/messages?beta=1") == "messages"
    assert api_proxy.native_endpoint_for_path("/responses") == "responses"
    assert api_proxy.native_endpoint_for_path("/v1/chat/completions") == "completions"
    assert api_proxy.native_endpoint_for_path("/v1/unknown") is None


def test_proxy_requests_uncompressed_upstream_for_usage_logging():
    headers = api_proxy.upstream_request_headers({
        "Authorization": "Bearer secret",
        "Accept-Encoding": "gzip, br",
        "Connection": "keep-alive",
    }, 123)

    assert headers["Accept-Encoding"] == "identity"
    assert headers["Content-Length"] == "123"
    assert "Connection" not in headers


def test_api_proxy_uses_python36_compatible_text_pipe(monkeypatch):
    captured = {}

    class FakeStdout(object):
        def readline(self):
            return "18432\n"

    class FakeProcess(object):
        pid = 99
        stdout = FakeStdout()

    def fake_popen(_command, **kwargs):
        captured.update(kwargs)
        captured["command"] = _command
        return FakeProcess()

    monkeypatch.setattr(cli.subprocess, "Popen", fake_popen)
    plan = {
        "upstream_base_url": "https://inference-api.example.com",
        "model": "models/test",
        "client_model": "models/test",
        "tool": "codex",
        "name": "test-profile",
        "provider": "test-provider",
        "env": {},
    }

    _proc, port = cli._start_api_proxy(plan, "deadbeef")

    assert port == 18432
    assert captured["universal_newlines"] is True
    assert "text" not in captured
    assert captured["stdin"] is cli.subprocess.DEVNULL
    assert captured["close_fds"] is True
    assert captured["start_new_session"] is True
    command = captured["command"]
    assert command[command.index("--tool") + 1] == "codex"
    assert command[command.index("--api-name") + 1] == "test-profile"
    assert command[command.index("--provider") + 1] == "test-provider"


def test_api_proxy_accepts_slow_but_ready_child(monkeypatch):
    class FakeStdout(object):
        def readline(self):
            return "18432\n"

        def close(self):
            pass

    class FakeProcess(object):
        pid = 99
        stdout = FakeStdout()

    def readiness_after_twelve_seconds(readers, _writers, _errors, timeout):
        return (readers, [], []) if timeout >= 12 else ([], [], [])

    monkeypatch.setattr(cli.subprocess, "Popen", lambda *_a, **_kw: FakeProcess())
    monkeypatch.setattr(cli.select, "select", readiness_after_twelve_seconds)
    plan = {"upstream_base_url": "https://example.invalid", "model": "model",
            "client_model": "model"}
    _proc, port = cli._start_api_proxy(plan, "deadbeef")
    assert port == 18432
    assert plan["proxy_pid"] == 99


def test_api_proxy_startup_timeout_terminates_silent_child(monkeypatch):
    calls = []

    class FakeStdout(object):
        def fileno(self):
            return 7

        def close(self):
            calls.append("stdout-close")

    class FakeProcess(object):
        pid = 99
        stdout = FakeStdout()

        def terminate(self):
            calls.append("terminate")

        def wait(self, timeout=None):
            calls.append(("wait", timeout))

        def kill(self):
            calls.append("kill")

    monkeypatch.setattr(cli.subprocess, "Popen", lambda *_a, **_kw: FakeProcess())
    monkeypatch.setattr(cli.select, "select", lambda *_a, **_kw: ([], [], []))

    with pytest.raises(RuntimeError, match="startup timed out"):
        cli._start_api_proxy({
            "upstream_base_url": "https://example.invalid",
            "model": "model",
            "client_model": "model",
        }, "deadbeef")

    assert "terminate" in calls
    assert "stdout-close" in calls


def test_api_proxy_process_ignores_launcher_hup(monkeypatch):
    calls = []

    class Server(object):
        server_address = ("127.0.0.1", 18432)

        def serve_forever(self):
            return None

        def server_close(self):
            calls.append(("closed",))

    def bind(*args):
        calls.append(("tool", args[-3]))
        return Server()

    monkeypatch.setattr(api_proxy, "bind_server", bind)
    monkeypatch.setattr(
        api_proxy.signal, "signal",
        lambda sig, handler: calls.append((sig, handler)),
    )

    api_proxy.run_api_proxy([
        "--upstream-url", "http://127.0.0.1:1",
        "--upstream-model", "stub", "--alias", "stub",
        "--tool", "claude",
    ])

    assert (api_proxy.signal.SIGHUP, api_proxy.signal.SIG_IGN) in calls
    assert ("closed",) in calls
    assert ("tool", "claude") in calls


def test_api_proxy_is_detached_hup_safe_and_owner_cleanable(
        tmp_path, monkeypatch):
    fake_proxy = tmp_path / "fake-camc"
    fake_proxy.write_text(
        "#!%s\nimport signal\nimport time\n"
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        "print(18432, flush=True)\ntime.sleep(30)\n"
        % sys.executable)
    fake_proxy.chmod(0o755)
    plan = {
        "upstream_base_url": "http://127.0.0.1:1",
        "model": "stub-model",
        "client_model": "stub-model",
    }
    monkeypatch.setattr(cli, "_CAMC_SCRIPT", str(fake_proxy))
    proc, port = cli._start_api_proxy(plan, "lifetime-owner")
    real_open = builtins.open

    def owner_cmdline(path, *args, **kwargs):
        if path == "/proc/%d/cmdline" % proc.pid:
            return io.BytesIO(
                b"python\0fake-camc\0_api_proxy\0--owner\0"
                b"lifetime-owner\0")
        return real_open(path, *args, **kwargs)

    # The test sandbox exposes host /proc while Popen returns namespace-local
    # PIDs. Supply only the exact cmdline read; signal delivery and process
    # lifecycle remain real.
    monkeypatch.setattr(builtins, "open", owner_cmdline)

    reaped = False
    try:
        assert port == 18432
        assert os.getsid(proc.pid) != os.getsid(0)
        os.kill(proc.pid, signal.SIGHUP)
        select.select([], [], [], 0.05)
        assert proc.poll() is None

        api_proxy.stop_agent_api_proxy({
            "id": "lifetime-owner",
            "api": {"proxy_pid": proc.pid},
        })
        waited_pid, _status = os.waitpid(proc.pid, 0)
        reaped = True
        assert waited_pid == proc.pid
    finally:
        if not reaped and proc.poll() is None:
            proc.terminate()
            os.waitpid(proc.pid, 0)


def test_debug_api_proxy_launch_uses_owner_without_log_file(monkeypatch, tmp_path):
    captured = {}

    class FakeStdout(object):
        def readline(self):
            return "18433\n"

    class FakeProcess(object):
        pid = 100
        stdout = FakeStdout()

    def fake_popen(command, **_kwargs):
        captured["command"] = command
        return FakeProcess()

    monkeypatch.setattr(cli.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(cli, "LOGS_DIR", str(tmp_path))
    plan = {
        "upstream_base_url": "https://inference-api.example.com/v1",
        "model": "models/test",
        "client_model": "models/test",
        "debug_api_proxy": True,
    }

    cli._start_api_proxy(plan, "deadbeef")

    assert "--owner" in captured["command"]
    assert "--log-file" not in captured["command"]


def test_debug_proxy_log_has_no_request_body_or_auth(tmp_path):
    path = tmp_path / "proxy.log"

    api_proxy.write_proxy_log(
        str(path), "tx-1", "response", "POST", "/v1/responses?secret=no",
        "models/test", 200, 17, "")

    text = path.read_text()
    assert "method=POST path=/v1/responses model=models/test status=200 duration_ms=17" in text
    assert "secret=no" not in text
    assert "Authorization" not in text


def test_debug_proxy_log_correlates_request_and_response(tmp_path):
    path = tmp_path / "proxy.log"

    api_proxy.write_proxy_log(
        str(path), "tx-1", "request", "POST", "/v1/responses?secret=no",
        "models/test", "-", 0, "")
    api_proxy.write_proxy_log(
        str(path), "tx-1", "response", "POST", "/v1/responses",
        "models/test", 200, 17, "")

    rows = path.read_text().splitlines()
    assert "tx=tx-1 event=request method=POST path=/v1/responses" in rows[0]
    assert "tx=tx-1 event=response method=POST path=/v1/responses" in rows[1]


def test_proxy_debug_switch_is_read_from_json_at_request_time(monkeypatch, tmp_path):
    model_file = tmp_path / "api-models.json"
    monkeypatch.setattr(api_proxy, "API_MODELS_FILE", str(model_file))
    model_file.write_text('{"debug_api_proxy": true}\n')

    assert api_proxy.debug_log_file_for_owner("deadbeef") == str(
        tmp_path / "logs" / "api-proxy-deadbeef.log")

    model_file.write_text('{"debug_api_proxy": false}\n')
    assert api_proxy.debug_log_file_for_owner("deadbeef") == ""


@pytest.mark.parametrize("model", [
    "provider/deepseek-ai/deepseek-v4-pro",
    "deepseek-v4-pro",
])
def test_codex_deepseek_v4_pro_text_format_without_overwrite(model):
    missing = {"text": {"verbosity": "low"}}
    explicit = {"text": {"verbosity": "low", "format": {
        "type": "json_schema", "name": "result", "schema": {},
    }}}
    absent = {"model": "models/test"}

    assert api_proxy.normalize_response_text_format(missing, "codex", model) is True
    assert missing["text"] == {
        "verbosity": "low", "format": {"type": "text"},
    }
    assert api_proxy.normalize_response_text_format(missing, "codex", model) is False
    assert api_proxy.normalize_response_text_format(explicit, "codex", model) is False
    assert explicit["text"]["format"]["type"] == "json_schema"
    assert api_proxy.normalize_response_text_format(absent, "codex", model) is False
    assert absent == {"model": "models/test"}


@pytest.mark.parametrize("tool,model", [
    ("claude", "provider/deepseek-ai/deepseek-v4-pro"),
    ("cursor", "provider/deepseek-ai/deepseek-v4-pro"),
    ("pi", "provider/deepseek-ai/deepseek-v4-pro"),
    ("", "provider/deepseek-ai/deepseek-v4-pro"),
    ("codex", "deepseek-v4.1-flash"),
    ("codex", "azure/openai/gpt-6.1-sol"),
    ("codex", "custom/deepseek-v4-pro"),
])
def test_text_format_workaround_is_not_global(tool, model):
    payload = {"text": {"verbosity": "low"}}
    original = copy.deepcopy(payload)

    assert api_proxy.normalize_response_text_format(payload, tool, model) is False
    assert payload == original


@pytest.mark.parametrize("payload", [
    None, {}, {"text": None}, {"text": "plain"}, {"text": {"format": None}},
])
def test_scoped_format_workaround_preserves_absent_or_explicit_format(payload):
    original = copy.deepcopy(payload)
    assert api_proxy.normalize_response_text_format(
        payload, "codex", "provider/deepseek-ai/deepseek-v4-pro") is False
    assert payload == original


@pytest.fixture
def proxy_roundtrip(monkeypatch, tmp_path):
    """Exercise actual HTTP forwarding, including bytes and debug metadata."""
    servers = []
    monkeypatch.setattr(api_proxy, "API_MODELS_FILE", str(tmp_path / "api-models.json"))
    (tmp_path / "api-models.json").write_text('{"debug_api_proxy":true}')

    def start(tool, model, response_body, content_type, mapping=None):
        requests = []

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                requests.append((self.path, raw))
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(response_body)))
                self.end_headers()
                self.wfile.write(response_body)

        upstream = HTTPServer(("127.0.0.1", 0), Upstream)
        proxy = api_proxy.bind_server(
            0, "http://127.0.0.1:%d/v1" % upstream.server_port, model,
            owner="scoped-fix", reasoning_mapping=mapping, tool=tool)
        completed = threading.Event()

        class Handler(api_proxy._Handler):
            def do_POST(self):
                try:
                    super().do_POST()
                finally:
                    completed.set()

        proxy.RequestHandlerClass = Handler
        for server in (upstream, proxy):
            worker = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.01})
            worker.daemon = True
            worker.start()
            servers.append((server, worker))

        def post(path, payload):
            completed.clear()
            raw = json.dumps(payload, indent=2).encode("utf-8")
            conn = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=5)
            try:
                conn.request("POST", path, raw, {"Content-Type": "application/json"})
                response = conn.getresponse()
                assert response.status == 200
                assert response.read() == response_body
            finally:
                conn.close()
            assert completed.wait(timeout=5)
            actual_path, actual_body = requests[-1]
            assert actual_path == path
            return raw, actual_body

        return post

    yield start
    for server, worker in reversed(servers):
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


@pytest.mark.parametrize("path", [
    "/v1/messages/count_tokens",
    "/v1/messages/count_tokens/",
    "/v1/messages/count_tokens?beta=true",
])
@pytest.mark.parametrize("reported_usage", [False, True])
def test_token_counting_preserves_forwarding_without_changing_cache_statistics(
        proxy_roundtrip, path, reported_usage):
    model = "gemini-4-argon"
    result = {"input_tokens": 50000}
    if reported_usage:
        # Even an upstream count response with usage is not an inference.
        result["usage"] = {"input_tokens": 10000,
                           "input_tokens_details": {"cached_tokens": 0}}
    response_body = json.dumps(result).encode("utf-8")
    post = proxy_roundtrip("claude", model, response_body, "application/json")
    monitor = api_proxy.CacheUsageMonitor("scoped-fix", "claude", model)
    monitor.observe({"input_tokens": 200, "cache_read_input_tokens": 9800,
                     "cache_creation_input_tokens": 0})
    before = Path(monitor.path).read_bytes()

    for _ in range(2):
        post(path, {"model": model, "messages": []})

    assert Path(monitor.path).read_bytes() == before


@pytest.mark.parametrize("tool,path,usage", [
    ("claude", "/v1/messages", {
        "input_tokens": 200, "cache_read_input_tokens": 9800,
        "cache_creation_input_tokens": 0,
    }),
    ("codex", "/v1/responses", {
        "input_tokens": 10000, "input_tokens_details": {"cached_tokens": 9800},
    }),
    ("codex", "/v1/chat/completions", {
        "prompt_tokens": 10000, "prompt_tokens_details": {"cached_tokens": 9800},
    }),
    ("claude", "/v1/messages", {"input_tokens": 10000}),
])
def test_inference_cache_usage_is_still_collected_including_unknown(
        proxy_roundtrip, tool, path, usage):
    model = "test-cache-model"
    post = proxy_roundtrip(tool, model,
                           json.dumps({"usage": usage}).encode("utf-8"),
                           "application/json")
    post(path, {"model": model, "messages": []})
    monitor = api_proxy.CacheUsageMonitor("scoped-fix", tool, model)
    snapshot = json.loads(Path(monitor.path).read_text())
    assert snapshot["observed_requests"] == 1
    if "cache_read_input_tokens" in usage or "input_tokens_details" in usage or "prompt_tokens_details" in usage:
        assert snapshot["hit_rate"] == .98
        assert snapshot["known_requests"] == 1
        assert snapshot["unknown_requests"] == 0
    else:
        assert snapshot["hit_rate"] is None
        assert snapshot["state"] == "unknown"
        assert snapshot["unknown_requests"] == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("tool,model,path,fix", [
    ("codex", "provider/deepseek-ai/deepseek-v4-pro", "/v1/responses", True),
    ("codex", "deepseek-v4-pro", "/v1/responses", True),
    ("claude", "provider/deepseek-ai/deepseek-v4-pro", "/v1/responses", False),
    ("claude", "provider/deepseek-ai/deepseek-v4-pro", "/v1/messages", False),
    ("codex", "provider/deepseek-ai/deepseek-v4-pro", "/v1/messages", False),
    ("codex", "deepseek-v4.1-flash", "/v1/responses", False),
    ("codex", "azure/openai/gpt-6.1-sol", "/v1/responses", False),
    ("", "provider/deepseek-ai/deepseek-v4-pro", "/v1/responses", False),
])
def test_http_preserves_history_and_native_continuation(
        proxy_roundtrip, tmp_path, tool, model, path, fix, stream):
    reasoning = {"type": "reasoning", "encrypted_content": "opaque"}
    call = {"type": "function_call", "call_id": "call-1",
            "name": "read_value", "arguments": "{}"}
    assistant = {"type": "message", "role": "assistant", "content": []}
    user = {"type": "message", "role": "user", "content": "original"}
    correction = {"type": "message", "role": "user", "content": "correction"}
    result = {"type": "function_call_output", "call_id": "call-1", "output": "value"}
    response = {"object": "response", "id": "resp-1",
                "output": [reasoning, call, assistant],
                "usage": {"input_tokens": 11, "output_tokens": 3}}
    raw_response = json.dumps(response).encode("utf-8")
    if stream:
        raw_response = (b"data: " + json.dumps({"type": "response.completed",
                        "response": response}).encode("utf-8") + b"\n\ndata: [DONE]\n\n")
    post = proxy_roundtrip(tool, model, raw_response,
                          "text/event-stream" if stream else "application/json")

    for fields in (
        {"input": "hello"},
        {"input": [user, reasoning, call, assistant, correction, result]},
        {"previous_response_id": "resp-1", "input": [result]},
    ):
        payload = dict(fields, model=model, text={"verbosity": "low"}, stream=stream)
        expected = copy.deepcopy(payload)
        before, actual = post(path, payload)
        if fix:
            expected["text"]["format"] = {"type": "text"}
        else:
            assert actual == before  # Other combinations keep even original bytes.
        assert json.loads(actual) == expected

    log = (tmp_path / "logs" / "api-proxy-scoped-fix.log").read_text()
    assert ("tool=codex,fix=deepseek-v4-pro-text-format" in log) is fix
    assert "model=" + model in log
    assert "opaque" not in log
    assert "correction" not in log


@pytest.mark.parametrize("model,client_model,fix", [
    ("provider/deepseek-ai/deepseek-v4-pro", "client-alias", True),
    ("azure/openai/gpt-6.1-sol", "provider/deepseek-ai/deepseek-v4-pro", False),
])
def test_http_scopes_fix_to_bound_model_and_keeps_effort_routing(
        proxy_roundtrip, model, client_model, fix):
    post = proxy_roundtrip("codex", model, b'{"output":[]}', "application/json",
                          mapping={"low": "high"})
    payload = {"model": client_model, "input": "hi", "text": {},
               "reasoning": {"effort": "low", "summary": "auto"}}
    _raw, actual = post("/v1/responses", payload)
    expected = copy.deepcopy(payload)
    expected["model"] = model
    expected["reasoning"]["effort"] = "high"
    if fix:
        expected["text"]["format"] = {"type": "text"}
    assert json.loads(actual) == expected


def test_codex_reasoning_effort_uses_json_mapping():
    payload = {"reasoning": {"effort": "low", "summary": "auto"}}
    mapping = {"low": "high", "high": "high", "max": "max"}

    assert api_proxy.normalize_reasoning_effort(payload, mapping) is True
    assert payload["reasoning"] == {"effort": "high", "summary": "auto"}
    assert api_proxy.normalize_reasoning_effort(payload, mapping) is False
    assert api_proxy.normalize_reasoning_effort(
        {"reasoning": {"effort": "low"}}, {}) is False


def test_claude_messages_output_config_effort_uses_json_mapping():
    payload = {"output_config": {"effort": "medium"}}
    mapping = {"low": "low", "medium": "high", "high": "high"}

    assert api_proxy.normalize_reasoning_effort(payload, mapping) is True
    assert payload["output_config"] == {"effort": "high"}
    assert api_proxy.normalize_reasoning_effort(payload, mapping) is False


def test_usage_and_cache_tokens_are_observed_without_response_rewrite():
    raw = (b'data: {"type":"response.output_text.delta","delta":"hello"}\n\n'
           b'data: {"response":{"usage":{"input_tokens":11,'
           b'"output_tokens":3,"input_tokens_details":{"cached_tokens":7}}}}\n\n')

    usage = api_proxy.extract_usage(raw)

    assert usage["input_tokens"] == 11
    assert usage["output_tokens"] == 3
    assert usage["input_tokens_details"]["cached_tokens"] == 7
    shape = api_proxy.usage_log_shape(usage, complete=True)
    assert "input_tokens=11" in shape
    assert "output_tokens=3" in shape
    assert "cached_tokens=7" in shape
    assert "hello" not in shape


@pytest.mark.parametrize("path", ["/v1/responses", "/v1/chat/completions", "/v1/messages"])
def test_upstream_429_is_retried_without_exposing_intermediate_response(path):
    class Response(object):
        def __init__(self, status, body=b"", retry_after=None):
            self.status = status
            self.body = body
            self.retry_after = retry_after
            self.reads = 0

        def read(self, _size=None):
            self.reads += 1
            body, self.body = self.body, b""
            return body

        def getheader(self, name):
            return self.retry_after if name.lower() == "retry-after" else None

    class Connection(object):
        def __init__(self, response):
            self.response = response
            self.closed = False

        def request(self, *_args):
            pass

        def getresponse(self):
            return self.response

        def close(self):
            self.closed = True

    responses = [Response(429, b"busy", "2"), Response(429, b"busy"),
                 Response(200, b"ok")]
    connections = []
    sleeps = []

    def connect():
        conn = Connection(responses[len(connections)])
        connections.append(conn)
        return conn

    clock = [0.0]

    def sleep(delay):
        sleeps.append(delay)
        clock[0] += delay

    conn, response = api_proxy.request_upstream_with_retry(
        connect, "POST", path, b"{}", {}, sleep=sleep,
        monotonic=lambda: clock[0], jitter=lambda delay: delay)

    assert response.status == 200
    assert sleeps == [2.0, 2.0]
    assert all(item.reads == 1 for item in responses[:2])
    assert all(conn.closed for conn in connections[:2])
    assert conn is connections[2]


def test_upstream_generic_internal_400_is_retried_but_bounded():
    class Response(object):
        def __init__(self, status, body=b""):
            self.status = status
            self.body = body

        def read(self, _size=None):
            body, self.body = self.body, b""
            return body

        def getheader(self, _name):
            return None

    class Connection(object):
        def __init__(self, response):
            self.response = response
            self.closed = False

        def request(self, *_args):
            pass

        def getresponse(self):
            return self.response

        def close(self):
            self.closed = True

    body = (b'{"error":{"code":"invalid_argument",'
            b'"message":"an internal error occurred"}}')
    responses = [Response(400, body), Response(400, body), Response(200)]
    connections = []

    def connect():
        conn = Connection(responses[len(connections)])
        connections.append(conn)
        return conn

    clock = [0.0]
    sleeps = []
    conn, response = api_proxy.request_upstream_with_retry(
        connect, "POST", "/v1/responses", b"{}", {},
        sleep=lambda delay: (sleeps.append(delay),
                             clock.__setitem__(0, clock[0] + delay)),
        monotonic=lambda: clock[0], jitter=lambda delay: delay)

    assert response.status == 200
    assert len(connections) == 3
    assert sleeps == [1.0, 2.0]
    assert all(item.closed for item in connections[:2])
    conn.close()


def test_upstream_schema_400_is_not_retried():
    class Response(object):
        def __init__(self, status, body):
            self.status = status
            self.body = body

        def read(self, _size=None):
            body, self.body = self.body, b""
            return body

        def getheader(self, _name):
            return None

    class Connection(object):
        def __init__(self, response):
            self.response = response
            self.closed = False

        def request(self, *_args):
            pass

        def getresponse(self):
            return self.response

        def close(self):
            self.closed = True

    response = Response(
        400, b'{"error":{"code":"invalid_argument",'
        b'"message":"missing field `format`"}}')
    connections = []

    def connect():
        conn = Connection(response)
        connections.append(conn)
        return conn

    conn, result = api_proxy.request_upstream_with_retry(
        connect, "POST", "/v1/responses", b"{}", {},
        sleep=lambda _delay: None)

    assert result.status == 400
    assert len(connections) == 1
    assert api_proxy.read_upstream_response(result) == (
        b'{"error":{"code":"invalid_argument",'
        b'"message":"missing field `format`"}}')
    conn.close()


def test_upstream_retry_policy_is_data_driven_and_nonretryable_errors_pass_through():
    class Response(object):
        def __init__(self, status):
            self.status = status

        def read(self, _size=None):
            return b""

        def getheader(self, _name):
            return None

    class Connection(object):
        def __init__(self, status):
            self.response = Response(status)
            self.closed = False

        def request(self, *_args):
            pass

        def getresponse(self):
            return self.response

        def close(self):
            self.closed = True

    statuses = [503, 200]
    calls = []

    def connect():
        conn = Connection(statuses[len(calls)])
        calls.append(conn)
        return conn

    clock = [0.0]
    conn, response = api_proxy.request_upstream_with_retry(
        connect, "POST", "/", b"", {},
        policies={503: {"max_elapsed": 10, "initial_delay": 1,
                        "max_delay": 1}},
        sleep=lambda delay: clock.__setitem__(0, clock[0] + delay),
        monotonic=lambda: clock[0], jitter=lambda delay: delay)
    assert response.status == 200
    assert len(calls) == 2
    conn.close()

    calls[:] = []
    statuses[:] = [418]
    conn, response = api_proxy.request_upstream_with_retry(
        connect, "POST", "/", b"", {}, sleep=lambda _delay: None)
    assert response.status == 418
    assert len(calls) == 1
    conn.close()


def test_default_retry_policy_covers_transient_gateway_statuses():
    assert {408, 409, 429, 500, 502, 503, 504}.issubset(
        api_proxy.RETRY_STATUS_POLICIES)


def test_chat_usage_is_normalized_for_cost_and_cache_logging():
    shape = api_proxy.usage_log_shape({
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "total_tokens": 120,
        "prompt_tokens_details": {"cached_tokens": 75},
    })

    assert "input_tokens=100" in shape
    assert "output_tokens=20" in shape
    assert "total_tokens=120" in shape
    assert "cached_tokens=75" in shape


def test_connection_failures_retry_before_any_response_bytes():
    calls = []

    class Response(object):
        status = 200

        def getheader(self, _name):
            return None

    class Connection(object):
        def request(self, *_args):
            return None

        def getresponse(self):
            return Response()

        def close(self):
            return None

    def connect():
        calls.append(1)
        if len(calls) < 3:
            raise OSError("temporary connect failure")
        return Connection()

    conn, response = api_proxy.request_upstream_with_retry(
        connect, "POST", "/responses", b"{}", {}, sleep=lambda _delay: None)

    assert len(calls) == 3
    assert response.status == 200
    conn.close()


def test_codex_api_launch_overrides_project_local_model(monkeypatch, tmp_path):
    config = type("Config", (), {
        "command": ["codex"],
    })()
    monkeypatch.setattr(cli, "_load_config", lambda _tool: config)

    command = cli._build_command(config, "", str(tmp_path))
    api_plan = {"model": "models/moonshotai/dep-kimi-k3"}
    command += cli._codex_api_model_override(api_plan)

    assert command[-2:] == [
        "-c",
        'model="models/moonshotai/dep-kimi-k3"',
    ]
