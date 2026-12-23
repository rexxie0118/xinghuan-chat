"""Tests for the plain-text mini-agent CLI boundary."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace

from webchat import webcli
from webchat.websearch import UnavailableSearch, WebSearchError


class WeatherService:
    def weather(self, args):
        assert args == {"city": "上海"}
        return {"summary": "上海当前 20.0°C，晴。"}


class SearchProvider:
    name = "fake"

    def search(self, query, *, freshness="week", limit=5):
        assert query == "星环"
        assert limit == 2
        return [
            SimpleNamespace(
                title="结果",
                url="https://example.com/a",
                snippet="摘要",
                index=1,
                domain="example.com",
            )
        ]


class FetchService:
    def fetch_tool(self, args):
        assert args == {"url": "https://example.com/page"}
        return {"title": "页面标题", "text": "正文"}


class WebCliTest(unittest.TestCase):
    def run_cli(self, argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = webcli.main(argv)
        return code, out.getvalue()

    def test_weather_outputs_plain_summary(self):
        original = webcli.OpenMeteoService
        webcli.OpenMeteoService = WeatherService
        try:
            code, text = self.run_cli(["weather", "上海"])
        finally:
            webcli.OpenMeteoService = original
        self.assertEqual(code, 0)
        self.assertEqual(text, "上海当前 20.0°C，晴。\n")

    def test_search_formats_plain_results(self):
        original = webcli.build_search_provider
        webcli.build_search_provider = lambda: SearchProvider()
        try:
            code, text = self.run_cli(["search", "星环", "--limit", "2"])
        finally:
            webcli.build_search_provider = original
        self.assertEqual(code, 0)
        self.assertIn("1. 结果\nhttps://example.com/a\n摘要", text)

    def test_search_without_provider_is_explicit_and_exits_two(self):
        original = webcli.build_search_provider
        webcli.build_search_provider = lambda: UnavailableSearch()
        try:
            code, text = self.run_cli(["search", "星环"])
        finally:
            webcli.build_search_provider = original
        self.assertEqual(code, 2)
        self.assertEqual(text, "未配置搜索源\n")

    def test_fetch_outputs_plain_page(self):
        original = webcli.WebResearchService
        webcli.WebResearchService = FetchService
        try:
            code, text = self.run_cli(["fetch", "https://example.com/page"])
        finally:
            webcli.WebResearchService = original
        self.assertEqual(code, 0)
        self.assertEqual(text, "页面标题\n\n正文\n")

    def test_runtime_error_exits_one(self):
        original = webcli.OpenMeteoService
        class Failed:
            def weather(self, *_args):
                raise WebSearchError("network failed")

        webcli.OpenMeteoService = Failed
        try:
            code, text = self.run_cli(["weather", "上海"])
        finally:
            webcli.OpenMeteoService = original
        self.assertEqual(code, 1)
        self.assertEqual(text, "错误：network failed\n")


if __name__ == "__main__":
    unittest.main()
