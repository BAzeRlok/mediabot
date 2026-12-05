#!/usr/bin/env bash
set -euo pipefail

src="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
target="${MEDIABOT_INSTALL_DIR:-$src}"
umask 077
mkdir -p "$target/data"
target="$(cd "$target" && pwd -P)"
chmod 0700 "$target/data"

if [[ "$src" != "$target" ]]; then
    cp "$src/docker-compose.yaml" "$target/docker-compose.yaml"
fi
cd "$target"
python3 "$src/scripts/bootstrap_env.py" "$target" --template "$src/.env.example"
export MEDIABOT_BUILD_CONTEXT="$src"
docker compose config --quiet
docker compose up -d --build --wait --wait-timeout 120
