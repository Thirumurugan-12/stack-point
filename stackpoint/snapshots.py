"""Capture a whole stack into one point set, and fork that set into a copy."""
import json
import time
import uuid

import virtax

from .stack import Fence

LABEL = 'stackpoint.snapshot'
ROLE = 'stackpoint.role'
FORK = 'stackpoint.fork'


def _label_values(record):
    out = {}
    for k, v in record.items():
        if v is None:
            continue
        out['stackpoint.' + k] = str(v)
    return out


def capture(cluster, stack, name=None, fenced=True, order=None, note='', step=False, progress=None,
            pause=False):
    """Capture every member of the stack into one point set.

    fenced=True is Stack Point. fenced=False is the naive capture, kept so the
    tests can show what it does: it is the thing this project exists to fix.

    pause=True is the third answer, the one the other projects in this field
    use: pause every machine where it stands, capture the paused machines, then
    resume. It is measured here so the README can say what it costs, not to
    claim it is wrong: a pause freezes the workload exactly as it is, which is
    the point and the problem.
    """
    order = order or stack.order()
    snap = name or 'snap-%s' % time.strftime('%H%M%S', time.gmtime())
    snap_id = '%s-%s' % (snap, uuid.uuid4().hex[:6])

    def say(text):
        if progress:
            progress(text)

    facts = {}
    # --pause is its own answer: there is no fence to open or close
    fence = Fence(stack) if (fenced and not pause) else None
    points, starts, ends = {}, {}, {}
    paused_at = {}
    t_all = time.time()
    try:
        if pause:
            say('no fence: pause each member in turn and capture it where it stands')
            for role in order:
                t0 = time.time()
                cluster.c.machine.pause(stack.machine(role), wait=True)
                paused_at[role] = t0
                say('paused %s at +%d ms' % (role, (t0 - t_all) * 1000))
            facts = {'acked': None, 'pg_count': None, 'redis_count': None, 'open_tx': None}
            say('paused %d machines over %d ms; the counters can only be read from a copy now'
                % (len(paused_at), (max(paused_at.values()) - min(paused_at.values())) * 1000))
        if fence is not None:
            say('fence: the app stops admitting work')
            facts = fence.open()
            say('drained in %s ms, %s units in flight' % (facts.get('drained_ms'), 0))
            say('Postgres checked from outside: %s open transactions' % facts.get('open_tx'))
            say('counters agree: %s acknowledged, %s rows, %s counted'
                % (facts.get('acked'), facts.get('pg_count'), facts.get('redis_count')))
            if not facts['consistent']:
                raise RuntimeError('the stack was not quiescent when the fence closed: %s' % facts)
        elif not pause:
            say('no fence: the stack keeps writing while it is captured')
            facts = {'acked': stack.stats().get('acked'), 'pg_count': stack.pg_count(),
                     'redis_count': stack.redis_get('units'),
                     'open_tx': stack.pg_open_transactions()}
            say('counters as they are read: %s acknowledged, %s rows, %s counted'
                % (facts.get('acked'), facts.get('pg_count'), facts.get('redis_count')))

        for role in order:
            t0 = time.time()
            p = cluster.c.machine.capture(stack.machine(role), name='%s-%s' % (snap_id, role))
            starts[role] = t0
            points[role] = p
            say('captured %s at +%d ms' % (role, (t0 - t_all) * 1000))
            if step:
                cluster.c.point.ready(p)
                ends[role] = time.time()
                say('%s point ready at +%d ms' % (role, (ends[role] - t_all) * 1000))
        if not step:
            for role, p in points.items():
                cluster.c.point.ready(p)
                ends[role] = time.time()
                say('%s point ready at +%d ms' % (role, (ends[role] - t_all) * 1000))
    finally:
        for role in list(paused_at):
            try:
                cluster.c.machine.resume(stack.machine(role), wait=True)
            except Exception as e:
                say('could not resume %s: %r' % (role, e))
        # the stack must never be left fenced, whatever happened above
        if fence is not None:
            fence.close()
            say('released after %s ms; the stack takes work again' % fence.held_ms)
    capture_ms = round((time.time() - t_all) * 1000, 1)

    skew_ms = round((max(starts.values()) - min(starts.values())) * 1000, 1)
    window_ms = round((max(ends.values()) - min(starts.values())) * 1000, 1)
    pause_spread_ms = (round((max(paused_at.values()) - min(paused_at.values())) * 1000, 1)
                       if paused_at else None)
    record = {
        'snapshot': snap_id, 'stack': stack.name,
        'mode': 'pause' if pause else ('fenced' if fenced else 'naive'),
        'pause_spread_ms': pause_spread_ms,
        'order': ','.join(order), 'consistent_at_fence': facts.get('consistent', None),
        'acked': facts.get('acked'), 'pg_count': facts.get('pg_count'),
        'redis_count': facts.get('redis_count'), 'open_tx': facts.get('open_tx'),
        'drained_ms': facts.get('drained_ms'), 'fence_ms': facts.get('fence_ms'),
        'fence_held_ms': fence.held_ms if fence else None,
        'capture_ms': capture_ms, 'capture_calls_ms': skew_ms, 'capture_window_ms': window_ms, 'note': note,
    }
    labels = _label_values(record)
    for role, p in points.items():
        cluster.c.point.update(p, labels=dict(labels, **{ROLE: role}))
    record['points'] = {r: p.id for r, p in points.items()}
    return record


def snapshots(cluster):
    """Every snapshot the cluster knows about, newest first, grouped by id."""
    out = {}
    for p in cluster.c.point.list():
        sid = p.labels.get(LABEL)
        if not sid:
            continue
        rec = out.setdefault(sid, {'snapshot': sid, 'points': {}, 'labels': p.labels})
        rec['points'][p.labels.get(ROLE, '?')] = p.id
        rec.update({k[len('stackpoint.'):]: v for k, v in p.labels.items()
                    if k.startswith('stackpoint.')})
    return sorted(out.values(), key=lambda r: r['snapshot'], reverse=True)


def find(cluster, snapshot):
    for rec in snapshots(cluster):
        if rec['snapshot'] == snapshot or rec['snapshot'].startswith(snapshot):
            return rec
    raise LookupError('no snapshot matching %s' % snapshot)


def fork(cluster, stack, snapshot, name=None, progress=None):
    """Start a copy of every member of the snapshot, on a network of its own."""
    def say(text):
        if progress:
            progress(text)

    rec = find(cluster, snapshot)
    name = name or 'fork-%s' % time.strftime('%H%M%S', time.gmtime())
    prefix = 'spf-%s' % name

    # a fork's machines are named after it, so a second fork of the same name
    # would quietly leave two stacks behind and every later read would pick
    # whichever the API listed first
    for m in cluster.c.machine.list():
        if (m.name or '').startswith(prefix + '-'):
            raise RuntimeError('a fork named %r already exists (%s); remove it or pick '
                               'another name' % (name, m.name))
    for n in cluster.c.network.list():
        if n.name == prefix:
            cluster.c.network.remove(n)

    net = cluster.c.network.create(name=prefix)
    say('network %s, so the fork cannot reach the original' % prefix)
    machines = {}
    t0 = time.time()
    for m in stack.members:
        point_id = rec['points'].get(m.role)
        if not point_id:
            raise LookupError('the snapshot has no point for %s' % m.role)
        point = cluster.c.point.get(point_id)
        boot = [d.disk for d in point.disks if d.name == 'boot'][0]
        copy = cluster.c.disk.copy(boot, name='%s-%s-boot' % (prefix, m.role), wait=True)
        mm = cluster.unwrap(cluster.c.machine.create(
            virtax.FromPoint(point=point_id, disk=copy.id),
            name='%s-%s' % (prefix, m.role),
            devices=[virtax.NetDevice(name='eth0', network=net.id, names=tuple(m.names))],
            labels={FORK: name, ROLE: m.role, LABEL: rec['snapshot']},
            wait=True))
        machines[m.role] = mm
        say('%s up at +%d ms' % (m.role, (time.time() - t0) * 1000))
    up_ms = round((time.time() - t0) * 1000, 1)

    app = machines['app']
    port = cluster.allocate_port(app, 'eth0', stack.app_port, 'stackpoint-app-%s' % name)
    url = stack.url_for(port)

    # The captured memory was fenced: the app had stopped admitting work, which
    # is the whole point of the fence. A fork would otherwise inherit that and
    # refuse every request for the rest of its life, so Stack Point releases the
    # fence on the copy as soon as it answers.
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if stack.http('GET', '/health', url=url).get('ok'):
                stack.http('POST', '/unfence', url=url)
                say('the copy answers, and its fence is released')
                break
        except Exception:
            pass
        time.sleep(0.5)

    return {'fork': name, 'snapshot': rec['snapshot'], 'network': net.id,
            'machines': {r: m.id for r, m in machines.items()},
            'url': url, 'up_ms': up_ms,
            'barrier': {k: rec.get(k) for k in ('acked', 'pg_count', 'redis_count', 'mode')}}


def delete_fork(cluster, name):
    gone = []
    for m in cluster.machines(**{FORK: name}):
        if 'running' in str(m.phase) or 'paused' in str(m.phase):
            cluster.c.machine.stop(m, force=True, wait=True)
        cluster.c.machine.remove(m, disks='all')
        gone.append(m.name)
    for p in cluster.c.port.list():
        if p.name == 'stackpoint-app-%s' % name:
            cluster.c.port.release(p)
    for n in cluster.c.network.list():
        if n.name == 'spf-%s' % name:
            cluster.c.network.remove(n)
    return gone


def delete_snapshot(cluster, snapshot):
    rec = find(cluster, snapshot)
    for role, pid in rec['points'].items():
        cluster.c.point.remove(pid)
    return rec['snapshot']
