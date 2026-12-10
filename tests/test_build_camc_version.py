"""Release-version policy for the single-file camc generator."""

import ast
import importlib.util
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location("build_camc", ROOT / "build_camc.py")
build_camc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build_camc)


def test_normal_build_bumps_only_patch_version():
    updated, version = build_camc._versioned_init_source(
        '__version__ = "1.2.999"\n', requested=None)

    assert version == "1.2.1000"
    assert updated == '__version__ = "1.2.1000"\n'


def test_explicit_version_is_the_only_way_to_change_major_or_minor():
    updated, version = build_camc._versioned_init_source(
        '__version__ = "1.2.1"\n', requested="2.0.0")

    assert version == "2.0.0"
    assert updated == '__version__ = "2.0.0"\n'


@pytest.mark.parametrize("requested", ("1.2", "v1.2.3", "1.2.3.4", "one.two.three"))
def test_explicit_version_requires_three_numeric_parts(requested):
    with pytest.raises(ValueError):
        build_camc._versioned_init_source('__version__ = "1.2.1"\n', requested)


def test_built_skill_documents_preserve_every_source_file():
    """Import consolidation must not remove lines inside Markdown examples."""
    tree = ast.parse(build_camc.build())
    embedded = next(ast.literal_eval(node.value) for node in tree.body
                    if isinstance(node, ast.Assign) and any(
                        isinstance(target, ast.Name) and target.id == "_EMBEDDED_SKILLS"
                        for target in node.targets))
    root = ROOT / "src" / "camc_pkg" / "skills"
    expected = {skill.name: {
        path.relative_to(skill).as_posix(): path.read_text(encoding="utf-8")
        for path in skill.rglob("*") if path.is_file()
        and "__pycache__" not in path.parts and path.suffix not in (".pyc", ".pyo")
    } for skill in root.iterdir() if skill.is_dir()}
    assert embedded == expected


def test_bundle_executes_as_a_file_on_python36(tmp_path):
    interpreter = Path("/bin/python3")
    if not interpreter.exists():
        pytest.skip("Python 3.6 host interpreter unavailable")
    version = subprocess.check_output([str(interpreter), "--version"]).decode()
    if "3.6." not in version:
        pytest.skip("host interpreter is not Python 3.6")
    path = tmp_path / "camc"
    path.write_text(build_camc.build(), encoding="utf-8")
    # compile(bytes) passes even when the 3.6 file tokenizer fails on an
    # undeclared codec and a long Unicode skill literal. Execute the file.
    result = subprocess.run([str(interpreter), str(path), "version"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert b"camc v" in result.stdout


def test_skill_sources_skip_binary_python_caches(tmp_path, monkeypatch):
    from camc_pkg import skills
    root = tmp_path / "skills"
    skill = root / "demo"
    (skill / "scripts/__pycache__").mkdir(parents=True)
    (skill / "SKILL.md").write_text("text skill")
    (skill / "scripts/run.py").write_text("print('hello')\n")
    (skill / "scripts/__pycache__/run.cpython-312.pyc").write_bytes(b"\xff\x00")
    (skill / "scripts/old.pyc").write_bytes(b"\xff\x00")
    monkeypatch.setattr(build_camc, "SKILLS_DIR", str(root))
    tree = ast.parse(build_camc._inject_embedded_skills("_EMBEDDED_SKILLS = {}  # populated by build_camc.py"))
    expected = {"demo": {"SKILL.md": "text skill", "scripts/run.py": "print('hello')\n"}}
    assert ast.literal_eval(tree.body[0].value) == expected
    monkeypatch.setattr(skills, "__file__", str(tmp_path / "skills.py"))
    monkeypatch.setattr(skills, "_EMBEDDED_SKILLS", {})
    skills._load_dev_skills_fallback()
    assert skills._EMBEDDED_SKILLS == expected
