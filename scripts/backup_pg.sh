#!/usr/bin/env bash
# Daily Postgres logical backup. The DSN is read from the environment or a
# root-only file and is never printed or written into the backup directory.
set -euo pipefail

dsn="${WEBCHAT_DB_URL:-}"
dsn_file="${WEBCHAT_PG_DSN_FILE:-}"
pg_container="${XINGHUAN_PG_CONTAINER:-xh-pg}"
backup_dir="${XINGHUAN_PG_BACKUP_DIR:-webchat/data/backups/postgres}"
retain_days="${XINGHUAN_PG_BACKUP_RETAIN_DAYS:-7}"

if [[ -z "$dsn" && -n "$dsn_file" ]]; then
  dsn="$(sed -n 's/^[[:space:]]*WEBCHAT_DB_URL[=:][[:space:]]*//p' "$dsn_file" | tail -n 1)"
  if [[ -z "$dsn" ]]; then
    # Also accept a file whose first non-comment line is the DSN itself.
    dsn="$(sed -n '/^[[:space:]]*[^#]/p' "$dsn_file" | head -n 1)"
  fi
fi
mkdir -p "$backup_dir"
timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
target="$backup_dir/webchat-$timestamp.dump"
tmp="$target.tmp"
if command -v pg_dump >/dev/null 2>&1; then
  if [[ -z "$dsn" ]]; then
    echo "missing WEBCHAT_DB_URL or WEBCHAT_PG_DSN_FILE" >&2
    exit 2
  fi
  pg_dump --format=custom --no-owner --no-privileges --file="$tmp" "$dsn"
elif command -v docker >/dev/null 2>&1 && docker container inspect "$pg_container" >/dev/null 2>&1; then
  # On this host the Docker image carries the matching client. Local-socket
  # access inside the container avoids placing the DSN in a process argument.
  docker exec "$pg_container" pg_dump \
    --format=custom --no-owner --no-privileges \
    -U "${XINGHUAN_PG_USER:-xinghuan}" \
    -d "${XINGHUAN_PG_DATABASE:-xinghuan}" > "$tmp"
else
  echo "pg_dump unavailable and Docker fallback container not found: $pg_container" >&2
  exit 2
fi
mv "$tmp" "$target"
chmod 600 "$target"
if [[ "$retain_days" -gt 0 ]]; then
  find "$backup_dir" -type f -name 'webchat-*.dump' -mtime "+$retain_days" -delete
fi
printf '%s\n' "$target"
