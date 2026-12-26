#!/usr/bin/env bash
set -euo pipefail

# When NAS hosts (e.g. ZSpace) start the container with `user: "0:0"` to match
# host-created bind mounts, fix ownership on /app/data and immediately drop
# privileges to the non-root `appuser` before running migrations or uvicorn.
if [[ "$(id -u)" == "0" ]]; then
  mkdir -p /app/data
  chown -R appuser:appuser /app/data
  exec gosu appuser "$0" "$@"
fi

echo "[entrypoint] Running database migrations (alembic upgrade head)..."
alembic upgrade head

echo "[entrypoint] Starting uvicorn on ${APP_HOST:-0.0.0.0}:${APP_PORT:-8000}..."
exec uvicorn app.main:app --host "${APP_HOST:-0.0.0.0}" --port "${APP_PORT:-8000}" "$@"
