"""Independent opt-in Advisor. Optional target adapters and SDK workers.

The present service backend supports Linux/Python 3.6+, not every OS.
The default scope is empty; CAMC is never imported without explicit opt-in.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import math
import os
import selectors
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time


LIMIT = 2 * 1024 * 1024
DEFAULTS = dict(enabled=False, adapter='none', interval_seconds=300, cycle_seconds=60,
                probe_seconds=1, startup_seconds=600, monitor_stale_seconds=180,
                model_timeout_seconds=30, model_interval_seconds=3600,
                retry_seconds=900, max_calls_per_day=24, max_output_tokens=1024,
                max_input_bytes=32768, max_agents=2000, exclude=[])


def read(path, limit=LIMIT):
    """Bounded, owned regular files only; never follow a final symlink/FIFO."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError('unsafe_file')
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError('oversized_file')
    return data.decode('utf-8')


def load(path, limit=LIMIT):
    return json.loads(read(path, limit))


def object_file(path):
    value = load(path)
    if not isinstance(value, dict):
        raise ValueError('expected_object_file')
    return value


def private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('unsafe_runtime_directory')


def save(path, value):
    fd, tmp = tempfile.mkstemp(prefix='.health-', dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, sort_keys=True, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def same_host(a, b):
    return isinstance(a, str) and (a == b or (
        ('.' not in a or '.' not in b) and a.split('.')[0] == b.split('.')[0]))


def epoch(value):
    try:
        return datetime.datetime.strptime(value[:19], '%Y-%m-%dT%H:%M:%S').replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def config(path):
    cfg = dict(DEFAULTS)
    raw = load(path, 65536)
    if not isinstance(raw, dict) or set(raw) - set(DEFAULTS) - {
            'prompt_file', 'model', 'home', 'report_dir', 'server_socket', 'tmux_bin', 'service',
            'harness', 'extensions', 'camc'}:
        raise ValueError('invalid_config_fields')
    cfg.update(raw)
    for key in DEFAULTS:
        if key in ('enabled', 'exclude', 'adapter'):
            continue
        n = cfg[key]
        if type(n) not in (int, float) or not math.isfinite(n) or not 0 < n <= 10000000:
            raise ValueError('invalid_' + key)
    for key in ('max_agents', 'max_calls_per_day', 'max_output_tokens', 'max_input_bytes'):
        if type(cfg[key]) is not int:
            raise ValueError('invalid_' + key)
    for key, upper in (('cycle_seconds', 120), ('probe_seconds', 5), ('model_timeout_seconds', 60),
                       ('max_input_bytes', 65536), ('max_output_tokens', 4096), ('max_calls_per_day', 100)):
        if cfg[key] > upper:
            raise ValueError('excessive_' + key)
    if (type(cfg['enabled']) is not bool or not isinstance(cfg['exclude'], list) or
            not all(isinstance(x, str) for x in cfg['exclude'])):
        raise ValueError('invalid_scope')
    if cfg['adapter'] not in ('none', 'camc'):
        raise ValueError('unsupported_advisor_adapter')
    integration = cfg.get('camc', {})
    if (not isinstance(integration, dict) or set(integration) - {'sdk_root', 'cron_watchdog'} or
            type(integration.get('cron_watchdog', False)) is not bool or
            (integration.get('cron_watchdog') and cfg['adapter'] != 'camc')):
        raise ValueError('invalid_camc_integration')
    if 'sdk_root' in integration and (not isinstance(integration['sdk_root'], str) or
            not os.path.isabs(integration['sdk_root'])):
        raise ValueError('absolute_camc_sdk_required')
    if (integration.get('cron_watchdog') or cfg['adapter'] == 'camc') and not integration.get('sdk_root'):
        raise ValueError('camc_adapter_sdk_required')
    cfg['home'] = os.path.abspath(os.path.expanduser(cfg.get('home') or '~'))
    cfg['report_dir'] = os.path.abspath(os.path.expanduser(cfg.get('report_dir') or os.path.join(
        cfg['home'], '.advisor', 'reports', socket.gethostname())))
    return cfg


def finding(target, code, severity='warning'):
    return dict(id=target + '/' + code, target=target, code=code, severity=severity)


def collect_evidence(cfg):
    if cfg.get('adapter', 'none') == 'camc':
        from advisor.adapters.camc import Collector
        from advisor.adapters.camc import camc_module
        camc_module(cfg, 'storage')
        return Collector(cfg).collect()
    # Standalone mode is an empty monitoring scope, not a claim about CAM health.
    return dict(schema='advisor-evidence/1', host=socket.gethostname(),
                observed_at=time.time(), adapter='none', agents=[], findings=[],
                complete=True, coverage=dict(status='no_targets'))


def model_review(cfg, payload):
    """Fixed child argv, clean environment, bounded pipe I/O and process group."""
    model = cfg['model']
    from urllib.parse import urlsplit
    url = urlsplit(model.get('base_url', ''))
    if (url.username or url.password or url.query or url.fragment or not url.hostname or
            (url.scheme != 'https' and not (url.scheme == 'http' and
                url.hostname in ('localhost', '127.0.0.1', '::1')))):
        raise ValueError('unsafe_api_url')
    from advisor.extensions import load as load_extensions
    extension = load_extensions(cfg)
    harness = extension['harness']
    node = harness.get('node') or model.get('node')
    sdk = harness.get('sdk_dir') or model.get('sdk_dir')
    if not node or not os.path.isabs(node) or (harness['type'] != 'custom' and (not sdk or not os.path.isabs(sdk))):
        raise ValueError('absolute_sdk_paths_required')
    if (type(model.get('context_window')) is not int or model['context_window'] <= cfg['max_output_tokens'] or
            model.get('api') not in ('anthropic-messages', 'openai-completions', 'openai-responses') or
            not isinstance(model.get('id'), str) or not model['id']):
        raise ValueError('invalid_model_config')
    secret = os.environ.get(model.get('key_env', ''), '')
    if not secret and not model.get('keyless', False):
        raise ValueError('model_key_unavailable')
    request = dict(payload, model={k: model[k] for k in (
        'id', 'api', 'base_url', 'context_window')}, api_key=secret or 'keyless', sdk_dir=sdk,
        harness=harness, plugins=extension['plugins'],
        max_tokens=cfg['max_output_tokens'], timeout_ms=int(cfg['model_timeout_seconds'] * 1000))
    child_env = dict(PATH='/usr/bin:/bin', LANG='C.UTF-8', UV_THREADPOOL_SIZE='2',
                     OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', PI_TELEMETRY='0')
    worker = os.path.join(os.path.dirname(__file__), 'sdk.mjs')
    # A fresh empty HOME prevents SDK/user extensions, keys and settings discovery.
    with tempfile.TemporaryDirectory(prefix='advisor-sdk-') as home:
        child_env.update(HOME=home, TMPDIR=home)
        separate_group = os.environ.get('ADVISOR_SERVICE_CYCLE') != '1'
        with subprocess.Popen([node, '--max-old-space-size=192', worker], cwd=home,
                env=child_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, start_new_session=separate_group) as child:
            try:
                output = bytearray()
                deadline = time.monotonic() + cfg['model_timeout_seconds']
                wire = memoryview(json.dumps(request).encode())
                os.set_blocking(child.stdin.fileno(), False)
                with selectors.DefaultSelector() as poll:
                    poll.register(child.stdout, selectors.EVENT_READ)
                    poll.register(child.stdin, selectors.EVENT_WRITE)
                    while poll.get_map():
                        left = deadline - time.monotonic()
                        ready = poll.select(max(0, left))
                        if left <= 0 or not ready:
                            raise TimeoutError('model_timeout')
                        for key, unused in ready:
                            if key.fileobj is child.stdin:
                                wire = wire[os.write(child.stdin.fileno(), wire[:4096]):]
                                if not wire:
                                    poll.unregister(child.stdin)
                                    child.stdin.close()
                            else:
                                data = os.read(child.stdout.fileno(), 4096)
                                if not data:
                                    poll.unregister(child.stdout)
                                output.extend(data)
                                if len(output) > 32768:
                                    raise ValueError('model_output_limit')
                child.wait(timeout=max(.001, deadline - time.monotonic()))
                if child.returncode:
                    raise ValueError('sdk_failed')
                result = json.loads(output.decode())
                if not isinstance(result, dict) or set(result) != {'assessment', 'usage', 'sdk_version'}:
                    raise ValueError('invalid_sdk_result')
                review = result['assessment']
                if (not isinstance(review, dict) or set(review) != {'summary', 'findings'} or
                        not isinstance(review['summary'], str) or len(review['summary']) > 2000 or
                        not isinstance(review['findings'], list) or len(review['findings']) > 50):
                    raise ValueError('invalid_model_assessment')
                allowed = set(f['id'] for f in payload['evidence']['findings'])
                for item in review['findings']:
                    if (not isinstance(item, dict) or set(item) != {'id', 'explanation', 'suggestion'} or
                            item['id'] not in allowed or any(not isinstance(item[k], str) or len(item[k]) > 2000
                            for k in ('explanation', 'suggestion'))):
                        raise ValueError('invalid_model_finding')
                # Never persist SDK diagnostics, credentials, request or arbitrary fields.
                if secret:
                    review['summary'] = review['summary'].replace(secret, '[REDACTED]')
                    for item in review['findings']:
                        for key in ('explanation', 'suggestion'):
                            item[key] = item[key].replace(secret, '[REDACTED]')
                return dict(assessment=review, sdk_version=str(result['sdk_version'])[:40])
            finally:
                if child.poll() is None:
                    if separate_group:
                        os.killpg(child.pid, signal.SIGKILL)
                    else:
                        child.kill()
                    child.wait()


def lock_path(cfg):
    # Same real Home => same registry context, independent of config/report paths.
    # Disposable test Homes never contend with a real user's scheduled worker.
    home_id = hashlib.sha256(os.path.realpath(cfg['home']).encode()).hexdigest()[:24]
    return '/tmp/advisor-%d/%s.lock' % (os.getuid(), home_id)


def run(cfg, collect=None, review=None, now=None):
    """One bounded review cycle. Host-local lock for this UID and real Home context."""
    fixed_now = now
    now = time.time() if now is None else now
    path = lock_path(cfg)
    lock_dir = os.path.dirname(path)
    private_dir(lock_dir)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        if os.fstat(lock.fileno()).st_uid != os.getuid():
            raise ValueError('foreign_lock')
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return dict(status='busy')
        private_dir(cfg['report_dir'])
        state_file = os.path.join(cfg['report_dir'], 'state.json')
        try:
            state = object_file(state_file)
            if state.get('host') != socket.gethostname():
                raise ValueError('wrong_checkpoint_host')
        except FileNotFoundError:
            state = {}
        if not cfg['enabled']:
            state.update(host=socket.gethostname(), status='disabled', last_completed=now)
            save(state_file, state)
            return dict(status='disabled')
        last = state.get('last_completed', 0)
        if 0 <= now - last < cfg['interval_seconds']:
            return dict(status='not_due')
        state.update(host=socket.gethostname(), last_started=now, status='collecting')
        save(state_file, state)
        snapshot = (collect or (lambda: collect_evidence(cfg)))()
        save(os.path.join(cfg['report_dir'], 'snapshot.json'), snapshot)
        previous = state.get('active', {}) if state.get('adapter', cfg.get('adapter', 'none')) == cfg.get('adapter', 'none') else {}
        if not isinstance(previous, dict):
            raise ValueError('invalid_checkpoint_findings')
        inspected = set(a['id'] for a in snapshot['agents']) | {'server', 'tcp', 'registry'}
        # A failed/partial registry read must not produce false recovery notices.
        active = {} if snapshot.get('complete') else {
            k: v for k, v in previous.items() if k.rsplit('/', 1)[0] not in inspected}
        active.update({f['id']: digest(f) for f in snapshot['findings']})
        changed = sorted(k for k, v in active.items() if previous.get(k) != v)
        recovered = sorted(set(previous) - set(active))
        report = dict(schema='advisor-report/1', adapter=cfg.get('adapter', 'none'),
                      host=socket.gethostname(), observed_at=now,
                      changed=changed, recovered=recovered, findings=snapshot['findings'], coverage=snapshot.get('coverage', {}),
                      model=dict(status='not_needed'))
        if not cfg.get('model'):
            report['model'] = dict(status='disabled')
        else:
            try:
                prompt = read(os.path.expanduser(cfg['prompt_file']), 16384)
                from advisor.extensions import load as load_extensions
                extension = load_extensions(cfg)
                prompt += '\n\n' + extension['instructions'] if extension['instructions'] else ''
                signature = digest(dict(active=active, prompt=prompt, model=cfg['model'],
                                        harness=extension['harness'], extensions=extension['fingerprint']))
                last_review = state.get('last_review', 0)
                due = signature != state.get('review_signature') or now - last_review >= cfg['model_interval_seconds']
                day = int(now // 86400)
                if day != state.get('budget_day'):
                    state.update(budget_day=day, calls=0)
                if active and due:
                    report['model'] = dict(status='backoff')
                    if state.get('calls', 0) >= cfg['max_calls_per_day']:
                        report['model'] = dict(status='budget_exhausted')
                    elif now >= state.get('retry_at', 0):
                        # All agents are checked, but only anomaly facts enter the
                        # model. No healthy terminal histories/context are read.
                        selected = sorted(snapshot['findings'], key=lambda f: (f['id'] not in changed, f['id']))[:50]
                        targets = set(f['target'] for f in selected)
                        evidence = {k: snapshot[k] for k in (
                            'host', 'observed_at', 'server', 'tcp', 'coverage') if k in snapshot}
                        evidence.update(findings=selected, agents=[a for a in snapshot['agents'] if a['id'] in targets],
                                        omitted_findings=max(0, len(snapshot['findings']) - len(selected)))
                        payload = dict(prompt=prompt, evidence=evidence)
                        if len(json.dumps(payload).encode()) > cfg['max_input_bytes']:
                            raise ValueError('model_input_limit')
                        # Charge/persist before the request: restart/unknown outcomes
                        # must not reset budgets or immediately retry the same work.
                        state.update(calls=state.get('calls', 0) + 1, retry_at=now + cfg['retry_seconds'],
                                     status='reviewing')
                        save(state_file, state)
                        assessed = (review or model_review)(cfg, payload)
                        report['model'] = dict(status='ok', **assessed)
                        state.update(review_signature=signature, last_review=now, retry_at=0)
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
                # Exception strings may contain API responses or credentials.
                report['model'] = dict(status='error', error_type=type(exc).__name__)
                state['retry_at'] = now + cfg['retry_seconds']
        report['prompt_hash'] = digest(prompt) if cfg.get('model') and 'prompt' in locals() else None
        save(os.path.join(cfg['report_dir'], 'report.json'), report)
        # Keep only one previous report, not an unbounded history/queue.
        old_report = os.path.join(cfg['report_dir'], 'changes.json')
        if changed or recovered:
            save(old_report, report)
        state.update(active=active, adapter=cfg.get('adapter', 'none'), last_completed=time.time() if fixed_now is None else now,
                     status='degraded' if report['model']['status'] in ('error', 'backoff', 'budget_exhausted') else 'ready')
        save(state_file, state)
        return dict(status=state['status'], findings=len(active), changed=len(changed),
                    recovered=len(recovered), model=report['model']['status'])


def inspect_advisor(cfg, view):
    """Read-only CLI views. Never collect facts, start services or call a model."""
    if view == 'report':
        filename = os.path.join(cfg['report_dir'], 'report.json')
        try:
            return dict(status='ok', report_file=filename, report=object_file(filename))
        except FileNotFoundError:
            return dict(status='no_report', report_file=filename)
    if view == 'settings':
        from advisor.extensions import options as extension_options
        harness, extensions = extension_options(cfg)
        # Report the selected model, not arbitrary user configuration fields,
        # credentials or URLs which may contain user-supplied secrets.
        model = cfg.get('model')
        public_model = ({k: model[k] for k in ('id', 'api', 'context_window', 'key_env') if k in model}
                        if isinstance(model, dict) else None)
        return dict(status='ok', settings={
            k: cfg[k] for k in DEFAULTS if k in cfg},
            model=public_model, service=cfg.get('service', {}),
            harness=harness, extensions=extensions,
            report_dir=cfg['report_dir'], prompt_file=os.path.abspath(os.path.expanduser(
                cfg['prompt_file'])) if cfg.get('prompt_file') else None)
    if view == 'prompt':
        filename = cfg.get('prompt_file')
        if not filename:
            return dict(status='not_configured', prompt_file=None)
        filename = os.path.abspath(os.path.expanduser(filename))
        return dict(status='ok', prompt_file=filename, prompt=read(filename, 16384))
    raise ValueError('unknown_advisor_view')


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if any(flag in argv for flag in ('--start', '--serve', '--ensure', '--wake', '--stop', '--status')):
        from advisor.service import main as service_main
        return service_main(argv)
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'Service controls: --start, --status, --wake, --stop. '
        'These controls manage the independent SDK loop, not a tmux agent.'))
    parser.add_argument('--config', required=True)
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--check', action='store_true', help='independent, model-free stale-worker check')
    action.add_argument('--service-cycle', action='store_true', help=argparse.SUPPRESS)
    for view in ('report', 'settings', 'prompt'):
        action.add_argument('--' + view, action='store_true', help='Read current ' + view + ' without running a review')
    args = parser.parse_args(argv)
    def interrupted(signum, frame):
        raise InterruptedError('advisor_terminated')
    previous_handler = signal.signal(signal.SIGTERM, interrupted)
    try:
        cfg = config(args.config)
        for view in ('report', 'settings', 'prompt'):
            if getattr(args, view):
                print(json.dumps(inspect_advisor(cfg, view), sort_keys=True))
                return 0
        if args.service_cycle:
            # The event loop owns due times and coalesces wake-ups. Preserve
            # model budgets/backoff while allowing an explicit immediate scan.
            cfg['interval_seconds'] = 0
        if args.check and not cfg['enabled']:
            result, code = dict(status='disabled'), 0
        elif args.check:
            state = object_file(os.path.join(cfg['report_dir'], 'state.json'))
            fresh = state.get('host') == socket.gethostname() and 0 <= time.time() - state.get('last_completed', 0) < (
                2 * cfg['interval_seconds'] + cfg['cycle_seconds'] + cfg['model_timeout_seconds'])
            result = dict(status='disabled' if not cfg['enabled'] else 'fresh' if fresh else 'stale')
            code = 0 if fresh or not cfg['enabled'] else 1
        else:
            result, code = run(cfg), 0
        print(json.dumps(result, sort_keys=True))
        return code
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps(dict(status='error', error_type=type(exc).__name__)))
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous_handler)


if __name__ == '__main__':
    sys.exit(main())
