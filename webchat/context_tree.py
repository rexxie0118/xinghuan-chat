"""上下文树 + 支线图（DAG 摘要 + 支线检测）——上下文管理 v2。

v1（``conversation_compact``）把较早对话压成一条滚动摘要；本模块把「单条摘要」
升级为树（DAG）+ 图（支线/实体关系）：

* **leaf pass** —— fresh tail 之外的未压缩消息按 token 预算分块 → depth0 叶子节点，
  记录来源消息谱系（任何节点都能下钻回原文）。
* **condensed pass** —— 同支线同层节点凑够 fanout → 合并成 depth+1 摘要节点；
  每次装配最多提升 ``incremental_max_depth`` 层（控延迟）。
* **支线检测** —— 每条 user 消息用 kb provider 的本地 embedding 编码，与当前支线
  topic 向量比较，相似度低于阈值持续 N 轮 → 新支线；切回旧支线走栈式。
* **跨支线实体边** —— 共享实体 ≥1 建边（内存结构，不建新表）。

设计约束（与 ``conversation_compact`` 一致）：

* **水位线幂等** —— ``covered_until_message_id`` 防止同一批消息重复压缩。
* **绝不阻塞回答** —— LLM 失败/超时 → 本轮不建节点、保留原文（P4）。
* **零回归** —— 关闭 ``context_tree.enabled`` 时装配行为与 v1 完全一致（P3）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter
from typing import Any, Sequence

import numpy as np

from kb.context_budget import estimate_messages
from kb.providers.base import cosine
from .conversation_compact import message_key

LOG = logging.getLogger("webchat.context_tree")

KIND_LEAF = "leaf"
KIND_CONDENSED = "condensed"

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "keep_turns": 6,
    "leaf_chunk_tokens": 800,
    "leaf_min_fanout": 4,
    "condensed_min_fanout": 3,
    "incremental_max_depth": 1,
    "branch_similarity_threshold": 0.35,
    "branch_consecutive_rounds": 2,
    "branch_max_label_len": 12,
    "max_branch_lines": 5,
}

_LEAF_SYSTEM = """你是对话摘要器：把一段较早的原始对话压缩成中文摘要，供后续回答作为背景。
硬性约束：
1. 用一到三句话（不超过 200 字）概括；
2. 必须逐字保留：人名、数字/金额、日期、关键决定、未决问题与结论；
3. 提取 1-8 个实体（人名/项目/组织/地点）；
4. 只输出一个 JSON 对象：{"summary": "...", "topic_label": "...", "entities": ["..."]}。"""

_CONDENSED_SYSTEM = """你是摘要合并器：把同一支线下若干相邻的摘要合并成一段更短的中文摘要。
硬性约束：
1. 用一到三句话概括，保留人名、数字/金额、日期、决定、未决问题；
2. 提取 1-8 个实体；
3. 只输出一个 JSON 对象：{"summary": "...", "topic_label": "...", "entities": ["..."]}。"""

_LABEL_SYSTEM = """你是话题标签器：给一段对话一个不超过 12 字的中文主题标签。
只输出标签本身，不要引号、不要解释。"""

_CREATE_NODES = """
CREATE TABLE IF NOT EXISTS conversation_nodes (
    node_id                  TEXT PRIMARY KEY,
    conversation_id          TEXT NOT NULL,
    depth                    INTEGER NOT NULL DEFAULT 0,
    kind                     TEXT NOT NULL DEFAULT 'leaf',
    parent_id                TEXT NOT NULL DEFAULT '',
    child_ids                TEXT NOT NULL DEFAULT '[]',
    source_message_ids       TEXT NOT NULL DEFAULT '[]',
    branch_id                TEXT NOT NULL DEFAULT '0',
    summary_text             TEXT NOT NULL DEFAULT '',
    tokens                   INTEGER NOT NULL DEFAULT 0,
    topic_label              TEXT NOT NULL DEFAULT '',
    entities                 TEXT NOT NULL DEFAULT '[]',
    covered_until_message_id TEXT NOT NULL DEFAULT '',
    created_at               TEXT NOT NULL DEFAULT ''
)
"""

_CREATE_BRANCHES = """
CREATE TABLE IF NOT EXISTS conversation_branches (
    conversation_id  TEXT NOT NULL,
    branch_id        TEXT NOT NULL,
    label            TEXT NOT NULL DEFAULT '',
    parent_branch_id TEXT NOT NULL DEFAULT '',
    opened_at        TEXT NOT NULL DEFAULT '',
    last_active_at   TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'active',
    PRIMARY KEY (conversation_id, branch_id)
)
"""

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def _now_iso() -> str:
    from .util import iso

    return iso()


def _extract_json(raw: Any) -> dict[str, Any]:
    """Parse the first JSON object in an LLM reply (code fences / prose tolerated)."""
    text = str(raw or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except (ValueError, TypeError):
        pass
    start = text.find("{")
    if start < 0:
        return {}
    depth = 0
    in_str = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(text[start : i + 1])
                except (ValueError, TypeError):
                    return {}
                return obj if isinstance(obj, dict) else {}
    return {}


def _parse_json_list(raw: Any) -> list[str]:
    try:
        obj = json.loads(str(raw or "") or "[]")
    except (ValueError, TypeError):
        return []
    if not isinstance(obj, list):
        return []
    return [str(item).strip() for item in obj if str(item).strip()]


def _clean_text(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return " ".join(text.split())


def _clean_label(raw: Any, limit: int = 12) -> str:
    text = str(raw or "").strip()
    text = text.strip("\"'“”「」《》")
    text = " ".join(text.split())
    if text.startswith("标签"):
        text = text[len("标签"):].strip("：: ").strip()
    return text[:limit]


def _format_transcript(messages: Sequence[dict[str, Any]], limit_chars: int = 6000) -> str:
    lines: list[str] = []
    for message in messages:
        role = "用户" if message.get("role") == "user" else "助手"
        text = " ".join(str(message.get("content") or "").split())
        if text:
            lines.append(f"{role}：{text[:500]}")
    out = "\n".join(lines)
    if len(out) > limit_chars:
        out = out[-limit_chars:]
    return out


def _high_freq_keyword(text: str, fallback: str = "话题") -> str:
    """Fallback topic/branch label: most frequent CJK bigram."""
    cjk = _CJK_RE.findall(text)
    if len(cjk) < 2:
        return fallback
    counter: Counter[str] = Counter()
    for i in range(len(cjk) - 1):
        counter[cjk[i] + cjk[i + 1]] += 1
    if not counter:
        return fallback
    return counter.most_common(1)[0][0]


def _rolling_mean(old: Any, new: Any, alpha: float = 0.7) -> Any:
    if old is None:
        return new
    if new is None:
        return old
    return (alpha * np.asarray(old, dtype="float32") + (1 - alpha) * np.asarray(new, dtype="float32")).astype("float32")


class ContextTree:
    """Two-pass DAG summarizer + branch/entity graph over a conversation history.

    ``assemble`` never raises: any storage or LLM failure degrades to keeping the
    fresh tail verbatim (and truncating older turns), mirroring v1.
    """

    def __init__(
        self,
        conn: Any = None,
        *,
        chat: Any = None,
        embedder: Any = None,
        cfg: dict[str, Any] | None = None,
    ) -> None:
        self.conn = conn
        self.chat = chat
        self.embedder = embedder
        self.cfg = {**DEFAULT_CONFIG, **(cfg or {})}
        self._tables_ready = False
        self._nodes: dict[str, dict[str, Any]] = {}
        self._branches: dict[str, dict[str, Any]] = {}
        self._message_branch: dict[str, str] = {}
        self._branch_stack: list[str] = []
        self._msg_pos: dict[str, int] = {}
        self._llm_called = False
        self._llm_failed = False

    # ------------------------------------------------------------ storage

    def _ensure_tables(self) -> bool:
        if self.conn is None:
            return False
        if self._tables_ready:
            return True
        if getattr(self.conn, "is_postgres", False):
            # Runtime PG roles are non-DDL; the owner creates the tables
            # (same convention as conversation_compacts / kb tables).
            self._tables_ready = True
            return True
        try:
            with self.conn:
                self.conn.execute(_CREATE_NODES)
                self.conn.execute(_CREATE_BRANCHES)
            self._tables_ready = True
            return True
        except Exception:  # noqa: BLE001 - missing DDL privilege must degrade, not fail
            return False

    def _load_state(self, conversation_id: str) -> None:
        self._nodes = {}
        self._branches = {}
        if not conversation_id or self.conn is None or not self._ensure_tables():
            return
        try:
            rows = self.conn.execute(
                "SELECT * FROM conversation_nodes WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchall()
            for row in rows:
                node = dict(row)
                node["child_ids"] = _parse_json_list(node.get("child_ids"))
                node["source_message_ids"] = _parse_json_list(node.get("source_message_ids"))
                node["entities"] = _parse_json_list(node.get("entities"))
                node["depth"] = int(node.get("depth") or 0)
                node["tokens"] = int(node.get("tokens") or 0)
                self._nodes[str(node["node_id"])] = node
            rows = self.conn.execute(
                "SELECT * FROM conversation_branches WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchall()
            for row in rows:
                self._branches[str(row["branch_id"])] = dict(row)
        except Exception as exc:  # noqa: BLE001 - storage is optional
            LOG.warning("context tree load failed for %s: %s", conversation_id, exc)
            self._nodes = {}
            self._branches = {}

    def _upsert_node(self, node: dict[str, Any]) -> None:
        self.conn.execute(
            """
            INSERT INTO conversation_nodes
                (node_id, conversation_id, depth, kind, parent_id, child_ids,
                 source_message_ids, branch_id, summary_text, tokens, topic_label,
                 entities, covered_until_message_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(node_id) DO UPDATE SET
                parent_id = excluded.parent_id,
                child_ids = excluded.child_ids,
                source_message_ids = excluded.source_message_ids,
                branch_id = excluded.branch_id,
                summary_text = excluded.summary_text,
                tokens = excluded.tokens,
                topic_label = excluded.topic_label,
                entities = excluded.entities,
                covered_until_message_id = excluded.covered_until_message_id,
                created_at = excluded.created_at
            """,
            (
                node["node_id"], node["conversation_id"], int(node["depth"]), node["kind"],
                node.get("parent_id") or "", json.dumps(node.get("child_ids") or [], ensure_ascii=False),
                json.dumps(node.get("source_message_ids") or [], ensure_ascii=False),
                node.get("branch_id") or "0", node.get("summary_text") or "",
                int(node.get("tokens") or 0), node.get("topic_label") or "",
                json.dumps(node.get("entities") or [], ensure_ascii=False),
                node.get("covered_until_message_id") or "", node.get("created_at") or "",
            ),
        )

    def _upsert_branch(self, branch: dict[str, Any]) -> None:
        self.conn.execute(
            """
            INSERT INTO conversation_branches
                (conversation_id, branch_id, label, parent_branch_id, opened_at,
                 last_active_at, status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(conversation_id, branch_id) DO UPDATE SET
                label = excluded.label,
                parent_branch_id = excluded.parent_branch_id,
                last_active_at = excluded.last_active_at,
                status = excluded.status
            """,
            (
                branch["conversation_id"], branch["branch_id"], branch.get("label") or "",
                branch.get("parent_branch_id") or "", branch.get("opened_at") or "",
                branch.get("last_active_at") or "", branch.get("status") or "active",
            ),
        )

    def _persist(self) -> None:
        if self.conn is None or not self._ensure_tables():
            return
        try:
            with self.conn:
                for node in self._nodes.values():
                    self._upsert_node(node)
                for branch in self._branches.values():
                    self._upsert_branch(branch)
        except Exception as exc:  # noqa: BLE001 - storage failure is soft
            LOG.warning("context tree persist failed: %s", exc)

    # ------------------------------------------------------------- LLM

    def _llm_json(self, system: str, user: str, *, max_tokens: int = 400) -> dict[str, Any] | None:
        complete = getattr(self.chat, "complete", None) if self.chat is not None else None
        if complete is None:
            self._llm_failed = True
            return None
        self._llm_called = True
        try:
            raw = complete(system, user, max_tokens=max_tokens)
        except Exception as exc:  # noqa: BLE001 - summarization is best-effort
            LOG.warning("context tree LLM call failed: %s", exc)
            self._llm_failed = True
            return None
        data = _extract_json(raw)
        if not data:
            self._llm_failed = True
            return None
        return data

    def _llm_label(self, messages: Sequence[dict[str, Any]]) -> str:
        complete = getattr(self.chat, "complete", None) if self.chat is not None else None
        if complete is None:
            return ""
        transcript = _format_transcript(list(messages)[:20], limit_chars=2000)
        if not transcript.strip():
            return ""
        self._llm_called = True
        try:
            raw = complete(_LABEL_SYSTEM, transcript, max_tokens=32)
        except Exception as exc:  # noqa: BLE001 - label is best-effort
            LOG.warning("context tree branch label failed: %s", exc)
            self._llm_failed = True
            return ""
        return _clean_label(raw, int(self.cfg["branch_max_label_len"]))

    # ------------------------------------------------------- branch graph

    def _embed(self, text: str) -> Any:
        if self.embedder is None or not hasattr(self.embedder, "embed"):
            return None
        try:
            matrix = self.embedder.embed([text])
            return np.asarray(matrix[0], dtype="float32")
        except Exception as exc:  # noqa: BLE001 - embedding is best-effort
            LOG.warning("context tree embedding failed: %s", exc)
            return None

    def _detect_branches(self, conversation_id: str, items: Sequence[dict[str, Any]]) -> None:
        persisted = {bid: dict(branch) for bid, branch in self._branches.items()}
        self._branches = {}
        self._branch_stack = []
        self._message_branch = {}
        threshold = float(self.cfg["branch_similarity_threshold"])
        rounds_needed = max(1, int(self.cfg["branch_consecutive_rounds"]))
        now = _now_iso()
        next_id = 0

        def new_branch(parent: str, first_vec: Any) -> dict[str, Any]:
            nonlocal next_id
            bid = str(next_id)
            next_id += 1
            existing = persisted.get(bid) or {}
            branch = {
                "conversation_id": conversation_id,
                "branch_id": bid,
                "label": existing.get("label") or "",
                "parent_branch_id": parent,
                "opened_at": existing.get("opened_at") or now,
                "last_active_at": now,
                "status": "active",
                "topic_vec": first_vec,
                "message_count": 0,
            }
            self._branches[bid] = branch
            return branch

        current: dict[str, Any] | None = None
        streak = 0
        for message in items:
            if message.get("role") != "user":
                continue
            vec = self._embed(str(message.get("content") or ""))
            if current is None:
                current = new_branch("", vec)
                self._branch_stack.append(current["branch_id"])
            else:
                sim = cosine(vec, current.get("topic_vec")) if (vec is not None and current.get("topic_vec") is not None) else 1.0
                if sim >= threshold or vec is None:
                    streak = 0
                    current["topic_vec"] = _rolling_mean(current.get("topic_vec"), vec)
                else:
                    streak += 1
                    if streak >= rounds_needed:
                        target = self._best_dormant_match(vec)
                        if target is not None:
                            self._reactivate(current, target)
                            current = target
                            current["topic_vec"] = _rolling_mean(current.get("topic_vec"), vec)
                        else:
                            parent = current["branch_id"]
                            new = new_branch(parent, vec)
                            current["status"] = "dormant"
                            self._branch_stack.append(new["branch_id"])
                            current = new
                        streak = 0
            current["message_count"] += 1
            current["last_active_at"] = now
            self._message_branch[message_key(message)] = current["branch_id"]

        # Ensure every message (including assistant) maps to a branch for leaf pass.
        # Assistant messages belong to the branch of their preceding user message.
        last_branch = current["branch_id"] if current is not None else "0"
        for message in items:
            key = message_key(message)
            if key not in self._message_branch:
                self._message_branch[key] = last_branch
            else:
                last_branch = self._message_branch[key]

    def _best_dormant_match(self, vec: Any) -> dict[str, Any] | None:
        if vec is None:
            return None
        threshold = float(self.cfg["branch_similarity_threshold"])
        best: dict[str, Any] | None = None
        best_sim = threshold
        for branch in self._branches.values():
            if branch["status"] != "dormant" or branch.get("topic_vec") is None:
                continue
            sim = cosine(vec, branch["topic_vec"])
            if sim >= best_sim:
                best_sim = sim
                best = branch
        return best

    def _reactivate(self, old_current: dict[str, Any], target: dict[str, Any]) -> None:
        old_current["status"] = "dormant"
        target["status"] = "active"
        while self._branch_stack and self._branch_stack[-1] != target["branch_id"]:
            self._branch_stack.pop()
        if not self._branch_stack or self._branch_stack[-1] != target["branch_id"]:
            self._branch_stack.append(target["branch_id"])

    def _finalize_branch_labels(self, items: Sequence[dict[str, Any]]) -> None:
        limit = int(self.cfg["branch_max_label_len"])
        for branch in self._branches.values():
            if branch.get("label"):
                continue
            user_messages = [
                m for m in items
                if m.get("role") == "user"
                and self._message_branch.get(message_key(m)) == branch["branch_id"]
            ]
            label = self._llm_label(user_messages)
            if not label:
                text = " ".join(str(m.get("content") or "") for m in user_messages)
                label = _high_freq_keyword(text)
            branch["label"] = label[:limit] if label else ""

    # ------------------------------------------------------- leaf / condensed

    def _watermark(self) -> str:
        # The watermark must follow conversation order (list position), not
        # lexicographic message-key order ("m8" > "m47" lexicographically).
        pos = self._msg_pos
        best_key = ""
        best_pos = -1
        for node in self._nodes.values():
            key = str(node.get("covered_until_message_id") or "")
            if not key:
                continue
            p = pos.get(key, -1)
            if p > best_pos:
                best_pos = p
                best_key = key
        return best_key

    def _fresh_tail(self, items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        keep_messages = max(2, int(self.cfg["keep_turns"]) * 2)
        if len(items) <= keep_messages:
            return list(items)
        return list(items)[-keep_messages:]

    def _chunk_messages(self, messages: Sequence[dict[str, Any]], max_tokens: int) -> list[list[dict[str, Any]]]:
        chunks: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        current_tokens = 0
        current_branch: str | None = None
        for message in messages:
            branch = self._message_branch.get(message_key(message), "0")
            tokens = estimate_messages([message])
            if current and (branch != current_branch or current_tokens + tokens > max_tokens):
                chunks.append(current)
                current = []
                current_tokens = 0
            current.append(message)
            current_tokens += tokens
            current_branch = branch
        if current:
            chunks.append(current)
        return chunks

    def _summarize_leaf(self, conversation_id: str, chunk: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
        source_ids = [message_key(m) for m in chunk]
        node_id = f"{conversation_id}:L:{source_ids[0]}:{source_ids[-1]}"
        data = self._llm_json(_LEAF_SYSTEM, _format_transcript(chunk))
        if data is None:
            return None
        summary = _clean_text(data.get("summary"))
        if not summary:
            self._llm_failed = True
            return None
        return {
            "node_id": node_id,
            "conversation_id": conversation_id,
            "depth": 0,
            "kind": KIND_LEAF,
            "parent_id": "",
            "child_ids": [],
            "source_message_ids": source_ids,
            "branch_id": self._message_branch.get(source_ids[0], "0"),
            "summary_text": summary,
            "tokens": int(estimate_messages(list(chunk))),
            "topic_label": _clean_label(data.get("topic_label"), 50) or "",
            "entities": [str(e).strip() for e in (data.get("entities") or []) if str(e).strip()],
            "covered_until_message_id": source_ids[-1],
            "created_at": _now_iso(),
        }

    def _summarize_condensed(self, conversation_id: str, children: Sequence[dict[str, Any]], depth: int) -> dict[str, Any] | None:
        child_ids = sorted(str(c["node_id"]) for c in children)
        node_id = f"{conversation_id}:C{depth}:" + hashlib.sha1("\x00".join(child_ids).encode("utf-8")).hexdigest()[:16]
        combined = "\n".join(
            f"- {c.get('topic_label') or '主题'}: {c.get('summary_text') or ''}" for c in children
        )
        data = self._llm_json(_CONDENSED_SYSTEM, combined)
        if data is None:
            return None
        summary = _clean_text(data.get("summary"))
        if not summary:
            self._llm_failed = True
            return None
        source_ids: list[str] = []
        seen_sources: set[str] = set()
        entities: set[str] = set()
        for child in children:
            for sid in child.get("source_message_ids") or []:
                if sid not in seen_sources:
                    seen_sources.add(sid)
                    source_ids.append(sid)
            entities.update(child.get("entities") or [])
        entities.update(str(e).strip() for e in (data.get("entities") or []) if str(e).strip())
        return {
            "node_id": node_id,
            "conversation_id": conversation_id,
            "depth": int(depth),
            "kind": KIND_CONDENSED,
            "parent_id": "",
            "child_ids": child_ids,
            "source_message_ids": source_ids,
            "branch_id": children[0].get("branch_id") or "0",
            "summary_text": summary,
            "tokens": sum(int(c.get("tokens") or 0) for c in children),
            "topic_label": _clean_label(data.get("topic_label"), 50) or "",
            "entities": sorted(entities),
            "covered_until_message_id": str(children[-1].get("covered_until_message_id") or ""),
            "created_at": _now_iso(),
        }

    def _leaf_pass(self, conversation_id: str, items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        keep_messages = max(2, int(self.cfg["keep_turns"]) * 2)
        older = list(items)[:-keep_messages] if len(items) > keep_messages else []
        if not older:
            return []
        existing = self._watermark()
        to_compress = older
        if existing:
            keys = [message_key(m) for m in older]
            if existing in keys:
                to_compress = older[keys.index(existing) + 1 :]
        if not to_compress:
            return []
        created: list[dict[str, Any]] = []
        for chunk in self._chunk_messages(to_compress, int(self.cfg["leaf_chunk_tokens"])):
            node = self._summarize_leaf(conversation_id, chunk)
            if node is not None:
                created.append(node)
                self._nodes[node["node_id"]] = node
        return created

    def _condense_level(self, conversation_id: str, depth: int, fanout: int) -> list[dict[str, Any]]:
        frontier = [
            node for node in self._nodes.values()
            if node.get("depth") == depth and not node.get("parent_id")
        ]
        by_branch: dict[str, list[dict[str, Any]]] = {}
        for node in frontier:
            by_branch.setdefault(str(node.get("branch_id") or "0"), []).append(node)
        parents: list[dict[str, Any]] = []
        for branch_id, group in by_branch.items():
            group.sort(key=lambda n: self._msg_pos.get(n.get("covered_until_message_id"), 2**31))
            for i in range(0, len(group) - fanout + 1, fanout):
                batch = group[i : i + fanout]
                parent = self._summarize_condensed(conversation_id, batch, depth + 1)
                if parent is None:
                    continue
                parents.append(parent)
                self._nodes[parent["node_id"]] = parent
                for child in batch:
                    child["parent_id"] = parent["node_id"]
        return parents

    def _condensed_pass(self, conversation_id: str) -> list[dict[str, Any]]:
        start_max = max((int(n.get("depth") or 0) for n in self._nodes.values()), default=0)
        levels_allowed = start_max + max(0, int(self.cfg["incremental_max_depth"]))
        created: list[dict[str, Any]] = []
        depth = 0
        while depth < levels_allowed:
            fanout = int(self.cfg["leaf_min_fanout"]) if depth == 0 else int(self.cfg["condensed_min_fanout"])
            fanout = max(2, fanout)
            new_parents = self._condense_level(conversation_id, depth, fanout)
            if not new_parents:
                break
            created.extend(new_parents)
            depth += 1
        return created

    # ------------------------------------------------------------ entities

    def _branch_entities(self) -> dict[str, set[str]]:
        sets: dict[str, set[str]] = {}
        for node in self._nodes.values():
            sets.setdefault(str(node.get("branch_id") or "0"), set()).update(node.get("entities") or [])
        return sets

    def _entity_edges(self) -> list[dict[str, Any]]:
        branch_entities = self._branch_entities()
        edges: list[dict[str, Any]] = []
        branch_ids = sorted(branch_entities)
        for i in range(len(branch_ids)):
            for j in range(i + 1, len(branch_ids)):
                shared = sorted(branch_entities[branch_ids[i]] & branch_entities[branch_ids[j]])
                if shared:
                    edges.append({
                        "a": branch_ids[i],
                        "b": branch_ids[j],
                        "shared": shared,
                        "weight": len(shared),
                    })
        return edges

    def _shared_with(self, branch_id: str) -> dict[str, list[str]]:
        branch_entities = self._branch_entities()
        mine = branch_entities.get(str(branch_id), set())
        out: dict[str, list[str]] = {}
        for other, entities in branch_entities.items():
            if str(other) == str(branch_id):
                continue
            shared = sorted(mine & entities)
            if shared:
                out[str(other)] = shared
        return out

    # ------------------------------------------------------------ render

    def _branch_one_line(self, branch_id: str) -> str:
        frontier = [
            node for node in self._nodes.values()
            if str(node.get("branch_id") or "0") == str(branch_id) and not node.get("parent_id")
        ]
        frontier.sort(key=lambda n: (-int(n.get("depth") or 0), str(n.get("node_id") or "")))
        text = "；".join(str(n.get("summary_text") or "") for n in frontier)
        return " ".join(text.split())[:120]

    def _render(self, items: Sequence[dict[str, Any]]) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
        tail = self._fresh_tail(items)
        current_branch = self._branch_stack[-1] if self._branch_stack else "0"
        frontier = [
            node for node in self._nodes.values()
            if str(node.get("branch_id") or "0") == current_branch and not node.get("parent_id")
        ]
        frontier.sort(key=lambda n: (-int(n.get("depth") or 0), str(n.get("node_id") or "")))
        main_summary = "；".join(str(n.get("summary_text") or "") for n in frontier).strip()

        parts: list[str] = []
        if main_summary:
            parts.append("[主线摘要] " + main_summary)

        other_branches = [
            branch for bid, branch in self._branches.items()
            if str(bid) != str(current_branch)
        ]
        other_branches.sort(key=lambda b: b["branch_id"])
        shared_map = self._shared_with(current_branch)
        branch_lines: list[str] = []
        for branch in other_branches[: int(self.cfg["max_branch_lines"])]:
            label = branch.get("label") or branch["branch_id"]
            one_line = self._branch_one_line(branch["branch_id"])
            shared = shared_map.get(str(branch["branch_id"]), [])
            suffix = f"（共享实体：{'、'.join(shared)}）" if shared else ""
            status = "" if branch.get("status") == "active" else "（休眠）"
            branch_lines.append(f"{label}{status}：{one_line}{suffix}")
        if branch_lines:
            parts.append("[支线]\n" + "\n".join("- " + line for line in branch_lines))

        tail_lines = [
            f"{'用户' if m.get('role') == 'user' else '助手'}："
            + " ".join(str(m.get("content") or "").split())[:700]
            for m in tail
        ]
        if tail_lines:
            parts.append("[最近对话]\n" + "\n".join(tail_lines))

        text = "\n\n".join(parts)
        items_out: list[dict[str, Any]] = [{"role": "summary", "content": text}] if text else []
        return text, items_out, [dict(m) for m in tail]

    # ------------------------------------------------------------ assemble

    def assemble(self, conversation_id: str, history: Sequence[dict[str, Any]]) -> dict[str, Any]:
        self._llm_called = False
        self._llm_failed = False
        items = [dict(m) for m in (history or []) if m.get("content")]
        self._msg_pos = {message_key(m): idx for idx, m in enumerate(items)}

        self._load_state(str(conversation_id or ""))
        self._detect_branches(str(conversation_id or ""), items)
        self._finalize_branch_labels(items)
        leaf_created = self._leaf_pass(str(conversation_id or ""), items) if conversation_id else []
        condensed_created = self._condensed_pass(str(conversation_id or "")) if conversation_id else []
        edges = self._entity_edges()
        self._persist()
        text, items_out, tail = self._render(items)

        degraded = bool(self._llm_failed)
        public_branches = [
            {k: v for k, v in branch.items() if k != "topic_vec"}
            for branch in self._branches.values()
        ]
        public_branches.sort(key=lambda b: b["branch_id"])
        return {
            "text": text,
            "items": items_out,
            "nodes": sorted(self._nodes.values(), key=lambda n: (int(n.get("depth") or 0), str(n.get("node_id") or ""))),
            "branches": public_branches,
            "entity_edges": edges,
            "llm_called": self._llm_called,
            "degraded": degraded,
            "watermark": self._watermark(),
            "fresh_tail": tail,
            "nodes_created": len(leaf_created) + len(condensed_created),
            "current_branch_id": self._branch_stack[-1] if self._branch_stack else "0",
        }


def build_context_tree(
    conn: Any,
    conversation_id: str,
    history: Sequence[dict[str, Any]],
    *,
    chat: Any = None,
    embedder: Any = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Best-effort helper: never raises."""
    try:
        return ContextTree(conn, chat=chat, embedder=embedder, cfg=cfg).assemble(
            conversation_id, history
        )
    except Exception as exc:  # noqa: BLE001 - never break the chat flow
        LOG.warning("context tree build failed: %s", exc)
        items = [dict(m) for m in (history or []) if m.get("content")]
        keep_messages = max(2, int((cfg or {}).get("keep_turns", DEFAULT_CONFIG["keep_turns"])) * 2)
        tail = items[-keep_messages:] if len(items) > keep_messages else items
        tail_lines = [
            f"{'用户' if m.get('role') == 'user' else '助手'}："
            + " ".join(str(m.get("content") or "").split())[:700]
            for m in tail
        ]
        text = "[最近对话]\n" + "\n".join(tail_lines) if tail_lines else ""
        return {
            "text": text,
            "items": [{"role": "summary", "content": text}] if text else [],
            "nodes": [],
            "branches": [],
            "entity_edges": [],
            "llm_called": False,
            "degraded": True,
            "watermark": "",
            "fresh_tail": [dict(m) for m in tail],
            "nodes_created": 0,
            "current_branch_id": "0",
        }
