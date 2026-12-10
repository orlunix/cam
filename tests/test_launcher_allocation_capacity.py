"""Allocation limits must survive concurrent launches and lost transports."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from camc_pkg import cli, tool_launcher as launcher
from test_launcher_allocation_lifetime import fake_service, rows
from test_tool_launcher import _capture_run


@pytest.mark.parametrize("cores,memory,allowed", [
    (16, "134217728 K", True), (32, "256 G", True),
    (8, "134217728 K", False), (16, "16777216 K", False),
    (16, "", False), (0, "134217728 K", False),
])
def test_reuse_requires_verified_large_resources(cores, memory, allowed):
    text = "%s Processors Requested\nMEMLIMIT\n %s\n" % (cores, memory)
    assert launcher.auto_allocation_has_resources(launcher._allocation_resources(text)) is allowed
    assert not launcher.auto_allocation_has_resources({})


def test_small_allocation_is_skipped_before_attachment(monkeypatch, tmp_path):
    calls, progress, _tool = fake_service(monkeypatch, tmp_path, rows())
    original = launcher._launcher_process
    def process(argv, **kwargs):
        rc, out, err = original(argv, **kwargs)
        return rc, out.replace("134217728 K", "16777216 K"), err
    monkeypatch.setattr(launcher, "_launcher_process", process)
    argv, metadata, _ = launcher.resolve_named_tool_launcher(
        ("auto", ""), "claude", str(tmp_path), {"USER": "tester"}, progress=progress.append)
    assert metadata["transport"] == "qsub"
    assert argv[argv.index("-q") + 1] == "interactive_128g"
    assert not any(c[0] == "/fake/battach" for c in calls)
    assert any("below 16 cores / 128GB" in message for message in progress)


def test_full_job_does_not_hide_another_job_on_same_host(monkeypatch, tmp_path):
    output = rows().splitlines()[0]
    output += "\n" + output.replace("100|", "300|", 1)
    _calls, _progress, _tool = fake_service(monkeypatch, tmp_path, output)
    monkeypatch.setattr(launcher, "_allocation_slot_count", lambda job: 16 if job == "300" else 0)
    argv, metadata, _ = launcher.resolve_named_tool_launcher(
        ("auto", ""), "claude", str(tmp_path), {"USER": "tester"})
    assert metadata["job_id"] == "100" and argv[-1] == "100"


def test_parallel_job_slot_prefix_is_not_part_of_ssh_hostname():
    output = rows().splitlines()[0].replace("host-shell", "16*host-shell.example.com")
    jobs = launcher._parse_autorun_jobs(output, "claude", reusable_only=True)
    assert jobs[0]["host"] == "host-shell.example.com"
    plan = launcher._auto_remaining_plan(jobs, "battach", "ssh", "project_wrapper", "qsub", "proj")
    assert plan[1]["argv"][-2] == "host-shell.example.com"


@pytest.mark.parametrize("hosts", ["8*host-a 8*host-b", "host-a:host-b", "16*-bad"])
def test_multi_host_or_invalid_host_does_not_enter_single_host_pool(hosts):
    output = rows().splitlines()[0].replace("host-shell", hosts)
    assert not launcher._parse_autorun_jobs(output, "claude", reusable_only=True)


@pytest.mark.parametrize("memory,occupied", [(16384, 0), (131072, 16)])
def test_current_small_or_full_allocation_uses_auto_fallback(monkeypatch, tmp_path, memory, occupied):
    monkeypatch.setattr(cli, "detect_current_autorun_allocation", lambda _env:
        {"job_id": "123", "host": "host-a", "cores": 16, "memory_mb": memory})
    monkeypatch.setattr(launcher, "_allocation_slot_count", lambda _job: occupied)
    monkeypatch.setattr(cli, "resolve_named_tool_launcher", lambda *_a, **_kw:
        (["qsub", "{command}"], {"preset": "auto", "transport": "qsub"}, []))
    result = _capture_run(tmp_path, monkeypatch, "claude", "auto", strict_policy=True)
    assert "allocation" not in result["record"]["runtime"]
    assert result["record"]["runtime"]["launcher"]["transport"] == "qsub"


def _worker_code():
    return ("import sys; from camc_pkg import tool_launcher as m; "
            "m._allocation_slots_directory=lambda job:sys.argv[1]+'/slots/'+job; ")


def _worker_env():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    return env


def test_concurrent_processes_can_claim_only_sixteen_slots(tmp_path):
    code = _worker_code() + "import json; print(json.dumps(m._claim_allocation_slot('123')))"
    processes = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path)],
        env=_worker_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        for _ in range(24)]
    claims = []
    for process in processes:
        out, err = process.communicate(timeout=15)
        assert process.returncode == 0, err
        claim = json.loads(out)
        if claim:
            claims.append(claim)
    assert len(claims) == 16
    assert len(set(c[0] for c in claims)) == 16
    assert len(list((tmp_path / "slots" / "123").iterdir())) == 16


def test_full_allocation_never_starts_the_tool(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, "_allocation_slots_directory", lambda job: str(tmp_path / "slots" / job))
    for _ in range(16):
        assert launcher._claim_allocation_slot("123")
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *_a, **_kw: pytest.fail("overbooked"))
    assert launcher.run_allocation_tool("123", ["tool"]) == 75


def test_slot_released_only_after_native_tool_exits(tmp_path):
    finished = tmp_path / "finished"
    native = ("import signal,time,sys; from pathlib import Path; "
        "signal.signal(signal.SIGTERM,lambda *_:(time.sleep(.3),Path(sys.argv[1]).write_text('done'),sys.exit(0))); "
        "print('ready',flush=True); time.sleep(30)")
    code = _worker_code() + "sys.exit(m.run_allocation_tool('123',sys.argv[2:]))"
    process = subprocess.Popen([sys.executable, "-c", code, str(tmp_path),
        sys.executable, "-c", native, str(finished)], env=_worker_env(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    try:
        assert process.stdout.readline().strip() == "ready"
        process.send_signal(signal.SIGTERM)
        assert list((tmp_path / "slots" / "123").glob("slot-*"))
        _out, err = process.communicate(timeout=10)
        assert process.returncode == 0, err
        assert finished.read_text() == "done"
        assert not list((tmp_path / "slots" / "123").glob("slot-*"))
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_dead_supervisor_does_not_free_slot_for_surviving_tool(tmp_path):
    native = "import os,time; print(os.getpid(),flush=True); time.sleep(30)"
    code = _worker_code() + "sys.exit(m.run_allocation_tool('123',sys.argv[2:]))"
    process = subprocess.Popen([sys.executable, "-c", code, str(tmp_path),
        sys.executable, "-c", native], env=_worker_env(), stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, universal_newlines=True)
    child_pid = None
    try:
        child_pid = int(process.stdout.readline())
        process.kill()
        process.wait(timeout=5)
        os.kill(child_pid, 0)
        assert len(list((tmp_path / "slots" / "123").glob("slot-*"))) == 1
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        if child_pid is not None:
            try:
                os.kill(child_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


def test_one_terminal_interrupt_is_not_forwarded_twice(tmp_path):
    import pty
    import time
    count = tmp_path / "interrupts"
    ready = tmp_path / "ready"
    native = ("import signal,time,sys; from pathlib import Path; "
        "p=Path(sys.argv[1]); "
        "signal.signal(signal.SIGINT,lambda *_:p.write_text(p.read_text()+'1' if p.exists() else '1')); "
        "signal.signal(signal.SIGTERM,lambda *_:sys.exit(0)); "
        "Path(sys.argv[2]).write_text('ready'); time.sleep(30)")
    code = _worker_code() + "sys.exit(m.run_allocation_tool('123',sys.argv[2:]))"
    pid, master = pty.fork()
    if pid == 0:
        os.execve(sys.executable, [sys.executable, "-c", code, str(tmp_path),
            sys.executable, "-c", native, str(count), str(ready)], _worker_env())
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert ready.exists()
        os.killpg(pid, signal.SIGINT)  # A terminal targets the foreground group.
        deadline = time.monotonic() + 5
        while not count.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        time.sleep(.1)
        assert count.read_text() == "1"
        os.kill(pid, signal.SIGTERM)
        _, status = os.waitpid(pid, 0)
        assert os.WEXITSTATUS(status) == 0
        pid = None
    finally:
        if pid is not None:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)
        os.close(master)


def test_full_background_pool_gets_another_allocation(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text(json.dumps(dict(workdir=str(tmp_path), project_wrapper="project_wrapper", qsub="qsub",
                                     project="proj", target="/tool")))
    requested = []
    def ensure(argv, bjobs, tmux, env, workdir, index):
        requested.append(index)
        return {"job_id": str(100 + index), "host": "node"}, True
    monkeypatch.setattr(launcher, "_launcher_binary", lambda _env, names: names[0])
    monkeypatch.setattr(launcher, "_ensure_background_shell", ensure)
    monkeypatch.setattr(launcher, "_allocation_slot_count", lambda job: 16 if job == "100" else 0)
    monkeypatch.setattr(launcher.subprocess, "call", lambda argv, **kwargs: 0 if argv[-1] == "101" else 99)
    assert launcher.run_shell_allocation_launcher(str(config)) == 0
    assert requested == [0, 1]


@pytest.mark.parametrize("started", [False, True])
def test_capacity_race_retries_only_before_native_start(monkeypatch, tmp_path, started):
    marker = tmp_path / "started"
    config = tmp_path / "config.json"
    config.write_text(json.dumps(dict(workdir=str(tmp_path), project_wrapper="project_wrapper", qsub="qsub",
        project="proj", target="/tool", exec_worker=["/worker"], started_path=str(marker))))
    requested = []
    def ensure(argv, bjobs, tmux, env, workdir, index):
        requested.append(index)
        return {"job_id": str(100 + index), "host": "node"}, True
    calls = []
    def attach(argv, **kwargs):
        calls.append(argv)
        if started:
            marker.touch()
        return 75 if len(calls) == 1 else 0
    monkeypatch.setattr(launcher, "_launcher_binary", lambda _env, names: names[0])
    monkeypatch.setattr(launcher, "_ensure_background_shell", ensure)
    monkeypatch.setattr(launcher, "_allocation_slot_count", lambda _job: 0)
    monkeypatch.setattr(launcher.subprocess, "call", attach)
    assert launcher.run_shell_allocation_launcher(str(config)) == (75 if started else 0)
    assert requested == ([0] if started else [0, 1])


@pytest.mark.parametrize("event", ["Started on", "Dispatched to"])
def test_parallel_execution_host_event_verifies_large_autorun_job(event):
    from test_tool_launcher import _long_job
    candidate = {"job_id": "123", "host": "host-a"}
    output = _long_job(candidate).replace("Started on <host-a>",
        "Thu Nov 12 00:10:46: " + event + " 16 Hosts/Processors <16*host-a>")
    assert launcher._long_job_execution_host(output) == "16*host-a"
    assert launcher._verify_autorun_job_long(output, candidate, expected_user="tester")
