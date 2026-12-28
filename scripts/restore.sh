#!/usr/bin/env bash
# Replace the live database with a backup.
#   scripts/restore.sh                                     # newest backup, asks first
#   scripts/restore.sh budget-20210115-031500.sqlite3.gz   # a specific backup
#   scripts/restore.sh <file> --yes                        # no prompt
# The current database is kept as data/budget.sqlite3.pre-restore-<time>.
set -euo pipefail
cd "$(dirname "$0")/.."

yes=no
args=()
for a in "$@"; do
  if [ "$a" = "--yes" ]; then yes=yes; else args+=("$a"); fi
done

name="${args[0]:-$(ls -1 backups/budget-*.sqlite3.gz 2>/dev/null | tail -n 1 | xargs -r basename)}"
name="$(basename "${name:?No backups found in ./backups}")"
[ -f "backups/$name" ] || { echo "Not found: backups/$name (copy the file into ./backups first)"; exit 1; }

echo "Checking backups/$name ..."
# -T and </dev/null: container commands must not swallow the answer to the prompt below.
docker compose run --rm -T --no-deps app python -m budget.manage verify-backup "/backups/$name" </dev/null

if [ "$yes" != yes ]; then
  read -r -p "Stop the app and restore backups/$name? Type yes: " answer || answer=""
  [ "$answer" = "yes" ] || { echo "Cancelled. Nothing was changed."; exit 1; }
fi

docker compose stop app backup
docker compose run --rm -T --no-deps app python -m budget.manage restore "/backups/$name" --yes </dev/null
docker compose start app backup
echo "Restored backups/$name. Sign in again and check your recent transactions."
