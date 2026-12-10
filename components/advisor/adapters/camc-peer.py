#!/usr/bin/env python3
"""Optional CAMC lifecycle adapter only; Python 3.6 stdlib, no SDK model code."""
import json
import os
import sys


def main():
    value=json.loads(sys.stdin.read(65537))
    sdk=value['sdk_root']
    if not isinstance(sdk,str) or not os.path.isabs(sdk):
        raise ValueError('absolute_sdk_required')
    sys.path.insert(0,sdk)
    from camc_pkg import cron
    op=value['op']
    if op=='inspect':
        peer=cron._read_scheduler_state()
        result=dict(enabled=cron.CronConfig().load().get('enabled',True),
                    alive=cron._scheduler_pid_matches(peer),
                    **{k:peer[k] for k in ('pid','heartbeat','advisor_watchdog','generation') if k in peer})
    elif op=='enroll':
        result=dict(runtime=cron._ensure_runtime_dir())
    elif op=='repair':
        result=cron.ensure_cron_scheduler(wait=False,restart=bool(value.get('restart')))
    else:
        raise ValueError('invalid_operation')
    print(json.dumps(result))


if __name__=='__main__':
    try:
        main()
    except Exception:
        print(json.dumps(dict(status='error',error_type='camc_peer_unavailable')))
        sys.exit(1)
