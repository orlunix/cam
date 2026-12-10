"""Reject accidental private publication and mismatched client SDK resources."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[1]


def module(name):
    spec = importlib.util.spec_from_file_location(name, str(ROOT / 'scripts' / (name + '.py')))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


@pytest.mark.parametrize('payload, category', [
    ('-----BEGIN ' + 'PRIVATE KEY-----', 'private key'),
    ('https://' + 'alice:password' + '@example.com', 'credential URL'),
    ('/home/' + 'private-person/work', 'private home'),
    ('<<<<<<< ' + 'branch\n', 'merge conflict'),
])
def test_publication_check_reports_category_without_secret(tmp_path, payload, category):
    (tmp_path / 'example.txt').write_text(payload)
    assert module('check_public_tree').inspect(tmp_path, ['example.txt']) == [('example.txt', category)]


def test_publication_accepts_generic_examples_and_rejects_runtime_files(tmp_path):
    (tmp_path / 'example.md').write_text('/home/user/project https://example.com')
    (tmp_path / 'state.db').write_bytes(b'not for publication')
    check = module('check_public_tree')
    assert check.inspect(tmp_path, ['example.md']) == []
    assert check.inspect(tmp_path, ['state.db']) == [('state.db', 'private/generated file')]


def resources(path):
    path.mkdir()
    cli = b'canonical CLI'
    server = b'canonical Server and SDK'
    manifest = {'size': len(cli), 'sha256': hashlib.sha256(cli).hexdigest(), 'version': '1.2.3'}
    server_manifest = {'size': len(server), 'sha256': hashlib.sha256(server).hexdigest(),
        'camc_version': '1.2.3', 'camc_sha256': manifest['sha256']}
    for name, payload, data in (('camc', cli, manifest), ('cam-server.bundle', server, server_manifest)):
        (path / name).write_bytes(payload)
        (path / (name + '.json')).write_text(json.dumps(data))
    return server_manifest


def test_stage_matching_resources(tmp_path):
    source = tmp_path / 'resources'
    resources(source)
    target = tmp_path / 'checkout'
    previous = os.umask(0o077)
    try:
        module('stage_client_resources').stage(source, target)
    finally:
        os.umask(previous)
    assert (target / 'dist/camc').read_bytes() == (source / 'camc').read_bytes()
    assert (target / 'apps/cam-desktop/resources/cam-server/cam-server.bundle').read_bytes() == (source / 'cam-server.bundle').read_bytes()
    assert (target / 'dist/camc').stat().st_mode & 0o777 == 0o755
    assert (target / 'dist/camc.json').stat().st_mode & 0o777 == 0o644
    assert (target / 'apps/cam-desktop/resources/cam-server').stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize('fault', ['payload', 'version', 'embedded_cli'])
def test_stage_rejects_mismatch_before_overwriting_any_resource(tmp_path, fault):
    source = tmp_path / 'resources'
    manifest = resources(source)
    if fault == 'payload':
        (source / 'cam-server.bundle').write_bytes(b'corrupt')
    else:
        manifest['camc_version' if fault == 'version' else 'camc_sha256'] = 'wrong'
        (source / 'cam-server.bundle.json').write_text(json.dumps(manifest))
    target = tmp_path / 'checkout'
    (target / 'dist').mkdir(parents=True)
    (target / 'dist/camc').write_bytes(b'previous')
    with pytest.raises(ValueError):
        module('stage_client_resources').stage(source, target)
    assert (target / 'dist/camc').read_bytes() == b'previous'
