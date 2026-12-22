"""Grant coverage for the PostgreSQL runtime app role."""

from __future__ import annotations

import unittest

from webchat.pg_roles import APP_PASSWORD_ENV, grant_app_access


class FakeCursor:
    def __init__(self, value=None):
        self.value = value
        self.rowcount = 1

    def fetchone(self):
        return self.value

    def __iter__(self):
        return iter(self.value or [])


class FakeConnection:
    def __init__(self, *, role_exists=True, current_user="xinghuan"):
        self.role_exists = role_exists
        self.current_user = current_user
        self.executed = []

    def execute(self, sql, params=()):
        self.executed.append((sql, params))
        if "FROM pg_roles" in sql:
            return FakeCursor({"present": 1} if self.role_exists else None)
        if "current_user" in sql:
            return FakeCursor({"name": self.current_user})
        if "current_database" in sql:
            return FakeCursor({"name": "xinghuan"})
        return FakeCursor()


class GrantAppAccessTest(unittest.TestCase):
    def test_schema_wide_grants_cover_tables_sequences_and_defaults(self):
        conn = FakeConnection()
        result = grant_app_access(conn, app_role="xinghuan_app")
        sql = [item[0] for item in conn.executed]
        self.assertEqual(result["app_role"], "xinghuan_app")
        self.assertEqual(result["owner_role"], "xinghuan")
        self.assertEqual(result["database"], "xinghuan")
        self.assertEqual(result["statements"], 6)
        self.assertTrue(any("GRANT USAGE ON SCHEMA public" in item for item in sql))
        self.assertTrue(any("ON ALL TABLES IN SCHEMA public" in item for item in sql))
        self.assertTrue(any("ON ALL SEQUENCES IN SCHEMA public" in item for item in sql))
        self.assertTrue(any(
            'ALTER DEFAULT PRIVILEGES FOR ROLE "xinghuan" IN SCHEMA public'
            " GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES" in item
            for item in sql
        ))
        self.assertTrue(any(
            'ALTER DEFAULT PRIVILEGES FOR ROLE "xinghuan" IN SCHEMA public'
            " GRANT USAGE, SELECT, UPDATE ON SEQUENCES" in item
            for item in sql
        ))
        self.assertFalse(any("BYPASSRLS" in item for item in sql))
        self.assertFalse(any("CREATE ON SCHEMA public" in item for item in sql))

    def test_rejects_app_role_equal_to_owner(self):
        with self.assertRaisesRegex(ValueError, "different"):
            grant_app_access(FakeConnection(), app_role="xinghuan", owner_role="xinghuan")

    def test_rejects_unsupported_identifier(self):
        with self.assertRaisesRegex(ValueError, "unsupported PostgreSQL identifier"):
            grant_app_access(FakeConnection(), app_role='role"; drop table users')


if __name__ == "__main__":
    unittest.main()
