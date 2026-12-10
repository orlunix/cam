#!/usr/bin/env python3
"""Export literal maintenance policy without importing the Python runtime."""
import argparse
import ast
import json
from pathlib import Path


def literals(path, names):
    result = {}
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in names:
                    result[target.id] = ast.literal_eval(node.value)
    assert set(result) == set(names), (path, names)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    workspace = Path(__file__).resolve().parents[1]
    source = workspace.parents[1] / 'src/camc_pkg'
    version = literals(source / '__init__.py', ['__version__', '__build__'])
    tmux = literals(source / 'transport.py', ['_CAMC_TMUX_CONFIG_VERSION', '_CAMC_TMUX_CONFIG_BODY'])
    policy = {'source_version': version['__version__'], 'source_build': version['__build__'],
              'tmux_version': tmux['_CAMC_TMUX_CONFIG_VERSION'],
              'tmux_config': tmux['_CAMC_TMUX_CONFIG_BODY'].format(version=tmux['_CAMC_TMUX_CONFIG_VERSION'])}
    text = json.dumps(policy, ensure_ascii=False, indent=2) + '\n'
    target = workspace / 'crates/cam-core/assets/maintenance-policy.json'
    if args.check:
        if not target.is_file() or target.read_text() != text:
            raise SystemExit('Maintenance policy drift; run scripts/export-maintenance-policy.py')
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)


if __name__ == '__main__':
    main()
