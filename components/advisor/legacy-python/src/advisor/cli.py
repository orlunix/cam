#!/usr/bin/env python3
"""Small CLI for the independent Advisor; also backs /advisor skill."""
import argparse
import contextlib
import io
import json
import math
import os
from pathlib import Path
import socket
import time


def check(health, service, cfg, timeout):
    if service.status(cfg)['status'] != 'running':
        return dict(status='not_running'), 1
    requested = time.time()
    deadline = time.monotonic() + timeout
    unknown = dict(status='timeout', outcome='unknown',
                   instruction='Inspect report before requesting another check.')
    try:
        service.request(cfg, 'wake', timeout=min(1, timeout))
    except socket.timeout:
        return unknown, 1
    while time.monotonic() < deadline:
        report = health.inspect_advisor(cfg, 'report')
        if report['status'] == 'ok' and report['report'].get('observed_at', 0) >= requested:
            return dict(status='completed', **report['report']), 0
        time.sleep(min(.1, max(0, deadline - time.monotonic())))
    return unknown, 1


def render(result):
    print('Advisor: ' + str(result.get('status', 'unknown')))
    if 'prompt' in result:
        print('Prompt: ' + str(result.get('prompt_file')))
        print(result['prompt'])
        return
    report = result.get('report', result)
    if 'observed_at' in report:
        print('Observed: ' + time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(report['observed_at'])))
    for field in ('pid', 'heartbeat', 'cycle', 'cron', 'last_result', 'model',
                  'settings', 'service', 'harness', 'extensions', 'skills', 'plugins', 'root',
                  'prompt_file', 'report_dir', 'report_file', 'config_file', 'error_type'):
        if field in result:
            print(field.replace('_', ' ').capitalize() + ': ' + json.dumps(result[field], sort_keys=True))
    for item in report.get('findings', []):
        print('- ' + item['id'] + ' [' + item.get('severity', 'unknown') + ']')
    if report.get('coverage'):
        print('Coverage: ' + json.dumps(report['coverage'], sort_keys=True))
    if report.get('recovered'):
        print('Recovered: ' + ', '.join(report['recovered']))
    if result.get('report') and 'model' in report:
        print('Model: ' + json.dumps(report['model'], sort_keys=True))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', nargs='?', default='status',
                        choices=('status', 'report', 'check', 'prompt', 'config', 'start', 'stop',
                                 'harness', 'skills', 'plugins'))
    from advisor import __version__
    parser.add_argument('--version', action='version', version='adv ' + __version__)
    parser.add_argument('--config')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--timeout', type=float, help='Maximum wait for check completion')
    args = parser.parse_args(argv)
    try:
        selected = Path(args.config).expanduser() if args.config else (
            Path.home() / '.advisor' / (socket.gethostname() + '.json'))
        if not args.config and not selected.exists():
            legacy = selected.parent / 'config.json'
            if legacy.exists():
                selected = legacy
        if not selected.exists():
            result, code = dict(status='not_configured', config_file=str(selected)), 0 if args.action == 'status' else 1
        else:
            from advisor import core as health
            from advisor import service
            cfg = health.config(str(selected))
            if args.action == 'check':
                timeout = args.timeout if args.timeout is not None else (
                    2 * (cfg['cycle_seconds'] + cfg['model_timeout_seconds']) + 10)
                if not math.isfinite(timeout) or not 0 < timeout <= 600:
                    raise ValueError('invalid_check_timeout')
                result, code = check(health, service, cfg, timeout)
            else:
                flags = dict(status='--status', report='--report', prompt='--prompt',
                             config='--settings', start='--start', stop='--stop',
                             harness='--settings', skills='--settings', plugins='--settings')
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = health.main(['--config', str(selected), flags[args.action]])
                result = json.loads(output.getvalue())
                if not code and args.action in ('skills', 'plugins'):
                    result = dict(status='ok', root=result['extensions']['root'],
                                  **{args.action: result['extensions'].get(args.action, [])})
                elif not code and args.action == 'harness':
                    result = dict(status='ok', harness=result['harness'], model=result['model'])
        if args.json:
            print(json.dumps(result, sort_keys=True))
        else:
            render(result)
        return code
    except (OSError, ValueError, KeyError, TypeError, ImportError) as exc:
        result = dict(status='error', error_type=type(exc).__name__)
        print(json.dumps(result, sort_keys=True))
        return 1
