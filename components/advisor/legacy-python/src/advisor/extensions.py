"""Advisor-owned harness/extension configuration; never uses CAMC skills."""
import os
import re
import socket

from advisor import core as health


def options(cfg):
    harness = cfg.get('harness') or {}
    extensions = cfg.get('extensions') or {}
    if (not isinstance(harness, dict) or set(harness) - {'type', 'node', 'sdk_dir', 'sdk_entry', 'executable', 'entry'} or
            harness.get('type', 'pi') not in ('pi', 'claude', 'codex', 'custom')):
        raise ValueError('invalid_advisor_harness')
    for key in ('node', 'sdk_dir', 'executable', 'entry'):
        if key in harness and (not isinstance(harness[key], str) or not os.path.isabs(harness[key])):
            raise ValueError('absolute_harness_paths_required')
    if 'sdk_entry' in harness and not isinstance(harness['sdk_entry'], str):
        raise ValueError('invalid_harness_sdk_entry')
    if not isinstance(extensions, dict) or set(extensions) - {'root', 'skills', 'plugins'}:
        raise ValueError('invalid_advisor_extensions')
    for key in ('skills', 'plugins'):
        values = extensions.get(key, [])
        if (not isinstance(values, list) or len(values) > 20 or
                any(not isinstance(v, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', v) for v in values) or
                len(set(values)) != len(values)):
            raise ValueError('invalid_advisor_' + key)
    root = extensions.get('root') or os.path.join(cfg['home'], '.advisor', 'extensions', socket.gethostname())
    if not isinstance(root, str) or not os.path.isabs(os.path.expanduser(root)):
        raise ValueError('absolute_advisor_extension_root_required')
    root = os.path.abspath(os.path.expanduser(root))
    return dict(harness, type=harness.get('type', 'pi')), dict(extensions, root=root)


def confined(root, relative):
    if not isinstance(relative, str) or os.path.isabs(relative):
        raise ValueError('invalid_extension_path')
    base = os.path.realpath(root)
    path = os.path.realpath(os.path.join(base, relative))
    if os.path.commonpath((base, path)) != base or path == base:
        raise ValueError('extension_escapes_advisor_directory')
    return path


def load(cfg):
    harness, extensions = options(cfg)
    root = extensions['root']
    parts, plugins, fingerprints = [], [], {}
    def text(base, relative):
        path = confined(base, relative)
        value = health.read(path, 16384)
        fingerprints[path] = health.digest(value)
        return value
    for name in extensions.get('skills', []):
        parts.append('Advisor skill ' + name + ':\n' + text(root, 'skills/' + name + '/SKILL.md'))
    for name in extensions.get('plugins', []):
        folder = confined(root, 'plugins/' + name)
        manifest = health.load(confined(folder, 'plugin.json'), 16384)
        if (not isinstance(manifest, dict) or manifest.get('schema') != 'advisor-plugin/1' or
                set(manifest) - {'schema', 'prompt_files', 'module'}):
            raise ValueError('invalid_advisor_plugin')
        fingerprints[name + '/manifest'] = health.digest(manifest)
        files = manifest.get('prompt_files', [])
        if not isinstance(files, list) or len(files) > 10:
            raise ValueError('invalid_plugin_prompt_files')
        for relative in files:
            parts.append('Advisor plugin ' + name + ':\n' + text(folder, relative))
        if manifest.get('module'):
            module = confined(folder, manifest['module'])
            if not module.endswith('.mjs'):
                raise ValueError('advisor_plugin_requires_mjs')
            text(folder, manifest['module'])
            plugins.append(dict(id=name, module=module))
    if harness['type'] == 'custom':
        entry = harness.get('entry')
        if not isinstance(entry, str) or not os.path.isabs(entry):
            raise ValueError('absolute_custom_harness_required')
        relative = os.path.relpath(entry, root)
        harness['entry'] = confined(root, relative)
        fingerprints['harness'] = health.digest(health.read(harness['entry'], 65536))
    instructions = '\n\n'.join(parts)
    if len(instructions.encode()) > 32768:
        raise ValueError('advisor_extension_input_limit')
    return dict(harness=harness, plugins=plugins, instructions=instructions,
                fingerprint=health.digest(fingerprints))
