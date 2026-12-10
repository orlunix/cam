"""Managed mutual-TLS transport to the existing CAM Server (Python 3.6).

This process owns no agents, routes or operation retries. Only an authenticated
camc stream is passed to the same-user Unix Server, byte for byte after hello.
"""
import hashlib
import json
import os
import select
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time

VERSION = '1.2.227'


def private(path, directory=False):
    info = os.lstat(path)
    if (info.st_uid != os.getuid() or info.st_mode & 0o077 or
            not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
        raise ValueError('unsafe_tcp_file')


def read(path):
    private(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        return json.load(stream)


def write(path, value):
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def frame(connection):
    # Do not use a buffered file here: it could consume subsequent stream data.
    data = bytearray()
    while len(data) < 4096:
        part = connection.recv(1)
        if not part:
            raise ValueError('tcp_handshake_closed')
        data.extend(part)
        if part == b'\n':
            return json.loads(data.decode('utf-8')), bytes(data)
    raise ValueError('tcp_handshake_too_large')


def context(cfg, server=False):
    for name in ('ca', 'cert', 'key'):
        private(cfg[name])
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH if server else ssl.Purpose.SERVER_AUTH,
                                     cafile=cfg['ca'])
    ctx.options |= ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1
    ctx.load_cert_chain(cfg['cert'], cfg['key'])
    if server:
        ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def connect(cfg, timeout=3, loopback=False):
    raw = socket.create_connection(('127.0.0.1' if loopback else cfg['host'], cfg['port']), timeout)
    try:
        return context(cfg).wrap_socket(raw, server_hostname=cfg['host'])
    except Exception:
        raw.close()
        raise


def probe(cfg):
    with connect(cfg, loopback=True) as stream:
        stream.sendall(b'{"type":"hello","version":1,"role":"camc"}\n')
        hello, unused = frame(stream)
        if hello.get('type') != 'hello' or hello.get('node_id') != cfg['node_id']:
            raise ValueError('tcp_node_mismatch')


def identity(pid, script, config):
    try:
        root = '/proc/%d' % pid
        if os.stat(root).st_uid != os.getuid():
            return None
        with open(root + '/cmdline', 'rb') as stream:
            args = [os.fsdecode(s) for s in stream.read().split(b'\0') if s]
        if args[1:] != [script, 'serve', config]:
            return None
        with open(root + '/stat') as stream:
            fields = stream.read().rsplit(')', 1)[1].split()
        return fields[19] if fields[0] != 'Z' else None
    except (OSError, IndexError, ValueError):
        return None


def integrated_identity(pid, config):
    try:
        root = '/proc/%d' % pid
        if os.stat(root).st_uid != os.getuid():
            return None
        with open(root + '/cmdline', 'rb') as stream:
            args = [os.fsdecode(s) for s in stream.read().split(b'\0') if s]
        if not any(os.path.basename(a) in ('cam-server', 'router_test_node') for a in args[:2]):
            return None
        if not any(args[i:i + 2] == ['--config', config] for i in range(len(args) - 1)) or 'serve' not in args:
            return None
        with open(root + '/stat') as stream:
            fields = stream.read().rsplit(')', 1)[1].split()
        return fields[19] if fields[0] != 'Z' else None
    except (OSError, IndexError, ValueError, TypeError):
        return None


def paths(root, host):
    return os.path.join(root, 'tcp-' + host)


def state(root, host):
    directory = paths(root, host)
    config = os.path.join(directory, 'server.json')
    if not os.path.exists(config):
        return dict(enabled=False, running=False)
    cfg = read(config)
    receipt = os.path.join(directory, 'running.json')
    ready = read(receipt) if os.path.exists(receipt) else {}
    integrated = ready.get('mode') == 'integrated'
    live = (integrated_identity(ready.get('pid', 0), ready.get('server_config')) if integrated else
            identity(ready.get('pid', 0), cfg.get('script', ''), config))
    running = bool(live and live == ready.get('start_time'))
    if running:
        try:
            probe(read(os.path.join(directory, 'client.json')))
        except (OSError, ValueError, KeyError):
            running = False
    return dict(enabled=cfg.get('enabled', True), running=running,
                mode='integrated' if integrated else 'legacy',
                pid=ready.get('pid') if live else None, bind=cfg['bind'], port=cfg['port'],
                host=cfg['host'], node_id=cfg['node_id'], transport_version=ready.get('version'),
                connection_file=os.path.join(directory, 'client.json'),
                certificate_expires=ssl.cert_time_to_seconds(ssl._ssl._test_decode_cert(cfg['cert'])['notAfter']))


def stop(root, host):
    directory = paths(root, host)
    config = os.path.join(directory, 'server.json')
    receipt = os.path.join(directory, 'running.json')
    if not os.path.exists(config) or not os.path.exists(receipt):
        return
    cfg, ready = read(config), read(receipt)
    if ready.get('mode') == 'integrated':
        # The owning Server closes this listener. Never signal the Server via
        # the legacy transport's stop hook or mistake it for a bridge process.
        return
    pid = ready.get('pid', 0)
    expected = ready.get('start_time')
    if expected and identity(pid, cfg['script'], config) == expected:
        os.kill(pid, signal.SIGTERM)
        for unused in range(100):
            if identity(pid, cfg['script'], config) != expected:
                return
            time.sleep(.05)
        raise ValueError('tcp_stop_timeout')


def certificates(directory, host):
    """Generate once, privately; the CA signing key is never retained."""
    if os.path.exists(os.path.join(directory, 'client.key')):
        return
    staging = tempfile.mkdtemp(prefix='.cert-', dir=directory)
    try:
        def run(args):
            subprocess.check_call(['openssl'] + args, cwd=staging, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=30)
        with open(os.path.join(staging, 'ca.cnf'), 'w') as stream:
            stream.write('[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ca\n'
                         '[dn]\nCN=CAM private transport\n[ca]\nbasicConstraints=critical,CA:TRUE\n'
                         'keyUsage=critical,keyCertSign,cRLSign\n')
        run(['req', '-new', '-x509', '-newkey', 'rsa:2048', '-nodes', '-sha256', '-days', '3650',
             '-config', 'ca.cnf', '-keyout', 'ca.key', '-out', 'ca.crt'])
        for role in ('server', 'client'):
            with open(os.path.join(staging, role + '.ext'), 'w') as stream:
                stream.write('basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n'
                             'extendedKeyUsage=' + ('serverAuth\nsubjectAltName=DNS:' + host + '\n'
                                                    if role == 'server' else 'clientAuth\n'))
            run(['req', '-new', '-newkey', 'rsa:2048', '-nodes', '-sha256', '-subj', '/CN=cam-' + role,
                 '-keyout', role + '.key', '-out', role + '.csr'])
            run(['x509', '-req', '-in', role + '.csr', '-CA', 'ca.crt', '-CAkey', 'ca.key',
                 '-CAcreateserial', '-days', '365', '-sha256', '-extfile', role + '.ext', '-out', role + '.crt'])
        # Publish the client key last; it is the completed-credential marker.
        for name in ('ca.crt', 'server.crt', 'server.key', 'client.crt', 'client.key'):
            source = os.path.join(staging, name)
            os.chmod(source, 0o600)
            os.replace(source, os.path.join(directory, name))
    finally:
        import shutil
        shutil.rmtree(staging)


def prepare_integrated(root, host, sock, node, port=None, enable=None):
    """Credential/config preparation only. No listener or child is started."""
    directory = paths(root, host)
    path = os.path.join(directory, 'server.json')
    old = read(path) if os.path.exists(path) else None
    if enable is not True and not old:
        return None, False
    if not host or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-' for c in host):
        raise ValueError('invalid_tcp_hostname')
    if port is not None and (isinstance(port, bool) or not (port == 0 or 1024 < port < 65536)):
        raise ValueError('invalid_tcp_port')
    os.makedirs(directory, mode=0o700, exist_ok=True)
    private(directory, directory=True)
    enabled = enable if enable is not None else (old or {}).get('enabled', True)
    if not enabled and not old:
        return None, False
    if enabled:
        certificates(directory, host)
    cfg = dict(old or {}, enabled=enabled, bind=(old or {}).get('bind', '0.0.0.0'),
               port=port if port is not None else (old or {}).get('port', 0), host=host,
               socket=sock, node_id=node, ca=os.path.join(directory, 'ca.crt'),
               cert=os.path.join(directory, 'server.crt'), key=os.path.join(directory, 'server.key'))
    if cfg != old:
        write(path, cfg)
    return path if enabled else None, cfg != old


def start(root, host, sock, node, source, port=None, enable=None):
    """Explicitly enable once; subsequent Server starts reuse that policy."""
    directory = paths(root, host)
    config = os.path.join(directory, 'server.json')
    old = read(config) if os.path.exists(config) else None
    if enable is None and not old:
        return dict(enabled=False, running=False)
    if enable is False:
        stop(root, host)
        if old:
            old['enabled'] = False
            write(config, old)
        return state(root, host)
    if old and not old.get('enabled', True) and enable is None:
        return state(root, host)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    private(directory, directory=True)
    if not host or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-' for c in host):
        raise ValueError('invalid_tcp_hostname')
    if port is not None and (isinstance(port, bool) or not (port == 0 or 1024 < port < 65536)):
        raise ValueError('invalid_tcp_port')
    certificates(directory, host)
    script = os.path.join(directory, 'transport-' + hashlib.sha256(source.encode()).hexdigest()[:16] + '.py')
    if not os.path.exists(script):
        fd = os.open(script, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(source)
    cfg = dict(enabled=True, bind='0.0.0.0', port=port if port is not None else (old or {}).get('port', 0),
               host=host, socket=sock, node_id=node, script=script,
               ca=os.path.join(directory, 'ca.crt'), cert=os.path.join(directory, 'server.crt'),
               key=os.path.join(directory, 'server.key'))
    current = state(root, host)
    if old == cfg and current['running']:
        return current
    stop(root, host)
    write(config, cfg)
    log_path = os.path.join(directory, 'transport.log')
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'ab', buffering=0) as log:
        private(log_path)
        child = subprocess.Popen([sys.executable, script, 'serve', config], stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=log, start_new_session=True,
                                 close_fds=True)
    for unused in range(60):
        current = state(root, host)
        if current['running'] and current['pid'] == child.pid:
            return current
        if child.poll() is not None:
            raise ValueError('tcp_start_failed')
        time.sleep(.1)
    child.terminate()
    child.wait(timeout=5)
    raise ValueError('tcp_start_timeout')


def serve(config):
    import fcntl
    cfg = read(config)
    directory = os.path.dirname(config)
    private(directory, directory=True)
    ctx = context(cfg, server=True)
    stopping = threading.Event()
    active, guard = set(), threading.Lock()
    slots = threading.BoundedSemaphore(32)
    signal.signal(signal.SIGTERM, lambda *unused: stopping.set())
    signal.signal(signal.SIGINT, lambda *unused: stopping.set())

    # Tie the transport to this actual Server process, not only a socket name.
    # A Server crash/stop also closes its TCP listener; start repairs it later.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as check:
        check.settimeout(3)
        check.connect(cfg['socket'])
        backend_pid, uid, unused = struct.unpack('3i', check.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid():
            raise ValueError('tcp_backend_owner_mismatch')
        check.sendall(b'{"type":"hello","version":1,"role":"camc"}\n')
        hello, unused = frame(check)
        if hello.get('node_id') != cfg['node_id']:
            raise ValueError('tcp_backend_node_mismatch')
    def backend_identity():
        try:
            with open('/proc/%d/stat' % backend_pid) as stream:
                fields = stream.read().rsplit(')', 1)[1].split()
            return fields[19] if fields[0] != 'Z' else None
        except OSError:
            return None
    backend_start = backend_identity()
    lock = os.open(os.path.join(os.path.dirname(cfg['socket']), 'tcp-transport.lock'),
                   os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    if os.fstat(lock).st_uid != os.getuid() or os.fstat(lock).st_mode & 0o077:
        raise ValueError('unsafe_tcp_lock')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def handle(raw):
        tls = unix = None
        try:
            raw.settimeout(5)
            tls = ctx.wrap_socket(raw, server_side=True)
            hello, encoded = frame(tls)
            if hello != dict(type='hello', version=1, role='camc'):
                raise ValueError('tcp_role_not_allowed')
            info = os.stat(cfg['socket'])
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError('tcp_backend_owner_mismatch')
            unix = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            unix.settimeout(5)
            unix.connect(cfg['socket'])
            uid = struct.unpack('3i', unix.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
            if uid != os.getuid():
                raise ValueError('tcp_backend_owner_mismatch')
            unix.sendall(encoded)
            answer, encoded = frame(unix)
            if answer.get('type') != 'hello' or answer.get('node_id') != cfg['node_id']:
                raise ValueError('tcp_backend_node_mismatch')
            tls.sendall(encoded)
            with guard:
                active.update((tls, unix))
            while not stopping.is_set():
                readable = [tls] if tls.pending() else select.select([tls, unix], [], [], .5)[0]
                for incoming in readable:
                    data = incoming.recv(65536)
                    if not data:
                        return
                    (unix if incoming is tls else tls).sendall(data)
        except (OSError, ValueError) as exc:
            # Only the error class; no credentials, payloads or commands.
            print(json.dumps(dict(event='connection_closed', reason=type(exc).__name__)), flush=True)
        finally:
            with guard:
                active.discard(tls)
                active.discard(unix)
            for stream in (unix, tls, raw):
                if stream is not None:
                    stream.close()
            slots.release()

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind((cfg['bind'], cfg['port']))
        listener.listen(32)
        listener.settimeout(.5)
        cfg['port'] = listener.getsockname()[1]
        write(config, cfg)
        client = dict(cfg, cert=os.path.join(directory, 'client.crt'), key=os.path.join(directory, 'client.key'))
        for key in ('script', 'enabled', 'bind'):
            client.pop(key)
        write(os.path.join(directory, 'client.json'), client)
        write(os.path.join(directory, 'running.json'), dict(pid=os.getpid(), version=VERSION,
              start_time=identity(os.getpid(), cfg['script'], config)))
        print(json.dumps(dict(event='listening', host=cfg['host'], port=cfg['port'],
                              node_id=cfg['node_id'], version=VERSION)), flush=True)
        while not stopping.is_set() and backend_identity() == backend_start:
            try:
                raw, unused = listener.accept()
            except socket.timeout:
                continue
            if not slots.acquire(False):
                raw.close()
                continue
            threading.Thread(target=handle, args=(raw,), daemon=True).start()
    finally:
        listener.close()
        with guard:
            for stream in active:
                try:
                    stream.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        os.close(lock)


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] != 'serve':
        sys.exit(2)
    serve(sys.argv[2])
