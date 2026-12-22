# Phase A-1 · PostgreSQL operations

Status: production 8787 is cut over to PostgreSQL. SQLite remains the pre-cutover ledger at `backups/sqlite-final-20261222-0921.sqlite3`; it is not the live database.

## Runtime roles

`POSTGRES_USER` in the image is a superuser and bypasses row-level security. Do not use it as the application DSN.

- **owner**: `xinghuan`; used for schema creation, migrations, KB DDL, and backup administration.
- **app**: `xinghuan_app`; `NOSUPERUSER ... NOBYPASSRLS`; used only by `WEBCHAT_DB_URL` and `WEBCHAT_KB_DB_URL`.

Create the app role with a secret from the normal secret store (never in git or docs):

```sql
CREATE ROLE xinghuan_app LOGIN PASSWORD '<app-password-from-secret-store>'
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS;
GRANT CONNECT ON DATABASE xinghuan TO xinghuan_app;
GRANT USAGE ON SCHEMA public TO xinghuan_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO xinghuan_app;
GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO xinghuan_app;
ALTER DEFAULT PRIVILEGES FOR ROLE xinghuan IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO xinghuan_app;
ALTER DEFAULT PRIVILEGES FOR ROLE xinghuan IN SCHEMA public
  GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO xinghuan_app;
```

The app role has no schema `CREATE`, DDL, superuser, or bypass-RLS rights. Owner-led migrations apply these grants automatically for the role named by `WEBCHAT_PG_APP_ROLE` (default `xinghuan_app`). To create a missing role during migration, set `WEBCHAT_PG_APP_PASSWORD`; the password is bound as a SQL parameter and is never logged. For an existing environment, apply idempotently with:

```sh
.venv/bin/python -m webchat.pg_roles \
  --postgres '<owner-dsn-from-secret-store>' \
  --app-role xinghuan_app \
  --owner-role xinghuan
```

## Image and container

The upstream `postgres:16-bookworm` image has no pgvector. Use the derived image:

```sh
docker build -f scripts/pg16-pgvector.Dockerfile \
  -t xinghuan/postgres:16-bookworm-pgvector .
docker run -d --name xh-pg --restart unless-stopped \
  -e POSTGRES_USER=xinghuan \
  -e POSTGRES_PASSWORD='<owner-secret>' \
  -e POSTGRES_DB=xinghuan \
  -e PGDATA=/var/lib/postgresql/data/pgdata \
  -v xh-pgdata:/var/lib/postgresql/data \
  -p 127.0.0.1:5432:5432 \
  xinghuan/postgres:16-bookworm-pgvector
```

Inside psql:

```sql
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
```

## Migration

Take a consistent SQLite backup while the old service is stopped or during an accepted write freeze:

```sh
sqlite3 /path/to/webchat.sqlite3 ".backup '/tmp/webchat-final.sqlite3'"
```

Use the **owner** DSN only for migration:

```sh
WEBCHAT_DB_URL='<owner-dsn-from-secret-store>' \
  .venv/bin/python -m webchat.pg_migrate \
  --sqlite /tmp/webchat-final.sqlite3 --verify
```

`--verify` compares exact row counts, primary-key sets, every row's columns, and a canonical SHA-256 digest per table. It includes `pi_usage_events`, `pi_escalations`, and `memory_attachments`.

KB migration also uses the owner DSN, then checks pgvector:

```sh
WEBCHAT_KB_DB_URL='<owner-dsn-from-secret-store>' \
  .venv/bin/python -m webchat.kb_pg_migrate --data-dir webchat/data --verify
WEBCHAT_KB_DB_URL='<owner-dsn-from-secret-store>' \
  .venv/bin/python -m webchat.kb_pgvector_migrate --data-dir webchat/data --verify
```

Switch the service to the **app** DSNs:

```sh
WEBCHAT_DB_URL='<app-dsn-from-secret-store>'
WEBCHAT_KB_DB_URL='<app-dsn-from-secret-store>'
```

Replace both `<...-dsn-from-secret-store>` values with DSNs read from the secret store; do not paste development or production passwords into documentation or shell history.

Do not change `WEBCHAT_PI_CONTAINER_RUNTIME`, route mode, or pi runtime settings during this cutover.

## Backup

`scripts/backup_pg.sh` prefers a host `pg_dump` when available and falls back to `docker exec xh-pg pg_dump`. The Docker fallback uses the container's local socket and does not need the DSN in cron.

Example cron (adjust paths):

```cron
10 3 * * * cd /Users/mac/code/xinghuan-chat && XINGHUAN_PG_BACKUP_DIR=/Users/mac/code/xinghuan-chat/webchat/data/backups/postgres ./scripts/backup_pg.sh
```

Restore drill:

```sh
backup=$(find webchat/data/backups/postgres -type f -name 'webchat-*.dump' | sort | tail -1)
scripts/restore_pg_drill.sh "$backup"
```

The drill restores into disposable `xinghuan_restore_drill`, compares control counts, then drops it. Retention defaults to seven days.

## Rollback

The pre-cutover SQLite ledger is preserved at `backups/sqlite-final-20261222-0921.sqlite3`. Before accepting PG writes, rollback was to remove/unset both URL variables and restart.

If PG has already accepted writes, a simple URL rollback loses those PG-side deltas because there is no reverse PG→SQLite migration in Phase A. In that case, freeze writes, export needed rows manually or wait for a reverse-copy tool, and only then switch. Do not treat the old SQLite files as current after PG traffic has started.

## Validation notes

- Main snapshot migrated 16 tables / 360 rows with exact SHA-256 digest match.
- Four KBs migrated 870 total rows and 98 vectors; mock-hash 256 dimensions remain unchanged.
- HR eval on SQLite and PG both returned hit_rate `0.8`, MRR `0.8`, identical per-case ranks.
- Isolated PG service health reported `database=postgresql`; login and HR RAG with citation passed.
- Real Docker pi direct run completed `echo phase-a-pg-ok`; `answer_mode=pi_agent`, engine `pi-rpc`, usage and bash audit rows landed in PG.
- A custom-format backup restore drill compared users/messages/audit/pi usage/pi escalations/KB documents/chunks/vectors with no count differences.
