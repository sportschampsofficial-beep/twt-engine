#!/usr/bin/env bash
# Pull the latest code from GitHub, reinstall requirements, restart the service.
# Run from the repository root:   bash deploy/update.sh
set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
git pull --ff-only
.venv/bin/pip install -r requirements.txt -q
.venv/bin/python -m pytest -q
sudo systemctl restart twt-engine
sleep 5
sudo systemctl --no-pager --lines=10 status twt-engine || true
