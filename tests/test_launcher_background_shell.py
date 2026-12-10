"""Independent allocation creation, reuse and the agent lifetime boundary."""
import json
import os
import shlex
import subprocess
import sys

import pytest

from camc_pkg import cli, tool_launcher as launcher
from test_tool_launcher import _executable, _long_job


@pytest.fixture(autouse=True)
def fixture_queue(monkeypatch):
    original = launcher._auto_qsub_options
    config = {"CAMC_LSF_QUEUE": "interactive_128g", "CAMC_LSF_SERVICE_CLASS": "autorun"}
    config.update({"CAMC_LSF_QUEUE_%sG" % n: "interactive_%sg" % n for n in (16, 32, 64, 128)})
    for key, value in config.items(): monkeypatch.setenv(key, value)
    monkeypatch.setattr(launcher, "_auto_qsub_options", lambda preset="auto", env=None: original(preset, dict(config, **(env or {}))))


@pytest.mark.parametrize("tty", [False, True])
def test_probe_terminal_keeps_stdin_open_instead_of_immediate_eof(tty):
    code = ("import os,select,sys; "
            "ready=select.select([0],[],[],0.03)[0]; "
            "print('ready' if ready else 'open'); "
            "sys.exit(0 if os.isatty(0) else 1)")
    rc, output, _error = launcher._launcher_process([sys.executable, "-c", code], tty=tty)
    assert rc == (0 if tty else 1)
    assert output.strip() == ("open" if tty else "ready")


def _job(job_id="123", state="RUN", command="/bin/tcsh -f", host="node-a"):
    return "%s|%s|autorun|Y|%s|proj|tcsh|%s|\n" % (job_id, state, host, command)


@pytest.mark.parametrize("state", ["DONE", "EXIT", "PSUSP", "SSUSP"])
def test_shell_verification_never_attaches_non_run(monkeypatch, state):
    monkeypatch.setattr(launcher, "_current_username", lambda _env: "tester")
    monkeypatch.setattr(launcher, "_launcher_process", lambda *_a, **_kw: (0, _job(state=state), ""))
    with pytest.raises(ValueError, match="not a RUN"):
        launcher._shell_allocation_job("bjobs", "123", {}, "/tmp")


@pytest.mark.parametrize("user,host", [("foreign", "node-a"), ("tester", "wrong-host")])
def test_shell_verification_rechecks_owner_and_execution_host(monkeypatch, user, host):
    monkeypatch.setattr(launcher, "_current_username", lambda _env: "tester")
    def process(argv, **_kwargs):
        if "-noheader" in argv:
            return 0, _job(), ""
        return 0, _long_job({"job_id": "123", "host": host}, user=user), ""
    monkeypatch.setattr(launcher, "_launcher_process", process)
    with pytest.raises(ValueError, match="ownership/host"):
        launcher._shell_allocation_job("bjobs", "123", {}, "/tmp")


def test_pending_shell_waits_and_is_not_attached(monkeypatch):
    monkeypatch.setattr(launcher, "_launcher_process", lambda *_a, **_kw: (0, _job(state="PEND"), ""))
    assert launcher._shell_allocation_job("bjobs", "123", {}, "/tmp") is None


def test_pending_record_is_not_confused_by_scheduler_progress_output(monkeypatch):
    output = "LSF is processing your request. Please wait ...\n" + _job(state="PEND")
    monkeypatch.setattr(launcher, "_launcher_process", lambda *_a, **_kw: (0, output, ""))
    assert launcher._shell_allocation_job("bjobs", "123", {}, "/tmp") is None


def test_background_request_is_reused_until_dispatch(monkeypatch, tmp_path):
    import time
    calls, jobs, state = [], [], {"created": False}
    monkeypatch.setattr(launcher, "_shell_allocation_runtime_directory",
                        lambda: str(tmp_path / "keeper"))
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    def process(argv, **kwargs):
        calls.append((argv, kwargs))
        if "has-session" in argv:
            return (0 if state["created"] else 1), "", ""
        if "new-session" in argv:
            state["created"] = True
            return 0, "", ""
        if "display-message" in argv:
            return 0, "0\n", ""
        if "capture-pane" in argv:
            return 0, "Job <123> is submitted\n", ""
        pytest.fail(repr(argv))
    def job(*_a):
        jobs.append(True)
        return None if len(jobs) == 1 else {"job_id": "123", "host": "node-a"}
    monkeypatch.setattr(launcher, "_launcher_process", process)
    monkeypatch.setattr(launcher, "_shell_allocation_job", job)
    argv = ["project_wrapper", "run", "proj", "qsub", "-Is", "/bin/tcsh -f"]
    env = dict(TMUX="parent", CAMC_AGENT_ID="agent-a", LSB_JOBID="old", PATH="/bin")
    first, created = launcher._ensure_background_shell(argv, "bjobs", "tmux", env, str(tmp_path))
    second, again = launcher._ensure_background_shell(argv, "bjobs", "tmux", env, str(tmp_path))
    assert first == second and created and not again
    submissions = [(a, k) for a, k in calls if "new-session" in a]
    assert len(submissions) == 1
    submitted, kwargs = submissions[0]
    assert submitted[-1] == "exec " + " ".join(shlex.quote(a) for a in argv)
    assert not any(k in kwargs["env"] for k in ["TMUX", "CAMC_AGENT_ID", "LSB_JOBID"])


def test_background_worker_submits_a_shell_then_attaches_exact_tool(monkeypatch, tmp_path):
    candidate = {"job_id": "123", "host": "node-a", "queue": "o_long",
                 "submit_host": "submit-node", "service_class": "autorun"}
    events = []
    receipt = tmp_path / "receipt"
    config = tmp_path / "launch.json"
    target = str(tmp_path / "exact target")
    config.write_text(json.dumps(dict(workdir=str(tmp_path), target=target,
        project_wrapper="/provider/project_wrapper", qsub="/provider/qsub", project="proj", receipt=str(receipt))))
    monkeypatch.setattr(launcher, "_launcher_binary", lambda _env, names: names[0])
    def ensure(argv, *args):
        events.append(("allocation", argv))
        return candidate, True
    def attach(argv, **kwargs):
        events.append(("tool", argv))
        return 17
    monkeypatch.setattr(launcher, "_ensure_background_shell", ensure)
    monkeypatch.setattr(launcher, "_allocation_slot_count", lambda _job: 0)
    monkeypatch.setattr(launcher.subprocess, "call", attach)
    assert launcher.run_shell_allocation_launcher(str(config)) == 17
    submit = events[0][1]
    assert submit[-1] == "/bin/sh -i" and target not in submit
    assert submit[submit.index("-q") + 1] == "interactive_128g"
    assert submit[submit.index("-n") + 1] == "16"
    assert submit[submit.index("-R") + 1] == "span[hosts=1] rusage[mem=131072]"
    assert submit[submit.index("-sla") + 1] == "autorun"
    assert events[1][1] == ["/opt/lsf/bin/battach", "-L", target, "123"]
    assert json.loads(receipt.read_text())["allocation"] == "standalone-shell"
    saved = json.loads(receipt.read_text())
    assert saved["submit_host"] == "submit-node"
    assert saved["queue"] == "o_long"
    assert saved["virtual_queue"] == "interactive_128g"
    assert receipt.stat().st_mode & 0o777 == 0o600


def test_cli_dispatches_internal_worker_before_normal_arguments(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["camc", "_allocation_launch", "/private/config"])
    monkeypatch.setattr(cli, "run_shell_allocation_launcher", lambda path: 19 if path == "/private/config" else 20)
    with pytest.raises(SystemExit) as result:
        cli.main()
    assert result.value.code == 19


def test_auto_runtime_shell_worker_keeps_native_command_and_started_fence(tmp_path):
    # The worker fixture executes the prepared target just as battach does.
    # Returning a tool error must not trigger a second local conversation.
    events = tmp_path / "tool.events"
    tool = _executable(tmp_path, "claude", 'if [ "$1" = --version ]; then exit 0; fi\n'
        'printf "%s\\n" "$*" >> %s\nexit 7' % ("%s", shlex.quote(str(events))))
    worker = tmp_path / "worker.py"
    worker.write_text("import json,os,sys\nc=json.load(open(sys.argv[1]))\nos.execv(c['target'],[c['target']])\n")
    status = str(tmp_path / "status")
    argv = ["/provider/project_wrapper", "run", "proj", "/provider/qsub", "-Is", "{command}"]
    command, directory = launcher.build_auto_launcher_command(
        argv, {"transport": "qsub", "_auto_plan": []},
        ["env", "CLAUDE_CODE_DISABLE_MOUSE=1", tool, "--dangerously-skip-permissions", "--resume", "original-session"],
        str(tmp_path), "claude", preferred_tool_path=tool, exit_status_path=status,
        allocation_worker=[sys.executable, str(worker)])
    config = json.loads((__import__("pathlib").Path(directory) / "allocation-0.json").read_text())
    assert config["qsub"] == "/provider/qsub" and config["project"] == "proj"
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    assert result.returncode == 7, result.stderr
    assert events.read_text().splitlines() == ["--dangerously-skip-permissions --resume original-session"]
    assert __import__("pathlib").Path(status + ".launcher").read_text().strip() == "battach"
    assert not os.path.exists(directory)


@pytest.mark.parametrize("initial", ["", "LSF is processing your request. Please wait ...\n"])
def test_new_shell_job_visibility_race_retries_without_resubmission(monkeypatch, initial):
    import time
    calls = []
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    def process(argv, **_kwargs):
        calls.append(argv)
        return 0, initial if len(calls) == 1 else _job(state="PEND"), ""
    monkeypatch.setattr(launcher, "_launcher_process", process)
    assert launcher._shell_allocation_job("bjobs", "123", {}, "/tmp") is None
    assert len(calls) == 2
    assert all(argv[0] == "bjobs" and argv[-1] == "123" for argv in calls)


def test_missing_shell_metadata_remains_fail_closed_after_bounded_retry(monkeypatch):
    import time
    calls = []
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    monkeypatch.setattr(launcher, "_launcher_process",
        lambda argv, **_kw: (calls.append(argv) or 0, "", ""))
    with pytest.raises(ValueError, match="did not return one job record"):
        launcher._shell_allocation_job("bjobs", "123", {}, "/tmp")
    assert len(calls) == 3
    assert all(argv[0] == "bjobs" for argv in calls)


@pytest.mark.parametrize('preset,cores,memory', [('c2g16','2','16'), ('c4g32','4','32'), ('c8g64','8','64'), ('c16g128','16','128')])
def test_explicit_resources_use_independent_shell_before_first_agent(monkeypatch, tmp_path, preset, cores, memory):
    monkeypatch.setattr(launcher, '_launcher_binary', lambda env, names: '/provider/project_wrapper' if 'project-wrapper' in names[-1] else '/provider/qsub')
    monkeypatch.setattr(launcher, '_resolve_or_save_launcher_project', lambda *a: 'proj')
    argv, metadata, _ = launcher.resolve_named_tool_launcher((preset,''), 'claude', str(tmp_path), {})
    command, directory = launcher.build_auto_launcher_command(argv, metadata, ['/tools/claude'], str(tmp_path), 'claude', allocation_worker=['camc','_allocation_launch'])
    from pathlib import Path
    config_path = Path(directory) / 'allocation-0.json'
    config = json.loads(config_path.read_text())
    assert config['preset'] == preset
    assert not (Path(directory) / 'target-1').exists()  # no local fallback
    events=[]
    def ensure(argv,*args):
        events.append(('shell',argv))
        return {'job_id':'123','host':'node-a'}, True
    monkeypatch.setattr(launcher,'_ensure_background_shell',ensure)
    monkeypatch.setattr(launcher,'_allocation_slot_count',lambda job:0)
    monkeypatch.setattr(launcher.subprocess,'call',lambda argv,**kw: events.append(('attach',argv)) or 7)
    assert launcher.run_shell_allocation_launcher(str(config_path)) == 7
    shell=events[0][1]
    assert shell[-1]=='/bin/sh -i' and config['target'] not in shell
    assert shell[shell.index('-n')+1]==cores
    assert shell[shell.index('-q')+1]=='interactive_%sg'%memory
    assert events[1][0]=='attach' and events[1][1][-1]=='123'


def test_first_agent_exit_and_restart_keep_real_background_tmux_alive(monkeypatch, tmp_path):
    # Real tmux and local fake scheduler, no LSF commands. The independent
    # keeper owns an interactive shell; attached tools are separate processes.
    import shutil
    tmux=shutil.which('tmux')
    if not tmux: pytest.skip('tmux required')
    root=str(tmp_path/'keeper')
    monkeypatch.setattr(launcher,'_shell_allocation_runtime_directory',lambda:root)
    monkeypatch.setattr(launcher,'_shell_allocation_job',lambda *a:{'job_id':'123','host':'local'})
    fake=_executable(tmp_path,'fake-qsub',"echo 'Job <123> is submitted'; exec /bin/sh -i")
    argv=[fake]
    env=dict(os.environ)
    sockets=[]
    first=second=None
    try:
        candidate,created=launcher._ensure_background_shell(argv,'unused',tmux,env,str(tmp_path))
        assert created
        from pathlib import Path
        sockets=list(Path(root).glob('*.sock'))
        first=subprocess.Popen(['/bin/sleep','60'])
        second=subprocess.Popen(['/bin/sleep','60'])
        first.terminate();first.wait(timeout=5)
        assert second.poll() is None
        same,created_again=launcher._ensure_background_shell(argv,'unused',tmux,env,str(tmp_path))
        assert same==candidate and not created_again
        assert subprocess.call([tmux,'-S',str(sockets[0]),'has-session','-t','shell'])==0
    finally:
        for p in (first,second):
            if p is not None and p.poll() is None:p.terminate();p.wait(timeout=5)
        for sock in sockets:subprocess.call([tmux,'-S',str(sock),'kill-server'])
