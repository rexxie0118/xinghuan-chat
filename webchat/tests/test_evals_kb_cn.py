# -*- coding: utf-8 -*-
import unittest

from webchat.evals_kb_cn import EVAL_CASES, evaluate


def fake_retriever(hit_map):
    def retriever(query, top_k=6):
        return hit_map.get(query, [])[:top_k]
    return retriever


class TestEvalsKbCn(unittest.TestCase):
    def test_all_hit_rank1(self):
        m = {c["query"]: [{"doc_title": c["doc_hint"], "text": c["expect_any"][0]}] for c in EVAL_CASES}
        r = evaluate(fake_retriever(m))
        self.assertEqual(r["hit_rate"], 1.0)
        self.assertTrue(all(c["rank"] == 1 for c in r["cases"]))

    def test_rank2_mrr_half(self):
        m = {c["query"]: [{"doc_title": "x", "text": "无关"},
                          {"doc_title": c["doc_hint"], "text": c["expect_any"][0]}] for c in EVAL_CASES}
        r = evaluate(fake_retriever(m))
        self.assertTrue(all(c["rank"] == 2 for c in r["cases"]))
        self.assertEqual(r["mrr"], 0.5)

    def test_all_miss(self):
        m = {c["query"]: [{"doc_title": "x", "text": "无关内容"}] for c in EVAL_CASES}
        r = evaluate(fake_retriever(m))
        self.assertEqual(r["hit_rate"], 0.0)
        self.assertEqual(r["mrr"], 0.0)

    def test_hit_missing_keyword(self):
        m = {c["query"]: [{"doc_title": "无", "text": "完全无关"}] for c in EVAL_CASES}
        r = evaluate(fake_retriever(m))
        self.assertTrue(all(c["hit"] is False for c in r["cases"]))


if __name__ == "__main__":
    unittest.main()
