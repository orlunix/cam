"""The public Server bundle must keep camc/SDK on Python."""
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import tarfile

import pytest

ROOT = Path(__file__).resolve().parents[1]


def packager():
    spec = importlib.util.spec_from_file_location("python_server_packager", str(
        ROOT / "components/cam-router/scripts/package-server-python.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def python_packager(tmp_path, monkeypatch):
    module = packager()
    binary = tmp_path / "cam-server"
    elf = bytearray(64)
    elf[:4] = b"\x7fELF"
    elf[18:20] = (62).to_bytes(2, "little")
    binary.write_bytes(elf)
    monkeypatch.setattr(module.subprocess, "check_output", lambda argv, **kwargs:
                        "no dynamic loader\n" if argv[0] == "readelf"
                        else "cam-server 0.1.18\n")
    return module, binary


def test_python_bundle_contains_matching_cli_sdk_and_hashes(tmp_path, python_packager):
    version = re.search(r'__version__ = "([^"]+)"',
                        (ROOT / "src/camc_pkg/__init__.py").read_text()).group(1)
    cli = tmp_path / "camc"
    # The CLI fixture must carry fingerprints: the real packager now invokes
    # the consistency gate, rather than accepting a version string alone.
    fingerprints = {"camc_pkg/api_proxy.py": hashlib.sha256(
        (ROOT / "src/camc_pkg/api_proxy.py").read_bytes()).hexdigest()}
    cli.write_text('#!/usr/bin/env python3\n__version__ = "%s"\n'
                   '_CAMC_SOURCE_SHA256 = %r\n' % (version, fingerprints))
    module, binary = python_packager
    bundle = tmp_path / "release.bundle"
    module.package(binary, bundle, cli)
    manifest = json.loads(Path(str(bundle) + ".json").read_text())
    assert manifest["camc_engine"] == "python"
    assert manifest["sdk_version"] == manifest["camc_version"] == version
    assert manifest["sha256"] == hashlib.sha256(bundle.read_bytes()).hexdigest()
    assert manifest["camc_sha256"] == hashlib.sha256(cli.read_bytes()).hexdigest()
    with tarfile.open(bundle) as archive:
        assert archive.extractfile("camc").read() == cli.read_bytes()
        assert archive.extractfile("sdk/camc_pkg/server_worker.py").read()
        assert not any('health_advisor' in n or 'advisor_resources' in n or
                       n.startswith('sdk/advisor/') for n in archive.getnames())
        assert not any(n.startswith('sdk/camc_pkg/skills/advisor/') for n in archive.getnames())
        assert not any("camc-rs" in n for n in archive.getnames())


@pytest.mark.parametrize("payload,reason", [
    (b"\x7fELFnative-camc", "standalone Python"),
    (b'__version__ = "0.0.1"\n', "standalone Python"),
])
def test_python_release_rejects_native_or_mismatched_cli(tmp_path, python_packager, payload, reason):
    cli = tmp_path / "camc"
    cli.write_bytes(payload)
    module, binary = python_packager
    with pytest.raises(ValueError, match=reason):
        module.package(binary, tmp_path / "release.bundle", cli)
