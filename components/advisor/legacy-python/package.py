#!/usr/bin/env python3
"""Package Advisor alone. No CAMC build, Server bundle or SDK installation."""
import hashlib
import io
import json
import re
from pathlib import Path
import sys
import tarfile


def package(destination):
    root = Path(__file__).resolve().parent
    paths = [root / name for name in ('adv', 'README.md', 'DESIGN.md', 'config.example.json', 'prompt.md')]
    paths += [p for folder in ('src', 'skills') for p in (root / folder).rglob('*')
              if p.is_file() and '__pycache__' not in p.parts and p.suffix in ('.py', '.mjs', '.md')]
    entries = []
    for path in sorted(paths):
        if path.is_symlink():
            raise ValueError('advisor_package_symlink')
        name = str(path.relative_to(root))
        entries.append((name, path.read_bytes()))
    version = re.search(r'__version__ = "([^"]+)"', (root / 'src/advisor/__init__.py').read_text()).group(1)
    manifest = dict(name='advisor', version=version, platform='linux', python='>=3.6',
                    files={name: hashlib.sha256(data).hexdigest() for name, data in entries})
    entries.append(('manifest.json', (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode()))
    destination = Path(destination)
    with tarfile.open(str(destination), 'w', format=tarfile.USTAR_FORMAT) as archive:
        for name, data in entries:
            item = tarfile.TarInfo('advisor/' + name)
            item.mode = 0o755 if name == 'adv' else 0o644
            item.size = len(data)
            archive.addfile(item, io.BytesIO(data))
    result = dict(name='advisor', version=version, path=str(destination),
                  sha256=hashlib.sha256(destination.read_bytes()).hexdigest())
    print(json.dumps(result, sort_keys=True))
    return result


if __name__ == '__main__':
    package(*sys.argv[1:])
