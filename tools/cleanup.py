#!/usr/bin/env python3
"""Put the cluster back to just the stack: remove forks, old snapshots, leftovers.

    python3 tools/cleanup.py            # everything but the stack and its template
    python3 tools/cleanup.py --dry-run
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stackpoint.cluster import Cluster      # noqa: E402
from stackpoint.stack import Stack          # noqa: E402
from stackpoint import snapshots            # noqa: E402

KEEP = {'sp-app', 'sp-pg', 'sp-redis', 'sp-build'}


def main():
    dry = '--dry-run' in sys.argv
    cluster = Cluster()
    stack = Stack(cluster, os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), 'stack.toml'))
    keep_machines = KEEP | {m.machine_name for m in stack.members}

    for m in cluster.c.machine.list():
        if m.name in keep_machines:
            continue
        print('machine', m.name, m.id, str(m.phase), '(dry run)' if dry else '')
        if dry:
            continue
        try:
            if 'running' in str(m.phase) or 'paused' in str(m.phase):
                cluster.c.machine.stop(m, force=True, wait=True)
            cluster.c.machine.remove(m, disks='all')
        except Exception as e:
            print('  could not remove:', repr(e)[:120])

    for p in cluster.c.port.list():
        if p.name == 'stackpoint-app':
            continue
        print('port', p.name, p.port, '(dry run)' if dry else '')
        if not dry:
            try:
                cluster.c.port.release(p)
            except Exception as e:
                print('  could not release:', repr(e)[:120])

    template = stack.spec['stack']['template_point']
    for rec in snapshots.snapshots(cluster):
        print('snapshot', rec['snapshot'], '(dry run)' if dry else '')
        if not dry:
            for pid in rec['points'].values():
                try:
                    cluster.c.point.remove(pid)
                except Exception as e:
                    print('  could not remove point:', repr(e)[:120])

    for p in cluster.c.point.list():
        if p.name and p.name.startswith(template):
            continue
        if p.name in ('sp-boot',):
            continue
        print('stray point', p.name, p.id, '(dry run)' if dry else '')
        if not dry:
            try:
                cluster.c.point.remove(p)
            except Exception as e:
                print('  could not remove:', repr(e)[:120])

    for n in cluster.c.network.list():
        if n.name in ('web', stack.network):
            continue
        if n.name.startswith('spf-'):
            print('network', n.name, '(dry run)' if dry else '')
            if not dry:
                try:
                    cluster.c.network.remove(n)
                except Exception as e:
                    print('  could not remove:', repr(e)[:120])


if __name__ == '__main__':
    main()
