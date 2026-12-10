#!/usr/bin/env python3
"""Package a verified existing static Server with the Python 3.6 camc/SDK."""
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile


def package(binary, destination, camc):
    root = Path(__file__).resolve().parents[3]
    binary, destination, camc = map(Path, (binary, destination, camc))
    elf = binary.read_bytes()[:64]
    machine = int.from_bytes(elf[18:20], 'little')
    architecture = {62: 'x86_64', 183: 'aarch64'}.get(machine)
    if elf[:4] != b'\x7fELF' or not architecture:
        raise ValueError('verified Linux x86_64/aarch64 static Server required')
    headers = subprocess.check_output(['readelf', '-l', '-d', str(binary)], universal_newlines=True, timeout=8)
    if 'INTERP' in headers or '(NEEDED)' in headers:
        raise ValueError('Server must not depend on a system dynamic loader')
    version = subprocess.check_output([str(binary), 'version'], universal_newlines=True, timeout=8).strip()
    if not re.fullmatch(r'cam-server \d+\.\d+\.\d+', version):
        raise ValueError('unverified Server version')
    source_version = re.search(r'__version__ = "([^"]+)"', (root / 'src/camc_pkg/__init__.py').read_text()).group(1)
    if camc.read_bytes().startswith(b'\x7fELF') or ('__version__ = "%s"' % source_version) not in camc.read_text():
        raise ValueError('matching standalone Python camc required')
    entries = [('cam-server', binary), ('camc', camc)]
    for name in ('camc_pkg', 'cam/adapters/configs'):
        for path in sorted((root / 'src' / name).rglob('*')):
            if path.is_file() and '__pycache__' not in path.parts and path.suffix in ('.py', '.toml', '.md', '.sh'):
                entries.append(('sdk/' + str(path.relative_to(root / 'src')), path))
    with tarfile.open(str(destination), 'w', format=tarfile.USTAR_FORMAT) as archive:
        for name, path in entries:
            data = path.read_bytes()
            item = tarfile.TarInfo(name)
            item.size, item.mode = len(data), 0o700 if name in ('camc', 'cam-server') else 0o600
            archive.addfile(item, io.BytesIO(data))
    destination.chmod(0o644)
    data = destination.read_bytes()
    manifest = dict(version=version.split()[1], target=architecture + '-unknown-linux-musl', size=len(data),
                    sha256=hashlib.sha256(data).hexdigest(), camc_version=source_version,
                    sdk_version=source_version, camc_engine='python',
                    camc_sha256=hashlib.sha256(camc.read_bytes()).hexdigest())
    Path(str(destination) + '.json').write_text(json.dumps(manifest, indent=2) + '\n')
    Path(str(destination) + ".json").chmod(0o644)
    # Packaging must fail if a stale standalone CLI omits a fix present in
    # this SDK, even when both happen to claim the same release version.
    subprocess.check_call([
        sys.executable, str(root / 'scripts/check_camc_release.py'),
        '--cli', str(camc), '--bundle', str(destination),
        '--source-root', str(root / 'src'),
        '--require', 'camc_pkg/api_proxy.py', '--version', source_version,
    ])
    print(json.dumps(manifest))


if __name__ == '__main__':
    package(*sys.argv[1:])
