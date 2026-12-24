"""Build the stack itself: one template machine, then the members from it."""
import os
import secrets
import time

import virtax

WORKLOAD = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'workload')
FILES = ('setup.sh', 'boot.sh', 'start_pg.sh', 'start_redis.sh', 'start_app.sh', 'as_postgres.sh')
TEMPLATE_MACHINE = 'sp-build'
BOOT_DISK = 'sp-boot'
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_FILE = os.path.join(ROOT, '.sp-token')


def stack_token():
    """The token every member of the stack, and every fork of it, answers to.

    It lives in a file next to the repo and is written into the template disk,
    so a fork carries it along with everything else.
    """
    try:
        with open(TOKEN_FILE) as f:
            t = f.read().strip()
        if t:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(24)
    with open(TOKEN_FILE, 'w') as f:
        f.write(t + '\n')
    os.chmod(TOKEN_FILE, 0o600)
    return t


def _log(msg):
    print('  ' + msg, flush=True)


def ensure_network(cluster, stack):
    for n in cluster.c.network.list():
        if n.name == stack.network:
            return n
    _log('network %s' % stack.network)
    return cluster.c.network.create(name=stack.network, range=stack.spec['stack']['network_range'])


def ensure_template(cluster, stack, rebuild=False):
    """One machine with everything installed, captured into the template point."""
    tmpl_name = stack.spec['stack']['template_point']
    existing = cluster.c.point.list(name=tmpl_name)
    if existing and not rebuild:
        return existing[0]
    for p in existing:
        cluster.c.point.remove(p)

    disk = [d for d in cluster.c.disk.list(name=BOOT_DISK) if d.ready]
    start = virtax.FromOci(disk=disk[0].id) if disk else cluster.c.image.oci('python:3.12-slim', name=BOOT_DISK)

    for m in cluster.c.machine.list(name=TEMPLATE_MACHINE):
        if 'running' in str(m.phase) or 'paused' in str(m.phase):
            cluster.c.machine.stop(m, force=True, wait=True)
        cluster.c.machine.remove(m, disks='all')

    net = ensure_network(cluster, stack)
    m = cluster.unwrap(cluster.c.machine.create(
        start, name=TEMPLATE_MACHINE, cpus=2, memory=2 * virtax.GiB, args=['sleep', 'infinity'],
        devices=[virtax.NetDevice(name='eth0', network=net.id)], wait=True))
    _log('template machine %s' % m.id)
    cluster.run(m, ['mkdir', '-p', '/opt/stackpoint'])
    for f in FILES:
        cluster.put(m, '/opt/stackpoint/' + f, open(os.path.join(WORKLOAD, f), 'rb').read())
    cluster.put(m, '/opt/stackpoint/app.py', open(os.path.join(WORKLOAD, 'app.py'), 'rb').read(), mode=0o644)
    cluster.put(m, '/opt/stackpoint/token', (stack_token() + '\n').encode(), mode=0o600)
    _log('installing Postgres, Redis and the app inside it (a minute or two)')
    out, code = cluster.run(m, ['/opt/stackpoint/setup.sh'], timeout=900)
    if code != 0:
        raise RuntimeError('setup failed:\n%s' % out[-2000:])
    _log('setup done')
    # A disk copy sees only what the guest has written out, and everything the
    # install just did is still in the page cache. Flush it before capturing,
    # or the members start from a disk that is missing the last of it.
    cluster.run(m, ['sync'], timeout=120)
    time.sleep(1)
    point = cluster.c.machine.capture(m, name=tmpl_name)
    cluster.c.point.ready(point)
    cluster.c.machine.stop(m, force=True, wait=True)
    cluster.c.machine.remove(m, disks='all')
    _log('template point %s' % point.id)
    return point


def ensure_members(cluster, stack, template, rebuild=False):
    net = ensure_network(cluster, stack)
    boot = [d.disk for d in template.disks if d.name == 'boot'][0]
    out = {}
    for member in stack.members:
        name = member.machine_name
        if rebuild:
            for m in cluster.c.machine.list(name=name):
                if 'running' in str(m.phase) or 'paused' in str(m.phase):
                    cluster.c.machine.stop(m, force=True, wait=True)
                cluster.c.machine.remove(m, disks='all')
        found = cluster.c.machine.list(name=name)
        if found:
            out[member.role] = found[0]
            continue
        copy = cluster.c.disk.copy(boot, name='%s-boot' % name, wait=True)
        out[member.role] = cluster.unwrap(cluster.c.machine.create(
            virtax.FromOci(disk=copy.id), name=name, cpus=1,
            memory=int(stack.spec['stack'].get('member_memory', 1024)) * virtax.MiB,
            args=['/opt/stackpoint/boot.sh'],
            devices=[virtax.NetDevice(name='eth0', network=net.id, names=tuple(member.names))],
            labels={'stackpoint.member': stack.name, 'stackpoint.role': member.role},
            wait=True))
        _log('member %s -> %s' % (member.role, out[member.role].id))
    return out


def ensure_port(cluster, stack):
    app = cluster.machine(stack.member('app').machine_name)
    for p in cluster.c.port.list(machine=app.id):
        if p.name == 'stackpoint-app':
            return p
    # a port left over from a member that has been rebuilt points at a machine
    # that no longer exists, so let it go before taking a new one
    for p in cluster.c.port.list():
        if p.name == 'stackpoint-app':
            cluster.c.port.release(p)
    return cluster.allocate_port(app, 'eth0', stack.app_port, 'stackpoint-app')


def up(cluster, stack, rebuild=False, timeout=300):
    ensure_network(cluster, stack)
    template = ensure_template(cluster, stack, rebuild=rebuild)
    members = ensure_members(cluster, stack, template, rebuild=rebuild)
    port = ensure_port(cluster, stack)
    # wait for the app to answer, and for the stack to be quiet and consistent
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = stack.stats()
            if last.get('consistent'):
                return {'members': {r: m.id for r, m in members.items()},
                        'url': stack.url_for(port), 'stats': last}
        except Exception as e:
            last = {'error': repr(e)[:200]}
        time.sleep(1)
    raise RuntimeError('the stack did not come up consistent: %s' % last)
