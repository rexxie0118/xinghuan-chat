"""Owner-led PostgreSQL application-role setup.

Postgres superusers and table owners bypass row-level security. These helpers
create the least-privilege login used by the web service and apply schema-wide
grants for both existing and future relations.
"""

from __future__ import annotations

import os
import re
from typing import Any

from .db import PgConnection

APP_ROLE_ENV = "WEBCHAT_PG_APP_ROLE"
APP_PASSWORD_ENV = "WEBCHAT_PG_APP_PASSWORD"
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def _identifier(value: str, *, kind: str) -> str:
    if not _IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"{kind} contains an unsupported PostgreSQL identifier")
    return '"' + value + '"'


def _role_exists(conn: PgConnection, role: str) -> bool:
    row = conn.execute(
        "SELECT 1 AS present FROM pg_roles WHERE rolname = ?",
        (role,),
    ).fetchone()
    return bool(row)


def ensure_app_role(
    conn: PgConnection,
    *,
    app_role: str,
    password_env: str = APP_PASSWORD_ENV,
) -> dict[str, Any]:
    """Create ``app_role`` when missing.

    The password is read from ``password_env`` and bound as a query parameter;
    it is never interpolated into SQL, logged, or included in the result.
    Existing roles are left unchanged so routine migrations never rotate keys.
    """
    app_role = (app_role or "").strip()
    quoted_role = _identifier(app_role, kind="app role")
    if _role_exists(conn, app_role):
        return {"created": False, "role": app_role}
    password = os.getenv(password_env, "")
    if not password:
        raise RuntimeError(
            f"PostgreSQL app role {app_role!r} 不存在；设置 {password_env} 后重试，"
            "或先用 owner 身份手工创建该 role"
        )
    conn.execute(
        f"CREATE ROLE {quoted_role} LOGIN PASSWORD ?"
        " NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS",
        (password,),
    )
    return {"created": True, "role": app_role}


def grant_app_access(
    conn: PgConnection,
    *,
    app_role: str,
    owner_role: str = "",
) -> dict[str, Any]:
    """Grant schema-wide runtime access without granting bypass-RLS or DDL."""
    app_role = (app_role or "").strip()
    app_sql_id = _identifier(app_role, kind="app role")
    if not owner_role:
        owner_role = str(conn.execute("SELECT current_user AS name").fetchone()["name"])
    owner_role = (owner_role or "").strip()
    owner_sql_id = _identifier(owner_role, kind="owner role")
    if app_role == owner_role:
        raise ValueError("app role must be different from the migration/owner role")

    database = str(conn.execute("SELECT current_database() AS name").fetchone()["name"])
    database_sql_id = _identifier(database, kind="database")
    statements: list[str] = [
        f"GRANT CONNECT ON DATABASE {database_sql_id} TO {app_sql_id}",
        f"GRANT USAGE ON SCHEMA public TO {app_sql_id}",
        (
            "GRANT SELECT, INSERT, UPDATE, DELETE"
            f" ON ALL TABLES IN SCHEMA public TO {app_sql_id}"
        ),
        (
            "GRANT USAGE, SELECT, UPDATE"
            f" ON ALL SEQUENCES IN SCHEMA public TO {app_sql_id}"
        ),
        (
            "ALTER DEFAULT PRIVILEGES FOR ROLE"
            f" {owner_sql_id} IN SCHEMA public"
            f" GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {app_sql_id}"
        ),
        (
            "ALTER DEFAULT PRIVILEGES FOR ROLE"
            f" {owner_sql_id} IN SCHEMA public"
            f" GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO {app_sql_id}"
        ),
    ]
    for statement in statements:
        conn.execute(statement)
    return {
        "app_role": app_role,
        "owner_role": owner_role,
        "database": database,
        "statements": len(statements),
    }


def setup_app_role(
    conn: PgConnection,
    *,
    app_role: str,
    owner_role: str = "",
    create_password_env: str = APP_PASSWORD_ENV,
) -> dict[str, Any]:
    created = ensure_app_role(
        conn, app_role=app_role, password_env=create_password_env
    )
    grants = grant_app_access(conn, app_role=app_role, owner_role=owner_role)
    return {**created, **grants}


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Grant schema-wide runtime access to the PostgreSQL app role")
    parser.add_argument("--postgres", default=os.getenv("WEBCHAT_DB_URL", ""), help="owner PostgreSQL DSN")
    parser.add_argument("--app-role", default=os.getenv(APP_ROLE_ENV, "xinghuan_app"))
    parser.add_argument("--owner-role", default="", help="table owner role; defaults to current_user")
    parser.add_argument("--create-password-env", default=APP_PASSWORD_ENV)
    parser.add_argument("--skip-create", action="store_true", help="do not create a missing role")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    dsn = (args.postgres or "").strip()
    if not dsn:
        print("缺少 owner PostgreSQL DSN：设置 WEBCHAT_DB_URL 或 --postgres", file=sys.stderr)
        return 2
    if dsn.startswith(("postgres://", "postgresql://")):
        try:
            from urllib.parse import urlsplit

            user = urlsplit(dsn).username or ""
            if user == args.app_role:
                print("--postgres 必须是 owner DSN，不能是 app DSN", file=sys.stderr)
                return 2
        except ValueError:
            pass
    try:
        conn = PgConnection(dsn)
        try:
            with conn:
                if args.skip_create:
                    result = grant_app_access(
                        conn, app_role=args.app_role, owner_role=args.owner_role
                    )
                else:
                    result = setup_app_role(
                        conn,
                        app_role=args.app_role,
                        owner_role=args.owner_role,
                        create_password_env=args.create_password_env,
                    )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        print(f"app role grant 失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        import json

        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"app={result['app_role']} owner={result['owner_role']} "
            f"database={result['database']} statements={result['statements']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
