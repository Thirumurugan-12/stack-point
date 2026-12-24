#!/usr/bin/env python3
"""The demo workload: a tiny app in front of Postgres and Redis.

One unit of work is three steps, in this order:
  1. INSERT a row into Postgres and COMMIT
  2. INCR a counter in Redis
  3. add one to the in-memory acked count and answer 200

So at rest, and only at rest, pg rows == redis counter == acked. A capture that
catches the stack mid-unit, or that catches the three machines at three
different instants, breaks that equality in the fork. That is the whole point of
the test: the equality is the invariant Stack Point has to preserve.

The connections are deliberate. Postgres gets a small pool, because a
connection per request runs the server out of connection slots, and a connection
shared between threads races with itself: both mistakes were made here, and both
showed up as counters that disagreed with each other. Redis has one client with
its own pool, which is safe to share. There is no retry inside a unit: a retry
would run the counter again for a row that is already committed, which is how a
cache gets ahead of its database. A failure goes up to the client instead, and
the fence refuses to vouch for a stack that has a half-done unit in it.
"""
import json
import os
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg
import redis

PG_DSN = os.environ.get('PG_DSN', 'postgresql://stackpoint:stackpoint@pg:5432/stackpoint')
REDIS_HOST = os.environ.get('REDIS_HOST', 'redis')
REDIS_PORT = int(os.environ.get('REDIS_PORT', '6379'))
PORT = int(os.environ.get('PORT', '8080'))
PG_MAX = int(os.environ.get('PG_MAX', '8'))
TOKEN_FILE = '/opt/stackpoint/token'


def _token():
    t = os.environ.get('SP_TOKEN')
    if t:
        return t.strip()
    try:
        with open(TOKEN_FILE) as f:
            return f.read().strip()
    except OSError:
        return ''


TOKEN = _token()

lock = threading.Lock()
acked = 0
inflight = 0
fenced = False
units_refused = 0
last_error = None

_pg_free = queue.LifoQueue(maxsize=PG_MAX)
_pg_slots = threading.Semaphore(PG_MAX)
_pg_all = set()
_rd = None


def pg_acquire():
    _pg_slots.acquire()
    while True:
        try:
            conn = _pg_free.get_nowait()
        except queue.Empty:
            break
        if conn is not None and not conn.closed:
            return conn
    # autocommit, so that `with conn.transaction()` is a real BEGIN/COMMIT: on a
    # connection that is not autocommit psycopg opens a transaction of its own
    # and the block becomes a savepoint inside it.
    conn = psycopg.connect(PG_DSN, autocommit=True, connect_timeout=5)
    with lock:
        _pg_all.add(conn)
    return conn


def pg_release(conn):
    if conn.closed:
        with lock:
            _pg_all.discard(conn)
    else:
        try:
            _pg_free.put_nowait(conn)
        except queue.Full:
            with lock:
                _pg_all.discard(conn)
            try:
                conn.close()
            except Exception:
                pass
    _pg_slots.release()


def redis_client():
    global _rd
    if _rd is None:
        _rd = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, socket_timeout=5,
                          socket_connect_timeout=5, max_connections=8,
                          health_check_interval=5)
    return _rd


def drop_all():
    """Close every connection: the fence leaves no socket to carry into a fork.

    A fork lives on its own network, where the addresses of the stack it came
    from are a black hole, so a socket that survived the capture would hang the
    first request that touched it.
    """
    global _rd
    with lock:
        conns = list(_pg_all)
        _pg_all.clear()
    for c in conns:
        try:
            c.close()
        except Exception:
            pass
    while True:
        try:
            _pg_free.get_nowait()
        except queue.Empty:
            break
    rd = _rd
    _rd = None
    if rd is not None:
        try:
            rd.close()
        except Exception:
            pass


def one_unit():
    global acked
    conn = pg_acquire()
    try:
        with conn.transaction():
            conn.execute("INSERT INTO units(ts) VALUES (clock_timestamp())")
    finally:
        pg_release(conn)
    redis_client().incr('units')
    with lock:
        acked += 1


def run_units(n):
    global inflight, units_refused, last_error
    with lock:
        if fenced:
            units_refused += 1
            return 503, {'refused': 'fenced'}
        inflight += 1
    try:
        for _ in range(n):
            try:
                one_unit()
            except Exception as e:
                last_error = repr(e)[:300]
                return 500, {'error': last_error}
        return 200, {'acked': acked}
    finally:
        with lock:
            inflight -= 1


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith('/health'):
            return self._send(200, {'ok': True, 'acked': acked, 'fenced': fenced,
                                    'hostname': os.uname().nodename})
        if self.path.startswith('/stats'):
            try:
                conn = pg_acquire()
                try:
                    with conn.cursor() as cur:
                        cur.execute('SELECT count(*) FROM units')
                        pg_count = cur.fetchone()[0]
                finally:
                    pg_release(conn)
                redis_count = int(redis_client().get('units') or 0)
                return self._send(200, {'acked': acked, 'pg_count': pg_count,
                                        'redis_count': redis_count,
                                        'consistent': pg_count == redis_count == acked,
                                        'inflight': inflight, 'fenced': fenced,
                                        'units_refused': units_refused,
                                        'last_error': last_error,
                                        'hostname': os.uname().nodename})
            except Exception as e:
                return self._send(503, {'error': repr(e)[:300], 'acked': acked,
                                        'hostname': os.uname().nodename})
        return self._send(404, {'error': 'not found'})

    def do_POST(self):
        global fenced
        # the app's port is on the public internet, so every write carries the
        # stack's token; reads (/health, /stats) stay open
        if TOKEN and self.headers.get('X-SP-Token', '') != TOKEN:
            return self._send(403, {'error': 'token required'})
        if self.path.startswith('/work'):
            n = 1
            if 'n=' in self.path:
                try:
                    n = int(self.path.split('n=')[1].split('&')[0])
                except ValueError:
                    pass
            code, body = run_units(n)
            return self._send(code, body)
        if self.path.startswith('/fence'):
            with lock:
                fenced = True
            t0 = time.time()
            while True:
                with lock:
                    quiet = inflight == 0
                    acked_now = acked
                if quiet:
                    # outside the lock: drop_all takes it, and taking it twice
                    # from the same thread is a deadlock
                    drop_all()
                    return self._send(200, {'fenced': True, 'acked': acked_now,
                                            'drained_ms': round((time.time() - t0) * 1000, 2),
                                            'fence_ns': time.time_ns()})
                if time.time() - t0 > 30:
                    return self._send(500, {'error': 'drain timed out', 'inflight': inflight})
                time.sleep(0.002)
        if self.path.startswith('/unfence'):
            with lock:
                fenced = False
            return self._send(200, {'fenced': False})
        return self._send(404, {'error': 'not found'})


if __name__ == '__main__':
    print('app listening on %d, pg=%s redis=%s:%d' % (PORT, PG_DSN, REDIS_HOST, REDIS_PORT), flush=True)
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
