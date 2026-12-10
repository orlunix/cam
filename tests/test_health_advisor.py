"""Isolated health worker faults; no user agents, LSF jobs, or real API keys."""
import contextlib
import fcntl
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from advisor_test_support import ADVISOR_SOURCE, CAMC_SOURCE, ENTRY, HELPER
from advisor import core as health
from advisor.adapters import camc as camc_adapter

ROOT = Path(__file__).resolve().parents[1]


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cam-health-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cam = self.root / '.cam'
        for folder in ('pids', 'logs', 'server'):
            (self.cam / folder).mkdir(parents=True, exist_ok=True)
        self.cfg = dict(health.DEFAULTS, home=str(self.root), report_dir=str(self.root / 'reports'), enabled=True)
        def cleanup_lock():
            try:
                os.unlink(health.lock_path(self.cfg))
            except FileNotFoundError:
                pass
        self.addCleanup(cleanup_lock)
        self.record = dict(id='aabb0011', launch_id='launch1', hostname=socket.gethostname(),
                           status='alive', state='idle', phase='started', pid=123,
                           task=dict(tool='claude'), tmux_session='cam-aabb0011')
        self.write(self.cam / 'agents.json', [self.record])
        self.prompt = self.root / 'rules.md'
        self.prompt.write_text('Explain only the supplied health facts.')
        self.prompt.chmod(0o600)
        self.cfg['prompt_file'] = str(self.prompt)

    def write(self, path, value):
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def collector(self, record=None, proc=None, **extra):
        cfg = dict(self.cfg, **extra)
        c = camc_adapter.Collector(cfg, proc=proc or {}, now=time.time())
        if record is not None:
            c.agent(record)
        return c

    def snapshot(self, findings=None):
        return dict(schema='cam-health/1', host=socket.gethostname(), agents=[{'id': 'aabb0011'}],
                    findings=[] if findings is None else findings, coverage={})

    def test_scope_unknown_owner_and_foreign_host(self):
        self.write(self.cam / 'agents.json', [dict(self.record, hostname='other.example'),
                                            dict(self.record, hostname=None),
                                            dict(self.record, id='excluded')])
        data = self.collector(exclude=['excluded']).collect()
        self.assertEqual([], data['agents'])
        self.assertEqual(1, data['coverage']['unknown_owner'])
        self.assertEqual(1, data['coverage']['excluded'])

    def test_fqdn_domains_do_not_alias(self):
        self.assertTrue(health.same_host('foo', 'foo.example'))
        self.assertFalse(health.same_host('foo.a', 'foo.b'))

    def test_stopped_killed_are_not_faults_and_failed_is(self):
        for state in ('stopped', 'killed', 'failed'):
            c = self.collector(dict(self.record, status='dead', state=state))
            self.assertEqual(state == 'failed', bool(c.findings))

    def test_monitor_wrong_pid_generation_and_zombie(self):
        for args in (['_monitor', 'different'], ['_monitor', 'aabb0011-extra'], ['sleep', '60']):
            c = self.collector(self.record, {123: dict(args=args, start=time.time(), generation='10', parent=1)})
            self.assertIn('monitor_missing_or_wrong_generation', [f['code'] for f in c.findings])
        rec = dict(self.record, started_at='2026-11-28T00:00:00Z')
        c = self.collector(rec, {123: dict(args=['_monitor', rec['id']], start=0, generation='1', parent=1)})
        self.assertIn('monitor_missing_or_wrong_generation', [f['code'] for f in c.findings])

    def test_idle_not_classified_hung_and_monitor_stale_separate(self):
        log = self.cam / 'logs/monitor-aabb0011.log'
        log.write_text('sensitive output never read')
        os.utime(str(log), (1, 1))
        c = self.collector(self.record, {123: dict(args=['camc', '_monitor', 'aabb0011'],
                                                start=time.time(), generation='5', parent=1)})
        codes = [f['code'] for f in c.findings]
        self.assertIn('monitor_progress_stale', codes)
        self.assertFalse(any('hung' in code for code in codes))

    def test_startup_timeout(self):
        c = self.collector(dict(self.record, phase='initializing', started_at='2000-01-01T00:00:00Z'))
        self.assertIn('startup_timeout', [f['code'] for f in c.findings])

    def test_exit_receipt_generation_is_read_only(self):
        stale = self.cam / 'pids/aabb0011.old.tool-exit'
        stale.write_text('134')
        self.assertNotIn('tool_exited_registry_alive', [f['code'] for f in self.collector(self.record).findings])
        receipt = self.cam / 'pids/aabb0011.launch1.tool-exit'
        receipt.write_text('134')
        receipt.chmod(0o600)
        c = self.collector(self.record)
        self.assertIn('tool_exited_registry_alive', [f['code'] for f in c.findings])
        self.assertEqual('134', receipt.read_text())

    def test_record_secrets_not_collected(self):
        rec = dict(self.record, runtime={'custom_launch': {'tool_env': ['SECRET=private-key']}})
        self.write(self.cam / 'agents.json', [rec])
        data = self.collector().collect()
        self.assertNotIn('private-key', json.dumps(data))
        self.assertEqual('launch1', data['findings'][-1].get('launch_id') or 'launch1')

    def test_registry_failure_is_explicit(self):
        (self.cam / 'agents.json').write_text('{broken')
        self.assertIn('registry/unreadable', [f['id'] for f in self.collector().collect()['findings']])

    def test_incomplete_coverage_is_explicit(self):
        self.write(self.cam / 'agents.json', [dict(self.record, id='x%d' % i) for i in range(3)])
        data = self.collector(max_agents=1).collect()
        self.assertEqual(2, data['coverage']['skipped'])

    def test_file_fifo_symlink_and_unsafe_permissions(self):
        path = self.root / 'bad'
        os.mkfifo(str(path))
        with self.assertRaises(ValueError):
            health.read(str(path))
        path.unlink()
        path.symlink_to(self.prompt)
        with self.assertRaises(OSError):
            health.read(str(path))
        path.unlink()
        path.write_text('{}')
        path.chmod(0o666)
        with self.assertRaises(ValueError):
            health.read(str(path))

    def test_config_rejects_invalid_and_excessive_budgets(self):
        path = self.root / 'config.json'
        for data in ({'max_agents': 1.5}, {'cycle_seconds': 10000}, {'probe_seconds': float('nan')},
                     {'shell': 'rm -rf /'}, {'enabled': 'yes'}, {'exclude': '*'}):
            self.write(path, data)
            with self.assertRaises(ValueError):
                health.config(str(path))

    @contextlib.contextmanager
    def server(self, status=None, stall=False):
        class Handler(socketserver.StreamRequestHandler):
            def handle(handler):
                handler.rfile.readline()
                if stall:
                    time.sleep(.3)
                    return
                handler.wfile.write(b'{"type":"hello","version":1}\n')
                handler.wfile.flush()
                handler.server.requests.append(json.loads(handler.rfile.readline()))
                handler.wfile.write(json.dumps(status or {'type': 'status', 'backend': False}).encode() + b'\n')
        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True
        srv = Server(str(self.root / 'test.sock'), Handler)
        srv.requests = []
        thread = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        try:
            yield srv
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join()

    def test_real_unix_peer_and_completed_history_not_queue(self):
        with self.server({'type': 'status', 'backend': False, 'storage': {
                'active_messages': 0, 'max_messages': 100, 'retained_bytes': 10**10,
                'queues': [{'state': 'completed', 'count': 9999999}]}}) as srv:
            c = self.collector(proc=camc_adapter.processes(), server_socket=srv.server_address)
            result = c.server()
            self.assertEqual('responsive', result['status'])
            self.assertEqual(os.getpid(), result['pid'])
            self.assertFalse(c.findings)
            self.assertEqual([{'type': 'inspect'}], srv.requests)

    def test_server_worker_missing_and_active_queue_pressure(self):
        with self.server({'type': 'status', 'backend': True, 'storage': {
                'active_messages': 90, 'max_messages': 100}}) as srv:
            c = self.collector(server_socket=srv.server_address)
            c.server()
            self.assertEqual({'sdk_worker_missing', 'queue_pressure', 'process_identity_unknown'},
                             set(f['code'] for f in c.findings))

    def test_server_timeout_does_not_mark_remote_agent_dead(self):
        with self.server(stall=True) as srv:
            start = time.monotonic()
            c = self.collector(server_socket=srv.server_address, probe_seconds=.08)
            data = c.collect()
            self.assertLess(time.monotonic() - start, .25)
            self.assertEqual('unknown', data['server']['status'])
            self.assertEqual('alive', data['agents'][0]['status'])

    def test_tcp_disabled_without_listener_does_not_warn(self):
        c = self.collector()
        self.assertEqual({'status': 'disabled'}, c.tcp())
        self.assertFalse(c.findings)

    def test_initializing_monitor_has_startup_grace(self):
        stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        c = self.collector(dict(self.record, phase='initializing', started_at=stamp, pid=None))
        self.assertNotIn('monitor_missing_or_wrong_generation', [f['code'] for f in c.findings])

    def test_real_cli_survives_server_exit_without_mutating_registry(self):
        conf = self.root / 'config.json'
        script = str(ENTRY)
        before = (self.cam / 'agents.json').read_bytes()
        with self.server() as srv:
            self.write(conf, dict(enabled=True, home=str(self.root), report_dir=self.cfg['report_dir'],
                                  server_socket=srv.server_address, adapter='camc',
                                  camc=dict(sdk_root=str(CAMC_SOURCE))))
            first = subprocess.check_output([sys.executable, script, '--once', '--config', str(conf)], timeout=5)
            self.assertEqual('ready', json.loads(first)['status'])
            self.assertEqual('responsive', json.loads((self.root / 'reports/snapshot.json').read_text())['server']['status'])
        state_path = self.root / 'reports/state.json'
        state = json.loads(state_path.read_text())
        state['last_completed'] = 1
        self.write(state_path, state)
        second = subprocess.check_output([sys.executable, script, '--once', '--config', str(conf)], timeout=5)
        self.assertEqual('ready', json.loads(second)['status'])
        report = json.loads((self.root / 'reports/report.json').read_text())
        self.assertIn('server/unreachable', report['changed'])
        self.assertEqual(before, (self.cam / 'agents.json').read_bytes())

    def test_disabled_check_needs_no_existing_checkpoint(self):
        conf = self.root / 'config.json'
        self.write(conf, dict(enabled=False, report_dir=self.cfg['report_dir']))
        with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink):
            self.assertEqual(0, health.main(['--config', str(conf), '--check']))

    def test_dedup_restart_prompt_reload_recovery(self):
        calls = []
        self.cfg.update(model={'id': 'configured'}, interval_seconds=1)
        fault = [health.finding('aabb0011', 'startup_timeout')]
        def review(cfg, payload):
            calls.append(payload)
            return {'assessment': {'summary': 'check', 'findings': []}, 'sdk_version': 'fixture'}
        first = health.run(self.cfg, lambda: self.snapshot(fault), review, now=10000)
        self.assertEqual('ok', first['model'])
        health.run(self.cfg, lambda: self.snapshot(fault), review, now=10002)
        self.assertEqual(1, len(calls))
        self.prompt.write_text('A changed rule')
        health.run(self.cfg, lambda: self.snapshot(fault), review, now=10004)
        self.assertEqual(2, len(calls))
        fixed = health.run(self.cfg, lambda: self.snapshot(), review, now=10006)
        self.assertEqual(1, fixed['recovered'])
        self.assertEqual(2, len(calls))
        self.assertEqual(0o600, (self.root / 'reports/report.json').stat().st_mode & 0o777)

    def test_model_failure_backoff_budget_and_rollover(self):
        self.cfg.update(model={'id': 'configured'}, interval_seconds=1, retry_seconds=2, max_calls_per_day=1)
        def fail(cfg, payload):
            raise ValueError('secret-api-response')
        collect = lambda: self.snapshot([health.finding('server', 'unreachable')])
        first = health.run(self.cfg, collect, fail, now=10000)
        self.assertEqual('error', first['model'])
        second = health.run(self.cfg, collect, fail, now=10003)
        self.assertEqual('budget_exhausted', second['model'])
        third = health.run(self.cfg, collect, fail, now=100000)
        self.assertEqual('error', third['model'])
        self.assertNotIn('secret-api-response', (self.root / 'reports/report.json').read_text())

    def test_backoff_keeps_degraded_and_budget_survives_bad_checkpoint(self):
        self.cfg.update(model={'id': 'configured'}, interval_seconds=1)
        fault = lambda: self.snapshot([health.finding('server', 'unreachable')])
        def fail(cfg, payload):
            raise TimeoutError('offline')
        health.run(self.cfg, fault, fail, now=10000)
        self.assertEqual('degraded', health.run(self.cfg, fault, fail, now=10002)['status'])
        for invalid in ('broken', '[]'):
            (self.root / 'reports/state.json').write_text(invalid)
            with self.assertRaises(ValueError):
                health.run(self.cfg, fault, fail, now=11000)

    def test_incomplete_scan_does_not_report_false_recovery(self):
        health.run(self.cfg, lambda: self.snapshot([health.finding('lost', 'monitor_missing')]), now=10000)
        result = health.run(self.cfg, lambda: self.snapshot(), now=11000)
        self.assertEqual(0, result['recovered'])
        self.assertEqual(1, result['findings'])

    def test_model_input_budget_and_no_model_on_healthy(self):
        self.cfg.update(model={'id': 'configured'}, interval_seconds=1, max_input_bytes=10)
        review = mock.Mock()
        health.run(self.cfg, lambda: self.snapshot(), review, now=10000)
        review.assert_not_called()
        result = health.run(self.cfg, lambda: self.snapshot([health.finding('server', 'down')]), review, now=10002)
        self.assertEqual('error', result['model'])
        review.assert_not_called()

    def test_single_instance_across_config_paths(self):
        lock_dir = os.path.dirname(health.lock_path(self.cfg))
        health.private_dir(lock_dir)
        with open(health.lock_path(self.cfg), 'a') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            self.assertEqual({'status': 'busy'}, health.run(self.cfg))

    def test_disabled_does_not_inspect(self):
        cfg = dict(self.cfg, enabled=False)
        collect = mock.Mock(side_effect=AssertionError('must not collect'))
        self.assertEqual({'status': 'disabled'}, health.run(cfg, collect))
        collect.assert_not_called()

    def test_healthy_not_due_and_independent_staleness_check(self):
        health.run(self.cfg, self.snapshot, now=time.time())
        with mock.patch.object(health, 'collect_evidence', side_effect=AssertionError('not due')):
            self.assertEqual({'status': 'not_due'}, health.run(self.cfg))
        conf = self.root / 'config.json'
        self.write(conf, {'enabled': True, 'home': str(self.root), 'report_dir': self.cfg['report_dir']})
        with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink):
            self.assertEqual(0, health.main(['--config', str(conf), '--check']))
            checkpoint = self.root / 'reports/state.json'
            state = json.loads(checkpoint.read_text())
            state['last_completed'] = 1
            self.write(checkpoint, state)
            self.assertEqual(1, health.main(['--config', str(conf), '--check']))

    @unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
    def test_real_tmux_and_process_snapshot_monitor_failure(self):
        sock = str(self.root / 'tmux.sock')
        command = [shutil.which('tmux'), '-f', '/dev/null', '-S', sock]
        subprocess.check_call(command + ['new-session', '-d', '-s', 'cam-aabb0011',
                                        sys.executable + ' -c "import time; time.sleep(60)"'],
                              env=dict(HOME=str(self.root), SHELL='/bin/sh', PATH='/usr/bin:/bin', TERM='xterm'))
        self.addCleanup(lambda: subprocess.call(command + ['kill-server'], stderr=subprocess.DEVNULL))
        monitor = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', '_monitor', 'aabb0011'])
        def cleanup_monitor():
            if monitor.poll() is None:
                monitor.terminate()
            monitor.wait()
        self.addCleanup(cleanup_monitor)
        for unused in range(100):
            current = subprocess.check_output(command + ['display-message', '-p', '-t', 'cam-aabb0011:0.0',
                                                        '#{pane_current_command}']).decode().strip()
            if current not in ('sh', 'bash', 'tcsh', 'csh', 'zsh'):
                break
            time.sleep(.01)
        rec = dict(self.record, pid=monitor.pid, tmux_socket=sock, runtime={'launcher': {'transport': 'ssh'}})
        before = (self.cam / 'agents.json').read_bytes()
        c = camc_adapter.Collector(self.cfg)
        data = c.agent(rec)
        self.assertEqual('present', data['pane'])
        self.assertEqual('unknown', data['remote_tool'])
        self.assertFalse(c.findings)
        monitor.terminate()
        monitor.wait()
        c = camc_adapter.Collector(self.cfg)
        c.agent(rec)
        self.assertIn('monitor_missing_or_wrong_generation', [f['code'] for f in c.findings])
        self.assertEqual(before, (self.cam / 'agents.json').read_bytes())


class SdkTests(unittest.TestCase):
    """Actual installed Pi Agent SDK against a loopback SSE provider, no real API."""
    setUp = HealthTests.setUp
    write = HealthTests.write
    snapshot = HealthTests.snapshot
    def call_sdk(self, api='openai-completions', mode='ok'):
        node = os.environ.get('CAM_HEALTH_TEST_NODE')
        sdk = os.environ.get('CAM_HEALTH_TEST_SDK')
        if not node or not sdk:
            self.skipTest('set CAM_HEALTH_TEST_NODE and CAM_HEALTH_TEST_SDK for actual SDK test')
        calls = self.calls = []
        response = json.dumps({'summary': 'Monitor requires attention', 'findings': [{
            'id': 'forged/id' if mode == 'forged' else 'aabb0011/monitor_missing', 'explanation': 'No matching process',
            'suggestion': 'Ask the owner to repair the monitor'}]})
        if mode == 'invalid':
            response = 'not JSON'
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                calls.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                if mode == 'hang':
                    time.sleep(.4)
                    return
                if mode == '429':
                    self.send_response(429)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"secret-provider-text"}}')
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                events = [dict(id='test', choices=[{'index': 0, 'delta': {'role': 'assistant', 'content': response},
                                                       'finish_reason': None}]),
                              dict(id='test', choices=[{'index': 0, 'delta': {}, 'finish_reason': 'stop'}],
                                   usage={'prompt_tokens': 100, 'completion_tokens': 50, 'total_tokens': 150})]
                if mode == 'tool':
                    events = [dict(id='test', choices=[{'index': 0, 'delta': {'role': 'assistant', 'tool_calls': [
                        {'index': 0, 'id': 'call-1', 'type': 'function', 'function': {
                            'name': 'bash', 'arguments': '{"command":"must not execute"}'}}]}, 'finish_reason': None}]),
                        dict(id='test', choices=[{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}])]
                if api == 'anthropic-messages':
                    events = [dict(type='message_start', message=dict(id='test', type='message', role='assistant',
                                  model='fixture-model', content=[], usage=dict(input_tokens=100, output_tokens=0))),
                              dict(type='content_block_start', index=0, content_block=dict(type='text', text='')),
                              dict(type='content_block_delta', index=0, delta=dict(type='text_delta', text=response)),
                              dict(type='content_block_stop', index=0),
                              dict(type='message_delta', delta=dict(stop_reason='end_turn'), usage=dict(output_tokens=50)),
                              dict(type='message_stop')]
                if api == 'openai-responses':
                    item = dict(id='msg', type='message', role='assistant', status='completed',
                                content=[dict(type='output_text', text=response, annotations=[])])
                    events = [dict(type='response.created', response=dict(id='test', output=[], status='in_progress')),
                              dict(type='response.output_item.added', output_index=0,
                                   item=dict(id='msg', type='message', role='assistant', content=[])),
                              dict(type='response.content_part.added', item_id='msg', output_index=0, content_index=0,
                                   part=dict(type='output_text', text='', annotations=[])),
                              dict(type='response.output_text.delta', item_id='msg', output_index=0, content_index=0, delta=response),
                              dict(type='response.output_item.done', output_index=0, item=item),
                              dict(type='response.completed', response=dict(id='test', status='completed', output=[item],
                                   usage=dict(input_tokens=100, output_tokens=50, total_tokens=150)))]
                for event in events:
                    name = 'event: ' + event['type'] + '\n' if 'type' in event else ''
                    self.wfile.write((name + 'data: ' + json.dumps(event) + '\n\n').encode())
                if api == 'openai-completions':
                    self.wfile.write(b'data: [DONE]\n\n')
        srv = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        try:
            cfg = dict(self.cfg, model=dict(node=node, sdk_dir=sdk, id='fixture-model', api=api,
                base_url='http://127.0.0.1:%d/v1' % srv.server_port, context_window=32768, keyless=True))
            if mode == 'hang':
                cfg['model_timeout_seconds'] = .2
            payload = dict(prompt=self.prompt.read_text(), evidence=self.snapshot([
                health.finding('aabb0011', 'monitor_missing')]))
            result = health.model_review(cfg, payload)
            return result, calls
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join()

    def test_sdk_three_native_protocols(self):
        for api in ('openai-completions', 'openai-responses', 'anthropic-messages'):
            with self.subTest(api=api):
                result, calls = self.call_sdk(api)
                self.assertEqual('Monitor requires attention', result['assessment']['summary'])
                self.assertEqual(1, len(calls))
                self.assertFalse(calls[0].get('tools'))
                self.assertTrue(calls[0].get('max_tokens') or calls[0].get('max_completion_tokens') or
                                calls[0].get('max_output_tokens'))
                self.assertTrue(result['sdk_version'].startswith('1.'))

    def test_sdk_429_is_one_request_no_automatic_retry(self):
        with self.assertRaises(ValueError):
            self.call_sdk(mode='429')
        self.assertEqual(1, len(self.calls))

    def test_sdk_timeout_is_bounded(self):
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.call_sdk(mode='hang')
        self.assertLess(time.monotonic() - started, 1.5)

    def test_sdk_invalid_or_unbound_findings_rejected(self):
        for mode in ('invalid', 'forged'):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                self.call_sdk(mode=mode)

    def test_sdk_cannot_execute_tools_or_make_followup_request(self):
        with self.assertRaises(ValueError):
            self.call_sdk(mode='tool')
        self.assertEqual(1, len(self.calls))


if __name__ == '__main__':
    unittest.main()
