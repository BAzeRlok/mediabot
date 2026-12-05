#!/usr/bin/env bash
set -euo pipefail

cd "${MEDIABOT_INSTALL_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
docker compose ps
docker compose exec -T mediabot python -m agentarr_bot --probe "$@"
