#!/usr/bin/env python3
"""Step 1 probe: what does virtax actually give us for multi-machine capture?

Measures, on the real cluster:
  - one machine's capture: API latency, and until the point is ready
  - three machines captured one after another: the spread between captures
  - three machines captured at once (threads): the spread
  - pause: how long, and whether a paused machine can be captured
  - whether a machine keeps running through a capture
"""
import os, sys, time, json, threading, statistics as st

import virtax


def unwrap(x):
    return x.machine if isinstance(x, (virtax.Arrived, virtax.Overtaken, virtax.CalledOff)) else x

API = os.environ.get('VIRTAX_API', '34.180.37.205')
KEY = (os.environ.get('VIRTAX_API_KEY')
       or open(os.path.expanduser('~/virtax-cluster/.virtax-state/api-key')).read()).strip()

OUT = {}


def ms(t):
    return round(t * 1000, 1)


def run(c, m, cmd, timeout=30):
    out = b''
    with c.inside.exec(m, cmd, timeout=__import__('datetime').timedelta(seconds=timeout)) as command:
        command.end()
        for w in command:
            if isinstance(w, virtax.Output):
                out += w.bytes
            elif isinstance(w, virtax.Exited):
                return out.decode(errors='replace'), w.code
    return out.decode(errors='replace'), None


def main():
    c = virtax.Client(API, proof=KEY)
    print('cluster build', c.cluster.version().build, flush=True)

    net = None
    for n in c.network.list():
        if n.name == 'probe-net':
            net = n
    if net is None:
        net = c.network.create(name='probe-net')
    print('net', net.id, net.name, flush=True)

    # three tiny machines that count in memory, so we can see they keep running
    machines = []
    for i in range(3):
        name = 'probe-%d' % i
        found = [m for m in c.machine.list(name=name)]
        if found:
            machines.append(found[0])
            continue
        d = c.image.oci('docker.io/library/busybox:1.37', name='probe-boot-%d' % i)
        m = c.machine.create(d, name=name, cpus=1, memory=virtax.GiB,
                             args=['sh', '-c', 'i=0; while true; do i=$((i+1)); echo $i >> /count; sleep 0.02; done'],
                             devices=[virtax.NetDevice(name='eth0', network=net.id)],
                             wait=True)
        machines.append(unwrap(m))
    print('machines', [(m.id, m.name) for m in machines], flush=True)

    # ---- 1. one capture, timed
    single = []
    for _ in range(5):
        t0 = time.time()
        p = c.machine.capture(machines[0], name='probe-p')
        t_api = time.time()
        c.point.ready(p)
        t_ready = time.time()
        single.append((ms(t_api - t0), ms(t_ready - t_api)))
        c.point.remove(p)
    OUT['single_capture_ms'] = {
        'api': single,
        'api_p50': st.median([s[0] for s in single]),
        'ready_p50': st.median([s[1] for s in single]),
    }
    print('single capture (api, ready-to-ready) ms:', single, flush=True)

    # ---- 2. three in a row
    seq = []
    t_start = time.time()
    for m in machines:
        t0 = time.time()
        p = c.machine.capture(m, name='probe-seq')
        seq.append((m.name, ms(t0 - t_start), ms(time.time() - t0)))
    t_seq = time.time() - t_start
    OUT['sequential'] = {'spread_ms': round((seq[-1][1] - seq[0][1]), 1),
                         'total_ms': ms(t_seq), 'each': seq}
    print('sequential captures:', seq, 'spread %s ms' % OUT['sequential']['spread_ms'], flush=True)
    for p in c.point.list(name='probe-seq'):
        c.point.remove(p)

    # ---- 3. three at once
    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(3)

    def cap(m):
        barrier.wait()
        t0 = time.time()
        p = c.machine.capture(m, name='probe-par')
        with lock:
            results.append((m.name, ms(t0 - time.time() + time.time() - t0) if False else ms(time.time() - t0), t0))

    t_start = time.time()
    ts = [threading.Thread(target=cap, args=(m,)) for m in machines]
    [t.start() for t in ts]
    [t.join() for t in ts]
    t_par = time.time() - t_start
    results.sort(key=lambda r: r[2])
    spread = (results[-1][2] - results[0][2]) * 1000
    OUT['concurrent'] = {'spread_ms': round(spread, 1), 'total_ms': ms(t_par),
                         'each': [(n, l) for n, l, _ in results]}
    print('concurrent captures: spread %s ms, total %s ms' % (round(spread, 1), ms(t_par)), flush=True)
    for p in c.point.list(name='probe-par'):
        c.point.remove(p)

    # ---- 4. pause, then capture a paused machine
    pauses = []
    for m in machines:
        t0 = time.time()
        c.machine.pause(m, wait=True)
        pauses.append((m.name, ms(time.time() - t0)))
    OUT['pause'] = pauses
    print('pause (wait):', pauses, flush=True)
    t0 = time.time()
    p = c.machine.capture(machines[0], name='probe-paused')
    c.point.ready(p)
    OUT['capture_paused_ms'] = ms(time.time() - t0)
    print('capture of a paused machine, until ready: %s ms' % OUT['capture_paused_ms'], flush=True)
    c.point.remove(p)
    resumes = []
    for m in machines:
        t0 = time.time()
        c.machine.resume(m, wait=True)
        resumes.append((m.name, ms(time.time() - t0)))
    OUT['resume'] = resumes
    print('resume (wait):', resumes, flush=True)

    # ---- 5. does the machine keep running through a capture?
    before, _ = run(c, machines[1], ['sh', '-c', 'wc -l < /count'])
    time.sleep(0.5)
    p = c.machine.capture(machines[1], name='probe-live')
    c.point.ready(p)
    after, _ = run(c, machines[1], ['sh', '-c', 'wc -l < /count'])
    OUT['kept_running'] = {'before': before.strip(), 'after': after.strip()}
    print('counter before/after capture:', before.strip(), after.strip(), flush=True)
    c.point.remove(p)

    print(json.dumps(OUT, indent=2), flush=True)
    with open('/tmp/probe1.json', 'w') as f:
        json.dump(OUT, f, indent=2)
    c.close()


if __name__ == '__main__':
    main()
