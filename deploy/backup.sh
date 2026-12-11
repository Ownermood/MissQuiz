#!/usr/bin/env bash
# Daily MongoDB backup for the bot's database. Keeps the last 7 days.
#   sudo bash /opt/miss-quiz/deploy/backup.sh          # one backup now
# Daily at 03:30 (server time), as root:
#   echo '30 3 * * * root bash /opt/miss-quiz/deploy/backup.sh >/dev/null 2>&1' > /etc/cron.d/miss-quiz-backup
# Restore one day:
#   mongorestore --uri "$MONGODB_URL" --gzip --archive=/var/backups/miss-quiz/quiz_bot-YYYY-MM-DD.gz --drop
# Needs mongodump (package mongodb-database-tools). Reads MONGODB_URL / MONGODB_DB
# from /opt/miss-quiz/.env when present; the URL is never printed.
set -euo pipefail
APP_DIR="/opt/miss-quiz"; OUT="/var/backups/miss-quiz"; KEEP_DAYS=7

if [[ -f "$APP_DIR/.env" ]]; then
    MONGODB_URL="${MONGODB_URL:-$(grep -E '^MONGODB_URL=' "$APP_DIR/.env" | tail -1 | cut -d= -f2- | tr -d '"'"'"'')}"
    MONGODB_DB="${MONGODB_DB:-$(grep -E '^MONGODB_DB=' "$APP_DIR/.env" | tail -1 | cut -d= -f2- | tr -d '"'"'"'')}"
fi
MONGODB_URL="${MONGODB_URL:-mongodb://127.0.0.1:27017}"
MONGODB_DB="${MONGODB_DB:-quiz_bot}"

command -v mongodump >/dev/null || { echo "mongodump not found: apt install mongodb-database-tools"; exit 1; }
mkdir -p "$OUT"; chmod 700 "$OUT"
FILE="$OUT/${MONGODB_DB}-$(date +%F).gz"
mongodump --uri "$MONGODB_URL" --db "$MONGODB_DB" --gzip --archive="$FILE" --quiet
chmod 600 "$FILE"
find "$OUT" -name "${MONGODB_DB}-*.gz" -mtime +"$KEEP_DAYS" -delete
echo "Backup saved: $FILE ($(du -h "$FILE" | cut -f1))"
