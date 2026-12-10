"""Native SDK worker tests with private state and no live agents or tools."""
import copy
import json
import os
from pathlib import Path
import select
import signal
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
import uuid


BIN = Path(os.environ.get("CAMC_NATIVE_TEST_BIN", "/tmp/cam-router-target/debug/camc-rs"))


class NativeSDKTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(BIN.is_file(), "build camc-rs first")
        self.temporary = tempfile.TemporaryDirectory(prefix="cam-native-sdk-")
        self.root = Path(self.temporary.name)
        (self.root / ".cam").mkdir(mode=0o700)
        self.node = "sdk-test-" + uuid.uuid4().hex
        self.state = self.root / "operations.db"
        env = dict(os.environ, HOME=str(self.root), PATH="/usr/bin:/bin",
                   CAM_SERVER_WORKER_NODE=self.node,
                   CAM_SERVER_WORKER_STATE=str(self.state))
        for name in ("TMUX", "CAM_SERVER_SOCKET", "PYTHONPATH"):
            env.pop(name, None)
        self.process = subprocess.Popen(
            [str(BIN), "_sdk_worker"], env=env, cwd=str(self.root),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True, bufsize=0)
        self.buffer = b""
        self.assertEqual(self.read(), {"type": "backend.ready", "version": 1,
                                       "node_id": self.node})

    def tearDown(self):
        if hasattr(self, "process"):
            if self.process.poll() is None:
                os.killpg(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=5)
            for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
                pipe.close()
        self.temporary.cleanup()

    def send(self, message):
        self.process.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        self.process.stdin.flush()

    def read(self):
        deadline = time.monotonic() + 8
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            self.assertGreater(remaining, 0, "native worker response timed out")
            ready, _, _ = select.select([self.process.stdout], [], [], remaining)
            self.assertTrue(ready, "native worker response timed out")
            data = os.read(self.process.stdout.fileno(), 65536)
            self.assertTrue(data, "native worker closed its protocol stream")
            self.buffer += data
        line, self.buffer = self.buffer.split(b"\n", 1)
        return json.loads(line)

    def operation(self, source="source-node"):
        return {"type": "message", "version": 1, "message_id": uuid.uuid4().hex,
                "source": {"node_id": source},
                "target": {"node_id": self.node, "agent_id": "beefcafe"},
                "operation": "agent.status", "payload": {"args": {"json": True}},
                "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))}

    def control(self, action, args):
        self.send({"type": "backend.control", "message_id": uuid.uuid4().hex,
                   "source": {"node_id": "@management"}, "action": action, "args": args})
        answer = self.read()
        self.assertEqual(answer["type"], "backend.result", answer)
        return answer["message"]

    def test_native_operation_result_is_cached_and_conflicting_id_is_rejected(self):
        message = self.operation()
        self.send(message)
        first = self.read()
        self.assertEqual(first["type"], "backend.result", first)
        self.assertEqual(first["message"]["payload"]["exit_code"], 1)
        self.assertIn("AGENT_NOT_FOUND", first["message"]["payload"]["stderr"])
        self.send(message)
        self.assertEqual(self.read(), first)
        changed = copy.deepcopy(message)
        changed["payload"]["args"]["hash"] = True
        self.send(changed)
        answer = self.read()["message"]["payload"]
        self.assertEqual(answer["exit_code"], 2)
        self.assertIn("MESSAGE_CONFLICT", answer["stderr"])
        with sqlite3.connect(str(self.state)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM operations").fetchone()[0], 1)

    def test_same_id_from_different_sources_has_independent_results(self):
        first = self.operation("source-one")
        second = copy.deepcopy(first)
        second["source"]["node_id"] = "source-two"
        self.send(first)
        self.send(second)
        answers = [self.read(), self.read()]
        self.assertEqual({a["source_node"] for a in answers}, {"source-one", "source-two"})
        self.assertTrue(all(a["request_id"] == first["message_id"] for a in answers))
        with sqlite3.connect(str(self.state)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM operations").fetchone()[0], 2)

    def test_termination_does_not_wait_for_the_parent_to_close_stdin(self):
        self.process.terminate()
        self.assertEqual(self.process.wait(timeout=2), 0)

    def test_snapshot_and_attribute_update_keep_unrelated_record_fields(self):
        records = [{"id": "beefcafe", "name": "original", "tool": "claude",
                    "hostname": socket.gethostname(), "status": "dead", "state": "stopped",
                    "custom": {"keep": True}},
                   {"id": "cafe0001", "name": "foreign", "hostname": "foreign.invalid",
                    "status": "alive", "state": "idle", "phase": "started"}]
        path = self.root / ".cam/agents.json"
        path.write_text(json.dumps(records))
        snapshot = self.control("agents.snapshot", {})
        self.assertEqual([a["id"] for a in snapshot["agents"]], ["beefcafe"])
        updated = self.control("agent.update", {"node_id": self.node, "agent_id": "beefcafe",
                                                 "name": "updated", "tags": ["test", "test"]})
        self.assertEqual(updated["agent"]["name"], "updated", updated)
        self.assertEqual(updated["agent"]["tags"], ["test"])
        saved = json.loads(path.read_text())
        self.assertEqual(saved[0]["custom"], {"keep": True})
        self.assertEqual(saved[1], records[1])


if __name__ == "__main__":
    unittest.main()
