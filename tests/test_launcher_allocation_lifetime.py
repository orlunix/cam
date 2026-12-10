"""Do not couple auto-launched agents to another tool's allocation lifetime."""
import os

import pytest

from camc_pkg import tool_launcher as launcher
from test_tool_launcher import (
    _fake_launcher_binary, _install_fake_target_tool, _long_job,
    _run_fake_battach_probe,
)


@pytest.mark.parametrize("command,reusable", [
    ("tcsh", True), ("/bin/bash -il", True),
    ("zsh --login", True), ("/bin/tcsh -f", True),
    ("/bin/sh -i", True),
    ("codex --yolo", False), ("/tools/claude", False),
    ("pi --approve", False), ("cursor-agent", False),
    ("/bin/sh /workspace/.camc-auto-launch-test/target-0", False),
    ("bash -c 'exec codex'", False),
    ("tcsh -fc 'exec claude'", False),
    ("env bash", False), ("bash -s", False),
    ("bash --rcfile /workspace/start-agent", False),
    ("", False), ("-", False), ("'bad", False),
])
def test_only_standalone_shell_allocations_are_automatically_reusable(
        command, reusable):
    assert bool(launcher._reusable_shell_allocation(command)) is reusable


def rows(same_host=False, shell=True):
    safe = "100|RUN|autorun|Y|host-shell|proj|tcsh|/bin/tcsh -f|"
    unsafe = ("200|RUN|autorun|Y|%s|proj|camc|"
              "/bin/sh /workspace/.camc-auto-launch-root/target-0|" %
              ("host-shell" if same_host else "host-agent"))
    return "\n".join(([safe] if shell else []) + [unsafe])


def test_filter_precedes_host_deduplication():
    candidates = launcher._parse_autorun_jobs(
        rows(same_host=True), "claude", reusable_only=True)
    assert [c["job_id"] for c in candidates] == ["100"]


def fake_service(monkeypatch, tmp_path, output, missing_container=False):
    calls, progress = [], []
    tool_dir, tool = _install_fake_target_tool(tmp_path, "claude")
    monkeypatch.setattr(launcher, "_launcher_binary", _fake_launcher_binary)
    monkeypatch.setattr(launcher, "_current_username", lambda _env: "tester")

    def process(argv, **kwargs):
        calls.append(argv)
        if "resolve_validate" in argv:
            return 0, "proj\n", ""
        if "-noheader" in argv:
            return 0, output, ""
        if argv[:3] == ["/fake/bjobs", "-l", "-UF"]:
            candidate = next(c for c in launcher._parse_autorun_jobs(
                output, "claude") if c["job_id"] == argv[-1])
            return 0, _long_job(candidate), ""
        if argv[0] == "/fake/battach":
            if missing_container:
                return 255, "", "Error response from daemon: No such container: missing"
            return _run_fake_battach_probe(
                argv, {"PATH": str(tool_dir)}, kwargs.get("cwd"))
        pytest.fail("unexpected launcher operation: %r" % argv)

    monkeypatch.setattr(launcher, "_launcher_process", process)
    return calls, progress, tool


def test_auto_does_not_reuse_another_agents_allocation_or_ssh_host(
        monkeypatch, tmp_path):
    calls, progress, _tool = fake_service(
        monkeypatch, tmp_path, rows(shell=False))
    argv, metadata, _notices = launcher.resolve_named_tool_launcher(
        ("auto", ""), "claude", str(tmp_path), {"USER": "tester"},
        progress=progress.append)
    assert metadata["transport"] == "qsub"
    assert argv[argv.index("-q") + 1] == "interactive_128g"
    assert not any(c[0] in ("/fake/battach", "/fake/ssh") for c in calls)
    assert any("job 200" in line and "standalone shell" in line
               for line in progress)


def test_auto_reuses_independent_shell_and_keeps_tool_jobs_out_of_fallbacks(
        monkeypatch, tmp_path):
    _calls, _progress, tool = fake_service(monkeypatch, tmp_path, rows())
    argv, metadata, _notices = launcher.resolve_named_tool_launcher(
        ("auto", ""), "claude", str(tmp_path), {"USER": "tester"})
    assert argv == ["/fake/battach", "-L", "{command}", "100"]
    assert metadata["_target_tool_path"] == str(tool)
    assert "host-agent" not in str(metadata["_auto_plan"])
    assert "200" not in str(metadata["_auto_plan"])


def test_explicit_attachment_keeps_user_selected_job(
        monkeypatch, tmp_path):
    _calls, _progress, _tool = fake_service(
        monkeypatch, tmp_path, rows(shell=False))
    argv, metadata, _notices = launcher.resolve_named_tool_launcher(
        ("auto", ""), "claude", str(tmp_path), {"USER": "tester"},
        selection={"method": "battach", "job_id": "200"})
    assert argv[-1] == "200"
    assert metadata["preset"] == "manual"
    assert "_auto_plan" not in metadata


def test_lsf_run_without_working_container_is_not_success(
        monkeypatch, tmp_path):
    calls, _progress, _tool = fake_service(
        monkeypatch, tmp_path, rows(), missing_container=True)
    _argv, metadata, notices = launcher.resolve_named_tool_launcher(
        ("auto", ""), "claude", str(tmp_path), {"USER": "tester"})
    assert any(c[0] == "/fake/battach" for c in calls)
    assert metadata["transport"] == "qsub"
    assert any("No such container" in n for n in notices)


def test_inspection_uses_same_automatic_reuse_policy(monkeypatch, tmp_path):
    calls, _progress, _tool = fake_service(monkeypatch, tmp_path, rows())
    report = launcher.inspect_tool_launcher(
        "claude", str(tmp_path), {"USER": "tester"})
    assert [j["job_id"] for j in report["battach"]["jobs"]] == ["100"]
    assert report["ssh"]["hosts"] == ["host-shell"]
    assert report["battach"]["probe"] == "not checked"
    assert not any(os.path.basename(c[0]) in ("battach", "ssh", "qsub")
                   for c in calls)
