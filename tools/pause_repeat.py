#!/usr/bin/env python3
"""How often pause-and-capture comes back torn, on the same stack and workload.

Pause every member where it stands, capture the paused machines, resume, fork
the point set and ask the copy what it holds. One line per run; the last line is
the count. Run it with the write stream going, which is what makes the question
interesting:

    python3 tools/pause_repeat.py 6
"""
import json
import subprocess
import sys
import time

REPO = __file__.rsplit('/tools/', 1)[0]
RUNS = int(sys.argv[1]) if len(sys.argv) > 1 else 6


def sp(*args):
    out = subprocess.run([sys.executable, './sp'] + list(args),
                         cwd=REPO, capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit('sp %s failed:\n%s\n%s' % (' '.join(args), out.stdout[-500:], out.stderr[-500:]))
    return json.loads(out.stdout)


def main():
    torn = 0
    rows = []
    for i in range(RUNS):
        tag = 'pauser-%s-%02d' % (time.strftime('%H%M%S', time.gmtime()), i)
        cap = sp('capture', '--name', tag, '--pause')
        fork = tag + '-fork'
        sp('fork', cap['snapshot'], '--name', fork)
        chk = sp('check', fork, '--json')
        a, p, r = chk.get('acked'), chk.get('pg_count'), chk.get('redis_count')
        ok = bool(chk.get('consistent'))
        torn += 0 if ok else 1
        row = {'run': i + 1, 'acked': a, 'pg': p, 'redis': r, 'consistent': ok,
               'pause_spread_ms': cap.get('pause_spread_ms'),
               'capture_ms': cap.get('capture_ms'),
               'acked_minus_pg': None if None in (a, p) else a - p}
        rows.append(row)
        print('run %d: acked %s pg %s redis %s spread %s ms -> %s' % (
            i + 1, a, p, r, row['pause_spread_ms'], 'agrees' if ok else 'TORN'),
            flush=True)
        for target, snap in ((fork, False), (cap['snapshot'], True)):
            try:
                sp('rm', target, *(['--snapshot'] if snap else []))
            except SystemExit as e:
                print('  cleanup: %s' % str(e)[:120], flush=True)
    print('\n%d of %d pause-and-capture runs came back torn' % (torn, RUNS))
    print('JSON: ' + json.dumps(rows))


if __name__ == '__main__':
    main()
