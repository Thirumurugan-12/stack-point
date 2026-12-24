#!/bin/sh
# Reproduce the loss, from a clean clone.
#
# This is the same capture the virtax docs describe for forking a running
# machine, applied to three machines: no fence, Postgres first and the app last,
# waiting for each point before starting the next. Then the point set is forked
# and the copy is asked what it holds. The number it prints is how many writes
# the original app had already acknowledged that the copy does not have.
#
# What you need:
#   - python3 and the virtax package:   pip install virtax
#   - a virtax cluster whose control API this machine can reach
#   - VIRTAX_API (the control API address) and VIRTAX_API_KEY, as in `sp`'s own
#     docs; on the cluster host they come from ~/virtax-cluster/.virtax-state/
#   - a couple of minutes the first time, because the stack is built then
#
# The first run builds the stack. Later runs reuse it.
set -e
cd "$(dirname "$0")"

if [ -z "$VIRTAX_API" ]; then
  echo "set VIRTAX_API to the cluster's control API (and VIRTAX_API_KEY), then run this again" >&2
  exit 1
fi

if [ ! -f .sp-token ]; then
  echo "== no stack here yet: building it (a few minutes, once)"
  ./sp up --rebuild > /tmp/reproduce-up.log 2>&1 || { tail -20 /tmp/reproduce-up.log; exit 1; }
else
  echo "== stack"
  ./sp up > /tmp/reproduce-up.log 2>&1 || { tail -20 /tmp/reproduce-up.log; exit 1; }
fi

URL=$(./sp status | python3 -c 'import sys,json;print(json.load(sys.stdin)["url"])')
echo "   stack at $URL"

echo "== write stream, one unit per request, for 20 seconds"
python3 tools/load.py "$URL" 20 0.016 > /tmp/reproduce-load.log 2>&1 &
LOAD=$!
sleep 4

TAG="repro-$$"
echo "== capture with no fence, the docs' order, waiting for each point"
CAP=$(./sp capture --no-fence --step --order pg,redis,app --name "$TAG")
SNAP=$(printf '%s' "$CAP" | python3 -c 'import sys,json;print(json.load(sys.stdin)["snapshot"])')

echo "== fork it"
./sp fork "$SNAP" --name "$TAG-fork" > /tmp/reproduce-fork.log 2>&1 || { tail -20 /tmp/reproduce-fork.log; exit 1; }

echo "== what the copy holds"
./sp check "$TAG-fork" --json > /tmp/reproduce-check.json
python3 - "$SNAP" <<'PY'
import json, sys
snap = sys.argv[1]
chk = json.load(open('/tmp/reproduce-check.json'))
acked, pg, redis = chk.get('acked'), chk.get('pg_count'), chk.get('redis_count')
lost = None if None in (acked, pg, redis) else acked - pg
print()
print('snapshot %s' % snap)
print('  the app had acknowledged %s units' % acked)
print('  the copy has %s rows in Postgres and %s counted in Redis' % (pg, redis))
if lost is None:
    print('  could not read the copy; see /tmp/reproduce-check.json')
elif lost > 0:
    print('  %d rows the app had acknowledged are missing from the copy' % lost)
    if pg > acked:
        print('  %d rows are in the copy that the app never acknowledged' % (pg - acked))
    print('  the copy reports consistent=%s' % chk.get('consistent'))
elif lost < 0:
    print('  the copy is %d rows ahead of what the app acknowledged' % (-lost))
    print('  the copy reports consistent=%s' % chk.get('consistent'))
else:
    print('  this run caught no unit in the window; run it again, the write stream')
    print('  makes it likely but not certain')
PY

echo "== cleaning up"
./sp rm "$TAG-fork" > /dev/null 2>&1 || true
./sp rm "$SNAP" --snapshot > /dev/null 2>&1 || true
kill "$LOAD" 2>/dev/null || true
echo "done"
