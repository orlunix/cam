"""Disposable HTTP/HTTPS fixtures for actual native CLI tests; never production.

Python is the test driver/reference, not a dependency of the Rust executable.
Only synthetic credentials, private HOME directories and loopback sockets exist.
"""
import gzip
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import selectors
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading

BINARY, MODE, SOURCE = "", "", ""
DUMMY = "DUMMY_CAM_API_TOKEN"
MODEL = "glm-5.2"


def environment(home, **extra):
    return dict(PATH=os.environ.get("PATH", "/usr/bin:/bin"), HOME=str(home),
                LANG="C.UTF-8", TERM="xterm-256color", **extra)


def command(home, args, reference=False, **extra):
    env = environment(home, **extra)
    if reference:
        env["PYTHONPATH"] = SOURCE
    cmd = [sys.executable, "-B", "-m", "camc_pkg"] if reference else [BINARY]
    return subprocess.run(cmd + args, env=env, capture_output=True, timeout=30)


class Upstream:
    def __init__(self, cert=None):
        self.requests = []
        self.counts = {}
        self.release = threading.Event()
        self.catalog_seen = threading.Event()
        self.block_catalog = False
        self.catalog_status = 200
        self.cost_status = 200
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def handle(self):
                try:
                    super().handle()
                except (BrokenPipeError, ConnectionResetError):
                    # Dropping an HTTP client/pool at fixture teardown is a
                    # normal peer close, including during the next-header read.
                    pass

            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.handle_request()

            def do_POST(self):
                self.handle_request()

            def send(self, status, body, content_type="application/json", **headers):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                for key, value in headers.items():
                    self.send_header(key.replace("_", "-"), value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def handle_request(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                try:
                    payload = json.loads(raw) if raw else {}
                except ValueError:
                    payload = None
                fixture.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, payload, raw))
                path = self.path.split("?")[0]
                if path == "/v1/models":
                    assert self.headers.get("Authorization") == "Bearer " + DUMMY
                    fixture.catalog_seen.set()
                    if fixture.block_catalog:
                        assert fixture.release.wait(10), "catalog fixture not released"
                    self.send(fixture.catalog_status, json.dumps({"data": [{"id": MODEL}, {"id": MODEL}, {"id": "not-curated"}]}).encode())
                    return
                if path == "/public/litellm_model_cost_map":
                    assert not self.headers.get("Authorization"), "public cost map received a token"
                    self.send(fixture.cost_status, json.dumps({MODEL: {"max_input_tokens": 123456, "supports_function_calling": True, "mode": "chat"}}).encode())
                    return
                mode = (payload or {}).get("fixture_mode", "normal")
                fixture.counts[mode] = fixture.counts.get(mode, 0) + 1
                if mode in ("retry429", "retry400") and fixture.counts[mode] == 1:
                    status = 429 if mode == "retry429" else 400
                    self.send(status, b'{"error":"INVALID_ARGUMENT: Internal error occurred"}', Retry_After="0")
                elif mode == "schema400":
                    self.send(400, b"schema invalid:" + b"Z" * 70000)
                elif mode == "redirect":
                    self.send(307, b"redirect body", Location="/v1/should-not-follow")
                elif mode == "compressed":
                    self.send(200, gzip.compress(b'{"opaque":"unchanged"}', mtime=0), Content_Encoding="gzip")
                elif mode in ("stream", "large_stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if mode == "large_stream":
                        self.wfile.write(b": " + b"A" * (4 * 1024 * 1024 + 65536) + b"\n\n")
                    self.wfile.write(b'data: {"type":"response.output_item.done","response_id":"r1","item":{"type":"function_call","call_id":"c1","name":"read","arguments":"{}"}}\n\n')
                    self.wfile.flush()
                    if mode == "stream":
                        assert fixture.release.wait(5), "SSE was buffered until completion"
                    self.wfile.write(b'data: {"type":"response.completed","response":{"id":"r1","output":[{"type":"function_call","call_id":"c1","name":"read","arguments":"{}"}],"usage":{"input_tokens":3,"output_tokens":2}}}\n\ndata: [DONE]\n\n')
                    self.wfile.flush()
                    self.close_connection = True
                else:
                    self.send(200, b'{"object":"response","id":"r2","output":[{"type":"message","id":"m2"}],"usage":{"input_tokens":3,"output_tokens":2}}', X_Test="preserved")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        if cert:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(*map(str, cert))
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        assert not self.thread.is_alive()


class Proxy:
    def __init__(self, home, upstream, endpoints=None, **extra):
        self.proc = subprocess.Popen([BINARY, "_api_proxy", "--upstream-url", upstream,
                                     "--upstream-model", MODEL, "--alias", "glm-5.2",
                                     "--owner", "fixture-owner", "--available-endpoints", json.dumps(["messages", "responses"] if endpoints is None else endpoints),
                                     "--reasoning-map", '{"xhigh":"max"}'],
                                    env=environment(home, **extra), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.proc.stdout, selectors.EVENT_READ)
                assert selector.select(8), "proxy did not publish its port"
            line = self.proc.stdout.readline()
            assert line.strip().isdigit(), (line, self.proc.stderr.read() if self.proc.poll() is not None else b"")
            self.port = int(line)
            assert self.port > 0
        except BaseException:
            self.close()
            raise

    def request(self, path, payload=None, method=None, stream=False, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=8)
        body = json.dumps(payload).encode() if payload is not None else None
        conn.request(method or ("POST" if body else "GET"), path, body,
                     headers or {"Content-Type": "application/json", "Authorization": "Bearer " + DUMMY})
        response = conn.getresponse()
        if stream:
            return conn, response
        try:
            return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
        finally:
            conn.close()

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(4)
                raise AssertionError("proxy did not stop on SIGTERM")
        self.proc.stdout.close()
        self.proc.stderr.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def test_proxy(home):
    (home / ".cam").mkdir()
    config = home / ".cam/api-models.json"
    config.write_text('{"debug_api_proxy":true}')
    with Upstream() as upstream, Proxy(home, "http://127.0.0.1:%d/v1" % upstream.port) as proxy:
        os.kill(proxy.proc.pid, signal.SIGHUP)
        status, _, body = proxy.request("/healthz")
        assert status == 200 and json.loads(body)["mode"] == "native-endpoints-only"
        count = len(upstream.requests)
        assert proxy.request("/v1/chat/completions", {})[0] == 400
        assert proxy.request("/unknown", {})[0] == 404
        assert len(upstream.requests) == count
        payload = {"model": "alias", "output_config": {"effort": "xhigh"}, "literal": "DUMMY_BODY_SECRET"}
        assert proxy.request("/v1/messages?key=QUERY_SECRET", payload)[0] == 200
        path, headers, actual, raw = upstream.requests[-1]
        assert path == "/v1/messages?key=QUERY_SECRET" and actual["model"] == MODEL
        assert actual["output_config"]["effort"] == "max"
        assert headers["accept-encoding"] == "identity" and headers["authorization"] == "Bearer " + DUMMY
        assert int(headers["content-length"]) == len(raw)
        opaque = b"\xffliteral-not-json"
        conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=5)
        conn.request("POST", "/messages", opaque, {"Content-Type": "application/octet-stream"})
        response = conn.getresponse()
        assert response.status == 200
        response.read()
        conn.close()
        assert upstream.requests[-1][3] == opaque
        conn, response = proxy.request("/responses", {"fixture_mode": "stream", "model": "alias"}, stream=True)
        try:
            assert response.status == 200
            assert response.readline().startswith(b"data: ")
            # The final event is still blocked upstream; the first event must
            # already be readable, and another client must remain serviceable.
            assert not upstream.release.is_set()
            assert proxy.request("/health")[0] == 200
            upstream.release.set()
            assert b"[DONE]" in response.read()
        finally:
            upstream.release.set()
            conn.close()
        followup = {"previous_response_id": "r1", "input": [{"type": "function_call_output", "call_id": "c1", "output": "literal"}], "text": {}, "reasoning": {"effort": "xhigh"}, "extension": {"$serde_json::private::Number": "literal"}}
        assert proxy.request("/v1/responses", followup)[0] == 200
        actual = upstream.requests[-1][2]
        assert "previous_response_id" not in actual
        assert [item["type"] for item in actual["input"]] == ["function_call", "function_call_output"]
        assert actual["text"]["format"] == {"type": "text"} and actual["reasoning"]["effort"] == "max"
        assert actual["extension"] == followup["extension"]
        for mode in ("retry429", "retry400"):
            assert proxy.request("/messages", {"fixture_mode": mode})[0] == 200
            assert upstream.counts[mode] == 2
        status, _, body = proxy.request("/messages", {"fixture_mode": "schema400"})
        assert status == 400 and body == b"schema invalid:" + b"Z" * 70000
        assert upstream.counts["schema400"] == 1
        status, _, body = proxy.request("/messages", {"fixture_mode": "redirect"})
        assert status == 307 and body == b"redirect body" and upstream.counts["redirect"] == 1
        status, headers, body = proxy.request("/messages", {"fixture_mode": "compressed"})
        assert status == 200 and headers["content-encoding"] == "gzip"
        assert body == gzip.compress(b'{"opaque":"unchanged"}', mtime=0)
        status, _, body = proxy.request("/responses", {"fixture_mode": "large_stream"})
        assert status == 200 and len(body) > 4 * 1024 * 1024 and body.endswith(b"data: [DONE]\n\n")
        assert proxy.request("/responses", followup)[0] == 200
        assert "previous_response_id" not in upstream.requests[-1][2]
        log_file = home / ".cam/logs/api-proxy-fixture-owner.log"
        log = log_file.read_text()
        assert "input_tokens=3" in log and "event=retry" in log
        for secret in (DUMMY, "QUERY_SECRET", "DUMMY_BODY_SECRET"):
            assert secret not in log
        config.write_text('{"debug_api_proxy":false}')
        size = log_file.stat().st_size
        assert proxy.request("/messages", {"fixture_mode": "normal"})[0] == 200
        assert log_file.stat().st_size == size
        proxy.close()
        try:
            socket.create_connection(("127.0.0.1", proxy.port), timeout=1).close()
        except OSError:
            pass
        else:
            raise AssertionError("proxy listener survived process teardown")
    with Upstream() as upstream, Proxy(home, "http://127.0.0.1:%d/v1" % upstream.port, endpoints=["completions"]) as proxy:
        assert proxy.request("/v1/chat/completions", {"model": "alias", "messages": []})[0] == 200
        assert upstream.requests[-1][0] == "/v1/chat/completions"
        assert upstream.requests[-1][2]["model"] == MODEL
        assert proxy.request("/v1/messages", {})[0] == 400


def clean_times(value):
    if isinstance(value, dict):
        return {k: clean_times(v) for k, v in value.items() if k != "synced_at"}
    return [clean_times(v) for v in value] if isinstance(value, list) else value


def test_catalog(root):
    sys.path.insert(0, SOURCE)
    from camc_pkg.api_store import _default_seed
    with Upstream() as upstream:
        for scenario in ("normal", "missing", "denied", "metadata-fallback", "skip"):
            upstream.catalog_status = 401 if scenario == "denied" else 200
            upstream.cost_status = 503 if scenario == "metadata-fallback" else 200
            data = _default_seed()
            data["providers"]["inference-hub"].update(base_url="http://127.0.0.1:%d/v1" % upstream.port,
                                                         env_names=["CAM_API_TEST_TOKEN"], catalog_path="" if scenario == "skip" else "/models")
            data["extension"] = {"big": 1234567890123456789012345678901234567890, "$serde_json::private::Number": "literal"}
            for name in ("z-profile", "a-profile"):
                data["apis"][name] = {"model": "not-curated", "aliases": ["collision"], "available_endpoints": ["responses"]}
            results, states, homes = [], [], []
            for reference in (True, False):
                home = root / (scenario + ("-python" if reference else "-native"))
                (home / ".cam").mkdir(parents=True)
                homes.append(home)
                path = home / ".cam/api-models.json"
                path.write_text(json.dumps(data))
                extra = {} if scenario == "missing" else {"CAM_API_TEST_TOKEN": DUMMY}
                out = command(home, ["--json", "api", "check"], reference, **extra)
                assert out.returncode == (1 if scenario in ("missing", "denied") else 0), out.stderr
                assert not out.stderr, out.stderr
                results.append(json.loads(out.stdout))
                states.append(json.loads(path.read_text()))
            assert clean_times(results[0]) == clean_times(results[1]), (scenario, results)
            assert clean_times(states[0]) == clean_times(states[1]), scenario
            assert DUMMY not in json.dumps(states)
            if scenario == "normal":
                human = [command(home, ["api", "check"], reference, CAM_API_TEST_TOKEN=DUMMY)
                         for home, reference in zip(homes, (True, False))]
                assert all(out.returncode == 0 for out in human)
                assert human[0].stdout == human[1].stdout
        # While the catalog request is in flight, a separate CLI invocation
        # changes a default. The later catalog commit must retain that write.
        home = root / "concurrent"
        (home / ".cam").mkdir(parents=True)
        data = _default_seed()
        data["providers"]["inference-hub"].update(base_url="http://127.0.0.1:%d/v1" % upstream.port, env_names=["CAM_API_TEST_TOKEN"], catalog_path="/models")
        (home / ".cam/api-models.json").write_text(json.dumps(data))
        upstream.catalog_seen.clear()
        upstream.catalog_status = 200
        upstream.cost_status = 200
        upstream.block_catalog = True
        upstream.release.clear()
        proc = subprocess.Popen([BINARY, "--json", "api", "check"], env=environment(home, CAM_API_TEST_TOKEN=DUMMY), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            if not upstream.catalog_seen.wait(5):
                if proc.poll() is not None:
                    stdout, stderr = proc.communicate()
                    raise AssertionError(("catalog exited before request", proc.returncode, stdout, stderr))
                raise AssertionError("catalog request did not reach the fixture")
            assert command(home, ["api", "default", "set", "glm52", "--tool", "codex"]).returncode == 0
            upstream.release.set()
            stdout, stderr = proc.communicate(timeout=15)
            assert proc.returncode == 0, stderr
            assert json.loads(stdout)["reachable"]
            assert json.loads((home / ".cam/api-models.json").read_text())["defaults"]["codex"] == ["glm-5.2"]
        finally:
            upstream.release.set()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        # A provider edit invalidates the in-flight response; retain the edit
        # and every other field instead of publishing stale catalog metadata.
        upstream.catalog_seen.clear()
        upstream.release.clear()
        proc = subprocess.Popen([BINARY, "--json", "api", "check"], env=environment(home, CAM_API_TEST_TOKEN=DUMMY), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            assert upstream.catalog_seen.wait(5)
            path = home / ".cam/api-models.json"
            edited = json.loads(path.read_text())
            edited["providers"]["inference-hub"]["base_url"] += "/changed"
            edited["concurrent_extension"] = {"keep": "literal"}
            path.write_text(json.dumps(edited))
            upstream.release.set()
            _stdout, stderr = proc.communicate(timeout=15)
            assert proc.returncode == 1 and b"provider changed" in stderr
            assert json.loads(path.read_text()) == edited
        finally:
            upstream.release.set()
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def test_tls(home):
    def openssl(*args):
        result = subprocess.run(["openssl"] + list(map(str, args)), capture_output=True)
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        return result.stdout
    (home / ".cam").mkdir()
    ca, cakey, cert, key, csr = [home / name for name in ("ca.pem", "ca.key", "server.pem", "server.key", "server.csr")]
    request_config = home / "request.cnf"
    request_config.write_text("[req]\ndistinguished_name=dn\nprompt=no\n[dn]\nCN=CAM Test CA\n")
    # Avoid inheriting v3_ca from the host openssl.cnf and adding a duplicate
    # Basic Constraints extension. Strict X.509 implementations reject it.
    openssl("req", "-config", request_config, "-sha256", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", cakey, "-out", ca,
            "-days", "1", "-subj", "/CN=CAM Test CA", "-addext", "basicConstraints=critical,CA:TRUE")
    openssl("req", "-config", request_config, "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", csr, "-subj", "/CN=localhost")
    extensions = home / "extensions"
    extensions.write_text("subjectAltName=DNS:localhost\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n")
    openssl("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", cakey, "-CAcreateserial", "-out", cert, "-days", "1", "-extfile", extensions)
    directory = home / "certs"
    directory.mkdir()
    fingerprint = openssl("x509", "-in", ca, "-subject_hash", "-noout").decode().strip()
    (directory / (fingerprint + ".0")).symlink_to(ca)
    with Upstream((cert, key)) as upstream:
        for host, certfile, certdir, expected in [
            ("localhost", str(ca), "/nonexistent", 200),
            ("localhost", "/nonexistent", "/nonexistent:" + str(directory), 200),
            ("localhost", "/nonexistent", "/nonexistent", 502),
            ("127.0.0.1", str(ca), "/nonexistent", 502),
        ]:
            trust_env = environment(home, SSL_CERT_FILE=certfile, SSL_CERT_DIR=certdir)
            control = subprocess.run([sys.executable, "-B", "-c",
                                      "import sys,urllib.request;urllib.request.urlopen(sys.argv[1],timeout=5).read()",
                                      "https://%s:%d/v1/messages" % (host, upstream.port)],
                                     env=trust_env, capture_output=True, timeout=8)
            assert (control.returncode == 0) == (expected == 200), control.stderr
            with Proxy(home, "https://%s:%d/v1" % (host, upstream.port), SSL_CERT_FILE=certfile, SSL_CERT_DIR=certdir) as proxy:
                status, _, body = proxy.request("/messages", {"model": "alias"})
                assert status == expected, (host, certfile, certdir, status, body)
                if status == 502:
                    assert DUMMY.encode() not in body


def deadline(_signum, _frame):
    raise TimeoutError("native API test exceeded its deadline")


if __name__ == "__main__":
    BINARY, MODE, SOURCE = sys.argv[1:]
    signal.signal(signal.SIGALRM, deadline)
    signal.alarm(90)
    with tempfile.TemporaryDirectory(prefix="camc-api-net-") as root:
        {"proxy": test_proxy, "catalog": test_catalog, "tls": test_tls}[MODE](Path(root))
    signal.alarm(0)
    print("PASS " + MODE)
