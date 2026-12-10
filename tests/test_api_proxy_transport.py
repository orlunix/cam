"""Real loopback checks for transparent retries and incremental forwarding."""

import http.client
import importlib.machinery
import importlib.util
import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler

import pytest

from camc_pkg import api_proxy


# Run the same socket-level regressions against the exact single-file release,
# whose lazy proxy can otherwise lag behind the source/Server SDK.
if os.environ.get("CAMC_TEST_PROXY_ARTIFACT"):
    _loader = importlib.machinery.SourceFileLoader(
        "camc_proxy_release", os.environ["CAMC_TEST_PROXY_ARTIFACT"])
    _spec = importlib.util.spec_from_loader(_loader.name, _loader)
    api_proxy = importlib.util.module_from_spec(_spec)
    _loader.exec_module(api_proxy)
    api_proxy._camc_load_api_proxy()


@pytest.fixture
def transport(tmp_path, monkeypatch):
    settings = tmp_path / "api-models.json"
    settings.write_text('{"debug_api_proxy":true}')
    monkeypatch.setattr(api_proxy, "API_MODELS_FILE", str(settings))
    servers = []
    release = threading.Event()

    def start(handler, model_routes=None):
        seen = []

        class Upstream(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                seen.append((self.path, body, self.headers.get("Authorization")))
                handler(self, len(seen), release)

        upstream = api_proxy.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        upstream.daemon_threads = True
        proxy = api_proxy.bind_server(
            0, "http://127.0.0.1:%d/v1" % upstream.server_port,
            "test-model", owner="transport", tool="pi", model_routes=model_routes)
        proxy.daemon_threads = True
        for server in (upstream, proxy):
            worker = threading.Thread(target=server.serve_forever,
                                      kwargs={"poll_interval": .01})
            worker.daemon = True
            worker.start()
            servers.append((server, worker))
        client = http.client.HTTPConnection("127.0.0.1", proxy.server_port,
                                            timeout=2)
        return client, seen, release

    yield start
    release.set()
    for server, worker in reversed(servers):
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)


def send_json(handler, body=b'{"output":[]}'):
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)
    handler.wfile.flush()


def start_stream(handler):
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Transfer-Encoding", "chunked")
    handler.end_headers()


def send_chunk(handler, chunk):
    handler.wfile.write(("%x\r\n" % len(chunk)).encode() + chunk + b"\r\n")
    handler.wfile.flush()


def post(client, path="/v1/responses"):
    body = (b'{"model":"test-model","input":"private-test-history",'
            b'"prompt_cache_key":"stable-test-key","stream":true}')
    client.request("POST", path, body, {
        "Content-Type": "application/json", "Authorization": "Bearer test-only"})
    return body


@pytest.mark.parametrize("retry", [False, True])
def test_affinity_headers_and_cache_key_survive_proxy_and_retry(transport, retry):
    expected = {
        "x-session-affinity": "agent-affinity-key",
        "session-id": "native-session-id",
        "x-client-request-id": "native-request-id",
    }
    received = []

    def handler(server, attempt, _release):
        received.append({key: server.headers.get(key) for key in expected})
        if retry and attempt == 1:
            server.send_response(429)
            server.send_header("Retry-After", "0")
            server.send_header("Content-Length", "0")
            server.end_headers()
        else:
            send_json(server)

    client, seen, _release = transport(handler)
    body = json.dumps({"model": "test-model", "input": "offline fixture",
                       "prompt_cache_key": "native-session-id"}).encode("utf-8")
    try:
        client.request("POST", "/v1/responses", body, dict(
            expected, **{"Content-Type": "application/json"}))
        response = client.getresponse()
        assert response.status == 200
        assert response.read() == b'{"output":[]}'
        attempts = 2 if retry else 1
        assert received == [expected] * attempts
        assert len(seen) == attempts
        assert all(item[0] == "/v1/responses" and item[1] == body for item in seen)
    finally:
        client.close()


@pytest.mark.parametrize("path", [
    "/v1/responses", "/v1/messages", "/v1/chat/completions",
])
def test_first_sse_fragment_is_forwarded_before_upstream_finishes(transport, path):
    first = b'data: {"delta":"first"}\n\n'
    last = b'data: [DONE]\n\n'

    def handler(server, _attempt, release):
        start_stream(server)
        send_chunk(server, first)
        assert release.wait(timeout=3)
        send_chunk(server, last)
        server.wfile.write(b"0\r\n\r\n")

    client, seen, release = transport(handler)
    try:
        body = post(client, path)
        response = client.getresponse()
        assert response.status == 200
        # The upstream cannot finish until we receive this <64 KiB fragment.
        assert response.read1(65536) == first
        release.set()
        assert response.read() == last
        assert seen == [(path, body, "Bearer test-only")]
    finally:
        release.set()
        client.close()


@pytest.mark.parametrize("phase", ["headers", "first_body", "fixed_body"])
def test_initial_disconnect_is_hidden_before_any_client_output(transport, phase):
    expected = b'data: {"delta":"success"}\n\ndata: [DONE]\n\n'

    def handler(server, attempt, _release):
        if attempt == 1:
            if phase == "first_body":
                start_stream(server)
            elif phase == "fixed_body":
                server.send_response(200)
                server.send_header("Content-Length", "50")
                server.end_headers()
            server.connection.shutdown(socket.SHUT_RDWR)
            server.close_connection = True
            return
        server.send_response(200)
        server.send_header("Content-Type", "text/event-stream")
        server.send_header("Content-Length", str(len(expected)))
        server.end_headers()
        server.wfile.write(expected)

    client, seen, _release = transport(handler)
    try:
        body = post(client)
        response = client.getresponse()
        assert response.status == 200
        assert response.read() == expected
        assert seen == [("/v1/responses", body, "Bearer test-only")] * 2
    finally:
        client.close()


def test_slow_first_response_uses_read_budget_not_connect_timeout(
        transport, monkeypatch):
    monkeypatch.setattr(api_proxy, "_UPSTREAM_CONNECT_TIMEOUT", .03)
    monkeypatch.setattr(api_proxy, "_UPSTREAM_READ_TIMEOUT", 1.5)

    def handler(server, _attempt, _release):
        time.sleep(.15)
        send_json(server)

    client, seen, _release = transport(handler)
    try:
        post(client)
        response = client.getresponse()
        assert response.status == 200
        assert response.read() == b'{"output":[]}'
        assert len(seen) == 1
    finally:
        client.close()


def test_slow_stream_gap_uses_read_budget_and_keeps_bytes(transport, monkeypatch):
    monkeypatch.setattr(api_proxy, "_UPSTREAM_CONNECT_TIMEOUT", .03)
    monkeypatch.setattr(api_proxy, "_UPSTREAM_READ_TIMEOUT", 1.5)
    first, last = b'data: first\n\n', b'data: [DONE]\n\n'

    def handler(server, _attempt, _release):
        start_stream(server)
        send_chunk(server, first)
        time.sleep(.15)
        send_chunk(server, last)
        server.wfile.write(b"0\r\n\r\n")

    client, seen, _release = transport(handler)
    try:
        post(client)
        response = client.getresponse()
        assert response.read1(65536) == first
        assert response.read() == last
        assert len(seen) == 1
    finally:
        client.close()


@pytest.mark.parametrize("chunked", [False, True])
def test_broken_stream_after_output_is_not_replayed_or_reported_complete(
        transport, tmp_path, chunked):
    first = b'data: {"delta":"partial"}\n\n'

    def handler(server, _attempt, _release):
        if chunked:
            start_stream(server)
            send_chunk(server, first)
        else:
            server.send_response(200)
            server.send_header("Content-Length", str(len(first) + 100))
            server.end_headers()
            server.wfile.write(first)
            server.wfile.flush()
        server.connection.shutdown(socket.SHUT_RDWR)
        server.close_connection = True

    client, seen, _release = transport(handler)
    try:
        post(client)
        response = client.getresponse()
        assert response.status == 200
        assert response.read1(65536) == first
        with pytest.raises(http.client.IncompleteRead):
            response.read()
        assert len(seen) == 1
        log = (tmp_path / "logs" / "api-proxy-transport.log").read_text()
        assert "phase=upstream_body" in log
        assert "event=request_complete" not in log
        assert "private-test-history" not in log
        assert "Bearer test-only" not in log
        assert not list((tmp_path / "logs").glob("api-cache-*.json"))
    finally:
        client.close()


def test_persistent_disconnect_returns_http_error_after_bounded_retries(transport):
    def handler(server, _attempt, _release):
        server.connection.shutdown(socket.SHUT_RDWR)
        server.close_connection = True

    client, seen, _release = transport(handler)
    try:
        post(client)
        response = client.getresponse()
        assert response.status == 502
        error = json.loads(response.read())
        assert error["error"]["type"] == "api_error"
        assert len(seen) == 3
    finally:
        client.close()


def test_response_timeout_is_bounded_and_returns_http_error(transport, monkeypatch):
    monkeypatch.setattr(api_proxy, "_UPSTREAM_READ_TIMEOUT", .1)

    def handler(server, _attempt, release):
        release.wait(timeout=3)

    client, seen, release = transport(handler)
    try:
        post(client)
        response = client.getresponse()
        assert response.status == 504
        error = json.loads(response.read())
        assert error["error"]["type"] == "timeout_error"
        assert len(seen) == 1
    finally:
        release.set()
        client.close()


def test_model_switch_routes_actual_payload_and_rejects_unknown(transport):
    routes = {'sonnet-argon': {'name': 'argon', 'model': 'upstream-argon',
                             'available_endpoints': ['messages']},
              'haiku-dsv41f': {'name': 'deepseek', 'model': 'upstream-deepseek',
                              'available_endpoints': ['messages']}}
    def reply(handler, count, release):
        assert handler.headers.get("X-Session-Affinity") == "stable"
        send_json(handler)
    client, seen, _ = transport(reply, model_routes=routes)
    for alias, expected in [('sonnet-argon', 'upstream-argon'),
                            ('haiku-dsv41f', 'upstream-deepseek'),
                            ('sonnet-argon', 'upstream-argon')]:
        client.request('POST', '/v1/messages', json.dumps({'model': alias}),
                       {'Content-Type': 'application/json', 'X-Session-Affinity': 'stable'})
        response = client.getresponse()
        assert response.status == 200
        response.read()
        assert json.loads(seen[-1][1])['model'] == expected
    client.request('POST', '/v1/messages', json.dumps({'model': 'unknown'}))
    response = client.getresponse()
    assert response.status == 400
    response.read()
    assert len(seen) == 3
    client.close()
