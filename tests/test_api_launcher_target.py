"""Target-local API proxies across launcher transports and process teardown."""

import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from camc_pkg import api_resolver, tool_launcher

ROOT = Path(__file__).resolve().parents[1]


def executable(path, body):
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o700)
    return str(path)


@pytest.fixture
def target_api(tmp_path):
    requests = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((body, self.headers.get("Authorization")))
            raw = json.dumps({"model": body["model"], "ok": True,
                              "usage": {"input_tokens": 10,
                                        "input_tokens_details": {"cached_tokens": 8}}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = HTTPServer(("127.0.0.1", 0), Upstream)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05})
    worker.daemon = True
    worker.start()
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "USER": os.environ.get("USER", ""),
           "PYTHONPATH": str(ROOT / "src"), "CAMC_DATA_DIR": str(tmp_path / "data")}
    token = "PRIVATE-FIXTURE-TOKEN"

    def prepare(tool="claude", proxy=True):
        api_env = ({"ANTHROPIC_AUTH_TOKEN": "", "ANTHROPIC_MODEL": "client-model"}
                   if tool == "claude" else {"CAMC_PI_API_KEY": ""}
                   if tool == "pi" else {"CAMC_CODEX_API_KEY": ""})
        plan = {"name": "fixture-api", "tool": tool, "provider": "fixture",
                "model": "actual-upstream-model", "client_model": "client-model",
                "upstream_base_url": "http://127.0.0.1:%d" % server.server_port,
                "available_endpoints": ["messages", "responses", "completions"],
                "reasoning_mapping": {"xhigh": "high"}, "env": api_env,
                "proxy_required": proxy}
        if tool == "pi":
            from camc_pkg.adapters import _load_config
            from camc_pkg.runtime_env import RuntimeEnv, configure_agent_runtime_home
            plan.update(pi_api="openai-completions",
                        pi_model={"id": "actual-upstream-model", "name": "Fixture",
                                  "contextWindow": 100000, "maxTokens": 8000},
                        base_url_suffix="/v1", pi_models=[])
            runtime = RuntimeEnv(env=dict(env), source="test", shell="", path=env["PATH"])
            configure_agent_runtime_home("agent", _load_config("pi"), runtime,
                api_plan=plan, api_base_url="http://127.0.0.1:1/v1")
            env["PI_CODING_AGENT_DIR"] = runtime.env["PI_CODING_AGENT_DIR"]
        values = {"ANTHROPIC_AUTH_TOKEN": token, "ANTHROPIC_MODEL": "client-model" if proxy else plan["model"],
                  "CAMC_CODEX_API_KEY": token, "CAMC_PI_API_KEY": token,
                  "UNRELATED_SECRET": "must-not-copy"}
        receipt = home / ".cam/pids/agent.generation.tool-exit.api.json"
        config = api_resolver.prepare_target_api_config(plan, values, "agent", str(receipt))
        return plan, Path(config), receipt

    yield tmp_path, env, prepare, requests, token
    server.shutdown()
    server.server_close()
    worker.join(timeout=2)


def api_prefix(config):
    artifact = os.environ.get("CAMC_TEST_ARTIFACT")
    if artifact:
        return ["/bin/python3", artifact, "_api_tool", str(config)]
    return [sys.executable, "-m", "camc_pkg", "_api_tool", str(config)]


def fake_tool(root, tool, proxy=True):
    result = root / "tool-result.json"
    script = root / tool
    script.write_text("#!%s\n" % sys.executable + '''import json, os, sys, urllib.request
if '--version' in sys.argv: raise SystemExit(0)
tool = os.path.basename(sys.argv[0])
if tool == 'claude':
    base = os.environ['ANTHROPIC_BASE_URL']
    token = os.environ['ANTHROPIC_AUTH_TOKEN']
    assert 'ANTHROPIC_API_KEY' not in os.environ
    endpoint = '/v1/messages'
elif tool == 'pi':
    path = os.path.join(os.environ['PI_CODING_AGENT_DIR'], 'models.json')
    with open(path) as handle: provider = json.load(handle)['providers']['camc-ihub']
    base = provider['baseUrl']
    token = os.environ[provider['apiKey'].lstrip('$')]
    endpoint = '/chat/completions'
else:
    override = next(a for a in sys.argv if a.startswith('model_providers.camc-ihub.base_url='))
    base = json.loads(override.split('=', 1)[1])
    token = os.environ['CAMC_CODEX_API_KEY']
    endpoint = '/v1/responses'
body = json.dumps({'model': os.environ.get('TEST_REQUEST_MODEL', 'client-model'), 'reasoning': {'effort': 'xhigh'}}).encode()
request = urllib.request.Request(base + endpoint, data=body,
    headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
with urllib.request.urlopen(request, timeout=5) as response:
    actual = json.loads(response.read())
assert actual['ok'] and actual['model'] == 'actual-upstream-model'
assert "quoted ' argument" in sys.argv
assert 'UNRELATED_SECRET' not in os.environ
with open(%r, 'w') as handle: json.dump({'base_url': base, 'tool': tool}, handle)
''' % str(result))
    script.chmod(0o700)
    return str(script), result


@pytest.mark.parametrize("proxy", [False, True])
@pytest.mark.parametrize("tool", ["claude", "codex", "pi"])
@pytest.mark.parametrize("transport", ["battach", "ssh", "qsub", "local"])
def test_api_runs_on_selected_target_and_closes_with_tool(target_api, tool, transport, proxy):
    root, env, prepare, requests, token = target_api
    _plan, config, receipt = prepare(tool, proxy=proxy)
    if not proxy:
        env["TEST_REQUEST_MODEL"] = _plan["model"]
    tool_path, result_path = fake_tool(root, tool)
    prefix = api_prefix(config)
    assert token not in repr(prefix)
    assert os.stat(str(config)).st_mode & 0o777 == 0o600
    assert "UNRELATED_SECRET" not in config.read_text()
    if transport == "battach":
        launcher = [executable(root / "attach", 'exec "$2"'), "-L", "{command}", "123"]
    elif transport in ("ssh", "qsub"):
        launcher = [executable(root / "launch", 'for arg do :; done\nexec /bin/sh -c "$arg"'), "{command}"]
    else:
        launcher = ["/bin/false", "-L", "{command}", "123"]
    status = str(root / "exit")
    command, directory = tool_launcher.build_auto_launcher_command(
        launcher, {"transport": "battach" if transport == "local" else transport,
                   "_auto_plan": []},
        [tool_path, "quoted ' argument"], str(root), tool,
        preferred_tool_path=tool_path, exit_status_path=status,
        tool_exec_prefix=prefix)
    assert token not in repr(command)
    result = subprocess.run(command, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, universal_newlines=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result_path.read_text())["tool"] == tool
    assert requests == [({"model": "actual-upstream-model", "reasoning": {"effort": "high" if proxy else "xhigh"}},
                         "Bearer " + token)]
    assert Path(status + ".launcher").read_text().strip() == transport
    actual = json.loads(receipt.read_text())
    assert actual["state"] == "stopped" and actual["exit_code"] == 0
    assert actual["hostname"] == socket.gethostname()
    assert token not in receipt.read_text() and token not in result.stdout + result.stderr
    assert not config.exists() and not os.path.exists(directory)
    assert actual["mode"] == ("proxy" if proxy else "direct")
    if proxy:
        with socket.socket() as connection:
            assert connection.connect_ex(("127.0.0.1", actual["proxy_port"])) != 0
    else:
        assert "proxy_port" not in actual and "proxy_pid" not in actual
        assert json.loads(result_path.read_text())["base_url"].startswith(_plan["upstream_base_url"])


def test_target_runner_rejects_public_config_without_marking_tool_started(target_api):
    root, env, prepare, _requests, token = target_api
    _plan, config, receipt = prepare()
    config.chmod(0o644)
    marker = root / "started"
    result = subprocess.run(api_prefix(config) + ["--started-path", str(marker), "--", "/bin/true"],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    assert result.returncode == 125 and not marker.exists() and not receipt.exists()
    assert token.encode() not in result.stdout + result.stderr


def test_proxy_preparation_failure_allows_fallback_before_tool_start(target_api):
    root, env, prepare, _requests, _token = target_api
    _plan, config, _receipt = prepare()
    tool_path, _result = fake_tool(root, "claude")
    # First fake transport makes the credential file unsafe; the second fixes
    # it. A failed proxy setup must not create the tool-start marker.
    first = executable(root / "first", 'chmod 644 %s\nexec "$2"' % shlex.quote(str(config)))
    second = executable(root / "second", 'chmod 600 %s\nfor arg do :; done\nexec /bin/sh -c "$arg"' % shlex.quote(str(config)))
    status = str(root / "exit")
    command, _directory = tool_launcher.build_auto_launcher_command(
        [first, "-L", "{command}", "123"],
        {"transport": "battach", "_auto_plan": [{"transport": "ssh", "argv": [second, "{command}"]}]},
        [tool_path, "quoted ' argument"], str(root), "claude", preferred_tool_path=tool_path,
        exit_status_path=status, tool_exec_prefix=api_prefix(config))
    result = subprocess.run(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
    assert result.returncode == 0, result.stderr
    assert Path(status + ".launcher").read_text().strip() == "ssh"


@pytest.mark.parametrize("tool", ["claude", "codex", "pi"])
def test_custom_api_launcher_passes_one_line_to_tcsh(target_api, tool):
    root, env, prepare, requests, _token = target_api
    _plan, config, receipt = prepare(tool)
    tool_path, result_path = fake_tool(root, tool)
    resolved = tool_launcher.build_resolved_tool_command(
        [tool_path, "quoted ' argument"], tool, str(root),
        preferred_tool_path=tool_path, tool_exec_prefix=api_prefix(config))
    shell = shutil.which("tcsh") or "/bin/sh"
    fake_ssh = executable(root / "ssh", 'for arg do :; done\nexec %s -fc "$arg"' % shlex.quote(shell))
    command, directory = tool_launcher.build_private_launcher_command(
        [fake_ssh], resolved, str(root), target_env={"PATH": "/usr/bin:/bin"})
    try:
        assert "\n" not in command[-1]
        target_path = Path(shlex.split(command[-1])[-1])
        assert target_path.stat().st_mode & 0o777 == 0o700
        result = subprocess.run(command, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=20)
        assert result.returncode == 0, result.stderr
        assert result_path.exists() and len(requests) == 1
        assert json.loads(receipt.read_text())["state"] == "stopped"
    finally:
        shutil.rmtree(directory)


@pytest.mark.parametrize("proxy", [False, True])
@pytest.mark.parametrize("method", ["signal", "owner_stop"])
@pytest.mark.parametrize("tool", ["claude", "pi"])
def test_terminating_runner_stops_tool_and_proxy(target_api, monkeypatch, method, tool, proxy):
    root, env, prepare, _requests, _token = target_api
    _plan, config, receipt = prepare(tool, proxy=proxy)
    process = subprocess.Popen(api_prefix(config) + ["--", "/bin/sleep", "60"], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if receipt.exists() and json.loads(receipt.read_text())["state"] == "running":
                break
            time.sleep(.02)
        actual = json.loads(receipt.read_text())
        assert actual["state"] == "running"
        if method == "signal":
            process.send_signal(signal.SIGTERM)
        else:
            monkeypatch.setattr(api_resolver, "CAM_DIR", str(receipt.parent.parent))
            api_resolver.request_target_api_stop({"runtime_file": str(receipt)}, "agent")
        process.communicate(timeout=8)
        assert process.returncode == 143
        with pytest.raises(ProcessLookupError):
            os.kill(actual["tool_pid"], 0)
        if proxy:
            with socket.socket() as connection:
                assert connection.connect_ex(("127.0.0.1", actual["proxy_port"])) != 0
        else:
            assert "proxy_port" not in actual and "proxy_pid" not in actual
        assert json.loads(receipt.read_text())["state"] == "stopped"
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
