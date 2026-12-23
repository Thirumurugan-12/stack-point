#!/bin/sh
# Run a command as the postgres user, whichever tool this image has.
if command -v runuser >/dev/null 2>&1; then
    exec runuser -u postgres -- "$@"
elif command -v setpriv >/dev/null 2>&1; then
    exec setpriv --reuid=postgres --regid=postgres --init-groups "$@"
fi
exec su postgres -c "$*"
