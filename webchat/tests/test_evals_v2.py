# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from pathlib import Path

from webchat.evals_v2 import (
    evaluate,
    load_cases,
    score_case,
    validate_cases,
)
from webchat.evals_v2_generate import (
    discover_documents,
    sample_documents,
)


def case(**overrides):
    value = {
        "id": "case-1",
        "kb_id": "hr",
        "type": "fact-single",
        "query": "年假一共有多少天？",
        "source_document": "01-假期与考勤.md",
        "expected_document": "01-假期与考勤",
        "expected_keywords": ["年假", "五天"],
        "answer": "五天。",
        "evidence": "年假为五天。",
        "paraphrase_of": "",
        "abstention_reason": "",
    }
    value.update(overrides)
    return value


def hit(title="01-假期与考勤", text="年假为五天", source_uri="/kb/01-假期与考勤.md", score=0.08):
    return {
        "doc_title": title,
        "text": text,
        "source_uri": source_uri,
        "heading_path": "假期",
        "citation": f"《{title}》",
        "doc_id": title,
        "score": score,
    }


def fake_retriever(hits):
    def retrieve(query, kb_id, top_k=6):
        assert top_k == 6
        return {"hits": hits if kb_id == "hr" else []}
    return retrieve


def source_retriever(query, kb_id, top_k=6):
    return {"hits": [hit(source_uri=f"/kb/{kb_id}/01-假期与考勤.md")]}


class TestEvalsV2(unittest.TestCase):
    def test_valid_schema_is_accepted(self):
        cases = [case(), case(id="case-2", type="abstention", source_document=None,
                              expected_document=None, expected_keywords=[], answer="",
                              evidence="", abstention_reason="知识库没有该话题")]
        validated = validate_cases(cases)
        self.assertEqual([item["id"] for item in validated], ["case-1", "case-2"])
        self.assertIsNot(validated[0], cases[0])

    def test_duplicate_and_unknown_type_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid type"):
            validate_cases([case(type="bad")])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            validate_cases([case(), case()])

    def test_abstention_case_is_strictly_negative(self):
        bad = case(
            id="abstain",
            type="abstention",
            source_document="a.md",
            expected_document="a",
            expected_keywords=["a"],
            answer="答案",
            evidence="证据",
            abstention_reason="",
        )
        with self.assertRaisesRegex(ValueError, "abstention"):
            validate_cases([bad])

    def test_load_cases_validates_wrapper(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cases.json"
            payload = {"schema_version": 2, "cases": [case()]}
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(load_cases(path)[0]["id"], "case-1")
            payload["schema_version"] = 1
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "schema"):
                load_cases(path)

    def test_exact_document_hit_is_rank_one(self):
        result = score_case(case(), fake_retriever([hit()]))
        self.assertTrue(result["hit"])
        self.assertEqual(result["rank"], 1)
        self.assertEqual(result["match"], "document")

    def test_keyword_hit_and_ranking_mrr(self):
        first = case(id="first")
        second = case(id="second")
        results = evaluate(
            lambda query, kb_id, top_k: {
                "hits": [
                    hit(title="unrelated", text="nothing", source_uri="/tmp/unrelated.md"),
                    hit(title="another", text="年假规则是五天", source_uri="/tmp/another.md"),
                ]
            },
            [first, second],
        )
        self.assertEqual(results["metrics"]["hit_rate"], 1.0)
        self.assertEqual(results["metrics"]["mrr"], 0.5)
        self.assertEqual([item["rank"] for item in results["cases"]], [2, 2])

    def test_kb_isolation_and_miss(self):
        misses = hit(title="unrelated", text="nothing", source_uri="/tmp/unrelated.md")
        result = evaluate(fake_retriever([misses]), [case()])
        self.assertEqual(result["metrics"]["hit_rate"], 0.0)
        self.assertEqual(result["by_kb"]["hr"]["hits"], 0)

    def test_abstention_threshold(self):
        abstain = case(
            id="abstain",
            kb_id="personal",
            type="abstention",
            query="火星移民签证要准备什么？",
            source_document=None,
            expected_document=None,
            expected_keywords=[],
            answer="",
            evidence="",
            abstention_reason="库中没有火星移民话题",
        )
        rejected = evaluate(
            lambda query, kb_id, top_k: {"hits": [hit(score=0.01)]}, [abstain]
        )
        accepted_hit = evaluate(
            lambda query, kb_id, top_k: {"hits": [hit(score=0.5)]}, [abstain]
        )
        self.assertEqual(rejected["metrics"]["abstention_accuracy"], 1.0)
        self.assertEqual(accepted_hit["metrics"]["abstention_accuracy"], 0.0)

    def test_kb_and_type_matrix_report(self):
        abstain = case(
            id="abstain",
            kb_id="personal",
            type="abstention",
            query="南极旅游保险怎么理赔？",
            source_document=None,
            expected_document=None,
            expected_keywords=[],
            answer="",
            evidence="",
            abstention_reason="库中没有南极保险理赔",
        )
        report = evaluate(
            source_retriever,
            [case(), case(id="engineering", kb_id="engineering"), abstain],
        )
        self.assertEqual(report["matrix"]["hr"]["fact-single"]["cases"], 1)
        self.assertEqual(report["matrix"]["personal"]["abstention"]["abstention_cases"], 1)
        self.assertEqual(report["by_type"]["fact-single"]["hit_rate"], 1.0)
        self.assertTrue(
            all(row["mrr"] == 1.0 for row in report["by_kb"].values() if row["retrieval_cases"])
        )
        self.assertEqual(report["totals"]["retrieval_cases"], 2)

    def test_document_discovery_and_stratified_sampling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for kb_id in ("product", "engineering", "hr", "common"):
                (root / kb_id).mkdir(parents=True)
                (root / kb_id / "doc.md").write_text("# 文档\n内容", encoding="utf-8")
            personal = root / "personal"
            (personal / "history").mkdir(parents=True)
            (personal / "ai").mkdir()
            for index in range(8):
                (personal / "history" / f"{index}.md").write_text("# 历史\n内容", encoding="utf-8")
            for index in range(2):
                (personal / "ai" / f"{index}.md").write_text("# AI\n内容", encoding="utf-8")
            documents = discover_documents(root)
            selected = sample_documents(documents, personal_target=3)
            self.assertEqual(len(documents), 14)
            self.assertEqual(
                sum(item.kb_id != "personal" for item in selected), 4
            )
            self.assertEqual(
                sum(item.kb_id == "personal" for item in selected), 3
            )
            self.assertTrue(
                all(item.section in {"history", "ai"} for item in selected if item.kb_id == "personal")
            )


if __name__ == "__main__":
    unittest.main()
