"""Template delivery uses existing skills/run/cron without a new CLI surface."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from camc_pkg import skills
from test_cam_server_protocol import standalone_camc


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "src/camc_pkg/skills/managing-camc/templates/advisor"


@pytest.mark.parametrize("tool,config", [("claude", ".claude"), ("codex", ".codex"),
                                        ("cursor", ".cursor"), ("pi", ".pi/agent")])
def test_home_install_ships_editable_template_and_preserves_instance(tmp_path, monkeypatch, tool, config):
    monkeypatch.setenv("HOME", str(tmp_path))
    result = skills.install_home_skills(tool)
    assert result[tool]["managing-camc"] == "created"
    installed = tmp_path / config / "skills/managing-camc/templates/advisor"
    for source in TEMPLATE.iterdir():
        assert (installed / source.name).read_bytes() == source.read_bytes()
    instance = tmp_path / "advisor-workspace"
    shutil.copytree(str(installed), str(instance))
    settings = json.loads((instance / "template.json").read_text())
    assert set(settings["skills"]).issubset(skills._EMBEDDED_SKILLS)
    assert settings["targets"] == []
    assert settings["loop"]["enabled"] and not settings["cron"]["enabled"]
    settings.update(targets=[{"address": "test-node:1234abcd"}], skills=["camc-messaging"])
    settings["loop"]["every"] = "45m"
    settings["cron"]["timeout"] = 20
    (instance / "template.json").write_text(json.dumps(settings))
    (instance / "prompt.md").write_text("User's custom review role\n")
    (instance / "loop.md").write_text("User's custom wake-up\n")
    assert skills.install_home_skills(tool)[tool]["managing-camc"] == "up_to_date"
    assert json.loads((instance / "template.json").read_text()) == settings
    assert (instance / "prompt.md").read_text() == "User's custom review role\n"
    assert (instance / "loop.md").read_text() == "User's custom wake-up\n"


def test_standalone_installs_template_without_advisor_command(standalone_camc, tmp_path):
    env = dict(os.environ, HOME=str(tmp_path), CAMC_DATA_DIR=str(tmp_path / "data"),
               CAMC_PRELUDE_DISABLE="all")
    argv = [sys.executable, str(standalone_camc)]
    installed = subprocess.run(argv + ["skills", "install", "--tool", "codex"], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
    assert installed.returncode == 0, installed.stderr
    target = tmp_path / ".codex/skills/managing-camc/templates/advisor"
    assert (target / "prompt.md").read_text() == (TEMPLATE / "prompt.md").read_text()
    assert (target / "LICENSE.txt").exists()
    missing = subprocess.run(argv + ["advisor", "--help"], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=15)
    assert missing.returncode == 2 and "invalid choice" in missing.stderr
    assert not (tmp_path / ".cam/advisors").exists()


@pytest.mark.skipif(not Path("/bin/python3").exists(), reason="no system Python")
def test_system_python_can_install_template_from_standalone(standalone_camc, tmp_path):
    result = subprocess.run(["/bin/python3", str(standalone_camc), "skills", "install", "--tool", "pi"],
        env=dict(os.environ, HOME=str(tmp_path), CAMC_DATA_DIR=str(tmp_path / "data"), CAMC_PRELUDE_DISABLE="all"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".pi/agent/skills/managing-camc/templates/advisor/template.json").exists()
