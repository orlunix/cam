#!/usr/bin/env python3
"""Export scheduler constants using AST only; never execute the reference CLI."""
import argparse
import ast
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    workspace = Path(__file__).resolve().parents[1]
    source = workspace.parents[1] / 'src/camc_pkg'
    constants = {}

    def literal(node):
        if isinstance(node, ast.Name):
            return constants[node.id]
        if isinstance(node, ast.Dict):
            return {literal(k): literal(v) for k, v in zip(node.keys, node.values)}
        if isinstance(node, (ast.List, ast.Tuple)):
            return [literal(v) for v in node.elts]
        return ast.literal_eval(node)

    for node in ast.parse((source / 'cron.py').read_text()).body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id in (
                'DEFAULT_TTL_DAYS', 'DEFAULT_MAX_ATTEMPTS',
                'DEFAULT_TIMEOUT_SECONDS', 'DEFAULT_CONFIG', '_DUR_RE', '_HHMM_RE'
            ):
                value = node.value.args[0] if isinstance(node.value, ast.Call) else node.value
                constants[target.id] = literal(value)
    for node in ast.parse((source / 'cron_loop.py').read_text()).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'LOOP_SCHEMA_NAME' for t in node.targets):
            constants['LOOP_SCHEMA_NAME'] = literal(node.value)
    for node in ast.parse((source / 'cli.py').read_text()).body:
        if isinstance(node, ast.FunctionDef) and node.name == 'cmd_cron':
            for call in ast.walk(node):
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == 'write':
                    constants['usage'] = literal(call.args[0])
    text = json.dumps(constants, ensure_ascii=False, indent=2) + '\n'
    path = workspace / 'crates/cam-core/assets/schedule-policy.json'
    if args.check:
        if not path.exists() or path.read_text() != text:
            raise SystemExit('Schedule policy drift; run export-schedule-policy.py')
    else:
        path.write_text(text)


if __name__ == '__main__':
    main()
