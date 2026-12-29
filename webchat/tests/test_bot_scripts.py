"""Tests for the server-side bot script directory (personal/department/org)."""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from webchat.bot_scripts import ScriptError, ScriptStore, runtime_for


def _user(uid: str, role: str = "member", department: str = "研发部") -> dict:
    return {"id": uid, "role": role, "department": department}


class ScriptStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="botscripts-test-"))
        self.store = ScriptStore(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_upload_and_read_personal(self):
        s = self.store.upload(_user("u1"), scope="personal", filename="run.py", content="print('hi')")
        self.assertEqual(s["path"], "personal/u1/run.py")
        self.assertEqual(self.store.read(_user("u1"), "personal/u1/run.py"), "print('hi')")

    def test_personal_visibility_is_owner_only(self):
        self.store.upload(_user("u1"), scope="personal", filename="a.py", content="1")
        self.store.upload(_user("u2"), scope="personal", filename="b.py", content="2")
        paths = {x["path"] for x in self.store.list_scripts(_user("u1"))}
        self.assertIn("personal/u1/a.py", paths)
        self.assertNotIn("personal/u2/b.py", paths)

    def test_department_and_org_visibility(self):
        self.store.upload(_user("m1", department="研发部"), scope="department", filename="d.py", content="1")
        self.store.upload(_user("admin", role="admin"), scope="org", filename="o.py", content="2")
        # 研发部 member sees 研发部 department scripts + org scripts
        paths = {x["path"] for x in self.store.list_scripts(_user("u1", department="研发部"))}
        self.assertIn("department/研发部/d.py", paths)
        self.assertIn("org/o.py", paths)
        # 人事部 member does not see 研发部 department scripts
        paths_hr = {x["path"] for x in self.store.list_scripts(_user("u3", department="人事部"))}
        self.assertNotIn("department/研发部/d.py", paths_hr)
        self.assertIn("org/o.py", paths_hr)

    def test_admin_sees_all(self):
        self.store.upload(_user("u1"), scope="personal", filename="a.py", content="1")
        self.store.upload(_user("m1", department="研发部"), scope="department", filename="d.py", content="2")
        self.store.upload(_user("admin", role="admin"), scope="org", filename="o.py", content="3")
        paths = {x["path"] for x in self.store.list_scripts(_user("admin", role="admin"))}
        self.assertEqual(paths, {"personal/u1/a.py", "department/研发部/d.py", "org/o.py"})

    def test_path_traversal_rejected(self):
        self.store.upload(_user("u1"), scope="personal", filename="run.py", content="1")
        for bad in ("../etc/passwd", "personal/u2/run.py", "/etc/passwd", "org/../../x.py"):
            with self.assertRaises(ScriptError):
                self.store.resolve(_user("u1"), bad)

    def test_org_upload_admin_only(self):
        with self.assertRaises(ScriptError):
            self.store.upload(_user("u1"), scope="org", filename="x.py", content="1")
        self.store.upload(_user("admin", role="admin"), scope="org", filename="x.py", content="1")

    def test_bad_extension_rejected(self):
        with self.assertRaises(ScriptError):
            self.store.upload(_user("u1"), scope="personal", filename="evil.txt", content="1")

    def test_delete(self):
        self.store.upload(_user("u1"), scope="personal", filename="run.py", content="1")
        self.assertTrue(self.store.delete(_user("u1"), "personal/u1/run.py"))
        with self.assertRaises(ScriptError):
            self.store.read(_user("u1"), "personal/u1/run.py")

    def test_runtime_for(self):
        self.assertEqual(runtime_for("a.py"), "python")
        self.assertEqual(runtime_for("a.sh"), "bash")
        self.assertEqual(runtime_for("a.js"), "node")


class ScriptStoreDynamicRootTest(unittest.TestCase):
    """Admin-configured scripts root via AppSettingsStore."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="botscripts-dyn-"))
        self.db = self.tmp / "webchat.sqlite3"
        from webchat.db import init_db
        init_db(self.db)
        from webchat.app_settings import AppSettingsStore
        self.settings_store = AppSettingsStore(self.db)
        self.default_root = self.tmp / "default"
        self.store = ScriptStore(self.default_root, self.settings_store)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_falls_back_to_default_when_unset(self):
        self.assertEqual(self.store.root(), self.default_root)

    def test_admin_path_wins_over_default(self):
        target = self.tmp / "prod_repo"
        self.settings_store.set("bot_scripts_dir", str(target))
        self.assertEqual(self.store.root(), target)

    def test_readonly_when_git_repo(self):
        target = self.tmp / "repo"
        target.mkdir()
        (target / ".git").mkdir()
        self.settings_store.set("bot_scripts_dir", str(target))
        self.assertTrue(self.store.is_readonly())
        with self.assertRaises(ScriptError):
            self.store.upload(_user("u1"), scope="personal", filename="a.py", content="1")


if __name__ == "__main__":
    unittest.main()
