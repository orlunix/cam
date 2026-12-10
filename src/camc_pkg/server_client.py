"""camc's local CAM Server connection; never falls back after submission.

Only an explicitly configured/discovered local endpoint enables this path.
The Server owns remote resolution, persistence and result correlation. The
Client relay sees ordinary messages and does not wait for a CLI's result.
"""

import contextlib
import hashlib
import json
import os
import re
import socket
import stat
import sys
import time
import uuid

from camc_pkg.server_protocol import (
    CAM_AGENT_OPERATIONS, CamProtocolError, cam_encode_frame,
    cam_message_expiry, cam_read_frame, validate_cam_envelope, validate_cam_message,
)


def _cam_server_private_json(path, limit=16384, writable_mask=0o077):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & writable_mask:
            raise CamProtocolError('Server connection metadata must be owned by this user and private')
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise CamProtocolError('Server connection metadata is too large')
    return json.loads(raw)


def recover_launcher_server_connection(env=None):
    """Upgrade an existing remote launcher context without restarting its tool.

    A matching current registry identity is required. No Server scanning, host
    guessing or process-environment rewriting is done outside this CLI process.
    A generation, when available, must match; generation-less old identities
    recover only transport selection, never a new sender generation.
    """
    env = os.environ if env is None else env
    if env.get('CAMC_SERVER_CONNECTION') or env.get('CAMC_MESSAGE_WORKER') == '1':
        return False
    agent_id, launch_id = env.get('CAMC_AGENT_ID'), env.get('CAMC_AGENT_LAUNCH_ID')
    address = env.get('CAMC_AGENT_ADDRESS')
    if address and address.rpartition(':')[0].split('.')[0] == socket.gethostname().split('.')[0]:
        return False
    mailbox = None
    if env.get('CAMC_MESSAGE_MAILBOX') and not (agent_id and (launch_id or address)):
        try:
            path = env['CAMC_MESSAGE_MAILBOX']
            info = os.lstat(path)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return False
            mailbox = _cam_server_private_json(os.path.join(path, 'owner.json'))
            if mailbox.get('version') != 1 or not mailbox.get('launch_id'):
                return False
            agent_id = agent_id or mailbox.get('agent_id')
            launch_id = launch_id or mailbox.get('launch_id')
            address = address or '%s:%s' % (mailbox.get('owner'), mailbox.get('agent_id'))
        except (OSError, ValueError, TypeError, AttributeError):
            return False
    if not agent_id or not (launch_id or address):
        return False
    try:
        home = env.get('HOME') or os.path.expanduser('~')
        records = _cam_server_private_json(os.path.join(home, '.cam', 'agents.json'),
                                           limit=16 * 1024 * 1024, writable_mask=0o022)
        matches = [a for a in records if isinstance(a, dict) and a.get('id') == agent_id]
        if len(matches) != 1:
            return False
        agent = matches[0]
        owner = agent.get('hostname')
        if (agent.get('status') != 'alive' or not isinstance(owner, str) or
                not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}', owner) or
                owner.split('.')[0] == socket.gethostname().split('.')[0] or
                (launch_id and launch_id != agent.get('launch_id')) or
                (address and address != '%s:%s' % (owner, agent_id))):
            return False
        if mailbox and (mailbox.get('agent_id') != agent_id or mailbox.get('launch_id') != launch_id):
            return False
        directory = os.path.join(home, '.cam', 'server', 'tcp-' + owner)
        config = _cam_server_private_json(os.path.join(directory, 'server.json'))
        if not config.get('enabled', True):
            return False
        path = os.path.join(directory, 'client.json')
        connection = cam_server_connection_config({'connection_file': path})
        if connection['host'] != owner or connection['node_id'] != config.get('node_id'):
            return False
    except (OSError, ValueError, TypeError, KeyError):
        return False
    env['CAMC_SERVER_CONNECTION'] = path
    env['CAMC_AGENT_ID'] = agent_id
    env['CAMC_AGENT_ADDRESS'] = '%s:%s' % (owner, agent_id)
    if launch_id:
        env['CAMC_AGENT_LAUNCH_ID'] = launch_id
    return True


def resolve_server_endpoint(env=None):
    """Select one entry Server for local, direct TCP and forwarded operations.

    Discovery is local and does not connect, scan hosts or select the target
    Server. Explicit settings win; launcher identity can recover its owner.
    """
    env = os.environ if env is None else env
    if env.get('CAMC_SERVER_CONNECTION'):
        return {'connection_file': env['CAMC_SERVER_CONNECTION']}
    if env.get("CAM_SERVER_SOCKET"):
        return os.path.expanduser(env["CAM_SERVER_SOCKET"])
    recover_launcher_server_connection(env)
    if env.get('CAMC_SERVER_CONNECTION'):
        return {'connection_file': env['CAMC_SERVER_CONNECTION']}
    card = os.path.join(env.get('HOME') or os.path.expanduser("~"), ".cam", "server",
                        "endpoint-%s.json" % socket.gethostname())
    try:
        info = os.stat(card)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            return None
        with open(card, "r") as stream:
            value = json.load(stream)
        return value.get("socket") if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def cam_server_socket(env=None):
    """Compatibility name for callers using the shared endpoint resolver."""
    return resolve_server_endpoint(env)


def _same_server_host(owner, local):
    if owner == local:
        return True
    # A short/FQDN pair is compatible, but equal first labels in two fully
    # qualified domains do not establish that this is the same machine.
    return ('.' not in owner or '.' not in local) and owner.split('.')[0] == local.split('.')[0]


def cam_server_connection_config(endpoint):
    if not isinstance(endpoint, dict):
        return None
    path = endpoint['connection_file']
    cfg = _cam_server_private_json(path)
    if (not isinstance(cfg, dict) or not isinstance(cfg.get('port'), int) or
            not 1024 < cfg['port'] < 65536 or any(not isinstance(cfg.get(k), str) or not cfg[k]
            for k in ('socket', 'host', 'node_id', 'ca', 'cert', 'key'))):
        raise CamProtocolError('invalid launcher Server connection')
    return cfg


def launcher_server_environment(env=None):
    """The owner host, never the execution host, supplies the saved endpoint."""
    env = os.environ if env is None else env
    directory = os.path.join(os.path.expanduser('~'), '.cam', 'server', 'tcp-' + socket.gethostname())
    path = os.path.join(directory, 'client.json')
    config = os.path.join(directory, 'server.json')
    if not os.path.isfile(path) or not os.path.isfile(config):
        return {}
    # A disabled transport must not be inherited by a future remote launch.
    fd = os.open(config, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise CamProtocolError('unsafe launcher Server configuration')
        enabled = json.load(stream).get('enabled', True)
    endpoint = cam_server_connection_config({'connection_file': path}) if enabled else None
    return {'CAMC_SERVER_CONNECTION': path} if endpoint else {}


class CamServerConnection:
    def __init__(self, path, timeout=30):
        self.path, self.timeout = path, timeout
        self.socket = None
        self.stream = None
        self.node_id = None

    def __enter__(self):
        try:
            cfg = cam_server_connection_config(self.path)
            path = cfg['socket'] if cfg else self.path
            remote_owner = cfg and not _same_server_host(cfg['host'], socket.gethostname())
            if remote_owner:
                # The same pathname on another host is another Unix socket.
                # Never contact that host's Server in place of the pinned owner.
                self._connect_tcp(cfg)
            else:
                try:
                    info = os.stat(path)
                    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                        raise CamProtocolError("local Server socket is not owned by this user")
                    self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    self.socket.settimeout(self.timeout)
                    self.socket.connect(path)
                except OSError as exc:
                    if not cfg or exc.errno not in (2, 111):
                        raise
                    if self.socket is not None:
                        self.socket.close()
                    self._connect_tcp(cfg)
            self.stream = self.socket.makefile("rb")
            self.send({"type": "hello", "version": 1, "role": "camc"})
            hello = cam_read_frame(self.stream)
            self.node_id = hello.get("node_id")
            if (hello.get("type") != "hello" or hello.get("version") != 1 or
                    not isinstance(self.node_id, str) or not self.node_id):
                raise CamProtocolError("incompatible local CAM Server")
            if cfg and self.node_id != cfg['node_id']:
                raise CamProtocolError('launcher Server Node identity mismatch')
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def _connect_tcp(self, cfg):
        # Only connection establishment can fall back. A submitted operation
        # is never replayed on a different transport or entry Server.
        ssl = __import__('ssl')
        for name in ('ca', 'cert', 'key'):
            info = os.lstat(cfg[name])
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise CamProtocolError('unsafe launcher TLS credential')
        context = ssl.create_default_context(cafile=cfg['ca'])
        context.options |= ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1
        context.load_cert_chain(cfg['cert'], cfg['key'])
        self.socket = socket.create_connection((cfg['host'], cfg['port']), min(self.timeout, 5))
        self.socket = context.wrap_socket(self.socket, server_hostname=cfg['host'])
        self.socket.settimeout(self.timeout)

    def __exit__(self, *unused):
        if self.stream is not None:
            self.stream.close()
        if self.socket is not None:
            self.socket.close()

    def send(self, frame):
        self.socket.sendall(cam_encode_frame(frame))

    def resolve(self, node, agent):
        self.send({"type": "resolve", "node": node, "agent": agent})
        answer = cam_read_frame(self.stream)
        if answer.get("type") == "ambiguous":
            candidates = answer.get("candidates") or []
            lines = ["ambiguous agent; choose a Node:ID from these candidates:"]
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                label = candidate.get("node") or candidate.get("node_id")
                identity = candidate.get("agent_id")
                if isinstance(label, str) and isinstance(identity, str):
                    lines.append("  %s:%s  %s" % (label, identity, candidate.get("name") or ""))
            problem = CamProtocolError("\n".join(lines))
            problem.candidates = [c for c in candidates if isinstance(c, dict)
                                  and isinstance(c.get('node_id'), str)
                                  and isinstance(c.get('agent_id'), str)]
            raise problem
        if answer.get("type") != "resolved":
            raise CamProtocolError(str(answer.get("error") or "TARGET_UNRESOLVED"))
        target = {"node_id": answer.get("node_id"), "agent_id": answer.get("agent_id")}
        if (not isinstance(target["node_id"], str) or not target["node_id"] or
                (agent is not None and
                 (not isinstance(target["agent_id"], str) or not target["agent_id"]))):
            raise CamProtocolError("TARGET_UNRESOLVED")
        return target

    def discover(self):
        """Read the authorized, current Client directory without sending operations."""
        self.send({"type": "discover"})
        answer = cam_read_frame(self.stream)
        if answer.get("type") != "directory" or not isinstance(answer.get("agents"), list):
            raise CamProtocolError(answer.get("error") or "Server does not support agent discovery; upgrade cam-server")
        for row in answer["agents"]:
            if (not isinstance(row, dict) or
                    not isinstance(row.get("node_id"), str) or not row["node_id"] or
                    not isinstance(row.get("agent_id"), str) or not row["agent_id"]):
                raise CamProtocolError("invalid agent directory")
        return answer

    def publish(self, message):
        """Durable local acceptance for an asynchronous reply."""
        self.send({"type": "publish", "message": message})
        answer = cam_read_frame(self.stream)
        if answer.get("type") != "accepted" or answer.get("message_id") != message["message_id"]:
            raise CamProtocolError(str(answer.get("error") or "reply was not accepted"))

    def submit(self, message, wait_for_reply=False):
        validate_cam_message(message)
        self.send(message)
        return self.await_result(message, wait_for_reply)

    def await_result(self, message, wait_for_reply=False):
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CamProtocolError("result timed out; delivery may be unknown")
            self.socket.settimeout(remaining)
            result = cam_read_frame(self.stream)
            if result.get("type") == "error":
                raise CamProtocolError(str(result.get("error") or "Server rejected request"))
            validate_cam_envelope(result, self.node_id)
            if (message.get("operation") == "message.send" and
                    result.get("operation") == "message.send"):
                if (result.get("reply_to") != message["message_id"] or
                        result["source"].get("node_id") != message["target"]["node_id"] or
                        result["source"].get("agent_id") != message["target"].get("agent_id") or
                        result["target"].get("agent_id") != message["source"].get("agent_id")):
                    raise CamProtocolError("reply source/target mismatch")
                value = result["payload"].get("args", {}).get("text")
                if not isinstance(value, str):
                    raise CamProtocolError("invalid reply text")
                if not wait_for_reply:
                    # An already received business reply proves delivery. It
                    # may overtake the backend's delivery ack; do not report
                    # failure (and tempt callers to send a duplicate task).
                    return "MSG_ID=%s\nSTATUS=sent\n" % message["message_id"], "", 0
                return value + "\n", "", 0
            if (result.get("type") != "message" or
                    result.get("operation") != "operation.result" or
                    result.get("message_id") == message["message_id"] or
                    result.get("reply_to") != message["message_id"]):
                raise CamProtocolError("unrelated or invalid result")
            source, target = result.get("source"), result.get("target")
            if (result.get("version") != 1 or not isinstance(source, dict) or
                    not isinstance(target, dict) or
                    source.get("node_id") != message["target"]["node_id"] or
                    source.get("agent_id") != message["target"]["agent_id"] or
                    target.get("node_id") != self.node_id or
                    target.get("receiver_id") != "operation.results"):
                raise CamProtocolError("result source/target mismatch")
            payload = result.get("payload")
            if not isinstance(payload, dict):
                raise CamProtocolError("missing result payload")
            if payload.get("status") == "pending":
                continue
            if wait_for_reply and payload.get("kind") == "delivery":
                if payload.get("exit_code") == 0:
                    continue
            out, err, code = (payload.get("stdout"), payload.get("stderr"),
                              payload.get("exit_code"))
            if (not isinstance(out, str) or not isinstance(err, str) or
                    type(code) is not int or not 0 <= code <= 255):
                raise CamProtocolError("invalid stdout/stderr/exit_code result")
            if payload.get("status") not in ("ok", "error", "unknown"):
                raise CamProtocolError("invalid result status")
            if payload["status"] in ("unknown", "error") and code == 0:
                raise CamProtocolError("failed or unknown result cannot succeed")
            return out, err, code


def _cam_local_agent(store, ref, hostname=None):
    """Keep local lookup precedence, but never send an ambiguous miss away."""
    def local(agent):
        host = agent.get("hostname")
        return not host or host.split(".", 1)[0] == (hostname or socket.gethostname()).split(".", 1)[0]
    agents = [a for a in store.list() if local(a)]
    for agent in agents:
        if ref in (agent["id"], agent.get("tmux_session"), agent.get("session")):
            return agent
    groups = [[a for a in agents if a["id"].startswith(ref)]]
    names = [(a, ((a.get("task") or {}).get("name") or a.get("name") or "").lower())
             for a in agents]
    groups.extend([[a for a, name in names if name == ref.lower()],
                   [a for a, name in names if name.startswith(ref.lower())]])
    for matches in groups:
        if len(matches) > 1:
            problem = CamProtocolError("ambiguous local agent; choose its full ID:\n" + "\n".join(
                "  %s  %s  %s" % (a["id"], (a.get("task") or {}).get("name") or a.get("name") or "",
                                  a.get("hostname") or socket.gethostname()) for a in matches))
            problem.candidates = [dict(node=a.get('hostname') or socket.gethostname(),
                                       agent_id=a['id'], name=(a.get('task') or {}).get('name') or a.get('name'))
                                  for a in matches]
            raise problem
        if matches:
            return matches[0]
    agent = store.get(ref)  # Preserve legacy numeric-index lookup.
    return agent if agent and local(agent) else None


def cam_server_route(parser, argv, store=None, env=None):
    """Return an exit code if Server routing handled argv, otherwise None."""
    env = os.environ if env is None else env
    path = cam_server_socket(env)
    if "--help" in argv or "-h" in argv:
        return None
    if not path:
        if any(v == "--node" or v.startswith("--node=") for v in argv):
            sys.stderr.write("camc: --node requires a local CAM Server endpoint\n")
            return 2
        return None
    command = next((v for v in argv if not v.startswith("-")), "")
    if command in ("list", "ls") and any(v in argv for v in ("-a", "--all")):
        # Handle here so the legacy bridge cannot intercept --all first.
        from camc_pkg.cli import cmd_list
        cmd_list(parser.parse_args(argv))
        return 0
    if command not in set(CAM_AGENT_OPERATIONS.values()):
        return None
    args = parser.parse_args(argv)
    command = args.command
    if command == "msg" and getattr(args, "msg_cmd", None) != "send":
        return None  # replies/reads are handled by their message-context adapter
    field = ("to" if command == "msg" else
             "agent_id" if command == "status" else "id")
    ref = getattr(args, field, None) if command != "run" else None
    if command == "reboot" and not ref:
        from camc_pkg.cli import _reboot_agent_reference
        ref = _reboot_agent_reference(args)
    node = getattr(args, "node", None) if command == "run" else None
    if command == "run" and not node and not isinstance(path, dict):
        return None
    if command != "run":
        if not ref:
            return None  # preserve local status without an agent argument
        if ":" in ref:
            node, ref = ref.rsplit(":", 1)
            if not node or not ref:
                sys.stderr.write("camc: expected Node:agent\n")
                return 2
        elif not isinstance(path, dict):
            if store is None:
                from camc_pkg.storage import AgentStore
                store = AgentStore()
            try:
                local_agent = _cam_local_agent(store, ref)
                if local_agent is not None:
                    # Shared Home may contain a foreign machine's same-name
                    # record. Dispatch the resolved local ID to the existing
                    # handler, without repeating a global name lookup.
                    setattr(args, field, local_agent["id"])
                    from camc_pkg.cli import (cmd_capture, cmd_status, cmd_send, cmd_key,
                                              cmd_stop, cmd_kill, cmd_rm, cmd_migrate, cmd_msg_send)
                    handlers = {"capture": cmd_capture, "status": cmd_status,
                                "send": cmd_send, "key": cmd_key,
                                "stop": cmd_stop, "kill": cmd_kill,
                                "rm": cmd_rm, "reboot": cmd_migrate, "msg": cmd_msg_send}
                    handlers[command](args)
                    return 0
            except CamProtocolError as exc:
                sys.stderr.write("camc: %s\n" % exc)
                return 2
    message = None
    try:
        default_timeout = getattr(args, "timeout", 600) if command == "msg" and not args.no_wait else 30
        timeout = float(env.get("CAM_SERVER_TIMEOUT", default_timeout))
        if not 0 < timeout <= 86400:
            raise ValueError("CAM_SERVER_TIMEOUT must be between 0 and 86400")
        ids = cam_message_ids() if command == "msg" and args.no_wait else None
        with CamServerConnection(path, timeout) as server:
            if isinstance(path, dict) and command != 'run' and not node:
                # A shared HOME can resolve an owner-local name without a
                # forwarding Client. Execution still occurs through the Server.
                cfg = cam_server_connection_config(path)
                from camc_pkg.storage import AgentStore
                local_agent = _cam_local_agent(store or AgentStore(), ref, hostname=cfg['host'])
                if local_agent:
                    node, ref = server.node_id, local_agent['id']
            if command == "run":
                node = node or server.node_id
                target = server.resolve(node, None)
                from camc_pkg.cli import _gen_agent_id
                target["agent_id"] = _gen_agent_id()
            else:
                target = server.resolve(node, ref)
            values = vars(args).copy()
            for key in ("command", "node", "verbose"):
                values.pop(key, None)
            # An omitted permission override retains the target's policy.
            # Do not send the new optional field to older strict receivers.
            if command in ("run", "reboot") and values.get("autorun") is None:
                values.pop("autorun", None)
            if command in ("run", "reboot") and values.get("proxy") is None:
                values.pop("proxy", None)
            if command == "send":
                from camc_pkg.cli import _send_text_from_args
                values["text"] = _send_text_from_args(args)
                values["file"], values["stdin"] = None, False
            if command == "run":
                values["path"] = os.path.abspath(values["path"])
                if not any(v in ("--tool-launcher", "--tl") or
                           v.startswith(("--tool-launcher=", "--tl=")) for v in argv):
                    values["tool_launcher"] = None  # resolve default on target Node
            if command != "run":
                values[field] = target["agent_id"]
            operation = next(k for k, v in CAM_AGENT_OPERATIONS.items() if v == command)
            message = {"version": 1, "type": "message", "message_id": uuid.uuid4().hex,
                       "source": {"node_id": server.node_id}, "target": target,
                       "operation": operation, "payload": {"args": values},
                       "expires_at": cam_message_expiry(timeout)}
            if command == "msg":
                from camc_pkg.cli import _msg_sender_identity, _msg_ledger_append
                sender = _msg_sender_identity()
                if sender:
                    message["source"]["agent_id"] = sender["sender_id"]
                message["payload"]["expect_response"] = not args.no_wait
                message["thread_id"] = message["message_id"]
                cam_save_message_context(message, "outgoing")
                _msg_ledger_append({"msg_id": message["message_id"], "status": "sent",
                                    "to": args.to, "expect_reply": True,
                                    "server_message": True, "text": args.text})
                cam_record_message_turn(message)
            output, errors, code = server.submit(
                message, wait_for_reply=(command == "msg" and not args.no_wait))
            if command == "msg" and code == 0 and not args.no_wait:
                _msg_ledger_append({"msg_id": message["message_id"],
                                    "status": "replied", "reply": output.rstrip("\n")})
            if ids is not None and code == 0:
                output = cam_short_message_result(output, ids)
            sys.stdout.write(output)
            sys.stderr.write(errors)
            return code
    except (OSError, ValueError, TypeError) as exc:
        correlation = (" (message_id=%s, target=%s:%s)" %
                       (message["message_id"], message["target"]["node_id"],
                        message["target"]["agent_id"])) if message else ""
        sys.stderr.write("camc: CAM Server: %s%s; no legacy retry was attempted\n" %
                         (exc, correlation))
        return 2


def cam_message_context_directory(node_id=None):
    """Shared Home must not mix opposite ends of the same message."""
    directory = os.path.join(os.path.expanduser("~"), ".cam", "server", "messages")
    if node_id is not None:
        directory = os.path.join(directory, hashlib.sha256(node_id.encode("utf-8")).hexdigest())
    return directory


def cam_message_ids(records=None):
    """Known full IDs for CLI abbreviations; never change wire/ledger IDs."""
    if records is None:
        from camc_pkg.cli import _msg_ledger_iter
        records = _msg_ledger_iter()
    ids = {r[key] for r in records for key in ('msg_id', 'message_id', 'reply_to')
           if isinstance(r.get(key), str) and r[key]}
    directory = cam_message_context_directory()
    try:
        nodes = os.listdir(directory)
    except FileNotFoundError:
        return ids
    for node in nodes:
        path = os.path.join(directory, node)
        if not os.path.isdir(path):
            continue
        try:
            names = os.listdir(path)
        except FileNotFoundError:
            continue
        ids.update(name[:-5] for name in names if name.endswith('.json'))
    return ids


def cam_short_message_id(message_id, ids):
    """Eight hex characters normally; extend four at a time on collision."""
    if not re.fullmatch(r'[0-9a-fA-F]{9,128}', message_id):
        return message_id  # Preserve legacy short and opaque IDs verbatim.
    for length in range(8, len(message_id), 4):
        prefix = message_id[:length]
        if not any(other != message_id and other.startswith(prefix) for other in ids):
            return prefix
    return message_id


def cam_resolve_message_id(reference, ids=None):
    """Prefer exact historical IDs; reject ambiguous short references."""
    if ids is None:
        ids = cam_message_ids()
    if reference in ids or not re.fullmatch(r'[0-9a-fA-F]{8,128}', reference):
        return reference
    matches = sorted(value for value in ids if value.startswith(reference))
    if len(matches) > 1:
        raise ValueError("ambiguous message ID '%s'; use a longer ID: %s" %
                         (reference, ', '.join(matches)))
    return matches[0] if matches else reference


def cam_message_references(message_id, ids):
    """Full historical marker plus unambiguous display references for waiting."""
    references = [message_id]
    if re.fullmatch(r'[0-9a-fA-F]{9,128}', message_id):
        ids = set(ids) | {message_id}
        for length in range(8, len(message_id), 4):
            prefix = message_id[:length]
            try:
                if cam_resolve_message_id(prefix, ids) == message_id:
                    references.append(prefix)
            except ValueError:
                pass  # Never let a colliding marker select another message.
    return references


def cam_short_message_result(output, ids):
    """Format CLI control metadata only, never arbitrary reply bodies."""
    pattern = r'(?m)^(MSG_ID|MESSAGE_ID|THREAD_ID|REPLIED_TO)=([0-9a-fA-F]{9,128})$'
    ids = set(ids)
    ids.update(m.group(2) for m in re.finditer(pattern, output))
    return re.sub(pattern,
                  lambda m: '%s=%s' % (m.group(1), cam_short_message_id(m.group(2), ids)),
                  output)


@contextlib.contextmanager
def cam_message_thread_lock(thread_id):
    from camc_pkg.server_protocol import _CAM_MESSAGE_ID
    if not isinstance(thread_id, str) or not _CAM_MESSAGE_ID.fullmatch(thread_id):
        raise CamProtocolError("invalid thread ID")
    # The legacy ledger can itself live on shared Home. Lock across Nodes so
    # each transport message maps to one turn, with a unique local sequence.
    import fcntl
    directory = os.path.join(os.path.expanduser("~"), ".cam", "server", "thread-locks")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(directory, thread_id + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def cam_save_message_context(message, direction):
    """Persist only message correlation; this is not a Client relay table."""
    from camc_pkg.server_protocol import _CAM_MESSAGE_ID
    mid = message.get("message_id", "")
    thread = message.get("thread_id", mid)
    if not all(isinstance(value, str) and _CAM_MESSAGE_ID.fullmatch(value) for value in (mid, thread)):
        raise CamProtocolError("invalid message context ID")
    local = message["target"] if direction == "incoming" else message["source"]
    directory = cam_message_context_directory(local["node_id"])
    os.makedirs(directory, mode=0o700, exist_ok=True)
    # A thread alias must remain a business-message address. An operation
    # result is not a new request and must never become the next reply target.
    context_ids = set((mid, thread)) if message.get("operation") == "message.send" else {mid}
    for context_id in context_ids:
        path = os.path.join(directory, context_id + ".json")
        temporary = path + "." + uuid.uuid4().hex
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump({"direction": direction, "message": message}, stream)
            os.replace(temporary, path)
        finally:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def cam_record_message_turn(message):
    """Map an outgoing transport message to the existing local thread ledger."""
    from camc_pkg.cli import _MSG_SCHEMA, _msg_ledger_append, _msg_thread_seq, _msg_thread_turns
    thread = message.get("thread_id", message["message_id"])
    source, target = message["source"], message["target"]
    text = message["payload"].get("args", {}).get("text")
    if text is None:
        text = message["payload"].get("stdout", "").rstrip("\n")
    with cam_message_thread_lock(thread):
        if any(turn.get("message_id") == message["message_id"] for turn in _msg_thread_turns(thread)):
            return
        _msg_ledger_append({"record": "turn", "schema": _MSG_SCHEMA,
                        "msg_id": thread, "seq": _msg_thread_seq(thread) + 1,
                        "message_id": message["message_id"], "reply_to": message.get("reply_to"),
                        "kind": "message", "text": text,
                        "from_id": source.get("agent_id", ""), "from_name": source.get("name", ""),
                        "to_id": target.get("agent_id", ""), "to_name": target.get("name", ""),
                        "from_node": source["node_id"], "to_node": target["node_id"]})


def cam_server_reply(args):
    from camc_pkg.server_protocol import _CAM_MESSAGE_ID
    if not _CAM_MESSAGE_ID.fullmatch(args.msg_id):
        return None
    try:
        directory = cam_message_context_directory()
        if not any(os.path.isfile(os.path.join(directory, node, args.msg_id + ".json"))
                   for node in os.listdir(directory)):
            return None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError) as exc:
        sys.stderr.write("camc: CAM Server message context: %s\n" % exc)
        return 2
    try:
        ids = cam_message_ids()
        endpoint = cam_server_socket()
        if not endpoint:
            raise CamProtocolError("local CAM Server endpoint is required for this reply")
        with CamServerConnection(endpoint) as server:
            directory = cam_message_context_directory(server.node_id)
            context = _cam_server_private_json(os.path.join(directory, args.msg_id + ".json"),
                                               limit=4 * 1024 * 1024)
            seen = set()
            for unused in range(16):
                original = context["message"]
                if original.get("operation") == "message.send":
                    break
                previous = original.get("reply_to", "")
                if (original.get("operation") != "operation.result" or
                        original.get("payload", {}).get("kind") != "reply" or
                        not isinstance(previous, str) or not _CAM_MESSAGE_ID.fullmatch(previous) or
                        previous in seen):
                    raise CamProtocolError("reply requires a business message or its thread ID")
                seen.add(previous)
                context = _cam_server_private_json(os.path.join(directory, previous + ".json"),
                                                   limit=4 * 1024 * 1024)
            else:
                raise CamProtocolError("reply context chain is too long")
            incoming = context["direction"] == "incoming"
            remote = original["source"] if incoming else original["target"]
            local = original["target"] if incoming else original["source"]
            correlation = original["message_id"]
            from camc_pkg.cli import _msg_sender_identity
            sender = _msg_sender_identity()
            if (not sender and os.environ.get("CAMC_AGENT_ID") and
                    os.environ.get("CAMC_AGENT_LAUNCH_ID")):
                raise CamProtocolError("current agent launch identity could not be verified")
            if sender:
                actor = sender["sender_id"]
                if (original["target"].get("node_id") == server.node_id and
                        original["target"].get("agent_id") == actor):
                    local, remote = original["target"], original["source"]
                elif (original["source"].get("node_id") == server.node_id and
                      original["source"].get("agent_id") == actor):
                    local, remote = original["source"], original["target"]
                    # Repeated updates answer the last peer request, rather
                    # than answering our own preceding outgoing reply. On one
                    # Node the opposite agent also overwrites the direction.
                    correlation = original.get("reply_to")
                    if correlation is not None and (not isinstance(correlation, str) or
                            not _CAM_MESSAGE_ID.fullmatch(correlation)):
                        raise CamProtocolError("invalid previous reply correlation")
                else:
                    raise CamProtocolError("reply context belongs to another agent")
            if server.node_id != local["node_id"]:
                raise CamProtocolError("reply context belongs to another Node")
            message = {"version": 1, "type": "message", "message_id": uuid.uuid4().hex,
                       "source": dict(local),
                       "thread_id": original.get("thread_id", original["message_id"]),
                       "expires_at": cam_message_expiry(86400)}
            if correlation is not None:
                message["reply_to"] = correlation
            if remote.get("agent_id"):
                message.update(target=dict(remote), operation="message.send",
                               payload={"args": {"text": args.text, "to": remote["agent_id"],
                                                 "msg_cmd": "send", "no_wait": True}})
            else:
                message.update(target={"node_id": remote["node_id"], "receiver_id": "operation.results"},
                               operation="operation.result",
                               payload={"status": "ok", "kind": "reply", "stdout": args.text + "\n",
                                        "stderr": "", "exit_code": 0})
            server.publish(message)
            cam_save_message_context(message, "outgoing")
            cam_record_message_turn(message)
            reference = correlation or original["message_id"]
            ids.update((reference, message["message_id"], message["thread_id"]))
            sys.stdout.write(cam_short_message_result(
                "REPLIED_TO=%s\nMESSAGE_ID=%s\nTHREAD_ID=%s\n" %
                (reference, message["message_id"], message["thread_id"]), ids))
            return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.stderr.write("camc: CAM Server reply: %s\n" % exc)
        return 2


def cam_server_wait(args):
    """Wait on the Source Server's durable result without resending a task."""
    from camc_pkg.server_protocol import _CAM_MESSAGE_ID
    if not _CAM_MESSAGE_ID.fullmatch(args.msg_id):
        return None
    directory = cam_message_context_directory()
    try:
        if not any(os.path.isfile(os.path.join(directory, node, args.msg_id + ".json"))
                   for node in os.listdir(directory)):
            return None
    except FileNotFoundError:
        return None
    try:
        endpoint = cam_server_socket()
        if not endpoint:
            raise CamProtocolError("local CAM Server is required to wait on this message")
        timeout = max(5, min(86400, int(getattr(args, "timeout", 600) or 600)))
        with CamServerConnection(endpoint, timeout) as server:
            path = os.path.join(cam_message_context_directory(server.node_id), args.msg_id + ".json")
            info = os.stat(path)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise CamProtocolError("message context must be private")
            with open(path, "r") as stream:
                context = json.load(stream)
            saved = context["message"]
            incoming = context["direction"] == "incoming"
            local = saved["target"] if incoming else saved["source"]
            remote = saved["source"] if incoming else saved["target"]
            if local["node_id"] != server.node_id:
                raise CamProtocolError("wait context belongs to another Node")
            original = {"message_id": args.msg_id, "source": local, "target": remote}
            server.send({"type": "wait", "message_id": args.msg_id, "timeout": timeout})
            output, errors, code = server.await_result(original, wait_for_reply=True)
            if code == 0:
                from camc_pkg.cli import _msg_ledger_append
                _msg_ledger_append({"msg_id": args.msg_id, "status": "replied", "reply": output.rstrip("\n")})
            sys.stdout.write(output)
            sys.stderr.write(errors)
            return code
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.stderr.write("camc: CAM Server wait: %s; original was not resubmitted\n" % exc)
        return 2
