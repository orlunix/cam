"""Regression coverage for the publishable built-in skill inventory."""

from pathlib import Path
import re


SKILLS_ROOT = Path(__file__).parents[1] / "src" / "camc_pkg" / "skills"
EXPECTED_SKILLS = {
    "camc-cron-loop",
    "camc-diagnose",
    "camc-goal-loop",
    "camc-messaging",
    "managing-camc",
    "managing-cam-tui",
}

# API routing is publishable as a CAMC user feature, but must remain scoped to
# the managing-camc reference rather than leaking provider advice elsewhere.
FORBIDDEN_RELEASE_GUIDANCE = (
    "api-models",
    "api-token",
    "api default",
    "api check",
    "api proxy",
    "inference hub",
    "openai",
    "anthropic",
    "glm-",
    "proxy",
)

BARE_CAMC_COMMAND = re.compile(
    r"(?<![\w~/])camc\s+(?:run|list|status|capture|send|msg(?!#)|heal|cron|key|"
    r"attach|rm|stop|kill|upgrade|version|--help)\b"
)


def test_publishable_builtin_skill_inventory_and_content():
    names = {p.name for p in SKILLS_ROOT.iterdir() if p.is_dir()}
    assert names == EXPECTED_SKILLS

    for path in SKILLS_ROOT.rglob("*"):
        if (not path.is_file() or "__pycache__" in path.parts or
                path.suffix in (".pyc", ".pyo")):
            continue
        text = path.read_text(encoding="utf-8").lower()
        if path.parent.name != "managing-camc":
            for marker in FORBIDDEN_RELEASE_GUIDANCE:
                assert marker not in text, "%s contains unpublished guidance %r" % (
                    path,
                    marker,
                )
        assert not BARE_CAMC_COMMAND.search(text), (
            "%s invokes bare camc; skills must use ~/.cam/camc" % path
        )


def test_temporary_pause_skill_is_never_installed_by_default(tmp_path, monkeypatch):
    from camc_pkg import skills

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    assert "camc-lsf-pause" not in {row["name"] for row in skills.list_skills()}
    results = skills.install_home_skills()
    for statuses in results.values():
        assert set(statuses) == EXPECTED_SKILLS

    # The automatic run fallback must also exclude temporary rollout helpers.
    for config_dir in (".claude", ".codex", ".cursor", ".agents"):
        project = tmp_path / ("project-" + config_dir[1:])
        project.mkdir()
        results = skills.install_manifest_skills(str(project), config_dir=config_dir)
        assert set(results) == EXPECTED_SKILLS
        assert not (project / config_dir / "skills" / "camc-lsf-pause").exists()
    assert not list(home.rglob("camc-lsf-pause"))


def test_advisor_skills_are_separate_from_camc_installs(tmp_path, monkeypatch):
    from camc_pkg import skills
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    names = {row['name'] for row in skills.list_skills()}
    assert 'advisor' not in names and 'camc-advisor' not in names
    skills.install_home_skills()
    # The old ordinary-agent template may still exist as a nested recipe;
    # neither new SDK Advisor skill may become an installed skill entry.
    assert not [p for p in home.rglob('SKILL.md') if p.parent.name in ('advisor', 'camc-advisor')]


def test_goal_loop_skill_is_a_short_template_router_with_deterministic_checks():
    """The built-in goal-loop guide must stay operational, not become a DSL."""
    path = SKILLS_ROOT / "camc-goal-loop" / "SKILL.md"
    text = path.read_text(encoding="utf-8")

    assert len(text.splitlines()) <= 100
    assert "reference/prompt.md" in text
    assert "reference/loop.md" in text
    assert "~/.cam/camc cron add --loop" in text
    assert "deterministic project scripts" in text
    assert "~/.cam/loops/<name>.json" not in text
    assert "history_updated" not in text

    prompt = (path.parent / "reference" / "prompt.md").read_text(encoding="utf-8")
    loop = (path.parent / "reference" / "loop.md").read_text(encoding="utf-8")
    assert "deterministic project script" in prompt
    assert "deterministic project script" in loop
    assert "~/.cam/loops/" not in loop
    assert "history_updated" not in prompt
    assert "history_updated" not in loop


def test_managing_camc_documents_api_defaults_and_login_override():
    text = (SKILLS_ROOT / "managing-camc" / "SKILL.md").read_text(
        encoding="utf-8").lower()
    assert "--api name" in text
    assert "--no-default-api" in text
    assert "api default set" in text
    assert "api default clear" in text
    assert "temporary" in text or "one run" in text
    assert "login" in text
