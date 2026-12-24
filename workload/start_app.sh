#!/bin/sh
export PG_DSN="${PG_DSN:-postgresql://stackpoint:stackpoint@pg:5432/stackpoint}"
export REDIS_HOST="${REDIS_HOST:-redis}"
exec python3 /opt/stackpoint/app.py
