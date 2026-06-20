#!/usr/bin/env bash
# install.sh — one-time setup for neo-ota-deploy
# Run once: bash install.sh
# Safe to re-run (idempotent).

set -euo pipefail
OTA_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SMARTHOME_DIR="$HOME/smarthome"

echo "[install] OTA dir: $OTA_DIR"
echo "[install] Source repo: $SMARTHOME_DIR"

# 1. Create slots directory
mkdir -p "$OTA_DIR/slots"

# 2. Clone smarthome into slot-a and slot-b (local clone — no network needed for rollback)
if [ ! -d "$OTA_DIR/slots/a/.git" ]; then
    echo "[install] Cloning into slots/a ..."
    git clone "$SMARTHOME_DIR" "$OTA_DIR/slots/a"
    # Also add the GitHub remote so we can fetch new commits
    git -C "$OTA_DIR/slots/a" remote set-url origin git@github.com:anadivatsa/smarthome.git
else
    echo "[install] slots/a already exists, skipping clone."
fi

if [ ! -d "$OTA_DIR/slots/b/.git" ]; then
    echo "[install] Cloning into slots/b ..."
    git clone "$SMARTHOME_DIR" "$OTA_DIR/slots/b"
    git -C "$OTA_DIR/slots/b" remote set-url origin git@github.com:anadivatsa/smarthome.git
else
    echo "[install] slots/b already exists, skipping clone."
fi

# 3. Create initial current symlink pointing at slot-a
if [ ! -L "$OTA_DIR/current" ]; then
    echo "[install] Creating current → slots/a symlink ..."
    ln -s "$OTA_DIR/slots/a" "$OTA_DIR/current"
else
    echo "[install] current symlink already exists: $(readlink "$OTA_DIR/current")"
fi

# 4. Write initial idle state
if [ ! -f "$OTA_DIR/state.json" ]; then
    echo '{"phase": "idle"}' > "$OTA_DIR/state.json"
fi

# 5. Install systemd services
echo "[install] Installing hub-test.service ..."
sudo cp "$OTA_DIR/hub-test.service"    /etc/systemd/system/hub-test.service
echo "[install] Installing ota-recover.service ..."
sudo cp "$OTA_DIR/ota-recover.service" /etc/systemd/system/ota-recover.service
sudo systemctl daemon-reload

# 6. Enable and start services
sudo systemctl enable ota-recover.service
sudo systemctl enable hub-test.service
sudo systemctl start  hub-test.service

echo ""
echo "[install] Done. Waiting 5s for hub-test to come up ..."
sleep 5
sudo systemctl status hub-test.service --no-pager | head -8

echo ""
echo "[install] hub-test /api/info:"
curl -s "http://127.0.0.1:5099/api/info" | python3 -m json.tool 2>/dev/null || echo "(not yet responding)"
echo ""
echo "[install] All done. Run: ./deploy.sh master"
