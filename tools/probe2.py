#!/usr/bin/env python3
"""Step 1 probe, part 2: how far apart are the instants of three machines?

Each machine runs a heartbeat that appends the guest's wall clock in
nanoseconds to /hb every ~10 ms. That file is in the machine's memory-backed
page cache, so a point carries the last beat before the freeze. Reading it
after the fact tells us exactly when that machine stopped, so the spread
across three machines is the skew of the capture set.
"""
import os, sys, time, json, threading, statistics as st
import virtax

API = os.environ.get('VIRTAX_API', '34.180.37.205')
KEY = (os.environ.get('VIRTAX_API_KEY')
       or open(os.path.expanduser('~/virtax-cluster/.virtax-state/api-key')).read()).strip()
HB = ['sh', '-c', 'while true; do date +%s%N >> /hb; sleep 0.01; done']

OUT = {}


def unwrap(x):
    return x.machine if isinstance(x, (virtax.Arrived, virtax.Overtaken, virtax.CalledOff)) else x


def run(c, m, cmd, timeout=30):
    import datetime
    out = b''
    with c.inside.exec(m, cmd, timeout=datetime.timedelta(seconds=timeout)) as command:
        command.end()
        for w in command:
            if isinstance(w, virtax.Output):
                out += w.bytes
            elif isinstance(w, virtax.Exited):
                return out.decode(errors='replace'), w.code
    return out.decode(errors='replace'), None


def last_beat(c, m, tries=20):
    for _ in range(tries):
        out, code = run(c, m, ['sh', '-c', 'tail -n 1 /hb 2>/dev/null'])
        s = out.strip()
        if s.isdigit():
            return int(s)
        time.sleep(0.2)
    return None


def fork_and_beat(c, point, net, name):
    """Start a machine from the point and read the last heartbeat it carries."""
    disk_id = [d.disk for d in point.disks if d.name == 'boot'][0]
    copy = c.disk.copy(disk_id, name=name + '-boot', wait=True)
    m = unwrap(c.machine.create(c.image.point(point, disk=copy.id), name=name,
                                devices=[virtax.NetDevice(name='eth0', network=net.id)], wait=True))
    beat = last_beat(c, m)
    c.machine.stop(m, force=True, wait=True)
    c.machine.remove(m, disks='all')
    return beat


def main():
    c = virtax.Client(API, proof=KEY)
    net = [n for n in c.network.list() if n.name == 'probe-net'][0]

    machines = []
    for i in range(3):
        name = 'skew-%d' % i
        found = c.machine.list(name=name)
        if found:
            for old in found:
                c.machine.stop(old, force=True, wait=True)
                c.machine.remove(old, disks='all')

        d = c.image.oci('python:3.12-slim', name='skew-boot-%d' % i)
        m = unwrap(c.machine.create(d, name=name, cpus=1, memory=virtax.GiB,
                                    args=HB,
                                    devices=[virtax.NetDevice(name='eth0', network=net.id)],
                                    wait=True))
        machines.append(m)
    for i, m in enumerate(machines):
        ph = c.machine.get(m).phase
        if 'running' not in str(ph):
            print('resuming', m.name, ph, flush=True)
            c.machine.resume(m, wait=True)
        machines[i] = c.machine.get(m)
    print('machines up:', [(m.name, str(m.phase)) for m in machines], flush=True)
    for m in machines:
        run(c, m, ['sh', '-c', ': > /hb'])
    time.sleep(1.0)

    # --- freeze everything: pause all three at once, then capture while paused.
    # A paused machine cannot be exec'd into, so the beat each fork carries is
    # read back from a fork of that point: it is the instant the machine stopped.
    time.sleep(1.0)
    barrier = threading.Barrier(3)
    def do_pause(m):
        barrier.wait()
        c.machine.pause(m, wait=True)
    ts = [threading.Thread(target=do_pause, args=(m,)) for m in machines]
    t0 = time.time()
    [t.start() for t in ts]; [t.join() for t in ts]
    OUT['pause_all_ms'] = round((time.time() - t0) * 1000, 1)
    print('paused all three in %s ms' % OUT['pause_all_ms'], flush=True)

    points = []
    barrier = threading.Barrier(3)
    def do_cap(m):
        barrier.wait()
        points.append(c.machine.capture(m, name='skew-paused'))
    ts = [threading.Thread(target=do_cap, args=(m,)) for m in machines]
    t0 = time.time()
    [t.start() for t in ts]; [t.join() for t in ts]
    OUT['capture_all_paused_ms'] = round((time.time() - t0) * 1000, 1)
    for p in points:
        c.point.ready(p)
    OUT['capture_all_ready_ms'] = round((time.time() - t0) * 1000, 1)
    beats = [fork_and_beat(c, p, net, 'skew-pfork-%d' % i) for i, p in enumerate(points)]
    print('beats of the paused set:', beats, flush=True)
    if all(beats):
        OUT['pause_skew_ms'] = round((max(beats) - min(beats)) / 1e6, 2)
        print('pause skew: %s ms' % OUT['pause_skew_ms'], flush=True)
    for m in machines:
        if 'paused' in str(c.machine.get(m).phase):
            c.machine.resume(m, wait=True)
    for p in points:
        c.point.remove(p)

    # --- capture running machines concurrently, fork each, compare the beats
    time.sleep(0.5)
    points = []
    barrier = threading.Barrier(3)
    def do_cap2(m):
        barrier.wait()
        points.append(c.machine.capture(m, name='skew-running'))
    ts = [threading.Thread(target=do_cap2, args=(m,)) for m in machines]
    t0 = time.time()
    [t.start() for t in ts]; [t.join() for t in ts]
    OUT['capture_all_running_ms'] = round((time.time() - t0) * 1000, 1)
    for p in points:
        c.point.ready(p)
    OUT['capture_all_running_ready_ms'] = round((time.time() - t0) * 1000, 1)
    beats = [fork_and_beat(c, p, net, 'skew-fork-%d' % i) for i, p in enumerate(points)]
    print('concurrent captures of running machines, beats from the forks:', beats, flush=True)
    if all(beats):
        OUT['capture_skew_ms'] = round((max(beats) - min(beats)) / 1e6, 2)
        print('capture skew: %s ms' % OUT['capture_skew_ms'], flush=True)
    for p in points:
        c.point.remove(p)

    # --- sequential captures, for comparison
    points = []
    t0 = time.time()
    for m in machines:
        points.append(c.machine.capture(m, name='skew-seq'))
    OUT['capture_sequential_ms'] = round((time.time() - t0) * 1000, 1)
    for p in points:
        c.point.ready(p)
    beats = [fork_and_beat(c, p, net, 'skew-seqfork-%d' % i) for i, p in enumerate(points)]
    print('sequential captures, beats from the forks:', beats, flush=True)
    if all(beats):
        OUT['capture_seq_skew_ms'] = round((max(beats) - min(beats)) / 1e6, 2)
        print('sequential skew: %s ms' % OUT['capture_seq_skew_ms'], flush=True)
    for p in points:
        c.point.remove(p)

    print(json.dumps(OUT, indent=2), flush=True)
    json.dump(OUT, open('/tmp/probe2.json', 'w'), indent=2)
    c.close()


if __name__ == '__main__':
    main()
