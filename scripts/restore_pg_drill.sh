#!/usr/bin/env bash
# Restore one custom-format backup into a disposable Postgres database and
# compare control-table counts. Intended for the local xh-pg Docker container.
set -euo pipefail

backup="${1:?usage: restore_pg_drill.sh <backup.dump>}"
container="${XINGHUAN_PG_CONTAINER:-xh-pg}"
user="${XINGHUAN_PG_USER:-xinghuan}"
database="${XINGHUAN_PG_DATABASE:-xinghuan}"
restore_db="${XINGHUAN_PG_RESTORE_DB:-xinghuan_restore_drill}"

[[ -s "$backup" ]] || { echo "backup does not exist or is empty: $backup" >&2; exit 2; }
command -v docker >/dev/null || { echo "docker CLI required" >&2; exit 2; }

cleanup() {
  docker exec "$container" dropdb --if-exists -U "$user" "$restore_db" >/dev/null 2>&1 || true
}
trap cleanup EXIT

count_sql() {
  cat <<'SQL'
SELECT 'users:' || COUNT(*) FROM users
UNION ALL SELECT 'messages:' || COUNT(*) FROM messages
UNION ALL SELECT 'audit_events:' || COUNT(*) FROM audit_events
UNION ALL SELECT 'pi_usage_events:' || COUNT(*) FROM pi_usage_events
UNION ALL SELECT 'pi_escalations:' || COUNT(*) FROM pi_escalations
UNION ALL SELECT 'kb_documents:' || COUNT(*) FROM documents
UNION ALL SELECT 'kb_chunks:' || COUNT(*) FROM chunks
UNION ALL SELECT 'kb_vectors:' || COUNT(*) FROM vectors;
SQL
}

docker exec "$container" dropdb --if-exists -U "$user" "$restore_db"
docker exec "$container" createdb -U "$user" "$restore_db"
docker exec -i "$container" pg_restore -U "$user" --no-owner --dbname="$restore_db" < "$backup"

live="$(docker exec "$container" psql -U "$user" -d "$database" -Atc "$(count_sql)" | sort)"
restored="$(docker exec "$container" psql -U "$user" -d "$restore_db" -Atc "$(count_sql)" | sort)"
printf '%s\n' "$live" > /tmp/xh-pg-restore-live.txt
printf '%s\n' "$restored" > /tmp/xh-pg-restore-restored.txt
if [[ "$live" != "$restored" ]]; then
  diff -u /tmp/xh-pg-restore-live.txt /tmp/xh-pg-restore-restored.txt >&2 || true
  echo "restore drill failed: count mismatch" >&2
  exit 1
fi
rm -f /tmp/xh-pg-restore-live.txt /tmp/xh-pg-restore-restored.txt
echo "restore drill passed: $backup"
