"""Real isolated Cron/Advisor processes. Never use the user's Home or services."""
import http.server
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest import mock

from advisor_test_support import ADVISOR_SOURCE, CAMC_SOURCE, ENTRY, HELPER
from advisor import core as health
from advisor.adapters import camc as camc_adapter
from advisor import service

ROOT = Path(__file__).resolve().parents[1]
SOURCE = CAMC_SOURCE



class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cam-advisor-service-')
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = dict(os.environ, HOME=str(self.home), TMPDIR=str(self.home / 'tmp'),
                        PYTHONPATH=str(ADVISOR_SOURCE))
        (self.home / 'tmp').mkdir(mode=0o700)
        (self.home / '.cam').mkdir(mode=0o700)
        (self.home / '.cam/agents.json').write_text('[]')
        (self.home / '.cam/agents.json').chmod(0o600)
        # Only this private CLI can be started by the private scheduler.
        cli = self.home / '.cam/camc'
        cli.write_text('''#!%s
import sys,time
sys.path.insert(0, %r)
from camc_pkg import cron
if len(sys.argv)>2 and sys.argv[1]=='_cron_scheduler':
    sleep=time.sleep
    cron.time.sleep=lambda unused: sleep(.12)
    sys.exit(cron.run_cron_scheduler(sys.argv[2]))
if sys.argv[1:]==['cron','tick']:
    sys.exit(0)
sys.exit(2)
''' % (sys.executable, str(SOURCE)))
        cli.chmod(0o700)
        self.file = self.home / 'config.json'
        self.data = dict(enabled=True, adapter='camc',
                         camc=dict(sdk_root=str(SOURCE), cron_watchdog=True), home=str(self.home), report_dir=str(self.home / 'reports'),
                         interval_seconds=300, model=None, service=dict(heartbeat_seconds=.1,
                         stale_seconds=2, repair_grace_seconds=.2,
                         restart_window_seconds=20, max_restarts=5))
        self.write()
        self.cfg = health.config(str(self.file))
        self.runtime = self.home / ('tmp/camc-%s/cron' % os.getuid())
        self.addCleanup(self.cleanup_processes)

    def write(self):
        self.file.write_text(json.dumps(self.data))
        self.file.chmod(0o600)

    def call(self, flag, timeout=8):
        result = subprocess.run([sys.executable, str(ENTRY), '--config', str(self.file), flag],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=timeout)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def until(self, check, timeout=10):
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            try:
                last = check()
                if last:
                    return last
            except (OSError, ValueError, KeyError):
                pass
            time.sleep(.04)
        self.fail('condition timed out; last=%r' % last)

    def start(self, wait_report=True):
        result = self.call('--start')
        self.assertIn(result['status'], ('starting', 'running'))
        self.until(lambda: service.request(self.cfg, 'status')['cron']['status'] == 'running')
        if wait_report:
            self.until(lambda: (self.home / 'reports/report.json').exists())
        return health.object_file(service.path(self.cfg, 'service.json'))

    def cron(self):
        return json.loads((self.runtime / 'state.json').read_text())

    def cleanup_processes(self):
        # Stop intent first prevents the peer from reviving a test process.
        try:
            with service.locked(self.cfg, 'control.lock') as held:
                if held:
                    control = service.record(self.cfg, 'control.json')
                    control['desired'] = 'stopped'
                    health.save(service.path(self.cfg, 'control.json'), control)
            state = service.record(self.cfg, 'service.json')
            if service.matches(state):
                os.kill(state['pid'], signal.SIGCONT)
                service.stop_verified(state)
            service.stop_cycle(state)
        except (OSError, ValueError):
            pass
        try:
            cron = self.cron()
            proc = service.identity(cron['pid'])
            if proc and cron['generation'] in proc['args'] and '_cron_scheduler' in proc['args']:
                os.kill(cron['pid'], signal.SIGKILL)
        except (OSError, ValueError, KeyError):
            pass
        shutil.rmtree(service.root(self.cfg), ignore_errors=True)
        try:
            os.unlink(health.lock_path(self.cfg))
        except FileNotFoundError:
            pass

    def test_sleep_wake_and_repeat_start_keep_one_identity(self):
        state = self.start()
        pid = state['pid']
        report = self.home / 'reports/report.json'
        observed = json.loads(report.read_text())['observed_at']
        time.sleep(.3)
        self.assertEqual(observed, json.loads(report.read_text())['observed_at'])
        self.assertEqual(pid, self.call('--start')['pid'])
        begin = time.monotonic()
        self.assertEqual('accepted', self.call('--wake')['status'])
        self.assertLess(time.monotonic() - begin, 1)
        self.until(lambda: json.loads(report.read_text())['observed_at'] > observed)
        self.assertEqual(pid, self.call('--status')['pid'])

    def test_advisor_recovers_dead_cron(self):
        self.start()
        old = self.cron()
        os.kill(old['pid'], signal.SIGKILL)
        new = self.until(lambda: self.cron() if self.cron()['pid'] != old['pid'] else None)
        self.assertNotEqual(old['generation'], new['generation'])
        self.until(lambda: self.cron().get('advisor_watchdog') == 1)

    def test_cron_recovers_dead_advisor_and_keeps_checkpoints(self):
        old = self.start()
        checkpoint = (self.home / 'reports/state.json').read_bytes()
        os.kill(old['pid'], signal.SIGKILL)
        new = self.until(lambda: service.request(self.cfg, 'status')
                         if service.record(self.cfg, 'service.json').get('pid') != old['pid'] else None)
        self.assertNotEqual(old['generation'], new['generation'])
        self.assertTrue(checkpoint)
        self.assertTrue((self.home / 'reports/state.json').exists())

    def test_cron_recovers_frozen_advisor_after_grace(self):
        old = self.start()
        os.kill(old['pid'], signal.SIGSTOP)
        new = self.until(lambda: service.request(self.cfg, 'status')
                         if service.record(self.cfg, 'service.json').get('pid') != old['pid'] else None)
        self.assertNotEqual(old['pid'], new['pid'])

    def test_advisor_recovers_frozen_cron_after_grace(self):
        self.start()
        old = self.cron()
        os.kill(old['pid'], signal.SIGSTOP)
        new = self.until(lambda: self.cron() if self.cron()['pid'] != old['pid'] else None,
                         timeout=12)
        self.assertNotEqual(old['generation'], new['generation'])

    def test_concurrent_starts_do_not_create_multiple_instances(self):
        commands = [[sys.executable, str(ENTRY), '--config', str(self.file), '--start']] * 5
        children = [subprocess.Popen(cmd, env=self.env, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE) for cmd in commands]
        results = []
        for child in children:
            out, err = child.communicate(timeout=8)
            self.assertEqual(0, child.returncode, err)
            results.append(json.loads(out.decode()))
        self.assertEqual(1, sum(r['status'] == 'starting' for r in results))
        self.until(lambda: service.request(self.cfg, 'status')['cron']['status'] == 'running')

    def test_invalid_wake_frame_does_not_kill_service(self):
        self.start()
        for frame in (b'[]\n', b'{"op":"exec","shell":"false"}\n', b'x' * 1025):
            with socket.socket(socket.AF_UNIX) as conn:
                conn.settimeout(1)
                conn.connect(service.path(self.cfg, 'wake.sock'))
                conn.sendall(frame)
                self.assertEqual(b'', conn.recv(100))
        self.assertEqual('running', service.request(self.cfg, 'status')['status'])

    def test_slash_cli_check_waits_for_new_report(self):
        self.start()
        old = json.loads((self.home / 'reports/report.json').read_text())['observed_at']
        helper = HELPER
        result = subprocess.run([sys.executable, str(helper), 'check', '--config', str(self.file),
            '--json', '--timeout', '5'], env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=7)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual('completed', report['status'])
        self.assertGreater(report['observed_at'], old)

    def test_slash_cli_timeout_is_unknown_and_does_not_wake_again(self):
        state = self.start()
        # Freeze the service; its socket still accepts the small wake frame,
        # but acceptance itself must not be reported as a completed review.
        os.kill(state['pid'], signal.SIGSTOP)
        helper = HELPER
        result = subprocess.run([sys.executable, str(helper), 'check', '--config', str(self.file),
            '--json', '--timeout', '.1'], env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=3)
        self.assertEqual(1, result.returncode)
        value = json.loads(result.stdout)
        self.assertEqual('timeout', value['status'])
        self.assertEqual('unknown', value['outcome'])
        os.kill(state['pid'], signal.SIGCONT)

    def test_stop_intent_and_disabled_config_prevent_resurrection(self):
        old = self.start()
        self.assertEqual('stopped', self.call('--stop')['status'])
        time.sleep(.5)
        self.assertFalse(service.matches(old))
        self.assertEqual('stopped', self.call('--ensure')['status'])
        self.assertEqual('stopped', self.call('--status')['status'])
        self.data['enabled'] = False
        self.write()
        self.assertEqual('disabled', self.call('--start')['status'])

    def test_disabling_running_config_exits_without_revival(self):
        old = self.start()
        self.data['enabled'] = False
        self.write()
        self.until(lambda: not service.matches(old))
        self.assertEqual('stopped', self.call('--ensure')['status'])

    def test_broken_config_is_visible_and_does_not_break_heartbeat(self):
        old = self.start()
        self.file.write_text('{bad')
        fresh = self.until(lambda: service.request(self.cfg, 'status')
                           if service.request(self.cfg, 'status').get('config_error') else None)
        self.assertGreater(fresh['heartbeat'], old['heartbeat'])
        self.write()
        self.until(lambda: 'config_error' not in service.request(self.cfg, 'status'))

    def test_stop_cron_in_config_is_respected(self):
        self.start()
        cron = self.cron()
        config = self.home / '.cam/cron/config.json'
        config.parent.mkdir(exist_ok=True)
        config.write_text('{"enabled":false}')
        os.kill(cron['pid'], signal.SIGKILL)
        self.until(lambda: service.request(self.cfg, 'status')['cron']['status'] == 'disabled')
        time.sleep(.4)
        self.assertEqual(cron['pid'], self.cron()['pid'])

    def test_busy_sdk_does_not_block_heartbeat_or_cron_recovery(self):
        node = os.environ.get('CAM_HEALTH_TEST_NODE', '/opt/cam/shared/tools/node/latest/bin/node')
        sdk = os.environ.get('CAM_HEALTH_TEST_SDK',
            '/opt/cam/shared/tools/pi/v1.6.0/lib/node_modules/@earendil-works/pi-coding-agent')
        if not Path(node).exists() or not Path(sdk).exists():
            self.skipTest('explicit compatible Node/Pi test SDK unavailable')
        entered = threading.Event()
        release = threading.Event()
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(handler):
                handler.rfile.read(int(handler.headers['Content-Length']))
                entered.set()
                release.wait(6)
                try:
                    handler.send_response(503)
                    handler.end_headers()
                except OSError:
                    pass
            def log_message(self, *args):
                pass
        srv = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=srv.serve_forever)
        thread.start()
        try:
            rules = self.home / 'prompt.md'
            rules.write_text('Explain the supplied findings only.')
            rules.chmod(0o600)
            self.data.update(prompt_file=str(rules), model_timeout_seconds=6,
                model=dict(node=node, sdk_dir=sdk, id='fixture', api='openai-completions',
                           base_url='http://127.0.0.1:%d/v1' % srv.server_port,
                           context_window=32768, keyless=True))
            self.write()
            old = self.start(wait_report=False)
            self.assertTrue(entered.wait(8), 'real SDK did not call loopback provider: ' +
                            repr(service.record(self.cfg, 'service.json')))
            cron = self.cron()
            os.kill(cron['pid'], signal.SIGKILL)
            self.until(lambda: self.cron()['pid'] != cron['pid'], timeout=3)
            result = service.request(self.cfg, 'status')
            self.assertGreater(result['heartbeat'], old['heartbeat'])
            self.assertEqual(old['pid'], result['pid'])
            self.assertEqual('running', result['cycle'])
            # Repeated wake-ups are a single pending bit, not a message backlog.
            for unused in range(10):
                self.assertTrue(service.request(self.cfg, 'wake')['coalesced'])
            self.call('--stop')
        finally:
            release.set()
            srv.shutdown()
            srv.server_close()
            thread.join()

    def test_restart_budget_and_backoff_are_bounded(self):
        opts = dict(service.DEFAULTS, max_restarts=2)
        state = {}
        self.assertTrue(service.attempt(state, 'peer', opts, 100))
        self.assertFalse(service.attempt(state, 'peer', opts, 101))
        self.assertTrue(service.attempt(state, 'peer', opts, 103))
        self.assertFalse(service.attempt(state, 'peer', opts, 200))
        self.assertTrue(service.attempt(state, 'peer', opts, 500))

    def test_reused_pid_is_not_terminated(self):
        state = dict(pid=os.getpid(), start='wrong', generation='wrong')
        with mock.patch.object(service.os, 'kill') as kill:
            service.stop_verified(state)
            kill.assert_not_called()

    def test_service_settings_fail_closed(self):
        for raw in ({'heartbeat_seconds': float('nan')}, {'max_restarts': 1.5},
                    {'heartbeat_seconds': 10, 'stale_seconds': 1}, {'shell': 'anything'}):
            with self.assertRaises(ValueError):
                service.settings(dict(service=raw))

    def test_cron_needs_no_advisor_import_and_missing_external_entry_is_harmless(self):
        # Execute only in this disposable Home, with no Advisor on PYTHONPATH.
        script = """import importlib.abc,json,os,sys
sys.path.insert(0, sys.argv[1])
class NoAdvisor(importlib.abc.MetaPathFinder):
 def find_spec(self, fullname, path=None, target=None):
  if fullname == 'advisor' or fullname.startswith('advisor.'):
   raise AssertionError('CAMC imported Advisor')
sys.meta_path.insert(0, NoAdvisor())
from camc_pkg import cron
cron._advisor_watchdog()
assert not os.path.exists(cron._cron_runtime_dir())
cron._ensure_runtime_dir()
card=dict(host=cron._socket.gethostname(), home=os.path.realpath(os.path.expanduser('~')),
          python=sys.executable, entry='/nonexistent/advisor/adv', config=sys.argv[2])
filename=os.path.join(cron._cron_runtime_dir(), 'advisor.json')
with open(filename, 'w') as f: json.dump(card, f)
os.chmod(filename, 0o600)
cron._advisor_watchdog()
print('ok')
"""
        result = subprocess.run([sys.executable, '-I', '-c', script, str(SOURCE), str(self.file)],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=5)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual('ok', result.stdout.strip())

    @unittest.skipUnless(os.environ.get('CAM_HEALTH_TEST_CRON_ARTIFACT'),
                         'set CAM_HEALTH_TEST_CRON_ARTIFACT for standalone integration')
    def test_actual_standalone_cron_restores_packaged_advisor(self):
        old = self.start()
        os.kill(old['pid'], signal.SIGKILL)
        os.kill(self.cron()['pid'], signal.SIGKILL)
        # Keep the persisted restart budget; wait out the initial startup backoff.
        time.sleep(2.1)
        artifact = Path(os.environ['CAM_HEALTH_TEST_CRON_ARTIFACT']).resolve()
        shutil.copyfile(str(artifact), str(self.home / '.cam/camc'))
        generation = uuid.uuid4().hex
        health.save(str(self.runtime / 'state.json'), dict(generation=generation, pid=None))
        child = subprocess.Popen([sys.executable, str(artifact), '_cron_scheduler', generation],
            env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            new = self.until(lambda: service.request(self.cfg, 'status')
                             if service.record(self.cfg, 'service.json').get('pid') != old['pid'] else None)
            self.assertNotEqual(old['generation'], new['generation'])
            self.until(lambda: service.request(self.cfg, 'status')['cron']['status'] == 'running')
            self.assertEqual(child.pid, self.cron()['pid'])
        finally:
            self.cleanup_processes()
            child.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
