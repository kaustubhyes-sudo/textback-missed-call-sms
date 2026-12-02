#!/bin/sh
set -e

export DATA_DIR="${DATA_DIR:-/tmp/textback-data}"
DB_PATH="$DATA_DIR/textback.sqlite3"
mkdir -p "$DATA_DIR"

if [ -n "$GCS_REPLICA_BUCKET" ]; then
    case "$GCS_REPLICA_BUCKET" in
        *[!a-z0-9._-]*)
            echo "[Entrypoint] ERROR: Invalid GCS_REPLICA_BUCKET value (check for whitespace or missing comma in --set-env-vars)." >&2
            exit 1
            ;;
    esac
    if [ "${#GCS_REPLICA_BUCKET}" -lt 3 ]; then
        echo "[Entrypoint] ERROR: GCS_REPLICA_BUCKET name is too short." >&2
        exit 1
    fi
fi

if [ -n "$GCS_REPLICA_BUCKET" ] && [ -f /etc/litestream.yml ] && command -v litestream >/dev/null 2>&1; then
    echo "[Entrypoint] Restoring database using Litestream if replica exists..."
    if restore_out="$(litestream restore -if-replica-exists -if-db-not-exists -config /etc/litestream.yml "$DB_PATH" 2>&1)"; then
        if [ -n "$restore_out" ]; then
            echo "$restore_out"
        fi
    else
        rc=$?
        echo "[Entrypoint] ERROR: Litestream restore failed (exit $rc): $restore_out" >&2
        exit "$rc"
    fi
    if [ -f "$DB_PATH" ]; then
        echo "[Entrypoint] Litestream cold-start restore SUCCESS: $(ls -l "$DB_PATH")"
    else
        echo "[Entrypoint] No existing replica found in GCS; starting with fresh database."
    fi
    echo "[Entrypoint] Starting Litestream replicate process..."
    exec litestream replicate -config /etc/litestream.yml -exec "uvicorn app:app --host 0.0.0.0 --port ${PORT:-8080}"
else
    echo "[Entrypoint] Starting uvicorn directly..."
    exec uvicorn app:app --host 0.0.0.0 --port "${PORT:-8080}"
fi
