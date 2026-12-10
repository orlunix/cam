"""A passing source test must not hide stale CLI/SDK release payloads."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile

import pytest


spec = importlib.util.spec_from_file_location(
    "camc_release_gate", str(Path(__file__).resolve().parents[1] /
                             "scripts/check_camc_release.py"))
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


def release(tmp_path, cli_source=b"fixed", sdk_source=b"fixed", fingerprint=True):
    source = tmp_path / "src/camc_pkg"
    source.mkdir(parents=True)
    (source / "api_proxy.py").write_bytes(b"fixed")
    cli = tmp_path / "camc"
    data = '__version__ = "1.2.236"\n'
    if fingerprint:
        data += "_CAMC_SOURCE_SHA256 = %r\n" % {
            "camc_pkg/api_proxy.py": hashlib.sha256(cli_source).hexdigest()}
    cli.write_text(data)
    bundle = tmp_path / "cam-server.bundle"
    with tarfile.open(bundle, "w") as archive:
        for name, body in (("camc", cli.read_bytes()),
                           ("sdk/camc_pkg/api_proxy.py", sdk_source),
                           ("sdk/camc_pkg/__init__.py", b'__version__ = "1.2.236"\n')):
            member = tarfile.TarInfo(name)
            member.size = len(body)
            archive.addfile(member, io.BytesIO(body))
    Path(str(bundle) + ".json").write_text(json.dumps({
        "sha256": gate.digest(bundle.read_bytes()), "size": bundle.stat().st_size,
        "camc_sha256": gate.digest(cli.read_bytes()),
        "camc_version": "1.2.236", "sdk_version": "1.2.236"}))
    return cli, bundle, source.parent


def verify(files):
    return gate.check(*files, ["camc_pkg/api_proxy.py"], "1.2.236")


def test_matching_cli_sdk_and_required_fix_pass(tmp_path):
    assert verify(release(tmp_path))["ok"]


@pytest.mark.parametrize("cli,sdk,reason", [
    (b"old", b"old", "required fix omitted"),
    (b"fixed", b"old", "CLI/SDK source mismatch"),
    (b"old", b"fixed", "CLI/SDK source mismatch"),
])
def test_stale_build_or_sdk_fails_even_with_matching_versions(tmp_path, cli, sdk, reason):
    with pytest.raises(ValueError, match=reason):
        verify(release(tmp_path, cli, sdk))


def test_legacy_unfingerprinted_release_fails_closed(tmp_path):
    with pytest.raises(ValueError, match="lacks build-source fingerprints"):
        verify(release(tmp_path, fingerprint=False))


def test_modified_bundle_fails_checksum_gate(tmp_path):
    files = release(tmp_path)
    with files[1].open("ab") as output:
        output.write(b"corrupt")
    with pytest.raises(ValueError, match="checksum mismatch"):
        verify(files)
