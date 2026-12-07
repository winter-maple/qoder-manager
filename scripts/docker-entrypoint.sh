#!/bin/sh
set -eu

# Align ownership of writable data directories only when started as root
# (e.g. fresh Docker host bind mounts ./accounts, ./logs created as root:root),
# then drop privileges to appuser (UID 1000) via exec so PID 1 stays Python
# and receives SIGTERM cleanly. Application code under /app remains root-owned.
if [ "$(id -u)" = "0" ]; then
    for d in /app/accounts /app/logs /app/logs/usage /app/backups; do
        mkdir -p "$d"
        chown -R appuser:appuser "$d"
    done
    if [ -d /app/umid ]; then
        chown -R appuser:appuser /app/umid 2>/dev/null || true
    fi
    exec su-exec appuser "$@"
fi

exec "$@"
