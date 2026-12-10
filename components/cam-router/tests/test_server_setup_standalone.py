"""Stdlib-only standalone installer tests, runnable with Python 3.6.

Real service tests require CAM_SETUP_TEST_BUNDLE, CAM_SETUP_TEST_SERVER and
CAM_SETUP_TEST_NODE. The last must be the isolated router_test_node fixture,
never a production Server: existing user services are left running.
"""
import copy
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[3] / 'src' / 'camc_pkg' / 'server_setup.py'
spec = importlib.util.spec_from_file_location('standalone_server_setup', str(SCRIPT))
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class StandaloneSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cam-setup-test-')
        self.base = Path(self.temp.name)
        self.home = self.base / 'home'
        self.home.mkdir(mode=0o700)
        self.script = SCRIPT
        self.env = dict(os.environ, HOME=str(self.home), PATH='/usr/bin:/bin',
                        XDG_CONFIG_HOME=str(self.home / '.config'))
        for name in ('TMUX', 'CAM_SERVER_SOCKET', 'CAMC_AGENT_ID', 'CAMC_AGENT_ADDRESS', 'PYTHONPATH'):
            self.env.pop(name, None)
        self.runtime = None

    def tearDown(self):
        try:
            self.call('stop', '--json')
        finally:
            if self.runtime:
                # Exact disposable Node runtime learned from its own receipt.
                shutil.rmtree(str(self.runtime.parent), ignore_errors=True)
            self.temp.cleanup()

    def call(self, *argv):
        return subprocess.run([sys.executable, str(self.script)] + list(argv),
                              env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=25)

    def bundle(self):
        required = [os.environ.get(key) for key in
                    ('CAM_SETUP_TEST_BUNDLE', 'CAM_SETUP_TEST_SERVER', 'CAM_SETUP_TEST_NODE')]
        if not all(required):
            self.skipTest('real isolated Server fixtures were not supplied')
        original, server, node = map(Path, required)
        self.assertEqual(node.name, 'router_test_node')
        self.assertTrue(all(p.is_file() for p in (original, server, node)))
        # All non-serve operations use the released static Server. Only serve
        # uses the explicit test Node, avoiding the real user's singleton lock.
        import shlex
        wrapper = ('#!/bin/sh\nif [ "$1" = serve ]; then exec %s "$@"; fi\nexec %s "$@"\n' %
                   (shlex.quote(str(node)), shlex.quote(str(server)))).encode()
        path = self.base / 'cam-server.bundle'
        with tarfile.open(str(original), 'r:') as source, tarfile.open(str(path), 'w:') as target:
            for item in source.getmembers():
                data = wrapper if item.name == 'cam-server' else source.extractfile(item).read()
                item = copy.copy(item)
                item.size = len(data)
                target.addfile(item, io.BytesIO(data))
        manifest = json.loads(Path(str(original) + '.json').read_text())
        manifest.update(size=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        Path(str(path) + '.json').write_text(json.dumps(manifest))
        return path, manifest

    def start(self, bundle):
        process = self.call('start', '--bundle', str(bundle), '--json')
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        value = json.loads(process.stdout)
        self.assertTrue(value['running'])
        self.assertTrue(value['pid'])
        self.runtime = Path(value['socket']).parent
        return value

    def tui_setup(self, request, native=False):
        binary = os.environ.get('CAM_SETUP_TEST_TUI')
        if not binary:
            self.skipTest('isolated TUI onboarding fixture was not supplied')
        path = self.base / 'tui-request.json'
        path.write_text(json.dumps(request))
        path.chmod(0o600)
        return subprocess.run([binary, 'setup-native' if native else 'setup', str(path)],
                              env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=30)

    def test_status_on_empty_home_is_read_only(self):
        result = self.call('status', '--json')
        self.assertEqual(result.returncode, 3, result.stderr)
        value = json.loads(result.stdout)
        self.assertFalse(value['running'])
        self.assertEqual(value['hostname'], socket.gethostname())
        self.assertFalse((self.home / '.cam').exists())

    def test_first_use_without_bundle_explains_missing_release(self):
        result = self.call()
        self.assertEqual(result.returncode, 2)
        self.assertIn('--bundle', result.stderr)
        self.assertFalse((self.home / '.config/cam-server').exists())

    def test_help_works_without_installation(self):
        result = self.call('--help')
        self.assertEqual(result.returncode, 0)
        self.assertIn('start,status,stop', result.stdout)
        self.assertIn('--bundle', result.stdout)

    def test_legacy_json_probe_is_preserved(self):
        result = self.call(json.dumps({'version': '99.0.0', 'mode': 'probe'}))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(json.loads(result.stdout)['need_bundle'])

    def test_unknown_existing_cli_version_fails_closed(self):
        path = self.base / 'camc'
        path.write_text('print("unexpected version output")\n')
        original = path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'camc_version_unavailable'):
            setup.camc_version(str(path))
        self.assertEqual(path.read_bytes(), original)

    def test_version_parser_uses_actual_version_line(self):
        path = self.base / 'camc'
        path.write_text('print("environment ready\\ncamc v1.2.212 (fixture)")\n')
        self.assertEqual(setup.camc_version(str(path)), (1, 2, 212))

    def test_version_parser_accepts_executable_cli_without_running_it_as_python(self):
        path = self.base / 'camc'
        path.write_text('#!/bin/sh\necho "camc v99.0.0 (native fixture)"\n')
        path.chmod(0o700)
        self.assertEqual(setup.camc_version(str(path)), (99, 0, 0))

    def test_python_and_native_sdk_versions_follow_the_configured_backend(self):
        package = self.base / 'sdk/camc_pkg'
        package.mkdir(parents=True)
        (package / '__init__.py').write_text('__version__ = "1.2.3"\n')
        (package / 'server_worker.py').write_text('')
        executable = self.base / 'native-worker'
        executable.write_text('#!/bin/sh\necho \'{"sdk_version":"99.0.0"}\'\n')
        executable.chmod(0o700)
        python_backend = dict(python=sys.executable, module_path=str(package.parent))
        self.assertEqual(setup.sdk_version(python_backend, str(executable)), (1, 2, 3))
        self.assertEqual(setup.sdk_version(dict(executable=str(executable))), (99, 0, 0))
        self.assertEqual(setup.sdk_version(dict(python_backend, executable=str(executable))), (99, 0, 0))
        (package / 'server_worker.py').unlink()
        self.assertEqual(setup.sdk_version(python_backend, str(executable)), (0, 0, 0))

    def test_native_backend_is_reused_by_python_setup_without_module_path(self):
        root = self.home / '.cam/server'
        root.mkdir(parents=True, mode=0o700)
        binary = self.home / '.local/bin/cam-server'
        binary.parent.mkdir(parents=True)
        binary.write_text('#!/bin/sh\necho \'{"sdk_version":"99.0.0"}\'\n')
        binary.chmod(0o700)
        config = self.home / 'config.json'
        cfg = {'node_id': 'fixture-node', 'runtime_dir': str(self.base / 'runtime'),
               'backend': {'executable': str(binary)}}
        config.write_text(json.dumps(cfg))
        config.chmod(0o600)
        request = dict(mode='probe', version='0.1.18', sdk_version='1.2.241', config=str(config))
        ready = dict(node_id='fixture-node', backend=True, server_version='0.1.18')
        with mock.patch.object(setup, 'version', return_value=(0, 1, 18)), \
                mock.patch.object(setup, 'status', return_value=ready), \
                mock.patch.object(setup, 'managed_process', return_value=(None, None)), \
                mock.patch.object(setup, 'install') as install:
            result = setup.ensure(request, str(root), str(self.home), socket.gethostname())
        self.assertEqual(result['deployment'], 'current')
        self.assertEqual(result['sdk_version'], '99.0.0')
        self.assertFalse(result['server_changed'])
        self.assertEqual(json.loads(config.read_text()), cfg)
        install.assert_not_called()

    def test_sdk_version_is_utf8_even_when_process_locale_is_ascii(self):
        package = self.base / 'unicode-sdk/camc_pkg'
        package.mkdir(parents=True)
        (package / '__init__.py').write_text('"""SDK — portable fixture."""\n__version__ = "99.0.0"\n', encoding='utf-8')
        (package / 'server_worker.py').write_text('')
        code = ('import json,locale,runpy,sys;ns=runpy.run_path(sys.argv[1]);'
                'print(json.dumps({"encoding":locale.getpreferredencoding(False),'
                '"version":ns["sdk_version"]({"module_path":sys.argv[2]})}))')
        env = dict(self.env, LC_ALL='C', LANG='C', PYTHONUTF8='0', PYTHONCOERCECLOCALE='0')
        result = subprocess.run([sys.executable, '-c', code, str(self.script), str(package.parent)],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertIn(value['encoding'].lower(), ('ascii', 'ansi_x3.4-1968', 'us-ascii'))
        self.assertEqual(value['version'], [99, 0, 0])

    def test_server_entry_can_be_rolled_back_like_cli_entry(self):
        entry = self.base / 'cam-server'
        entry.write_text('old-server')
        entry.chmod(0o700)
        before = setup.capture_entry(str(entry), str(self.base), 'unsafe_server_entry')
        setup.link('/unpublished/new/server', str(entry))
        setup.restore_camc([before])
        self.assertFalse(entry.is_symlink())
        self.assertEqual(entry.read_text(), 'old-server')
        self.assertEqual(entry.stat().st_mode & 0o777, 0o700)

    def test_foreign_owned_camc_is_not_replaced_or_made_writable(self):
        canonical = self.home / '.cam/camc'
        canonical.parent.mkdir(mode=0o700)
        canonical.write_text('print("camc v1.0.0 (protected fixture)")\n')
        canonical.chmod(0o555)
        release = self.base / 'release'
        release.mkdir()
        (release / 'camc').write_text('print("camc v2.0.0 (candidate fixture)")\n')
        info = list(canonical.stat())
        info[4] = os.getuid() + 1
        foreign = os.stat_result(info)
        real_lstat = setup.os.lstat
        changes = []
        with mock.patch.object(setup.os, 'lstat', side_effect=lambda path, *a, **kw:
                               foreign if os.fspath(path) == str(canonical) else real_lstat(path, *a, **kw)), \
                mock.patch.object(setup, 'link') as publish:
            with self.assertRaisesRegex(ValueError, 'unsafe_camc_entry'):
                setup.sync_camc(str(self.home), str(release), (2, 0, 0), str(self.base), changes)
        publish.assert_not_called()
        self.assertEqual(changes, [])
        self.assertEqual(canonical.read_text(), 'print("camc v1.0.0 (protected fixture)")\n')
        self.assertEqual(canonical.stat().st_mode & 0o777, 0o555)

    def test_managed_stop_rejects_changed_executable_without_signalling(self):
        expected = ('/release/cam-server', 'start-ticks')
        changed = ('/release/cam-server (deleted)', 'start-ticks')
        with mock.patch.object(setup, 'process_identity', return_value=changed), \
                mock.patch.object(setup.os, 'kill') as signal_process:
            with self.assertRaisesRegex(ValueError, 'server_identity_changed'):
                setup.stop(12345, expected, '/private/config.json')
        signal_process.assert_not_called()

    def test_managed_stop_verifies_identity_before_signalling_and_waits_for_exit(self):
        expected = ('/release/cam-server', 'start-ticks')
        with mock.patch.object(setup, 'process_identity', side_effect=[expected, None]) as identity, \
                mock.patch.object(setup.os, 'kill') as signal_process:
            setup.stop(12345, expected, '/private/config.json')
        signal_process.assert_called_once_with(12345, setup.signal.SIGTERM)
        self.assertEqual(identity.call_count, 2)

    def test_unknown_existing_server_version_fails_closed(self):
        path = self.base / 'cam-server'
        path.write_text('#!/bin/sh\necho unexpected-version\n')
        path.chmod(0o700)
        with self.assertRaisesRegex(ValueError, 'server_version_unavailable'):
            setup.version(str(path))

    def test_shared_home_lock_is_independent_of_hostname(self):
        root = self.home / '.cam/server'
        root.mkdir(parents=True, mode=0o700)
        with open(str(root / 'setup.lock'), 'w') as guard:
            os.chmod(str(root / 'setup.lock'), 0o600)
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.dict(os.environ, self.env), mock.patch.object(setup.socket, 'gethostname', return_value='another-linux-host'):
                with self.assertRaisesRegex(ValueError, 'setup_busy'):
                    setup.run({'version': '99.0.0', 'mode': 'probe'})

    def test_legacy_transport_setup_prevents_overlapping_starts(self):
        root = self.home / '.cam/server'
        root.mkdir(parents=True, mode=0o700)
        transport = root / 'tcp-fixture-host'
        transport.mkdir(mode=0o700)
        (transport / 'server.json').write_text('{}')
        started, release = threading.Event(), threading.Event()
        errors, results = [], []
        module = mock.Mock()
        module.__file__ = str(SCRIPT.with_name('server_tcp.py'))
        def hold_start(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise RuntimeError('test release was not signalled')
            return dict(running=True)
        module.start.side_effect = hold_start
        state = dict(root=str(root), host='fixture-host', socket='/unused-test.sock',
                     cfg=dict(node_id='fixture-node'))
        def first_start():
            try:
                results.append(setup.manage_tcp(state))
            except BaseException as exc:
                errors.append(exc)
        with mock.patch.object(setup, 'tcp_module', return_value=module):
            worker = threading.Thread(target=first_start)
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                with self.assertRaises(BlockingIOError):
                    setup.manage_tcp(state)
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, [dict(running=True)])
        self.assertEqual(module.start.call_count, 1)

    def test_new_home_lifecycle_is_idempotent_and_preserves_identity(self):
        bundle, unused = self.bundle()
        first = self.start(bundle)
        self.assertEqual(first['hostname'], socket.gethostname())
        config = Path(first['config'])
        self.assertEqual(config, self.home / '.config/cam-server' / (socket.gethostname() + '.json'))
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.home / '.cam/server').stat().st_mode & 0o777, 0o700)
        self.assertTrue((self.home / '.cam/camc').is_symlink())
        cfg = json.loads(config.read_text())
        self.assertEqual(cfg['backend']['python'], sys.executable)
        original_config = config.read_bytes()
        # The saved release supports later starts without specifying a bundle.
        again = self.call('--json')
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        second = json.loads(again.stdout)
        self.assertEqual(second['pid'], first['pid'])
        self.assertEqual(second['node_id'], first['node_id'])
        self.assertEqual(config.read_bytes(), original_config)
        stopped = self.call('stop', '--json')
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertFalse(json.loads(stopped.stdout)['running'])
        stopped_again = self.call('stop', '--json')
        self.assertEqual(stopped_again.returncode, 0)
        self.assertEqual(json.loads(stopped_again.stdout)['deployment'], 'already-stopped')
        restarted = self.start(bundle)
        self.assertEqual(restarted['node_id'], first['node_id'])
        self.assertNotEqual(restarted['pid'], first['pid'])
        self.assertEqual(config.read_bytes(), original_config)

    def test_newer_camc_is_retained(self):
        bundle, unused = self.bundle()
        path = self.home / '.cam/camc'
        path.parent.mkdir(mode=0o700)
        path.write_text('print("camc v99.0.0 (newer fixture)")\n')
        path.chmod(0o700)
        before = path.read_bytes()
        self.start(bundle)
        self.assertFalse(path.is_symlink())
        self.assertEqual(path.read_bytes(), before)

    def test_single_copied_file_starts_without_tui_or_checkout(self):
        bundle, unused = self.bundle()
        self.script = self.base / 'server_setup.py'
        shutil.copyfile(str(SCRIPT), str(self.script))
        # No command, no bundle path, no Python packages or Client installation.
        result = self.call('--json')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        value = json.loads(result.stdout)
        self.runtime = Path(value['socket']).parent
        self.assertTrue(value['running'])
        self.assertNotIn('token', result.stdout)
        self.assertTrue((self.home / '.local/bin/cam-server').is_symlink())
        self.assertFalse((self.home / '.config/cam-client').exists())

    def test_legacy_json_install_and_pair_are_idempotent(self):
        bundle, unused = self.bundle()
        request = json.dumps({'bundle': str(bundle), 'client_id': 'standalone-fixture'})
        first = self.call(request)
        self.assertEqual(first.returncode, 0, first.stderr)
        first_value = json.loads(first.stdout)
        self.assertGreaterEqual(len(first_value['token']), 32)
        self.runtime = Path(first_value['socket']).parent
        second = self.call(request)
        self.assertEqual(second.returncode, 0, second.stderr)
        second_value = json.loads(second.stdout)
        self.assertEqual(second_value['node_id'], first_value['node_id'])
        self.assertEqual(second_value['token'], first_value['token'])
        self.assertFalse(second_value['server_changed'])
        public = self.call('status', '--json')
        self.assertEqual(public.returncode, 0)
        self.assertNotIn(first_value['token'], public.stdout)

    def test_camc_tui_and_native_management_reuse_one_identity_process_and_pair(self):
        bundle, manifest = self.bundle()
        first = self.start(bundle)
        original = Path(first['config']).read_bytes()
        previous_token = None
        for native in (False, True, False, True):
            request = dict(manifest, mode='probe', expected_node=first['node_id'],
                           client_id='cross-entry-fixture')
            if not native:
                request['bundle'] = str(bundle)
            result = self.tui_setup(request, native=native)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            paired = json.loads(result.stdout)
            self.assertEqual(paired['node_id'], first['node_id'])
            self.assertFalse(paired['server_changed'])
            if previous_token is not None:
                self.assertEqual(paired['token'], previous_token)
            previous_token = paired['token']
            current = self.call('status', '--json')
            self.assertEqual(current.returncode, 0, current.stdout + current.stderr)
            self.assertEqual(json.loads(current.stdout)['pid'], first['pid'])
            self.assertEqual(Path(first['config']).read_bytes(), original)
        request['restart'] = True
        restarted = self.tui_setup(request, native=True)
        self.assertEqual(restarted.returncode, 0, restarted.stdout + restarted.stderr)
        self.assertTrue(json.loads(restarted.stdout)['server_changed'])
        current = json.loads(self.call('status', '--json').stdout)
        self.assertEqual(current['node_id'], first['node_id'])
        self.assertNotEqual(current['pid'], first['pid'])
        self.assertEqual(Path(first['config']).read_bytes(), original)

    def test_tui_preserves_newer_cli_after_camc_started_server(self):
        bundle, manifest = self.bundle()
        first = self.start(bundle)
        canonical = self.home / '.cam/camc'
        canonical.unlink()
        newer = '#!%s\nprint("camc v99.0.0 (newer personal fixture)")\n' % sys.executable
        canonical.write_text(newer)
        canonical.chmod(0o700)
        for native in (False, True):
            request = dict(manifest, mode='probe', client_id='preserve-fixture')
            if not native:
                request['bundle'] = str(bundle)
            result = self.tui_setup(request, native=native)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(canonical.read_text(), newer)
            self.assertFalse(canonical.is_symlink())
            self.assertEqual(json.loads(self.call('status', '--json').stdout)['pid'], first['pid'])

    def test_regular_tui_reuses_camc_managed_tcp_listener(self):
        bundle, unused = self.bundle()
        first = self.call('start', '--bundle', str(bundle), '--tcp', '--json')
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        before = json.loads(first.stdout)
        self.runtime = Path(before['socket']).parent
        self.assertTrue(before['tcp']['running'])
        result = self.tui_setup({'bundle': str(bundle), 'client_id': 'tcp-entry-fixture'})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        current = self.call('status', '--json')
        self.assertEqual(current.returncode, 0, current.stdout + current.stderr)
        after = json.loads(current.stdout)
        self.assertEqual(after['pid'], before['pid'])
        self.assertEqual(after['node_id'], before['node_id'])
        for key in ('pid', 'port', 'node_id', 'connection_file'):
            self.assertEqual(after['tcp'][key], before['tcp'][key])
        self.assertTrue(after['tcp']['running'])

    def test_tui_embedded_tcp_ignores_stale_pythonpath(self):
        bundle, unused = self.bundle()
        first = self.call('start', '--bundle', str(bundle), '--tcp', '--json')
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        before = json.loads(first.stdout)
        self.runtime = Path(before['socket']).parent
        package = self.base / 'old-sdk/camc_pkg'
        package.mkdir(parents=True)
        (package / '__init__.py').write_text('')
        (package / 'server_tcp.py').write_text('raise RuntimeError("stale TCP module imported")\n')
        with mock.patch.dict(self.env, PYTHONPATH=str(package.parent)):
            result = self.tui_setup({'bundle': str(bundle), 'client_id': 'stale-tcp-fixture'})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        current = self.call('status', '--json')
        self.assertEqual(current.returncode, 0, current.stdout + current.stderr)
        after = json.loads(current.stdout)
        self.assertEqual(after['pid'], before['pid'])
        self.assertEqual(after['node_id'], before['node_id'])
        self.assertEqual(after['tcp']['port'], before['tcp']['port'])
        self.assertTrue(after['tcp']['running'])

    def test_failed_cli_sync_restores_server_entry_config_and_running_service(self):
        bundle, unused = self.bundle()
        first = self.start(bundle)
        config = Path(first['config'])
        original_config = config.read_bytes()
        entry = self.home / '.local/bin/cam-server'
        old_entry = '#!/bin/sh\nif [ "$1" = version ]; then echo "cam-server 0.1.1"; exit; fi\n'
        old_entry += entry.read_text().split('\n', 1)[1]
        entry.unlink()
        entry.write_text(old_entry)
        entry.chmod(0o700)
        # Fail after the Server entry was published, when syncing CLI aliases.
        bad_alias = self.home / 'bin/camc'
        bad_alias.unlink()
        bad_alias.mkdir(mode=0o700)
        failed = self.call('start', '--bundle', str(bundle), '--json')
        self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
        self.assertEqual(entry.read_text(), old_entry)
        self.assertFalse(entry.is_symlink())
        self.assertEqual(config.read_bytes(), original_config)
        current = self.call('status', '--json')
        self.assertEqual(current.returncode, 0, current.stdout + current.stderr)
        state = json.loads(current.stdout)
        self.assertTrue(state['running'])
        self.assertEqual(state['node_id'], first['node_id'])

    def test_missing_manifest_is_explained(self):
        path = self.base / 'cam-server.bundle'
        path.write_bytes(b'not-yet-verified')
        result = self.call('--bundle', str(path))
        self.assertEqual(result.returncode, 2)
        self.assertIn('cam-server.bundle.json', result.stderr)

    def test_repeated_update_failure_can_retry_from_the_running_rollback(self):
        bundle, unused = self.bundle()
        first = self.start(bundle)
        config = Path(first['config'])
        original_config = config.read_bytes()
        entry = self.home / '.local/bin/cam-server'
        # Force a Server update and a late, repairable publication failure.
        old_entry = '#!/bin/sh\nif [ "$1" = version ]; then echo "cam-server 0.1.1"; exit; fi\n'
        old_entry += entry.read_text().split('\n', 1)[1]
        entry.unlink()
        entry.write_text(old_entry)
        entry.chmod(0o700)
        alias = self.home / 'bin/camc'
        alias.unlink()
        alias.mkdir(mode=0o700)
        previous_pid = first['pid']
        for attempt in range(3):
            result = self.call('start', '--bundle', str(bundle), '--json')
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)['setup_error'], 'camc_version_unavailable',
                             'attempt %d: %s' % (attempt + 1, result.stdout))
            status = self.call('status', '--json')
            self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
            current = json.loads(status.stdout)
            self.assertNotEqual(current['pid'], previous_pid)
            self.assertEqual(current['node_id'], first['node_id'])
            self.assertEqual(config.read_bytes(), original_config)
            self.assertEqual(entry.read_text(), old_entry)
            executable = os.readlink('/proc/%d/exe' % current['pid'])
            self.assertFalse(executable.endswith(' (deleted)'), executable)
            previous_pid = current['pid']
        alias.rmdir()
        recovered = self.call('start', '--bundle', str(bundle), '--json')
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        self.assertEqual(json.loads(recovered.stdout)['node_id'], first['node_id'])

    def test_broken_camc_is_not_overwritten(self):
        bundle, unused = self.bundle()
        path = self.home / '.cam/camc'
        path.parent.mkdir(mode=0o700)
        path.write_text('print("unexpected output")\n')
        before = path.read_bytes()
        result = self.call('--bundle', str(bundle), '--json')
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)['setup_error'], 'camc_version_unavailable')
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.home / '.local/bin/cam-server').exists())

    def test_wrong_checksum_does_not_publish(self):
        bundle, manifest = self.bundle()
        manifest['sha256'] = '0' * 64
        Path(str(bundle) + '.json').write_text(json.dumps(manifest))
        result = self.call('--bundle', str(bundle), '--json')
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)['setup_error'], 'bundle_checksum')
        self.assertFalse((self.home / '.local/bin/cam-server').exists())
        self.assertFalse((self.home / '.config/cam-server').exists())

    def test_wrong_cpu_is_rejected_before_running_bundle(self):
        bundle, manifest = self.bundle()
        manifest['target'] = 'differentcpu-unknown-linux-musl'
        Path(str(bundle) + '.json').write_text(json.dumps(manifest))
        result = self.call('--bundle', str(bundle), '--json')
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)['setup_error'], 'unsupported_architecture')
        self.assertFalse((self.home / '.local/bin/cam-server').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
