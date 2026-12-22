#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_NAME="diamond-vip"
SERVICE_USER="diamondvip"

if [[ "$EUID" -ne 0 ]]; then
  echo "Run as root: sudo bash deploy/restore.sh /path/to/backup.sqlite3" >&2
  exit 1
fi
if [[ $# -ne 1 || ! -f "$1" ]]; then
  echo "Usage: sudo bash deploy/restore.sh /path/to/backup.sqlite3" >&2
  exit 1
fi

SOURCE="$(realpath "$1")"
DB_PATH="${DB_PATH:-${DIAMOND_DB_PATH:-$(if [[ -d /data ]]; then printf /data/diamond.db; else printf '%s/diamond.db' "${APP_DIR}"; fi)}}"
DB_DIR="$(dirname "${DB_PATH}")"
mkdir -p "${DB_DIR}"
chmod 0750 "${DB_DIR}"

python3 - "${SOURCE}" <<'PY'
import sqlite3, sys
path = sys.argv[1]
with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
    result = db.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise SystemExit(f"Backup rejected: integrity_check returned {result}")
print("Backup integrity verified.")
PY

WAS_ACTIVE=0
if systemctl is-active --quiet "${SERVICE_NAME}.service"; then
  WAS_ACTIVE=1
  systemctl stop "${SERVICE_NAME}.service"
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
if [[ -f "${DB_PATH}" ]]; then
  CURRENT_BACKUP="${DB_PATH}.before-restore-${STAMP}"
  cp -a "${DB_PATH}" "${CURRENT_BACKUP}"
  echo "Previous database preserved at ${CURRENT_BACKUP}"
fi

TMP_DB="${DB_PATH}.restore-${STAMP}"
cp -- "${SOURCE}" "${TMP_DB}"
python3 - "${TMP_DB}" <<'PY'
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    result = db.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise SystemExit(f"Restored copy failed integrity_check: {result}")
PY
if id "${SERVICE_USER}" >/dev/null 2>&1; then
  chown "${SERVICE_USER}":"${SERVICE_USER}" "${TMP_DB}"
fi
chmod 0600 "${TMP_DB}"
mv -f -- "${TMP_DB}" "${DB_PATH}"

if [[ "${WAS_ACTIVE}" -eq 1 ]]; then
  systemctl start "${SERVICE_NAME}.service"
fi
echo "Restore completed. Existing database was preserved when present."
