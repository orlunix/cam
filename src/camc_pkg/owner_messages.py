"""Private shared-Home message requests, executed by the tmux owner's monitor.

This is a file mailbox, not a Unix socket on NFS. Only msg operations are
accepted. Claim-before-execute and launch fencing prevent automatic replay;
a crashed consumer leaves an explicitly unknown outcome, never a retry.
"""

import fcntl
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import time
import uuid


_OWNER_MSG_ACTIONS = frozenset(("send", "reply", "wait", "read", "show", "list"))
_OWNER_MSG_ID = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
_OWNER_MSG_LIMIT = 1024 * 1024
_OWNER_MSG_OUTPUT_LIMIT = 64 * 1024  # JSON escaping still fits the result limit.


def _owner_private(path, directory=False):
    info = os.lstat(path)
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("owner message mailbox must be private and owned by this user")


def _owner_read(path):
    _owner_private(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_SH)
        value = stream.read(_OWNER_MSG_LIMIT + 1)
    if len(value.encode("utf-8")) > _OWNER_MSG_LIMIT:
        raise ValueError("owner message exceeds 1 MiB")
    return json.loads(value)


def _owner_write(path, value):
    temporary = path + "." + uuid.uuid4().hex + ".tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _owner_update(path, value):
    """Update a pre-existing inode under an NFS lock, avoiding negative caches.

    Requests publish by rename. Heartbeats and responses keep the inode the
    reader already opened; flock also invalidates NFS data caches before read.
    """
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("owner message result must be private")
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        stream.truncate(0)
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())


def prepare_owner_message_mailbox(agent_id, launch_id, owner):
    if not all(isinstance(v, str) and _OWNER_MSG_ID.fullmatch(v)
               for v in (agent_id, launch_id)):
        raise ValueError("owner messaging requires an agent ID and launch ID")
    root = os.path.expanduser("~/.cam/owner-messages")
    os.makedirs(root, mode=0o700, exist_ok=True)
    _owner_private(root, directory=True)
    path = os.path.join(root, agent_id + "." + launch_id)
    os.makedirs(path, mode=0o700, exist_ok=True)
    _owner_private(path, directory=True)
    # Never refresh a live consumer's heartbeat from a repeated preparation.
    if not os.path.exists(os.path.join(path, "owner.json")):
        _owner_write(os.path.join(path, "owner.json"), {
            "version": 1, "agent_id": agent_id, "launch_id": launch_id,
            "owner": owner, "heartbeat": 0})
    return path


def owner_message_route(parser, argv, env=None):
    """Return None for ordinary local CLI use; relay launched tools' messages."""
    env = os.environ if env is None else env
    path = env.get("CAMC_MESSAGE_MAILBOX")
    if "--help" in argv or "-h" in argv:
        return None
    command = next((v for v in argv if not v.startswith("-")), "")
    if command != "msg":
        return None
    if env.get('CAMC_SERVER_CONNECTION'):
        # A send/correlated reply uses the authenticated Server, without a
        # monitor dependency. Legacy inbox reads keep their existing adapter.
        action = next((v for v in argv[list(argv).index('msg') + 1:] if not v.startswith('-')), '')
        if action in ('send', 'reply', 'wait'):
            return None
    if env.get("CAMC_MESSAGE_WORKER") == "1":
        from camc_pkg.cli import _msg_sender_identity
        _msg_sender_identity()  # Fence replies/reads too, before any submission.
        return None
    if not path:
        return None
    address = env.get("CAMC_AGENT_ADDRESS", "")
    owner, separator, agent_id = address.rpartition(":")
    if (separator and owner.split(".", 1)[0] == socket.gethostname().split(".", 1)[0]
            and env.get("TMUX")):
        from camc_pkg.cli import _msg_sender_identity
        sender = _msg_sender_identity(tmux_only=True)
        if sender and sender.get("sender_id") == agent_id:
            return None  # Preserve only a verified, accessible local pane.
    args = parser.parse_args(argv)
    if args.msg_cmd not in _OWNER_MSG_ACTIONS:
        return None
    request_id, submitted = uuid.uuid4().hex, False
    pending = os.path.join(path, request_id + ".pending")
    try:
        _owner_private(path, directory=True)
        _owner_private(os.path.dirname(path), directory=True)
        card = _owner_read(os.path.join(path, "owner.json"))
        if (card.get("version") != 1 or card.get("agent_id") != agent_id or
                agent_id != env.get("CAMC_AGENT_ID") or card.get("owner") != owner or
                card.get("launch_id") != env.get("CAMC_AGENT_LAUNCH_ID")):
            raise ValueError("owner message identity or launch does not match")
        ready_deadline = time.monotonic() + 5
        while time.time() - card.get("heartbeat", 0) > 30:
            if time.monotonic() >= ready_deadline or card.get("closed"):
                raise ValueError("owner monitor unavailable; update/restart the owner's monitor")
            time.sleep(0.2)
            card = _owner_read(os.path.join(path, "owner.json"))
        if sum(name.endswith(".pending") for name in os.listdir(path)) >= 32:
            raise ValueError("owner message queue is busy; no request submitted")
        timeout = (max(5, min(int(args.timeout), 86400))
                   if hasattr(args, "timeout") and not getattr(args, "no_wait", False) else 30)
        value = {"argv": list(argv)[list(argv).index("msg"):],
                 "launch_id": card["launch_id"], "expires_at": time.time() + timeout + 10}
        if len(json.dumps(value).encode("utf-8")) > _OWNER_MSG_LIMIT:
            raise ValueError("owner message exceeds 1 MiB; no request submitted")
        result_path = os.path.join(path, request_id + ".result")
        _owner_write(result_path, {"pending": True})
        _owner_write(pending, value)
        submitted = True
        deadline = time.monotonic() + timeout + 10
        while time.monotonic() < deadline:
            try:
                result = _owner_read(result_path)
            except FileNotFoundError:
                time.sleep(0.2)
                continue
            if result == {"pending": True}:
                time.sleep(0.2)
                continue
            if (not isinstance(result.get("stdout"), str) or not isinstance(result.get("stderr"), str)
                    or type(result.get("code")) is not int or not 0 <= result["code"] <= 255):
                raise ValueError("invalid owner message result")
            sys.stdout.write(result["stdout"])
            sys.stderr.write(result["stderr"])
            os.unlink(result_path)
            return result["code"]
        # A successful cancellation proves the consumer did not claim it.
        try:
            os.rename(pending, pending + ".cancelled")
            os.unlink(pending + ".cancelled")
            submitted = False
        except FileNotFoundError:
            pass
        raise ValueError("owner message timed out")
    except (OSError, ValueError, TypeError, KeyError, KeyboardInterrupt) as exc:
        if submitted:
            try:
                os.rename(pending, pending + ".cancelled")
                os.unlink(pending + ".cancelled")
                submitted = False
            except FileNotFoundError:
                pass
        sys.stderr.write("camc: %s; %s; no automatic retry (request=%s)\n" % (
            str(exc) or "owner message interrupted",
            "delivery outcome may be unknown" if submitted else "not submitted", request_id))
        return 2


class OwnerMessageRelay:
    """One nonblocking consumer per launch; messaging cannot stall monitoring."""

    def __init__(self, agent, command):
        self.path = (agent.get("runtime") or {}).get("message_mailbox")
        self.agent, self.command, self.children = agent, command, {}
        self.lock, self.next_refresh, self.next_clean = None, 0, 0
        if not self.path:
            return
        if agent.get("hostname", "").split(".", 1)[0] != socket.gethostname().split(".", 1)[0]:
            raise ValueError("only the tmux owner can consume its message mailbox")
        _owner_private(os.path.dirname(self.path), directory=True)
        _owner_private(self.path, directory=True)
        self.card = _owner_read(os.path.join(self.path, "owner.json"))
        if (self.card.get("agent_id") != agent["id"] or
                self.card.get("launch_id") != agent.get("launch_id") or
                self.card.get("owner") != agent.get("hostname")):
            raise ValueError("owner message mailbox belongs to a different launch")
        fd = os.open(os.path.join(self.path, "consumer.lock"),
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        self.lock = os.fdopen(fd, "w")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock.close()
            self.lock, self.path = None, None
            return
        for name in os.listdir(self.path):
            if name.endswith(".working"):
                self._finish(name[:-8], "", "owner monitor restarted; delivery outcome unknown; not resent\n", 2)

    def _finish(self, identity, out, err, code):
        _owner_update(os.path.join(self.path, identity + ".result"),
                     {"stdout": out, "stderr": err, "code": code})
        for suffix in (".working", ".stdout", ".stderr"):
            try:
                os.unlink(os.path.join(self.path, identity + suffix))
            except FileNotFoundError:
                pass

    def _stop_child(self, child):
        if child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        child.wait()

    def tick(self):
        if not self.path:
            return
        now = time.time()
        if now >= self.next_refresh:
            self.card.update(heartbeat=now, closed=False)
            _owner_update(os.path.join(self.path, "owner.json"), self.card)
            self.next_refresh = now + 10
        for identity, (child, expiry) in list(self.children.items()):
            oversized = any(os.path.getsize(os.path.join(self.path, identity + suffix)) > _OWNER_MSG_OUTPUT_LIMIT
                            for suffix in (".stdout", ".stderr"))
            expired = now >= expiry
            if child.poll() is None and not expired and not oversized:
                continue
            if expired or oversized:
                self._stop_child(child)
            values = []
            for suffix in (".stdout", ".stderr"):
                with open(os.path.join(self.path, identity + suffix), "rb") as stream:
                    values.append(stream.read(_OWNER_MSG_OUTPUT_LIMIT).decode("utf-8", "replace"))
            code = child.returncode if 0 <= child.returncode <= 255 else 2
            if expired or oversized:
                values[1] += "\nowner message worker limit reached; delivery outcome unknown; not resent\n"
                code = 2
            self._finish(identity, values[0], values[1], code)
            del self.children[identity]
        for name in sorted(os.listdir(self.path)):
            if len(self.children) >= 4:
                break
            if not re.fullmatch(r"[0-9a-f]{32}\.pending", name):
                continue
            identity = name[:-8]
            pending = os.path.join(self.path, name)
            working = os.path.join(self.path, identity + ".working")
            try:
                os.rename(pending, working)
            except FileNotFoundError:
                continue  # Caller cancelled before we claimed the request.
            try:
                value = _owner_read(working)
                argv = value.get("argv")
                if (value.get("launch_id") != self.agent.get("launch_id") or
                        not isinstance(argv, list) or len(argv) < 2 or argv[0] != "msg" or
                        argv[1] not in _OWNER_MSG_ACTIONS or
                        not all(isinstance(v, str) and "\0" not in v for v in argv)):
                    raise ValueError("invalid owner message request; not submitted")
                expiry = float(value["expires_at"])
                if not now < expiry <= now + 86410:
                    raise ValueError("expired owner message request; not submitted")
                env = dict(os.environ, CAMC_MESSAGE_WORKER="1", CAMC_AGENT_ID=self.agent["id"],
                           CAMC_AGENT_ADDRESS=self.agent["hostname"] + ":" + self.agent["id"],
                           CAMC_AGENT_LAUNCH_ID=self.agent["launch_id"])
                for key in ("TMUX", "TMUX_PANE", "CAMC_MESSAGE_MAILBOX"):
                    env.pop(key, None)
                with open(os.path.join(self.path, identity + ".stdout"), "xb") as out:
                    with open(os.path.join(self.path, identity + ".stderr"), "xb") as err:
                        child = subprocess.Popen(self.command + argv, env=env, stdin=subprocess.DEVNULL,
                                                 stdout=out, stderr=err, start_new_session=True)
                self.children[identity] = child, expiry
            except (OSError, ValueError, TypeError, KeyError) as exc:
                self._finish(identity, "", str(exc) + "\n", 2)
        if now >= self.next_clean:
            for name in os.listdir(self.path):
                if re.fullmatch(r"[0-9a-f]{32}\.(result|cancelled|pending\.[0-9a-f]{32}\.tmp|result\.[0-9a-f]{32}\.tmp)", name):
                    path = os.path.join(self.path, name)
                    if now - os.lstat(path).st_mtime > 86400:
                        os.unlink(path)
            self.next_clean = now + 3600

    def close(self):
        if self.lock is None:
            return
        try:
            for identity, (child, _) in list(self.children.items()):
                self._stop_child(child)
                self._finish(identity, "", "owner monitor stopped; delivery outcome unknown; not resent\n", 2)
            self.card.update(heartbeat=0, closed=True)
            _owner_update(os.path.join(self.path, "owner.json"), self.card)
        finally:
            self.lock.close()
            self.lock = None
