#!/usr/bin/env bash
# Safe restore test: restores the newest backup into a throwaway database inside a
# temporary container and checks it. Never touches the live database.
set -euo pipefail
cd "$(dirname "$0")/.."

docker compose run --rm --no-deps -e BUDGET_DB=/tmp/drill/budget.sqlite3 app sh -c '
  set -e
  latest=$(ls -1 /backups/budget-*.sqlite3.gz | tail -n 1)
  echo "Restoring $latest into a scratch database..."
  mkdir -p /tmp/drill
  python -m budget.manage restore "$latest" --yes
  python - <<PY
import sqlite3
c = sqlite3.connect("/tmp/drill/budget.sqlite3")
assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
tx = c.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
cats = c.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
newest = c.execute("SELECT MAX(date) FROM transactions").fetchone()[0]
print(f"Restore drill OK: {tx} transactions, {cats} categories, newest transaction {newest}")
PY
'
