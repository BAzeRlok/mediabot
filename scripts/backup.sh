#!/usr/bin/env bash
set -euo pipefail

dir="${MEDIABOT_INSTALL_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
dir="$(cd "$dir" && pwd)"
umask 077
mkdir -p "$dir/backups"
backup="$(mktemp "$dir/backups/bot-$(date +%Y%m%d-%H%M%S)-XXXXXXXX.sqlite3")"
python3 - "$dir/data/bot.sqlite3" "$backup" <<'PY'
import sqlite3
import sys
from pathlib import Path

source, target = map(Path, sys.argv[1:])
try:
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as db, sqlite3.connect(target) as copy:
        db.backup(copy)
        if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("SQLite integrity check failed")
except BaseException:
    target.unlink(missing_ok=True)
    raise
print(target)
PY
