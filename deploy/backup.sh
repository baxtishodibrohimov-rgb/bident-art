#!/usr/bin/env bash
# Kunlik zaxira: SQLite bazasi va foizlar. 14 kundan eskilari o'chiriladi.
# cron: 30 3 * * * /opt/cliniccards_hisobot/deploy/backup.sh
set -euo pipefail
DATA=/var/lib/cliniccards_hisobot
OUT=$DATA/backup
mkdir -p "$OUT"
STAMP=$(date +%F)
/opt/cliniccards_hisobot/.venv/bin/python - "$DATA/hisobot.db" "$OUT/hisobot-$STAMP.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2])
src.backup(dst); dst.close(); src.close()
PY
gzip -f "$OUT/hisobot-$STAMP.db"
[ -f "$DATA/foizlar.json" ] && cp "$DATA/foizlar.json" "$OUT/foizlar-$STAMP.json"
find "$OUT" -type f -mtime +14 -delete
