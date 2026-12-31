"""context_tree: two-pass DAG summary + branch graph + degradation guards."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from kb.context_assembler import ContextAssembler
from webchat.context_tree import ContextTree, build_context_tree
from webchat.db import connect, init_db

TREE_CFG = {
    "enabled": True,
    "keep_turns": 6,
    "leaf_chunk_tokens": 200,
    "leaf_min_fanout": 2,
    "condensed_min_fanout": 2,
    "incremental_max_depth": 1,
    "branch_similarity_threshold": 0.35,
    "branch_consecutive_rounds": 2,
    "branch_max_label_len": 12,
    "max_branch_lines": 5,
}


class FakeChat:
    """Routes by system prompt: summary JSON vs. branch label."""

    model = "fake-model"

    def __init__(self, *, summary="摘要：项目预算 5 万，负责人林晓，计划周五交付。",
                 entities=None, label="项目", raises=None, reply_fn=None):
        self.summary = summary
        self.entities = entities if entities is not None else ["林晓", "项目A"]
        self.label = label
        self.raises = raises
        self.reply_fn = reply_fn
        self.calls = 0
        self.systems: list[str] = []
        self.prompts: list[str] = []

    def complete(self, system, prompt, *, max_tokens=300, **_kw):
        self.calls += 1
        self.systems.append(system)
        self.prompts.append(prompt)
        if self.raises is not None:
            raise self.raises
        if self.reply_fn is not None:
            return self.reply_fn(system, prompt)
        if "标签器" in system:
            return self.label
        return json.dumps(
            {"summary": self.summary, "topic_label": "项目", "entities": self.entities},
            ensure_ascii=False,
        )


class FakeEmbedder:
    """Deterministic topic vectors so branch similarity is under test control."""

    model = "fake-embed"
    dim = 4

    TOPICS = {
        "预算": [1.0, 0.0, 0.0, 0.0],
        "旅行": [0.0, 1.0, 0.0, 0.0],
        "招聘": [0.0, 0.0, 1.0, 0.0],
    }

    def embed(self, texts):
        rows = []
        for text in texts:
            vec = [0.0, 0.0, 0.0, 0.0]
            for topic, value in self.TOPICS.items():
                if topic in text:
                    vec = value
                    break
            rows.append(vec)
        return np.asarray(rows, dtype="float32")


def settings_with_db(path: Path, **extra):
    base = {
        "context_max_tokens": 12000,
        "context_reserve_tokens": 1200,
        "db_path": path,
    }
    base.update(extra)
    return SimpleNamespace(**base)


def build_history(turns: int = 30) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    for index in range(turns):
        messages.append({
            "id": f"m{index * 2}",
            "role": "user",
            "content": f"第{index + 1}轮：讨论项目进度，负责人林晓确认预算 5 万，计划周五交付。" + "明细" * 12,
        })
        messages.append({
            "id": f"m{index * 2 + 1}",
            "role": "assistant",
            "content": f"已记录第{index + 1}轮结论：预算 5 万元，负责人林晓。" + "说明" * 12,
        })
    return messages


def build_branch_history() -> list[dict[str, str]]:
    """Main(预算 1-20) → branch1(旅行 21-30) → main(31-50) → branch2(招聘 51-60)."""
    messages: list[dict[str, str]] = []
    seq = 0

    def turn(role: str, content: str) -> None:
        nonlocal seq
        messages.append({"id": f"m{seq}", "role": role, "content": content})
        seq += 1

    for r in range(1, 21):
        turn("user", f"第{r}轮：讨论项目A预算，负责人林晓。预算金额 5 万。" + "明细" * 8)
        turn("assistant", f"已记录第{r}轮预算结论。")
    for r in range(21, 31):
        turn("user", f"第{r}轮：旅行计划，想去海南旅行看海。" + "行程" * 8)
        turn("assistant", "已记录旅行计划。")
    for r in range(31, 51):
        turn("user", f"第{r}轮：回到项目A预算，负责人林晓决定周五交付。" + "决定" * 8)
        turn("assistant", "已记录预算决定。")
    for r in range(51, 61):
        turn("user", f"第{r}轮：招聘计划，需要招前端工程师。" + "招聘" * 8)
        turn("assistant", "已记录招聘。")
    return messages


class ContextTreeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "webchat.sqlite3"
        init_db(self.db_path)
        self.conn = connect(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _tree(self, chat=None, embedder=None, cfg=None):
        return ContextTree(self.conn, chat=chat, embedder=embedder, cfg=cfg or TREE_CFG)

    # ------------------------------------------------------------ two-pass

    def test_two_pass_compaction_and_lineage(self):
        history = build_history(30)
        tree = self._tree(chat=FakeChat(), embedder=FakeEmbedder())
        outcome = tree.assemble("conv-1", history)

        nodes = outcome["nodes"]
        leaves = [n for n in nodes if n["depth"] == 0]
        condensed = [n for n in nodes if n["depth"] >= 1]
        self.assertTrue(leaves, "leaf pass should create depth0 nodes")
        self.assertTrue(condensed, "condensed pass should create depth>=1 nodes")
        self.assertTrue(outcome["llm_called"])
        self.assertFalse(outcome["degraded"])

        # Lineage: every node's source ids trace back to real message ids.
        history_ids = {m["id"] for m in history}
        for node in nodes:
            self.assertTrue(set(node["source_message_ids"]) <= history_ids)
            self.assertTrue(node["source_message_ids"], "node must carry lineage")
        # Condensed lineage is a non-empty subset of the union of leaf lineage.
        leaf_sources = {sid for n in leaves for sid in n["source_message_ids"]}
        condensed_sources = {sid for n in condensed for sid in n["source_message_ids"]}
        self.assertTrue(condensed_sources)
        self.assertTrue(condensed_sources <= leaf_sources)

        # Render contains the v2 section labels.
        self.assertIn("[主线摘要]", outcome["text"])
        self.assertIn("[最近对话]", outcome["text"])

    def test_fresh_tail_not_compressed(self):
        history = build_history(30)
        tree = self._tree(chat=FakeChat(), embedder=FakeEmbedder())
        outcome = tree.assemble("conv-tail", history)

        tail_ids = {m["id"] for m in outcome["fresh_tail"]}
        self.assertEqual(len(outcome["fresh_tail"]), 12)  # 6 turns × 2
        for node in outcome["nodes"]:
            if node["kind"] == "leaf":
                self.assertFalse(
                    set(node["source_message_ids"]) & tail_ids,
                    "fresh tail messages must not be compressed",
                )
        # Tail stays verbatim in the rendered block.
        self.assertIn("第30轮", outcome["text"])
        self.assertNotIn("第1轮：讨论项目进度", outcome["text"])

    def test_watermark_idempotent(self):
        history = build_history(30)
        chat = FakeChat()
        first = self._tree(chat=chat, embedder=FakeEmbedder()).assemble("conv-2", history)
        self.assertTrue(first["nodes_created"] > 0)
        self.assertTrue(first["llm_called"])

        # Re-assemble with the same history: no new nodes, no LLM calls.
        second = self._tree(chat=FakeChat(), embedder=FakeEmbedder()).assemble("conv-2", history)
        self.assertEqual(second["nodes_created"], 0)
        self.assertFalse(second["llm_called"])
        self.assertEqual(second["watermark"], first["watermark"])
        self.assertFalse(second["degraded"])

    def test_llm_failure_degrades_to_fresh_tail(self):
        history = build_history(30)
        tree = self._tree(
            chat=FakeChat(raises=RuntimeError("provider down")), embedder=FakeEmbedder()
        )
        outcome = tree.assemble("conv-3", history)
        self.assertTrue(outcome["degraded"])
        self.assertEqual(outcome["nodes"], [])
        self.assertTrue(outcome["fresh_tail"])
        self.assertIn("[最近对话]", outcome["text"])
        self.assertIn("第30轮", outcome["text"])
        self.assertNotIn("第1轮：讨论项目进度", outcome["text"])

    # ------------------------------------------------------- branch graph

    def test_branch_open_and_switch_back(self):
        history = build_branch_history()
        tree = self._tree(chat=FakeChat(), embedder=FakeEmbedder())
        outcome = tree.assemble("conv-branch", history)

        branches = outcome["branches"]
        self.assertGreaterEqual(len(branches), 3, "main + 2 side branches expected")
        by_id = {b["branch_id"]: b for b in branches}
        # All branches get a label.
        self.assertTrue(all(b["label"] for b in branches))
        # parent chain proves the stack-based switch back to main (0).
        self.assertEqual(by_id["0"]["parent_branch_id"], "")
        self.assertEqual(by_id["1"]["parent_branch_id"], "0")
        self.assertEqual(by_id["2"]["parent_branch_id"], "0")
        # Current branch is the last-opened (招聘).
        self.assertEqual(outcome["current_branch_id"], "2")
        self.assertEqual(by_id["2"]["status"], "active")
        self.assertEqual(by_id["0"]["status"], "dormant")

    def test_entity_edges_shared_entities(self):
        tree = ContextTree(None, cfg=TREE_CFG)
        tree._nodes = {
            "a": {"branch_id": "0", "entities": ["林晓", "项目A"], "depth": 0},
            "b": {"branch_id": "1", "entities": ["林晓", "旅行"], "depth": 0},
        }
        edges = tree._entity_edges()
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["a"], "0")
        self.assertEqual(edges[0]["b"], "1")
        self.assertEqual(edges[0]["shared"], ["林晓"])
        self.assertEqual(edges[0]["weight"], 1)

    def test_entity_edges_from_assembly(self):
        history = build_branch_history()
        tree = self._tree(chat=FakeChat(entities=["林晓"]), embedder=FakeEmbedder())
        outcome = tree.assemble("conv-edge", history)
        self.assertTrue(outcome["entity_edges"], "shared entity should produce an edge")
        for edge in outcome["entity_edges"]:
            self.assertIn("林晓", edge["shared"])
            self.assertGreaterEqual(edge["weight"], 1)

    # --------------------------------------------------------- assembler

    def _assembler(self, chat=None, kb=None, **settings_kw):
        return ContextAssembler(
            settings_with_db(self.db_path, **settings_kw),
            kb=kb,
            db_connector=connect,
            chat_provider=chat,
        )

    def _kb(self, context_tree):
        return SimpleNamespace(cfg={
            "history_compact": {"enabled": True, "threshold": 1200, "keep_turns": 6},
            "context_tree": context_tree,
        })

    def test_disabled_switch_keeps_v1_output(self):
        chat = FakeChat()
        kb = self._kb({"enabled": False})
        assembler = self._assembler(chat, kb=kb)
        context = assembler.assemble(
            "现在进展如何",
            mode="rag",
            user={"id": "u1"},
            history=build_history(30),
            conversation={"id": "conv-v1"},
            result={"hits": [], "graph": {}},
        )
        # v1 labels only; the tree sections must not appear.
        self.assertIn("早期对话摘要：", context.text)
        self.assertIn("近期对话历史：", context.text)
        self.assertNotIn("[主线摘要]", context.text)
        self.assertNotIn("[最近对话]", context.text)
        self.assertIn("history_compact", context.settings)
        self.assertNotIn("context_tree", context.settings)

    def test_enabled_switch_uses_tree_format(self):
        chat = FakeChat()
        kb = self._kb(TREE_CFG)
        assembler = self._assembler(chat, kb=kb)
        context = assembler.assemble(
            "现在进展如何",
            mode="rag",
            user={"id": "u1"},
            history=build_history(30),
            conversation={"id": "conv-tree"},
            result={"hits": [], "graph": {}},
        )
        self.assertIn("[主线摘要]", context.text)
        self.assertIn("[最近对话]", context.text)
        self.assertNotIn("早期对话摘要：", context.text)
        self.assertIn("context_tree", context.settings)
        meta = context.settings["context_tree"]
        self.assertTrue(meta["enabled"])
        self.assertGreater(meta["nodes_created"], 0)

    def test_build_context_tree_helper_never_raises(self):
        outcome = build_context_tree(
            self.conn,
            "conv-helper",
            build_history(30),
            chat=FakeChat(raises=RuntimeError("boom")),
            embedder=FakeEmbedder(),
            cfg=TREE_CFG,
        )
        self.assertTrue(outcome["degraded"])


if __name__ == "__main__":
    unittest.main()
