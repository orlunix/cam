"""Direct by default, explicit proxy, and independent provider credentials."""
import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from camc_pkg import api_resolver, api_store, api_token, cli


@pytest.fixture
def providers(tmp_path, monkeypatch):
    monkeypatch.setattr(api_resolver, "CLAUDE_API_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(api_resolver, "CAM_DIR", str(tmp_path))
    data = api_store._default_seed()
    for row in data["apis"].values():
        row["enabled"] = True
    for name in ("first", "second"):
        secret = tmp_path / (name + ".env")
        secret.write_text("PROVIDER_KEY=" + name + "-fixture-token\n")
        secret.chmod(0o600)
        data["providers"][name] = {
            "base_url": "https://" + name + ".invalid/v1",
            "auth_key": "PROVIDER_KEY", "env_names": [],
            "token_file": str(secret), "catalog_path": "",
        }
        data["apis"][name] = {
            "provider": name, "model": "same-native-model", "enabled": True,
            "allow_run": True, "available_endpoints": ["messages", "responses", "completions"],
            "client_models": {"claude": "sonnet-" + name},
            "metadata": {"context_window": 100000, "max_output_tokens": 8000},
        }
        for tool in ("claude", "codex", "pi"):
            data["tool_supported_apis"][tool].append(name)
    api_store.rebuild_aliases(data)
    monkeypatch.setattr(api_resolver, "ensure_ready", lambda: data)
    return data


@pytest.mark.parametrize("tool", ["claude", "codex", "pi"])
@pytest.mark.parametrize("proxy", [False, True])
def test_provider_endpoint_model_and_token_do_not_cross(providers, tool, proxy):
    before = copy.deepcopy(providers)
    for name in ("first", "second"):
        plan = api_resolver.resolve_run_plan(tool, name, proxy=proxy)
        assert plan["mode"] == ("proxy" if proxy else "direct")
        assert plan["proxy_required"] is proxy
        assert plan["provider"] == name
        assert plan["local_base_url"] == "https://" + name + ".invalid/v1"
        token, _source = api_token.resolve_token(plan["auth_key"], plan["env_names"],
                                                token_file=plan["token_file"])
        assert token == name + "-fixture-token"
        assert token not in repr(plan)
        if tool == "claude":
            expected = "sonnet-" + name if proxy else "same-native-model"
            assert plan["env"]["ANTHROPIC_MODEL"] == expected
            assert plan["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] == expected
            # Another provider's slots must never appear on this endpoint.
            assert plan["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "opus-unavailable"
        if tool == "pi":
            assert {item["id"] for item in plan["pi_models"]} == {"same-native-model"}
    assert providers == before


def test_custom_claude_provider_needs_no_claude_shaped_alias(providers):
    providers["apis"]["first"].pop("client_models")
    plan = api_resolver.resolve_run_plan("claude", "first")
    assert plan["env"]["ANTHROPIC_MODEL"] == "same-native-model"
    assert plan["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "same-native-model"


@pytest.mark.parametrize("saved,override,expected", [
    ({"mode": "direct"}, None, False), ({"mode": "proxy"}, None, True),
    ({"proxy_port": 1234}, None, True), ({"proxy_location": "target"}, None, True),
    ({}, None, False), ({"mode": "proxy"}, False, False),
    ({"mode": "direct"}, True, True),
])
def test_reboot_retains_or_overrides_connection_mode(saved, override, expected):
    agent = {"id": "12345678", "api": dict(saved, name="first"),
             "task": {"tool": "pi"}, "runtime": {}}
    args = cli._restart_run_args(agent, argparse.Namespace(proxy=override))
    assert args.proxy is expected
    assert not cli._restart_run_args(agent, argparse.Namespace(no_default_api=True)).proxy


@pytest.mark.parametrize("tool", ["claude", "codex", "pi"])
def test_local_default_launch_never_starts_proxy(providers, tmp_path, monkeypatch, tool):
    from test_tool_launcher import _capture_run
    # The CLI resolves the explicitly selected profile before runtime setup.
    monkeypatch.setattr(api_store, "resolve_run_api_name", lambda *a, **kw: ("first", "cli"))
    monkeypatch.setattr(cli, "_start_api_proxy", lambda *a, **kw: pytest.fail("direct launch started proxy"))
    captured = _capture_run(tmp_path, monkeypatch, tool, "none", via_cli=True, api="first")
    assert captured["record"]["api"]["mode"] == "direct"
    assert not captured["record"]["runtime"]["custom_launch"]["proxy"]
    assert "_api_tool" not in captured["launch"][1]


def test_disabled_profile_checks_its_own_provider(providers, monkeypatch):
    providers["apis"]["second"]["enabled"] = False
    checked = []
    def check(data, provider_id=None):
        checked.append(provider_id)
        data["apis"]["second"]["enabled"] = True
    monkeypatch.setattr(api_resolver, "check_provider", check)
    assert api_resolver.resolve_run_plan("pi", "second")["provider"] == "second"
    assert checked == ["second"]


@pytest.mark.parametrize("command", ["run", "reboot"])
@pytest.mark.parametrize("flag,expected", [(None, None), ("--proxy", True), ("--no-proxy", False)])
def test_cli_connection_option_wiring(monkeypatch, command, flag, expected):
    seen = []
    # This is an argv unit test, even when pytest itself runs inside a CAM agent.
    monkeypatch.setattr("camc_pkg.server_client.resolve_server_endpoint", lambda *a, **k: None)
    monkeypatch.setattr("camc_pkg.server_client.cam_server_route", lambda *a, **k: None)
    monkeypatch.setattr("camc_pkg.owner_messages.owner_message_route", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_ensure_logs_on_scratch", lambda: None)
    monkeypatch.setattr(cli, "cmd_run" if command == "run" else "cmd_migrate", seen.append)
    argv = ["camc", command]
    if flag:
        argv.append(flag)
    monkeypatch.setattr("sys.argv", argv)
    cli.main()
    assert len(seen) == 1 and seen[0].proxy is expected


def test_provider_check_uses_selected_credentials_and_leaves_others_alone(providers, monkeypatch):
    queried = []
    def fetch(provider, token, **kwargs):
        queried.append((provider["base_url"], token))
        return {"same-native-model"}, {}
    monkeypatch.setattr(api_store, "fetch_model_catalog", fetch)
    monkeypatch.setattr(api_store, "fetch_model_info", lambda *a: {})
    monkeypatch.setattr(api_store, "sync_metadata_in_data", lambda *a, **kw: 0)
    monkeypatch.setattr(api_store, "save_api_models", lambda data: None)
    providers["providers"]["second"]["catalog_path"] = "/models"
    providers["apis"]["first"]["enabled"] = False
    result = api_store.check_provider(providers, provider_id="second")
    assert result["reachable"] and result["provider"] == "second"
    assert queried == [("https://second.invalid/v1", "second-fixture-token")]
    assert providers["apis"]["first"]["enabled"] is False


@pytest.mark.parametrize("proxy", [False, True])
def test_two_providers_run_concurrently_without_crossing_credentials(providers, tmp_path, proxy):
    """Two actual upstream sockets and tool processes; fixture credentials only."""
    requests = {"first": [], "second": []}
    servers, processes = [], []

    def start(name):
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests[name].append((body["model"], self.headers.get("Authorization")))
                raw = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        server = HTTPServer(("127.0.0.1", 0), Upstream)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        worker.daemon = True
        worker.start()
        servers.append((server, worker))
        return "http://127.0.0.1:%d" % server.server_port

    script = tmp_path / "tool.py"
    script.write_text('''import json, os, urllib.request
body = json.dumps({'model': os.environ['ANTHROPIC_MODEL']}).encode()
req = urllib.request.Request(os.environ['ANTHROPIC_BASE_URL'] + '/v1/messages', body,
    {'Content-Type': 'application/json',
     'Authorization': 'Bearer ' + os.environ['ANTHROPIC_AUTH_TOKEN']})
with urllib.request.urlopen(req, timeout=5) as response:
    assert json.loads(response.read())['ok']
''')
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "PYTHONPATH": str(Path(api_resolver.__file__).resolve().parents[1])}
    try:
        for name in ("first", "second"):
            providers["providers"][name]["base_url"] = start(name)
            plan = api_resolver.resolve_run_plan("claude", name, proxy=proxy)
            token, _source = api_token.resolve_token(plan["auth_key"], plan["env_names"],
                                                     token_file=plan["token_file"])
            resolved = api_resolver.apply_resolved_token("claude", plan["env"], token)
            config = api_resolver.prepare_target_api_config(
                plan, resolved, name, str(tmp_path / (name + ".api.json")))
            command = [sys.executable, "-m", "camc_pkg", "_api_tool", config,
                       "--", sys.executable, str(script)]
            assert token not in repr(command)
            processes.append(subprocess.Popen(command, env=env, stdout=subprocess.PIPE,
                                               stderr=subprocess.PIPE))
        for process in processes:
            out, err = process.communicate(timeout=15)
            assert process.returncode == 0, (out, err)
            assert b"fixture-token" not in out + err
        assert requests == {
            "first": [("same-native-model", "Bearer first-fixture-token")],
            "second": [("same-native-model", "Bearer second-fixture-token")],
        }
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
        for server, worker in servers:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)
