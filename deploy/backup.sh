#!/bin/sh
# Daily backup of PayDay's database (invoices, files, reminders) and its key, kept for 14 days in ~/payday-backups.
# With BACKUP_REMOTE set in deploy/.env (an rclone remote), new backups are also copied off the server and kept there 30 days.
# Run it from cron, for example:  15 3 * * * /home/ubuntu/payday/deploy/backup.sh >> /home/ubuntu/payday-backup.log 2>&1
set -eu
cd "$(dirname "$0")"
BACKUP_REMOTE=$(grep -E '^BACKUP_REMOTE=' .env | cut -d= -f2- || true)
out="$HOME/payday-backups"
mkdir -p "$out"
day=$(date +%F)

docker compose exec -T payday python app.py backup /data/backup-latest.db
docker compose cp payday:/data/backup-latest.db "$out/payday-$day.db"
# The key signs sign-in cookies. Without it, a restore signs everyone out (data is still fine).
[ -f "$out/payday.db.key" ] || docker compose cp payday:/data/payday.db.key "$out/payday.db.key"
chmod 600 "$out"/*

find "$out" -name 'payday-*.db' -mtime +14 -delete
if [ -n "$BACKUP_REMOTE" ]; then
  # copy, never sync: a new or broken server must not wipe the good backups kept off it.
  rclone copy "$out" "$BACKUP_REMOTE"
  rclone delete --min-age 30d --include 'payday-*.db' "$BACKUP_REMOTE"
fi
echo "$(date): backed up to $out/payday-$day.db"
