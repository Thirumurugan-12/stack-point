"""A stack as the cluster knows it: its members, its app's door, and the fence."""
import json
import time
import urllib.request

from . import toml


class Member:
    def __init__(self, role, machine, names, capture_order):
        self.role = role
        self.machine_name = machine
        self.names = list(names)
        self.capture_order = capture_order

    def __repr__(self):
        return '<member %s (%s)>' % (self.role, self.machine_name)


class Stack:
    """The members of the running stack, read from stack.toml."""

    def __init__(self, cluster, spec_path):
        self.cluster = cluster
        self.spec = toml.load(spec_path)
        s = self.spec['stack']
        self.name = s['name']
        self.network = s['network']
        self.app_port = int(s.get('app_port', 8080))
        self.public_host = s.get('public_host')
        self.members = [Member(m['role'], m['machine'], m.get('names', []), int(m.get('capture_order', 99)))
                        for m in self.spec['member']]
        self.members.sort(key=lambda m: m.capture_order)

    # --- what the cluster has ------------------------------------------
    def member(self, role):
        for m in self.members:
            if m.role == role:
                return m
        raise LookupError('no member with role %s' % role)

    def machine(self, role):
        return self.cluster.machine(self.member(role).machine_name)

    def order(self):
        return [m.role for m in self.members]

    def app_url(self, host=None):
        """The public address of the app, through the port the cluster gave it."""
        app = self.machine('app')
        ports = [p for p in self.cluster.c.port.list(machine=app.id) if p.name == 'stackpoint-app']
        if not ports:
            raise LookupError('the app has no public port; run `sp up`')
        p = ports[0]
        return 'http://%s:%d' % (host or self.public_host or p.address, p.port)

    def url_for(self, port):
        return 'http://%s:%d' % (self.public_host or port.address, port.port)

    # --- talking to the members ----------------------------------------
    def http(self, method, path, url=None, timeout=30):
        from .build import stack_token
        req = urllib.request.Request((url or self.app_url()) + path, method=method,
                                     data=b'' if method == 'POST' else None,
                                     headers={'X-SP-Token': stack_token()})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return json.loads(e.read().decode())

    def stats(self, url=None, timeout=30):
        return self.http('GET', '/stats', url=url, timeout=timeout)

    def pg_query(self, sql, db='stackpoint'):
        cmd = ['sh', '-c', 'PATH=$(ls -d /usr/lib/postgresql/*/bin):$PATH psql -h /var/run/postgresql '
                            '-U postgres -d %s -tAc %s' % (db, json.dumps(sql))]
        out, code = self.cluster.run(self.machine('pg'), ['/opt/stackpoint/as_postgres.sh'] + cmd, timeout=30)
        if code != 0:
            raise RuntimeError('psql failed: %s' % out.strip()[:200])
        return out.strip()

    def pg_count(self):
        return int(self.pg_query('SELECT count(*) FROM units'))

    def pg_open_transactions(self):
        return int(self.pg_query(
            "SELECT count(*) FROM pg_stat_activity WHERE state LIKE 'idle in transaction%' "
            "OR (state = 'active' AND query NOT LIKE '%pg_stat_activity%')"))

    def redis_get(self, key):
        out, code = self.cluster.run(self.machine('redis'), ['redis-cli', 'get', key], timeout=30)
        if code != 0:
            raise RuntimeError('redis-cli failed: %s' % out.strip()[:200])
        return int(out.strip() or 0)


class Fence:
    """Stop the stack admitting work, and hold it still while it is captured.

    This is the whole trick. virtax can freeze one machine at an instant, but
    three machines captured one after another are three different instants, up
    to a second apart on this cluster. So the stack is made quiescent first: the
    app refuses new work and waits for what is in flight, and only then is
    anything captured. While the fence holds, the stack does not move, so the
    three captures describe one state of the workload even though they happen
    at three different times.
    """

    def __init__(self, stack):
        self.stack = stack
        self.opened_at = None
        self.closed_at = None
        self.facts = {}

    def open(self):
        self.opened_at = time.time()
        drained = self.stack.http('POST', '/fence')
        self.facts['drained_ms'] = drained.get('drained_ms')
        self.facts['acked'] = drained.get('acked')
        self.facts['open_tx'] = self.stack.pg_open_transactions()
        self.facts['pg_count'] = self.stack.pg_count()
        self.facts['redis_count'] = self.stack.redis_get('units')
        self.facts['consistent'] = (self.facts['acked'] == self.facts['pg_count']
                                    == self.facts['redis_count'])
        self.facts['fence_ms'] = round((time.time() - self.opened_at) * 1000, 1)
        return self.facts

    def close(self):
        self.stack.http('POST', '/unfence')
        self.closed_at = time.time()

    @property
    def held_ms(self):
        if self.opened_at is None or self.closed_at is None:
            return None
        return round((self.closed_at - self.opened_at) * 1000, 1)

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()
        return False
