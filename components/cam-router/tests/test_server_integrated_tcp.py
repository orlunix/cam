"""Actual integrated Server + Python 3.6 TLS client; disposable Nodes only."""
import contextlib
import io
import json
import multiprocessing
import os
from pathlib import Path
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from test_server_setup_standalone import StandaloneSetupTests, setup

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'src'))
from camc_pkg import server_tcp
from camc_pkg.server_client import CamServerConnection
from camc_pkg.server_protocol import cam_read_frame, cam_encode_frame


def flood_disposable_listener(done, kind, address):
    while not done.is_set():
        try:
            with socket.socket(kind) as conn:
                conn.settimeout(.1)
                conn.connect(address)
        except OSError:
            pass


class IntegratedTcpTests(unittest.TestCase):
    setUp = StandaloneSetupTests.setUp
    tearDown = StandaloneSetupTests.tearDown
    call = StandaloneSetupTests.call
    bundle = StandaloneSetupTests.bundle
    start = StandaloneSetupTests.start

    def enable(self):
        binary = os.environ.get('CAM_SETUP_TEST_SERVER')
        if not binary:
            self.skipTest('new Server/test Node fixtures required')
        version = subprocess.check_output([binary, 'version', '--json']).decode()
        if json.loads(version).get('native_tcp') != 1:
            self.skipTest('Server fixture has no integrated TCP capability')
        bundle, unused = self.bundle()
        result = self.call('start', '--bundle', str(bundle), '--tcp', '--json')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        status = json.loads(result.stdout)
        self.runtime = Path(status['socket']).parent
        self.assertTrue(status['running'])
        self.assertTrue(status['tcp']['running'])
        self.assertEqual(status['tcp']['mode'], 'integrated')
        self.assertEqual(status['pid'], status['tcp']['pid'])
        self.assertGreater(status['tcp']['port'], 1024)
        self.profile = Path(status['tcp']['connection_file'])
        self.client = server_tcp.read(str(self.profile))
        return bundle, status

    def tcp_inspect(self):
        # Real TLS/profile selection; the Unix socket is deliberately invisible.
        cfg = dict(self.client, socket='/not-visible-on-execution-host.sock')
        profile = self.base / 'remote.json'
        server_tcp.write(str(profile), cfg)
        with CamServerConnection({'connection_file': str(profile)}, 3) as conn:
            conn.send({'type': 'inspect'})
            return cam_read_frame(conn.stream)

    def test_single_process_tls_and_restart_preserve_identity_port_credentials(self):
        bundle, first = self.enable()
        before = self.profile.read_bytes()
        info = self.tcp_inspect()
        self.assertEqual(info['tcp']['pid'], first['pid'])
        self.assertEqual(info['node_id'], first['node_id'])
        again = self.call('start', '--bundle', str(bundle), '--json')
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(json.loads(again.stdout)['pid'], first['pid'])
        stopped = self.call('stop', '--json')
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        with self.assertRaises(OSError):
            server_tcp.probe(self.client)
        next_run = self.call('start', '--bundle', str(bundle), '--json')
        self.assertEqual(next_run.returncode, 0, next_run.stdout + next_run.stderr)
        current = json.loads(next_run.stdout)
        self.assertNotEqual(first['pid'], current['pid'])
        self.assertEqual(first['node_id'], current['node_id'])
        self.assertEqual(first['tcp']['port'], current['tcp']['port'])
        self.assertEqual(before, self.profile.read_bytes())
        self.assertEqual(self.tcp_inspect()['node_id'], first['node_id'])

    def test_client_certificate_and_local_only_roles_are_enforced(self):
        self.enable()
        cfg = self.client
        ctx = ssl.create_default_context(cafile=cfg['ca'])
        with self.assertRaises((OSError, ValueError)):
            with socket.create_connection((cfg['host'], cfg['port']), 3) as raw:
                with ctx.wrap_socket(raw, server_hostname=cfg['host']) as conn:
                    conn.sendall(cam_encode_frame(dict(type='hello', version=1, role='camc')))
                    self.assertFalse(conn.recv(4096))
                    raise ValueError('unauthenticated connection rejected')
        for role in ('client', 'administrator'):
            with server_tcp.connect(cfg) as conn:
                conn.sendall(cam_encode_frame(dict(type='hello', version=1, role=role)))
                self.assertEqual(conn.recv(4096), b'')
        self.assertEqual(self.tcp_inspect()['node_id'], cfg['node_id'])

    def test_crash_restarts_with_saved_port_and_new_epoch(self):
        bundle, before = self.enable()
        epoch = self.tcp_inspect()['server_epoch']
        os.kill(before['pid'], signal.SIGKILL)
        for unused in range(100):
            try:
                server_tcp.probe(self.client)
            except OSError:
                break
            time.sleep(.01)
        recovered = self.call('start', '--bundle', str(bundle), '--json')
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        after = json.loads(recovered.stdout)
        self.assertEqual(after['node_id'], before['node_id'])
        self.assertEqual(after['tcp']['port'], before['tcp']['port'])
        self.assertNotEqual(self.tcp_inspect()['server_epoch'], epoch)

    def test_legacy_bridge_migration_reuses_profile_and_has_server_pid(self):
        bundle, unused = self.bundle()
        first = self.start(bundle)
        root = self.home / '.cam/server'
        old = server_tcp.start(str(root), socket.gethostname(), first['socket'], first['node_id'],
                               Path(server_tcp.__file__).read_text(), enable=True)
        previous = server_tcp.read(old['connection_file'])
        self.assertNotEqual(old['pid'], first['pid'])
        unchanged = self.call('start', '--bundle', str(bundle), '--json')
        self.assertEqual(unchanged.returncode, 0, unchanged.stdout + unchanged.stderr)
        self.assertEqual(json.loads(unchanged.stdout)['pid'], first['pid'])
        self.assertEqual(json.loads(unchanged.stdout)['tcp']['pid'], old['pid'])
        result = self.call('start', '--bundle', str(bundle), '--tcp', '--json')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        current = json.loads(result.stdout)
        self.assertEqual(current['tcp']['pid'], current['pid'])
        self.assertEqual(current['tcp']['mode'], 'integrated')
        self.assertEqual(current['tcp']['port'], old['port'])
        self.assertEqual(server_tcp.read(old['connection_file']), previous)
        self.client, self.profile = previous, Path(old['connection_file'])
        server_tcp.probe(previous)

    def test_port_conflict_rolls_back_and_can_retry_same_saved_port(self):
        bundle, unused = self.bundle()
        first = self.start(bundle)
        occupied = socket.socket()
        occupied.bind(('0.0.0.0', 0))
        occupied.listen(1)
        port = occupied.getsockname()[1]
        try:
            failed = self.call('start', '--bundle', str(bundle), '--tcp-port', str(port), '--json')
            self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
            current = self.call('status', '--json')
            self.assertEqual(current.returncode, 0, current.stdout + current.stderr)
            self.assertEqual(json.loads(current.stdout)['node_id'], first['node_id'])
            self.assertNotIn('tcp_config', json.loads(Path(first['config']).read_text()))
        finally:
            occupied.close()
        result = self.call('start', '--bundle', str(bundle), '--tcp-port', str(port), '--json')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['tcp']['port'], port)

    def test_failed_legacy_migration_restores_the_original_tls_entry(self):
        bundle, unused = self.bundle()
        first = self.start(bundle)
        root = self.home / '.cam/server'
        old = server_tcp.start(str(root), socket.gethostname(), first['socket'], first['node_id'],
                               Path(server_tcp.__file__).read_text(), enable=True)
        profile = server_tcp.read(old['connection_file'])
        with socket.socket() as occupied:
            occupied.bind(('0.0.0.0', 0))
            occupied.listen(1)
            failed = self.call('start', '--bundle', str(bundle), '--tcp-port',
                               str(occupied.getsockname()[1]), '--json')
            self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
        recovered = self.call('status', '--json')
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr + failed.stdout +
                         (root / ('tcp-' + socket.gethostname()) / 'transport.log').read_text())
        value = json.loads(recovered.stdout)
        self.assertEqual(value['health'], 'ready')
        self.assertEqual(value['tcp']['mode'], 'legacy')
        self.assertEqual(value['tcp']['port'], old['port'])
        self.assertEqual(value['node_id'], first['node_id'])
        self.assertEqual(server_tcp.read(old['connection_file']), profile)
        server_tcp.probe(profile)

    def test_bad_credentials_fail_before_stopping_healthy_server(self):
        bundle, first = self.enable()
        path = Path(self.client['ca'])
        original = path.read_bytes()
        path.write_text('not a CA certificate')
        try:
            failed = self.call('restart', '--bundle', str(bundle), '--json')
            self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
            current = self.call('status', '--json')
            self.assertEqual(json.loads(current.stdout)['pid'], first['pid'])
        finally:
            path.write_bytes(original)
        self.assertEqual(self.tcp_inspect()['node_id'], first['node_id'])

    def test_bad_client_key_does_not_restart_healthy_server(self):
        bundle, first = self.enable()
        path = Path(self.client['key'])
        original = path.read_bytes()
        path.write_text('not a client private key')
        try:
            failed = self.call('restart', '--bundle', str(bundle), '--json')
            self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
            current = self.call('status', '--json')
            self.assertEqual(json.loads(current.stdout)['pid'], first['pid'])
        finally:
            path.write_bytes(original)
        self.assertEqual(self.tcp_inspect()['node_id'], first['node_id'])

    def test_native_handshake_failure_rolls_back_before_publishing(self):
        bundle, unused = self.bundle()
        first = self.start(bundle)
        root = self.home / '.cam/server'
        old = server_tcp.start(str(root), socket.gethostname(), first['socket'], first['node_id'],
                               Path(server_tcp.__file__).read_text(), enable=True)
        original_profile = server_tcp.read(old['connection_file'])
        probe, failures = server_tcp.probe, []
        receipt = root / ('tcp-' + socket.gethostname()) / 'running.json'
        def fail_native_once(cfg):
            if not failures and server_tcp.read(str(receipt)).get('mode') == 'integrated':
                failures.append(True)
                raise OSError('injected handshake failure')
            return probe(cfg)
        request = setup.bundle_request(str(bundle))
        request.update(config=first['config'], tcp_enable=True)
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(server_tcp, 'probe', side_effect=fail_native_once):
            with self.assertRaisesRegex(ValueError, 'integrated_tcp_not_ready'):
                setup.run(request)
        self.assertEqual(failures, [True])
        current = self.call('status', '--json')
        self.assertEqual(current.returncode, 0, current.stdout + current.stderr)
        value = json.loads(current.stdout)
        self.assertEqual(value['tcp']['mode'], 'legacy')
        self.assertEqual(value['tcp']['port'], old['port'])
        self.assertNotIn('tcp_config', json.loads(Path(first['config']).read_text()))
        self.assertEqual(server_tcp.read(old['connection_file']), original_profile)
        probe(original_profile)

    def test_first_install_port_failure_allows_plain_retry(self):
        bundle, unused = self.bundle()
        with socket.socket() as occupied:
            occupied.bind(('0.0.0.0', 0))
            occupied.listen(1)
            failed = self.call('start', '--bundle', str(bundle), '--tcp-port',
                               str(occupied.getsockname()[1]), '--json')
            self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
        config = next((self.home / '.config/cam-server').glob('*.json'))
        baseline = json.loads(config.read_text())
        self.assertNotIn('tcp_config', baseline)
        current = self.start(bundle)
        self.assertEqual(current['node_id'], baseline['node_id'])
        self.assertEqual(current['health'], 'ready')
        self.assertFalse(current['tcp']['enabled'])

    def test_busy_connection_limit_does_not_restart_server_on_start(self):
        bundle, first = self.enable()
        epoch = self.tcp_inspect()['server_epoch']
        held = []
        # Allow the preceding probe's one-shot connection to release its slot.
        time.sleep(.05)
        try:
            for unused in range(32):
                conn = socket.socket(socket.AF_UNIX)
                conn.settimeout(2)
                conn.connect(first['socket'])
                stream = conn.makefile('rb')
                held.append((conn, stream))
                conn.sendall(cam_encode_frame(dict(type='hello', version=1, role='camc')))
                self.assertEqual(cam_read_frame(stream)['server_epoch'], epoch)
            result = self.call('start', '--bundle', str(bundle), '--json')
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)['setup_error'], 'server_unreachable_use_restart')
            conn, stream = held[0]
            conn.sendall(cam_encode_frame(dict(type='inspect')))
            self.assertEqual(cam_read_frame(stream)['server_epoch'], epoch)
        finally:
            for conn, stream in held:
                stream.close()
                conn.close()
        current = self.call('status', '--json')
        self.assertEqual(current.returncode, 0, current.stdout + current.stderr)
        self.assertEqual(json.loads(current.stdout)['pid'], first['pid'])

    def test_disable_and_reenable_keep_credentials_node_and_port(self):
        bundle, first = self.enable()
        profile = self.profile.read_bytes()
        disabled = self.call('start', '--bundle', str(bundle), '--no-tcp', '--json')
        self.assertEqual(disabled.returncode, 0, disabled.stdout + disabled.stderr)
        value = json.loads(disabled.stdout)
        self.assertTrue(value['running'])
        self.assertFalse(value['tcp']['enabled'])
        self.assertEqual(value['node_id'], first['node_id'])
        with self.assertRaises(OSError):
            server_tcp.probe(self.client)
        enabled = self.call('start', '--bundle', str(bundle), '--tcp', '--json')
        self.assertEqual(enabled.returncode, 0, enabled.stdout + enabled.stderr)
        value = json.loads(enabled.stdout)
        self.assertEqual(value['tcp']['pid'], value['pid'])
        self.assertEqual(value['tcp']['port'], first['tcp']['port'])
        self.assertEqual(profile, self.profile.read_bytes())
        self.assertEqual(self.tcp_inspect()['node_id'], first['node_id'])

    def test_slow_tls_connections_do_not_block_local_management(self):
        unused, first = self.enable()
        pending = []
        try:
            for unused in range(40):
                pending.append(socket.create_connection((self.client['host'], self.client['port']), 2))
            # Pending unauthenticated connections use their own bounded slots.
            # Unix inspect still works well before the five-second TLS timeout.
            with socket.socket(socket.AF_UNIX) as local:
                local.settimeout(2)
                local.connect(first['socket'])
                local.sendall(cam_encode_frame(dict(type='hello', version=1, role='camc')))
                with local.makefile('rb') as stream:
                    self.assertEqual(cam_read_frame(stream)['node_id'], first['node_id'])
                    local.sendall(cam_encode_frame(dict(type='inspect')))
                    self.assertEqual(cam_read_frame(stream)['tcp']['pid'], first['pid'])
        finally:
            for conn in pending:
                conn.close()

    def test_missing_unix_entry_repairs_the_existing_managed_process(self):
        bundle, first = self.enable()
        Path(first['socket']).unlink()
        unreachable = self.call('status', '--json')
        self.assertEqual(unreachable.returncode, 3, unreachable.stdout + unreachable.stderr)
        self.assertEqual(json.loads(unreachable.stdout)['health'], 'failed')
        repaired = self.call('start', '--bundle', str(bundle), '--json')
        self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
        current = json.loads(repaired.stdout)
        self.assertNotEqual(current['pid'], first['pid'])
        self.assertEqual(current['node_id'], first['node_id'])
        self.assertEqual(current['tcp']['port'], first['tcp']['port'])
        self.assertEqual(current['health'], 'ready')
        self.assertEqual(self.tcp_inspect()['node_id'], first['node_id'])

    def test_dead_sdk_is_degraded_and_start_repairs_without_new_identity(self):
        bundle, first = self.enable()
        # Locate only children of this disposable test Server, then require the
        # exact SDK module identity before sending a signal.
        children = set()
        for thread in Path('/proc/%d/task' % first['pid']).iterdir():
            children.update((thread / 'children').read_text().split())
        workers = [int(pid) for pid in children
                   if b'camc_pkg.server_worker' in Path('/proc/%s/cmdline' % pid).read_bytes().split(b'\0')]
        self.assertEqual(len(workers), 1)
        os.kill(workers[0], signal.SIGKILL)
        for unused in range(100):
            if not self.tcp_inspect()['backend']:
                break
            time.sleep(.01)
        status = self.call('status', '--json')
        self.assertEqual(status.returncode, 3, status.stdout + status.stderr)
        self.assertEqual(json.loads(status.stdout)['health'], 'degraded')
        repaired = self.call('start', '--bundle', str(bundle), '--json')
        self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
        value = json.loads(repaired.stdout)
        self.assertEqual(value['health'], 'ready')
        self.assertEqual(value['node_id'], first['node_id'])
        self.assertEqual(value['tcp']['port'], first['tcp']['port'])
        self.assertTrue(self.tcp_inspect()['backend'])

    def test_backend_repair_retains_newer_explicit_engine_with_or_without_bundle(self):
        bundle, first = self.enable()
        worker = self.base / 'native-sdk99'
        worker.write_text('#!%s\n' % sys.executable +
            'import sys,json,os\n'
            'if sys.argv[1] == "version":\n'
            ' print(json.dumps({"sdk_version":"99.0.0"}))\n'
            'else:\n'
            ' print(json.dumps({"type":"backend.ready","version":1,\n'
            '  "node_id":os.environ["CAM_SERVER_WORKER_NODE"]}),flush=True)\n'
            ' for line in sys.stdin: pass\n')
        worker.chmod(0o700)
        config = Path(first['config'])
        cfg = json.loads(config.read_text())
        # Both fields may coexist: the executable must win just as it does
        # in the Server, even with a valid older Python SDK beside it.
        backend = dict(cfg['backend'], executable=str(worker))
        cfg['backend'] = backend
        server_tcp.write(str(config), cfg)
        result = self.call('restart', '--bundle', str(bundle), '--json')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for with_bundle in (True, False):
            current = json.loads(self.call('status', '--json').stdout)
            children = set()
            for thread in Path('/proc/%d/task' % current['pid']).iterdir():
                children.update((thread / 'children').read_text().split())
            workers = [int(pid) for pid in children if str(worker).encode() in
                       Path('/proc/%s/cmdline' % pid).read_bytes().split(b'\0')]
            self.assertEqual(len(workers), 1)
            os.kill(workers[0], signal.SIGKILL)
            for unused in range(100):
                if not self.tcp_inspect()['backend']:
                    break
                time.sleep(.01)
            self.assertFalse(self.tcp_inspect()['backend'])
            if with_bundle:
                repaired = self.call('start', '--bundle', str(bundle), '--json')
                self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
                value = json.loads(repaired.stdout)
            else:
                # Omitting the CLI flag can still auto-discover a bundle.
                # Exercise a truly bundle-free request and forbid install.
                with mock.patch.dict(os.environ, self.env, clear=True), \
                        mock.patch.object(setup, 'install',
                                          side_effect=AssertionError('unexpected SDK install')) as install:
                    value = setup.run(dict(mode='install', version='0.1.18', config=str(config)))
                    install.assert_not_called()
            self.assertEqual(value['sdk_version'], '99.0.0')
            status = self.call('status', '--json')
            self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
            self.assertEqual(json.loads(status.stdout)['health'], 'ready')
            self.assertEqual(value['node_id'], first['node_id'])
            self.assertEqual(value['tcp']['port'], first['tcp']['port'])
            self.assertEqual(json.loads(config.read_text())['backend'], backend)

    def test_late_disabled_snapshot_cannot_overwrite_concurrent_enable(self):
        bundle, first = self.enable()
        paused, release = threading.Event(), threading.Event()
        past_run = [False]
        original_run, original_state = setup.run, setup.local_state
        output, errors = io.StringIO(), []

        def run(req):
            result = original_run(req)
            past_run[0] = True
            return result

        def state(*args, **kwargs):
            snapshot = original_state(*args, **kwargs)
            if past_run[0] and not paused.is_set():
                paused.set()
                if not release.wait(15):
                    raise RuntimeError('concurrent enable never released snapshot')
            return snapshot

        def disable():
            try:
                setup.standalone(['start', '--bundle', str(bundle), '--no-tcp', '--json'])
            except Exception as exc:
                errors.append(exc)

        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(setup, 'run', side_effect=run), \
                mock.patch.object(setup, 'local_state', side_effect=state), \
                contextlib.redirect_stdout(output):
            thread = threading.Thread(target=disable)
            thread.start()
            try:
                self.assertTrue(paused.wait(15))
                enabled = self.call('start', '--bundle', str(bundle), '--tcp', '--json')
                self.assertEqual(enabled.returncode, 0, enabled.stdout + enabled.stderr)
            finally:
                release.set()
                thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        current = self.call('status', '--json')
        self.assertEqual(current.returncode, 0, current.stdout + current.stderr)
        value = json.loads(current.stdout)
        self.assertTrue(value['tcp']['enabled'])
        self.assertTrue(value['tcp']['running'])
        tcp_path = json.loads(Path(first['config']).read_text())['tcp_config']
        self.assertTrue(server_tcp.read(tcp_path)['enabled'])
        self.assertEqual(self.tcp_inspect()['node_id'], first['node_id'])

    def test_two_listener_connection_churn_keeps_task_storage_bounded(self):
        unused, first = self.enable()
        def rss():
            lines = Path('/proc/%d/status' % first['pid']).read_text().splitlines()
            return int(next(line for line in lines if line.startswith('VmRSS:')).split()[1])
        baseline = rss()
        done, producers, samples = multiprocessing.Event(), [], []
        try:
            for index in range(8):
                kind = socket.AF_UNIX if index < 4 else socket.AF_INET
                address = first['socket'] if index < 4 else ('127.0.0.1', first['tcp']['port'])
                producer = multiprocessing.Process(target=flood_disposable_listener,
                                                   args=(done, kind, address))
                producer.start()
                producers.append(producer)
            for unused in range(4):
                time.sleep(1)
                samples.append(rss())
        finally:
            done.set()
            for producer in producers:
                producer.join(2)
                if producer.is_alive():
                    producer.terminate()
                    producer.join(2)
        self.assertTrue(all(not p.is_alive() for p in producers))
        # Wide allowance for allocator/TLS warmup; old unbounded JoinSet grew
        # by roughly 100 MiB within four seconds on the reviewer fixture.
        self.assertLess(max(samples) - baseline, 64 * 1024, (baseline, samples))
        self.assertEqual(self.tcp_inspect()['node_id'], first['node_id'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
