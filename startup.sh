#!/bin/sh
set -eu

: "${STORE_PATH:=/home/sage-pilot/studio.sqlite3}"
export STORE_PATH
mkdir -p "$(dirname "$STORE_PATH")"

exec gunicorn --bind "0.0.0.0:${PORT:-8000}" \
    --worker-class gthread --workers 1 --threads 8 --timeout 300 'app:create_app()'
