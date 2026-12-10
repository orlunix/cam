"""Disposable JSONL peer for CAM process isolation tests; never accesses OV/CAM."""
import json
import os
import signal
import subprocess
import sys
import time

mode = sys.argv[1]
record = sys.argv[2] if len(sys.argv) > 2 else None


def log(value):
    if record:
        with open(record, "a") as stream:
            stream.write(json.dumps(value) + "\n")


def emit(value):
    sys.stdout.write(json.dumps(value) + "\n")
    sys.stdout.flush()


log({"pid": os.getpid()})
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    log({"method": method, "id": request["id"]})
    if method == "hello":
        if mode == "hang_hello":
            time.sleep(60)
        if mode == "bad_hello":
            emit({"v": 7, "id": request["id"], "result": {}})
            continue
        emit({"v": 1, "id": request["id"], "result": {
            "protocol": "ov-provider/1", "provider": "fixture",
            "capabilities": ["chats.read", "chats.write", "memory.read", "memory.write", "notes.read", "notes.write"]}})
        if mode == "flood":
            for index in range(200):
                emit({"v": 1, "event_id": str(index), "event": "unread.changed", "data": {}})
        if mode == "tree":
            child = subprocess.Popen([sys.executable, "-c", "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(60)"])
            log({"child": child.pid})
            def cleanup(*_):
                child.kill()
                child.wait()
                sys.exit(0)
            signal.signal(signal.SIGTERM, cleanup)
        if mode == "no_read":
            time.sleep(60)
        continue
    if mode == "hang":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(60)
    if mode == "commit_exit":
        log({"committed": True})
        sys.exit(3)
    if mode == "malformed":
        sys.stdout.write("not JSON\n")
        sys.stdout.flush()
        continue
    if mode == "oversize":
        sys.stdout.write("x" * (256 * 1024 + 1))
        sys.stdout.flush()
        continue
    if mode == "foreign_id":
        emit({"v": 1, "id": "someone-else", "result": {"ok": True}})
        continue
    if mode in ("error", "unauth"):
        emit({"v": 1, "id": request["id"], "error": {
            "code": "unauthenticated" if mode == "unauth" else "unavailable", "message": "test service unavailable", "outcome": "not_started"}})
        continue
    emit({"v": 1, "id": request["id"], "result": {
        "ok": True, "params": request["params"],
        "inherited_cam_env": any(key in os.environ for key in ("TMUX", "CODEX_HOME", "CAM_SERVER_TOKEN", "CLAUDE_CODE_MESSAGING_TOKEN"))}})
