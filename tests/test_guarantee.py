#!/usr/bin/env python3
"""What Stack Point promises, checked against the running cluster.

Each test builds a real stack, puts a write stream on it, captures, forks the
capture, and reads the fork. Nothing is mocked: the numbers come from the
fork's own Postgres, Redis and app.

    python3 tests/test_guarantee.py            # all of them
    python3 tests/test_guarantee.py fenced     # just one
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from stackpoint import build, snapshots          # noqa: E402
from stackpoint.cluster import Cluster           # noqa: E402
from stackpoint.stack import Stack               # noqa: E402

SPEC = os.path.join(ROOT, 'stack.toml')
LOAD = os.path.join(HERE, '..', 'tools', 'load.py')
results = []


def check(name, ok, detail):
    results.append({'test': name, 'ok': bool(ok), 'detail': detail})
    print(('PASS ' if ok else 'FAIL ') + name + ': ' + str(detail), flush=True)
    return ok


def with_load(seconds=12, pause=0.01):
    """Run the write stream against the stack, and make sure it is really writing."""
    cluster = Cluster()
    stack = Stack(cluster, SPEC)
    stack.http('POST', '/unfence')            # a stack left fenced would make the control a lie
    before = stack.stats()
    p = subprocess.Popen([sys.executable, LOAD, stack.app_url(), str(seconds), str(pause)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    time.sleep(3)
    after = stack.stats()
    if after['acked'] - before['acked'] < 5:
        raise RuntimeError('the write stream is not writing: %s -> %s' % (before, after))
    return cluster, stack, p


def stop_load(p):
    """Wait for the stream to finish its own run, so its numbers are real."""
    try:
        out, err = p.communicate(timeout=60)
    except Exception:
        p.kill()
        out = b''
    try:
        return json.loads(out.decode().strip().splitlines()[-1])
    except Exception:
        return {}


PSQL = ('PATH=$(ls -d /usr/lib/postgresql/*/bin):$PATH psql -h /var/run/postgresql '
        '-U postgres -d stackpoint -tAc "select count(*) from units"')


def fork_numbers(cluster, stack, fork):
    """What the fork itself says, read from its own members and not through the app.

    /health only answers from the app's memory; /stats would ask the fork's
    Postgres and Redis, which is the very thing being tested, so the database
    and the cache are read from inside their own machines.
    """
    acked = stack.http('GET', '/health', url=fork['url']).get('acked')
    prefix = 'spf-%s-' % fork['fork']
    pg = cluster.machine_list(prefix + 'pg')
    redis = cluster.machine_list(prefix + 'redis')
    out, _ = cluster.run(pg, ['sh', '-c', PSQL])
    pg_count = int(out.strip() or -1)
    out, _ = cluster.run(redis, ['redis-cli', 'get', 'units'])
    redis_count = int(out.strip() or 0)
    return {'acked': acked, 'pg_count': pg_count, 'redis_count': redis_count,
            'consistent': acked == pg_count == redis_count}


def fork_and_read(cluster, stack, rec, name):
    fork = snapshots.fork(cluster, stack, rec['snapshot'], name=name)
    deadline = time.time() + 60
    stats = None
    while time.time() < deadline:
        try:
            stats = stack.stats(url=fork['url'])
            if 'pg_count' in stats:
                break
        except Exception:
            pass
        time.sleep(1)
    return fork, (stats or {})


def test_fenced():
    """A fenced capture forks into a stack that agrees with itself."""
    cluster, stack, p = with_load(12)
    rec = snapshots.capture(cluster, stack, name='t-fenced', note='test: fenced')
    load = stop_load(p)
    fork, stats = fork_and_read(cluster, stack, rec, 't-fenced')
    detail = {
        'load': load, 'barrier': {k: rec[k] for k in ('acked', 'pg_count', 'redis_count',
                                                     'fence_ms', 'fence_held_ms', 'capture_ms',
                                                     'capture_calls_ms', 'capture_window_ms')},
        'fork': {k: stats.get(k) for k in ('acked', 'pg_count', 'redis_count', 'consistent')},
        'fork_up_ms': fork['up_ms'], 'url': fork['url'],
    }
    numbers = fork_numbers(cluster, stack, fork)
    stats.update(numbers)
    ok = (numbers['acked'] == numbers['pg_count'] == numbers['redis_count'] == rec['acked']
          and rec['acked'] > 0)
    check('fenced capture forks consistent, at the barrier', ok, detail)
    return cluster, stack, rec, fork


def test_naive_loses_rows():
    """The control: capture without the fence, source of truth first.

    Postgres is captured first and the app last, so every unit that finished
    between the two captures is acknowledged in the fork's app and missing from
    the fork's database. That is the row the naive capture loses.
    """
    cluster, stack, p = with_load(12)
    rec = snapshots.capture(cluster, stack, name='t-naive', fenced=False,
                            order=['pg', 'redis', 'app'], step=True,
                            note='test: naive, the documented way, wrong order')
    load = stop_load(p)
    fork, stats = fork_and_read(cluster, stack, rec, 't-naive')
    numbers = fork_numbers(cluster, stack, fork)
    stats.update(numbers)
    lost = (numbers['acked'] or 0) - (numbers['pg_count'] or 0)
    detail = {'load': load, 'capture_calls_ms': rec['capture_calls_ms'],
              'capture_window_ms': rec['capture_window_ms'],
              'fork': {k: stats.get(k) for k in ('acked', 'pg_count', 'redis_count', 'consistent')},
              'rows_lost': lost, 'url': fork['url'],
              'note': 'the naive fork also cannot answer /stats: it inherited sockets '
                      'to the original stack, which is the other half of the same bug'}
    ok = lost > 0 and numbers['consistent'] is False and (load.get('sent') or 0) > 0
    check('naive capture loses acknowledged rows', ok, detail)
    return cluster, stack, rec, fork


def test_fork_is_isolated():
    """Writing to the fork must not touch the stack it came from."""
    cluster = Cluster()
    stack = Stack(cluster, SPEC)
    rec = snapshots.capture(cluster, stack, name='t-iso', note='test: isolation')
    fork, stats = fork_and_read(cluster, stack, rec, 't-iso')
    before_src = stack.stats()
    before_fork = stack.stats(url=fork['url'])
    for _ in range(10):
        stack.http('POST', '/work', url=fork['url'])
    time.sleep(1)
    after_fork = stack.stats(url=fork['url'])
    after_src = stack.stats()
    grew = (after_fork['acked'] - before_fork['acked'],
            after_fork['pg_count'] - before_fork['pg_count'])
    src_moved = (after_src['acked'] - before_src['acked'],
                 after_src['pg_count'] - before_src['pg_count'])
    ok = grew == (10, 10) and src_moved == (0, 0) and after_fork['consistent']
    check('the fork is isolated and writable', ok, {'fork_grew': grew, 'source_grew': src_moved,
                                                    'fork_url': fork['url']})
    return cluster, stack, rec, fork


def test_memory_carried():
    """The fork resumes the app's memory: its own count, not a restart at zero."""
    cluster = Cluster()
    stack = Stack(cluster, SPEC)
    rec = snapshots.capture(cluster, stack, name='t-mem', note='test: memory')
    fork, stats = fork_and_read(cluster, stack, rec, 't-mem')
    ok = stats.get('acked') == rec['acked'] and rec['acked'] > 0
    check('the fork carries the app memory at the barrier', ok,
          {'barrier_acked': rec['acked'], 'fork_acked': stats.get('acked'),
           'fork_pg': stats.get('pg_count'), 'fork_redis': stats.get('redis_count')})
    return cluster, stack, rec, fork


TESTS = {'fenced': test_fenced, 'naive': test_naive_loses_rows,
         'isolation': test_fork_is_isolated, 'memory': test_memory_carried}


def main():
    wanted = sys.argv[1:] or list(TESTS)
    cluster = Cluster()
    stack = Stack(cluster, SPEC)
    print('bringing the stack up', flush=True)
    build.up(cluster, stack)
    keep = os.environ.get('SP_KEEP')
    made = []
    for name in wanted:
        print('\n--- %s' % name, flush=True)
        cluster, stack, rec, fork = TESTS[name]()
        made.append(fork['fork'])
        if not keep:
            snapshots.delete_fork(cluster, fork['fork'])
    out = os.path.join(ROOT, 'results')
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, 'tests.json'), 'w') as f:
        json.dump({'when': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                   'cluster': 'virtax-hackathon, 1 node, n2-standard-4, asia-south1-a',
                   'results': results}, f, indent=1)
    print('\n' + json.dumps(results, indent=1), flush=True)
    failed = [r for r in results if not r['ok']]
    print('\n%d passed, %d failed' % (len(results) - len(failed), len(failed)), flush=True)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
