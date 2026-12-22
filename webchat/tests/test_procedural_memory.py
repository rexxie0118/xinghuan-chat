"""程序性记忆第一刀：Reflection 提炼 / 草稿落盘 / secret 拦截 / 技能注册表。"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from webchat.db import connect, init_db
from webchat.observability import AuditLog
from webchat.procedural_memory import (
    REQUIRED_SECTIONS,
    SkillDraft,
    missing_sections,
    parse_sections,
    reflect_and_store,
    reflect_on_trajectory,
    scan_secrets,
    validate_skill_draft,
    write_skill_draft,
)
from webchat.skills_registry import SkillRegistry, SkillRegistryError

TRAJECTORY = {
    "info": {"exit_status": "Submitted", "api_calls": 3},
    "messages": [
        {"role": "user", "content": "开发任务：给 db.py 加一张表"},
        {
            "role": "assistant",
            "content": "先看 schema：\n```bash\nsed -n 1,40p webchat/db.py\n```",
        },
        {
            "role": "assistant",
            "content": "跑目标测试：python -m unittest webchat.tests.test_procedural_memory -v → OK (12 tests)",
        },
    ],
}

FIVE_ELEMENTS_SKILL = """# kb-pg-migrate-checklist

## 适用环境
- 本地 macOS + Python 3.11 venv，仓库根目录执行。

## 前置条件
- 已安装 psycopg；本地 PG 16 实例可连。

## 操作步骤
1. 运行 `python -m webchat.pg_migrate --dsn $DSN`。
2. 检查输出末尾的 `applied N migrations`。

## 验证方式
- 执行 `python -m webchat.pg_migrate --dry-run`，应输出 `no pending`。

## 成功判据
- 迁移前后 `\\dt` 表清单一致，且 dry-run 无待执行项。
"""


class _FakeLLM:
    """记录调用参数的假 LLM。"""

    def __init__(self, reply: str = FIVE_ELEMENTS_SKILL, error: Exception | None = None):
        self.reply = reply
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def __call__(self, system: str, user: str, max_tokens: int = 2000) -> str:
        self.calls.append((system, user))
        if self.error is not None:
            raise self.error
        return self.reply


class _TmpCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="procedural-memory-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def trajectory(self, name: str = "trajectory.json", payload: dict | None = None) -> Path:
        path = self.tmp / name
        path.write_text(
            json.dumps(payload or TRAJECTORY, ensure_ascii=False), encoding="utf-8"
        )
        return path

    def db_path(self) -> Path:
        path = self.tmp / "webchat.sqlite3"
        init_db(path)
        return path


class FiveElementsTest(_TmpCase):
    def test_five_elements_required(self):
        for name in REQUIRED_SECTIONS:
            self.assertNotIn(name, missing_sections(FIVE_ELEMENTS_SKILL))
        self.assertEqual(missing_sections(FIVE_ELEMENTS_SKILL), [])
        self.assertEqual(
            set(parse_sections(FIVE_ELEMENTS_SKILL)), set(REQUIRED_SECTIONS)
        )

    def test_missing_section_rejected(self):
        broken = FIVE_ELEMENTS_SKILL.replace("## 成功判据", "## 备注")
        with self.assertRaises(Exception) as ctx:
            validate_skill_draft(broken)
        self.assertIn("成功判据", str(ctx.exception))

        empty = FIVE_ELEMENTS_SKILL.split("## 成功判据")[0] + "## 成功判据\n\n"
        with self.assertRaises(Exception):
            validate_skill_draft(empty)

    def test_reflection_prompt_names_all_five_elements(self):
        llm = _FakeLLM()
        draft = reflect_on_trajectory(self.trajectory(), llm)
        self.assertIsNotNone(draft)
        self.assertEqual(len(llm.calls), 1)
        system, user = llm.calls[0]
        for name in REQUIRED_SECTIONS:
            self.assertIn(name, system)
        self.assertIn("db.py", user)
        self.assertEqual(draft.status, "draft")
        self.assertEqual(draft.name, "kb-pg-migrate-checklist")

    def test_incomplete_reply_returns_none(self):
        llm = _FakeLLM(reply="# demo\n## 适用环境\n- 本地\n## 前置条件\n- 无\n")
        self.assertIsNone(reflect_on_trajectory(self.trajectory(), llm))


class SoftFailureTest(_TmpCase):
    def test_llm_exception_returns_none(self):
        llm = _FakeLLM(error=RuntimeError("provider 503"))
        self.assertIsNone(reflect_on_trajectory(self.trajectory(), llm))

    def test_missing_trajectory_or_llm_returns_none(self):
        self.assertIsNone(reflect_on_trajectory(self.tmp / "nope.json", _FakeLLM()))
        self.assertIsNone(reflect_on_trajectory(self.trajectory(), None))
        empty = self.tmp / "empty.json"
        empty.write_text("", encoding="utf-8")
        self.assertIsNone(reflect_on_trajectory(empty, _FakeLLM()))

    def test_empty_reply_returns_none(self):
        self.assertIsNone(reflect_on_trajectory(self.trajectory(), _FakeLLM(reply="   ")))


class DraftOnDiskTest(_TmpCase):
    def test_draft_written_under_generated_not_registered(self):
        db = self.db_path()
        audit = AuditLog(db)
        generated = self.tmp / "skills" / "generated"
        draft = reflect_and_store(
            self.trajectory(),
            _FakeLLM(),
            target_dir=generated,
            audit=audit,
            run_id="sha-123",
        )
        self.assertIsNotNone(draft)
        path = generated / "kb-pg-migrate-checklist" / "SKILL.md"
        self.assertTrue(path.is_file())
        text = path.read_text(encoding="utf-8")
        self.assertIn("status: draft", text)
        self.assertIn("## 成功判据", text)
        self.assertTrue(text.startswith("---\nname: kb-pg-migrate-checklist"))

        registry = SkillRegistry(db)
        self.assertEqual(registry.list(), [])
        self.assertIsNone(registry.get_effective("kb-pg-migrate-checklist"))

        events = audit.query(event_type="procedural_memory")
        self.assertTrue(any(e["action"] == "skill_draft_written" for e in events))

    def test_soft_failure_writes_nothing(self):
        generated = self.tmp / "skills" / "generated"
        draft = reflect_and_store(
            self.trajectory(), _FakeLLM(error=RuntimeError("boom")), target_dir=generated
        )
        self.assertIsNone(draft)
        self.assertFalse(generated.exists() and any(generated.rglob("SKILL.md")))


class SecretScanTest(_TmpCase):
    def test_secret_draft_blocked_and_audited(self):
        leaky = FIVE_ELEMENTS_SKILL + "\n- 环境变量：API_KEY=sk-abc1234567890abcdef\n"
        self.assertIn("openai_style_key", scan_secrets(leaky))

        db = self.db_path()
        audit = AuditLog(db)
        generated = self.tmp / "skills" / "generated"
        draft = reflect_and_store(
            self.trajectory(),
            _FakeLLM(reply=leaky),
            target_dir=generated,
            audit=audit,
            run_id="sha-456",
        )
        self.assertIsNone(draft)
        self.assertFalse(list(generated.rglob("SKILL.md")) if generated.exists() else False)
        events = audit.query(event_type="procedural_memory")
        blocked = [e for e in events if e["action"] == "skill_draft_rejected"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["status"], "blocked")
        self.assertEqual(blocked[0]["metadata"]["reason"], "secret_detected")
        # 审计里也不得落密钥原文
        raw = json.dumps(events, ensure_ascii=False)
        self.assertNotIn("sk-abc1234567890abcdef", raw)

    def test_write_skill_draft_raises_on_secret(self):
        draft = SkillDraft(
            name="leaky",
            status="draft",
            path="",
            content=FIVE_ELEMENTS_SKILL + "\npassword: hunter2hunter2\n",
        )
        with self.assertRaises(Exception):
            write_skill_draft(draft, target_dir=self.tmp / "gen")
        self.assertFalse(list((self.tmp / "gen").rglob("SKILL.md")))

    def test_clean_text_and_benign_placeholders_pass(self):
        self.assertEqual(scan_secrets(FIVE_ELEMENTS_SKILL), [])
        self.assertEqual(scan_secrets("运行 python -m unittest，检查 risk-level 字段"), [])


class RegistryTest(_TmpCase):
    def test_register_get_list_enable_disable(self):
        db = self.db_path()
        registry = SkillRegistry(db)
        registry.register("kb-migrate", "abc1234", authorized_by="alice")
        record = registry.get("kb-migrate")
        self.assertIsNotNone(record)
        self.assertEqual(record.git_version, "abc1234")
        self.assertEqual(record.enabled, 0)
        self.assertEqual(record.scope, "selfiter")
        self.assertEqual(record.authorized_by, "alice")
        self.assertTrue(record.created_at)
        # 未启用的技能不是生效版本
        self.assertIsNone(registry.get_effective("kb-migrate"))

        registry.enable("kb-migrate", authorized_by="bob")
        effective = registry.get_effective("kb-migrate")
        self.assertIsNotNone(effective)
        self.assertEqual(effective.git_version, "abc1234")
        self.assertEqual(effective.authorized_by, "bob")

        registry.disable("kb-migrate")
        self.assertIsNone(registry.get_effective("kb-migrate"))
        self.assertEqual(len(registry.list()), 1)
        self.assertEqual(registry.list(include_disabled=False), [])

    def test_unknown_and_invalid_names(self):
        registry = SkillRegistry(self.db_path())
        self.assertIsNone(registry.get("nope"))
        self.assertIsNone(registry.enable("nope"))
        with self.assertRaises(SkillRegistryError):
            registry.register("  ")
        with self.assertRaises(SkillRegistryError):
            registry.register("a/b")

    def test_git_version_independent_of_file_changes(self):
        db = self.db_path()
        registry = SkillRegistry(db)
        generated = self.tmp / "skills" / "generated"
        path = write_skill_draft(
            SkillDraft(
                name="kb-pg-migrate-checklist",
                status="draft",
                path="",
                content=FIVE_ELEMENTS_SKILL,
            ),
            target_dir=generated,
        )
        # 登记审查通过的版本（以 git 提交 sha 为准）
        registry.register("kb-pg-migrate-checklist", "sha-v1", enabled=True, authorized_by="alice")

        # 文件被改动（未走 register）：运行时版本仍以 SQLite 为准
        path.write_text(FIVE_ELEMENTS_SKILL + "\n## 备注\n新增未审查内容\n", encoding="utf-8")
        path.write_text("被改坏了也没关系", encoding="utf-8")
        effective = registry.get_effective("kb-pg-migrate-checklist")
        self.assertEqual(effective.git_version, "sha-v1")

        # 只有显式 register 才会移动生效版本
        registry.register("kb-pg-migrate-checklist", "sha-v2", enabled=True, authorized_by="alice")
        self.assertEqual(
            registry.get_effective("kb-pg-migrate-checklist").git_version, "sha-v2"
        )

    def test_table_declared_in_sqlite_schema(self):
        db = self.db_path()
        conn = connect(db)
        try:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(skills_registry)")}
        finally:
            conn.close()
        self.assertTrue(
            {"name", "git_version", "enabled", "scope", "authorized_by", "created_at"}
            <= columns
        )


class SelfiterHookTest(_TmpCase):
    """committed 阶段钩子：异步提炼草稿（不注册、不阻塞，失败不影响结果）。"""

    def test_hook_writes_draft_asynchronously(self):
        from webchat import selfiter as si

        worktree = self.tmp / "wt"
        worktree.mkdir()
        run_dir = self.tmp / "data" / "runs" / "t-hook"
        run_dir.mkdir(parents=True)
        (run_dir / "trajectory.json").write_text(
            json.dumps(TRAJECTORY, ensure_ascii=False), encoding="utf-8"
        )
        repo = self.tmp / "repo"
        repo.mkdir()
        old = os.environ.get("WEBCHAT_DATA_DIR")
        os.environ["WEBCHAT_DATA_DIR"] = str(self.tmp / "data")
        try:
            llm = _FakeLLM()
            si._reflect_after_commit(
                si.TaskSpec(task_id="t-hook", title="钩子测试"),
                repo,
                worktree,
                "sha-hook",
                reflect_llm=llm,
            )
        finally:
            if old is None:
                os.environ.pop("WEBCHAT_DATA_DIR", None)
            else:
                os.environ["WEBCHAT_DATA_DIR"] = old
        path = repo / "webchat" / "skills" / "generated" / "kb-pg-migrate-checklist" / "SKILL.md"
        self.assertTrue(path.is_file())
        self.assertIn("status: draft", path.read_text(encoding="utf-8"))
        self.assertEqual(len(llm.calls), 1)

    def test_hook_swallows_llm_failure(self):
        from webchat import selfiter as si

        worktree = self.tmp / "wt"
        worktree.mkdir()
        repo = self.tmp / "repo"
        repo.mkdir()
        # 没有轨迹也没有 LLM：钩子必须静默返回
        old = os.environ.get("WEBCHAT_DATA_DIR")
        os.environ["WEBCHAT_DATA_DIR"] = str(self.tmp / "empty-data")
        try:
            si._reflect_after_commit(
                si.TaskSpec(task_id="t-none", title="无轨迹"),
                repo,
                worktree,
                "sha-none",
                reflect_llm=None,
            )
        finally:
            if old is None:
                os.environ.pop("WEBCHAT_DATA_DIR", None)
            else:
                os.environ["WEBCHAT_DATA_DIR"] = old
        self.assertFalse((repo / "webchat").exists())


if __name__ == "__main__":
    unittest.main()
