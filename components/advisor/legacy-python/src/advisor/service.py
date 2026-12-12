"""Opt-in SDK Advisor event loop. Fixed liveness actions; no model authority.

The independent loop needs no CAMC/Cron. An explicit CAMC adapter can opt into
peer liveness. Collection/SDK analysis run in a child, outside the heartbeat loop.
"""
import argparse
import contextlib
import fcntl
import json
import math
import os
import selectors
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
import uuid

from advisor import core as health

DEFAULTS = dict(heartbeat_seconds=10, stale_seconds=180, repair_grace_seconds=10,
                restart_window_seconds=300, max_restarts=5)


def settings(cfg):
    raw = cfg.get('service', {})
    if not isinstance(raw, dict) or set(raw) - set(DEFAULTS):
        raise ValueError('invalid_service_settings')
    result = dict(DEFAULTS, **raw)
    for key, value in result.items():
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 86400:
            raise ValueError('invalid_service_' + key)
    if type(result['max_restarts']) is not int or result['max_restarts'] > 20:
        raise ValueError('invalid_service_max_restarts')
    if result['stale_seconds'] < 3 * result['heartbeat_seconds']:
        raise ValueError('service_stale_too_short')
    return result


def root(cfg):
    return health.lock_path(cfg)[:-5] + '.service'


def path(cfg, name):
    return os.path.join(root(cfg), name)


def record(cfg, name):
    try:
        return health.object_file(path(cfg, name))
    except FileNotFoundError:
        return {}


@contextlib.contextmanager
def locked(cfg, name):
    health.private_dir(os.path.dirname(root(cfg)))
    health.private_dir(root(cfg))
    fd = os.open(path(cfg, name), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('unsafe_service_lock')
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            try:
                yield True
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)


def identity(pid):
    try:
        if type(pid) is not int or pid <= 1 or os.stat('/proc/%d' % pid).st_uid != os.getuid():
            return None
        with open('/proc/%d/stat' % pid) as stream:
            fields = stream.read().rsplit(')', 1)[1].split()
        if fields[0] == 'Z':
            return None
        with open('/proc/%d/cmdline' % pid, 'rb') as stream:
            args = [os.fsdecode(p) for p in stream.read(16384).split(b'\0') if p]
        return dict(start=fields[19], args=args)
    except (OSError, IndexError, ValueError):
        return None


def matches(state):
    proc = identity(state.get('pid'))
    generation = state.get('generation')
    return bool(proc and generation and proc['start'] == state.get('start') and
                any(proc['args'][i:i + 2] == ['--serve', generation]
                    for i in range(len(proc['args']) - 1)))


def command(config_file, *flags):
    return [sys.executable, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), 'adv'),
            '--config', os.path.realpath(config_file)] + list(flags)


def spawn_env(cfg):
    env = dict(os.environ)
    env.update(HOME=cfg['home'], PYTHONPATH=os.path.dirname(os.path.dirname(__file__)))
    return env


def request(cfg, op, timeout=1):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(timeout)
        conn.connect(path(cfg, 'wake.sock'))
        unused, uid, unused2 = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid():
            raise ValueError('foreign_advisor')
        conn.sendall(json.dumps(dict(op=op)).encode() + b'\n')
        data = b''
        while not data.endswith(b'\n'):
            chunk = conn.recv(4096)
            if not chunk or len(data) + len(chunk) > 8192:
                raise ValueError('invalid_advisor_response')
            data += chunk
        return json.loads(data.decode())


def attempt(state, key, opts, now):
    """Persist a bounded restart budget before starting/stopping a peer."""
    entry = state.setdefault(key, {})
    attempts = [t for t in entry.get('attempts', [])
                if now - opts['restart_window_seconds'] < t <= now]
    if now < entry.get('retry_at', 0) or len(attempts) >= opts['max_restarts']:
        return False
    attempts.append(now)
    entry.update(attempts=attempts, retry_at=now + min(60, 2 ** len(attempts)))
    return True


def stop_verified(state):
    if not matches(state):
        return
    os.kill(state['pid'], signal.SIGTERM)
    end = time.monotonic() + 1
    while matches(state) and time.monotonic() < end:
        time.sleep(.02)
    if matches(state):
        os.kill(state['pid'], signal.SIGKILL)


def stop_cycle(state):
    worker = state.get('worker') or {}
    proc = identity(worker.get('pid'))
    if (proc and proc['start'] == worker.get('start') and
            '--service-cycle' in proc['args'] and os.getpgid(worker['pid']) == worker['pid']):
        os.killpg(worker['pid'], signal.SIGKILL)


def enroll(cfg, config_file):
    if cfg.get('camc', {}).get('cron_watchdog', False):
        from advisor.adapters.camc import enroll as enroll_camc
        enroll_camc(cfg, config_file)


def ensure(cfg, config_file, enable=False):
    opts = settings(cfg)
    # The scheduler imports its Home paths once; never repair a different Home.
    if os.path.realpath(cfg['home']) != os.path.realpath(os.path.expanduser('~')):
        raise ValueError('service_home_mismatch')
    with locked(cfg, 'control.lock') as acquired:
        if not acquired:
            return dict(status='busy')
        control = record(cfg, 'control.json')
        if enable:
            if not cfg['enabled']:
                return dict(status='disabled')
            old = control.get('config')
            if control.get('desired') == 'running' and old != os.path.realpath(config_file):
                raise ValueError('different_advisor_config_active')
            control.update(desired='running', config=os.path.realpath(config_file))
            health.save(path(cfg, 'control.json'), control)
            enroll(cfg, config_file)
        if control.get('desired') != 'running' or not cfg['enabled']:
            return dict(status='stopped')
        if control.get('config') != os.path.realpath(config_file):
            raise ValueError('different_advisor_config_active')
        state = record(cfg, 'service.json')
        if not matches(state) and matches(control.get('starting', {})):
            state = control['starting']
        now = time.time()
        if matches(state):
            if 0 <= now - state.get('heartbeat', now) <= opts['stale_seconds']:
                if control.pop('suspect_since', None) is not None:
                    health.save(path(cfg, 'control.json'), control)
                return dict(status='running', pid=state['pid'])
            suspect = control.setdefault('suspect_since', now)
            if now - suspect < opts['repair_grace_seconds']:
                health.save(path(cfg, 'control.json'), control)
                return dict(status='suspect')
        else:
            control.pop('suspect_since', None)
        if not attempt(control, 'advisor_restarts', opts, now):
            return dict(status='backoff')
        health.save(path(cfg, 'control.json'), control)
        stop_verified(state)
        stop_cycle(state)
        generation = uuid.uuid4().hex
        child = subprocess.Popen(command(config_file, '--serve', generation),
            env=spawn_env(cfg), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
        proc = identity(child.pid)
        control['starting'] = dict(pid=child.pid, generation=generation,
                                   start=proc['start'] if proc else None, heartbeat=now)
        health.save(path(cfg, 'control.json'), control)
        # The daemon owns service.json, so a slow parent cannot overwrite its heartbeat.
        return dict(status='starting', pid=child.pid, generation=generation)


def reconcile_cron(cfg, state):
    if not cfg.get('camc', {}).get('cron_watchdog', False):
        return dict(status='disabled')
    from advisor.adapters.camc import reconcile_cron as reconcile
    return reconcile(cfg, state)


def status(cfg):
    state = record(cfg, 'service.json')
    control = record(cfg, 'control.json')
    alive = matches(state)
    stale = alive and not 0 <= time.time() - state.get('heartbeat', 0) <= settings(cfg)['stale_seconds']
    return dict(status=('stale' if stale else 'running' if alive else 'not_running')
                if control.get('desired') == 'running' else 'stopped', **{
                    k: state[k] for k in ('pid', 'heartbeat', 'generation', 'cycle', 'cron',
                                          'last_result', 'config_error') if k in state})


def serve(cfg, config_file, generation):
    """Sleep in select; timer and local messages both wake the same event loop."""
    settings(cfg)
    with locked(cfg, 'instance.lock') as acquired:
        if not acquired:
            return dict(status='already_running')
        if record(cfg, 'control.json').get('desired') != 'running':
            return dict(status='stopped')
        own = identity(os.getpid())
        state = dict(pid=os.getpid(), start=own['start'], generation=generation,
                     heartbeat=time.time(), cycle='idle')
        peer_state = record(cfg, 'peer.json')
        worker = None
        worker_started = 0
        pending = True
        next_cycle = time.monotonic()
        next_beat = 0
        clients = {}
        # Self-pipe wakes select on SIGTERM, including while completely idle.
        reader, writer = socket.socketpair()
        reader.setblocking(False)
        writer.setblocking(False)
        stopping = [False]
        def terminate(signum, frame):
            stopping[0] = True
            try:
                writer.send(b'x')
            except OSError:
                pass
        previous = {sig: signal.signal(sig, terminate) for sig in (signal.SIGTERM, signal.SIGINT)}
        listener = socket.socket(socket.AF_UNIX)
        address = path(cfg, 'wake.sock')
        try:
            if os.path.lexists(address):
                info = os.lstat(address)
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    raise ValueError('unsafe_advisor_socket')
                os.unlink(address)
            listener.bind(address)
            os.chmod(address, 0o600)
            listener.listen(8)
            listener.setblocking(False)
            with selectors.DefaultSelector() as poll:
                poll.register(listener, selectors.EVENT_READ)
                poll.register(reader, selectors.EVENT_READ)
                while not stopping[0]:
                    now = time.monotonic()
                    if now >= next_beat:
                        try:
                            updated = health.config(config_file)
                            if os.path.realpath(updated['home']) != os.path.realpath(cfg['home']):
                                raise ValueError('service_home_changed')
                            settings(updated)
                            cfg = updated
                            state.pop('config_error', None)
                        except (OSError, ValueError, TypeError, KeyError) as exc:
                            state['config_error'] = type(exc).__name__
                        if (not cfg['enabled'] or
                                record(cfg, 'control.json').get('desired') != 'running'):
                            break
                        try:
                            state['cron'] = reconcile_cron(cfg, peer_state)
                        except (OSError, ValueError, RuntimeError) as exc:
                            state['cron'] = dict(status='error', error_type=type(exc).__name__)
                        health.save(path(cfg, 'peer.json'), peer_state)
                        state['heartbeat'] = time.time()
                        next_beat = now + settings(cfg)['heartbeat_seconds']
                    if worker is not None:
                        if worker.poll() is not None:
                            state['last_result'] = dict(exit_code=worker.returncode, at=time.time())
                            worker = None
                            state.pop('worker', None)
                            state['cycle'] = 'idle'
                        elif now - worker_started > cfg['cycle_seconds'] + cfg['model_timeout_seconds'] + 5:
                            worker.terminate()
                            try:
                                worker.wait(timeout=1)
                            except subprocess.TimeoutExpired:
                                os.killpg(worker.pid, signal.SIGKILL)
                                worker.wait()
                            worker = None
                            state.pop('worker', None)
                            state['cycle'] = 'timed_out'
                    if now >= next_cycle:
                        pending = True
                        next_cycle = now + cfg['interval_seconds']
                    if pending and worker is None and 'config_error' not in state:
                        worker = subprocess.Popen(command(config_file, '--service-cycle'),
                            env=dict(spawn_env(cfg), ADVISOR_SERVICE_CYCLE='1'),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
                        worker_started = now
                        state['cycle'] = 'running'
                        proc = identity(worker.pid)
                        state['worker'] = dict(pid=worker.pid, start=proc['start'] if proc else None)
                        pending = False
                        next_cycle = now + cfg['interval_seconds']
                    health.save(path(cfg, 'service.json'), state)
                    # Poll child exit at most once/second, only while a child is active.
                    timeout = max(0, min(next_beat, next_cycle) - time.monotonic())
                    if worker is not None or clients:
                        timeout = min(timeout, 1)
                    for key, mask in poll.select(timeout):
                        conn = key.fileobj
                        if conn is reader:
                            reader.recv(128)
                        elif conn is listener:
                            conn, unused = listener.accept()
                            unused, uid, unused2 = struct.unpack('3i', conn.getsockopt(
                                socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                            if uid != os.getuid() or len(clients) >= 8:
                                conn.close()
                                continue
                            conn.setblocking(False)
                            clients[conn] = [b'', time.monotonic() + 1]
                            poll.register(conn, selectors.EVENT_READ)
                        else:
                            try:
                                data = conn.recv(1024)
                                clients[conn][0] += data
                                if not data or len(clients[conn][0]) > 1024:
                                    raise ValueError('invalid_wake_frame')
                                if b'\n' not in clients[conn][0]:
                                    continue
                                msg = json.loads(clients[conn][0].decode())
                                if not isinstance(msg, dict) or msg != {'op': msg.get('op')}:
                                    raise ValueError('invalid_wake_operation')
                                if msg['op'] == 'wake':
                                    pending = True
                                    next_beat = 0
                                    answer = dict(status='accepted', coalesced=worker is not None)
                                elif msg['op'] == 'status':
                                    answer = dict(status='running', **state)
                                else:
                                    raise ValueError('invalid_wake_operation')
                                conn.send(json.dumps(answer).encode() + b'\n')
                            except (OSError, ValueError, TypeError):
                                pass
                            poll.unregister(conn)
                            clients.pop(conn, None)
                            conn.close()
                    for conn, (unused, deadline) in list(clients.items()):
                        if time.monotonic() >= deadline:
                            poll.unregister(conn)
                            clients.pop(conn)
                            conn.close()
        finally:
            if worker is not None and worker.poll() is None:
                worker.terminate()
                try:
                    worker.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(worker.pid, signal.SIGKILL)
                    worker.wait()
            for conn in clients:
                conn.close()
            listener.close()
            reader.close()
            writer.close()
            if os.path.exists(address):
                os.unlink(address)
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        return dict(status='exited')


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    for flag in ('start', 'ensure', 'stop', 'wake', 'status'):
        action.add_argument('--' + flag, action='store_true')
    action.add_argument('--serve', metavar='GENERATION', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        cfg = health.config(args.config)
        if args.serve:
            result = serve(cfg, args.config, args.serve)
        elif args.ensure and not cfg.get('camc', {}).get('cron_watchdog', False):
            result = dict(status='watchdog_disabled')
        elif args.start or args.ensure:
            result = ensure(cfg, args.config, enable=args.start)
        elif args.stop:
            with locked(cfg, 'control.lock') as acquired:
                if not acquired:
                    raise ValueError('service_control_busy')
                control = record(cfg, 'control.json')
                control['desired'] = 'stopped'
                health.save(path(cfg, 'control.json'), control)
                stop_verified(record(cfg, 'service.json'))
                stop_cycle(record(cfg, 'service.json'))
                stop_verified(control.get('starting', {}))
                result = dict(status='stopped')
        elif args.wake:
            result = request(cfg, 'wake')
        else:
            result = status(cfg)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        print(json.dumps(dict(status='error', error_type=type(exc).__name__)))
        return 1
