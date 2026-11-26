#!/usr/bin/env bash
# tradeagent journal yedeği: çalışan ajanı durdurmadan tutarlı bir kopya alır (SQLite backup API),
# son 14 günün yedeklerini tutar. tradeagent-backup.timer her gün çalıştırır; elle:
#   sudo systemctl start tradeagent-backup
# Yedekler: /opt/tradeagent/backups/journal-YYYY-MM-DD_HHMMSS.sqlite
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/tradeagent/app}"
BACKUP_DIR="${BACKUP_DIR:-/opt/tradeagent/backups}"
KEEP_DAYS="${KEEP_DAYS:-14}"
JOURNAL="${JOURNAL:-$APP_DIR/data/journal.sqlite}"
PYTHON="${PYTHON:-/opt/tradeagent/venv/bin/python}"
if [[ ! -x "$PYTHON" ]] && ! command -v "$PYTHON" >/dev/null 2>&1; then
    PYTHON=python3
fi

if [[ ! -f "$JOURNAL" ]]; then
    echo "Yedeklenecek journal yok: $JOURNAL (ajan henüz işlem kaydetmemiş olabilir)."
    exit 0
fi

mkdir -p "$BACKUP_DIR"
stamp="$(date +%Y-%m-%d_%H%M%S)"
target="$BACKUP_DIR/journal-$stamp.sqlite"
partial="$target.partial"

# sqlite3's online backup copies a consistent snapshot even while watch/panel are writing.
"$PYTHON" - "$JOURNAL" "$partial" <<'PY'
import sqlite3
import sys

source = sqlite3.connect(sys.argv[1], timeout=30)
target = sqlite3.connect(sys.argv[2])
try:
    source.backup(target)
    status = target.execute("PRAGMA quick_check").fetchone()[0]
    if status != "ok":
        raise SystemExit(f"yedek bozuk: {status}")
finally:
    target.close()
    source.close()
PY
mv -f "$partial" "$target"
echo "Yedek alındı: $target"

# Keep the last KEEP_DAYS days: -mtime +N matches files older than N+1 whole days.
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'journal-*.sqlite' -mtime +"$((KEEP_DAYS - 1))" -print -delete \
    | sed 's/^/Eski yedek silindi: /'
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'journal-*.sqlite.partial' -mmin +60 -delete
