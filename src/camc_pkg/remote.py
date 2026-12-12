"""Remote execution: SSH to machines, run camc commands, sync files."""

import hashlib
import json
import os
import re
import shlex
import socket
import stat
import subprocess
import sys
import tempfile


def _attach_ssh_prefix(argv):
    """Reuse connection options, discarding the stdio transport command."""
    if (not isinstance(argv, list) or not argv or
            any(not isinstance(a, str) or '\x00' in a for a in argv) or
            os.path.basename(argv[0]) != 'ssh'):
        return None
    values = ('-B', '-b', '-c', '-E', '-F', '-I', '-i', '-J', '-l', '-m', '-o', '-p', '-S')
    flags = ('-4', '-6', '-C', '-a', '-A', '-x', '-X', '-Y', '-q', '-v', '-vv', '-vvv')
    prefix, i = [argv[0]], 1
    while i < len(argv):
        arg = argv[i]
        if arg == '--':
            i += 1
            break
        if not arg.startswith('-'):
            break
        if arg in ('-T', '-t', '-tt', '-n'):
            i += 1  # Attach needs a PTY and live stdin.
        elif arg in values and i + 1 < len(argv):
            value = argv[i + 1]
            if arg == '-o':
                option = value.replace('=', ' ', 1).split()
                if not option or option[0].lower() in (
                        'stdinnull', 'sessiontype', 'remotecommand', 'forkafterauthentication'):
                    return None
                if option[0].lower() == 'requesttty':
                    i += 2
                    continue
            prefix.extend((arg, value))
            i += 2
        elif arg in flags:
            prefix.append(arg)
            i += 1
        else:
            return None  # Opaque wrappers/background/forwarding-only commands.
    if i >= len(argv) or not argv[i] or argv[i].startswith('-'):
        return None
    return prefix + ['-tt', '--', argv[i]]


def choose_attach_target(candidates):
    """An ambiguous interactive attach never picks the first match silently."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError('Ambiguous attach requires an interactive terminal or a qualified target')
    def clean(value):
        return ''.join(c if c.isprintable() else '?' for c in str(value or ''))[:120]
    print('Multiple matches:')
    for i, target in enumerate(candidates, 1):
        print('  %d. %s  %s  %s' % (i, clean(target.get('name')),
                                   clean(target.get('node') or target.get('node_id')),
                                   clean(target.get('agent_id') or '')))
    try:
        answer = input('Attach to number (Enter cancels): ').strip()
    except (EOFError, KeyboardInterrupt):
        answer = ''
    if not answer:
        raise ValueError('Attach cancelled')
    if not answer.isdigit() or not 1 <= int(answer) <= len(candidates):
        raise ValueError('Invalid selection; no terminal attached')
    return candidates[int(answer) - 1]


def _attach_remote_agent(prefix, reference, node):
    """Resolve names/prefixes on the owner, including older remote camc."""
    argv = prefix[:-3] + ['-T', '--', prefix[-1],
                          'exec ~/.cam/camc --json list --local -n 0']
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True, timeout=20)
        if result.returncode:
            raise ValueError('Remote agent lookup failed (exit %d); check the saved SSH connection' % result.returncode)
        agents = json.loads(result.stdout)
        if not isinstance(agents, list) or any(not isinstance(a, dict) or not isinstance(a.get('id'), str) for a in agents):
            raise ValueError('Remote camc returned an invalid agent list')
    except subprocess.TimeoutExpired:
        raise ValueError('Remote agent lookup timed out; no terminal attached')
    def name(agent):
        task = agent.get('task')
        return str((task.get('name') if isinstance(task, dict) else agent.get('name')) or '')
    groups = ([a for a in agents if a['id'] == reference],
              [a for a in agents if a['id'].startswith(reference)],
              [a for a in agents if name(a).lower() == reference.lower()],
              [a for a in agents if name(a).lower().startswith(reference.lower())])
    matches = next((group for group in groups if group), [])
    if not matches and reference.isdigit() and 1 <= int(reference) <= len(agents):
        matches = [agents[int(reference) - 1]]
    if not matches:
        raise ValueError('Agent not found on the selected Node; no terminal attached')
    if len(matches) == 1:
        return matches[0]['id']
    options = [dict(name=name(a), node=node, agent_id=a['id']) for a in matches]
    return choose_attach_target(options)['agent_id']


def ssh_attach(reference, client_config=None):
    """Attach through one saved SSH Node; never change local agent execution."""
    node, separator, agent = reference.rpartition(':')
    if not separator:
        node, agent = None, reference
    if (not agent or (separator and not node) or
            any(ord(c) < 32 or ord(c) == 127 for c in reference)):
        raise ValueError('Expected NODE:AGENT for remote attach')
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError('Remote attach requires an interactive terminal')
    config = client_config or os.path.join(
        os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config'),
        'cam-client', socket.gethostname() + '.json')
    config = os.path.expanduser(config)
    try:
        fd = os.open(config, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'r', encoding='utf-8') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError('CAM Client config must be an owner-only regular file')
            text = stream.read(1024 * 1024 + 1)
            if len(text) > 1024 * 1024:
                raise ValueError('CAM Client config is too large')
            data = json.loads(text)
            endpoints = data.get('endpoints') if isinstance(data, dict) else None
            if not isinstance(endpoints, list) or len(endpoints) > 128:
                raise ValueError('Invalid CAM Client node configuration')
    except OSError:
        raise ValueError('Cannot read CAM Client config; configure a Node or use --client-config FILE')

    profiles, direct = [], []
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            continue
        prefix = _attach_ssh_prefix(endpoint.get('command'))
        labels = [endpoint.get('name'), endpoint.get('node_id')]
        if prefix:
            host = prefix[-1].rsplit('@', 1)[-1]
            labels.extend((host, host.split('.', 1)[0]))
        item = (endpoint, prefix)
        if node and endpoint.get('node_id') == node:
            direct.append(item)
        if node and any(isinstance(label, str) and label and label.lower() == node.lower()
               for label in labels):
            profiles.append(item)
    profiles = direct or profiles
    if not profiles:
        # Server aliases can differ from the Client's display/SSH names.
        # Resolution is read-only; attachment never enters the operation queue.
        from camc_pkg.server_client import CamServerConnection, cam_server_socket
        path = cam_server_socket()
        if path:
            with CamServerConnection(path, timeout=5) as server:
                try:
                    target = server.resolve(node, agent)
                except ValueError as exc:
                    if not getattr(exc, 'candidates', None):
                        raise
                    target = choose_attach_target(exc.candidates)
            profiles = [(e, _attach_ssh_prefix(e.get('command'))) for e in endpoints
                        if isinstance(e, dict) and e.get('node_id') == target['node_id']]
            agent = target['agent_id']
    if not profiles:
        raise ValueError('Remote target is unknown; use NODE:AGENT or connect its CAM Server')
    if len(profiles) > 1:
        options = []
        for endpoint, prefix in profiles:
            label = prefix[-1] if prefix else endpoint.get('node_id')
            if prefix:
                for flag, name in (('-p', 'port'), ('-l', 'user')):
                    if flag in prefix:
                        label += ' %s=%s' % (name, prefix[prefix.index(flag) + 1])
            options.append(dict(name=endpoint.get('name'), node=label,
                                profile=(endpoint, prefix)))
        profiles = [choose_attach_target(options)['profile']]
    prefix = profiles[0][1]
    if not prefix:
        raise ValueError('Node has no supported SSH profile; use local attach or CAM TUI')
    if not re.fullmatch(r'[0-9a-fA-F]{8}', agent):
        agent = _attach_remote_agent(prefix, agent, profiles[0][0].get('name') or prefix[-1])
    command = 'exec ~/.cam/camc attach -- %s' % shlex.quote(agent)
    os.execvp(prefix[0], prefix + [command])


def _ssh_control_path(user, host, port):
    """Compute SSH ControlMaster socket path (matches CamcDelegate)."""
    conn_key = "%s@%s:%s" % (user or "default", host, port or 22)
    conn_hash = hashlib.sha256(conn_key.encode()).hexdigest()[:12]
    return "/tmp/cam-ssh-%s" % conn_hash


def _ssh_conn_opts(machine, control_path=None):
    """SSH connection option list for a machine (-p/-i/-o ...).

    control_path overrides the ControlMaster socket location; the default
    is the shared auto-master path used by ssh_run/scp."""
    port = machine.get("port")
    key_file = machine.get("key_file")
    control = control_path or _ssh_control_path(
        machine.get("user"), machine.get("host"), port)
    opts = []
    if port:
        opts += ["-p", str(port)]
    if key_file:
        opts += ["-i", key_file]
    opts += [
        "-o", "ConnectTimeout=10",
        "-o", "StrictHostKeyChecking=no",
        "-o", "ControlPath=%s" % control,
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=600",
    ]
    return opts


def _ssh_base_cmd(machine):
    """Build base SSH command list for a machine."""
    host = machine.get("host")
    user = machine.get("user")
    cmd = ["ssh"] + _ssh_conn_opts(machine)
    target = "%s@%s" % (user, host) if user else host
    return cmd, target


def ssh_run(machine, remote_cmd, timeout=30, input_data=None):
    """Run a command on a remote machine via SSH.

    Returns (returncode, stdout_str).
    """
    cmd, target = _ssh_base_cmd(machine)
    if input_data:
        cmd += ["-T", target, "bash"]
    else:
        cmd += [target, remote_cmd]
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=timeout,
            input=input_data,
        )
        output = proc.stdout
        if proc.returncode != 0 and not output.strip():
            output = proc.stderr
        return proc.returncode, output
    except subprocess.TimeoutExpired:
        return -1, ""
    except Exception as e:
        return -1, str(e)


def _remote_camc_prefix(machine):
    """Remote camc invocation prefix, honoring per-machine overrides:
    camc_path (default ~/.cam/camc) and remote_home (prefixes HOME=<path>
    so the remote camc reads a different ~/.cam — used for isolated
    deployments and tests)."""
    camc_remote = machine.get("camc_path") or "~/.cam/camc"
    remote_home = machine.get("remote_home")
    env = "HOME=%s " % shlex.quote(remote_home) if remote_home else ""
    return env, camc_remote


def ssh_camc(machine, args, timeout=30):
    """Run a camc command on a remote machine.

    Returns (returncode, stdout_str).
    """
    env, camc_remote = _remote_camc_prefix(machine)
    quoted = " ".join(shlex.quote(a) for a in args)
    # Check for non-ASCII args (Chinese prompts etc)
    has_non_ascii = any(not a.isascii() for a in args)
    if has_non_ascii:
        script = "#!/bin/bash\n%spython3 %s %s\n" % (env, camc_remote, quoted)
        return ssh_run(machine, None, timeout=timeout, input_data=script)
    else:
        remote_cmd = "%spython3 %s %s" % (env, camc_remote, quoted)
        return ssh_run(machine, remote_cmd, timeout=timeout)


def ssh_camc_json(machine, args, timeout=30):
    """Run a camc --json command and parse output."""
    rc, out = ssh_camc(machine, ["--json"] + args, timeout=timeout)
    if rc != 0:
        return None
    try:
        return json.loads(out)
    except (ValueError, TypeError):
        return None


def ssh_ping(machine, timeout=10):
    """Test SSH connectivity to a machine. Returns True if reachable."""
    rc, _ = ssh_run(machine, "echo ok", timeout=timeout)
    return rc == 0


def sync_file(machine, local_path, remote_path, timeout=30):
    """Copy a local file to a remote machine via SSH. Returns True on success."""
    host = machine.get("host")
    user = machine.get("user")
    port = machine.get("port")
    key_file = machine.get("key_file")
    control = _ssh_control_path(user, host, port)
    target = "%s@%s" % (user, host) if user else host

    cmd = ["scp", "-q"]
    if port:
        cmd += ["-P", str(port)]
    if key_file:
        cmd += ["-i", key_file]
    cmd += [
        "-o", "ControlPath=%s" % control,
        "-o", "ControlMaster=auto",
        "-o", "ControlPersist=600",
        "-o", "StrictHostKeyChecking=no",
        local_path, "%s:%s" % (target, remote_path),
    ]
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout)
        return proc.returncode == 0
    except Exception:
        return False


def sync_camc_to_machine(machine, camc_path=None, configs_dir=None):
    """Sync camc binary and configs to a remote machine.

    Returns dict of {filename: status} where status is 'deployed', 'unchanged', or 'failed'.
    """
    from camc_pkg import CAM_DIR, CONFIGS_DIR
    if camc_path is None:
        camc_path = os.path.join(CAM_DIR, "camc")
        if not os.path.exists(camc_path):
            # Development fallback: use the sole generated dist/camc artifact.
            script_dir = os.path.dirname(os.path.abspath(__file__))
            camc_path = os.path.join(os.path.dirname(os.path.dirname(script_dir)),
                                     "dist", "camc")
    if configs_dir is None:
        configs_dir = CONFIGS_DIR

    # Remote layout: honors remote_home / camc_path overrides (isolated
    # deployments, tests); defaults to the classic ~/.cam/camc layout.
    remote_base = "%s/.cam" % machine["remote_home"] if machine.get("remote_home") else "~/.cam"
    remote_camc = machine.get("camc_path") or "%s/camc" % remote_base

    results = {}

    # Ensure remote dirs exist
    ssh_run(machine, "mkdir -p %s/configs %s/logs %s/pids"
            % (remote_base, remote_base, remote_base), timeout=10)

    # Compute local hashes
    def _md5(path):
        if not os.path.exists(path):
            return None
        import hashlib
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
        return h.hexdigest()

    # Get remote hashes
    rc, remote_hashes_raw = ssh_run(machine,
        "md5sum %s %s/configs/*.toml 2>/dev/null || true" % (remote_camc, remote_base),
        timeout=10)
    remote_hashes = {}
    for line in remote_hashes_raw.splitlines():
        parts = line.split()
        if len(parts) == 2:
            remote_hashes[os.path.basename(parts[1])] = parts[0]

    # Sync camc binary
    local_hash = _md5(camc_path)
    if local_hash and local_hash != remote_hashes.get("camc"):
        if sync_file(machine, camc_path, remote_camc):
            ssh_run(machine, "chmod +x %s" % remote_camc, timeout=5)
            results["camc"] = "deployed"
        else:
            results["camc"] = "failed"
    elif local_hash:
        results["camc"] = "unchanged"

    # Sync TOML configs
    if os.path.isdir(configs_dir):
        for fname in os.listdir(configs_dir):
            if not fname.endswith(".toml"):
                continue
            local_path = os.path.join(configs_dir, fname)
            lh = _md5(local_path)
            if lh and lh != remote_hashes.get(fname):
                if sync_file(machine, local_path, "%s/configs/%s" % (remote_base, fname)):
                    results[fname] = "deployed"
                else:
                    results[fname] = "failed"
            elif lh:
                results[fname] = "unchanged"

    # Sync machine's env_setup as context.json. Use scp instead of a
    # remote heredoc because many fleet/DC accounts default to csh/tcsh,
    # where heredoc handling can leave the terminator in the file.
    env_setup = machine.get("env_setup")
    if env_setup:
        ctx_json = json.dumps({"env_setup": env_setup}, indent=2) + "\n"
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="camc-context-", suffix=".json")
            with os.fdopen(fd, "w") as f:
                f.write(ctx_json)
            results["context.json"] = (
                "deployed" if sync_file(machine, tmp_path, "%s/context.json" % remote_base) else "failed")
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    return results
