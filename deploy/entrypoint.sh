#!/usr/bin/env bash
set -euo pipefail

echo "[entrypoint] Running database migrations (alembic upgrade head)..."
alembic upgrade head

echo "[entrypoint] Starting uvicorn on ${APP_HOST:-0.0.0.0}:${APP_PORT:-8000}..."
exec uvicorn app.main:app --host "${APP_HOST:-0.0.0.0}" --port "${APP_PORT:-8000}" "$@"
