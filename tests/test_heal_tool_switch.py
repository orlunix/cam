"""A working native tool in a retained pane must outlive stale launch records."""
import errno
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from camc_pkg import cli, monitor, transport
from camc_pkg.adapters import AdapterConfig
from camc_pkg.storage import AgentStore


@pytest.fixture
def switched(tmp_path, monkeypatch):
    store = AgentStore(str(tmp_path / 'agents.json'))
    receipt = tmp_path / 'old-exit'
    receipt.write_text('0')
    store.save({'id': 'a', 'hostname': 'local', 'status': 'dead', 'state': 'stopped',
                'tmux_session': 'cam-a', 'launch_id': 'original', 'session_id': 'claude-session',
                'context_path': '/work', 'task': {'tool': 'claude', 'name': 'keep-name'},
                'api': {'profile': 'old'}, 'completed_at': 'yesterday', 'exit_reason': 'old exit',
                'runtime': {'custom_launch': {'exit_status_path': str(receipt), 'tool_args': ['old']},
                            'launcher': {'transport': 'qsub'}, 'allocation': {'job_id': 'old'},
                            'worker_pid': 999}})
    monkeypatch.setattr(cli, '_find_live_agent_tool', lambda a: ('devin', (123, 'start')))
    monkeypatch.setattr(cli, '_live_tool_identity', lambda p, t: (123, 'start'))
    monkeypatch.setattr(cli, '_load_config', lambda t: SimpleNamespace(
        busy_pattern=None, ready_pattern=re.compile('^>'), strip_ansi=True,
        cursor_flag_support=True, confirm_rules=[]))
    monkeypatch.setattr(cli, 'capture_tmux', lambda *a, **kw: '>')
    monkeypatch.setattr(transport, 'tmux_cursor_flag', lambda s: 1)
    return store, receipt


@pytest.mark.parametrize('old_status', ['dead', 'alive'])
def test_heal_adopts_actual_tool_and_ignores_old_receipt(switched, old_status):
    store, receipt = switched
    store.update('a', status=old_status)
    assert cli._heal_live_agent_states(store, 'local') == ['a']
    record = store.get('a')
    assert (record['status'], record['state'], record['phase']) == ('alive', 'idle', 'started')
    assert record['task'] == {'tool': 'devin', 'name': 'keep-name'}
    assert record['launch_id'] == 'original' and record['context_path'] == '/work'
    assert record['session_id'] == '' and 'api' not in record
    assert record['runtime']['custom_launch'] == {'tool_launcher': 'none'}
    assert record['runtime']['launcher']['transport'] == 'local'
    assert 'allocation' not in record['runtime'] and 'worker_pid' not in record['runtime']
    assert receipt.read_text() == '0'  # Preserve the old launch evidence.
    assert not monitor._consume_custom_launch_exit(store, 'a', lambda *a: pytest.fail('false exit'))
    assert cli._heal_live_agent_states(store, 'local') == []


def test_pane_change_during_repair_is_not_adopted(switched, monkeypatch):
    store, receipt = switched
    calls = []
    def probe(agent):
        calls.append(1)
        return ('devin', (123, 'start')) if len(calls) == 1 else None
    monkeypatch.setattr(cli, '_find_live_agent_tool', probe)
    assert cli._heal_live_agent_states(store, 'local') == []
    assert store.get('a')['task']['tool'] == 'claude' and receipt.exists()


@pytest.mark.parametrize('siblings', [False, True])
def test_scan_distinguishes_acp_child_from_independent_tools(monkeypatch, siblings):
    monkeypatch.setattr(transport, '_tmux_base', lambda s: ['tmux'])
    monkeypatch.setattr(cli, '_run', lambda *a, **kw: (0, '100 0'))
    tree = {100: [101, 103] if siblings else [101], 101: [102]}
    monkeypatch.setattr(cli, '_proc_children', lambda pid: tree.get(pid, []))
    monkeypatch.setattr(cli, '_live_tool_identity', lambda pid, tool:
                        (pid, 'start') if tool == 'devin' and pid in (101, 102, 103) else None)
    result = cli._find_live_agent_tool({'tmux_session': 'cam-a', 'task': {'tool': 'claude'}})
    assert result == (None if siblings else ('devin', (101, 'start')))


def test_incomplete_tree_is_inconclusive(monkeypatch):
    monkeypatch.setattr(transport, '_tmux_base', lambda s: ['tmux'])
    monkeypatch.setattr(cli, '_run', lambda *a, **kw: (0, '100 0'))
    monkeypatch.setattr(cli, '_proc_children', lambda pid: [pid + 1])
    monkeypatch.setattr(cli, '_live_tool_identity', lambda *a: None)
    assert cli._find_live_agent_tool({'tmux_session': 'cam-a', 'task': {'tool': 'claude'}}) is None


def test_observed_native_process_exit_and_pid_reuse(tmp_path):
    tool = tmp_path / 'devin'
    tool.write_text('import time; time.sleep(60)')
    proc = subprocess.Popen([sys.executable, str(tool)])
    store = AgentStore(str(tmp_path / 'agents.json'))
    events = []
    try:
        deadline = time.monotonic() + 3
        identity = None
        while identity is None and time.monotonic() < deadline:
            identity = cli._live_tool_identity(proc.pid, 'devin')
            time.sleep(.01)
        assert identity
        observed = {'tool': 'devin', 'pid': identity[0], 'start_time': identity[1]}
        store.save({'id': 'a', 'status': 'alive', 'launch_id': 'one',
                    'runtime': {'observed_tool': observed}})
        assert not monitor._consume_custom_launch_exit(store, 'a', lambda *a: events.append(a))
        # Reused PID with different start ticks cannot keep the old tool alive.
        store.update('a', runtime={'observed_tool': dict(observed, start_time='different')})
        assert monitor._consume_custom_launch_exit(store, 'a', lambda *a: events.append(a))
        assert store.get('a')['status'] == 'dead'
        store.update('a', status='alive', runtime={'observed_tool': observed})
        proc.terminate(); proc.wait()
        assert monitor._consume_custom_launch_exit(store, 'a', lambda *a: events.append(a))
        assert store.get('a')['state'] == 'stopped' and len(events) == 2
    finally:
        if proc.poll() is None:
            proc.terminate(); proc.wait()


def test_unreadable_observed_process_is_not_exit(switched, monkeypatch):
    store, _ = switched
    cli._heal_live_agent_states(store, 'local')
    monkeypatch.setattr(cli, '_live_tool_identity', lambda *a: None)
    def denied(*a, **kw):
        raise PermissionError(errno.EACCES, 'not readable')
    monkeypatch.setattr(monitor, 'open', denied, raising=False)
    assert not monitor._consume_custom_launch_exit(store, 'a', lambda *a: pytest.fail('false exit'))
    assert store.get('a')['status'] == 'alive'


def test_new_launch_cannot_be_stopped_by_old_observation(switched, monkeypatch):
    store, _ = switched
    cli._heal_live_agent_states(store, 'local')
    def raced(*a):
        store.update('a', launch_id='new', runtime={})
        return None
    monkeypatch.setattr(cli, '_live_tool_identity', raced)
    def gone(*a, **kw):
        raise FileNotFoundError()
    monkeypatch.setattr(monitor, 'open', gone, raising=False)
    assert not monitor._consume_custom_launch_exit(store, 'a', lambda *a: pytest.fail('stale exit'))
    assert store.get('a')['launch_id'] == 'new' and store.get('a')['status'] == 'alive'


def test_monitor_reloads_config_without_dropping_pid(tmp_path, monkeypatch):
    store = AgentStore(str(tmp_path / 'agents.json'))
    store.save({'id': 'a', 'status': 'alive', 'launch_id': 'one', 'task': {'tool': 'devin'}})
    config = AdapterConfig({'adapter': {'name': 'claude'}, 'launch': {'command': ['claude']}})
    monkeypatch.setattr(monitor, 'OwnerMessageRelay', lambda *a: None)
    monkeypatch.setattr(monitor.signal, 'signal', lambda *a: None)
    pidfile = tmp_path / 'monitor.pid'
    result = monitor.run_monitor_loop('cam-a', 'a', config, store, pid_path=str(pidfile),
                                      expected_tool='claude')
    assert result == 'tool_changed' and pidfile.read_text() == str(os.getpid())


@pytest.mark.skipif(not shutil.which('tmux'), reason='requires tmux')
def test_real_retained_tmux_reconciles_changed_tool(tmp_path, monkeypatch):
    socket = str(tmp_path / 'tmux.sock')
    tmux = [shutil.which('tmux'), '-S', socket]
    tool = tmp_path / 'devin'
    finish = tmp_path / 'finish'
    tool.write_text('import os,time\n'
                    'print("❭ Ask Devin to build features, fix bugs, or work on your…",flush=True)\n'
                    'while not os.path.exists(%r): time.sleep(.05)\n' % str(finish))
    monkeypatch.setattr(transport, '_find_tmux_socket', lambda session: socket)
    monkeypatch.setattr(transport, '_tmux_bin_for_session', lambda session: tmux[0])
    store = AgentStore(str(tmp_path / 'agents.json'))
    store.save({'id': 'a', 'hostname': 'local', 'status': 'dead', 'state': 'stopped',
                'tmux_session': 'cam-a', 'task': {'tool': 'claude'}, 'launch_id': 'original'})
    store.save({'id': 'untouched', 'hostname': 'remote', 'status': 'dead'})
    untouched = store.get('untouched')
    try:
        subprocess.check_call(tmux + ['-f', '/dev/null', 'new-session', '-d', '-x', '64',
                                     '-y', '24', '-s', 'cam-a', '/bin/sh'])
        command = '%s %s' % (shlex.quote(sys.executable), shlex.quote(str(tool)))
        subprocess.check_call(tmux + ['send-keys', '-t', 'cam-a:0.0', '-l', command])
        subprocess.check_call(tmux + ['send-keys', '-t', 'cam-a:0.0', 'Enter'])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            found = cli._find_live_agent_tool(store.get('a'))
            if found and found[0] == 'devin':
                break
            time.sleep(.05)
        assert found and found[0] == 'devin'
        assert cli._heal_live_agent_states(store, 'local') == ['a']
        record = store.get('a')
        assert (record['status'], record['state'], record['task']['tool']) == ('alive', 'idle', 'devin')
        assert record['runtime']['observed_tool']['pid'] == found[1][0]
        assert not monitor._consume_custom_launch_exit(store, 'a', lambda *a: None)
        assert store.get('untouched') == untouched
        finish.touch()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if monitor._consume_custom_launch_exit(store, 'a', lambda *a: None):
                break
            time.sleep(.05)
        assert store.get('a')['state'] == 'stopped'
        subprocess.check_call(tmux + ['has-session', '-t', 'cam-a'])
    finally:
        subprocess.run(tmux + ['kill-server'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
