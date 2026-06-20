#!/usr/bin/env bash
# deploy.sh — trigger an OTA deploy
# Usage: ./deploy.sh <git-ref>
#        ./deploy.sh --status
#        ./deploy.sh --log
#        ./deploy.sh --recover

set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$DIR/ota_deploy.py" "$@"
