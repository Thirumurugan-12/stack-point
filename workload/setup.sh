#!/bin/sh
# Runs once inside a fresh machine, before it becomes the template every member
# of the stack is made from: Postgres, Redis, the app's libraries, and the
# schema the workload writes to.
set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq postgresql redis-server procps curl ca-certificates >/dev/null
# The libraries have to be there and usable, not merely installed: a wheel
# that lands half-written still leaves the package importable and empty, so
# check that the module has what the app calls, and install again until it does.
for attempt in 1 2 3; do
    python3 -c 'import psycopg, redis; assert callable(psycopg.connect)' 2>/dev/null && break
    python3 -m pip install --quiet --force-reinstall --break-system-packages 'psycopg[binary]' redis
done
if ! python3 -c 'import psycopg, redis; assert callable(psycopg.connect)' 2>/dev/null; then
    echo "the python libraries did not install properly" >&2
    exit 1
fi
echo "python libs ok"
PGVER=$(ls /usr/lib/postgresql | head -1)
PGDIR=/var/lib/postgresql/data
echo "postgres $PGVER"
mkdir -p /opt/stackpoint /var/run/postgresql
chmod +x /opt/stackpoint/as_postgres.sh
rm -rf $PGDIR && mkdir -p $PGDIR && chown -R postgres:postgres /var/lib/postgresql /var/run/postgresql
/opt/stackpoint/as_postgres.sh /usr/lib/postgresql/$PGVER/bin/initdb -D $PGDIR -U postgres --auth-local=trust --auth-host=trust >/dev/null
printf 'host all all 0.0.0.0/0 trust\nlocal all all trust\n' >> $PGDIR/pg_hba.conf
/opt/stackpoint/start_pg.sh >/tmp/pg-init.log 2>&1 &
for i in $(seq 1 60); do
    if /opt/stackpoint/as_postgres.sh /usr/lib/postgresql/$PGVER/bin/pg_isready -h /var/run/postgresql -q; then break; fi
    sleep 0.5
done
/opt/stackpoint/as_postgres.sh /usr/lib/postgresql/$PGVER/bin/psql -h /var/run/postgresql -U postgres -v ON_ERROR_STOP=1 <<SQL
CREATE ROLE stackpoint LOGIN PASSWORD 'stackpoint';
CREATE DATABASE stackpoint OWNER stackpoint;
SQL
/opt/stackpoint/as_postgres.sh /usr/lib/postgresql/$PGVER/bin/psql -h /var/run/postgresql -U stackpoint -d stackpoint -v ON_ERROR_STOP=1 <<SQL
CREATE TABLE units (id bigserial primary key, ts timestamptz not null default clock_timestamp());
SQL
/opt/stackpoint/as_postgres.sh /usr/lib/postgresql/$PGVER/bin/pg_ctl -D $PGDIR stop -m fast >/dev/null
touch /opt/stackpoint/.setup-done
echo setup-done
