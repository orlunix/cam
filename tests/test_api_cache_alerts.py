"""Native cache accounting, notification-only thresholds and status output."""

import json
import os
import smtplib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from camc_pkg import api_proxy, api_store, cli


@pytest.fixture
def cache_settings(tmp_path, monkeypatch):
    config = tmp_path / "api-models.json"
    policy = {"enabled": True, "min_hit_rate": .2, "window_requests": 3,
              "min_input_tokens": 100, "email_to": "owner@example.test",
              "smtp_host": "relay.example.test"}
    config.write_text(json.dumps({"cache_alert": policy}))
    monkeypatch.setattr(api_proxy, "API_MODELS_FILE", str(config))
    monkeypatch.setattr(api_store, "API_MODELS_FILE", str(config))
    monkeypatch.setattr(cli, "LOGS_DIR", str(tmp_path / "logs"))
    return config, policy


@pytest.fixture
def relay(monkeypatch):
    sent = []

    class SMTP(object):
        def __init__(self, host, port, timeout):
            assert host == "relay.example.test" and port == 25 and timeout == 5

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def send_message(self, message):
            sent.append(message)
            return {}

    monkeypatch.setattr(smtplib, "SMTP", SMTP)
    return sent


def usage(cached=0, total=1000):
    return {"input_tokens": total, "input_tokens_details": {"cached_tokens": cached}}


def wait_mail(monitor, expected="accepted"):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        with monitor.lock:
            status = monitor.mail["status"]
        if status == expected:
            return
        time.sleep(.01)
    pytest.fail("email status: %s" % status)


def test_claude_sse_merges_input_cache_and_cumulative_output():
    initial = {"input_tokens": 200, "cache_read_input_tokens": 700,
               "cache_creation_input_tokens": 100, "output_tokens": 1}
    events = [
        {"type": "message_start", "message": {"usage": initial}},
        {"type": "content_block_delta", "delta": {"text": "private content"}},
        {"type": "message_delta", "usage": {"output_tokens": 20}},
        {"type": "message_delta", "usage": {"output_tokens": 30}},
        {"type": "message_stop"},
    ]
    raw = b"\n\n".join(b"data: " + json.dumps(event).encode() for event in events)
    actual = api_proxy.extract_usage(raw)
    assert actual == dict(initial, output_tokens=30)
    assert api_proxy.cache_token_counts(actual) == (700, 1000)
    assert "private content" not in api_proxy.usage_log_shape(actual)
    assert api_proxy.extract_usage(raw + b'\n\ndata: {"type":"error","error":{}}') == {}


@pytest.mark.parametrize("body,expected", [
    ({"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 700}}, (700, 1000)),
    ({"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 0}}, (0, 1000)),
    ({"input_tokens": 100, "cache_read_input_tokens": 700, "cache_creation_input_tokens": 200}, (700, 1000)),
    ({"input_tokens": 1000}, None),
    ({"input_tokens": 1000, "cache_read_input_tokens": 0}, None),
    ({"input_tokens": 10, "input_tokens_details": {"cached_tokens": 11}}, None),
    ({"input_tokens": -1, "input_tokens_details": {"cached_tokens": 0}}, None),
    ({"input_tokens": True, "input_tokens_details": {"cached_tokens": 0}}, None),
    ({}, None),
])
def test_cache_accounting_does_not_confuse_missing_with_zero(body, expected):
    assert api_proxy.cache_token_counts(body) == expected


def test_low_cache_logs_status_and_one_email_without_stopping(cache_settings, relay):
    monitor = api_proxy.CacheUsageMonitor("abc12345", "claude", "test-model")
    for _ in range(4):
        monitor.observe(usage())
    assert not relay  # Three samples, then three low evaluations required.
    monitor.observe(usage())
    wait_mail(monitor)
    for _ in range(10):
        monitor.observe(usage())
    assert len(relay) == 1
    message = relay[0]
    body = message.get_content()
    assert message["To"] == "owner@example.test"
    assert "Tool: claude" in body and "Model: test-model" in body
    assert "API requests continue" in body
    assert "camc api status test-model" in body
    assert "Agent:" not in body and "abc12345" not in body
    snapshot = json.loads(open(monitor.path).read())
    assert snapshot["state"] == "low" and snapshot["hit_rate"] == 0
    assert snapshot["email"]["status"] == "accepted"
    assert os.stat(monitor.path).st_mode & 0o777 == 0o600
    assert "cache_low" in open(monitor.log_path).read()
    restarted = api_proxy.CacheUsageMonitor("abc12345", "claude", "test-model")
    for _ in range(6):
        restarted.observe(usage())
    assert len(relay) == 1  # Persisted cooldown survives proxy restart.


def test_rate_is_token_weighted_and_cold_start_does_not_alert(cache_settings, relay):
    monitor = api_proxy.CacheUsageMonitor("weighted", "codex", "test-model")
    monitor.observe(usage(0, 10000))
    monitor.observe(usage(1000, 1000))
    assert monitor.snapshot["hit_rate"] == pytest.approx(1000 / 11000)
    for _ in range(5):
        monitor.observe(usage(950, 1000))
    assert monitor.snapshot["state"] == "ok"
    assert not relay


def test_unknown_cache_data_never_triggers_zero_percent_email(cache_settings, relay):
    monitor = api_proxy.CacheUsageMonitor("unknown", "claude", "argon")
    for _ in range(10):
        monitor.observe({"input_tokens": 100000, "output_tokens": 10})
    assert monitor.snapshot["state"] == "unknown"
    assert monitor.snapshot["hit_rate"] is None
    assert monitor.snapshot["unknown_requests"] == 3
    assert not relay


def test_small_input_window_does_not_trigger(cache_settings, relay):
    monitor = api_proxy.CacheUsageMonitor("small", "codex", "test-model")
    for _ in range(10):
        monitor.observe(usage(0, 1))
    assert monitor.snapshot["state"] == "warming_up"
    assert not relay


def test_metrics_are_independent_of_debug_and_email_opt_in(cache_settings, relay):
    config, policy = cache_settings
    config.write_text(json.dumps({"debug_api_proxy": False,
                                  "cache_alert": dict(policy, enabled=False)}))
    monitor = api_proxy.CacheUsageMonitor("disabled", "codex", "test-model")
    for _ in range(8):
        monitor.observe(usage())
    assert monitor.snapshot["state"] == "low"
    assert not relay
    assert os.path.isfile(monitor.log_path)


def test_smtp_failure_is_visible_and_not_rapidly_retried(cache_settings, monkeypatch):
    attempts = []

    def fail(*_args, **_kwargs):
        attempts.append(1)
        raise TimeoutError("SMTP result unknown")

    monkeypatch.setattr(smtplib, "SMTP", fail)
    monitor = api_proxy.CacheUsageMonitor("failedmail", "claude", "test-model")
    for _ in range(5):
        monitor.observe(usage())
    wait_mail(monitor, "failed_or_unknown:TimeoutError")
    for _ in range(5):
        monitor.observe(usage())
    assert len(attempts) == 1
    assert "TimeoutError" in json.loads(open(monitor.path).read())["email"]["status"]


def test_api_status_reports_shared_snapshot_without_agent_discovery_or_mail(
        cache_settings, relay, monkeypatch, capsys):
    config, policy = cache_settings
    config.write_text(json.dumps({"cache_alert": policy, "apis": {"test-api": {}},
                                  "_aliases": {"alias": "test-api"}}))
    monitor = api_proxy.CacheUsageMonitor("abc12345", "claude", "test-model", "test-api")
    for _ in range(3):
        monitor.observe(usage(800))
    monkeypatch.setattr(cli, "AgentStore", lambda: pytest.fail("API status must not inspect agents"))
    before = open(monitor.path, "rb").read()
    cli.cmd_api(SimpleNamespace(api_cmd="status", name="alias", tool=None, json=True))
    result = json.loads(capsys.readouterr().out)
    assert len(result) == 1 and result[0]["hit_rate"] == .8
    assert result[0]["api"] == "test-api" and result[0]["scope"] == "api"
    assert "agent_id" not in result[0] and "_samples" not in result[0]
    assert before == open(monitor.path, "rb").read() and not relay
    cli.cmd_api_status(SimpleNamespace(name="test-api", tool="codex", json=True))
    assert json.loads(capsys.readouterr().out) == []


def test_notification_cooldown_allows_one_reminder_after_an_hour(cache_settings, relay, monkeypatch):
    clock = [10000]
    monkeypatch.setattr(api_proxy.time, "time", lambda: clock[0])
    monitor = api_proxy.CacheUsageMonitor("reminder", "claude", "test-model")
    for _ in range(5):
        monitor.observe(usage())
    wait_mail(monitor)
    clock[0] += 3599
    monitor.observe(usage())
    assert len(relay) == 1
    clock[0] += 2
    monitor.observe(usage())
    deadline = time.monotonic() + 3
    while len(relay) < 2 and time.monotonic() < deadline:
        time.sleep(.01)
    wait_mail(monitor)
    assert len(relay) == 2


def test_agent_status_no_longer_depends_on_api_metrics(cache_settings, relay, monkeypatch, capsys):
    monitor = api_proxy.CacheUsageMonitor("hash-test", "codex", "test-model")
    monitor.observe(usage(900))
    agent = {"id": "hash-test", "task": {"tool": "codex"},
             "api": {"model": "test-model", "proxy_pid": os.getpid()}}
    class Store(object):
        def list(self):
            return [agent]
    monkeypatch.setattr(cli, "AgentStore", Store)
    cli.cmd_status(SimpleNamespace(agent_id="hash-test", hash="unknown", json=True))
    old = json.loads(capsys.readouterr().out)
    monitor.observe(usage(0))
    cli.cmd_status(SimpleNamespace(agent_id="hash-test", hash=old["hash"], json=True))
    new = json.loads(capsys.readouterr().out)
    assert new == {"unchanged": True, "hash": old["hash"]}
    assert "api_cache" not in old["agents"][0]
    assert not relay


def test_api_window_and_email_cooldown_are_shared_across_agents(cache_settings, relay):
    first = api_proxy.CacheUsageMonitor("agent-one", "codex", "test-model", "shared-api", "provider")
    second = api_proxy.CacheUsageMonitor("agent-two", "codex", "test-model", "shared-api", "provider")
    assert first.path == second.path
    for monitor in (first, second, first, second, first):
        monitor.observe(usage())
    wait_mail(first)
    assert len(relay) == 1
    for _ in range(5):
        second.observe(usage())
    assert len(relay) == 1
    row, = api_store.api_cache_status()
    assert row["state"] == "low" and row["email"]["status"] == "accepted"
    assert "shared-api" in relay[0]["Subject"]


def test_api_groups_do_not_mix_tools_models_or_providers(cache_settings, relay):
    monitors = [api_proxy.CacheUsageMonitor("same-agent", *args) for args in (
        ("claude", "model-a", "api-a", "provider-a"),
        ("codex", "model-a", "api-a", "provider-a"),
        ("claude", "model-b", "api-a", "provider-a"),
        ("claude", "model-a", "api-b", "provider-a"),
        ("claude", "model-a", "api-a", "provider-b"))]
    for monitor in monitors:
        monitor.observe(usage(900))
    assert len({m.path for m in monitors}) == 5
    assert len(api_store.api_cache_status("api-a", "claude")) == 3
    assert not relay


def test_concurrent_proxies_do_not_overwrite_samples_or_duplicate_email(cache_settings, relay):
    config, policy = cache_settings
    config.write_text(json.dumps({"cache_alert": dict(policy, window_requests=40)}))
    monitors = [api_proxy.CacheUsageMonitor(str(i), "claude", "model", "api")
                for i in range(45)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda monitor: monitor.observe(usage()), monitors))
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not relay:
        time.sleep(.01)
    assert len(relay) == 1
    row, = api_store.api_cache_status()
    assert row["observed_requests"] == 40 and row["total_input_tokens"] == 40000


def test_api_status_ignores_legacy_and_malformed_snapshots(cache_settings):
    folder = os.path.join(os.path.dirname(str(cache_settings[0])), "logs")
    os.makedirs(folder)
    with open(os.path.join(folder, "api-cache-old-agent.json"), "w") as handle:
        json.dump({"agent_id": "old-agent", "hit_rate": 0}, handle)
    with open(os.path.join(folder, "api-cache-broken.json"), "w") as handle:
        handle.write("{")
    assert api_store.api_cache_status() == []


@pytest.mark.parametrize("arguments", [
    ["--json", "api", "status"], ["api", "status", "--json"],
])
def test_api_status_cli_accepts_global_and_local_json(cache_settings, monkeypatch, capsys, arguments):
    monkeypatch.setattr(sys, "argv", ["camc"] + arguments)
    monkeypatch.setattr(cli, "_ensure_logs_on_scratch", lambda: None)
    monkeypatch.setattr(cli, "AgentStore", lambda: pytest.fail("API status must not inspect agents"))
    cli.main()
    assert json.loads(capsys.readouterr().out) == []
