#!/usr/bin/env python3
"""Standalone, stdlib-only Python 3.6+ CAM Server setup for Linux users.

SSH runs a single-line Python command; the verified release arrives on stdin.
No login credentials or CAM tokens belong in release files or diagnostics.
Human CLI: python3 server_setup.py [start|status|stop] [--bundle FILE].
The existing single-JSON-argument interface is retained for CAM Clients.
"""
import argparse
import fcntl
import hashlib
import io
import json
import os
import platform
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time


def tcp_module():
    source = globals().get('_CAM_SERVER_TCP_SOURCE')
    if source is None:
        try:
            from camc_pkg import server_tcp
            return server_tcp
        except ImportError:
            path = os.path.join(os.path.dirname(__file__), 'server_tcp.py')
            if not os.path.isfile(path):
                raise ValueError('tcp_transport_missing')
            with open(path, encoding='utf-8') as stream:
                source = stream.read()
    # Bootstrap explicitly embeds the matching module. Inherited PYTHONPATH
    # must never replace it with an older, possibly incompatible installation.
    import types
    module = types.ModuleType('camc_server_tcp')
    exec(compile(source, '<camc.server_tcp>', 'exec'), module.__dict__)
    if '__file__' in globals():
        module.__file__ = os.path.join(os.path.dirname(__file__), 'server_tcp.py')
    return module


def tcp_state(root, host):
    if not os.path.exists(os.path.join(root, 'tcp-' + host, 'server.json')):
        return dict(enabled=False, running=False)
    return tcp_module().state(root, host)


def tcp_stop(root, host):
    if os.path.exists(os.path.join(root, 'tcp-' + host, 'server.json')):
        tcp_module().stop(root, host)


def manage_tcp(state, enable=None, port=None):
    if enable is not True and not os.path.exists(os.path.join(state['root'], 'tcp-' + state['host'], 'server.json')):
        return dict(enabled=False, running=False)
    module = tcp_module()
    if (state.get('cfg') or {}).get('tcp_config'):
        current = module.state(state['root'], state['host'])
        if not current.get('running') or current.get('mode') != 'integrated':
            raise ValueError('integrated_tcp_not_ready')
        return current
    source = globals().get('_CAM_SERVER_TCP_SOURCE')
    if source is None:
        with open(module.__file__, encoding='utf-8') as stream:
            source = stream.read()
    root = private_dir(state['root'])
    fd = os.open(os.path.join(root, 'tcp-setup-' + state['host'] + '.lock'),
                 os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as guard:
        if os.fstat(guard.fileno()).st_uid != os.getuid() or os.fstat(guard.fileno()).st_mode & 0o077:
            raise ValueError('unsafe_lock')
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return module.start(root, state['host'], state['socket'], state['cfg']['node_id'],
                            source, port=port, enable=enable)


def supports_integrated_tcp(binary):
    try:
        value = json.loads(subprocess.check_output([binary, 'version', '--json'],
                           stderr=subprocess.DEVNULL, timeout=5).decode())
        return isinstance(value, dict) and value.get('native_tcp') == 1
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError('unsafe_directory')
    return path


def read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError('unsafe_config')
        return json.load(stream)


def write_json(path, data):
    private_dir(os.path.dirname(path))
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(data, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_bytes(path, size=-1):
    with open(path, 'rb') as stream:
        return stream.read(size)


def version(binary):
    if not binary or not os.path.lexists(binary):
        return (0, 0, 0)
    try:
        value = subprocess.check_output([binary, 'version'], stderr=subprocess.DEVNULL, timeout=5).decode().strip()
        match = re.fullmatch(r'cam-server (\d+)\.(\d+)\.(\d+)', value)
        if match:
            return tuple(int(n) for n in match.groups())
    except (OSError, subprocess.SubprocessError):
        pass
    raise ValueError('server_version_unavailable')


def camc_version(binary):
    if not os.path.lexists(binary):
        return (0, 0, 0)
    try:
        header = read_bytes(binary, 256).split(b'\n', 1)[0]
        native = header.startswith(b'\x7fELF') or (header.startswith(b'#!') and b'python' not in header)
        command = [binary] if native else [sys.executable, binary]
        output = subprocess.check_output(command + ['version'],
                                        stderr=subprocess.DEVNULL, timeout=8).decode()
        match = re.search(r'^camc v(\d+)\.(\d+)\.(\d+)(?:\s|$)', output, re.M)
        if match:
            return tuple(int(n) for n in match.groups())
    except (OSError, subprocess.SubprocessError):
        pass
    raise ValueError('camc_version_unavailable')


def sdk_version(backend, server=None):
    if not isinstance(backend, dict):
        return (0, 0, 0)
    try:
        # Match Backend::start: an explicit executable takes precedence over
        # Python fields; the router fallback must not mask a configured SDK.
        if not backend.get('executable') and (backend.get('module_path') or backend.get('python')):
            package = os.path.join(backend.get('module_path', ''), 'camc_pkg')
            if not os.path.isfile(os.path.join(package, 'server_worker.py')):
                return (0, 0, 0)
            with open(os.path.join(package, '__init__.py'), encoding='utf-8') as stream:
                match = re.search(r'^__version__ = "(\d+)\.(\d+)\.(\d+)"', stream.read(), re.M)
            return tuple(int(n) for n in match.groups()) if match else (0, 0, 0)
        executable = backend.get('executable') or server
        if executable:
            try:
                output = subprocess.check_output([executable, 'version', '--json'],
                    stderr=subprocess.DEVNULL, timeout=5).decode()
                value = json.loads(output).get('sdk_version', '')
                if isinstance(value, str) and re.fullmatch(r'\d+\.\d+\.\d+', value):
                    return tuple(map(int, value.split('.')))
            except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
                pass
            return camc_version(executable)
    except (OSError, ValueError, TypeError):
        return (0, 0, 0)
    return (0, 0, 0)


def version_text(value):
    return '.'.join(map(str, value))


def capture_entry(path, root, error='unsafe_camc_entry'):
    entry = dict(path=path, existed=os.path.lexists(path))
    if entry['existed']:
        info = os.lstat(path)
        if info.st_uid != os.getuid() or not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            raise ValueError(error)
        if stat.S_ISLNK(info.st_mode):
            entry['symlink'] = os.readlink(path)
        else:
            fd, backup = tempfile.mkstemp(prefix='entry-before-update-', dir=root)
            os.close(fd)
            shutil.copyfile(path, backup)
            entry.update(backup=backup, mode=stat.S_IMODE(info.st_mode))
    return entry


def sync_camc(home, release, minimum, root, changes):
    """Publish only managed user entries, retaining newer CLI copies."""
    canonical = os.path.join(home, '.cam', 'camc')
    before = camc_version(canonical)
    paths = []
    if before < minimum:
        if not release or camc_version(os.path.join(release, 'camc')) < minimum:
            raise ValueError('missing_camc_release')
        paths.append((canonical, os.path.join(release, 'camc')))
    selected = max(before, minimum)
    for directory in ('.local/bin', 'bin'):
        path = os.path.join(home, directory, 'camc')
        if camc_version(path) < selected:
            paths.append((path, canonical))
    for path, target in paths:
        changes.append(capture_entry(path, root))
        link(target, path)
    if camc_version(canonical) < minimum:
        raise ValueError('camc_not_ready')
    return dict(version=version_text(camc_version(canonical)),
                deployment='installed' if before == (0, 0, 0) else ('updated' if before < minimum else 'current'))


def restore_camc(changes):
    for entry in reversed(changes):
        path = entry['path']
        if not entry['existed']:
            if os.path.lexists(path):
                os.unlink(path)
        elif 'symlink' in entry:
            link(entry['symlink'], path)
        else:
            fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
            os.close(fd)
            try:
                shutil.copyfile(entry['backup'], temporary)
                os.chmod(temporary, entry['mode'])
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)


def existing_pair(cfg, config, client, binary, sock, ready):
    """Do not replace a live Client stream just to re-prove its grant."""
    # Route-advertisement readiness may lag authentication. An existing
    # owner-managed grant is reusable even before its stream advertises routes.
    if not ready:
        return None
    grant = next((g for g in cfg.get('clients', []) if g.get('client_id') == client), None)
    if grant:
        if not grant.get('management'):
            return None
        path = grant['token_file']
        if not os.path.isabs(path):
            path = os.path.join(os.path.dirname(config), path)
    else:
        # Config::pair stores dynamic owner grants separately from static
        # cfg.clients, without rewriting the Server's configured grants.
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', client):
            return None
        path = os.path.join(os.path.dirname(sock), 'paired', client + '.token')
        if not os.path.lexists(path):
            return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('unsafe_config')
        token = stream.read(1025).strip()
    if not 32 <= len(token) <= 1024:
        raise ValueError('invalid_pairing_token')
    return dict(node_id=cfg['node_id'], token=token, socket=sock, binary=os.path.abspath(binary))


def status(binary, path):
    try:
        return json.loads(subprocess.check_output([binary, 'status', '--socket', path],
                         stderr=subprocess.DEVNULL, timeout=3).decode())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def process_identity(pid, config):
    """Match owner, exact config and process start time before signalling."""
    try:
        root = '/proc/%d' % pid
        if os.stat(root).st_uid != os.getuid():
            return None
        with open(root + '/cmdline', 'rb') as stream:
            args = [os.fsdecode(s) for s in stream.read().split(b'\0') if s]
        if 'serve' not in args or '--config' not in args or args[args.index('--config') + 1] != config:
            return None
        executable = os.readlink(root + '/exe')
        # An installed executable may be a script (test fixture/custom install).
        if not any(os.path.basename(a) in ('cam-server', 'router_test_node') for a in args[:2]):
            return None
        with open(root + '/stat') as stream:
            state = stream.read().rsplit(')', 1)[1].split()
        if state[0] == 'Z':
            return None
        return (executable, state[19])
    except (OSError, IndexError, ValueError):
        return None


def managed_process(config):
    found = [(int(p), process_identity(int(p), config)) for p in os.listdir('/proc') if p.isdigit()]
    found = [(p, identity) for p, identity in found if identity]
    if len(found) > 1:
        raise ValueError('multiple_servers')
    return found[0] if found else (None, None)


def stop(pid, identity, config):
    if process_identity(pid, config) != identity:
        raise ValueError('server_identity_changed')
    os.kill(pid, signal.SIGTERM)
    for unused in range(80):
        if process_identity(pid, config) != identity:
            return
        time.sleep(.05)
    raise ValueError('server_stop_timeout')


def link(target, path):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.cam-link-', dir=os.path.dirname(path))
    os.close(fd)
    os.unlink(temporary)
    os.symlink(target, temporary)
    try:
        os.replace(temporary, path)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def install(req, root):
    size = req['size']
    if not isinstance(size, int) or not 0 < size <= 32 * 1024 * 1024:
        raise ValueError('invalid_bundle')
    data = sys.stdin.buffer.read(size + 1) if not req.get('bundle') else read_bytes(req['bundle'], size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != req['sha256']:
        raise ValueError('bundle_checksum')
    releases = private_dir(os.path.join(root, 'releases', req['target']))
    release = os.path.join(releases, 'v%s-%s' % (req['version'], req['sha256'][:12]))
    staging = tempfile.mkdtemp(prefix='.upload-', dir=releases)
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as archive:
            members = archive.getmembers()
            if len(members) > 2048 or sum(m.size for m in members) > 64 * 1024 * 1024:
                raise ValueError('invalid_bundle')
            names = set()
            for item in members:
                parts = item.name.split('/')
                if item.name in names or item.name.startswith('/') or '..' in parts or not item.isfile():
                    raise ValueError('invalid_bundle')
                names.add(item.name)
                if item.name not in ('cam-server', 'camc') and not item.name.startswith('sdk/'):
                    raise ValueError('invalid_bundle')
                destination = os.path.join(staging, item.name)
                os.makedirs(os.path.dirname(destination), mode=0o700, exist_ok=True)
                with open(destination, 'xb') as output:
                    shutil.copyfileobj(archive.extractfile(item), output)
                os.chmod(destination, 0o700 if item.name in ('cam-server', 'camc') else 0o600)
        if version(os.path.join(staging, 'cam-server')) != tuple(map(int, req['version'].split('.'))):
            raise ValueError('bundle_version')
        if req.get('camc_version'):
            camc = os.path.join(staging, 'camc')
            if camc_version(camc) != tuple(map(int, req['camc_version'].split('.'))):
                raise ValueError('bundle_camc_version')
            if req.get('camc_sha256') and hashlib.sha256(read_bytes(camc)).hexdigest() != req['camc_sha256']:
                raise ValueError('bundle_camc_checksum')
        sdk = os.path.join(staging, 'sdk')
        if req.get('sdk_version') and sdk_version(dict(module_path=sdk)) != tuple(map(int, req['sdk_version'].split('.'))):
            raise ValueError('bundle_sdk_version')
        subprocess.check_call([sys.executable, '-B', '-c', 'import sys;sys.path.insert(0,sys.argv[1]);import camc_pkg.server_worker', sdk],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        if os.path.exists(release):
            # Never trust a half-written release left by another uploader.
            for relative in names:
                existing = os.path.join(release, relative)
                if os.path.islink(existing) or not os.path.isfile(existing) or read_bytes(existing) != read_bytes(os.path.join(staging, relative)):
                    raise ValueError('release_conflict')
        else:
            os.rename(staging, release)
        for name, payload in [('cam-server.bundle', data), ('cam-server.bundle.json',
                              json.dumps({k: req[k] for k in ('version', 'target', 'size', 'sha256', 'camc_version', 'sdk_version', 'camc_sha256') if k in req}).encode())]:
            path = os.path.join(release, name)
            if not os.path.exists(path):
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(payload)
        return release
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def run(req):
    if sys.version_info < (3, 6) or platform.system() != 'Linux':
        raise ValueError('requires_linux_python36')
    host = socket.gethostname()
    home = os.path.expanduser('~')
    root = private_dir(os.path.join(home, '.cam', 'server'))
    # A shared Home also shares camc/bin entries and release directories.
    # Serialize setup across hosts, not only within one hostname.
    lock_path = os.path.join(root, 'setup.lock')
    lock = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock, 'r+') as guard:
        if os.fstat(guard.fileno()).st_uid != os.getuid() or os.fstat(guard.fileno()).st_mode & 0o077:
            raise ValueError('unsafe_lock')
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('setup_busy')
        result = ensure(req, root, home, host)
        if not result.get('need_bundle'):
            # Every transport policy change uses this same setup lock. The
            # caller must not replay enable/disable against a stale snapshot.
            result['tcp'] = manage_tcp(local_state(req.get('config')),
                                       enable=req.get('tcp_enable'), port=req.get('tcp_port'))
        return result


def ensure(req, root, home, host):
    config = req.get('config') or os.path.join(os.environ.get('XDG_CONFIG_HOME') or os.path.join(home, '.config'), 'cam-server', host + '.json')
    service_path = os.path.join(root, 'service-' + host + '.json')
    if not req.get('config') and os.path.exists(service_path):
        config = read_json(service_path)['config']
    config = os.path.abspath(config)
    cfg = read_json(config) if os.path.lexists(config) else None
    if req.get('expected_node') and (not cfg or cfg['node_id'] != req['expected_node']):
        raise ValueError('node_identity_mismatch')
    entry = os.path.join(home, '.local', 'bin', 'cam-server')
    binary = entry if os.access(entry, os.X_OK) else shutil.which('cam-server')
    current = version(binary) if binary else (0, 0, 0)
    minimum = tuple(map(int, req['version'].split('.')))
    runtime = (cfg.get('runtime_dir') or '/tmp/cam-server-%d-%s/runtime' %
               (os.getuid(), hashlib.sha256(cfg['node_id'].encode()).hexdigest()[:24])) if cfg else ''
    sock = os.path.join(runtime, 'server.sock')
    ready = status(binary, sock) if binary and cfg else None
    if ready and ready.get('node_id') != cfg['node_id']:
        raise ValueError('node_identity_mismatch')
    backend = cfg.get('backend') if cfg else None
    installed_sdk = sdk_version(backend, binary)
    required_sdk = tuple(map(int, req.get('sdk_version', '0.0.0').split('.')))
    required_camc = tuple(map(int, req.get('camc_version', '0.0.0').split('.')))
    need_sdk = installed_sdk == (0, 0, 0) or installed_sdk < required_sdk
    need_camc = bool(required_camc != (0, 0, 0) and camc_version(os.path.join(home, '.cam', 'camc')) < required_camc)
    pid, identity = managed_process(config) if cfg else (None, None)
    missing_socket = bool(pid and not ready and not os.path.lexists(sock))
    if pid and not ready and not missing_socket and not req.get('restart'):
        # A bounded listener can temporarily refuse status while serving its
        # existing clients. Unreachability alone is not permission to kill it.
        raise ValueError('server_unreachable_use_restart')
    running_version = tuple(map(int, ready['server_version'].split('.'))) if ready and ready.get('server_version') else (version('/proc/%d/exe' % pid) if pid else ((0, 0, 0) if ready else current))
    unhealthy_backend = bool(ready and not ready.get('backend'))
    need = current < minimum or (ready and running_version < minimum) or need_sdk or need_camc
    target = platform.machine() + '-unknown-linux-musl'
    if req['mode'] == 'probe' and need:
        return dict(need_bundle=True, target=target)
    if need and target != req.get('target'):
        raise ValueError('unsupported_architecture')
    release = install(req, root) if need else None
    selected = os.path.join(release, 'cam-server') if current < minimum else binary
    if not selected:
        raise ValueError('missing_binary')
    original = dict(cfg) if cfg else None
    if not cfg:
        subprocess.check_call([selected, 'init', '--config', config], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        cfg = read_json(config)
        runtime = '/tmp/cam-server-%d-%s/runtime' % (os.getuid(), hashlib.sha256(cfg['node_id'].encode()).hexdigest()[:24])
        sock = os.path.join(runtime, 'server.sock')
    # On first installation preserve the initialized Node identity, but never
    # leave an uncommitted TCP pointer behind when startup later fails.
    rollback_config = dict(cfg)
    changed_backend = release is not None and need_sdk
    if changed_backend:
        cfg['backend'] = dict(python=sys.executable, module_path=os.path.join(release, 'sdk'))
    tcp_path = os.path.join(root, 'tcp-' + host, 'server.json')
    # Migrate the legacy bridge only with explicit enablement. A routine sync
    # must not switch transport architecture before the management clients have
    # been upgraded. Once selected, subsequent start/sync retain native TCP.
    native_tcp = supports_integrated_tcp(selected) and (
        req.get('tcp_enable') is True or cfg.get('tcp_config'))
    tcp_before = {}
    changed_tcp = False
    if native_tcp:
        old_tcp = read_json(tcp_path) if os.path.exists(tcp_path) else {}
        enabled = req.get('tcp_enable') if req.get('tcp_enable') is not None else old_tcp.get('enabled', True)
        desired_tcp = tcp_path if enabled else None
        changed_tcp = (cfg.get('tcp_config') != desired_tcp or
                       (req.get('tcp_port') is not None and req['tcp_port'] != old_tcp.get('port')))
        if desired_tcp:
            cfg['tcp_config'] = desired_tcp
        else:
            cfg.pop('tcp_config', None)
        for name in ('server.json', 'client.json', 'running.json'):
            path = os.path.join(os.path.dirname(tcp_path), name)
            tcp_before[path] = read_json(path) if os.path.exists(path) else None
    # An old running process must also be restarted after a shared-home binary
    # update. Query the actual executable, not only today's symlink target.
    restart = bool((ready or pid) and (req.get('restart') or missing_socket or unhealthy_backend or current < minimum or
                                      running_version < minimum or changed_backend or changed_tcp))
    old_binary = binary
    if restart:
        if not pid:
            raise ValueError('unmanaged_server_restart')
        if original:
            write_json(config + '.before-update', original)
        # Preserve the executable inode before replacing a regular-file entry
        # or stopping a process whose binary has already been unlinked.
        backup = private_dir(os.path.join(root, 'previous-' + host))
        # A failed update may be running from an earlier rollback copy. Never
        # replace that path: /proc/PID/exe would become "(deleted)" between
        # identity capture and stop, blocking the next managed restart.
        backup = tempfile.mkdtemp(prefix='generation-', dir=backup)
        old_binary = os.path.join(backup, 'cam-server')
        fd, temporary = tempfile.mkstemp(dir=backup)
        os.close(fd)
        try:
            shutil.copyfile('/proc/%d/exe' % pid, temporary)
            os.chmod(temporary, 0o700)
            os.replace(temporary, old_binary)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    started = None
    stopped = False
    current_link = os.path.join(root, 'current-' + host)
    previous_link = os.readlink(current_link) if os.path.islink(current_link) else None
    published = False
    camc_changes = []
    try:
        if native_tcp:
            module = tcp_module()
            prepared, unused = module.prepare_integrated(root, host, sock, cfg['node_id'],
                                            port=req.get('tcp_port'), enable=req.get('tcp_enable'))
            if prepared:
                # Reject corrupt credentials before stopping a healthy service.
                tls_config = module.read(prepared)
                module.context(tls_config, server=True)
                module.context(dict(tls_config,
                    cert=os.path.join(os.path.dirname(prepared), 'client.crt'),
                    key=os.path.join(os.path.dirname(prepared), 'client.key')))
        if restart:
            tcp_stop(root, host)
            stop(pid, identity, config)
            stopped = True
            ready = None
        if cfg != original:
            write_json(config, cfg)
        if not ready:
            logs = private_dir(os.path.join(root, 'logs'))
            fd = os.open(os.path.join(logs, host + '.log'), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'ab', buffering=0) as log:
                if os.fstat(log.fileno()).st_uid != os.getuid() or os.fstat(log.fileno()).st_mode & 0o077:
                    raise ValueError('unsafe_log')
                started = subprocess.Popen([selected, 'serve', '--config', config], stdin=subprocess.DEVNULL,
                                           stdout=log, stderr=log, start_new_session=True)
            for unused in range(80):
                ready = status(selected, sock)
                if ready:
                    break
                if started.poll() is not None:
                    raise ValueError('server_start_failed')
                time.sleep(.1)
            if not ready or not ready.get('backend') or ready.get('node_id') != cfg['node_id']:
                raise ValueError('server_not_ready')
            write_json(service_path, dict(pid=started.pid, node_id=cfg['node_id'], config=config, socket=sock,
                                         release_dir=release or os.path.dirname(selected)))
        if cfg.get('tcp_config'):
            # A Unix hello is insufficient: verify the actual mTLS identity
            # before committing entries/pairing, while rollback is still active.
            manage_tcp(local_state(config))
        info = None
        if req.get('client_id'):
            info = existing_pair(cfg, config, req['client_id'], selected, sock, ready)
            if info is None:
                info = json.loads(subprocess.check_output([selected, 'pair', '--config', config, '--client-id', req['client_id']],
                                                         stderr=subprocess.DEVNULL, timeout=8).decode())
        if release and current <= minimum:
            # Publish the new entry only after setup and pairing succeed.
            if os.path.lexists(current_link) and not os.path.islink(current_link):
                raise ValueError('unsafe_release_link')
            link(release, current_link)
            published = True
            if current < minimum:
                camc_changes.append(capture_entry(entry, root, 'unsafe_server_entry'))
                link(selected, entry)
        if info:
            info['deployment'] = 'updated' if release else ('started' if started else 'current')
            if required_camc != (0, 0, 0):
                info['camc'] = sync_camc(home, release, required_camc, root, camc_changes)
            info['sdk_version'] = version_text(sdk_version(cfg.get('backend'), selected))
            info['server_changed'] = started is not None
            return info
        result = dict(ok=True, node_id=cfg['node_id'], version=version_text(version(selected)),
                      deployment='updated' if release else ('started' if started else 'current'),
                      sdk_version=version_text(sdk_version(cfg.get('backend'), selected)))
        result['server_changed'] = started is not None
        if required_camc != (0, 0, 0):
            result['camc'] = sync_camc(home, release, required_camc, root, camc_changes)
        return result
    except Exception:
        restore_camc(camc_changes)
        if published:
            if previous_link:
                link(previous_link, current_link)
            else:
                os.unlink(current_link)
        if started and started.poll() is None:
            started.terminate()
            started.wait(timeout=5)
        if restart or cfg != rollback_config:
            write_json(config, rollback_config)
        for path, value in tcp_before.items():
            if value is not None:
                write_json(path, value)
            elif os.path.exists(path):
                os.unlink(path)
        if stopped and old_binary and os.path.isfile(old_binary):
            with open(os.devnull, 'wb') as log:
                recovered = subprocess.Popen([old_binary, 'serve', '--config', config], stdin=subprocess.DEVNULL,
                                             stdout=log, stderr=log, start_new_session=True)
            write_json(service_path, dict(pid=recovered.pid, node_id=original['node_id'], config=config,
                                         socket=sock, release_dir=os.path.dirname(old_binary)))
            for unused in range(60):
                if status(old_binary, sock):
                    manage_tcp(local_state(config))
                    break
                if recovered.poll() is not None:
                    break
                time.sleep(.1)
        raise


def bundle_request(path):
    path = os.path.abspath(os.path.expanduser(path))
    try:
        with open(path + '.json') as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError('invalid_bundle_manifest')
        manifest = json.loads(raw)
    except (OSError, ValueError):
        raise ValueError('invalid_bundle_manifest')
    if not isinstance(manifest, dict):
        raise ValueError('invalid_bundle_manifest')
    req = {k: manifest[k] for k in ('version', 'target', 'size', 'sha256',
                                   'camc_version', 'sdk_version', 'camc_sha256') if k in manifest}
    if (not isinstance(req.get('size'), int) or isinstance(req['size'], bool)
            or not 0 < req['size'] <= 32 * 1024 * 1024
            or not re.fullmatch(r'[a-f0-9]{64}', str(req.get('sha256', '')))
            or not isinstance(req.get('target'), str)
            or not re.fullmatch(r'[A-Za-z0-9_]+-unknown-linux-musl', req['target'])):
        raise ValueError('invalid_bundle_manifest')
    if manifest.get('camc_engine', 'python') != 'python':
        raise ValueError('requires_python_sdk_bundle')
    req.update(bundle=path, mode='install')
    validate_request(req)
    return req


def validate_request(req):
    for field in ('version', 'camc_version', 'sdk_version'):
        if field in req and not re.fullmatch(r'\d+\.\d+\.\d+', str(req[field])):
            raise ValueError('invalid_version')
    if not req.get('version') or req.get('mode') not in ('probe', 'install'):
        raise ValueError('invalid_mode')


def local_state(config=None):
    """Locate this user's host-local service without creating or changing it."""
    home, host = os.path.expanduser('~'), socket.gethostname()
    root = os.path.join(home, '.cam', 'server')
    card = os.path.join(root, 'service-' + host + '.json')
    service = read_json(card) if os.path.lexists(card) else {}
    config = config or service.get('config') or os.path.join(
        os.environ.get('XDG_CONFIG_HOME') or os.path.join(home, '.config'), 'cam-server', host + '.json')
    config = os.path.abspath(os.path.expanduser(config))
    binary = os.path.join(home, '.local', 'bin', 'cam-server')
    if not os.access(binary, os.X_OK):
        binary = shutil.which('cam-server')
    cfg = read_json(config) if os.path.lexists(config) else None
    runtime = (cfg.get('runtime_dir') or '/tmp/cam-server-%d-%s/runtime' %
               (os.getuid(), hashlib.sha256(cfg['node_id'].encode()).hexdigest()[:24])) if cfg else None
    sock = os.path.join(runtime, 'server.sock') if runtime else None
    ready = status(binary, sock) if binary and sock else None
    if ready and ready.get('node_id') != cfg['node_id']:
        raise ValueError('node_identity_mismatch')
    return dict(home=home, host=host, root=root, config=config, binary=binary,
                cfg=cfg, socket=sock, ready=ready, service=service)


def standalone(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('action', nargs='?', default='start', choices=('start', 'status', 'stop', 'restart', 'update'))
    parser.add_argument('--bundle', help='cam-server.bundle with its matching .json manifest')
    parser.add_argument('--config', help='optional Server config; default is current HOME and hostname')
    parser.add_argument('--json', action='store_true', help='emit machine-readable status without credentials')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--tcp', action='store_true', default=None, help='enable managed mutual-TLS access on 0.0.0.0')
    group.add_argument('--no-tcp', dest='tcp', action='store_false', help='disable the TCP transport; keep the Unix Server')
    parser.add_argument('--tcp-port', type=int, help='high TCP port (0 selects one; saved for subsequent starts)')
    args = parser.parse_args(argv)
    if sys.version_info < (3, 6) or platform.system() != 'Linux':
        raise ValueError('requires_linux_python36')
    state = local_state(args.config)
    result = {}
    if (args.tcp is not None or args.tcp_port is not None) and args.action not in ('start', 'restart', 'update'):
        raise ValueError('tcp_options_require_start')
    if args.tcp_port is not None and (args.tcp is False or not (args.tcp_port == 0 or 1024 < args.tcp_port < 65536)):
        raise ValueError('invalid_tcp_port')
    if args.action in ('start', 'restart', 'update'):
        candidates = [args.bundle] if args.bundle else [
            os.path.join(os.path.dirname(os.path.realpath(sys.argv[0])), 'cam-server.bundle'),
            os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cam-server.bundle'),
            os.path.join(state['service'].get('release_dir') or state['root'], 'cam-server.bundle'),
            os.path.join(os.path.dirname(os.path.realpath(state['binary'])), 'cam-server.bundle') if state['binary'] else None]
        bundle = next((p for p in candidates if p and os.path.isfile(os.path.expanduser(p))), None)
        if args.bundle and not bundle:
            raise ValueError('bundle_missing')
        if bundle:
            req = bundle_request(bundle)
        elif state['binary'] and state['cfg']:
            req = dict(version=version_text(version(state['binary'])), mode='install')
        else:
            raise ValueError('bundle_missing')
        req['config'] = state['config']
        req['restart'] = args.action == 'restart'
        # A port implies enablement inside the same rollback transaction. Doing
        # this only in manage_tcp() would start a legacy bridge after ensure().
        req['tcp_enable'] = True if args.tcp_port is not None else args.tcp
        req['tcp_port'] = args.tcp_port
        result = run(req)
        state = local_state(state['config'])
        if not state['ready'] or not state['ready'].get('backend'):
            raise ValueError('server_not_ready')
    elif args.action == 'stop':
        # Use the same shared installation lock as start, and re-read after it.
        root = private_dir(state['root'])
        fd = os.open(os.path.join(root, 'setup.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'r+') as guard:
            if os.fstat(guard.fileno()).st_uid != os.getuid() or os.fstat(guard.fileno()).st_mode & 0o077:
                raise ValueError('unsafe_lock')
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state = local_state(state['config'])
            tcp_stop(state['root'], state['host'])
            pid, identity = managed_process(state['config'])
            if pid:
                stop(pid, identity, state['config'])
            elif state['ready']:
                raise ValueError('unmanaged_server_restart')
            state = local_state(state['config'])
        result['deployment'] = 'stopped' if pid else 'already-stopped'
    if 'tcp' not in result:
        result['tcp'] = tcp_state(state['root'], state['host'])
    pid, unused = managed_process(state['config'])
    result.update(ok=True, running=bool(state['ready']), hostname=state['host'], pid=pid,
                  config=state['config'], socket=state['socket'],
                  node_id=state['cfg']['node_id'] if state['cfg'] else None,
                  server_version=state['ready'].get('server_version') if state['ready'] else None)
    result['health'] = (('failed' if pid else 'stopped') if not result['running'] else
                        ('degraded' if not state['ready'].get('backend') or
                         (result['tcp']['enabled'] and not result['tcp']['running']) else 'ready'))
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print('CAM Server: %s%s' % ('running' if result['running'] else ('unreachable' if pid else 'stopped'),
                                  ' (PID %s)' % pid if pid else ''))
        print('Health: %s' % result['health'])
        print('Host: %s\nConfig: %s' % (state['host'], state['config']))
        if state['socket']:
            print('Socket: %s' % state['socket'])
        tcp = result['tcp']
        if tcp['enabled']:
            print('TCP/TLS: %s (%s:%s; listening on %s)' % (
                'running' if tcp['running'] else 'stopped', tcp['host'], tcp['port'], tcp['bind']))
    return 3 if args.action == 'status' and result['health'] != 'ready' else 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if not argv or not argv[0].lstrip().startswith('{'):
            return standalone(argv)
        req = json.loads(argv[0])
        if req.get('bundle'):
            req.update(bundle_request(req['bundle']))
        validate_request(req)
        print(json.dumps(run(req)))
        return 0
    except Exception as exc:
        # Only controlled error codes cross the UI boundary. Exception text,
        # subprocess stdout and configuration may contain private material.
        code = str(exc) if isinstance(exc, ValueError) and re.fullmatch('[a-z_]+', str(exc)) else 'setup_failed'
        if (argv and argv[0].lstrip().startswith('{')) or '--json' in argv:
            print(json.dumps(dict(setup_error=code)))
        else:
            messages = {'bundle_missing': 'First use needs cam-server.bundle and its .json manifest. Place them beside this script or use --bundle FILE.',
                        'requires_python_sdk_bundle': 'This Python installer needs a release containing the Python 3.6-compatible SDK.',
                        'invalid_bundle_manifest': 'The release needs a valid matching cam-server.bundle.json manifest.',
                        'setup_busy': 'Another setup is in progress for this Home; retry after it finishes.',
                        'server_unreachable_use_restart': 'Existing managed Server is not responding and was kept running. Retry after active connections finish, or use restart explicitly.',
                        'camc_version_unavailable': 'Existing camc version could not be verified; it was not replaced.',
                        'server_version_unavailable': 'Existing CAM Server version could not be verified; it was not replaced.'}
            sys.stderr.write('cam-server setup: %s\n' % messages.get(code, code))
        return 2


if __name__ == '__main__':
    sys.exit(main())
