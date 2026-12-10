"""Devin's observed UI, process ownership and lifecycle contracts."""
import argparse
import os
import pytest
from camc_pkg import adapters, cli, runtime_env
from camc_pkg.detection import is_ready_for_boot, is_ready_for_input, should_confirm_initializing

TRUST = (' ✱ Do you trust the authors of this directory?\n'
         '   For security, devin should not be run in directories with untrusted content.\n'
         '\n /tmp/work\n\n ❭ 1 Yes, trust\n   2 No, exit\n\n'
         ' ↑↓ select · ↵ confirm · esc cancel\n')
READY = ('Devin CLI\n ● /tmp/work\n' + '─' * 80 + '\n'
         '❭ Ask Devin to build features, fix bugs, or work on your code\n' +
         '─' * 80 + '\nGPT-6 Sol Medium Thinking   See usage and cost: /session-stats\n'
         'Update v3000.15.14 available!\n')

@pytest.fixture(autouse=True)
def builtin(monkeypatch, tmp_path):
    monkeypatch.setattr(adapters, 'CONFIGS_DIR', str(tmp_path / 'configs'))


def test_process_lifetime_and_native_permissions():
    config = adapters._load_config('devin')
    assert config.command == ['devin', '--process-model', 'in-process']
    assert config.launcher_autorun_args == ['--permission-mode', 'dangerous']
    assert config.prompt_after_launch
    assert config.isolate_tool_home is False
    assert config.session_storage == {
        'environment': 'DEVIN_SESSIONS_DIR', 'root': '~/.cam/devin-sessions',
        'backend_environment': 'DEVIN_SESSION_STORE', 'backend': 'files'}
    assert config.confirm_rules == []
    assert config.readiness['binary'] == 'devin'


def test_actual_editor_ready_but_trust_and_login_are_not():
    config = adapters._load_config('devin')
    boot = adapters._load_boot_config('devin')
    assert is_ready_for_input(READY, config, cursor_flag=1)
    assert is_ready_for_boot(READY, boot, config, stable_for=20, cursor_flag=1)
    assert not is_ready_for_input(READY, config, cursor_flag=0)
    for screen in (TRUST, 'Sign in to Devin\nOpen https://example.com\n',
                   '❭ 2 No, exit\n', '❭ Waiting for login\n'):
        assert not is_ready_for_input(screen, config, cursor_flag=1)


def test_trust_confirmation_only_selected_yes():
    config = adapters._load_config('devin')
    boot = adapters._load_boot_config('devin')
    hit, selected = should_confirm_initializing(TRUST, boot, config)
    assert hit and selected is boot and hit[:2] == ('', True)
    assert not should_confirm_initializing(TRUST + READY, boot, config)[0]
    for screen in (TRUST.replace('❭ 1 Yes, trust', '  1 Yes, trust'),
                   TRUST.replace('Do you trust the authors', 'Quoted text: Do you trust the authors'),
                   '❭ 1 Yes, trust\n   2 No, exit\n'):
        assert not should_confirm_initializing(screen, boot, config)[0]


@pytest.mark.parametrize('ellipsis', ['…', '...'])
def test_narrow_editor_placeholder_is_ready(ellipsis):
    config = adapters._load_config('devin')
    screen = '❭ Ask Devin to build features, fix bugs, or work on your' + ellipsis
    assert is_ready_for_input(screen, config, cursor_flag=1)
    assert not is_ready_for_input(screen, config, cursor_flag=0)
    assert not is_ready_for_input('❭ Do you trust this directory…', config, cursor_flag=1)


def test_devin_resolution_prefers_managed_install(monkeypatch, tmp_path):
    golden = tmp_path / 'managed' / 'devin'
    golden.parent.mkdir()
    golden.write_text('#!/bin/sh\nexit 0\n');golden.chmod(0o700)
    monkeypatch.setitem(runtime_env._GOLDEN_TOOL_PATHS, 'devin', (str(golden),))
    runtime = runtime_env.RuntimeEnv(env={'PATH': '/bin', 'HOME': str(tmp_path)})
    result = runtime_env.resolve_tool_with_source(runtime, 'devin')
    assert result['bin'] == str(golden) and result['source'] == 'golden'


def test_reboot_keeps_devin_and_saved_launcher(tmp_path):
    agent = {'id': '12345678', 'context_path': str(tmp_path),
             'task': {'name': 'devin-work', 'tool': 'devin'},
             'runtime': {'custom_launch': {'tool_launcher': 'none', 'tool_args': ['--model', 'opus']}}}
    args = cli._restart_run_args(agent, argparse.Namespace())
    assert args.tool == 'devin' and args.tool_launcher == 'none'
    assert 'opus' in args.tool_args[0]


def test_camc_api_explicitly_unsupported():
    from camc_pkg.api_resolver import validate_api_run
    with pytest.raises(ValueError, match='not supported'):
        validate_api_run('devin', 'gemini-4-argon', {})
