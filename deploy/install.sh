#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_NAME="diamond-vip"
SERVICE_USER="diamondvip"
ENV_DIR="/etc/diamond-vip"
ENV_FILE="${ENV_DIR}/diamond-vip.env"
UNIT_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

if [[ "$EUID" -ne 0 ]]; then
  echo "Run as root: sudo bash deploy/install.sh" >&2
  exit 1
fi

if [[ ! -f "${APP_DIR}/main.py" || ! -f "${APP_DIR}/requirements.txt" ]]; then
  echo "main.py or requirements.txt not found in ${APP_DIR}; no changes made." >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required. Install Python 3.10+ and retry." >&2
  exit 1
fi

PYTHON_VERSION="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
if python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)'; then
  :
else
  echo "Python 3.10+ is required; found ${PYTHON_VERSION}." >&2
  exit 1
fi

if ! id "${SERVICE_USER}" >/dev/null 2>&1; then
  useradd --system --home-dir "${APP_DIR}" --shell /usr/sbin/nologin "${SERVICE_USER}"
fi

install -d -m 0750 -o root -g "${SERVICE_USER}" "${ENV_DIR}"
if [[ ! -f "${ENV_FILE}" ]]; then
  install -m 0640 -o root -g "${SERVICE_USER}" "${APP_DIR}/.env.example" "${ENV_FILE}"
  echo "Created ${ENV_FILE}. Add BOT_TOKEN, ADMIN_ID and VIP_CHANNEL_ID before starting the service."
else
  echo "Existing environment file preserved: ${ENV_FILE}"
fi

python3 -m venv "${APP_DIR}/venv"
"${APP_DIR}/venv/bin/python" -m pip install --upgrade pip
"${APP_DIR}/venv/bin/pip" install -r "${APP_DIR}/requirements.txt"

install -m 0644 "${APP_DIR}/deploy/diamond-vip.service" "${UNIT_FILE}"
chown -R "${SERVICE_USER}":"${SERVICE_USER}" "${APP_DIR}"
chmod 0750 "${APP_DIR}"
chmod 0640 "${ENV_FILE}"

systemctl daemon-reload
systemctl enable diamond-vip.service

echo
echo "Installation prepared. The bot was NOT started."
echo "1) Edit ${ENV_FILE} securely and fill the required values."
echo "2) Then run: sudo systemctl start diamond-vip"
echo "3) Check: sudo systemctl status diamond-vip"
