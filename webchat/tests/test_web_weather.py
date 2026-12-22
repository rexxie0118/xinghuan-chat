"""Web lookup routing and the key-free Open-Meteo tool."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from kb.context_assembler import WEB_LOOKUP_TEXT, ContextAssembler


EXPECTED_WEB_LOOKUP_TEXT = (
    "当用户询问天气/时效性事实时，容器内可直接访问外网。"
    "天气：先 curl "
    "'https://geocoding-api.open-meteo.com/v1/search?name=<城市>&language=zh' "
    "取 latitude/longitude，再 curl "
    "'https://api.open-meteo.com/v1/forecast?"
    "latitude=<lat>&longitude=<lon>&current=temperature_2m,weather_code,"
    "wind_speed_10m&daily=temperature_2m_max,temperature_2m_min,weather_code"
    "&timezone=auto'。"
    "当前事件：curl 'https://api.duckduckgo.com/?q=<问题>&format=json'。"
)
from webchat.tools import ToolRegistry
from webchat.websearch import (
    OpenMeteoService,
    UnavailableSearch,
    WebSearchError,
    build_search_provider,
    register_web_tools,
)


class FakeSettings:
    context_max_tokens = 50
    context_reserve_tokens = 0
    db_path = ""
    memory_tool_max_calls = 2


class NormalSettings(FakeSettings):
    context_max_tokens = 12000


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload


class FakeHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params, timeout))
        return self.responses.pop(0)


class WebLookupRoutingTest(unittest.TestCase):
    def test_static_web_lookup_source_and_exact_text(self):
        assembler = ContextAssembler(NormalSettings())
        self.assertEqual(WEB_LOOKUP_TEXT, EXPECTED_WEB_LOOKUP_TEXT)
        self.assertEqual(assembler._sources["web_lookup"].priority, 6)
        self.assertEqual(assembler._sources["web_lookup"].label, "联网能力说明")
        context = assembler.assemble("普通知识问题", mode="rag")
        self.assertIn("web_lookup", context.sources_hit)
        self.assertIn(WEB_LOOKUP_TEXT, context.text)
        self.assertEqual(context.priorities["web_lookup"], 8)

    def test_time_sensitive_queries_boost_web_lookup(self):
        for question in ("北京今天气温多少？", "最新新闻是什么？"):
            with self.subTest(question=question):
                assembler = ContextAssembler(FakeSettings())
                self.assertIn("web_lookup", assembler.signals_for(question, []))
                context = assembler.assemble(question, mode="rag")
                self.assertEqual(context.signals, ["web_lookup"])
                self.assertEqual(context.priorities["web_lookup"], 3)

    def test_low_priority_static_section_is_dropped_first(self):
        assembler = ContextAssembler(FakeSettings())
        context = assembler.assemble(
            "普通知识问题",
            mode="rag",
            result={"hits": [{"doc_title": "手册", "text": "很长的知识库证据。" * 30}]},
        )
        self.assertEqual(context.priorities["web_lookup"], 8)
        self.assertTrue(context.report.truncated)
        self.assertIn("web_lookup", context.report.dropped_sections)
        self.assertIn("手册", context.text)


class FakeMeteoHTTP:
    def __init__(self):
        self.calls = []
        self.responses = [
            FakeResponse({
                "results": [{
                    "name": "北京", "admin1": "北京市", "country": "中国",
                    "latitude": 39.9042, "longitude": 116.4074,
                }]
            }),
            FakeResponse({
                "timezone": "Asia/Shanghai",
                "current": {
                    "temperature_2m": 21.3,
                    "weather_code": 2,
                    "wind_speed_10m": 12.3,
                },
                "daily": {
                    "time": ["2026-12-22", "2026-12-23"],
                    "temperature_2m_max": [31.2, 30.0],
                    "temperature_2m_min": [22.1, 21.0],
                    "weather_code": [2, 61],
                },
            }),
        ]

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params, timeout))
        return self.responses.pop(0)


class FixedWeather:
    def weather_tool(self, _args):
        return {"summary": "晴天", "city": "北京"}


class OpenMeteoTest(unittest.TestCase):
    def test_geocode_parses_first_result_and_url(self):
        http = FakeMeteoHTTP()
        service = OpenMeteoService(http)
        location = service.geocode("北京")
        self.assertEqual(location["latitude"], 39.9042)
        self.assertEqual(location["longitude"], 116.4074)
        self.assertEqual(location["country"], "中国")
        url, params, timeout = http.calls[0]
        self.assertEqual(
            url, "https://geocoding-api.open-meteo.com/v1/search"
        )
        self.assertEqual(params, {"name": "北京", "language": "zh"})
        self.assertEqual(timeout, 15)

    def test_forecast_summarizes_current_and_two_days(self):
        http = FakeMeteoHTTP()
        http.responses = [
            FakeResponse({
                "timezone": "Asia/Shanghai",
                "current": {
                    "temperature_2m": 21.3,
                    "weather_code": 2,
                    "wind_speed_10m": 12.3,
                },
                "daily": {
                    "time": ["2026-12-22", "2026-12-23"],
                    "temperature_2m_max": [31.2, 30.0],
                    "temperature_2m_min": [22.1, 21.0],
                    "weather_code": [2, 61],
                },
            }),
        ]
        service = OpenMeteoService(http)
        data = service.forecast(39.9042, 116.4074)
        self.assertEqual(data["current"]["temperature_c"], 21.3)
        self.assertEqual(data["current"]["weather"], "局部多云")
        self.assertEqual(data["current"]["wind_speed_kmh"], 12.3)
        self.assertEqual(data["daily"][0]["temp_min_c"], 22.1)
        self.assertEqual(data["daily"][0]["temp_max_c"], 31.2)
        self.assertEqual(data["daily"][1]["weather"], "小雨")

    def test_weather_tool_performs_two_hops_and_builds_chinese_summary(self):
        http = FakeMeteoHTTP()
        result = OpenMeteoService(http).weather_tool({"city": "北京"})
        self.assertEqual(len(http.calls), 2)
        self.assertEqual(result["city"], "北京")
        self.assertEqual(result["current"]["weather_code"], 2)
        self.assertEqual(result["today"]["weather"], "局部多云")
        self.assertEqual(result["tomorrow"]["weather_code"], 61)
        self.assertIn("北京当前 21.3°C", result["summary"])
        self.assertIn("今天 22.1~31.2°C", result["summary"])
        self.assertIn("明天 21.0~30.0°C", result["summary"])
        self.assertIn("api.open-meteo.com/v1/forecast", http.calls[1][0])

    def test_missing_city_is_a_tool_error(self):
        http = FakeMeteoHTTP()
        http.responses[0] = FakeResponse({"results": []})
        service = OpenMeteoService(http)
        with self.assertRaisesRegex(WebSearchError, "未找到城市：北京"):
            service.weather_tool({"city": "北京"})


class WebWeatherRegistrationTest(unittest.TestCase):
    def test_web_weather_is_registered_without_api_key(self):
        registry = ToolRegistry({})
        register_web_tools(
            registry, SimpleNamespace(), open_meteo=FixedWeather()
        )
        spec = registry.get("web.weather")
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual(spec.input_schema["required"], ["city"])
        result = registry.call("web.weather", {"city": "北京"})
        self.assertTrue(result.ok)
        self.assertEqual(result.structured["city"], "北京")
        self.assertIn("晴天", result.content)

    def test_missing_search_provider_key_does_not_block_weather(self):
        environment = {"TAVILY_API_KEY": "", "WEBCHAT_SEARXNG_URL": ""}
        with patch.dict(os.environ, environment):
            self.assertIsInstance(build_search_provider(), UnavailableSearch)
            registry = ToolRegistry({})
            register_web_tools(registry, SimpleNamespace(), open_meteo=FixedWeather())
            self.assertIsNotNone(registry.get("web.weather"))


if __name__ == "__main__":
    unittest.main()
