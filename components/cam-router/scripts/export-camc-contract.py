#!/usr/bin/env python3
"""Export the Python CLI grammar without importing or executing CAM services.

This is a migration/developer check, never a native runtime dependency. Only
argparse declarations in main() are executed; dispatch/initialization code is
excluded. The generated contract keeps hidden arguments and aliases as well as
public help, so removing a command cannot silently count as a successful port.
"""

import argparse
import ast
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
OUTPUT = ROOT / "components/cam-router/crates/camc/contract/cli.json"


def python_parser():
    source = ROOT / "src/camc_pkg/cli.py"
    tree = ast.parse(source.read_text())
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    body = []
    started = False
    for node in main.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "p" for t in node.targets):
            started = True
        if not started:
            continue
        if isinstance(node, ast.If) and "_api_proxy" in ast.dump(node.test):
            break
        body.append(node)
    # Build a function around the declarations; never import camc_pkg.cli.
    template = ast.parse("def build():\n    pass\n")
    template.body[0].body = body + [ast.Return(value=ast.Name(id="p", ctx=ast.Load()))]
    ast.fix_missing_locations(template)
    scope = {"argparse": argparse, "os": os,
             "CamArgumentParser": argparse.ArgumentParser,
             "default_tool_launcher": lambda: "@launcher_default"}
    exec(compile(template, str(source), "exec"), scope)
    return scope["build"]()


def export_parser(parser, name="camc", aliases=(), summary=None, hidden=False):
    result = {"name": name, "aliases": list(aliases), "summary": summary,
              "hidden": hidden, "description": parser.description,
              "arguments": [], "groups": [], "commands": [], "subcommand_dest": None}
    for group in parser._mutually_exclusive_groups:
        result["groups"].append({"required": group.required,
                                 "arguments": [a.dest for a in group._group_actions]})
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            result["subcommand_dest"] = action.dest
            summaries = {a.dest: a.help for a in action._choices_actions}
            seen = set()
            for child_name, child in action.choices.items():
                if id(child) in seen:
                    continue
                seen.add(id(child))
                child_aliases = [key for key, value in action.choices.items()
                                 if value is child and key != child_name]
                if name == "camc" and child_name == "attach":
                    child_aliases.append("a")  # Expanded manually before argparse.
                child_summary = summaries.get(child_name)
                child_hidden = child_summary in (None, argparse.SUPPRESS)
                result["commands"].append(export_parser(
                    child, child_name, child_aliases, None if child_hidden else child_summary, child_hidden))
            continue
        if isinstance(action, argparse._HelpAction):
            continue
        default = action.default
        if default == os.getcwd() and action.dest == "path":
            default = "@cwd"
        result["arguments"].append({
            "dest": action.dest, "options": action.option_strings,
            "action": type(action).__name__, "nargs": action.nargs,
            "required": action.required,
            "default": None if default == argparse.SUPPRESS else default,
            "suppress_default": default == argparse.SUPPRESS,
            "choices": list(action.choices) if action.choices is not None else None,
            "type": getattr(action.type, "__name__", None),
            "metavar": action.metavar, "hidden": action.help == argparse.SUPPRESS,
            "help": None if action.help == argparse.SUPPRESS else action.help,
        })
    return result


def contract():
    return {"schema_version": 1, "reference": "src/camc_pkg/cli.py",
            "parser": export_parser(python_parser()),
            "internal_entrypoints": ["_launch_worker", "_monitor", "_api_proxy",
                                     "_cron_scheduler", "_bind_codex_session",
                                     "_tunnel_keep", "--hub-drain"],
            "preparse": ["single-dash-long-option-guard", "server-local-first",
                         "machine-tunnel", "fleet-bridge", "archive-bare-reference"],
            "retired": ["apply", "machine", "context", "sync", "db-migrate", "probe"]}


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--check", action="store_true")
    options = args.parse_args()
    content = json.dumps(contract(), indent=2, ensure_ascii=False) + "\n"
    if options.check:
        if not OUTPUT.exists() or OUTPUT.read_text() != content:
            print("CLI contract differs from Python; regenerate and review parity", file=sys.stderr)
            return 1
    else:
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_text(content)
    return 0


if __name__ == "__main__":
    sys.exit(main())
