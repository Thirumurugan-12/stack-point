"""sp: capture a whole running stack, and fork it."""
import argparse
import json
import os
import sys
import time

from . import build, snapshots
from .cluster import Cluster
from .stack import Fence, Stack

SPEC = os.environ.get('SP_SPEC', os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), 'stack.toml'))


def _json(o):
    print(json.dumps(o, indent=1, sort_keys=True))


def _progress(text):
    """A step, for whoever is watching: the dashboard reads these as they happen."""
    sys.stderr.write('STEP %s\n' % text)
    sys.stderr.flush()


def cmd_up(args):
    cluster = Cluster()
    stack = Stack(cluster, SPEC)
    out = build.up(cluster, stack, rebuild=args.rebuild)
    _json(out)


def cmd_status(args):
    cluster = Cluster()
    stack = Stack(cluster, SPEC)
    out = {'members': {}, 'url': None}
    try:
        out['url'] = stack.app_url()
        out['stats'] = stack.stats()
    except Exception as e:
        out['error'] = repr(e)[:300]
    for m in stack.members:
        try:
            mm = stack.machine(m.role)
            out['members'][m.role] = {'machine': mm.id, 'phase': str(mm.phase),
                                      'address': cluster.address_of(mm)}
        except Exception as e:
            out['members'][m.role] = {'error': repr(e)[:120]}
    _json(out)


def cmd_capture(args):
    cluster = Cluster()
    stack = Stack(cluster, SPEC)
    order = args.order.split(',') if args.order else None
    rec = snapshots.capture(cluster, stack, name=args.name, fenced=not args.no_fence,
                            order=order, note=args.note or '', step=args.step,
                            progress=_progress if args.progress else None,
                            pause=args.pause)
    _json(rec)


def cmd_list(args):
    cluster = Cluster()
    rows = []
    for rec in snapshots.snapshots(cluster):
        rows.append({k: rec.get(k) for k in ('snapshot', 'mode', 'order', 'acked', 'pg_count',
                                             'redis_count', 'fence_ms', 'fence_held_ms',
                                             'capture_ms', 'capture_calls_ms', 'consistent_at_fence')})
    if args.json:
        _json(rows)
        return
    if not rows:
        print('no snapshots yet; `sp capture` makes one')
        return
    print('%-28s %-6s %-14s %6s %6s %6s %9s %9s' % ('SNAPSHOT', 'MODE', 'ORDER', 'ACKED', 'PG', 'REDIS',
                                                    'CAPTURE', 'SKEW'))
    for r in rows:
        print('%-28s %-6s %-14s %6s %6s %6s %7sms %7sms' % (
            r['snapshot'], r['mode'], r['order'], r['acked'], r['pg_count'], r['redis_count'],
            r['capture_ms'], r['capture_calls_ms']))


def cmd_fork(args):
    cluster = Cluster()
    stack = Stack(cluster, SPEC)
    out = snapshots.fork(cluster, stack, args.snapshot, name=args.name,
                         progress=_progress if args.progress else None)
    if not args.no_wait:
        deadline = time.time() + args.timeout
        last = None
        while time.time() < deadline:
            try:
                last = stack.stats(url=out['url'])
                if last.get('pg_count') is not None:
                    break
            except Exception as e:
                last = {'error': repr(e)[:200]}
            time.sleep(1)
        out['stats'] = last
        out['ready_ms'] = round((time.time() - (time.time() - args.timeout)) * 1000, 1)
    _json(out)


def cmd_check(args):
    """Read a fork's three counters from its own members, not through its app."""
    cluster = Cluster()
    stack = Stack(cluster, SPEC)
    name = args.target
    ports = [p for p in cluster.c.port.list() if p.name == 'stackpoint-app-%s' % name]
    if not ports:
        raise SystemExit('no fork called %s' % name)
    url = stack.url_for(ports[0])
    acked = stack.http('GET', '/health', url=url).get('acked')
    prefix = 'spf-%s-' % name
    pg = cluster.machine_list(prefix + 'pg')
    redis = cluster.machine_list(prefix + 'redis')
    out, _ = cluster.run(pg, ['sh', '-c', 'PATH=$(ls -d /usr/lib/postgresql/*/bin):$PATH psql '
                                      '-h /var/run/postgresql -U postgres -d stackpoint -tAc '
                                      '"select count(*) from units"'])
    pg_count = int(out.strip() or -1)
    out, _ = cluster.run(redis, ['redis-cli', 'get', 'units'])
    redis_count = int(out.strip() or 0)
    ok = acked == pg_count == redis_count
    if args.json:
        _json({'fork': name, 'url': url, 'acked': acked, 'pg_count': pg_count,
               'redis_count': redis_count, 'consistent': ok})
        return 0 if ok else 1
    print('fork %s at %s' % (name, url))
    print('  app says acknowledged : %s' % acked)
    print('  Postgres rows         : %s' % pg_count)
    print('  Redis counter         : %s' % redis_count)
    print('  consistent            : %s' % ('yes' if ok else 'NO, %d rows the app '
                                            'acknowledged are missing from its database'
                                            % (acked - pg_count)))
    return 0 if ok else 1


def cmd_rm(args):
    cluster = Cluster()
    if args.snapshot:
        _json({'removed_snapshot': snapshots.delete_snapshot(cluster, args.target)})
    else:
        _json({'removed_machines': snapshots.delete_fork(cluster, args.target)})


def cmd_forks(args):
    cluster = Cluster()
    names = sorted({m.labels.get('stackpoint.fork') for m in cluster.c.machine.list()
                    if m.labels.get('stackpoint.fork')})
    out = []
    for n in names:
        ms = cluster.machines(**{'stackpoint.fork': n})
        ports = [p for p in cluster.c.port.list() if p.name == 'stackpoint-app-%s' % n]
        out.append({'fork': n, 'machines': {m.labels.get('stackpoint.role'): m.id for m in ms},
                    'url': 'http://%s:%d' % (ports[0].address, ports[0].port) if ports else None})
    if args.json:
        _json(out)
    else:
        for o in out:
            print('%-20s %s' % (o['fork'], o['url']))


def cmd_serve(args):
    from .web import serve
    serve(port=args.port, host=args.host, token=args.token)


def cmd_fence(args):
    """Hold the stack still and say what it looks like; for debugging a fence."""
    cluster = Cluster()
    stack = Stack(cluster, SPEC)
    with Fence(stack) as f:
        print('fenced at %s, acked=%s pg=%s redis=%s open_tx=%s drained=%sms' % (
            time.strftime('%H:%M:%S'), f.facts['acked'], f.facts['pg_count'],
            f.facts['redis_count'], f.facts['open_tx'], f.facts['drained_ms']))
        if args.hold:
            print('holding %ss' % args.hold)
            time.sleep(args.hold)
    print('held for %sms' % f.held_ms)


def main(argv=None):
    p = argparse.ArgumentParser(prog='sp', description='A consistent point of a whole stack.')
    sub = p.add_subparsers(dest='cmd', required=True)

    s = sub.add_parser('up', help='build the stack on the cluster')
    s.add_argument('--rebuild', action='store_true', help='rebuild the template and the members')
    s.set_defaults(fn=cmd_up)

    s = sub.add_parser('status', help='what the stack is doing now')
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser('capture', help='capture the stack into one point set')
    s.add_argument('--name')
    s.add_argument('--note', default='')
    s.add_argument('--no-fence', action='store_true', help='capture without stopping the stack first')
    s.add_argument('--pause', action='store_true',
                   help='pause every member in turn, capture it paused, then resume: the '
                        'other answer to the same problem, measured for comparison')
    s.add_argument('--order', help='comma-separated roles, overrides stack.toml')
    s.add_argument('--progress', action='store_true', help='write the steps to stderr as they happen')
    s.add_argument('--step', action='store_true',
                   help='wait for each point before capturing the next, as the virtax '
                        'fork recipe does; with --no-fence this is the control')
    s.set_defaults(fn=cmd_capture)

    s = sub.add_parser('list', help='snapshots')
    s.add_argument('--json', action='store_true')
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser('fork', help='start a copy of a snapshot')
    s.add_argument('snapshot')
    s.add_argument('--progress', action='store_true')
    s.add_argument('--name')
    s.add_argument('--no-wait', action='store_true')
    s.add_argument('--timeout', type=int, default=90)
    s.set_defaults(fn=cmd_fork)

    s = sub.add_parser('check', help="read a fork's counters from its own members")
    s.add_argument('target')
    s.add_argument('--json', action='store_true')
    s.set_defaults(fn=cmd_check)

    s = sub.add_parser('forks', help='forks that exist')
    s.add_argument('--json', action='store_true')
    s.set_defaults(fn=cmd_forks)

    s = sub.add_parser('rm', help='remove a fork or a snapshot')
    s.add_argument('target')
    s.add_argument('--snapshot', action='store_true')
    s.set_defaults(fn=cmd_rm)

    s = sub.add_parser('serve', help='serve the dashboard')
    s.add_argument('--port', type=int, default=30100)
    s.add_argument('--host', default='0.0.0.0')
    s.add_argument('--token', default=None, help='dashboard token (default: .sp-dash-token, generated once)')
    s.set_defaults(fn=cmd_serve)

    s = sub.add_parser('fence', help='hold the stack still for a moment')
    s.add_argument('--hold', type=int, default=0)
    s.set_defaults(fn=cmd_fence)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == '__main__':
    main()
