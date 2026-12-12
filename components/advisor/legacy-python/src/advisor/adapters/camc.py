"""Optional CAMC health collector and Cron adapter (Linux)."""
import datetime
import json
import os
import re
import socket
import shutil
import stat
import subprocess
import sys
import time
from advisor.core import (LIMIT, DEFAULTS, load, read, object_file, save,
                          same_host, epoch, finding)

def processes(deadline=None):
    """One /proc snapshot; never read process environments or report argv."""
    result = {}
    with open('/proc/stat') as stream:
        boot = next(int(line.split()[1]) for line in stream if line.startswith('btime '))
    ticks = os.sysconf('SC_CLK_TCK')
    for name in os.listdir('/proc'):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError('process_snapshot_deadline')
        if not name.isdigit():
            continue
        base = '/proc/' + name
        try:
            if os.stat(base).st_uid != os.getuid():
                continue
            with open(base + '/stat') as stream:
                fields = stream.read().rsplit(')', 1)[1].split()
            if fields[0] == 'Z':
                continue
            with open(base + '/cmdline', 'rb') as stream:
                args = [os.fsdecode(x) for x in stream.read(16384).split(b'\0') if x]
            result[int(name)] = dict(args=args, start=boot + int(fields[19]) / ticks,
                                     generation=fields[19], parent=int(fields[1]))
        except (OSError, ValueError, IndexError):
            continue
    return result


def receive(conn, deadline):
    raw = bytearray()
    while not raw.endswith(b'\n'):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError('probe_timeout')
        conn.settimeout(left)
        piece = conn.recv(4096)
        if not piece or len(raw) + len(piece) > LIMIT:
            raise ValueError('invalid_server_frame')
        raw.extend(piece)
    answer = json.loads(raw.decode())
    if not isinstance(answer, dict):
        raise ValueError('invalid_server_response')
    return answer


def exchange(path, timeout):
    """Only hello + inspect. No agent operations or directory/history scan."""
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(timeout)
        conn.connect(path)
        # Verify the peer's UID, not just a socket filename.
        import struct
        pid, uid, unused = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid():
            raise ValueError('foreign_server')
        for request, expected in ((dict(type='hello', version=1, role='camc'), 'hello'),
                                  (dict(type='inspect'), 'status')):
            conn.sendall(json.dumps(request).encode() + b'\n')
            answer = receive(conn, deadline)
            if answer.get('type') != expected:
                raise ValueError('invalid_server_response')
    return pid, answer


class Collector(object):
    def __init__(self, cfg, proc=None, now=None):
        self.cfg = cfg
        self.home = cfg['home']
        self.host = socket.gethostname()
        self.deadline = time.monotonic() + cfg['cycle_seconds']
        self.proc = processes(self.deadline) if proc is None else proc
        self.now = time.time() if now is None else now
        self.findings = []

    def timeout(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('collection_deadline')
        return min(self.cfg['probe_seconds'], remaining)

    def issue(self, target, code, severity='warning'):
        self.findings.append(finding(target, code, severity))

    def server(self):
        path = self.cfg.get('server_socket')
        cfg = {}
        try:
            card = object_file(os.path.join(self.home, '.cam', 'server', 'service-' + self.host + '.json'))
            cfg = object_file(card['config'])
            path = path or card['socket']
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if not path:
            try:
                path = object_file(os.path.join(self.home, '.cam', 'server',
                                        'endpoint-' + self.host + '.json'))['socket']
            except (OSError, ValueError, KeyError, TypeError):
                self.issue('server', 'not_configured')
                return dict(status='unknown')
        try:
            pid, reply = exchange(path, self.timeout())
            info = self.proc.get(pid, {})
            if cfg.get('node_id') and reply.get('node_id') != cfg['node_id']:
                raise ValueError('wrong_server')
            # SO_PEERCRED ties the response to the actual process generation.
            data = dict(status='responsive', pid=pid, generation=info.get('generation'),
                        backend_configured=bool(reply.get('backend')))
            if not info:
                self.issue('server', 'process_identity_unknown')
            workers = [p for p in self.proc.values() if p['parent'] == pid and (
                '_sdk_worker' in p['args'] or 'camc_pkg.server_worker' in p['args'])]
            if reply.get('backend') and not workers:
                self.issue('server', 'sdk_worker_missing')
            data['sdk_worker_processes'] = len(workers)
            storage = reply.get('storage') or {}
            for field in ('active_messages', 'active_bytes', 'max_messages', 'max_bytes'):
                n = storage.get(field)
                if type(n) is int and n >= 0:
                    data[field] = n
            for active, maximum in (('active_messages', 'max_messages'), ('active_bytes', 'max_bytes')):
                if data.get(maximum, 0) and data.get(active, 0) >= .8 * data[maximum]:
                    self.issue('server', 'queue_pressure')
                    break
            data['queue_age'] = 'unknown'  # inspect does not expose oldest-pending time yet.
            return data
        except (OSError, ValueError, TypeError):
            self.issue('server', 'unreachable', 'error')
            return dict(status='unknown')

    def tcp(self):
        directory = os.path.join(self.home, '.cam', 'server', 'tcp-' + self.host)
        if not os.path.exists(os.path.join(directory, 'server.json')):
            return dict(status='disabled')
        try:
            cfg = object_file(os.path.join(directory, 'server.json'))
            if not cfg.get('enabled', True):
                return dict(status='disabled')
            # Existing mutual-TLS protocol + process-generation verification.
            from camc_pkg.server_tcp import identity, integrated_identity, connect
            receipt = object_file(os.path.join(directory, 'running.json'))
            generation = (integrated_identity(receipt.get('pid', 0), receipt.get('server_config'))
                          if receipt.get('mode') == 'integrated' else
                          identity(receipt.get('pid', 0), cfg['script'], os.path.join(directory, 'server.json')))
            if not generation or generation != receipt.get('start_time'):
                raise ValueError('tcp_identity_mismatch')
            client = object_file(os.path.join(directory, 'client.json'))
            if client.get('node_id') != cfg['node_id'] or client.get('host') != cfg['host']:
                raise ValueError('tcp_context_mismatch')
            deadline = time.monotonic() + self.timeout()
            with connect(client, timeout=self.timeout(), loopback=True) as stream:
                stream.sendall(b'{"type":"hello","version":1,"role":"camc"}\n')
                hello = receive(stream, deadline)
                if hello.get('type') != 'hello' or hello.get('node_id') != cfg['node_id']:
                    raise ValueError('tcp_node_mismatch')
            return dict(status='responsive')
        except (OSError, ValueError, KeyError, TypeError):
            self.issue('tcp', 'unreachable')
            return dict(status='unknown')

    def agent(self, record):
        from camc_pkg.storage import normalize_agent
        record = normalize_agent(dict(record))
        aid = record['id']
        status, state = record['status'], record['state']
        runtime = record.get('runtime') or {}
        result = dict(id=aid, launch_id=record.get('launch_id'), status=status, state=state,
                      phase=record.get('phase'), tool=(record.get('task') or {}).get('tool', record.get('tool')))
        if status == 'dead':
            if state == 'failed':
                self.issue(aid, 'recorded_failure', 'error')
            return result
        started = epoch(record.get('started_at'))
        if record.get('phase') == 'initializing' and started and self.now - started > self.cfg['startup_seconds']:
            self.issue(aid, 'startup_timeout')
        pid = record.get('pid') or record.get('monitor_pid')
        monitor = self.proc.get(pid, {}) if type(pid) is int else {}
        args = monitor.get('args', [])
        bound = any(args[i:i + 2] == ['_monitor', aid] for i in range(len(args) - 1))
        if not bound or (started and monitor['start'] < started - 5):
            if record.get('phase') == 'initializing' and started and self.now - started <= self.cfg['startup_seconds']:
                result['monitor'] = 'initializing'
            else:
                self.issue(aid, 'monitor_missing_or_wrong_generation')
                result['monitor'] = 'unknown'
        else:
            result['monitor'] = dict(pid=pid, generation=monitor['generation'])
            # Log progress is only a suspicion signal; never declares a tool hung.
            try:
                stamp = os.stat(os.path.join(self.home, '.cam', 'logs', 'monitor-' + aid + '.log')).st_mtime
                if self.now - stamp > self.cfg['monitor_stale_seconds']:
                    self.issue(aid, 'monitor_progress_stale')
            except OSError:
                result['monitor']['progress'] = 'unknown'
        launch = record.get('launch_id')
        if launch and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', launch):
            # Use the current generation's deterministic filename; ignore arbitrary
            # custom_launch paths and never consume/delete a monitor's receipt.
            path = os.path.join(self.home, '.cam', 'pids', aid + '.' + launch + '.tool-exit')
            try:
                code = int(read(path, 32).strip())
                result['tool_exit_code'] = code
                self.issue(aid, 'tool_exited_registry_alive', 'error')
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                self.issue(aid, 'exit_receipt_unreadable')
        session = record.get('tmux_session') or record.get('session')
        path = (runtime.get('tmux') or {}).get('socket') or record.get('tmux_socket')
        paths = [path] if path else [os.path.join(root, str(session) + '.sock') for root in (
            '/tmp/cam-sockets', '/tmp/cam-agent-sockets', os.path.join(self.home, '.local/share/cam/sockets'))]
        path = next((p for p in paths if p and os.path.exists(p)), None)
        binary = self.cfg.get('tmux_bin') or shutil.which('tmux')
        if not path or not binary or not isinstance(session, str) or not re.fullmatch(r'[\w-]{1,128}', session):
            self.issue(aid, 'tmux_unavailable')
            result['pane'] = 'unknown'
        else:
            try:
                out = subprocess.check_output([binary, '-S', path, 'list-panes', '-t', session + ':0',
                    '-F', '#{pane_index}|#{pane_pid}|#{pane_dead}|#{pane_current_command}'],
                    stderr=subprocess.DEVNULL, timeout=self.timeout()).decode()
                pane = next(line.split('|') for line in out.splitlines() if line.startswith('0|'))
                if len(pane) != 4:
                    raise ValueError('invalid_pane')
                result['pane'] = 'dead' if pane[2] == '1' else 'present'
                if pane[2] == '1':
                    self.issue(aid, 'pane_dead', 'error')
                elif pane[3] in ('sh', 'bash', 'tcsh', 'csh', 'zsh', 'fish') and record.get('phase') == 'started':
                    self.issue(aid, 'tool_missing_suspected')
            except (OSError, ValueError, StopIteration, subprocess.SubprocessError):
                result['pane'] = 'unknown'
                self.issue(aid, 'tmux_unresponsive')
        # A live ssh/battach pane is not proof of a live remote tool.
        mode = (runtime.get('launcher') or {}).get('transport')
        result['remote_tool'] = 'unknown' if mode in ('ssh', 'battach', 'qsub') else 'not_checked'
        return result

    def collect(self):
        data = dict(schema='cam-health/1', host=self.host, observed_at=self.now,
                    server=self.server(), agents=[], complete=True,
                    coverage=dict(unknown_owner=0, excluded=0, skipped=0))
        data['tcp'] = self.tcp()
        try:
            records = load(os.path.join(self.home, '.cam', 'agents.json'), 16 * LIMIT)
            if not isinstance(records, list):
                raise ValueError('invalid_registry')
        except (OSError, ValueError):
            records = []
            data['complete'] = False
            self.issue('registry', 'unreadable', 'error')
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get('id'), str) or not re.fullmatch(r'[\w-]{1,128}', record['id']):
                self.issue('registry', 'invalid_record')
                data['complete'] = False
                continue
            if not record.get('hostname'):
                data['coverage']['unknown_owner'] += 1
                continue
            if not same_host(record['hostname'], self.host):
                continue
            if record['id'] in self.cfg['exclude']:
                data['coverage']['excluded'] += 1
                continue
            if time.monotonic() >= self.deadline or len(data['agents']) >= self.cfg['max_agents']:
                data['coverage']['skipped'] += 1
                continue
            try:
                before = len(self.findings)
                data['agents'].append(self.agent(record))
                for item in self.findings[before:]:
                    item['launch_id'] = record.get('launch_id')
            except (ValueError, TypeError, AttributeError, KeyError):
                self.issue(record['id'], 'evidence_unavailable')
                data['coverage']['skipped'] += 1
        if data['coverage']['skipped'] or data['coverage']['unknown_owner']:
            self.issue('registry', 'incomplete_coverage')
            data['complete'] = False
        data['findings'] = sorted(self.findings, key=lambda f: f['id'])
        return data



def camc_module(cfg, name):
    """Import only an explicitly selected CAMC SDK, inside the optional adapter."""
    import importlib
    root = cfg.get('camc', {}).get('sdk_root')
    if not root or not os.path.isabs(root) or not os.path.isfile(os.path.join(root, 'camc_pkg/__init__.py')):
        raise ValueError('camc_adapter_sdk_required')
    # The SDK is trusted user-selected code. Never discover another user's or
    # a different installed SDK as an implicit fallback.
    loaded = sys.modules.get('camc_pkg')
    if loaded and os.path.realpath(os.path.dirname(loaded.__file__)) != os.path.realpath(os.path.join(root, 'camc_pkg')):
        raise ValueError('different_camc_sdk_loaded')
    if root not in sys.path:
        sys.path.insert(0, root)
    return importlib.import_module('camc_pkg.' + name)


def enroll(cfg, config_file):
    from advisor import service
    cron = camc_module(cfg, 'cron')
    cron._ensure_runtime_dir()
    save(os.path.join(cron._cron_runtime_dir(), 'advisor.json'), dict(
        home=os.path.realpath(cfg['home']), host=socket.gethostname(),
        python=sys.executable, entry=service.command(config_file)[1],
        config=os.path.realpath(config_file)))


def reconcile_cron(cfg, state):
    from advisor.service import settings, attempt
    cron = camc_module(cfg, 'cron')
    opts = settings(cfg)
    now = time.time()
    if not cron.CronConfig().load().get('enabled', True):
        return dict(status='disabled')
    peer = cron._read_scheduler_state()
    alive = cron._scheduler_pid_matches(peer)
    if alive:
        if not peer.get('advisor_watchdog'):
            return dict(status='legacy_scheduler_requires_restart')
        age = now - peer.get('heartbeat', now)
        if 0 <= age <= opts['stale_seconds']:
            state.pop('suspect_since', None)
            return dict(status='running', pid=peer['pid'])
        suspect = state.setdefault('suspect_since', now)
        if now - suspect < opts['repair_grace_seconds']:
            return dict(status='suspect')
    if not attempt(state, 'cron_restarts', opts, now):
        return dict(status='backoff')
    return cron.ensure_cron_scheduler(wait=False, restart=alive)
