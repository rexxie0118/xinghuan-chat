"""Tests for xh-gh URL allowlisting, output truncation, and tree formatting."""

from __future__ import annotations

import io
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout

from webchat import ghcli


class GhCliTest(unittest.TestCase):
    def run_cli(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ghcli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_fetch_accepts_blob_url_and_builds_raw_url(self):
        self.assertEqual(
            ghcli._raw_url("https://github.com/owner/repo/blob/main/skills/pdf/SKILL.md"),
            "https://raw.githubusercontent.com/owner/repo/main/skills/pdf/SKILL.md",
        )
        self.assertEqual(
            ghcli._raw_url(
                "https://raw.githubusercontent.com/owner/repo/main/skills/pdf/AGENT.md"
            ),
            "https://raw.githubusercontent.com/owner/repo/main/skills/pdf/AGENT.md",
        )

    def test_fetch_rejects_non_https_and_non_allowlisted_domain(self):
        with self.assertRaisesRegex(ghcli.CliError, "仅支持 https"):
            ghcli.fetch_markdown("http://github.com/owner/repo/main/README.md")
        with self.assertRaisesRegex(ghcli.CliError, "raw.githubusercontent.com"):
            ghcli.fetch_markdown("https://example.com/owner/repo/main/README.md")

    def test_fetch_rejects_non_markdown_file(self):
        with self.assertRaisesRegex(ghcli.CliError, "仅支持 markdown"):
            ghcli._raw_url("https://github.com/owner/repo/blob/main/skills/tool.py")

    def test_fetch_truncates_above_200kb(self):
        original = ghcli._http_get
        try:
            ghcli._http_get = lambda *_args, **_kwargs: (
                200,
                b"a" * (ghcli.MAX_BYTES + 1),
                "https://raw.githubusercontent.com/owner/repo/main/README.md",
            )
            code, out, err = self.run_cli(
                ["fetch", "https://github.com/owner/repo/blob/main/README.md"]
            )
        finally:
            ghcli._http_get = original
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.count("a"), ghcli.MAX_BYTES)
        self.assertIn("[已截断：输出上限 204800 bytes", out)

    def test_tree_lists_direct_api_entries_and_marks_dirs(self):
        original_get = ghcli._http_get
        original_url = ghcli._contents_url
        try:
            ghcli._contents_url = lambda _url: (
                "https://api.github.com/repos/owner/repo/contents/skills?ref=main",
                "skills",
            )
            ghcli._http_get = lambda *_args, **_kwargs: (
                200,
                b'[{"name":"pdf","type":"dir"},{"name":"SKILL.md","type":"file"}]',
                "https://api.github.com/repos/owner/repo/contents/skills?ref=main",
            )
            code, out, err = self.run_cli(
                ["tree", "https://github.com/owner/repo/tree/main/skills"]
            )
        finally:
            ghcli._http_get = original_get
            ghcli._contents_url = original_url
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "pdf/\nSKILL.md\n")

    def test_redirect_handler_rejects_non_allowlisted_targets(self):
        handler = ghcli._SafeRedirects()
        req = urllib.request.Request(
            "https://raw.githubusercontent.com/o/r/main/README.md"
        )
        with self.assertRaisesRegex(ghcli.CliError, "重定向目标不在允许域内"):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/x")
        with self.assertRaisesRegex(ghcli.CliError, "重定向目标不在允许域内"):
            handler.redirect_request(
                req, None, 302, "Found", {},
                "http://raw.githubusercontent.com/o/r/main/README.md",
            )
        new = handler.redirect_request(
            req, None, 302, "Found", {},
            "https://github.com/o/r/main/README.md",
        )
        self.assertEqual(
            new.get_full_url(), "https://github.com/o/r/main/README.md"
        )

    def test_tree_rate_limit_has_clear_token_hint(self):
        original_get = ghcli._http_get
        try:
            def fail(*_args, **_kwargs):
                raise ghcli.CliError("HTTP 403 rate limit exceeded")

            ghcli._http_get = fail
            code, out, err = self.run_cli(
                ["tree", "https://github.com/owner/repo/tree/main/skills"]
            )
        finally:
            ghcli._http_get = original_get
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("配置 GITHUB_TOKEN 后重试", err)


if __name__ == "__main__":
    unittest.main()
