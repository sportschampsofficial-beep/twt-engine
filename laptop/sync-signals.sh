#!/usr/bin/env bash
# sync-signals.sh - copy the engine's signal log from your server to this Mac/Linux laptop.
#
# ONE-TIME SETUP
#   1. Edit the 3 settings below (server IP, path to your SSH key, output folder).
#   2. Test it:              bash sync-signals.sh
#   3. Make it automatic:    bash sync-signals.sh --install     (every 5 min via cron)
#      Stop automatic sync:  bash sync-signals.sh --uninstall
#
# Result: $OUT_DIR/signals.txt (readable report) and signals.csv (open in Excel/Numbers).
# The copy only updates while the laptop is on; the server keeps recording 24/7,
# so the next sync after you power on catches up with everything.
set -uo pipefail

# ============================ EDIT THESE ===================================
SERVER_IP="YOUR.PUBLIC.IP"                           # Oracle server public IP
KEY_PATH="$HOME/Downloads/ssh-key-2026-12-08.key"    # the private key Oracle gave you
OUT_DIR="$HOME/twt-signals"                          # (not ~/Documents: macOS blocks cron there)
# ===========================================================================
REMOTE_USER="ubuntu"
REMOTE_DIR="twt-engine/data"
EVERY_MINUTES=5

SCRIPT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
CRON_TAG="# twt-engine-signal-sync"

log() {
  mkdir -p "$OUT_DIR"
  local line
  line="$(date '+%Y-%m-%d %H:%M:%S')  $*"
  echo "$line" >> "$OUT_DIR/sync.log"
  echo "$line"
}

case "${1:-}" in
  --uninstall)
    crontab -l 2>/dev/null | grep -v "$CRON_TAG" | crontab -
    echo "Automatic sync removed."
    exit 0 ;;
esac

if [ "$SERVER_IP" = "YOUR.PUBLIC.IP" ]; then
  echo "Please edit SERVER_IP (and KEY_PATH) at the top of $SCRIPT_PATH first."; exit 1
fi
if [ ! -f "$KEY_PATH" ]; then
  echo "SSH key not found: $KEY_PATH - fix KEY_PATH at the top of the script."; exit 1
fi
chmod 600 "$KEY_PATH" 2>/dev/null || true   # ssh refuses keys readable by others

if [ "${1:-}" = "--install" ]; then
  entry="*/$EVERY_MINUTES * * * * /bin/bash \"$SCRIPT_PATH\" >/dev/null 2>&1 $CRON_TAG"
  { crontab -l 2>/dev/null | grep -v "$CRON_TAG"; echo "$entry"; } | crontab -
  echo "Automatic sync installed: every $EVERY_MINUTES min -> $OUT_DIR"
  # fall through and do a first sync right now
fi

# ------------------------------- sync ---------------------------------------
mkdir -p "$OUT_DIR/.incoming"
ok=1
for name in signals.txt signals.csv; do
  if scp -q -i "$KEY_PATH" -o BatchMode=yes -o ConnectTimeout=20 \
       -o StrictHostKeyChecking=accept-new \
       "$REMOTE_USER@$SERVER_IP:$REMOTE_DIR/$name" "$OUT_DIR/.incoming/$name" 2>/dev/null; then
    # Replace only after a complete download, so the file is never half-written.
    mv -f "$OUT_DIR/.incoming/$name" "$OUT_DIR/$name"
  else
    ok=0
    log "FAILED to download $name (server off, wrong IP/key, or no signals yet)"
  fi
done
rmdir "$OUT_DIR/.incoming" 2>/dev/null || true
[ "$ok" = 1 ] && log "Synced -> $OUT_DIR/signals.txt"
exit $(( 1 - ok ))
