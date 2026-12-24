#!/usr/bin/env python3
"""The demo workload: a tiny app in front of Postgres and Redis.

One unit of work is three steps, in this order:
  1. INSERT a row into Postgres and COMMIT
  2. INCR a counter in Redis
  3. add one to the in-memory acked count and answer 200

So at rest, and only at rest, pg rows == redis counter == acked. A capture
that catches the stack mid-unit, or that catches the three machines at three
different instants, breaks that equality in the fork. That is the whole point
of the test: the equality is the invariant Stack Point has to preserve.
"""
import json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg
import redis

PG_DSN = os.environ.get('PG_DSN', 'postgresql://stackpoint:stackpoint@pg:5432/stackpoint')
REDIS_HOST = os.environ.get('REDIS_HOST', 'redis')
REDIS_PORT = int(os.environ.get('REDIS_PORT', '6379'))
PORT = int(os.environ.get('PORT', '8080'))

lock = threading.Lock()
acked = 0
inflight = 0
fenced = False
fence_opened_ns = None
units_refused = 0
last_error = None
pg = None
rd = None


def connect():
    global pg, rd
    # A connection the fence closed is still an object, so check that it is
    # open rather than that it exists; otherwise every later call fails on it.
    if pg is None or pg.closed:
        # autocommit, so that `with conn.transaction()` is a real BEGIN/COMMIT.
        # On a connection that is not autocommit psycopg opens a transaction of
        # its own and the block becomes a savepoint inside it, which leaves every
        # row uncommitted until the connection closes.
        pg = psycopg.connect(PG_DSN, autocommit=True, connect_timeout=5)
    if rd is None:
        rd = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, socket_timeout=5,
                         socket_connect_timeout=5, health_check_interval=5)
        rd.ping()
    return pg, rd


def drop():
    global pg, rd
    for c in (pg, rd):
        try:
            if c is not None:
                c.close()
        except Exception:
            pass
    pg = rd = None


def one_unit():
    """One unit of work. Raises on failure so the caller can retry."""
    global acked
    conn, r = connect()
    with conn.transaction():
        conn.execute("INSERT INTO units(ts) VALUES (clock_timestamp())")
    r.incr('units')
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
            for attempt in range(3):
                try:
                    one_unit()
                    break
                except Exception as e:
                    last_error = repr(e)[:300]
                    drop()
                    time.sleep(0.05)
            else:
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
            return self._send(200, {'ok': True, 'acked': acked, 'fenced': fenced})
        if self.path.startswith('/stats'):
            try:
                conn, r = connect()
                with conn.cursor() as cur:
                    cur.execute('SELECT count(*) FROM units')
                    pg_count = cur.fetchone()[0]
                redis_count = int(r.get('units') or 0)
                ok = (pg_count == redis_count == acked)
                return self._send(200, {'acked': acked, 'pg_count': pg_count,
                                        'redis_count': redis_count,
                                        'consistent': ok, 'inflight': inflight,
                                        'fenced': fenced, 'units_refused': units_refused,
                                        'last_error': last_error,
                                        'hostname': os.uname().nodename})
            except Exception as e:
                return self._send(503, {'error': repr(e)[:300], 'acked': acked,
                                        'hostname': os.uname().nodename})
        return self._send(404, {'error': 'not found'})

    def do_POST(self):
        global fenced, fence_opened_ns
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
            # Stop admitting work, then wait for what is in flight to finish.
            with lock:
                fenced = True
            t0 = time.time()
            while True:
                with lock:
                    if inflight == 0:
                        # Close the connections to Postgres and Redis. A fork of
                        # this stack lives on its own network, where the old
                        # addresses are a black hole: a socket carried across the
                        # capture would hang the first request that used it. So
                        # the fence leaves the app with no open sockets, and the
                        # next request connects again, resolving pg and redis by
                        # name to whichever stack this process now belongs to.
                        drop()
                        fence_opened_ns = time.time_ns()
                        return self._send(200, {'fenced': True, 'acked': acked,
                                                'drained_ms': round((time.time() - t0) * 1000, 2),
                                                'fence_ns': fence_opened_ns})
                if time.time() - t0 > 30:
                    return self._send(500, {'error': 'drain timed out', 'inflight': inflight})
                time.sleep(0.002)
        if self.path.startswith('/unfence'):
            with lock:
                fenced = False
                fence_opened_ns = None
            return self._send(200, {'fenced': False})
        return self._send(404, {'error': 'not found'})


if __name__ == '__main__':
    print('app listening on %d, pg=%s redis=%s:%d' % (PORT, PG_DSN, REDIS_HOST, REDIS_PORT), flush=True)
    ThreadingHTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
