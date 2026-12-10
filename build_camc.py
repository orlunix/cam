#!/usr/bin/env python3
"""Build script: merge camc_pkg/ package into a single-file camc for deployment.

Usage:
    python build_camc.py              # Output to dist/camc
    python build_camc.py --output X   # Output to X
    python build_camc.py --verify     # Build and compare package/bundle help

The single file is stdlib-only, Python 3.6+, zero dependencies.

Build-time prelude hooks (shell fast paths) live in src/camc_pkg/prelude/.
Disable when building::

    CAMC_PRELUDE_DISABLE=capture python3 build_camc.py
    CAMC_PRELUDE_DISABLE=all python3 build_camc.py
"""

import argparse
import hashlib
import os
import re
import shlex
import symtable
import subprocess
import sys
from datetime import datetime

# Module load order (respects dependency DAG)
MODULE_ORDER = [
    "utils",
    "system_prompt",
    "adapters",
    # runtime_env must come before transport + cli: transport's
    # create_tmux_session keeps its legacy default behavior when no
    # env/tmux_bin is passed (runtime_env not needed), but cli imports
    # build_runtime_env / check_tool_readiness from runtime_env.
    "runtime_env",
    "transport",
    "detection",
    "storage",
    "remote",
    "formatters",
    # Centralized launcher policy is consumed by monitor + cli.
    "tool_launcher",
    # monitor_features MUST precede monitor: monitor.py imports
    # MonitorSnapshot / MonitorRuntime / build_features from
    # monitor_features. Earlier bundles crashed at standalone _monitor
    # entry with NameError because the helper module was missing from
    # the concatenated single-file. Replaces the v0 monitor_steps
    # entry (the old module was removed when StateManagerFeature
    # absorbed the 4 small steps).
    "monitor_features",
    "owner_messages",
    "monitor",
    "cron",
    # cron_loop must follow cron (imports helpers from it). Both are
    # consumed by cli.py for the --loop CLI surface.
    "cron_loop",
    "api_store",
    "api_metadata",
    "api_tool_adapter",
    "api_token",
    "api_routing",
    "api_proxy",
    "api_resolver",
    "skills",
    "bridge",
    "server_protocol",
    "server_client",
    "fleet_listing",
    # Isolated and lazy: setup has its own main/status/version bindings.
    "server_setup",
    "client_control",
    "cli",
]

PKG_DIR = os.path.join(os.path.dirname(__file__), "src", "camc_pkg")
SRC_DIR = os.path.join(os.path.dirname(__file__), "src")
DIST_DIR = os.path.join(os.path.dirname(__file__), "dist")
TOML_DIR = os.path.join(os.path.dirname(__file__), "src", "cam", "adapters", "configs")
SKILLS_DIR = os.path.join(os.path.dirname(__file__), "src", "camc_pkg", "skills")
INIT_PATH = os.path.join(PKG_DIR, "__init__.py")
_VERSION_RE = re.compile(r'^__version__ = "(\d+)\.(\d+)\.(\d+)"$', re.MULTILINE)


def _versioned_init_source(init_src, requested=None):
    """Return source with an explicit version or a patch-only increment."""
    match = _VERSION_RE.search(init_src)
    if not match:
        raise ValueError("src/camc_pkg/__init__.py has no X.Y.Z __version__")
    if requested:
        if not re.match(r"^\d+\.\d+\.\d+$", requested):
            raise ValueError("--version must be MAJOR.MINOR.PATCH")
        version = requested
    else:
        version = "%d.%d.%d" % (int(match.group(1)), int(match.group(2)),
                                  int(match.group(3)) + 1)
    return _VERSION_RE.sub('__version__ = "%s"' % version, init_src, count=1), version


def _advance_source_version(requested=None):
    with open(INIT_PATH, "r", encoding="utf-8") as f:
        init_src = f.read()
    updated, version = _versioned_init_source(init_src, requested)
    with open(INIT_PATH, "w", encoding="utf-8", newline="\n") as f:
        f.write(updated)
    return version


def read_module(name):
    if "." in name:
        path = os.path.join(PKG_DIR, name.replace(".", os.sep) + ".py")
    else:
        path = os.path.join(PKG_DIR, "%s.py" % name)
    with open(path, "r") as f:
        src = f.read()
    if name == "adapters":
        src = _inject_embedded_configs(src)
    elif name == "skills":
        src = _inject_embedded_skills(src)
    return src


def _inject_embedded_configs(src):
    """Inject adapter TOMLs and boot TOMLs from src/cam/adapters/configs/."""
    entries = []
    boot_entries = []
    for fname in sorted(os.listdir(TOML_DIR)):
        if not fname.endswith(".toml"):
            continue
        with open(os.path.join(TOML_DIR, fname), "r") as f:
            content = f.read()
        if fname.endswith(".boot.toml"):
            boot_entries.append('    "%s": r"""%s"""' % (fname, content))
        else:
            entries.append('    "%s": r"""%s"""' % (fname, content))
    src = src.replace(
        "_EMBEDDED_CONFIGS = {}  # populated by build_camc.py",
        "_EMBEDDED_CONFIGS = {\n%s,\n}" % ",\n".join(entries),
    )
    src = src.replace(
        "_EMBEDDED_BOOT_CONFIGS = {}  # populated by build_camc.py",
        "_EMBEDDED_BOOT_CONFIGS = {\n%s,\n}" % ",\n".join(boot_entries),
    )
    return src


def _inject_embedded_skills(src):
    """Inject skill file trees from src/camc_pkg/skills/ as a nested dict.

    _EMBEDDED_SKILLS = {
        "managing-camc": {
            "SKILL.md": "...",
            "reference/sessions.md": "...",
        },
        ...
    }
    """
    skills = {}
    for skill_name in sorted(os.listdir(SKILLS_DIR)):
        skill_dir = os.path.join(SKILLS_DIR, skill_name)
        if not os.path.isdir(skill_dir):
            continue
        files = {}
        for root, _dirs, filenames in os.walk(skill_dir):
            _dirs[:] = [name for name in _dirs if name != "__pycache__"]
            for fn in filenames:
                if fn.endswith((".pyc", ".pyo")):
                    continue
                full = os.path.join(root, fn)
                # Keys must be forward-slash relative paths on every
                # build host (os.path.relpath emits backslashes on
                # Windows, which would land as literal backslashes in
                # installed file names on the target).
                rel = os.path.relpath(full, skill_dir).replace(os.sep, "/")
                with open(full, "r", encoding="utf-8") as f:
                    files[rel] = f.read()
        if files:
            skills[skill_name] = files

    skill_entries = []
    for skill_name in sorted(skills):
        file_entries = []
        for fname in sorted(skills[skill_name]):
            content = skills[skill_name][fname]
            # Keep embedded text on one physical Python line. The import
            # consolidation below must not edit Markdown code examples.
            file_entries.append("        %r: %r" % (fname, content))
        skill_entries.append(
            '    "%s": {\n%s\n    }' % (skill_name, ",\n".join(file_entries)))

    src = src.replace(
        "_EMBEDDED_SKILLS = {}  # populated by build_camc.py",
        "_EMBEDDED_SKILLS = {\n%s,\n}" % ",\n".join(skill_entries),
    )
    return src


def read_init():
    path = os.path.join(PKG_DIR, "__init__.py")
    with open(path, "r") as f:
        return f.read()


def read_fast_capture():
    path = os.path.join(PKG_DIR, "fast_capture.py")
    with open(path, "r") as f:
        return f.read()


def strip_imports(source, module_name):
    """Remove intra-package imports (from camc_pkg... import ...) from module source.

    Handles both single-line and multi-line (parenthesized) imports.
    """
    lines = source.splitlines()
    result = []
    in_multiline_import = False
    for line in lines:
        stripped = line.strip()
        if in_multiline_import:
            # Skip until closing paren
            if ')' in stripped:
                in_multiline_import = False
            continue
        # Skip any import from camc_pkg
        if re.match(r'^from\s+camc_pkg', stripped) or re.match(r'^import\s+camc_pkg', stripped):
            # Check if it's a multi-line import (has opening paren but no closing)
            if '(' in stripped and ')' not in stripped:
                in_multiline_import = True
            continue
        result.append(line)
    return "\n".join(result)


def strip_docstring(source):
    """Strip the leading module docstring."""
    lines = source.splitlines()
    i = 0
    # Skip blank lines
    while i < len(lines) and not lines[i].strip():
        i += 1
    # Check for docstring
    if i < len(lines) and lines[i].strip().startswith('"""'):
        first = lines[i].strip()
        if first.count('"""') >= 2:
            # Single-line docstring
            i += 1
        else:
            # Multi-line docstring
            i += 1
            while i < len(lines) and '"""' not in lines[i]:
                i += 1
            if i < len(lines):
                i += 1
    # Skip blank lines after docstring
    while i < len(lines) and not lines[i].strip():
        i += 1
    return "\n".join(lines[i:])


def _is_top_level_import(line, lines, idx):
    """Check if an import line is at top-level (not inside try/except or function)."""
    stripped = line.strip()
    if not (re.match(r'^import\s+\w', stripped) or re.match(r'^from\s+(?!camc_pkg)\w', stripped)):
        return False
    # If the line has no indentation, it's top-level
    if line == stripped:
        # But check if previous non-blank line is 'try:' or 'except ...'
        for j in range(idx - 1, -1, -1):
            prev = lines[j].strip()
            if not prev:
                continue
            if prev.startswith("try:") or prev.startswith("except"):
                return False
            break
        return True
    return False


def collect_stdlib_imports(source):
    """Extract top-level stdlib import lines."""
    imports = set()
    lines = source.splitlines()
    for idx, line in enumerate(lines):
        if _is_top_level_import(line, lines, idx):
            imports.add(line.strip())
    return imports


def strip_stdlib_imports(source):
    """Remove top-level stdlib import lines (they'll be consolidated at the top)."""
    lines = source.splitlines()
    result = []
    for idx, line in enumerate(lines):
        if _is_top_level_import(line, lines, idx):
            continue
        result.append(line)
    return "\n".join(result)


def _git_info():
    """Get git short hash and check for dirty state."""
    repo = os.path.dirname(os.path.abspath(__file__))
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short=7", "HEAD"],
            cwd=repo, stderr=subprocess.DEVNULL).decode().strip()
        dirty = subprocess.call(
            ["git", "diff", "--quiet", "HEAD", "--", "src/camc_pkg/"],
            cwd=repo, stderr=subprocess.DEVNULL) != 0
        return sha + ("-dirty" if dirty else "")
    except Exception:
        return "unknown"


def _build_stamp():
    """Return build stamp: 'git-hash YYYY-MM-DD HH:MM'."""
    git = _git_info()
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    return "%s %s" % (git, ts)



def _render_shell_prelude(version_line=None, tools=()):
    """Load registered prelude hooks from camc_pkg.prelude.registry."""
    if SRC_DIR not in sys.path:
        sys.path.insert(0, SRC_DIR)
    from camc_pkg.prelude.registry import render_prelude
    lines = render_prelude()
    if (version_line is not None and
            os.environ.get("CAMC_PRELUDE_DISABLE", "").strip().lower() != "all"):
        # Shell builtins avoid parsing the entire Python artifact for a
        # read-only version query. No tmux, registry or storage startup.
        fast = [
            'if [ "$#" -eq 1 ] && [ "$1" = version ] && [ -n "${HOME:-}" ]; then',
            "    printf '%s\\n' %s" % ("%s", shlex.quote(version_line)),
            "    printf '\\nSupported tools:\\n'",
            '    _camc_configs="${HOME}/.cam/configs"',
            "    for _camc_tool in %s; do" % " ".join(shlex.quote(t) for t in tools),
            '        _camc_config="$_camc_configs/$_camc_tool.toml"',
            '        if [ -e "$_camc_config" ]; then',
            '            printf "  %s (config: %s)\\n" "$_camc_tool" "$_camc_config"',
            "        else",
            '            printf "  %s (embedded)\\n" "$_camc_tool"',
            "        fi",
            "    done",
            "    exit 0",
            "fi",
        ]
        lines[1:1] = fast
    return lines


def build():
    # 1. Read __init__.py for version, constants, logging setup
    init_src = read_init()
    source_hashes = {}
    for name in ["__init__"] + MODULE_ORDER + ["server_tcp", "fast_capture"]:
        relative = "camc_pkg/" + name.replace(".", "/") + ".py"
        with open(os.path.join(SRC_DIR, relative), "rb") as source_file:
            source_hashes[relative] = hashlib.sha256(source_file.read()).hexdigest()

    # Stamp __build__ with git hash + date
    stamp = _build_stamp()
    version = _VERSION_RE.search(init_src).group(0).split('"')[1]
    config_names = tuple(name for name in sorted(os.listdir(TOML_DIR))
                         if name.endswith(".toml") and not name.endswith(".boot.toml"))
    init_src = init_src.replace(
        '__build__ = ""  # populated by build_camc.py: "git-hash date"',
        '__build__ = "%s"' % stamp,
    )

    # 2. Collect all stdlib imports from all modules
    all_imports = set()
    all_imports.update(collect_stdlib_imports(init_src))

    module_sources = {}
    for mod in MODULE_ORDER:
        src = read_module(mod)
        if mod not in ("api_proxy", "server_setup"):
            all_imports.update(collect_stdlib_imports(src))
        module_sources[mod] = src

    # 3. Build the single file
    parts = []

    # Shebang/polyglot preamble and docstring
    parts.append('#!/bin/sh')
    # Python 3.6's file tokenizer needs an explicit codec for long embedded
    # Unicode skill literals; compile(bytes) alone does not catch this.
    parts.append('# -*- coding: utf-8 -*-')
    parts.extend(_render_shell_prelude(
        "camc v%s (%s)" % (version, stamp),
        [name.replace(".toml", "") for name in config_names]))
    parts.append('"""camc — Standalone coding agent manager (single-file build).')
    parts.append('')
    parts.append('Auto-generated from camc_pkg/ package. Do not edit directly.')
    parts.append('Edit the source in src/camc_pkg/ and rebuild with build_camc.py.')
    parts.append('"""')
    parts.append('')

    with open(os.path.join(PKG_DIR, "fast_version.py")) as handle:
        version_src = strip_imports(strip_docstring(handle.read()), "fast_version")
    parts.append(version_src)
    parts.append("_fast_version_exit = early_version_main(version=%r, build=%r, config_names=%r)" %
                 (version, stamp, config_names))
    parts.append("if _fast_version_exit is not None:")
    parts.append("    raise SystemExit(_fast_version_exit)")
    parts.append("")

    # The host contract and identity helpers also serve the inlined CLI below.
    # Keep this read-only query ahead of transport/storage initialization.
    ov_host_src = strip_imports(strip_docstring(read_module("ov_host")), "ov_host")
    parts.append(ov_host_src)
    parts.append("_ov_host_exit = early_ov_host_main(version=%r)" % version)
    parts.append("if _ov_host_exit is not None:")
    parts.append("    raise SystemExit(_ov_host_exit)")
    parts.append("")

    # Early capture fast path. Keep this before consolidated imports and the
    # inlined package body so `camc capture <exact-id>` avoids
    # the normal camc startup/import cost.
    fast_capture_src = strip_imports(
        strip_docstring(read_fast_capture()), "fast_capture"
    ).strip()
    parts.append("# " + "=" * 75)
    parts.append("# early fast capture bootstrap")
    parts.append("# " + "=" * 75)
    parts.append(fast_capture_src)
    parts.append('')
    parts.append('_fast_capture_exit = early_capture_main()')
    parts.append('if _fast_capture_exit is not None:')
    parts.append('    sys.exit(_fast_capture_exit)')
    parts.append('')

    # Consolidated imports
    stdlib_imports = sorted(all_imports)
    for imp in stdlib_imports:
        parts.append(imp)
    parts.append('')

    # __init__.py content (version, constants) — strip imports and docstring
    init_body = strip_imports(init_src, "__init__")
    init_body = strip_stdlib_imports(init_body)
    init_body = strip_docstring(init_body)
    parts.append("# " + "=" * 75)
    parts.append("# Constants and logging")
    parts.append("# " + "=" * 75)
    parts.append('')
    parts.append(init_body.strip())
    parts.append('')
    # Release tooling compares these build inputs with the bundled SDK and
    # required fix sources. No file reads or hashing occur at CLI startup.
    parts.append("_CAMC_SOURCE_SHA256 = %r" % source_hashes)
    parts.append('')

    # Each module in order
    for mod in MODULE_ORDER:
        src = module_sources[mod]
        if mod == "server_setup":
            # Preserve the same standalone implementation without importing
            # installer dependencies or shadowing camc's ordinary globals.
            parts.extend([
                "_CAM_SERVER_SETUP_SOURCE = %r" % src,
                "_CAM_SERVER_TCP_SOURCE = %r" % read_module('server_tcp'),
                "def _server_setup_main(argv=None):",
                "    namespace = {'__name__': 'camc_pkg.server_setup', '__file__': os.path.abspath(sys.argv[0])}",
                "    namespace['_CAM_SERVER_TCP_SOURCE'] = _CAM_SERVER_TCP_SOURCE",
                "    exec(compile(_CAM_SERVER_SETUP_SOURCE, '<camc.server_setup>', 'exec'), namespace)",
                "    return namespace['main'](argv)",
                "",
            ])
            continue
        body = strip_imports(src, mod)
        if mod == "api_proxy":
            # API server classes require HTTP imports at definition time.
            # Keep their complete initialization behind one loader, rather
            # than hoisting their imports into every standalone command.
            symbols = symtable.symtable(body, "api_proxy", "exec").get_symbols()
            bindings = sorted(symbol.get_name() for symbol in symbols
                              if symbol.is_assigned() or symbol.is_imported())
            parts.extend([
                "_camc_api_proxy_loaded = False",
                "_camc_api_proxy_lock = __import__('threading').RLock()",
                "def _camc_load_api_proxy():",
                "    global _camc_api_proxy_loaded, " + ", ".join(bindings),
                "    with _camc_api_proxy_lock:",
                "        if _camc_api_proxy_loaded:",
                "            return",
            ])
            parts.extend("        " + line if line else "" for line in body.splitlines())
            parts.extend([
                "        _camc_api_proxy_loaded = True",
                "def _api_proxy_run(*args, **kwargs):",
                "    _camc_load_api_proxy()",
                "    return run_api_proxy(*args, **kwargs)",
                "def _api_tool_run(*args, **kwargs):",
                "    _camc_load_api_proxy()",
                "    return run_target_api_tool(*args, **kwargs)",
                "def _api_proxy_stop(*args, **kwargs):",
                "    _camc_load_api_proxy()",
                "    return stop_agent_api_proxy(*args, **kwargs)",
                "",
            ])
            continue
        body = strip_stdlib_imports(body)
        body = strip_docstring(body)
        parts.append('')
        parts.append("# " + "=" * 75)
        parts.append("# %s" % mod)
        parts.append("# " + "=" * 75)
        parts.append('')
        parts.append(body.strip())
        if mod == "bridge":
            # cli's lazy aliased imports are stripped in the single-file
            # build; retain their names for normal and --hub-drain entry.
            parts.extend([
                "_hub_drain = hub_drain",
                "_bridge_route = route",
                "_bridge_submit = submit",
            ])
        parts.append('')

    # Entry point
    parts.append('')
    parts.append('if __name__ == "__main__":')
    parts.append('    main()')
    parts.append('')

    return "\n".join(parts)


def main():
    parser = argparse.ArgumentParser(description="Build single-file camc from camc_pkg/")
    parser.add_argument("--output", "-o", default=os.path.join(DIST_DIR, "camc"),
                        help="Output file path [default: dist/camc]")
    parser.add_argument("--verify", action="store_true",
                        help="Build and verify help output matches")
    parser.add_argument("--version", metavar="MAJOR.MINOR.PATCH",
                        help="Set the release version explicitly (otherwise increment patch)")
    args = parser.parse_args()

    _advance_source_version(args.version)
    output = build()

    # Ensure output directory exists
    out_dir = os.path.dirname(args.output)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    with open(args.output, "w", encoding="utf-8", newline="\n") as f:
        f.write(output)
    os.chmod(args.output, 0o755)

    lines = output.count("\n")

    # Extract version from built output
    ver = "?"
    for line in output.splitlines():
        if line.startswith("__version__"):
            ver = line.split('"')[1]
            break
    stamp = _build_stamp()

    print("Built %s  v%s (%s, %d lines)" % (args.output, ver, stamp, lines))

    # Append to build log
    log_path = os.path.join(os.path.dirname(__file__), "dist", "BUILD_LOG.md")
    repo_root = os.path.dirname(os.path.abspath(__file__))
    try:
        git_log = subprocess.check_output(
            ["git", "log", "--oneline", "-5", "--", "src/camc_pkg/"],
            cwd=repo_root, stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        git_log = "(no git)"
    entry = "## v%s  %s\n\n- Lines: %d\n- Output: %s\n- Recent changes:\n```\n%s\n```\n\n" % (
        ver, stamp, lines, args.output, git_log)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(entry)

    if args.verify:
        # Compare help outputs
        for cmd in ["--help", "run --help", "list --help", "version"]:
            pkg_out = subprocess.check_output(
                [sys.executable, "-m", "camc_pkg"] + cmd.split(),
                stderr=subprocess.STDOUT).decode()
            built_out = subprocess.check_output(
                [sys.executable, args.output] + cmd.split(),
                stderr=subprocess.STDOUT).decode()
            if pkg_out != built_out:
                print("MISMATCH: camc_pkg %s vs built %s" % (cmd, cmd))
                print("--- package ---")
                print(pkg_out[:500])
                print("--- built ---")
                print(built_out[:500])
                sys.exit(1)
            print("  ✓ %s matches" % cmd)
        print("Verification passed!")


if __name__ == "__main__":
    main()
