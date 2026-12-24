#!/bin/sh
set -eu
PGVER=$(ls /usr/lib/postgresql | head -1)
mkdir -p /var/run/postgresql
chown postgres:postgres /var/run/postgresql
exec /opt/stackpoint/as_postgres.sh /usr/lib/postgresql/$PGVER/bin/postgres -D /var/lib/postgresql/data -c listen_addresses='*' -c unix_socket_directories=/var/run/postgresql
