"""Real Servers, Client, monitors and tmux; opt-in remote transport checks.

CAMC_LSF_TEST_JOB_ID opts into reusing an owned battach allocation; that
allocation is never submitted or killed. Only private fixture agents,
Homes and scripts are created for that mode.
CAMC_OWNER_TEST_TRANSPORT selects battach, ssh or qsub instead. SSH requires
CAMC_OWNER_TEST_HOST; qsub explicitly submits a disposable interactive job.
"""

import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

from test_cam_server_protocol import standalone_camc


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "owner_router_e2e", str(ROOT / "components/cam-router/tests/test_router_e2e.py"))
routing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(routing)


@pytest.mark.skipif(not shutil.which("tmux"), reason="requires tmux")
def test_tool_message_roundtrip_preserves_owner_and_wakes_original_pane(standalone_camc, monkeypatch):
    suite = routing.RouterTests()
    suite.setUp()
    # Shared storage is required only for the explicit LSF test.
    job = os.environ.get("CAMC_LSF_TEST_JOB_ID")
    transport = os.environ.get("CAMC_OWNER_TEST_TRANSPORT", "battach" if job else "fixture")
    assert transport in ("fixture", "none", "battach", "ssh", "qsub")
    remote = transport in ("battach", "ssh", "qsub")
    if remote:
        suite.temporary.cleanup()
        suite.temporary = tempfile.TemporaryDirectory(prefix=".camc-msg-e2e-", dir=str(ROOT))
        suite.base = Path(suite.temporary.name)
        # Recreate only the disposable harness's tokens after moving its root.
        for name in suite.tokens:
            suite.tokens[name] = suite.base / (name + ".token")
            suite.tokens[name].write_text(os.urandom(32).hex())
            suite.tokens[name].chmod(0o600)
    monkeypatch.setenv("CAM_ROUTER_CAMC_BIN", str(standalone_camc))
    evidence = Path(tempfile.mkdtemp(prefix="camc-owner-messages-e2e-"))
    runtime = tempfile.TemporaryDirectory(prefix="camc-msg-servers-")
    agents = []
    try:
        artifact = suite.base / "camc"
        shutil.copyfile(str(standalone_camc), str(artifact))
        artifact.chmod(0o700)
        def start_node(label, peer):
            node = suite.node(label, peer, native=True)
            local = Path(runtime.name) / label
            local.mkdir(mode=0o700)
            node.socket = local / "server.sock"
            node.config["runtime_dir"] = str(local)
            routing.private_json(node.config_path, node.config)
            return node.start()

        a = start_node("a", "b")
        b = start_node("b", "a")
        suite.relay("c1", [a, b])
        python = os.environ.get("CAMC_LSF_TEST_PYTHON", sys.executable)
        state = suite.base / "state"
        state.mkdir(mode=0o700)
        tool_code = suite.base / "fixture.py"
        tool_code.write_text('''import json, os, re, socket, subprocess, sys, time
role, artifact, python, state = sys.argv[1:]
def record(name, value):
    with open(os.path.join(state, name + '.json'), 'w') as f: json.dump(value, f)
def command(*args):
    p = subprocess.run([python, artifact] + list(args), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, universal_newlines=True, timeout=25)
    return dict(code=p.returncode, stdout=p.stdout, stderr=p.stderr)
def target():
    return open(os.path.join(state, 'targets.json')).read()
print('CAM_OWNER_FIXTURE_READY', flush=True)
if role == 'a':
    targets = json.loads(target())
    original_socket = targets['owner_socket']
    probe = socket.socket(socket.AF_UNIX)
    try:
        probe.settimeout(2)
        probe.connect(original_socket)
        socket_probe = dict(connected=True)
    except OSError as exc:
        socket_probe = dict(connected=False, errno=exc.errno, error=str(exc))
    finally:
        probe.close()
    os.environ['CAM_SERVER_SOCKET'] = original_socket
    record('context', dict(host=os.uname()[1], job=os.environ.get('LSB_JOBID'),
                          mount_ns=os.readlink('/proc/self/ns/mnt'),
                          uid=os.getuid(), docker=os.path.exists('/.dockerenv'),
                          os_release=open('/etc/os-release').read(),
                          libc=os.confstr('CS_GNU_LIBC_VERSION'),
                          owner_socket=original_socket, socket_probe=socket_probe,
                          tmux=os.environ.get('TMUX'),
                          address=os.environ.get('CAMC_AGENT_ADDRESS'),
                          mailbox=os.environ.get('CAMC_MESSAGE_MAILBOX')))
    record('send', command('msg', 'send', 'b:' + targets['b'], '-t', 'OWNER_REQUEST', '--no-wait'))
for line in sys.stdin:
    print('RECEIVED ' + line.strip(), flush=True)
    if 'OWNER_RETURN' in line: record('received-a', dict(line=line))
    if 'OWNER_ACK' in line: record('received-b', dict(line=line))
    found = re.search(r'\\[camc msg#([a-zA-Z0-9_-]+)\\]', line)
    if found and role == 'b' and 'OWNER_REQUEST' in line:
        record('reply-b', command('msg', 'reply', found.group(1), '-t', 'OWNER_RETURN'))
    if found and role == 'a' and 'OWNER_QUESTION' in line:
        record('reply-a', command('msg', 'reply', found.group(1), '-t', 'OWNER_ACK'))
    if role == 'b' and 'TRIGGER_QUESTION' in line:
        targets = json.loads(target())
        record('send-b', command('msg', 'send', 'a:' + targets['a'], '-t', 'OWNER_QUESTION', '--no-wait'))
''')
        launcher = suite.base / "launcher"
        if remote:
            # Exercise the production auto runner's selected transport, with a
            # failing local alternative so a passing case cannot hide fallback.
            from camc_pkg.tool_launcher import _ssh_launcher_prefix
            if transport == "battach":
                assert job and job.isdigit()
                prefix = ["/opt/lsf/bin/battach", "-L", "{command}", job]
            elif transport == "ssh":
                host = os.environ["CAMC_OWNER_TEST_HOST"]
                prefix = _ssh_launcher_prefix("/bin/ssh", host) + ["{command}"]
            else:
                prefix = ["/opt/cluster/bin/project-wrapper", "run", "example-project",
                          "/opt/cluster/bin/qsub", "-q", "interactive_16g", "-m", "linux8",
                          "-app", "example-container", "--qsla", "autorun", "-app", "affinity", "-Is"]
            builder = suite.base / "launch-transport.py"
            builder.write_text("import os, shlex, subprocess, sys\n" +
                "sys.path.insert(0, %r)\n" % str(ROOT / "src") +
                "from camc_pkg.tool_launcher import build_auto_launcher_command, launcher_target_environment\n" +
                "command, directory = build_auto_launcher_command(%r, %r, ['/bin/sh', '-c', sys.argv[1]], %r, '/bin/sh', preferred_tool_path='/bin/sh', target_env=launcher_target_environment(os.environ), local_tool_argv=['/bin/false'])\n" %
                (prefix, {"transport": transport, "_auto_plan": [],
                          "require_rocky89": transport != "battach"}, str(suite.base)) +
                "sys.exit(subprocess.call(command))\n")
            launcher.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) +
                                " " + shlex.quote(str(builder)) + ' "$@"\n')
        else:
            launcher.write_text("#!/bin/sh\nexec /bin/sh -c \"$1\"\n")
        launcher.chmod(0o700)

        def records(node):
            path = node.home / ".cam/agents.json"
            return json.loads(path.read_text()) if path.exists() else []

        def create(node, role, launch):
            tool = suite.base / ("tool-" + role)
            tool.write_text("#!/bin/sh\nif [ \"${1:-}\" = --version ]; then echo owner-fixture-1; exit 0; fi\nexec " + " ".join(shlex.quote(s) for s in
                [python, str(tool_code), role, str(artifact), python, str(state)]) + "\n")
            tool.chmod(0o700)
            result = node.cli("run", "--tool", str(tool), "--name", "owner-test-" + role,
                              "--path", str(suite.base), "--tool-launcher", launch, "--no-default-api")
            assert result.returncode == 0, result.stderr
            suite.until(lambda: records(node))
            identity = records(node)[0]["id"]
            agents.append((node, identity))
            try:
                suite.until(lambda: "CAM_OWNER_FIXTURE_READY" in node.cli("capture", identity).stdout,
                            timeout=600 if transport == "qsub" and role == "a" else 35)
            except AssertionError:
                print("FAILED TOOL CAPTURE:", node.cli("capture", identity).stdout)
                raise
            return identity

        bid = create(b, "b", "none")
        targets = {"b": bid, "owner_socket": str(a.socket)}
        (state / "targets.json").write_text(json.dumps(targets))
        aid = create(a, "a", "none" if transport == "none" else str(launcher))
        targets["a"] = aid
        (state / "targets.json").write_text(json.dumps(targets))
        suite.until(lambda: (state / "received-a.json").exists() and
                    (state / "send.json").exists() and (state / "reply-b.json").exists(), timeout=35)
        first = json.loads((state / "send.json").read_text())
        assert first["code"] == 0, first
        assert json.loads((state / "reply-b.json").read_text())["code"] == 0
        sent = b.cli("send", bid, "-t", "TRIGGER_QUESTION")
        assert sent.returncode == 0, sent.stderr
        suite.until(lambda: (state / "received-b.json").exists() and
                    (state / "reply-a.json").exists() and
                    (state / "send-b.json").exists(), timeout=35)
        assert json.loads((state / "reply-a.json").read_text())["code"] == 0
        assert json.loads((state / "send-b.json").read_text())["code"] == 0
        for filename in ("received-a.json", "received-b.json"):
            line = json.loads((state / filename).read_text())["line"]
            marker = re.search(r"\[camc msg#([0-9a-f]+)\]", line)
            assert marker and len(marker.group(1)) == 8, line
        rows = [json.loads(line) for line in (a.home / ".cam/messages.jsonl").read_text().splitlines()]
        turns = [r for r in rows if r.get("record") == "turn"]
        request = next(r for r in turns if r.get("text") == "OWNER_REQUEST")
        assert len(request["msg_id"]) == 32
        assert (request["from_id"], request["from_node"]) == (aid, a.node_id)
        assert len([r for r in turns if r.get("text") == "OWNER_REQUEST"]) == 1
        context = json.loads((state / "context.json").read_text())
        assert context["uid"] == os.getuid()
        if transport == "battach":
            assert context["job"] == job
        if remote:
            assert context["host"] != os.uname()[1]
            assert context["socket_probe"]["connected"] is False
            assert context["mailbox"]
        if transport == "qsub":
            assert context["job"] and context["job"].isdigit()
        if transport == "none":
            assert context["mailbox"] is None
            assert context["socket_probe"]["connected"] is True
        assert context["address"] == os.uname()[1] + ":" + aid
        for node, identity in agents:
            capture = node.cli("capture", identity)
            (evidence / (node.label + "-capture.txt")).write_text(capture.stdout)
        shutil.copytree(str(state), str(evidence / "state"))
        (evidence / "result.json").write_text(json.dumps({"passed": True, "job": job,
            "transport": transport, "owner_mount_ns": os.readlink('/proc/self/ns/mnt'),
            "owner_host": os.uname()[1], "context": context, "source_node": a.node_id,
            "source_agent": aid, "target_node": b.node_id, "target_agent": bid}, indent=2))
        print("Owner message E2E evidence:", evidence)
    finally:
        if (suite.base / "state").is_dir() and not (evidence / "state").exists():
            shutil.copytree(str(suite.base / "state"), str(evidence / "state"))
        for node, identity in reversed(agents):
            capture = node.cli("capture", identity)
            (evidence / (node.label + "-capture.txt")).write_text(capture.stdout)
            for log in (node.home / ".cam/logs").glob("*.log"):
                shutil.copyfile(str(log), str(evidence / (node.label + "-" + log.name)))
            result = node.cli("rm", identity)
            assert result.returncode == 0, result.stderr
        # Give terminated monitors time to close their NFS log handles.
        time.sleep(2)
        for log in suite.base.glob("*.log"):
            shutil.copyfile(str(log), str(evidence / log.name))
        suite.tearDown()
        runtime.cleanup()
