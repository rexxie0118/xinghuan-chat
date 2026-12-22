"""程序性记忆第二刀：pi 启动时加载已生效技能（摘要注入 + 按需全文 + 安全白名单）。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from webchat.db import init_db
from webchat.skills_registry import (
    SKILL_DIGEST_SECTIONS,
    SKILLS_SECTION_TITLE,
    SkillPathError,
    SkillRegistry,
    SkillRegistryError,
    available_skills_section,
    load_available_skills,
    load_skill_text,
    parse_skill_sections,
    skill_file_for,
)

FIVE_ELEMENTS = """---
name: {name}
status: {status}
---

# {name}

## 适用环境
- 本地 macOS + Python 3.11 venv。

## 前置条件
- 已安装 psycopg；本地 PG 16 可连。

## 操作步骤
1. 运行 `python -m webchat.pg_migrate --dsn $DSN`。
2. 检查输出 `applied N migrations`。

## 验证方式
- `python -m webchat.pg_migrate --dry-run` 输出 `no pending`。

## 成功判据
- 表清单一致且无待执行项。
"""


class _SkillCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="skill-loading-test-"))
        self.db = self.tmp / "webchat.sqlite3"
        init_db(self.db)
        self.registry = SkillRegistry(self.db)
        self.skills_dir = self.tmp / "generated"
        self.skills_dir.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------- helpers

    def write_skill(
        self, name: str, *, status: str = "draft", body: str | None = None
    ) -> Path:
        folder = self.skills_dir / name
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "SKILL.md"
        path.write_text(
            body if body is not None else FIVE_ELEMENTS.format(name=name, status=status),
            encoding="utf-8",
        )
        return path

    def register(self, name: str, *, enabled: bool, scope: str = "selfiter",
                 authorized_by: str = "reviewer") -> None:
        self.registry.register(
            name,
            "sha-" + name,
            enabled=enabled,
            scope=scope,
            authorized_by=authorized_by,
        )


class EnabledFilterTest(_SkillCase):
    def test_only_enabled_skills_are_loaded(self):
        self.write_skill("alpha-kb")
        self.write_skill("beta-pg")
        self.register("alpha-kb", enabled=True)
        self.register("beta-pg", enabled=False)

        skills = load_available_skills(self.db, base_dir=self.skills_dir)
        self.assertEqual([name for name, _ in skills], ["alpha-kb"])
        second = self.registry.list_enabled()
        self.assertEqual([r.name for r in second], ["alpha-kb"])

    def test_draft_on_disk_is_never_loaded(self):
        # 文件存在但注册表没有行 —— 未审查草稿
        self.write_skill("draft-only", status="draft")
        self.write_skill("reviewed", status="reviewed")
        self.register("reviewed", enabled=True)

        skills = load_available_skills(self.db, base_dir=self.skills_dir)
        names = [name for name, _ in skills]
        self.assertEqual(names, ["reviewed"])
        self.assertNotIn("draft-only", names)
        self.assertIsNone(self.registry.get_effective("draft-only"))

    def test_unauthorized_enabled_skill_skipped_when_requested(self):
        self.write_skill("no-owner")
        self.register("no-owner", enabled=True, authorized_by="")
        self.assertEqual(len(load_available_skills(self.db, base_dir=self.skills_dir)), 1)
        strict = load_available_skills(
            self.db, base_dir=self.skills_dir, authorized_only=True
        )
        self.assertEqual(strict, [])

    def test_other_scope_not_loaded(self):
        self.write_skill("chat-skill")
        self.register("chat-skill", enabled=True, scope="chat")
        self.assertEqual(
            load_available_skills(self.db, base_dir=self.skills_dir), []
        )


class DigestFormatTest(_SkillCase):
    def test_digest_section_contains_name_and_five_elements(self):
        self.write_skill("kb-migrate")
        self.register("kb-migrate", enabled=True)

        skills = load_available_skills(self.db, base_dir=self.skills_dir)
        section = available_skills_section(skills)

        self.assertTrue(section.startswith(SKILLS_SECTION_TITLE))
        self.assertIn("### kb-migrate", section)
        for heading in SKILL_DIGEST_SECTIONS:
            self.assertIn(f"- {heading}：", section)
        # 摘要里带全文路径（渐进披露：正文按需读取）
        self.assertIn("webchat/skills/generated/kb-migrate/SKILL.md", section)
        # front-matter 不进摘要
        self.assertNotIn("status: draft", section)
        # 摘要只取一行，不含多行步骤堆叠
        self.assertLessEqual(
            len([line for line in section.splitlines() if line.startswith("- 操作步骤：")]),
            1,
        )

    def test_parse_sections_skips_front_matter(self):
        text = FIVE_ELEMENTS.format(name="x", status="draft")
        sections = parse_skill_sections(text)
        self.assertEqual(set(sections), set(SKILL_DIGEST_SECTIONS))
        self.assertIn("pg_migrate", sections["操作步骤"])
        self.assertNotIn("status:", sections["适用环境"])

    def test_missing_heading_renders_placeholder(self):
        text = "---\nname: x\n---\n\n# x\n\n## 适用环境\n- 本地\n"
        section = available_skills_section([("x", text)])
        self.assertIn("- 适用环境：本地", section)
        self.assertIn("- 成功判据：（未填写）", section)

    def test_prompt_injection_into_pi_backend_prompt(self):
        from webchat.selfiter import PiImplementerBackend, TaskSpec

        worktree = self.tmp / "worktree"
        worktree.mkdir()
        wt_skills = worktree / "webchat" / "skills" / "generated"
        wt_skills.mkdir(parents=True)
        (wt_skills / "kb-migrate").mkdir()
        (wt_skills / "kb-migrate" / "SKILL.md").write_text(
            FIVE_ELEMENTS.format(name="kb-migrate", status="reviewed"),
            encoding="utf-8",
        )
        self.write_skill("main-only")
        self.register("kb-migrate", enabled=True)
        self.register("main-only", enabled=True)

        settings = SimpleNamespace(db_path=self.db)
        backend = PiImplementerBackend(settings)
        prompt = backend._build_prompt(
            worktree,
            TaskSpec(task_id="t1", title="实现", instructions="只写目标测试"),
            settings,
        )
        self.assertIn(SKILLS_SECTION_TITLE, prompt)
        self.assertIn("### kb-migrate", prompt)
        # main-only 只在主仓目录下（本仓 webchat/skills/generated 无此文件），
        # 且这里显式指定了 worktree 快照 -> 不会被加载
        self.assertNotIn("### main-only", prompt)
        self.assertIn("禁止任何 git 写操作", prompt)
        # 摘要多行步骤被抖成一行，不把正文粘进 prompt
        self.assertIn(
            "- 操作步骤：运行 `python -m webchat.pg_migrate --dsn $DSN`。 检查输出",
            prompt,
        )

    def test_cwd_not_given_uses_main_repo_generated_dir(self):
        # 不传 base_dir / cwd 时走包内 webchat/skills/generated（真实主仓路径）
        self.register("main-repo-skill", enabled=True)
        main_dir = Path(__file__).resolve().parent.parent / "skills" / "generated"
        folder = main_dir / "main-repo-skill"
        folder.mkdir(parents=True, exist_ok=True)
        try:
            (folder / "SKILL.md").write_text(
                FIVE_ELEMENTS.format(name="main-repo-skill", status="reviewed"),
                encoding="utf-8",
            )
            skills = load_available_skills(self.db)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        self.assertEqual([name for name, _ in skills], ["main-repo-skill"])

    def test_worktree_snapshot_preferred_over_main_repo(self):
        worktree = self.tmp / "worktree"
        wt_skills = worktree / "webchat" / "skills" / "generated"
        (wt_skills / "kb-migrate").mkdir(parents=True)
        (wt_skills / "kb-migrate" / "SKILL.md").write_text(
            "# kb-migrate\n\n## 适用环境\n- 工作树快照\n", encoding="utf-8"
        )
        self.write_skill("kb-migrate")
        self.register("kb-migrate", enabled=True)
        skills = load_available_skills(self.db, cwd=worktree)
        self.assertEqual(len(skills), 1)
        self.assertIn("工作树快照", skills[0][1])


class PathWhitelistTest(_SkillCase):
    def test_directory_traversal_rejected(self):
        for bad in (
            "../secret",
            "../",
            "..",
            "a/b",
            "a\\b",
            "/etc/passwd",
            ".hidden",
            "sub/../../escape",
            "",
        ):
            with self.subTest(name=bad):
                with self.assertRaises(SkillPathError):
                    skill_file_for(bad, base_dir=self.skills_dir)
                with self.assertRaises(SkillPathError):
                    load_skill_text(bad, base_dir=self.skills_dir)

    def test_symlink_escape_rejected(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "SKILL.md").write_text("secret body", encoding="utf-8")
        link = self.skills_dir / "linked"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):  # pragma: no cover
            self.skipTest("symlink unavailable")
        with self.assertRaises(SkillPathError):
            load_skill_text("linked", base_dir=self.skills_dir)

    def test_valid_name_resolves_under_generated_dir(self):
        path = skill_file_for("kb-migrate", base_dir=self.skills_dir)
        self.assertEqual(
            path, (self.skills_dir.resolve() / "kb-migrate" / "SKILL.md")
        )

    def test_invalid_registry_name_skipped_not_fatal(self):
        # 绕过 registry 校验直接塞一行恶意名字，加载时被跳过
        conn = self.registry._connect()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO skills_registry(name, git_version, enabled, scope,"
                    " authorized_by, created_at) VALUES(?,?,?,?,?,?)",
                    ("../escape", "v1", 1, "selfiter", "reviewer", "2024-01-01"),
                )
        finally:
            conn.close()
        self.write_skill("ok-skill")
        self.register("ok-skill", enabled=True)
        skills = load_available_skills(self.db, base_dir=self.skills_dir)
        self.assertEqual([name for name, _ in skills], ["ok-skill"])


class EmptyAndOrderingTest(_SkillCase):
    def test_empty_registry_has_zero_impact(self):
        self.write_skill("lonely-draft")
        self.assertEqual(load_available_skills(self.db, base_dir=self.skills_dir), [])
        self.assertEqual(available_skills_section([]), "")

        from webchat.selfiter import PiImplementerBackend, TaskSpec

        worktree = self.tmp / "worktree"
        worktree.mkdir()
        settings = SimpleNamespace(db_path=self.db)
        backend = PiImplementerBackend(settings)
        with_skills = backend._build_prompt(
            worktree, TaskSpec(task_id="t2", title="实现"), settings
        )
        baseline_backend = PiImplementerBackend(None)
        baseline = baseline_backend._build_prompt(
            worktree, TaskSpec(task_id="t2", title="实现"), SimpleNamespace(db_path=self.tmp / "missing.sqlite3")
        )
        self.assertEqual(with_skills, baseline)
        self.assertNotIn(SKILLS_SECTION_TITLE, with_skills)

    def test_missing_db_file_has_zero_impact(self):
        self.assertEqual(
            load_available_skills(self.tmp / "nope.sqlite3", base_dir=self.skills_dir),
            [],
        )

    def test_multiple_skills_sorted_deterministically(self):
        for name in ("zeta-ops", "alpha-kb", "mid-pg"):
            self.write_skill(name)
            self.register(name, enabled=True)

        skills = load_available_skills(self.db, base_dir=self.skills_dir)
        self.assertEqual(
            [name for name, _ in skills], ["alpha-kb", "mid-pg", "zeta-ops"]
        )
        section = available_skills_section(list(reversed(skills)))
        positions = [
            section.index(f"### {name}") for name in ("alpha-kb", "mid-pg", "zeta-ops")
        ]
        self.assertEqual(positions, sorted(positions))

    def test_load_skill_text_reads_full_body(self):
        self.write_skill("kb-migrate")
        text = load_skill_text("kb-migrate", base_dir=self.skills_dir)
        self.assertIn("pg_migrate --dry-run", text)
        self.assertIn("name: kb-migrate", text)

    def test_blank_skill_file_not_loaded(self):
        self.write_skill("empty-skill", body="   \n")
        self.register("empty-skill", enabled=True)
        self.assertEqual(load_available_skills(self.db, base_dir=self.skills_dir), [])

    def test_registry_rejects_bad_names(self):
        with self.assertRaises(SkillRegistryError):
            self.registry.register("../bad", enabled=True)


if __name__ == "__main__":
    unittest.main()
