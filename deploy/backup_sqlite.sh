#!/usr/bin/env bash
set -euo pipefail

# Safe online SQLite WAL backup script using SQLite's native `.backup` API.
# NEVER use `cp` on a live SQLite WAL database, as it can produce corrupted backups.
#
# Configuration via environment variables (or optional positional args):
#   DB_PATH        Path to SQLite database (default: ./data/jushuitan_assistant.db)
#   BACKUP_DIR     Directory to store backups (default: ./data/backups)
#   RETENTION_DAYS Number of days to keep old backups; 0 disables cleanup (default: 14)
#   COMPRESS       Compress backup with gzip: true|false (default: true)
#
# Example (host cron):
#   0 3 * * * cd /opt/jushuitan-assistant-backend && ./deploy/backup_sqlite.sh
# Example (inside running container):
#   docker compose exec -T backend /app/deploy/backup_sqlite.sh /app/data/jushuitan_assistant.db /app/data/backups

umask 077

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    sed -n '4,16p' "$0" | sed 's/^# \{0,1\}//'
    exit 0
fi

DB_PATH="${1:-${DB_PATH:-./data/jushuitan_assistant.db}}"
BACKUP_DIR="${2:-${BACKUP_DIR:-./data/backups}}"
RETENTION_DAYS="${3:-${RETENTION_DAYS:-14}}"
COMPRESS="${COMPRESS:-true}"

if ! command -v sqlite3 >/dev/null 2>&1; then
    echo "ERROR: 'sqlite3' CLI is required for safe online WAL backups." >&2
    exit 1
fi

if [[ ! -f "${DB_PATH}" ]]; then
    echo "ERROR: SQLite database file not found: ${DB_PATH}" >&2
    exit 1
fi

if [[ ! "${RETENTION_DAYS}" =~ ^[0-9]+$ ]]; then
    echo "ERROR: RETENTION_DAYS must be a non-negative integer, got: ${RETENTION_DAYS}" >&2
    exit 1
fi

if [[ "${COMPRESS}" != "true" && "${COMPRESS}" != "false" ]]; then
    echo "ERROR: COMPRESS must be 'true' or 'false', got: ${COMPRESS}" >&2
    exit 1
fi

mkdir -p "${BACKUP_DIR}"

TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_FILE="${BACKUP_DIR}/jushuitan_assistant_${TIMESTAMP}.db"

if [[ "${BACKUP_FILE}" == *"'"* ]]; then
    echo "ERROR: BACKUP_DIR must not contain single quotes: ${BACKUP_DIR}" >&2
    exit 1
fi

echo "[backup] Backing up ${DB_PATH} -> ${BACKUP_FILE}"
sqlite3 -cmd ".timeout 5000" "${DB_PATH}" ".backup '${BACKUP_FILE}'"

INTEGRITY="$(sqlite3 "${BACKUP_FILE}" "PRAGMA quick_check;")"
if [[ "${INTEGRITY}" != "ok" ]]; then
    echo "ERROR: Backup integrity check failed: ${INTEGRITY}" >&2
    rm -f "${BACKUP_FILE}"
    exit 1
fi

FINAL_FILE="${BACKUP_FILE}"
if [[ "${COMPRESS}" == "true" ]]; then
    if ! command -v gzip >/dev/null 2>&1; then
        echo "ERROR: COMPRESS=true but 'gzip' is not installed." >&2
        exit 1
    fi
    gzip -f "${BACKUP_FILE}"
    FINAL_FILE="${BACKUP_FILE}.gz"
fi

echo "[backup] Backup complete: ${FINAL_FILE}"

if [[ "${RETENTION_DAYS}" -gt 0 ]]; then
    DELETED_COUNT="$(find "${BACKUP_DIR}" -maxdepth 1 -type f \
        \( -name "jushuitan_assistant_*.db" -o -name "jushuitan_assistant_*.db.gz" \) \
        -mtime +"${RETENTION_DAYS}" -print -delete | wc -l | tr -d ' ')"
    echo "[backup] Retention cleanup (>${RETENTION_DAYS} days): removed ${DELETED_COUNT} file(s)."
fi
