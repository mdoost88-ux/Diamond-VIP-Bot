#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_DIR="${DIAMOND_BACKUP_DIR:-/var/backups/diamond-vip}"

DB_PATH="${DB_PATH:-${DIAMOND_DB_PATH:-$(if [[ -d /data ]]; then printf /data/diamond.db; else printf '%s/diamond.db' "${APP_DIR}"; fi)}}"

if [[ ! -f "${DB_PATH}" ]]; then
  echo "Database not found at ${DB_PATH}; nothing was backed up." >&2
  exit 1
fi

mkdir -p "${BACKUP_DIR}"
chmod 0700 "${BACKUP_DIR}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DEST="${1:-${BACKUP_DIR}/diamond-${STAMP}.sqlite3}"

if [[ -e "${DEST}" ]]; then
  echo "Refusing to overwrite existing backup: ${DEST}" >&2
  exit 1
fi

export DB_PATH DEST
python3 - <<'PY'
import os, sqlite3, sys
src = os.environ["DB_PATH"]
dst = os.environ["DEST"]
try:
    with sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30) as source:
        with sqlite3.connect(dst, timeout=30) as target:
            source.backup(target)
            result = target.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise RuntimeError(f"SQLite integrity_check failed: {result}")
except Exception:
    try:
        os.unlink(dst)
    except FileNotFoundError:
        pass
    raise
print(dst)
PY
chmod 0600 "${DEST}"
echo "Backup verified."
