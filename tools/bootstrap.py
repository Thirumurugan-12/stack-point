#!/usr/bin/env python3
"""Build the demo stack on the virtax cluster.

One template machine gets Postgres, Redis and the app installed; it is captured
into a point, and the three members of the stack are made from that point, each
with its own copy of the boot disk. Then the app is given a public port and a
few units of work are run to show the stack is live and consistent.
"""
import os, sys, time, json, datetime
import virtax

API = os.environ.get('VIRTAX_API', '10.160.0.4')
KEY = (os.environ.get('VIRTAX_API_KEY')
       or open(os.path.expanduser('~/virtax-cluster/.virtax-state/api-key')).read()).strip()
NET_NAME = 'stacknet'
NET_RANGE = '10.80.0.0/16'
TEMPLATE = 'sp-template'
HERE = os.path.dirname(os.path.abspath(__file__))
WORKLOAD = os.path.join(os.path.dirname(HERE), 'workload')


def unwrap(x):
    return x.machine if isinstance(x, (virtax.Arrived, virtax.Overtaken, virtax.CalledOff)) else x


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


class Cluster:
    def __init__(self):
        self.c = virtax.Client(API, proof=KEY)

    def run(self, m, cmd, timeout=120, env=None):
        out = b''
        with self.c.inside.exec(m, cmd, timeout=datetime.timedelta(seconds=timeout), env=env) as k:
            k.end()
            code = None
            for w in k:
                if isinstance(w, virtax.Output):
                    out += w.bytes
                elif isinstance(w, virtax.Exited):
                    code = w.code
            return out.decode(errors='replace'), code

    def put(self, m, path, data, mode=0o755):
        self.c.fs.write(m, path, data, mode=mode)


def cleanup(c):
    for m in c.machine.list():
        if m.name and (m.name.startswith('probe-') or m.name.startswith('skew-') or
                       m.name.startswith('dbg-') or m.name.startswith('hb-')):
            log('removing', m.name, m.phase)
            try:
                if 'running' in str(m.phase) or 'paused' in str(m.phase):
                    c.machine.stop(m, force=True, wait=True)
                c.machine.remove(m, disks='all')
            except Exception as e:
                log('  could not remove', m.name, repr(e)[:120])
    for n in c.network.list():
        if n.name == 'probe-net':
            try:
                c.network.remove(n)
                log('removed probe-net')
            except Exception as e:
                log('probe-net kept:', repr(e)[:100])


def main():
    cc = Cluster()
    c = cc.c
    cleanup(c)

    net = None
    for n in c.network.list():
        if n.name == NET_NAME:
            net = n
    if net is None:
        net = c.network.create(name=NET_NAME, range=NET_RANGE)
        log('network', net.id, net.name, net.range)
    else:
        log('network exists', net.id, net.range)

    # ---- template machine
    tmpl_point = None
    for p in c.point.list(name=TEMPLATE):
        if not os.environ.get('SP_REBUILD_TEMPLATE'):
            tmpl_point = p
        else:
            c.point.remove(p)
    existing = c.machine.list(name='sp-build')
    if os.environ.get('SP_REBUILD_TEMPLATE'):
        for m in existing:
            if 'running' in str(m.phase) or 'paused' in str(m.phase):
                c.machine.stop(m, force=True, wait=True)
            c.machine.remove(m, disks='all')
        existing = []

    if tmpl_point is None and existing:
        m = existing[0]
        if 'running' not in str(m.phase):
            c.machine.start(m, wait=True)
            m = c.machine.get(m)
        out, code = cc.run(m, ['sh', '-c', 'ls /opt/stackpoint/.setup-done'])
        if code == 0:
            log('reusing the template machine', m.id)
            tmpl_point = c.machine.capture(m, name=TEMPLATE)
            c.point.ready(tmpl_point)
            log('template point', tmpl_point.id, 'ready', tmpl_point.ready)
            c.machine.stop(m, force=True, wait=True)
            c.machine.remove(m, disks='all')
            existing = []
    if tmpl_point is None:
        log('making the template machine')
        have = [d for d in c.disk.list(name='sp-boot') if d.ready]
        disk = virtax.FromOci(disk=have[0].id) if have else c.image.oci('python:3.12-slim', name='sp-boot')
        m = unwrap(c.machine.create(disk, name='sp-build', cpus=2, memory=2 * virtax.GiB,
                                    args=['sleep', 'infinity'],
                                    devices=[virtax.NetDevice(name='eth0', network=net.id)],
                                    wait=True))
        log('template machine', m.id, m.phase)
        cc.run(m, ['mkdir', '-p', '/opt/stackpoint'])
        for f in ('setup.sh', 'boot.sh', 'start_pg.sh', 'start_redis.sh', 'start_app.sh', 'as_postgres.sh'):
            cc.put(m, '/opt/stackpoint/' + f, open(os.path.join(WORKLOAD, f), 'rb').read())
        cc.put(m, '/opt/stackpoint/app.py', open(os.path.join(WORKLOAD, 'app.py'), 'rb').read(), mode=0o644)
        log('running setup inside the template (apt + pip, a minute or two)')
        out, code = cc.run(m, ['/opt/stackpoint/setup.sh'], timeout=900)
        log('setup exit', code)
        log(out[-2000:])
        if code != 0:
            log('SETUP FAILED')
            return 1
        out, code = cc.run(m, ['sh', '-c', 'ls /opt/stackpoint; python3 -c "import psycopg, redis; print(\'libs ok\')"'])
        log(out)
        tmpl_point = c.machine.capture(m, name=TEMPLATE)
        c.point.ready(tmpl_point)
        log('template point', tmpl_point.id, 'ready', tmpl_point.ready)
        c.machine.stop(m, force=True, wait=True)
        c.machine.remove(m, disks='all')
    else:
        log('template point exists', tmpl_point.id)

    # ---- the three members
    boot = [d.disk for d in tmpl_point.disks if d.name == 'boot'][0]
    members = {}
    for role, names in (('pg', ('pg',)), ('redis', ('redis',)), ('app', ('app',))):
        name = 'sp-' + role
        found = c.machine.list(name=name)
        if found:
            for old in found:
                if 'running' in str(old.phase) or 'paused' in str(old.phase):
                    c.machine.stop(old, force=True, wait=True)
                c.machine.remove(old, disks='all')
        copy = c.disk.copy(boot, name='sp-%s-boot' % role, wait=True)
        m = unwrap(c.machine.create(virtax.FromOci(disk=copy.id), name=name, cpus=1, memory=2 * virtax.GiB,
                                    args=['/opt/stackpoint/boot.sh'],
                                    devices=[virtax.NetDevice(name='eth0', network=net.id, names=names)],
                                    wait=True))
        members[role] = m
        log('member', role, m.id, m.phase, 'waiting:', getattr(m, 'waiting', None))

    time.sleep(3)
    for role, m in members.items():
        out, code = cc.run(m, ['sh', '-c', 'hostname; cat /proc/1/cmdline | tr "\\0" " "; echo; (ss -ltnp 2>/dev/null || netstat -ltnp 2>/dev/null) | head -5'], timeout=30)
        log('---', role, out)

    # ---- does the stack network resolve its members by the names we gave them?
    out, code = cc.run(members['app'], ['sh', '-c', 'getent hosts pg; getent hosts redis; echo rc=$?'], timeout=30)
    log('dns from app:', out)

    print(json.dumps({'network': net.id, 'template_point': tmpl_point.id,
                      'members': {r: m.id for r, m in members.items()}}, indent=1), flush=True)


if __name__ == '__main__':
    sys.exit(main() or 0)
