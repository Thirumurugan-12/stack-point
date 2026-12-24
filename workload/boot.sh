#!/bin/sh
# What every member of the stack runs. The role comes from the machine's own
# name, which virtax sets for each machine and each fork of a point, so one
# template serves the whole stack and every fork of it.
H=$(hostname)
ROLE="${H##*-}"
echo "boot: host=$H role=$ROLE"
case "$ROLE" in
    pg)    exec /opt/stackpoint/start_pg.sh ;;
    redis) exec /opt/stackpoint/start_redis.sh ;;
    app)   exec /opt/stackpoint/start_app.sh ;;
    *)     echo "boot: unknown role, idling"; exec sleep infinity ;;
esac
