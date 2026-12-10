"""Headless Client control; reuse cam-clientd and its existing Node records."""

import errno
import json
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid


def _client_config(path=None, create=False):
    path = os.path.abspath(os.path.expanduser(path or os.path.join(
        os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config'),
        'cam-client', socket.gethostname() + '.json')))
    if create and not os.path.lexists(path):
        parent = os.path.dirname(path)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        value = dict(client_id='camc-' + uuid.uuid4().hex,
                     runtime_dir='/var/tmp/cam-client-%d' % os.getuid(), endpoints=[])
        fd, temporary = tempfile.mkstemp(prefix='.camc-client-', dir=parent)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(value, stream)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, path)  # Never replace an existing identity.
            except FileExistsError:
                pass
        finally:
            os.unlink(temporary)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return path, None
    with os.fdopen(fd, 'r') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Client config must be an owner-only regular file')
        text = stream.read(1024 * 1024 + 1)
    if len(text) > 1024 * 1024:
        raise ValueError('Client config is too large')
    value = json.loads(text)
    if (not isinstance(value, dict) or
            not isinstance(value.get('client_id'), str) or
            not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', value['client_id']) or
            not isinstance(value.get('runtime_dir'), str) or
            not os.path.isabs(value['runtime_dir']) or
            not isinstance(value.get('endpoints', []), list)):
        raise ValueError('Invalid CAM Client configuration')
    return path, value


def _client_peer(connection, config_path):
    pid, uid, unused = struct.unpack('3i', connection.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
    if uid != os.getuid():
        raise ValueError('Client daemon is not owned by this user')
    with open('/proc/%d/cmdline' % pid, 'rb') as stream:
        argv = [os.fsdecode(a) for a in stream.read().split(b'\0') if a]
    try:
        actual = argv[argv.index('--config') + 1]
    except (ValueError, IndexError):
        raise ValueError('Cannot verify the Client daemon configuration')
    if not os.path.isabs(actual):
        actual = os.path.join(os.readlink('/proc/%d/cwd' % pid), actual)
    if os.path.realpath(actual) != os.path.realpath(config_path):
        raise ValueError('Another Client configuration owns this runtime; use its config or a separate runtime')


def _client_request(path, config, action, args=None, timeout=80):
    identity = uuid.uuid4().hex
    sent = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect(os.path.join(config['runtime_dir'], 'client.sock'))
            _client_peer(connection, path)
            request = dict(version=1, id=identity, action=action, args=args or {})
            sent = True
            connection.sendall(json.dumps(request).encode('utf-8') + b'\n')
            with connection.makefile('rb') as stream:
                raw = stream.readline(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024 or not raw.endswith(b'\n'):
                raise ValueError('Invalid Client daemon response')
            answer = json.loads(raw.decode('utf-8'))
            if not isinstance(answer, dict) or answer.get('id') != identity:
                raise ValueError('Client daemon response ID mismatch')
            if answer.get('error'):
                raise ValueError(str(answer['error']))
            if 'data' not in answer:
                raise ValueError('Missing Client daemon result')
            if action == 'health' and not isinstance(answer['data'], dict):
                raise ValueError('Invalid Client daemon health result')
            return answer['data']
    except (OSError, ValueError) as exc:
        if sent and action not in ('health', 'snapshot'):
            raise ValueError('%s; request %s may have completed. Inspect node list before retrying' % (exc, identity))
        raise


def _client_start(path, config, binary=None):
    try:
        return _client_request(path, config, 'health', timeout=1)
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ECONNREFUSED):
            raise
    sibling = os.path.join(os.path.dirname(os.path.realpath(sys.argv[0])), 'cam-clientd')
    binary = binary or (sibling if os.path.isfile(sibling) else shutil.which('cam-clientd'))
    if not binary or not os.access(binary, os.X_OK):
        raise ValueError('cam-clientd is required; install the matching Client release or use --clientd PATH (cam-tui is not required)')
    runtime = config['runtime_dir']
    os.makedirs(runtime, mode=0o700, exist_ok=True)
    info = os.lstat(runtime)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Client runtime must be an owner-only directory')
    fd = os.open(os.path.join(runtime, 'client.log'),
                 os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'ab') as log:
        info = os.fstat(log.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Client log must be an owner-only regular file')
        child = subprocess.Popen([binary, 'serve', '--config', path], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=log, start_new_session=True)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            return _client_request(path, config, 'health', timeout=.3)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ECONNREFUSED):
                raise
        if child.poll() is not None:
            raise ValueError('Client daemon could not start; inspect client.log (an existing Client may own another runtime)')
        time.sleep(.05)
    raise ValueError('Client startup timed out; inspect node list/client.log before retrying')


def _client_nodes(config, snapshot=None):
    from camc_pkg.remote import _attach_ssh_prefix
    states = {n['node_id']: n for n in (snapshot or {}).get('nodes', []) if isinstance(n, dict) and n.get('node_id')}
    rows = []
    for endpoint in config.get('endpoints', []):
        if not isinstance(endpoint, dict) or not endpoint.get('node_id'):
            raise ValueError('Invalid Client Node record')
        prefix = _attach_ssh_prefix(endpoint.get('command'))
        host = prefix[-1].rsplit('@', 1)[-1] if prefix else (socket.gethostname() if endpoint.get('socket') else '')
        identity = endpoint['node_id']
        rows.append(dict(node_id=identity, name=endpoint.get('name') or host or identity,
                         host=host, ready=states.get(identity, {}).get('ready') is True))
    return rows


def client_control(args):
    """Return a public result and exit code; never print credentials/config."""
    action = args.node_action
    if action not in ('add', 'list', 'sync'):
        raise ValueError('Choose node add, list or sync')
    if action == 'add' and (not 1 <= args.port <= 65535 or not args.host or
                            args.host.startswith('-') or
                            any(c.isspace() or ord(c) < 32 for c in args.host)):
        raise ValueError('Node needs a valid SSH host and port 1-65535')
    path, config = _client_config(getattr(args, 'client_config', None), action == 'add')
    if action == 'list':
        if config is None:
            return [], 0
        try:
            snapshot = _client_request(path, config, 'health', timeout=2)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ECONNREFUSED):
                raise
            snapshot = None
        return _client_nodes(config, snapshot), 0
    if config is None:
        raise ValueError('No Client configuration; use node add HOST first')
    selected = []
    if action == 'sync':
        rows = _client_nodes(config)
        if not rows:
            raise ValueError('No configured Nodes; use node add HOST first')
        reference = (args.node or '').lower()
        selected = [n for n in rows if not reference or reference in (
            n['node_id'].lower(), n['name'].lower(), n['host'].lower(),
            n['host'].split('.')[0].lower())]
        if reference and not selected:
            selected = [n for n in rows if n['node_id'].lower().startswith(reference)]
        if reference and len(selected) != 1:
            raise ValueError('Node is %s; choose a unique name from node list' % ('ambiguous' if selected else 'unknown'))
    _client_start(path, config, getattr(args, 'clientd', None))
    if action == 'add':
        request = dict(host=args.host, port=args.port, user=args.user or '',
                       key=os.path.expanduser(args.key) if args.key else '', name=args.name or '')
        result = _client_request(path, config, 'node.ssh_add', request, timeout=200)
        identity = result.get('node_id') if isinstance(result, dict) else None
        if not isinstance(identity, str) or not identity:
            raise ValueError('Client did not return the added Node identity; inspect node list before retrying')
        selected = [dict(node_id=identity, name=args.name or args.host)]
    results = []
    for node in selected:
        row = dict(node_id=node['node_id'], name=node['name'])
        try:
            result = _client_request(path, config, 'node.sync', dict(node_id=node['node_id']))
            if (not isinstance(result, dict) or result.get('ok') is not True or
                    result.get('node_id') != node['node_id'] or
                    type(result.get('agents_synced')) is not int or
                    result['agents_synced'] < 0):
                raise ValueError('Client does not support scoped Node sync; update cam-clientd')
            row.update(state='ready', agents_synced=result['agents_synced'])
        except (OSError, ValueError) as exc:
            row.update(state='unverified', error='Node remains configured; sync failed: %s' % exc)
        results.append(row)
    failed = sum(n['state'] != 'ready' for n in results)
    return dict(nodes=results, synced=len(results) - failed, failed=failed), 2 if failed else 0
