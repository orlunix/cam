"""Independent Server/Client processes, private homes, sockets and real tmux.

Run after cargo build:
  CAM_ROUTER_BIN_DIR=/path/to/target/debug python3 -m unittest discover -s components/cam-router/tests -v
No existing user agent, installation, SSH configuration or LSF job is touched.
"""
import concurrent.futures
import contextlib
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[3]
SDKROOT = Path(os.environ.get("CAM_ROUTER_SDK_ROOT", str(ROOT / "src")))
BINDIR = Path(os.environ.get("CAM_ROUTER_BIN_DIR", "/tmp/cam-router-target/debug"))
SERVER = BINDIR / "cam-server"
FORWARDER = BINDIR / "cam-forwarder"
TEST_NODE = Path(os.environ.get("CAM_ROUTER_TEST_NODE_BIN", str(BINDIR / "examples/router_test_node")))
OPS = ["message.send", "agent.send", "agent.capture", "agent.run", "agent.stop",
       "agent.remove", "agent.kill", "agent.reboot", "agent.key", "agent.status", "test.echo"]


def private_json(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)


class IPC:
    def __init__(self, node, client=None, token=None):
        self.socket = socket.socket(socket.AF_UNIX)
        self.stream = None
        try:
            self.socket.settimeout(8)
            self.socket.connect(str(node.socket))
            self.stream = self.socket.makefile("rb")
            self.send({"type": "hello", "version": 1, "role": "client" if client else "camc",
                       **({"client_id": client, "token": token} if client else {})})
            self.hello = self.read()
        except BaseException:
            self.close()
            raise

    def send(self, value):
        self.socket.sendall(json.dumps(value, ensure_ascii=False).encode() + b"\n")

    def read(self):
        data = self.stream.readline(4 * 1024 * 1024 + 1)
        if not data:
            raise EOFError("Server closed connection")
        return json.loads(data)

    def close(self):
        if self.stream:
            self.stream.close()
        self.socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        self.close()


class Node:
    def __init__(self, suite, label, peers, native=False, echo=True, **limits):
        self.suite, self.label = suite, label
        self.node_id = suite.ids[label]
        self.path = suite.base / label
        self.path.mkdir(mode=0o700)
        self.socket = self.path / "server.sock"
        self.home = self.path / "home"
        (self.home / ".cam").mkdir(parents=True)
        (self.home / "logs").mkdir()
        (self.home / ".cam/logs").symlink_to(self.home / "logs")
        self.env = dict(os.environ, HOME=str(self.home), PYTHONPATH=str(SDKROOT))
        self.env.pop("TMUX", None)
        self.env.pop("CAM_SERVER_SOCKET", None)
        for key in list(self.env):
            if key.startswith("CAMC_"):
                self.env.pop(key)
        self.config = {"node_id": self.node_id, "alias": label, "runtime_dir": str(self.path),
                       "discover_camc": True, "echo": echo,
                       "route_ttl_seconds": 6, "retry_ms": 100,
                       "clients": [{"client_id": name, "token_file": str(suite.tokens[name]),
                                    "source_nodes": [suite.ids[p] for p in peers]} for name in suite.tokens],
                       "peers": [{"node_id": suite.ids[p], "aliases": [p], "operations": OPS} for p in peers], **limits}
        if native:
            self.config["backend"] = {"executable": str(SERVER), "python": sys.executable,
                                      "module_path": str(SDKROOT)}
        self.config_path = self.path / "config.json"
        private_json(self.config_path, self.config)
        self.process = None

    def start(self, production=False):
        self.process = self.suite.spawn([str(SERVER if production else TEST_NODE), "serve", "--config", str(self.config_path)], self.env)
        self.suite.until(lambda: self.socket.exists() and self.status()["node_id"] == self.node_id)
        return self

    def stop(self, crash=False):
        if self.process and self.process.poll() is None:
            (self.process.kill if crash else self.process.terminate)()
            self.process.wait(timeout=8)

    def status(self):
        with IPC(self) as ipc:
            ipc.send({"type": "inspect"})
            return ipc.read()

    def publish(self, message):
        with IPC(self) as ipc:
            ipc.send({"type": "publish", "message": message})
            return ipc.read()

    def query(self, mid):
        with IPC(self) as ipc:
            ipc.send({"type": "query", "message_id": mid})
            return ipc.read()

    def cli(self, *argv, timeout=15, env=None):
        command = [os.environ["CAM_ROUTER_CAMC_BIN"]] if os.environ.get("CAM_ROUTER_CAMC_BIN") else [sys.executable, "-m", "camc_pkg"]
        return subprocess.run(command + list(argv), env=self.env if env is None else env,
                              cwd=str(self.home), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=timeout)


class RouterTests(unittest.TestCase):
    def setUp(self):
        if not SERVER.is_file() or not FORWARDER.is_file() or not TEST_NODE.is_file():
            self.fail("build bins and --features test-harness --examples first; set CAM_ROUTER_BIN_DIR")
        self.temporary = tempfile.TemporaryDirectory(prefix="camr-e2e-")
        self.base = Path(self.temporary.name)
        self.ids = {label: "test-" + label + "-" + uuid.uuid4().hex[:10] for label in "abc"}
        self.tokens = {}
        for name in ("c1", "c2", "injector"):
            path = self.base / (name + ".token")
            path.write_text(uuid.uuid4().hex + uuid.uuid4().hex)
            path.chmod(0o600)
            self.tokens[name] = path
        self.processes, self.logs, self.nodes = [], [], []

    def tearDown(self):
        for process in reversed(self.processes):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        for log in self.logs:
            log.close()
        # Every path belongs to a freshly generated Node ID in this test.
        for node in self.nodes:
            key = hashlib.sha256(node.node_id.encode()).hexdigest()[:24]
            shutil.rmtree("/tmp/cam-server-%d-%s" % (os.getuid(), key), ignore_errors=True)
        self.temporary.cleanup()

    def spawn(self, argv, env=None):
        log = open(self.base / ("process-%d.log" % len(self.processes)), "wb")
        self.logs.append(log)
        process = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.processes.append(process)
        return process

    def until(self, condition, timeout=12):
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            try:
                value = condition()
                if value:
                    return value
            except (OSError, EOFError, ValueError, KeyError) as exc:
                last = exc
            time.sleep(0.05)
        details = "\n".join(p.read_text(errors="replace")[-1800:] for p in self.base.glob("*.log"))
        self.fail("condition timed out: %r\n%s" % (last, details))

    def node(self, label, peers, **kwargs):
        node = Node(self, label, peers, **kwargs)
        self.nodes.append(node)
        return node

    def relay(self, name, nodes, agents=None, stdio=False):
        path = self.base / (name + ".json")
        endpoints = []
        for node in nodes:
            endpoint = {"node_id": node.node_id, "token_file": str(self.tokens[name])}
            if stdio:
                endpoint["command"] = [str(SERVER), "connect", "--socket", str(node.socket)]
            else:
                endpoint["socket"] = str(node.socket)
            endpoints.append(endpoint)
        private_json(path, {"client_id": name, "endpoints": endpoints, "agents": agents or []})
        process = self.spawn([str(FORWARDER), "--config", str(path)])
        for node in nodes:
            self.until(lambda: any(c["client_id"] == name and c["ready"] for c in node.status()["clients"]))
        return process

    def echo(self, source="a", target="b", text="hello"):
        return {"type": "message", "version": 1, "message_id": uuid.uuid4().hex,
                "source": {"node_id": self.ids[source]},
                "target": {"node_id": self.ids[target], "receiver_id": "test.echo"},
                "operation": "test.echo", "payload": {"text": text},
                "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))}

    def test_slow_ssh_startup_does_not_prevent_forwarding(self):
        a = self.node("a", "b").start()
        b = self.node("b", "a").start()
        # An SSH command can need more than five seconds for authentication
        # and the remote login shell, before the Server sees its first byte.
        delayed = [sys.executable, "-c",
                   "import os,sys,time;time.sleep(6);os.execv(sys.argv[1],sys.argv[1:])",
                   str(SERVER), "connect", "--socket", str(b.socket)]
        path = self.base / "slow-command.json"
        private_json(path, {"client_id": "c1", "endpoints": [
            {"node_id": a.node_id, "socket": str(a.socket),
             "token_file": str(self.tokens["c1"])},
            {"node_id": b.node_id, "command": delayed,
             "token_file": str(self.tokens["c1"])},
        ]})
        self.spawn([str(FORWARDER), "--config", str(path)])
        self.until(lambda: any(c["ready"] for c in b.status()["clients"]), timeout=12)
        message = self.echo()
        a.publish(message)
        answer = self.answer(a, message)
        self.assertEqual(answer["payload"]["stdout"], "hello")
        b.stop()
        b.start()
        self.until(lambda: any(c["ready"] for c in b.status()["clients"]), timeout=15)
        restored = self.echo(text="reconnected")
        a.publish(restored)
        self.assertEqual(self.answer(a, restored)["payload"]["stdout"], "reconnected")

    @contextlib.contextmanager
    def tcp_entry(self, node, integrated=False):
        from camc_pkg import server_tcp
        from camc_pkg.server_client import CamServerConnection
        directory = self.base / (node.label + "-tcp")
        directory.mkdir(mode=0o700)
        if integrated:
            node.stop()
            config, unused = server_tcp.prepare_integrated(str(directory), "localhost", str(node.socket),
                                                           node.node_id, enable=True)
            node.config['tcp_config'] = config
            private_json(node.config_path, node.config)
            node.start()
            receipt = server_tcp.state(str(directory), "localhost")
            self.assertEqual(receipt['pid'], node.process.pid)
            self.assertEqual(receipt['mode'], 'integrated')
        else:
            receipt = server_tcp.start(str(directory), "localhost", str(node.socket),
                                       node.node_id, Path(server_tcp.__file__).read_text(), enable=True)
        try:
            with CamServerConnection({"connection_file": receipt["connection_file"]}, 8) as entry:
                self.assertEqual(entry.socket.family, socket.AF_INET)
                yield entry
        finally:
            server_tcp.stop(str(directory), "localhost")

    @contextlib.contextmanager
    def capture_agent(self, node):
        tool = self.base / (node.label + "-capture-tool")
        tool.write_text("#!/bin/sh\nprintf 'CAM_TRANSPORT_READY\\nUnicode: 中文\\n'\nexec /bin/cat\n")
        tool.chmod(0o700)
        created = None
        try:
            run = node.cli("run", "--node", node.label, "--tool", str(tool),
                           "--path", str(self.base), "--tool-launcher", "none", "--no-default-api")
            self.assertEqual(run.returncode, 0, run.stderr)
            created = json.loads((node.home / ".cam/agents.json").read_text())[0]["id"]
            expected = self.until(lambda: (text if "CAM_TRANSPORT_READY" in text else None)
                                  if (text := node.cli("capture", created, "--lines", "5").stdout) else None)
            yield created, expected
        finally:
            if created:
                removed = node.cli("rm", created)
                self.assertEqual(removed.returncode, 0, removed.stderr)

    def test_direct_lan_entry_uses_tls_and_returns_target_server_output(self):
        self.direct_lan_entry()

    def test_integrated_lan_entry_repeated_capture_keeps_target_output(self):
        self.direct_lan_entry(integrated=True)

    def direct_lan_entry(self, integrated=False):
        b = self.node("b", "a", native=True).start()
        # The caller reaches B directly; no local Server A or forwarding Client.
        with self.capture_agent(b) as (agent, expected), self.tcp_entry(b, integrated) as entry:
            for turn in range(20 if integrated else 1):
                request = self.echo("b", "b")
                request.update(operation="agent.capture", target={"node_id": b.node_id, "agent_id": agent},
                               payload={"args": {"lines": 5}})
                if turn == 0:
                    stdout, stderr, code = entry.submit(request)
                else:
                    # Like separate CLI commands, each operation has a fresh
                    # connection; the protocol closes after returning a result.
                    from camc_pkg.server_client import CamServerConnection
                    with CamServerConnection(entry.path, 8) as next_entry:
                        stdout, stderr, code = next_entry.submit(request)
                self.assertEqual((stdout, stderr, code), (expected, "", 0))

    def test_tcp_entry_and_client_forwarding_compose_without_server_direct_link(self):
        self.tcp_entry_and_forwarding()

    def test_integrated_tcp_entry_and_client_forwarding_compose(self):
        self.tcp_entry_and_forwarding(integrated=True)

    def tcp_entry_and_forwarding(self, integrated=False):
        a, b = self.node("a", "b").start(), self.node("b", "a", native=True).start()
        # Neither Server has a network address for the other. The Client alone
        # opens both connections, as when bridging separate LANs over SSH.
        self.relay("c1", [a, b], stdio=True)
        with self.capture_agent(b) as (agent, expected), self.tcp_entry(a, integrated) as entry:
            request = self.echo()
            request.update(operation="agent.capture", target={"node_id": b.node_id, "agent_id": agent},
                           payload={"args": {"lines": 5}})
            self.assertEqual(entry.submit(request), (expected, "", 0))
        self.assertEqual(a.query(request["message_id"])["state"], "received")

    @unittest.skipUnless(shutil.which("tmux"), "local mailbox requires tmux")
    def test_local_agents_share_one_unix_entry_without_forwarder(self):
        a = self.node("a", "b", native=True).start()
        tool = self.base / "local-chat-tool"
        tool.write_text("#!/bin/sh\nprintf 'LOCAL_CHAT_READY\\n'\nexec /bin/cat\n")
        tool.chmod(0o700)
        agents = []
        try:
            for unused in range(2):
                run = a.cli("run", "--node", "a", "--tool", str(tool), "--path", str(self.base),
                            "--tool-launcher", "none", "--no-default-api")
                self.assertEqual(run.returncode, 0, run.stderr)
                records = json.loads((a.home / ".cam/agents.json").read_text())
                created = [record["id"] for record in records if record["id"] not in agents]
                self.assertEqual(len(created), 1)
                agents.extend(created)
                self.until(lambda: "LOCAL_CHAT_READY" in a.cli("capture", agents[-1]).stdout)
            request = self.echo("a", "a")
            request.update(source={"node_id": a.node_id, "agent_id": agents[0]},
                           target={"node_id": a.node_id, "agent_id": agents[1]},
                           operation="message.send",
                           payload={"args": {"to": agents[1], "text": "local agent message",
                                             "msg_cmd": "send", "no_wait": True}})
            request["thread_id"] = request["message_id"]
            self.assertEqual(a.publish(request)["type"], "accepted")
            self.assertEqual(self.answer(a, request)["payload"]["exit_code"], 0)
            self.until(lambda: "local agent message" in a.cli("capture", agents[1]).stdout)
            self.assertEqual(a.status()["clients"], [])
        finally:
            for agent in agents:
                removed = a.cli("rm", agent)
                self.assertEqual(removed.returncode, 0, removed.stderr)

    def test_owner_resolves_discovery_short_hostname(self):
        a = self.node("a", "b")
        a.config["alias"] = "owner.example.com"
        private_json(a.config_path, a.config)
        a.start()
        with IPC(a) as ipc:
            ipc.send({"type": "resolve", "node": "owner", "agent": "beefcafe"})
            answer = ipc.read()
            self.assertEqual(answer["type"], "resolved")
            self.assertEqual(answer["node_id"], a.node_id)
            self.assertEqual(answer["agent_id"], "beefcafe")

    def test_reconnecting_client_route_snapshots_leave_server_responsive(self):
        a = self.node("a", "b").start()
        token = self.tokens["c1"].read_text()

        def reconnect(unused):
            try:
                with IPC(a, "c1", token) as client:
                    for seq in range(1, 25):
                        client.send({"type": "routes.snapshot", "seq": seq,
                                     "session_id": client.hello["session_id"],
                                     "ttl_seconds": 6, "reachable": [self.ids["b"]]})
            except (OSError, EOFError):
                # Superseded connections are expected to close.
                pass

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(reconnect, range(80)))
        with IPC(a, "c1", token) as current:
            current.send({"type": "routes.snapshot", "seq": 1,
                          "session_id": current.hello["session_id"],
                          "ttl_seconds": 6, "reachable": [self.ids["b"]]})
            state = self.until(lambda: (s if any(c["client_id"] == "c1" and c["ready"]
                                                for c in s["clients"]) else None)
                               if (s := a.status()) else None)
            self.assertEqual(state["node_id"], a.node_id)
            current.send({"type": "ping"})
            self.assertEqual(current.read()["type"], "pong")
            self.assertIsNone(a.process.poll())

    def test_directory_discovers_unknown_names_deduplicates_clients_and_lists_ambiguity(self):
        a = self.node("a", "bc").start()
        b = self.node("b", "ac").start()
        c = self.node("c", "ab").start()
        agents = [{"node_id": n.node_id, "id": "beefcafe", "name": "unknown-worker", "status": "alive"}
                  for n in (b, c)] + [{"node_id": b.node_id, "id": "1234abcd", "name": "", "status": "dead"}]
        first = self.relay("c1", [a, b, c], agents)
        second = self.relay("c2", [a, b, c], agents)
        def discover():
            with IPC(a) as ipc:
                ipc.send({"type": "discover"})
                return ipc.read()
        directory = self.until(lambda: (d if len(d["agents"]) == 3 else None) if (d := discover()) else None)
        self.assertTrue(directory["complete"], directory)
        self.assertEqual({(r["node"], r["agent_id"]) for r in directory["agents"]},
                         {("b", "beefcafe"), ("c", "beefcafe"), ("b", "1234abcd")})
        self.assertEqual({r["name"] for r in directory["agents"]}, {"unknown-worker", ""})
        # Metadata status cannot be fetched without a backend, but discovery
        # still lists every named agent, never inventing a local match.
        listed = a.cli("--json", "list", "--all")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(len(json.loads(listed.stdout)), 3)
        ambiguous = a.cli("status", "unknown-worker")
        self.assertEqual(ambiguous.returncode, 2)
        self.assertIn("b:beefcafe", ambiguous.stderr)
        self.assertIn("c:beefcafe", ambiguous.stderr)
        second.terminate()
        second.wait(timeout=8)
        self.assertEqual(len(discover()["agents"]), 3)  # Alternate Client remains.
        first.terminate()
        first.wait(timeout=8)
        self.until(lambda: not any(v["ready"] for v in a.status()["clients"]))
        offline = discover()
        self.assertEqual(offline["agents"], [])
        self.assertFalse(offline["complete"])

    def test_directory_legacy_client_ids_only_and_timeout_are_bounded(self):
        a = self.node("a", "b").start()
        token = self.tokens["c1"].read_text()
        with IPC(a, "c1", token) as client:
            client.send({"type": "routes.snapshot", "seq": 1,
                         "session_id": client.hello["session_id"], "ttl_seconds": 6,
                         "reachable": [self.ids["b"]]})
            self.until(lambda: a.status()["clients"][0]["reachable"])
            with IPC(a) as cli:
                cli.send({"type": "discover"})
                query = client.read()
                self.assertEqual(query["type"], "resolve.query")
                self.assertEqual(query["agent"], "")
                client.send({"type": "resolve.answer", "id": query["id"], "matches": [
                    {"node_id": self.ids["b"], "agent_id": "beefcafe"},
                    {"node_id": self.ids["c"], "agent_id": "aabbccdd"},  # outside grants
                    {"node_id": self.ids["b"], "agent_id": "invalid/id"}]})
                directory = cli.read()
                self.assertEqual(len(directory["agents"]), 1)
                self.assertEqual(directory["agents"][0]["node"], "b")
                cli.send({"type": "discover"})
                client.read()  # Deliberately do not answer the next query.
                start = time.monotonic()
                partial = cli.read()
                self.assertFalse(partial["complete"])
                self.assertEqual(partial["unavailable_clients"], ["c1"])
                self.assertLess(time.monotonic() - start, 4)

    def test_directory_summary_avoids_status_operations_and_prefers_newest_client(self):
        a = self.node("a", "b").start()
        b = self.node("b", "a").start()
        observed = int(time.time())
        summary = {"version": 1, "observed_at": observed, "tool": "claude", "state": "running",
                   "phase": "started", "hostname": "tmux-owner", "tags": ["team"],
                   "env": {"TOKEN": "PRIVATE"}, "prompt": "PRIVATE"}
        agents = [{"node_id": b.node_id, "id": "%08x" % i, "name": "new-%d" % i,
                   "status": "alive", "summary": summary} for i in range(20)]
        self.relay("c1", [a, b], agents)
        old = copy.deepcopy(agents)
        for entry in old:
            entry["summary"]["observed_at"] -= 10
            entry["summary"]["state"] = "idle"
            entry["name"] = "old"
        self.relay("c2", [a, b], old)
        for unused in range(3):
            listed = a.cli("--json", "list", "--all", "--tag", "team")
            self.assertEqual(listed.returncode, 0, listed.stderr)
            rows = json.loads(listed.stdout)
            self.assertEqual(len(rows), 20)
            self.assertTrue(all(r["task"]["name"].startswith("new-") and r["state"] == "running"
                                and r["metadata_source"] == "directory" for r in rows))
            self.assertNotIn("PRIVATE", listed.stdout)
        # Real Server + forwarders, no backend: the list must not enqueue status
        # operations or create durable operation history on either Node.
        self.assertEqual(a.status()["storage"]["queues"], [])
        self.assertEqual(b.status()["storage"]["queues"], [])

    def test_server_retains_configured_python_backend(self):
        node = self.node("a", "b", echo=False)
        node.config["backend"] = {"python": sys.executable, "module_path": str(ROOT / "src")}
        private_json(node.config_path, node.config)
        node.start()
        self.assertTrue(node.status()["backend"])
        children = subprocess.check_output(["ps", "-ww", "-eo", "ppid,args"], text=True)
        self.assertTrue(any(line.strip().startswith(str(node.process.pid) + " ")
                            and "-m camc_pkg.server_worker" in line for line in children.splitlines()))

    def fake_backend(self, node):
        """Fault-injection SDK, isolated from installed packages and real agents."""
        package = self.base / "fake-sdk/camc_pkg"
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("")
        marker, pidfile = self.base / "executions", self.base / "worker.pid"
        script = '''import concurrent.futures, json, os, sys, threading, time, uuid
lock = threading.Lock()
def emit(v):
    with lock:
        print(json.dumps(v), flush=True)
open(PIDFILE, "w").write(str(os.getpid()))
emit({"type":"backend.ready", "version":1, "node_id":os.environ["CAM_SERVER_WORKER_NODE"]})
def execute(m):
    with open(MARKER, "a") as f:
        f.write(m["source"]["node_id"] + " " + m["message_id"] + "\\n")
    time.sleep(60 if m["operation"] == "agent.run" else .15)
    result = {"type":"message", "version":1, "message_id":uuid.uuid4().hex,
              "reply_to":m["message_id"], "source":m["target"],
              "target":{"node_id":m["source"]["node_id"], "receiver_id":"operation.results"},
              "operation":"operation.result", "payload":{"stdout":m["source"]["node_id"], "stderr":"", "exit_code":0, "status":"ok"},
              "expires_at":time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time()+3600))}
    emit({"type":"backend.result", "source_node":m["source"]["node_id"], "request_id":m["message_id"], "message":result})
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
    for line in sys.stdin:
        pool.submit(execute, json.loads(line))
'''
        executable = package / "server_worker.py"
        executable.write_text("#!" + sys.executable + "\nMARKER=%r\nPIDFILE=%r\n" % (str(marker), str(pidfile)) + script)
        executable.chmod(0o700)
        node.config["backend"] = {"executable": str(executable)}
        private_json(node.config_path, node.config)
        return marker, pidfile

    def answer(self, node, message):
        return self.until(lambda: next((r for r in node.query(message["message_id"])["results"]
                                       if r.get("operation") == "operation.result"), None))

    def test_independent_servers_clients_and_unmodified_frames(self):
        a, b, c = self.node("a", "bc").start(), self.node("b", "ac").start(), self.node("c", "ab").start()
        self.relay("c1", [a, b, c])
        self.relay("c2", [a, b, c], stdio=True)
        message = self.echo(text="\x1b[31m中文\x1b[0m\n")
        raw = json.dumps(message, ensure_ascii=False, separators=(", ", " : ")).encode() + b" \n"
        with IPC(a) as ipc:
            ipc.socket.sendall(raw)
            answer = ipc.read()
        self.assertEqual(answer["payload"]["stdout"], message["payload"]["text"])
        self.assertNotEqual(answer["message_id"], message["message_id"])
        with sqlite3.connect(str(b.path / "router.db")) as db:
            received, = db.execute("SELECT raw FROM messages WHERE id=? AND direction='in'", (message["message_id"],)).fetchone()
        self.assertEqual(received, raw)
        def send(index):
            msg = self.echo(target="b" if index % 2 else "c", text=str(index))
            a.publish(msg)
            return self.answer(a, msg)["payload"]["stdout"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(list(pool.map(send, range(12))), list(map(str, range(12))))

    def test_pending_survives_source_crash_and_target_comes_online(self):
        a = self.node("a", "b").start()
        b = self.node("b", "a")
        message = self.echo()
        self.assertEqual(a.publish(message)["type"], "accepted")
        a.stop(crash=True)
        a.start()
        b.start()
        self.relay("c1", [a, b])
        self.assertEqual(self.answer(a, message)["payload"]["stdout"], "hello")
        b.stop(crash=True)
        b.start()
        a.publish(message)
        self.until(lambda: b.status()["storage"]["echo_count"] == 1)

    def test_target_dedup_across_two_authenticated_paths_and_conflict(self):
        a, b = self.node("a", "b").start(), self.node("b", "a").start()
        message = self.echo()
        a.publish(message)
        for name in ("c1", "c2"):
            with IPC(b, name, self.tokens[name].read_text()) as ipc:
                ipc.send(message)
                self.until(lambda: b.status()["storage"]["echo_count"] == 1)
        self.assertEqual(b.status()["storage"]["echo_count"], 1)
        changed = copy.deepcopy(message)
        changed["payload"]["text"] = "different"
        self.assertEqual(a.publish(changed)["type"], "error")
        self.relay("c1", [a, b])
        self.assertEqual(self.answer(a, message)["payload"]["stdout"], "hello")

    def test_lock_is_independent_of_requested_runtime_directory(self):
        a = self.node("a", "b").start()
        other = dict(a.config, runtime_dir=str(self.base / "other"))
        path = self.base / "duplicate.json"
        private_json(path, other)
        result = subprocess.run([str(SERVER), "serve", "--config", str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertIn("already running", result.stderr)

    def test_production_lock_is_machine_wide_even_for_different_node_ids(self):
        a = self.node("a", "b", discover_camc=False)
        b = self.node("b", "a", discover_camc=False)
        # A live installation may already own the machine lock. Verify that
        # both fresh identities are rejected without stopping that service.
        import fcntl
        machine_lock = Path("/tmp/cam-server-%d/instance.lock" % os.getuid())
        occupied = False
        if machine_lock.exists():
            with machine_lock.open("rb") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    occupied = True
        if occupied:
            for node in (a, b):
                result = subprocess.run([str(SERVER), "serve", "--config", str(node.config_path)],
                                        env=node.env, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True, timeout=5)
                self.assertEqual(result.returncode, 2)
                self.assertIn("machine/user is already running", result.stderr)
                self.assertFalse(node.socket.exists())
            return
        a.start(production=True)
        result = subprocess.run([str(SERVER), "serve", "--config", str(b.config_path)], env=b.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertIn("machine/user is already running", result.stderr)
        self.assertEqual(a.status()["node_id"], a.node_id)

    def test_route_ttl_stale_snapshot_and_replacement_generation(self):
        a = self.node("a", "b").start()
        token = self.tokens["c1"].read_text()
        old = IPC(a, "c1", token)
        def snapshot(ipc, seq, ttl=1):
            ipc.send({"type":"routes.snapshot", "session_id":ipc.hello["session_id"],
                      "seq":seq, "ttl_seconds":ttl, "reachable":[self.ids["b"]]})
        try:
            snapshot(old, 2)
            self.until(lambda: a.status()["clients"][0]["ready"])
            snapshot(old, 1, ttl=6)  # stale sequence must not extend the lease
            self.until(lambda: not a.status()["clients"][0]["ready"], timeout=3)
            with IPC(a, "c1", token) as new:
                snapshot(new, 1, ttl=6)
                self.until(lambda: a.status()["clients"][0]["ready"])
                old.close()
                self.until(lambda: a.status()["clients"][0]["session_id"] == new.hello["session_id"])
                self.assertTrue(a.status()["clients"][0]["ready"])
        finally:
            old.close()

    def test_not_forwarded_status_then_alternate_client_delivers_same_id(self):
        a, b = self.node("a", "b").start(), self.node("b", "a").start()
        with IPC(a, "c1", self.tokens["c1"].read_text()) as broken:
            broken.send({"type":"routes.snapshot", "session_id":broken.hello["session_id"],
                         "seq":1, "ttl_seconds":6, "reachable":[b.node_id]})
            message = self.echo()
            a.publish(message)
            forwarded = broken.read()
            self.assertEqual(forwarded["message_id"], message["message_id"])
            broken.send({"type":"forward.error", "message_id":message["message_id"],
                         "target_node":b.node_id, "status":"not_forwarded"})
            self.until(lambda: a.query(message["message_id"])["error"] == "not_forwarded")
            self.relay("c2", [a, b])
            self.assertEqual(self.answer(a, message)["payload"]["stdout"], "hello")
            self.assertEqual(b.status()["storage"]["echo_count"], 1)

    def test_full_queue_rejects_admission_and_expired_work_never_executes(self):
        a = self.node("a", "b", max_messages=1).start()
        message = self.echo()
        message["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time()+2))
        self.assertEqual(a.publish(message)["type"], "accepted")
        rejected = a.publish(self.echo())
        self.assertEqual(rejected["type"], "error")
        self.assertIn("QUEUE_FULL", rejected["error"])
        self.until(lambda: a.query(message["message_id"])["state"] == "expired")
        # Expired tombstones retain deduplication without occupying queue slots.
        fresh = self.echo()
        self.assertEqual(a.publish(fresh)["type"], "accepted")
        b = self.node("b", "a").start()
        self.relay("c1", [a, b])
        self.assertEqual(self.answer(a, fresh)["payload"]["stdout"], "hello")
        self.assertEqual(b.status()["storage"]["echo_count"], 1)

    def test_completed_history_retains_results_and_dedup_without_filling_queue(self):
        a = self.node("a", "b", max_messages=4).start()
        b = self.node("b", "a", max_messages=4).start()
        self.relay("c1", [a, b])
        messages, answers = [], []
        for i in range(10):
            message = self.echo()
            message["payload"]["text"] = "history-%d" % i
            self.assertEqual(a.publish(message)["type"], "accepted")
            answer = self.answer(a, message)
            self.assertEqual(answer["payload"]["stdout"], "history-%d" % i)
            messages.append(message)
            answers.append(answer)
        # A restart must retain both results and the no-reexecution guarantee.
        a.stop()
        a.start()
        self.assertEqual(a.publish(messages[0])["type"], "accepted")
        self.assertEqual(self.answer(a, messages[0])["message_id"], answers[0]["message_id"])
        self.assertEqual(b.status()["storage"]["echo_count"], 10)
        conflict = copy.deepcopy(messages[0])
        conflict["payload"]["text"] = "changed after restart"
        rejected = a.publish(conflict)
        self.assertEqual(rejected["type"], "error")
        self.assertIn("MESSAGE_CONFLICT", rejected["error"])

    def test_expired_history_does_not_consume_active_byte_limit(self):
        message = self.echo()
        message["payload"]["text"] = "x" * (2 * 1024 * 1024 + 1024)
        message["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time()+2))
        a = self.node("a", "b", max_bytes=4 * 1024 * 1024).start()
        self.assertEqual(a.publish(message)["type"], "accepted")
        self.until(lambda: a.query(message["message_id"])["state"] == "expired")
        accepted = a.publish(self.echo(text=message["payload"]["text"]))
        self.assertEqual(accepted["type"], "accepted")
        storage = a.status()["storage"]
        self.assertGreater(storage["retained_bytes"], storage["max_bytes"])
        self.assertLess(storage["active_bytes"], storage["max_bytes"])
        self.assertEqual(a.query(message["message_id"])["state"], "expired")

    def test_unfinished_payload_still_consumes_active_byte_limit(self):
        message = self.echo(text="x" * (2 * 1024 * 1024 + 1024))
        a = self.node("a", "b", max_bytes=4 * 1024 * 1024).start()
        self.assertEqual(a.publish(message)["type"], "accepted")
        rejected = a.publish(self.echo(text=message["payload"]["text"]))
        self.assertEqual(rejected["type"], "error")
        self.assertIn("QUEUE_FULL", rejected["error"])
        self.assertEqual(a.status()["storage"]["active_messages"], 1)

    def test_completed_payloads_and_results_survive_full_history_and_restart(self):
        a = self.node("a", "b", max_bytes=4 * 1024 * 1024).start()
        b = self.node("b", "a", max_bytes=4 * 1024 * 1024).start()
        self.relay("c1", [a, b])
        messages, answers = [], []
        for i in range(3):
            message = self.echo(text=str(i) + "x" * (1536 * 1024))
            self.assertEqual(a.publish(message)["type"], "accepted")
            answer = self.answer(a, message)
            self.assertEqual(answer["payload"]["stdout"], message["payload"]["text"])
            messages.append(message)
            answers.append(answer)
        self.until(lambda: a.status()["storage"]["active_messages"] == 0)
        self.until(lambda: b.status()["storage"]["active_messages"] == 0)
        storage = a.status()["storage"]
        self.assertGreater(storage["retained_bytes"], storage["max_bytes"])
        self.assertEqual(storage["active_bytes"], 0)
        a.stop()
        a.start()
        self.assertEqual(a.publish(messages[0])["type"], "accepted")
        self.assertEqual(self.answer(a, messages[0])["message_id"], answers[0]["message_id"])
        self.assertEqual(b.status()["storage"]["echo_count"], 3)
        conflict = copy.deepcopy(messages[0])
        conflict["payload"]["text"] = "changed"
        self.assertIn("MESSAGE_CONFLICT", a.publish(conflict)["error"])

    def test_large_retained_history_does_not_rescan_on_each_delivery(self):
        a = self.node("a", "b").start()
        a.stop()
        count = 6000
        expires = int(time.time()) + 86400
        db = sqlite3.connect(str(a.path / "router.db"))
        for i in range(count):
            request = self.echo(source="b", target="a", text="h" * 4096)
            request["expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires))
            response = copy.deepcopy(request)
            response.update(message_id=uuid.uuid4().hex, source={"node_id": a.node_id},
                            target={"node_id": self.ids["b"]}, reply_to=request["message_id"])
            for message, direction, state in ((request, "in", "done"),
                                               (response, "out", "received")):
                raw = json.dumps(message, sort_keys=True).encode()
                db.execute("INSERT INTO messages(source,id,digest,raw,direction,state,expires) VALUES(?,?,?,?,?,?,?)",
                           (message["source"]["node_id"], message["message_id"],
                            hashlib.sha256(raw).hexdigest(), raw, direction, state, expires))
            db.execute("INSERT INTO answers VALUES(?,?,?)",
                       (self.ids["b"], request["message_id"], response["message_id"]))
        db.commit()
        db.close()
        a.start()

        def bytes_read():
            fields = dict(line.split(":", 1) for line in
                          Path("/proc/%d/io" % a.process.pid).read_text().splitlines())
            return int(fields["rchar"])

        before = bytes_read()
        started = time.monotonic()
        for unused in range(2):
            message = self.echo(source="a", target="a")
            self.assertEqual(a.publish(message)["type"], "accepted")
            self.assertEqual(self.answer(a, message)["payload"]["stdout"], "hello")
        # Bound actual process reads rather than imposing a wall-clock limit
        # that depends on the machine's CPU quota or competing jobs.
        logical_bytes = bytes_read() - before
        print("history_delivery_perf " + json.dumps({"history_rows": 2 * count,
              "fresh_deliveries": 2, "logical_bytes_read": logical_bytes,
              "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}), flush=True)
        self.assertLess(logical_bytes, 16 * 1024 * 1024)
        with sqlite3.connect(str(a.path / "router.db")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM answers WHERE source=?",
                                        (self.ids["b"],)).fetchone()[0], count)

    def test_backend_keys_include_source_node_when_message_ids_collide(self):
        a, c = self.node("a", "b").start(), self.node("c", "b").start()
        b = self.node("b", "ac")
        marker, unused_pid = self.fake_backend(b)
        b.start()
        self.relay("c1", [a, b, c])
        first = self.echo()
        first.update(operation="agent.status", target={"node_id":b.node_id, "agent_id":"beefcafe"})
        second = copy.deepcopy(first)
        second["source"]["node_id"] = c.node_id
        a.publish(first)
        c.publish(second)
        self.assertEqual(self.answer(a, first)["payload"]["stdout"], a.node_id)
        self.assertEqual(self.answer(c, second)["payload"]["stdout"], c.node_id)
        self.assertEqual(len(marker.read_text().splitlines()), 2)

    def test_crash_during_execution_reports_unknown_without_replay(self):
        a = self.node("a", "b").start()
        b = self.node("b", "a")
        marker, pidfile = self.fake_backend(b)
        b.start()
        self.relay("c1", [a, b])
        message = self.echo()
        message.update(operation="agent.run", target={"node_id":b.node_id, "agent_id":"beefcafe"})
        a.publish(message)
        self.until(lambda: marker.exists())
        pid = int(pidfile.read_text())
        b.stop(crash=True)
        def worker_exited():
            stat = Path("/proc/%d/stat" % pid)
            return not stat.exists() or stat.read_text().rsplit(") ", 1)[1].startswith("Z")
        self.until(worker_exited)
        b.start()
        answer = self.answer(a, message)
        self.assertEqual(answer["payload"]["status"], "unknown")
        self.assertEqual(answer["payload"]["exit_code"], 2)
        a.publish(message)
        self.assertEqual(len(marker.read_text().splitlines()), 1)

    def test_auth_source_scope_expiry_and_unsupported_operations(self):
        a, b = self.node("a", "b").start(), self.node("b", "a").start()
        with self.assertRaises((EOFError, OSError)):
            IPC(b, "injector", "wrong-token")
        message = self.echo()
        message["source"]["node_id"] = "impostor"
        with IPC(b, "injector", self.tokens["injector"].read_text()) as ipc:
            ipc.send(message)
            with self.assertRaises((EOFError, OSError)):
                ipc.read()
        for mutation in ({"expires_at": "2000-01-01T00:00:00Z"}, {"operation": "agent.list"},
                         {"operation": "agent.status", "target": {"node_id": b.node_id}}):
            message = self.echo()
            message.update(mutation)
            self.assertEqual(a.publish(message)["type"], "error")
        self.assertEqual(b.status()["storage"]["echo_count"], 0)

    def test_retained_invalid_result_cannot_block_unrelated_local_requests(self):
        a = self.node("a", "b").start()
        a.stop()
        prior = self.echo(source="a", target="a")
        prior.update(message_id="prior-result", operation="operation.result",
                     source={"node_id": a.node_id, "agent_id": "beefcafe"},
                     target={"node_id": a.node_id, "receiver_id": "operation.results"},
                     reply_to="original-request",
                     payload={"status":"ok", "kind":"reply", "stdout":"answer", "stderr":"", "exit_code":0})
        poison = copy.deepcopy(prior)
        poison.update(message_id="000-poison", reply_to=prior["message_id"])
        # Old camc could persist a reply to a result. Upgrading must also
        # recover already queued rows, without deleting their audit record.
        with sqlite3.connect(str(a.path / "router.db")) as db:
            for value, state in ((prior, "received"), (poison, "queued")):
                raw = json.dumps(value).encode() + b"\n"
                db.execute("INSERT INTO messages(source,id,digest,raw,direction,state,expires) VALUES(?,?,?,?,?,?,?)",
                           (a.node_id, value["message_id"], hashlib.sha256(raw).hexdigest(), raw,
                            "out", state, int(time.time()) + 60))
        a.start()
        healthy = self.echo(source="a", target="a", text="still delivering")
        a.publish(healthy)
        self.assertEqual(self.answer(a, healthy)["payload"]["stdout"], "still delivering")
        rejected = a.query(poison["message_id"])
        self.assertEqual(rejected["state"], "rejected")
        self.assertEqual(rejected["error"], "LOCAL_MESSAGE_REJECTED")
        poison["message_id"] = "fresh-invalid-result"
        self.assertEqual(a.publish(poison)["type"], "error")
        self.assertEqual(a.query(poison["message_id"])["state"], "not_found")

    def test_local_receiver_backpressure_remains_retryable(self):
        a = self.node("a", "b", max_messages=1).start()
        request = self.echo(source="a", target="a")
        a.publish(request)
        self.until(lambda: a.query(request["message_id"])["attempts"] > 0)
        self.assertEqual(a.query(request["message_id"])["state"], "queued")
        a.stop()
        a.config["max_messages"] = 10
        private_json(a.config_path, a.config)
        a.start()
        self.assertEqual(self.answer(a, request)["payload"]["stdout"], "hello")

    @unittest.skipUnless(shutil.which("tmux"), "real mailbox requires tmux")
    def test_repeated_agent_replies_to_user_do_not_reply_to_receipts(self):
        a = self.node("a", "b", native=True).start()
        with self.capture_agent(a) as (agent, unused):
            request = self.echo(source="a", target="a")
            request.update(operation="message.send", target={"node_id":a.node_id, "agent_id":agent},
                           payload={"args":{"to":agent,"text":"user request","msg_cmd":"send","no_wait":True}})
            a.publish(request)
            self.assertEqual(self.answer(a, request)["payload"]["exit_code"], 0)
            for text in ("first reply", "second reply", "third reply"):
                reply = a.cli("msg", "reply", request["message_id"], "-t", text)
                self.assertEqual(reply.returncode, 0, reply.stderr)
                self.until(lambda: any(r.get("payload", {}).get("stdout") == text + "\n"
                                      for r in a.query(request["message_id"])["results"]))
            self.assertIn("user request", a.cli("capture", agent).stdout)

    @unittest.skipUnless(shutil.which("tmux"), "repeated mailbox requires tmux")
    def test_same_node_twenty_rounds_keep_sender_target_and_reply_correlation(self):
        a = self.node("a", "b", native=True).start()
        tool = self.base / "repeat-tool"
        tool.write_text("#!/bin/sh\nprintf 'CAM_REPEAT_READY\\n'\nexec /bin/cat\n")
        tool.chmod(0o700)
        agents, messages = [], []
        try:
            for unused in range(2):
                agent = uuid.uuid4().hex[:8]
                agents.append(agent)
                launch = self.echo("a", "a")
                launch.update(operation="agent.run", target={"node_id":a.node_id, "agent_id":agent},
                              payload={"args":{"tool":str(tool),"path":str(self.base),
                                               "tool_launcher":"none","no_default_api":True}})
                a.publish(launch)
                self.assertEqual(self.answer(a, launch)["payload"]["exit_code"], 0)
                self.until(lambda: "CAM_REPEAT_READY" in a.cli("capture", agent).stdout)
            source, target = agents
            first = self.echo("a", "a")
            first.update(operation="message.send", source={"node_id":a.node_id,"agent_id":source},
                         target={"node_id":a.node_id,"agent_id":target},
                         payload={"args":{"to":target,"text":"repeat start","msg_cmd":"send","no_wait":True}})
            first["thread_id"] = first["message_id"]
            a.publish(first)
            self.assertEqual(self.answer(a, first)["payload"]["exit_code"], 0)
            records = {v["id"]:v for v in json.loads((a.home / ".cam/agents.json").read_text())}

            def reply(actor, peer, text):
                record = records[actor]
                env = dict(a.env, CAMC_AGENT_ID=actor, CAMC_AGENT_LAUNCH_ID=record["launch_id"],
                           CAMC_AGENT_ADDRESS=record["hostname"] + ":" + actor)
                sent = a.cli("msg", "reply", first["message_id"], "-t", text, env=env)
                self.assertEqual(sent.returncode, 0, sent.stderr)
                prefix = next(v.split("=", 1)[1] for v in sent.stdout.splitlines() if v.startswith("MESSAGE_ID="))
                with sqlite3.connect(str(a.path / "router.db")) as db:
                    rows = db.execute("SELECT raw FROM messages WHERE source=? AND direction='out' AND id LIKE ?",
                                      (a.node_id, prefix + "%")).fetchall()
                self.assertEqual(len(rows), 1)
                value = json.loads(rows[0][0])
                self.assertEqual(value["source"]["agent_id"], actor)
                self.assertEqual(value["target"]["agent_id"], peer)
                self.assertEqual(value["thread_id"], first["message_id"])
                self.assertEqual(self.answer(a, value)["payload"]["exit_code"], 0)
                messages.append(value)
                return value

            for index in range(20):
                update = reply(target, source, "UPDATE_%02d_FIRST" % index)
                repeated = reply(target, source, "UPDATE_%02d_SECOND" % index)
                self.assertEqual(update["reply_to"], repeated["reply_to"])
                answer = reply(source, target, "ANSWER_%02d" % index)
                self.assertEqual(answer["reply_to"], repeated["message_id"])
            self.assertEqual(len({v["message_id"] for v in messages}), 60)
            turns = [json.loads(line) for line in (a.home / ".cam/messages.jsonl").read_text().splitlines()]
            ids = {v["message_id"] for v in messages}
            self.assertEqual(len([v for v in turns if v.get("record") == "turn" and v.get("message_id") in ids]), 60)
            left, right = a.cli("capture", source, "--lines", "2000"), a.cli("capture", target, "--lines", "2000")
            self.assertEqual((left.returncode, right.returncode), (0, 0))
            for index in range(20):
                self.assertIn("UPDATE_%02d_FIRST" % index, left.stdout)
                self.assertIn("UPDATE_%02d_SECOND" % index, left.stdout)
                self.assertIn("ANSWER_%02d" % index, right.stdout)
        finally:
            for agent in agents:
                self.assertEqual(a.cli("rm", agent).returncode, 0)

    def test_owner_pairing_is_live_idempotent_and_preserves_static_grants(self):
        a = self.node("a", "b", native=True).start()
        original = a.config_path.read_bytes()
        epoch = a.status()["server_epoch"]
        name = "new-tui-" + uuid.uuid4().hex
        command = [str(SERVER), "pair", "--config", str(a.config_path), "--client-id", name]
        result = subprocess.run(command, env=a.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        pairing = json.loads(result.stdout)
        self.assertEqual(pairing["node_id"], a.node_id)
        self.assertEqual(a.status()["server_epoch"], epoch)
        with IPC(a, name, pairing["token"]) as client:
            self.assertTrue(client.hello["management"])
            client.send({"type":"sdk.request", "id":"paired-snapshot", "action":"agents.snapshot", "args":{}})
            self.assertEqual(client.read()["data"]["agents"], [])
        again = subprocess.run(command, env=a.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout)["token"], pairing["token"])
        self.assertEqual(a.config_path.read_bytes(), original)
        token = Path(a.config["runtime_dir"]) / "paired" / (name + ".token")
        self.assertEqual(token.stat().st_mode & 0o777, 0o600)
        with self.assertRaises((EOFError, OSError)):
            IPC(a, name, "wrong-token")
        invalid = subprocess.run(command[:-1] + ["../escape"], env=a.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertNotEqual(invalid.returncode, 0)
        a.stop()
        a.start()
        with IPC(a, name, pairing["token"]) as client:
            self.assertTrue(client.hello["management"])

    def test_metadata_cache_ambiguity_dead_agents_and_cli_error_output(self):
        a, b = self.node("a", "b").start(), self.node("b", "a", echo=False).start()
        agents = [{"node_id": b.node_id, "id": "beefcafe", "name": "dead-worker", "status": "dead"},
                  {"node_id": b.node_id, "id": "cafe0001", "name": "dup", "status": "alive"},
                  {"node_id": b.node_id, "id": "cafe0002", "name": "dup", "status": "alive"}]
        self.relay("c1", [a, b], agents=agents)
        result = a.cli("--json", "status", "dead-worker")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("UNSUPPORTED_OPERATION", result.stderr)
        result = a.cli("status", "dup")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(b.status()["storage"]["echo_count"], 0)

    @unittest.skipUnless(shutil.which("tmux"), "real mailbox requires tmux")
    def test_real_agent_to_agent_mailbox_replies_are_new_messages(self):
        a, b = self.node("a", "b", native=True).start(), self.node("b", "a", native=True).start()
        self.relay("c1", [a, b])
        tool = self.base / "chat-tool"
        tool.write_text("#!/bin/sh\nprintf 'CAM_CHAT_READY\\n'\nexec /bin/cat\n")
        tool.chmod(0o700)
        agents = []
        try:
            for source, target in ((a, b), (b, a)):
                run = source.cli("run", "--node", target.label, "--tool", str(tool), "--path", str(self.base),
                                 "--tool-launcher", "none", "--no-default-api")
                self.assertEqual(run.returncode, 0, run.stderr)
                record = json.loads((target.home / ".cam/agents.json").read_text())[0]
                agents.append((target, record["id"]))
                self.until(lambda: "CAM_CHAT_READY" in target.cli("capture", record["id"]).stdout)
            aid = next(agent for node, agent in agents if node is a)
            bid = next(agent for node, agent in agents if node is b)
            first = self.echo()
            first.update(source={"node_id":a.node_id, "agent_id":aid},
                         target={"node_id":b.node_id, "agent_id":bid}, operation="message.send",
                         payload={"args":{"to":bid, "text":"first turn", "msg_cmd":"send", "no_wait":True}})
            first["thread_id"] = first["message_id"]
            a.publish(first)
            self.assertEqual(self.answer(a, first)["payload"]["exit_code"], 0)
            reply = b.cli("msg", "reply", first["message_id"], "-t", "reply to first")
            self.assertEqual(reply.returncode, 0, reply.stderr)
            second_id = next(s.split("=", 1)[1] for s in reply.stdout.splitlines() if s.startswith("MESSAGE_ID="))
            self.assertNotEqual(second_id, first["message_id"])
            self.until(lambda: "reply to first" in a.cli("capture", aid).stdout)
            again = a.cli("msg", "reply", second_id, "-t", "third turn")
            self.assertEqual(again.returncode, 0, again.stderr)
            thread_ref = next(s.split("=", 1)[1] for s in again.stdout.splitlines() if s.startswith("THREAD_ID="))
            self.assertGreaterEqual(len(thread_ref), 8)
            self.assertTrue(first["message_id"].startswith(thread_ref))
            self.until(lambda: "third turn" in b.cli("capture", bid).stdout)
        finally:
            for node, agent in agents:
                result = node.cli("rm", agent)
                self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("tmux"), "real lifecycle requires tmux")
    def test_native_sdk_terminal_create_resolve_close_and_reconnect_idempotency(self):
        node = self.node("a", "b", native=True).start()
        tool = self.base / "terminal-tool"
        tool.write_text("#!/bin/sh\nprintf 'CAM_TERMINAL_READY\\n'\nexec /bin/cat\n")
        tool.chmod(0o700)
        agent_id = None
        try:
            request = self.echo(source="a", target="a")
            request.update(operation="agent.run", target={"node_id":node.node_id,"agent_id":"beefcafe"},
                           payload={"args":{"tool":str(tool),"path":str(self.base),"name":"",
                                            "tool_launcher":"none","no_default_api":True}})
            node.publish(request)
            launch = self.answer(node, request)
            self.assertEqual(launch["payload"]["exit_code"], 0, launch)
            record = json.loads((node.home / ".cam/agents.json").read_text())[0]
            self.assertEqual(record.get("task", record)["name"], self.base.name)
            agent_id = record["id"]
            self.until(lambda: "CAM_TERMINAL_READY" in node.cli("capture", agent_id).stdout)
            paired = subprocess.run([str(SERVER), "pair", "--config", str(node.config_path),
                                     "--client-id", "terminal-test"], env=node.env,
                                    capture_output=True, text=True, check=True)
            token = json.loads(paired.stdout)["token"]
            with IPC(node, "terminal-test", token) as client:
                terminal_frames = []
                def control(action, args, identity=None):
                    mid = identity or uuid.uuid4().hex
                    client.send({"type":"sdk.request", "id":mid, "action":action, "args":args})
                    answer = client.read()
                    while answer.get("type") != "sdk.result":
                        terminal_frames.append(answer)
                        answer = client.read()
                    self.assertEqual(answer["id"], mid)
                    self.assertNotIn("error", answer, answer)
                    return answer["data"]
                args = {"agent_id":agent_id, "launch_id":record["launch_id"]}
                initial = control("terminal.list", args)["panes"]
                self.assertTrue(initial[0]["primary"])
                primary = initial[0]["pane_id"]
                create_id = uuid.uuid4().hex
                created = control("terminal.create", args, create_id)
                self.assertEqual(len(created["panes"]), len(initial) + 1)
                self.assertNotEqual(created["pane_id"], primary)
                self.assertEqual(control("terminal.create", args, create_id), created)
                attached = control("terminal.attach", dict(args, pane_id=created["pane_id"]))
                tid = attached["terminal_id"]
                while not any(f.get("type") == "terminal.snapshot" for f in terminal_frames):
                    terminal_frames.append(client.read())
                control("terminal.input", {"terminal_id":tid, "data":base64.b64encode(
                    b"echo CAM_SDK_TERM'INAL_INPUT'\n").decode()})
                def terminal_output():
                    return b"".join(base64.b64decode(f["data"]) for f in terminal_frames
                                    if f.get("type") in ("terminal.output", "terminal.snapshot"))
                while b"CAM_SDK_TERMINAL_INPUT" not in terminal_output():
                    terminal_frames.append(client.read())
                control("terminal.resize", {"terminal_id":tid,"cols":100,"rows":30})
                control("terminal.detach", {"terminal_id":tid})
                closed = control("terminal.close", dict(args, pane_id=created["pane_id"]))
                self.assertEqual(len(closed["panes"]), len(initial))
                client.send({"type":"sdk.request", "id":"close-primary", "action":"terminal.close",
                             "args":dict(args,pane_id=primary)})
                self.assertIn("cannot be closed", client.read()["error"])
                changed = dict(args, launch_id="stale-launch")
                client.send({"type":"sdk.request", "id":"stale-launch", "action":"terminal.list", "args":changed})
                self.assertIn("launch changed", client.read()["error"])
                # The execution Node gates loops from the latest stored state.
                registry = node.home / ".cam/agents.json"
                current = json.loads(registry.read_text())
                current[0].update(status="alive", state="idle", phase="started")
                registry.write_text(json.dumps(current))
                loop = {"agent_id":agent_id, "loop_id":"test-loop",
                        "options":{"text":"CAM_SDK_LOOP_CONTINUATION"}}
                first = control("loop.deliver", loop)
                self.assertEqual(first["result"]["payload"]["exit_code"], 0, first)
                self.assertTrue(control("loop.deliver", loop)["deferred"])
        finally:
            if agent_id:
                cleanup = node.cli("rm", agent_id)
                self.assertEqual(cleanup.returncode, 0, cleanup.stderr)

    @unittest.skipUnless(shutil.which("tmux"), "real lifecycle requires tmux")
    def test_camc_native_lifecycle_and_reply_returns_over_other_client(self):
        a = self.node("a", "b").start()
        b = self.node("b", "a", native=True).start()
        c1, c2 = self.relay("c1", [a, b]), self.relay("c2", [a, b])
        tool = self.base / "codex"
        tool.write_text("#!/bin/sh\nif [ \"${1:-}\" = --version ]; then echo fixture; exit 0; fi\nprintf 'CAM_ROUTER_READY\\n'\nexec /bin/cat\n")
        tool.chmod(0o700)
        configs = b.home / ".cam/configs"
        configs.mkdir(parents=True, exist_ok=True)
        (configs / "codex.toml").write_text("[adapter]\ncursor_flag_support=false\n[launch]\nready_pattern='^CAM_ROUTER_READY'\nready_flags=['MULTILINE']\nstartup_wait=0.1\n[runtime]\nlocal_links=[" + json.dumps("tmp/arg0=" + str(self.base / "sdk-arg0")) + "]\n")
        persona = self.base / "sdk-persona.txt"
        persona.write_bytes(b"SDK_SYSTEM_SOURCE\r\nline\r\n")
        workspace = a.home / "@cwd"
        workspace.mkdir()
        agent_id = None
        def records():
            path = b.home / ".cam/agents.json"
            return json.loads(path.read_text()) if path.exists() else []
        def call(*argv):
            result = a.cli(*argv)
            self.assertEqual(result.returncode, 0, (argv, result.stdout, result.stderr))
            return result
        def ready():
            def check():
                current = next((r for r in records() if r["id"] == agent_id), None)
                if current and not current.get("runtime", {}).get("preparing"):
                    return "CAM_ROUTER_READY" in call("capture", "b:" + agent_id).stdout
                return False
            self.until(check)
        try:
            call("run", "--node", "b", "--tool", "codex", "--tool-dir", str(tool.parent), "--path", "@cwd",
                 "--tool-launcher", "none", "--no-default-api",
                 "--system-file", str(persona))
            self.until(lambda: records())
            agent_id = records()[0]["id"]
            ready()
            self.assertEqual(records()[0]["context_path"], str(workspace))
            self.assertEqual(records()[0]["task"]["system_prompt"], "SDK_SYSTEM_SOURCE\nline")
            persona.unlink()
            call("send", "b:" + agent_id, "-t", "ROUTER_INPUT")
            call("key", "b:" + agent_id, "--key", "Enter")
            record = json.loads(call("--json", "status", "b:" + agent_id).stdout)
            self.assertEqual(record["id"], agent_id)
            delivery = call("msg", "send", "b:" + agent_id, "-t", "question", "--no-wait")
            mid = next(line.split("=", 1)[1] for line in delivery.stdout.splitlines() if line.startswith("MSG_ID="))
            c1.terminate()
            c1.wait(timeout=5)
            self.until(lambda: all(c["client_id"] != "c1" for c in b.status()["clients"]))
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                waiting = pool.submit(call, "msg", "wait", mid, "--timeout", "8")
                # A waiting business reply never occupies the forwarding channel.
                self.assertIn("CAM_ROUTER_READY", call("capture", "b:" + agent_id).stdout)
                reply = b.cli("msg", "reply", mid, "-t", "answer via c2")
                self.assertEqual(reply.returncode, 0, reply.stderr)
                self.assertEqual(waiting.result(timeout=10).stdout, "answer via c2\n")
            self.assertIsNone(c2.poll())
            original_launch = next(r["launch_id"] for r in records() if r["id"] == agent_id)
            retained = Path(records()[0]["runtime"]["storage"]["overlay"]["path"]) / "keep-sdk-state"
            retained.write_text("KEEP_HOME_WITH_NEW_TOOL_SESSION")
            call("reboot", "b:" + agent_id, "--tool-launcher", "none")
            ready()
            new_launch = next(r["launch_id"] for r in records() if r["id"] == agent_id)
            self.assertNotEqual(original_launch, new_launch)
            self.assertEqual(retained.read_text(), "KEEP_HOME_WITH_NEW_TOOL_SESSION")
            self.assertEqual(records()[0]["task"]["system_prompt"], "SDK_SYSTEM_SOURCE\nline")
            call("stop", "b:" + agent_id)
            self.assertEqual(records()[0]["state"], "stopped")
            call("reboot", "b:" + agent_id, "--tool-launcher", "none")
            ready()
            call("kill", "b:" + agent_id)
            self.assertEqual(records()[0]["state"], "killed")
            call("rm", "b:" + agent_id)
            self.assertEqual(records(), [])
        finally:
            if agent_id and records():
                # Only the ID and HOME created by this test may be removed.
                cleanup = b.cli("rm", agent_id)
                self.assertEqual(cleanup.returncode, 0, cleanup.stderr)


if __name__ == "__main__":
    unittest.main()
