#!/usr/bin/env python3
"""Pause and capture, against fence and capture, on the same stack and workload.

Three ways to answer "take a point of a whole running stack":

  pause   pause every member where it stands, capture the paused machines, resume
  fence   stop the app admitting work, drain, check, capture, release (Stack Point)
  naive   capture each machine in turn with nothing stopped, waiting for each point

Each one is captured, then forked, then the fork is asked what it holds: the
counter its app had acknowledged, the rows its Postgres has, the count in its
Redis. A fork that disagrees with itself is a torn copy of a moment that never
existed.

Run it from the repo on the cluster host, with the stack up:

    python3 tools/pause_vs_fence.py            # both, then cleans up after itself
    python3 tools/pause_vs_fence.py --keep     # leave the snapshots and forks
"""
import json
import subprocess
import sys
import time

REPO = __file__.rsplit('/tools/', 1)[0]
KEEP = '--keep' in sys.argv


def sp(*args):
    # capture, fork, check and status print JSON already; only `check` also
    # takes the flag, and status rejects it
    out = subprocess.run([sys.executable, './sp'] + list(args),
                         cwd=REPO, capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit('sp %s failed:\n%s\n%s' % (' '.join(args), out.stdout[-800:], out.stderr[-800:]))
    return json.loads(out.stdout)


def one(mode):
    """Capture in one mode, fork it, check the fork, and report what it holds."""
    tag = 'pvsf-%s-%s' % (mode, time.strftime('%H%M%S', time.gmtime()))
    args = ['capture', '--name', tag]
    if mode == 'pause':
        args.append('--pause')
    elif mode == 'naive':
        args += ['--no-fence', '--step', '--order', 'pg,redis,app']
    cap = sp(*args)
    fork_name = tag + '-fork'
    sp('fork', cap['snapshot'], '--name', fork_name)
    check = sp('check', fork_name, '--json')
    row = {
        'mode': mode,
        'snapshot': cap['snapshot'],
        'capture_ms': cap.get('capture_ms'),
        'capture_window_ms': cap.get('capture_window_ms'),
        'pause_spread_ms': cap.get('pause_spread_ms'),
        'drained_ms': cap.get('drained_ms'),
        'fence_held_ms': cap.get('fence_held_ms'),
        'acked_at_capture': cap.get('acked'),
        'pg_at_capture': cap.get('pg_count'),
        'redis_at_capture': cap.get('redis_count'),
        'fork_acked': check.get('acked'),
        'fork_pg': check.get('pg_count'),
        'fork_redis': check.get('redis_count'),
        'fork_consistent': check.get('consistent'),
        'fork_url': check.get('url'),
    }
    a, p, r = row['fork_acked'], row['fork_pg'], row['fork_redis']
    if None not in (a, p, r):
        row['fork_missing_vs_app'] = a - p
        row['fork_extra_vs_app'] = p - a
    return row, tag, fork_name


def main():
    status = sp('status')
    print('stack at %s, members %s' % (status.get('url'), sorted(status.get('members', {}))), flush=True)
    rows = []
    made = []
    for mode in ('pause', 'fence'):
        print('\n== %s' % mode, flush=True)
        row, snap, fork = one(mode)
        rows.append(row)
        made.append((snap, fork))
        print(json.dumps(row, indent=1), flush=True)

    print('\n== what each one yields', flush=True)
    print('%-6s %8s %8s %8s %8s %9s %s' % ('MODE', 'ACKED', 'PG', 'REDIS', 'SPREAD', 'CAPTURE', 'COPY'))
    for r in rows:
        spread = r['pause_spread_ms'] if r['pause_spread_ms'] is not None else r['capture_window_ms']
        verdict = 'agrees' if r['fork_consistent'] else 'TORN: %s rows the app acknowledged are missing' % r['fork_missing_vs_app']
        print('%-6s %8s %8s %8s %8s %8sms %s' % (
            r['mode'], r['fork_acked'], r['fork_pg'], r['fork_redis'], spread,
            r['capture_ms'], verdict))

    if not KEEP:
        for snap, fork in made:
            try:
                sp('rm', fork)
                sp('rm', snap, '--snapshot')
            except SystemExit as e:
                print('cleanup: %s' % e)
        print('\ncleaned up the forks and snapshots it made')
    print('\nJSON: ' + json.dumps(rows))


if __name__ == '__main__':
    main()
