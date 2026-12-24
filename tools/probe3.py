#!/usr/bin/env python3
"""How far apart are the three members really frozen?

Each machine runs a heartbeat that writes the guest's clock every ~10 ms into a
file, and each machine's clock is measured against the host first, so the beats
can be compared with each other. The machines are captured all at once; each
point is then forked and the last beat it carries is the instant that machine
stopped. Without the clock correction this measurement is nonsense: two machines
can sit a third of a second apart by their own clocks and still be frozen at the
same moment.
"""
import datetime
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import virtax                                   # noqa: E402
from stackpoint.cluster import Cluster          # noqa: E402

# started detached inside the machine, so it outlives the exec that starts it
HB = ['sh', '-c', 'setsid nohup sh -c \'while true; do date +%s%N >> /hb; sleep 0.01; done\' '
                  '>/dev/null 2>&1 < /dev/null & echo started']


def run(cluster, m, cmd, t=30):
    out = b''
    with cluster.c.inside.exec(m, cmd, timeout=datetime.timedelta(seconds=t)) as k:
        k.end()
        for w in k:
            if isinstance(w, virtax.Output):
                out += w.bytes
    return out.decode(errors='replace').strip()


def clock_offset(cluster, m):
    """The machine's clock minus the host's, in milliseconds."""
    out = b''
    t0 = time.time_ns()
    with cluster.c.inside.exec(m, ['date', '+%s%N'], timeout=datetime.timedelta(seconds=10)) as k:
        k.end()
        for w in k:
            if isinstance(w, virtax.Output):
                out += w.bytes
    t1 = time.time_ns()
    return (int(out.decode().strip()) - (t0 + t1) // 2) / 1e6


def main():
    cluster = Cluster()
    net = [n for n in cluster.c.network.list() if n.name == 'stacknet'][0]
    names = sys.argv[1:] or ['sp-app', 'sp-redis', 'sp-pg']
    machines = [cluster.machine_list(n) for n in names]

    offsets = {m.name: clock_offset(cluster, m) for m in machines}
    print('clock offsets vs host, ms:', {k: round(v, 1) for k, v in offsets.items()})

    for m in machines:
        run(cluster, m, ['sh', '-c', ': > /hb'])
        run(cluster, m, HB)
    time.sleep(1.5)
    for m in machines:
        print(m.name, 'beats:', run(cluster, m, ['sh', '-c', 'wc -l < /hb']))

    points, starts = {}, {}
    t_all = time.time()
    for m in machines:
        t0 = time.time()
        points[m.name] = cluster.c.machine.capture(m, name='probe3-%s' % m.name)
        starts[m.name] = (time.time() - t0) * 1000
    for p in points.values():
        cluster.c.point.ready(p)
    print('capture calls, ms:', {k: round(v, 1) for k, v in starts.items()},
          'total %d ms' % ((time.time() - t_all) * 1000))

    beats = {}
    for name, p in points.items():
        point = cluster.c.point.get(p)
        boot = [d.disk for d in point.disks if d.name == 'boot'][0]
        copy = cluster.c.disk.copy(boot, name='probe3-%s-boot' % name, wait=True)
        f = cluster.unwrap(cluster.c.machine.create(
            virtax.FromPoint(point=point.id, disk=copy.id), name='probe3-%s' % name,
            devices=[virtax.NetDevice(name='eth0', network=net.id)], wait=True))
        time.sleep(1.5)
        # The fork resumes the heartbeat, so the last line is a beat from after
        # the machine came back. The last beat before the freeze is the one just
        # before the biggest jump in the file.
        raw = run(cluster, f, ['sh', '-c', 'tail -n 400 /hb'])
        seq = [int(x) for x in raw.split() if x.isdigit()]
        gaps = [(seq[i + 1] - seq[i], i) for i in range(len(seq) - 1)]
        frozen_at = seq[max(gaps)[1]] if gaps else seq[-1]
        beats[name] = frozen_at / 1e6 - offsets[name]       # host milliseconds
        cluster.c.machine.stop(f, force=True, wait=True)
        cluster.c.machine.remove(f, disks='all')
        cluster.c.point.remove(p)

    base = min(beats.values())
    print('freeze instant per machine, ms on the host clock:',
          {k: round(v - base, 1) for k, v in beats.items()})
    spread = max(beats.values()) - min(beats.values())
    print('spread between the first and last freeze: %.1f ms' % spread)
    print('without the clock correction it would read: %.1f ms' % (
        spread + max(offsets.values()) - min(offsets.values())))


if __name__ == '__main__':
    main()
