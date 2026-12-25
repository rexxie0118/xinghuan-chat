"""Tests for the plain-text personal-vault CLI boundary and path guards."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from webchat import vaultcli


class VaultCliTest(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name).resolve()
        self.note = self.root / "笔记.md"
        self.note.write_text(
            "# 总览\n\n正文第一段。\n\n## 商鞅\n\n变法内容。\n\n### 措施\n\n"
            "废井田。\n\n## 其他\n\n另一点。\n\n- [[目标]]\n- [[目标|别名]]\n",
            encoding="utf-8",
        )
        env = {**os.environ, "XH_VAULT_ROOT": str(self.root)}
        patcher = mock.patch.dict("os.environ", env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._temporary.cleanup)

    def run_cli(self, argv: list[str], stdin_text: str = "") -> tuple[int, str]:
        stdin = io.StringIO(stdin_text)
        output = io.StringIO()
        with mock.patch("sys.stdin", stdin), redirect_stdout(output):
            code = vaultcli.main(argv)
        return code, output.getvalue()

    def test_search_prefers_ripgrep_and_limits_relative_matches(self):
        code, text = self.run_cli(["search", "商鞅", "--limit", "1"])
        self.assertEqual(code, 0)
        self.assertNotIn("vault root:", text)
        self.assertIn("笔记.md:5: ## 商鞅", text)
        self.assertNotIn("笔记.md:19", text)

    def test_search_python_fallback_when_ripgrep_missing(self):
        with mock.patch("webchat.vaultcli.shutil.which", return_value=None):
            code, text = self.run_cli(["search", "变法内容"])
        self.assertEqual(code, 0)
        self.assertIn("笔记.md:7: 变法内容。", text)

    def test_search_python_fallback_skips_symlinked_markdown_outside_vault(self):
        with tempfile.TemporaryDirectory() as outside_dir:
            outside = Path(outside_dir) / "outside.md"
            outside.write_text("机密内容\n", encoding="utf-8")
            (self.root / "escape.md").symlink_to(outside)
            with mock.patch("webchat.vaultcli.shutil.which", return_value=None):
                code, text = self.run_cli(["search", "变法内容"])
        self.assertEqual(code, 0)
        self.assertIn("笔记.md:7: 变法内容。", text)
        self.assertNotIn("机密内容", text)

    def test_read_whole_note_and_heading_section(self):
        code, whole = self.run_cli(["read", "笔记.md"])
        self.assertEqual(code, 0)
        self.assertIn("正文第一段。", whole)
        self.assertIn("## 商鞅", whole)
        self.assertIn("## 其他", whole)

        code, section = self.run_cli(["read", "笔记.md", "--heading", "商鞅"])
        self.assertEqual(code, 0)
        self.assertIn("## 商鞅", section)
        self.assertIn("### 措施", section)
        self.assertIn("废井田。", section)
        self.assertNotIn("## 其他", section)

    def test_links_lists_outlinks_and_backlinks(self):
        (self.root / "来源.md").write_text(
            "见 [[笔记#商鞅|详情]] 和 [[笔记]]。\n", encoding="utf-8"
        )
        code, text = self.run_cli(["links", "笔记.md"])
        self.assertEqual(code, 0)
        self.assertIn("出链:\n- 目标", text)
        self.assertIn("反链:\n- 来源.md:1: 见 [[笔记#商鞅|详情]]", text)

    def test_write_creates_default_frontmatter_and_append_has_no_frontmatter(self):
        import datetime

        code, text = self.run_cli(
            [
                "write",
                "--file",
                "新笔记.md",
                "--frontmatter",
                "tags=知识管理",
                "--content",
                "正文",
            ]
        )
        self.assertEqual(code, 0)
        self.assertIn("已写入: 新笔记.md", text)
        today = datetime.date.today().isoformat()
        self.assertEqual(
            (self.root / "新笔记.md").read_text(encoding="utf-8"),
            f"---\ntitle: 新笔记\ndate: {today}\nsource: xh-note\ntags: 知识管理\n---\n正文",
        )

        code, text = self.run_cli(
            ["write", "--file", "新笔记.md", "--append", "--content", "追加"]
        )
        self.assertEqual(code, 0)
        self.assertIn("已追加: 新笔记.md", text)
        self.assertIn("tags: 知识管理", (self.root / "新笔记.md").read_text(encoding="utf-8"))
        self.assertEqual((self.root / "新笔记.md").read_text(encoding="utf-8").endswith("正文\n追加"), True)

    def test_write_rejects_existing_without_append_or_force(self):
        note = self.root / "已有.md"
        note.write_text("原内容\n", encoding="utf-8")
        code, text = self.run_cli(["write", "--file", "已有.md", "--content", "新"])
        self.assertEqual(code, 1)
        self.assertIn("笔记已存在", text)
        self.assertEqual(note.read_text(encoding="utf-8"), "原内容\n")

    def test_write_daily_appends_and_creates_frontmatter_once(self):
        code, text = self.run_cli(["write", "--daily", "--content", "第一条"])
        self.assertEqual(code, 0)
        import datetime

        daily_name = datetime.date.today().isoformat()
        daily = self.root / "daily" / f"{daily_name}.md"
        self.assertIn(f"已写入: daily/{daily_name}.md", text)
        first = daily.read_text(encoding="utf-8")
        self.assertIn("source: xh-note", first)
        self.assertIn("第一条", first)

        code, text = self.run_cli(["write", "--daily", "--content", "第二条"])
        self.assertEqual(code, 0)
        second = daily.read_text(encoding="utf-8")
        self.assertIn("第一条", second)
        self.assertIn("第二条", second)
        self.assertEqual(second.count("source: xh-note"), 1)

    def test_write_stdin_and_force_are_supported(self):
        code, text = self.run_cli(["write", "--file", "stdin.md", "--content", "-"], "输入内容")
        self.assertEqual(code, 0)
        self.assertIn("输入内容", (self.root / "stdin.md").read_text(encoding="utf-8"))
        code, text = self.run_cli(["write", "--file", "stdin.md", "--force", "--content", "覆盖"])
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "stdin.md").read_text(encoding="utf-8").endswith("覆盖"), True)

    def test_rejects_parent_traversal_for_read_links_and_write(self):
        outside = self._temporary.name + "/outside.md"
        Path(outside).write_text("机密\n", encoding="utf-8")

        code, text = self.run_cli(["read", "../outside.md"])
        self.assertEqual(code, 1)
        self.assertIn("拒绝路径穿越", text)
        code, text = self.run_cli(["links", "../outside.md"])
        self.assertEqual(code, 1)
        self.assertIn("拒绝路径穿越", text)
        code, text = self.run_cli(["write", "--file", "../outside.md", "--content", "x"])
        self.assertEqual(code, 1)
        self.assertIn("拒绝路径穿越", text)
        code, text = self.run_cli(
            ["write", "--file", "note.md", "--folder", "../", "--content", "x"]
        )
        self.assertEqual(code, 1)
        self.assertIn("拒绝路径穿越", text)

    def test_rejects_absolute_paths_and_non_markdown(self):
        absolute = self._temporary.name + "/outside.md"
        Path(absolute).write_text("机密\n", encoding="utf-8")
        (self.root / "binary.txt").write_bytes(b"binary")

        code, text = self.run_cli(["read", absolute])
        self.assertEqual(code, 1)
        self.assertIn("拒绝绝对路径", text)
        code, text = self.run_cli(["links", absolute])
        self.assertEqual(code, 1)
        self.assertIn("拒绝绝对路径", text)
        code, text = self.run_cli(["write", "--file", absolute, "--content", "x"])
        self.assertEqual(code, 1)
        self.assertIn("拒绝绝对路径", text)
        code, text = self.run_cli(["links", "binary.txt"])
        self.assertEqual(code, 1)
        self.assertIn("只支持 markdown", text)
        code, text = self.run_cli(["write", "--file", "note.txt", "--content", "x"])
        self.assertEqual(code, 1)
        self.assertIn("只支持 markdown", text)

    def test_rejects_binary_markdown_and_binary_content(self):
        (self.root / "binary.md").write_bytes(b"binary\0content")
        code, text = self.run_cli(["read", "binary.md"])
        self.assertEqual(code, 1)
        self.assertIn("拒绝二进制文件", text)
        code, text = self.run_cli(["write", "--file", "new.md", "--content", "bad\0value"])
        self.assertEqual(code, 1)
        self.assertIn("拒绝写入二进制内容", text)
        self.assertFalse((self.root / "new.md").exists())

    def test_mini_agent_whitelists_vault_tools(self):
        from webchat.mini_agent import SYSTEM_PROMPT

        self.assertIn("scripts/xh-vault search|read|links|write", SYSTEM_PROMPT)

    def test_rejects_symlink_escape_for_read_and_write(self):
        with tempfile.TemporaryDirectory() as outside_dir:
            outside = Path(outside_dir) / "outside.md"
            outside.write_text("机密\n", encoding="utf-8")
            (self.root / "escape.md").symlink_to(outside)
            (self.root / "write-escape.md").symlink_to(outside)

            code, text = self.run_cli(["read", "escape.md"])
            self.assertEqual(code, 1)
            self.assertIn("拒绝 vault 外路径", text)
            code, text = self.run_cli(["links", "escape.md"])
            self.assertEqual(code, 1)
            self.assertIn("拒绝 vault 外路径", text)
            code, text = self.run_cli(
                ["write", "--file", "write-escape.md", "--append", "--content", "x"]
            )
            self.assertEqual(code, 1)
            self.assertIn("拒绝 vault 外路径", text)

    def test_real_vault_search_read_and_links_when_present(self):
        if not vaultcli.DEFAULT_VAULT_ROOT.is_dir():
            self.skipTest("personal vault not present")
        with mock.patch.dict("os.environ", {"XH_VAULT_ROOT": str(vaultcli.DEFAULT_VAULT_ROOT)}):
            code, text = self.run_cli(["search", "商鞅", "--limit", "1"])
            self.assertEqual(code, 0)
            self.assertIn("商鞅", text)
            code, text = self.run_cli(
                [
                    "read",
                    "中国历史地理 WIKI/01-历史主线/春秋战国史话/纪事本末.md",
                    "--heading",
                    "四、秦：商鞅两次变法",
                ]
            )
            self.assertEqual(code, 0)
            self.assertIn("商鞅（卫国人，公孙鞅）", text)
            code, text = self.run_cli(
                ["links", "中国历史地理 WIKI/01-历史主线/春秋战国史话/人物志.md"]
            )
            self.assertEqual(code, 0)
            self.assertIn("出链:", text)
            self.assertIn("反链:", text)


if __name__ == "__main__":
    unittest.main()
