"""The dashboard: one small server over the same stackpoint code the CLI uses.

Every number on the page comes from the cluster at the moment it is drawn: the
members' state from the API, the counters from the app, Postgres and Redis. The
capture and fork buttons run the same functions `sp` runs, and stream back the
steps as they happen.
"""
import ipaddress
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import build, snapshots
from .cluster import Cluster
from .stack import Fence, Stack

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STATIC = os.path.join(ROOT, 'web')
SPEC = os.path.join(ROOT, 'stack.toml')

LOCK = threading.RLock()
JOBS = {}
LOAD = {'proc': None, 'started': None, 'url': None}
CACHE = {'at': 0.0, 'state': None}
CACHE_LOCK = threading.RLock()
SHARED = {'cluster': None}
DASH_TOKEN_FILE = os.path.join(ROOT, '.sp-dash-token')
TOKEN = {'value': ''}
SHARED_LOCK = threading.RLock()


class Job:
    def __init__(self, kind):
        self.id = uuid.uuid4().hex[:10]
        self.kind = kind
        self.steps = []
        self.done = False
        self.result = None
        self.error = None
        self.t0 = time.time()
        self.t1 = None

    def finish(self):
        self.t1 = time.time()
        self.done = True

    def say(self, text):
        with LOCK:
            self.steps.append({'at': round((time.time() - self.t0) * 1000),
                               'text': text})

    def as_dict(self):
        with LOCK:
            return {'id': self.id, 'kind': self.kind, 'steps': list(self.steps),
                    'done': self.done, 'result': self.result, 'error': self.error,
                    'ms': round(((self.t1 or time.time()) - self.t0) * 1000)}


def fork_view(cluster, stack, name):
    """What a fork says about itself.

    The app's own /stats is not trusted here: a fork resumes the app's memory,
    sockets and all, so /stats can sit on a connection to the stack it came from
    and never answer. The counters are read where they live instead: the app's
    count from its own /health, which touches nothing, and the row and counter
    counts from inside the copy's Postgres and Redis.
    """
    ports = [p for p in cluster.c.port.list() if p.name == 'stackpoint-app-%s' % name]
    if not ports:
        return {'fork': name, 'url': None, 'reachable': False}
    url = stack.url_for(ports[0])
    out = {'fork': name, 'url': url, 'reachable': False}
    try:
        out.update(stack.http('GET', '/health', url=url, timeout=3))
        out['reachable'] = True
    except Exception as e:
        out['why'] = 'its app does not answer yet: %s' % str(e)[:60]
    out.update(fork_members_read(cluster, name))
    if out.get('acked') is not None and out.get('pg_count') is not None:
        out['consistent'] = (out['acked'] == out['pg_count'] == out.get('redis_count'))
    return out


def fork_members_read(cluster, name):
    """Read a fork's database and cache from inside its own members."""
    prefix = 'spf-%s-' % name
    out = {}
    try:
        pg = cluster.machine_list(prefix + 'pg')
        text, _ = cluster.run(pg, ['sh', '-c', 'PATH=$(ls -d /usr/lib/postgresql/*/bin):$PATH psql '
                                          '-h /var/run/postgresql -U postgres -d stackpoint -tAc '
                                          '"select count(*) from units"'], timeout=20)
        out['pg_count'] = int(text.strip() or -1)
    except Exception as e:
        out['pg_count'] = None
        out['pg_error'] = str(e)[:80]
    try:
        rd = cluster.machine_list(prefix + 'redis')
        text, _ = cluster.run(rd, ['redis-cli', 'get', 'units'], timeout=20)
        out['redis_count'] = int(text.strip() or 0)
    except Exception as e:
        out['redis_count'] = None
        out['redis_error'] = str(e)[:80]
    return out


def shared_cluster():
    """One client for the refresher. A client per read leaks channels."""
    with SHARED_LOCK:
        if SHARED['cluster'] is None:
            SHARED['cluster'] = Cluster()
        return SHARED['cluster']


def state():
    """One read of the cluster. Slow by nature, so the server caches it."""
    cluster = shared_cluster()
    stack = Stack(cluster, SPEC)
    out = {'stack': {'name': stack.name, 'network': stack.network},
           'members': [], 'snapshots': [], 'forks': [], 'jobs': [], 'load': load_state()}
    try:
        out['url'] = stack.app_url()
        out['stats'] = stack.stats(timeout=4)
    except Exception as e:
        out['stats'] = None
        out['error'] = str(e)[:200]
    for m in stack.members:
        try:
            mm = stack.machine(m.role)
            out['members'].append({'role': m.role, 'machine': mm.id, 'phase': str(mm.phase),
                                   'address': cluster.address_of(mm)})
        except Exception as e:
            out['members'].append({'role': m.role, 'error': str(e)[:120]})
    for rec in snapshots.snapshots(cluster)[:12]:
        out['snapshots'].append({k: rec.get(k) for k in
                                 ('snapshot', 'mode', 'order', 'acked', 'pg_count', 'redis_count',
                                  'fence_ms', 'fence_held_ms', 'capture_ms', 'capture_window_ms',
                                  'capture_calls_ms', 'consistent_at_fence')})
    names = sorted({m.labels.get('stackpoint.fork') for m in cluster.c.machine.list()
                    if m.labels.get('stackpoint.fork')})
    for n in names:
        out['forks'].append(fork_view(cluster, stack, n))
    with LOCK:
        jobs = list(JOBS.values())[-6:]
    out['jobs'] = [j.as_dict() for j in jobs]     # as_dict takes the lock itself
    return out


def load_state():
    p = LOAD['proc']
    if p is None:
        return {'running': False}
    if p.poll() is not None:
        LOAD['proc'] = None
        return {'running': False}
    return {'running': True, 'since': round(time.time() - LOAD['started'], 1),
            'url': LOAD['url']}


def start_load():
    stop_load()
    cluster = Cluster()
    stack = Stack(cluster, SPEC)
    url = stack.app_url()
    cluster.close()
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, 'tools', 'load.py'),
                             url, '3600', '0.008'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    LOAD.update({'proc': proc, 'started': time.time(), 'url': url})
    return load_state()


def stop_load():
    p = LOAD['proc']
    if p is not None and p.poll() is None:
        p.terminate()
    LOAD['proc'] = None
    return load_state()


def run_cli(job, args):
    """Run a step of work as the CLI runs it, in its own process.

    The server does not share its client with a capture or a fork: those take a
    while, and one slow call inside the server would hold up the page. The CLI
    is the same code, so there is still one implementation.
    """
    cmd = [sys.executable, os.path.join(ROOT, 'sp')] + args
    env = dict(os.environ)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=ROOT, env=env, text=True)
    out = []
    for line in proc.stderr:
        line = line.rstrip('\n')
        if line.startswith('STEP '):
            job.say(line[5:])
        else:
            out.append(line)
    stdout, _ = proc.communicate()
    try:
        job.result = json.loads(stdout)          # `check` exits 1 when it finds a tear
    except Exception:
        job.result = None
        if proc.returncode != 0:
            job.error = ('the command failed: %s'
                         % (' '.join(out[-3:]) or 'exit %d' % proc.returncode))[:400]
        else:
            job.result = {'raw': stdout[-800:]}
    job.finish()


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype='application/json'):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype):
        try:
            with open(path, 'rb') as f:
                self._send(200, f.read(), ctype)
        except FileNotFoundError:
            self._send(404, {'error': 'not found'})

    def _token_ok(self):
        want = TOKEN['value']
        if not want:
            return False
        got = self.headers.get('X-SP-Token', '')
        if not got:
            q = self.path.split('?', 1)[1] if '?' in self.path else ''
            for part in q.split('&'):
                if part.startswith('token='):
                    got = part[6:]
        return got == want

    def _source(self):
        ip = (self.client_address or ('',))[0]
        try:
            return ipaddress.ip_address(ip)
        except ValueError:
            return None

    def _from_loopback(self):
        ip = self._source()
        return bool(ip and ip.is_loopback)

    def _from_internal(self):
        ip = self._source()
        return bool(ip and (ip.is_private or ip.is_link_local))

    def _may_mutate(self):
        """Who may change the cluster.

        The dashboard's port is on the public internet, so the page itself is
        read-only there: a request that comes over the network is refused,
        whatever it carries. Anything arriving on loopback came through an ssh
        tunnel, which means someone with an account on the box, and is allowed.
        Anything arriving from the VM's own internal network needs the token as
        well, which never leaves the machine.
        """
        if self._from_loopback():
            return True
        return self._from_internal() and self._token_ok()

    def do_GET(self):
        p = self.path.split('?')[0]
        if p in ('/', '/index.html'):
            return self._file(os.path.join(STATIC, 'index.html'), 'text/html; charset=utf-8')
        if p == '/app.js':
            return self._file(os.path.join(STATIC, 'app.js'), 'text/javascript; charset=utf-8')
        if p == '/style.css':
            return self._file(os.path.join(STATIC, 'style.css'), 'text/css; charset=utf-8')
        if p == '/CONSISTENCY.md':
            return self._file(os.path.join(ROOT, 'CONSISTENCY.md'), 'text/markdown; charset=utf-8')
        if p == '/api/state':
            return self._send(200, cached_state())
        if p.startswith('/api/job/'):
            jid = p.rsplit('/', 1)[-1]
            with LOCK:
                job = JOBS.get(jid)
            if not job:
                return self._send(404, {'error': 'no such job'})
            return self._send(200, job.as_dict())
        return self._send(404, {'error': 'not found'})

    def do_POST(self):
        if not self._may_mutate():
            return self._send(403, {'error': 'the dashboard is read-only from outside the VM',
                                    'hint': 'open an ssh tunnel to 127.0.0.1:30100 to use the buttons'})
        p = self.path.split('?')[0]
        n = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(n) or b'{}') if n else {}
        if p == '/api/load/start':
            return self._send(200, start_load())
        if p == '/api/load/stop':
            return self._send(200, stop_load())
        if p == '/api/capture':
            fenced = body.get('fenced', True)
            job = Job('capture' if fenced else 'control')
            with LOCK:
                JOBS[job.id] = job
            args = ['capture', '--progress', '--name', 'ui']
            if not fenced:
                args += ['--no-fence', '--step', '--order', body.get('order') or 'pg,redis,app']
            threading.Thread(target=run_cli, daemon=True, args=(job, args)).start()
            return self._send(200, {'job': job.id})
        if p == '/api/fork':
            name = body.get('name') or 'ui-%s' % uuid.uuid4().hex[:5]
            job = Job('fork')
            with LOCK:
                JOBS[job.id] = job
            threading.Thread(target=run_cli, daemon=True,
                             args=(job, ['fork', body['snapshot'], '--name', name,
                                         '--progress'])).start()
            return self._send(200, {'job': job.id, 'name': name})
        if p == '/api/check':
            job = Job('check')
            with LOCK:
                JOBS[job.id] = job
            threading.Thread(target=run_cli, daemon=True,
                             args=(job, ['check', body['fork'], '--json'])).start()
            return self._send(200, {'job': job.id})
        if p == '/api/write':
            cluster = Cluster()
            stack = Stack(cluster, SPEC)
            name = body['fork']
            ports = [x for x in cluster.c.port.list() if x.name == 'stackpoint-app-%s' % name]
            if not ports:
                return self._send(404, {'error': 'no fork %s' % name})
            url = stack.url_for(ports[0])
            ok = 0
            for _ in range(int(body.get('n', 5))):
                try:
                    stack.http('POST', '/work', url=url, timeout=5)
                    ok += 1
                except Exception:
                    pass
            cluster.close()
            return self._send(200, {'wrote': ok})
        if p == '/api/rm':
            cluster = Cluster()
            if body.get('snapshot'):
                out = snapshots.delete_snapshot(cluster, body['target'])
            else:
                out = snapshots.delete_fork(cluster, body['target'])
            cluster.close()
            return self._send(200, {'removed': out})
        if p == '/api/members':
            cluster = Cluster()
            out = fork_members_read(cluster, body['fork'])
            cluster.close()
            return self._send(200, out)
        return self._send(404, {'error': 'not found'})


def refresh_loop(interval=0.5):
    """Keep one fresh picture of the cluster, so the page never waits on it.

    Every read here is a call to the cluster, and several of them are slow; a
    page that polls once a second must not be the thing that queues them up.
    """
    while True:
        try:
            fresh = state()
            with CACHE_LOCK:
                CACHE['state'] = fresh
                CACHE['at'] = time.time()
        except Exception as e:
            with CACHE_LOCK:
                CACHE['state'] = {'error': str(e)[:300], 'members': [], 'snapshots': [],
                                  'forks': [], 'jobs': [], 'load': load_state(),
                                  'stats': None, 'stack': {}}
                CACHE['at'] = time.time()
        time.sleep(interval)


def cached_state():
    with CACHE_LOCK:
        st = CACHE['state']
        age = time.time() - CACHE['at']
    if st is None:
        return {'warming': True, 'members': [], 'snapshots': [], 'forks': [], 'jobs': [],
                'load': load_state(), 'stats': None, 'stack': {}}
    st = dict(st)
    st['age_ms'] = round(age * 1000)
    with LOCK:
        jobs = list(JOBS.values())[-6:]
    st['jobs'] = [j.as_dict() for j in jobs]
    st['load'] = load_state()
    return st


def dash_token(token=None):
    if token:
        return token.strip()
    if os.environ.get('SP_DASH_TOKEN'):
        return os.environ['SP_DASH_TOKEN'].strip()
    try:
        with open(DASH_TOKEN_FILE) as f:
            t = f.read().strip()
        if t:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(18)
    with open(DASH_TOKEN_FILE, 'w') as f:
        f.write(t + '\n')
    os.chmod(DASH_TOKEN_FILE, 0o600)
    return t


def serve(port=30100, host='0.0.0.0', token=None):
    TOKEN['value'] = dash_token(token)
    threading.Thread(target=refresh_loop, daemon=True).start()
    srv = ThreadingHTTPServer((host, port), Handler)
    print('Stack Point dashboard on http://127.0.0.1:%d (mutations: loopback, or internal + token in %s)'
          % (port, DASH_TOKEN_FILE), flush=True)
    srv.serve_forever()
