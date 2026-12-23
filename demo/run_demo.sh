#!/bin/sh
# The demo, as it is run for the recording. Real commands, real cluster, no
# edits: everything printed here comes from the stack on virtax-hackathon.
set -eu
cd "$(dirname "$0")/.."

URL=$(./sp status | python3 -c 'import json,sys; print(json.load(sys.stdin)["url"])')

printf '\n\033[1mStack Point\033[0m: a consistent point of a whole running stack, forked in seconds\n'
printf 'The stack is an app, Postgres and Redis on three virtax machines.\n\n'
./sp status | python3 -c '
import json,sys
d=json.load(sys.stdin)
for role, m in d["members"].items():
    print("  %-6s %s  %s" % (role, m["machine"], m["address"]))
print("  url    %s" % d["url"])
print("  live   %s units acknowledged, %s rows, %s counted" % (d["stats"]["acked"], d["stats"]["pg_count"], d["stats"]["redis_count"]))
'
sleep 2

printf '\n\033[1m1. A write stream, then a capture\033[0m\n'
python3 tools/load.py "$URL" 40 0.01 >/tmp/load.out 2>&1 &
LOADPID=$!
sleep 3
./sp capture --name before-migration
kill $LOADPID 2>/dev/null || true
cat /tmp/load.out | sed 's/^/  load: /'
sleep 4

printf '\n\033[1m2. Fork it\033[0m\n'
./sp fork before-migration --name try-migration >/tmp/fork.json
python3 -c '
import json,sys
d=json.load(open("/tmp/fork.json"))
print("  three machines from one point, up in %d ms" % d["up_ms"])
for role, m in d["machines"].items():
    print("    %-6s %s" % (role, m))
print("  the fork answers at %s" % d["url"])
print("  barrier was %s acknowledged, %s rows, %s counted" % (d["barrier"]["acked"], d["barrier"]["pg_count"], d["barrier"]["redis_count"]))
'
sleep 4

printf '\n\033[1m3. The fork is a copy, not a restart, and it is its own stack\033[0m\n'
FORK=$(python3 -c 'import json; print(json.load(open("/tmp/fork.json"))["url"])')
SHOW='import json,sys; d=json.load(sys.stdin); print("%s acknowledged, %s rows, %s counted" % (d["acked"], d["pg_count"], d["redis_count"]))'
printf '  the fork, before:    '; curl -s "$FORK/stats" | python3 -c "$SHOW"
printf '  the original, before:' ; curl -s "$URL/stats" | python3 -c "$SHOW"
for i in 1 2 3 4 5; do curl -s -XPOST "$FORK/work" >/dev/null; done
printf '  five writes to the fork.\n'
printf '  the fork, after:     '; curl -s "$FORK/stats" | python3 -c "$SHOW"
printf '  the original, after: '; curl -s "$URL/stats" | python3 -c "$SHOW" 
sleep 3

printf '\n\033[1m4. The control: the same capture without the fence\033[0m\n'
printf '   Postgres first, the app last, waiting for each point as the virtax docs say to.\n'
python3 tools/load.py "$URL" 40 0.01 >/tmp/load2.out 2>&1 &
LOADPID=$!
sleep 3
./sp capture --name naive-control --no-fence --order pg,redis,app --step
kill $LOADPID 2>/dev/null || true
./sp fork naive-control --name naive-fork --no-wait >/dev/null
sleep 5
./sp check naive-fork || true
sleep 3

printf '\n\033[1m5. Clean up the copies\033[0m\n'
./sp rm try-migration
./sp rm naive-fork
./sp rm before-migration --snapshot
./sp rm naive-control --snapshot
./sp forks
printf '\nThe stack is still running, and still consistent.\n'
./sp status | python3 -c 'import json,sys; d=json.load(sys.stdin); s=d["stats"]; print("  %s acknowledged, %s rows, %s counted, consistent %s" % (s["acked"], s["pg_count"], s["redis_count"], s["consistent"]))'
