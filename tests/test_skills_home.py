"""HOME skills take precedence; project fallback never rewrites HOME."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from camc_pkg import skills


@pytest.fixture
def homes(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    project = tmp_path / 'project'
    project.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setattr(skills, '_EMBEDDED_SKILLS', {'demo': {'SKILL.md': 'current', 'reference/a.md': 'reference'}})
    monkeypatch.setattr(skills, '__version__', '1.2.215')
    return home, project


@pytest.mark.parametrize('tool,root', [('claude', '.claude'), ('codex', '.codex'),
                                    ('cursor', '.cursor'), ('pi', '.pi/agent'), ('devin', '.config/devin')])
def test_explicit_home_install_for_each_tool(homes, tool, root):
    home, project = homes
    assert skills.install_home_skills(tool) == {tool: {'demo': 'created'}}
    installed = home / root / 'skills/demo'
    assert (installed / 'SKILL.md').read_text() == 'current'
    stamp = json.loads((installed / skills._SKILL_STAMP).read_text())
    assert stamp['version'] == '1.2.215' and 'reference/a.md' in stamp['files']
    assert not list(project.iterdir())


def test_default_install_covers_all_supported_tools(homes):
    result = skills.install_home_skills()
    assert set(result) == {'claude', 'codex', 'cursor', 'pi', 'devin'}
    assert all(status == {'demo': 'created'} for status in result.values())


@pytest.mark.parametrize('tool,config_dir', [('claude', '.claude'), ('codex', '.codex'),
                                          ('cursor', '.cursor'), ('pi', '.agents'), ('devin', '.devin')])
def test_current_home_prevents_project_copy(homes, tool, config_dir):
    home, project = homes
    skills.install_home_skills(tool)
    result = skills.install_manifest_skills(str(project), config_dir=config_dir)
    assert result == {'demo': 'home_current'}
    assert not list(project.iterdir())


def test_current_unstamped_home_content_also_works(homes):
    home, project = homes
    directory = home / '.claude/skills/demo'
    (directory / 'reference').mkdir(parents=True)
    (directory / 'SKILL.md').write_text('current')
    (directory / 'reference/a.md').write_text('reference')
    assert skills.install_manifest_skills(str(project)) == {'demo': 'home_current'}
    assert not list(project.iterdir())


def test_old_home_gets_project_fallback_and_home_is_untouched(homes, monkeypatch):
    home, project = homes
    monkeypatch.setattr(skills, '__version__', '1.2.214')
    skills.install_home_skills('claude')
    original = (home / '.claude/skills/demo/SKILL.md').read_bytes()
    monkeypatch.setattr(skills, '__version__', '1.2.215')
    monkeypatch.setattr(skills, '_EMBEDDED_SKILLS', {'demo': {'SKILL.md': 'new'}})
    assert skills.install_manifest_skills(str(project)) == {'demo': 'created'}
    assert (project / '.claude/skills/demo/SKILL.md').read_text() == 'new'
    assert (home / '.claude/skills/demo/SKILL.md').read_bytes() == original
    assert skills.install_home_skills('claude') == {'claude': {'demo': 'overwritten'}}
    assert (home / '.claude/skills/demo/SKILL.md').read_text() == 'new'


def test_newer_home_is_not_downgraded(homes, monkeypatch):
    home, project = homes
    monkeypatch.setattr(skills, '__version__', '1.2.300')
    skills.install_home_skills('claude')
    monkeypatch.setattr(skills, '__version__', '1.2.215')
    monkeypatch.setattr(skills, '_EMBEDDED_SKILLS', {'demo': {'SKILL.md': 'older'}})
    assert skills.install_manifest_skills(str(project)) == {'demo': 'home_current'}
    assert skills.install_home_skills('claude') == {'claude': {'demo': 'up_to_date'}}
    assert (home / '.claude/skills/demo/SKILL.md').read_text() == 'current'


def test_edited_home_is_preserved_and_gets_project_fallback(homes):
    home, project = homes
    skills.install_home_skills('claude')
    skill = home / '.claude/skills/demo/SKILL.md'
    skill.write_text('user customization')
    assert skills.install_manifest_skills(str(project)) == {'demo': 'created'}
    assert skills.install_home_skills('claude') == {'claude': {'demo': 'skipped_exists'}}
    assert skill.read_text() == 'user customization'
    assert skills.install_home_skills('claude', force=True) == {'claude': {'demo': 'overwritten'}}


def test_old_managed_project_copy_updates_even_when_home_is_current(homes, monkeypatch):
    home, project = homes
    skills.install_manifest_skills(str(project))
    monkeypatch.setattr(skills, '__version__', '1.2.216')
    monkeypatch.setattr(skills, '_EMBEDDED_SKILLS', {'demo': {'SKILL.md': 'new'}})
    skills.install_home_skills('claude')
    assert skills.install_manifest_skills(str(project)) == {'demo': 'overwritten'}
    assert (project / '.claude/skills/demo/SKILL.md').read_text() == 'new'


def test_force_replaces_link_without_modifying_its_target(homes):
    home, project = homes
    target = project / 'user-skill'
    target.mkdir()
    (target / 'SKILL.md').write_text('user skill')
    root = home / '.claude/skills'
    root.mkdir(parents=True)
    (root / 'demo').symlink_to(target)
    assert skills.install_home_skills('claude')['claude']['demo'] == 'skipped_exists'
    assert skills.install_home_skills('claude', force=True)['claude']['demo'] == 'overwritten'
    assert not (root / 'demo').is_symlink()
    assert (target / 'SKILL.md').read_text() == 'user skill'


def test_cli_installs_to_home_and_omits_connection_helper(homes):
    home, project = homes
    artifact = os.environ.get('CAMC_SKILLS_TEST_BIN')
    interpreter = os.environ.get('CAMC_SKILLS_TEST_PYTHON', sys.executable)
    command = [interpreter, artifact] if artifact else [interpreter, '-m', 'camc_pkg']
    env = dict(os.environ, PYTHONPATH=str(Path(skills.__file__).resolve().parents[1]))
    result = subprocess.run(command + ['skills', 'install', '--tool', 'claude', '--json'], env=env,
                            cwd=str(project), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            universal_newlines=True, timeout=15)
    assert result.returncode == 0, result.stderr
    installed = json.loads(result.stdout)['claude']
    assert installed and 'managing-camc-connections' not in installed
    assert (home / '.claude/skills/managing-camc/SKILL.md').is_file()
    assert not list(project.iterdir())
