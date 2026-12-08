#!/usr/bin/env bash
# One-command installer for an Ubuntu/Debian server (e.g. Oracle Cloud Always Free).
# Run from the repository root:   bash deploy/install.sh
# Safe to re-run: it updates the venv and the service in place.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-$USER}"
SERVICE=twt-engine
cd "$REPO_DIR"

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

say "Installing system packages (python3, venv, git)"
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip git

# The engine needs Python 3.11+ (Ubuntu 24.04 ships 3.12; 22.04 ships 3.10).
PY=python3
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  say "System Python is older than 3.11 – installing python3.12"
  sudo apt-get install -y software-properties-common
  sudo add-apt-repository -y ppa:deadsnakes/ppa
  sudo apt-get update -y
  sudo apt-get install -y python3.12 python3.12-venv
  PY=python3.12
fi
echo "Using $($PY --version)"

say "Creating virtualenv and installing requirements"
if [ ! -x .venv/bin/python ] || ! .venv/bin/python -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  rm -rf .venv
  "$PY" -m venv .venv
fi
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -r requirements.txt -q

say "Running the test suite"
.venv/bin/python -m pytest -q

mkdir -p data
if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  echo "Created .env from .env.example"
fi

say "Installing systemd service '$SERVICE'"
sed -e "s|__USER__|$RUN_USER|g" -e "s|__DIR__|$REPO_DIR|g" deploy/twt-engine.service \
  | sudo tee /etc/systemd/system/$SERVICE.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE" >/dev/null

# Only start once real cookies are present (the example value starts with burner_one).
if grep -qE '^TWITTER_ACCOUNTS=.+' .env && ! grep -q '^TWITTER_ACCOUNTS=burner_one' .env; then
  sudo systemctl restart "$SERVICE"
  sleep 5
  sudo systemctl --no-pager --lines=15 status "$SERVICE" || true
  say "Done. Live logs:  journalctl -u $SERVICE -f"
else
  say "Almost done!"
  echo "1. Edit your secrets:      nano $REPO_DIR/.env"
  echo "   (TWITTER_ACCOUNTS, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)"
  echo "2. Start the engine:       sudo systemctl restart $SERVICE"
  echo "3. Watch the logs:         journalctl -u $SERVICE -f"
  echo "The service is enabled, so it will also start automatically after every reboot."
fi
