"""Actual Python CLI state handed to native camc; private tools and namespaces."""
import json
import os
from pathlib import Path
import subprocess
import sys


def session_type(fixture):
    class SourceSession(fixture.Session):
        def tmux(self, agent, *args):
            record = self.record(agent)
            sock = record.get('tmux_socket') or record.get('runtime', {}).get('tmux', {}).get('socket')
            assert sock and Path(sock).is_socket()
            return subprocess.run([str(fixture.SITE / 'host-tmux'), '-u', '-S', sock] + list(args),
                env=self.env(), capture_output=True, check=True)
    return SourceSession


def source(session, fixture, *args):
    env = session.env()
    env['PYTHONPATH'] = fixture.SOURCE
    return subprocess.run([sys.executable, '-B', '-m', 'camc_pkg'] + list(args),
                          env=env, capture_output=True, timeout=25)


def start_source(session, fixture, manual=False):
    result = source(session, fixture, 'run', '--tool', session.tool,
        '--path', str(session.home), '--name', 'Actual Python ' + session.tool,
        '--tool-dir', str(session.home / 'bin'),
        '--tool-env', 'HOME=' + str(session.home),
        '--tool-env', 'PATH=' + session.env()['PATH'],
        '--tool-env', 'FIXTURE_VALUE=literal value', '--tag', 'transition',
        '--no-default-api', '--tool-launcher', 'manual' if manual else 'none',
        'LEGACY_TASK 中文')
    assert result.returncode == 0, (result.stdout, result.stderr)
    record = session.records()[-1]
    session.ids.append(record['id'])
    return record['id']


def source_binders(session, fixture, record):
    """Find only this fixture's actual Python helper, with its full arguments."""
    argv = [sys.executable, '-m', 'camc_pkg', '_bind_codex_session', record['id'],
            record['tmux_session'], str(session.home), record['started_at']]
    found = {}
    for pid, birth in fixture.private_processes(session.home.parent).items():
        try:
            raw = Path('/proc/%d/cmdline' % pid).read_bytes().rstrip(b'\0')
            if raw.split(b'\0') == [os.fsencode(arg) for arg in argv]:
                found[pid] = birth
        except FileNotFoundError:
            pass
    return found


def pending(root, fixture):
    fixture.site('self')
    for tool in ('claude', 'codex'):
        with session_type(fixture)(root / tool, tool) as session:
            agent = start_source(session, fixture, manual=True)
            fixture.until(lambda: session.record(agent).get('runtime', {}).get('manual_launcher') == 'waiting')
            session.empty(agent)
            before = session.record(agent)
            pending = session.home / ('.cam/pids/' + agent + '.launch.json')
            old = json.loads(pending.read_bytes())
            assert old['_launch_id'] == before['launch_id'] and 'options' not in old
            panes = session.panes(agent)
            session.checked('launcher', '--agent', agent)
            after = session.wait(agent, lambda r: r.get('phase') == 'started')
            assert after['launch_id'] == before['launch_id'] and session.panes(agent) == panes
            assert after['runtime']['engine'] == 'cam-core/1' and not pending.exists()
            assert len(session.starts()) == 1 and 'LEGACY_TASK 中文' in session.starts()[0]['argv']
            duplicate = source(session, fixture, '_launch_worker', agent)
            assert duplicate.returncode != 0 and len(session.starts()) == 1
            assert session.record(agent)['status'] == 'alive'


def monitors(root, fixture):
    fixture.site('self')
    for tool in ('claude', 'codex'):
        with session_type(fixture)(root / tool, tool) as session:
            agent = start_source(session, fixture)
            before = session.wait(agent, lambda r: r.get('phase') == 'started' and r.get('pid'))
            old_pid = before['pid']
            binders = (fixture.until(lambda: source_binders(session, fixture, before))
                       if tool == 'codex' else {})
            proc = Path('/proc/%d/cmdline' % old_pid).read_bytes()
            assert b'camc_pkg' in proc and b'_monitor' in proc
            tool_pid = session.starts()[0]['pid']
            panes = session.panes(agent)
            session.checked('heal', '--restart')
            after = session.wait(agent, lambda r: r.get('pid') and r['pid'] != old_pid)
            assert not fixture.live(old_pid) and fixture.live(tool_pid)
            assert session.panes(agent) == panes and len(session.starts()) == 1
            assert after['launch_id'] == before['launch_id'] and after['status'] == 'alive'
            # Old consumers must still be able to inspect native monitor state.
            info = source(session, fixture, '--json', 'status', agent)
            assert info.returncode == 0, (info.stdout, info.stderr)
            assert json.loads(info.stdout)['status'] == 'alive'
            session.checked('reboot', agent, '--tool-launcher', 'none')
            ready = session.wait(agent, lambda r: r.get('phase') == 'started')
            assert ready['launch_id'] != before['launch_id'] and len(session.starts()) == 2
            assert not fixture.live(tool_pid)
            if binders:
                # The original Python helper polls for 120 * 250ms even after
                # its generation was replaced. Let that bounded helper finish;
                # do not weaken Session.close's six-second native cleanup gate.
                fixture.until(lambda: all(fixture.private_processes(session.home.parent).get(pid)
                                          != birth for pid, birth in binders.items()), 35)
                current = session.record(agent)
                assert current['launch_id'] == ready['launch_id']
                assert current['phase'] == 'started' and current['status'] == 'alive'


def run(root, mode, fixture):
    {'transition-pending': pending, 'transition-monitors': monitors}[mode](root, fixture)
