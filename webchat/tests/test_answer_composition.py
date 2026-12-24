"""Contract tests for generative, cited RAG answer composition."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from kb.answer import ANSWER_VERSION, build_prompt, synthesize
from kb.retrieval import ChunkHit, RetrievalResult
from webchat.semantic_cache import ANSWER_VERSION as CACHE_ANSWER_VERSION, cache_query, normalize_query


class ChatRecorder:
    def __init__(self, response):
        self.response = response
        self.systems = []
        self.users = []

    def complete(self, system, user, **kwargs):
        self.systems.append(system)
        self.users.append(user)
        return self.response


class Provider:
    is_mock = False
    kind = "test"

    def __init__(self, response):
        self.chat = ChatRecorder(response)


def result():
    hits = [
        ChunkHit("c1", "d1", "政策", "远程办公", "公司支持每周两天远程办公。", 0.9),
        ChunkHit("c2", "d2", "设备", "设备申请", "远程设备由IT部门统一申请。", 0.8),
    ]
    rr = RetrievalResult(query="远程办公怎么执行", hits=hits)
    return rr


class AnswerCompositionTest(unittest.TestCase):
    def test_prompt_requires_three_to_six_composed_sentences(self):
        prompt, citations = build_prompt("远程办公怎么执行", result())
        self.assertEqual([c.index for c in citations], [1, 2])
        self.assertIn("证据：", prompt)
        self.assertIn("[1] KB文档", prompt)
        self.assertIn("3 到 6 个完整中文句子", build_prompt.__globals__["SYSTEM_PROMPT"])
        self.assertIn("知识库未覆盖", build_prompt.__globals__["SYSTEM_PROMPT"])

    def test_generative_answer_keeps_inline_citations(self):
        text = "公司允许每周两天远程办公 [1]。相关设备需要向IT部门申请 [2]。"
        provider = Provider(text)
        answer = synthesize("远程办公怎么执行", result(), provider, {})
        self.assertEqual(answer.text, text)
        self.assertEqual([c.chunk_id for c in answer.citations], ["c1", "c2"])
        self.assertEqual(answer.mode, "llm")
        self.assertEqual(len(provider.chat.systems), 1)

    def test_answer_version_is_shared_and_changes_cache_key(self):
        self.assertEqual(ANSWER_VERSION, "v2")
        self.assertEqual(CACHE_ANSWER_VERSION, ANSWER_VERSION)
        key = cache_query("北极星项目的负责人是谁?")
        self.assertNotEqual(key, normalize_query("北极星项目的负责人是谁?"))
        self.assertTrue(key.endswith("::answer-v2"))

    def test_deployed_configs_disable_corrective_and_keep_rerank_off(self):
        root = Path(__file__).parents[1]
        for name in ("kb.config.json", "kb.config.local.json"):
            config = json.loads((root / name).read_text(encoding="utf-8"))
            self.assertFalse(config["retrieval"]["use_corrective"], name)
            self.assertFalse(config["retrieval"]["use_rerank"], name)
            self.assertFalse(config["retrieval"]["use_web_fallback"], name)


if __name__ == "__main__":
    unittest.main()
