"""KB graph-community discovery and organization-level Graph RAG summaries.

Communities are deterministic connected components of the KB relation graph.
This is intentionally simple: no third-party graph dependency is required, and
small departmental KBs produce stable, explainable groups.  Each community is
summarized independently with the configured cheap chat model.  A failed or
empty LLM response skips that community; it never fails ingestion or retrieval.

PostgreSQL DDL is owned by the database owner and must be created before the
application runs (the runtime role intentionally cannot migrate PG schema).
SQLite creates the table lazily so a local KB remains self-bootstrapping.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from .util import iso, jd, jl, make_id, truncate

AGGREGATE_QUERY_RE = re.compile(r"总体|所有|主要|哪些|总结|政策|全库|整体|概况|概览")
MAX_PROMPT_ENTITIES = 80
MAX_PROMPT_RELATIONS = 100
MAX_PROMPT_CHUNKS = 16
SUMMARY_MAX_CHARS = 900

# Kept beside the feature (not kb/db.py) because this P4 module owns its lazy
# migration.  Both statements are idempotent for owner-side PostgreSQL setup.
GRAPH_COMMUNITIES_SQLITE_DDL = [
    """CREATE TABLE IF NOT EXISTS graph_communities (
        kb_id TEXT NOT NULL DEFAULT 'default',
        community_id TEXT NOT NULL,
        entity_ids TEXT NOT NULL DEFAULT '[]',
        summary TEXT NOT NULL DEFAULT '',
        level INTEGER NOT NULL DEFAULT 0,
        refreshed_at TEXT NOT NULL,
        PRIMARY KEY(kb_id, community_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_graph_communities_kb_level"
    " ON graph_communities(kb_id, level)",
]
GRAPH_COMMUNITIES_PG_DDL = [
    """CREATE TABLE IF NOT EXISTS graph_communities (
        kb_id TEXT NOT NULL DEFAULT current_setting('app.kb_id', true),
        community_id TEXT NOT NULL,
        entity_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
        summary TEXT NOT NULL DEFAULT '',
        level INTEGER NOT NULL DEFAULT 0,
        refreshed_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY(kb_id, community_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_graph_communities_kb_level"
    " ON graph_communities(kb_id, level)",
]


@dataclass(frozen=True)
class Community:
    community_id: str
    entity_ids: tuple[str, ...]
    summary: str = ""
    level: int = 0
    refreshed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "community_id": self.community_id,
            "entity_ids": list(self.entity_ids),
            "summary": self.summary,
            "level": self.level,
            "refreshed_at": self.refreshed_at,
            "source": "graph_community",
        }


def is_aggregate_query(query: str) -> bool:
    """Return true for organization-wide questions rather than fact lookups."""
    return bool(AGGREGATE_QUERY_RE.search(query or ""))


def ensure_schema(conn) -> None:
    """Create SQLite storage lazily; verify that the PG owner migration exists."""
    if bool(getattr(conn, "is_postgres", False)):
        # PG schema/DDL belongs to the owner. Runtime roles are deliberately
        # non-DDL; RLS is already active and the owner pre-creates this table.
        row = conn.execute(
            "SELECT to_regclass('public.graph_communities') AS ready"
        ).fetchone()
        ready = dict(row or {}).get("ready")
        if not ready:
            raise RuntimeError(
                "graph_communities 不存在：请数据库 owner 先执行 GRAPH_COMMUNITIES_PG_DDL"
            )
        return
    with conn:
        for statement in GRAPH_COMMUNITIES_SQLITE_DDL:
            conn.execute(statement)


def discover_communities(conn, *, min_size: int = 2) -> list[list[str]]:
    """Find connected components over undirected entity relations.

    Entities are sorted before traversal so the same graph always yields the
    same community IDs, summaries, and retrieval order.
    """
    ensure_schema(conn)
    rows = conn.execute(
        """SELECT r.src_id AS src_id, r.dst_id AS dst_id
           FROM relations r"""
    ).fetchall()
    adjacency: dict[str, set[str]] = {}
    for row in rows:
        src = str(row["src_id"] or "")
        dst = str(row["dst_id"] or "")
        if not src or not dst or src == dst:
            continue
        adjacency.setdefault(src, set()).add(dst)
        adjacency.setdefault(dst, set()).add(src)
    seen: set[str] = set()
    components: list[list[str]] = []
    for seed in sorted(adjacency):
        if seed in seen:
            continue
        pending = [seed]
        seen.add(seed)
        component: list[str] = []
        while pending:
            node = pending.pop()
            component.append(node)
            for neighbor in sorted(adjacency.get(node, ()), reverse=True):
                if neighbor not in seen:
                    seen.add(neighbor)
                    pending.append(neighbor)
        if len(component) >= max(1, int(min_size)):
            components.append(sorted(component))
    components.sort(key=lambda ids: (-len(ids), tuple(ids)))
    return components


def _community_prompt(
    entities: Sequence[dict[str, Any]],
    relations: Sequence[dict[str, Any]],
    chunks: Sequence[dict[str, Any]],
) -> str:
    entity_lines = [
        "- {type}「{name}」{desc}".format(
            type=item.get("type_name") or "概念",
            name=item.get("name") or "",
            desc=("：" + truncate(str(item.get("description") or ""), 160))
            if item.get("description")
            else "",
        )
        for item in entities[:MAX_PROMPT_ENTITIES]
        if item.get("name")
    ]
    relation_lines = [
        "- 「{src}」--[{relation}]-->「{dst}」".format(
            src=item.get("src_name") or "",
            dst=item.get("dst_name") or "",
            relation=item.get("type_name") or "相关",
        )
        for item in relations[:MAX_PROMPT_RELATIONS]
        if item.get("src_name") and item.get("dst_name")
    ]
    chunk_lines = [
        "- 《{title}》{text}".format(
            title=item.get("title") or "未命名文档",
            text=truncate(" ".join(str(item.get("text") or "").split()), 260),
        )
        for item in chunks[:MAX_PROMPT_CHUNKS]
    ]
    return (
        "以下是一个知识图谱社区。请基于这些实体、关系和来源文档，用中文写 3-5 句组织级摘要。"
        "概括共同主题、主要对象和关系，不要罗列 ID，不要虚构。\n\n"
        "实体：\n" + "\n".join(entity_lines) +
        "\n\n关系：\n" + "\n".join(relation_lines) +
        ("\n\n来源文档：\n" + "\n".join(chunk_lines) if chunk_lines else "")
    )


def _normalize_summary(raw: Any) -> str:
    text = raw
    if isinstance(raw, dict):
        text = raw.get("summary") or raw.get("content") or ""
    text = str(text or "").strip()
    if not text:
        return ""
    stripped = text.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        return ""
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                text = str(parsed.get("summary") or parsed.get("content") or text).strip()
        except (TypeError, ValueError):
            pass
    sentences = [part.strip() for part in re.split(r"(?<=[。！？!?])\s+|\n+", text) if part.strip()]
    if len(sentences) > 5:
        text = "".join(sentences[:5])
    return truncate(text, SUMMARY_MAX_CHARS)


def summarize_community(
    conn,
    entity_ids: Sequence[str],
    provider: Any,
    *,
    kb_id: str,
    level: int = 0,
) -> Community:
    """Generate one summary; any provider/parse failure is propagated to caller."""
    id_set = [str(value) for value in entity_ids if str(value)]
    ph = ",".join("?" for _ in id_set)
    entity_rows = conn.execute(
        f"SELECT id, type_name, name, description, mention_count FROM entities"
        f" WHERE id IN ({ph})",
        id_set,
    ).fetchall()
    relation_rows = conn.execute(
        f"""SELECT r.type_name, r.evidence, src.name AS src_name, dst.name AS dst_name,
                   r.source_chunk_id
            FROM relations r
            JOIN entities src ON src.id = r.src_id
            JOIN entities dst ON dst.id = r.dst_id
            WHERE r.src_id IN ({ph}) OR r.dst_id IN ({ph})""",
        [*id_set, *id_set],
    ).fetchall()
    relations = [dict(row) for row in relation_rows]
    relations.sort(
        key=lambda row: (
            -float(row.get("weight") or 0.0),
            str(row.get("src_name") or ""),
            str(row.get("dst_name") or ""),
        )
    )
    chunk_ids = list(dict.fromkeys(
        str(row.get("source_chunk_id") or "") for row in relations if row.get("source_chunk_id")
    ))
    chunks: list[dict[str, Any]] = []
    if chunk_ids:
        ph_chunks = ",".join("?" for _ in chunk_ids)
        chunks = [
            dict(row)
            for row in conn.execute(
                f"""SELECT c.id, c.text, c.heading_path, d.title
                    FROM chunks c JOIN documents d ON d.id = c.doc_id
                    WHERE c.id IN ({ph_chunks})""",
                chunk_ids,
            ).fetchall()
        ]
    user_prompt = _community_prompt([dict(row) for row in entity_rows], relations, chunks)
    raw = provider.chat.complete(
        "你是组织知识库分析师，输出严格遵循用户要求的中文摘要。",
        user_prompt,
        max_tokens=420,
    )
    summary = _normalize_summary(raw)
    if not summary:
        raise ValueError("empty community summary")
    refreshed_at = iso()
    community_id = make_id("community", str(kb_id), str(level), ",".join(sorted(id_set)))
    return Community(community_id, tuple(id_set), summary, int(level), refreshed_at)


def generate_graph_summaries(
    conn,
    provider: Any,
    *,
    kb_id: str,
    level: int = 0,
) -> dict[str, Any]:
    """Discover and refresh all communities, skipping individual LLM failures."""
    if provider is None:
        return {"kb_id": kb_id, "communities": 0, "generated": 0, "failed": 0, "skipped": []}
    ensure_schema(conn)
    discovered = discover_communities(conn, min_size=2)
    generated: list[Community] = []
    failed: list[dict[str, str]] = []
    for index, entity_ids in enumerate(discovered, 1):
        try:
            generated.append(
                summarize_community(
                    conn, entity_ids, provider, kb_id=kb_id, level=level
                )
            )
        except Exception as exc:  # noqa: BLE001 - a bad community must not stop others
            failed.append({"community_index": str(index), "error": f"{type(exc).__name__}: {exc}"})
    # Replace only this KB's rows. On PG, kb_id is also protected by RLS.
    placeholders = ["?", "?", "?", "?", "?", "?"]
    if bool(getattr(conn, "is_postgres", False)):
        placeholders[2] = "?::jsonb"  # only entity_ids is JSONB in PG
    values_sql = ",".join(placeholders)
    with conn:
        conn.execute("DELETE FROM graph_communities WHERE kb_id=?", (kb_id,))
        for community in generated:
            conn.execute(
                f"""INSERT INTO graph_communities
                   (kb_id, community_id, entity_ids, summary, level, refreshed_at)
                   VALUES({values_sql})""",
                (
                    kb_id,
                    community.community_id,
                    jd(list(community.entity_ids)),
                    community.summary,
                    community.level,
                    community.refreshed_at,
                ),
            )
    return {
        "kb_id": kb_id,
        "communities": len(discovered),
        "generated": len(generated),
        "failed": len(failed),
        "skipped": failed,
        "summaries": [community.to_dict() for community in generated],
    }


def load_community_summaries(
    conn,
    query: str,
    hits: Iterable[Any],
    *,
    kb_id: str = "",
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Select stored summaries relevant to aggregate-query evidence.

    Matching is lexical and explainable: entity names found in the question or
    retrieved documents associate the hit with its graph community.
    """
    if not is_aggregate_query(query) or limit <= 0:
        return []
    try:
        ensure_schema(conn)
        where = " WHERE summary<>''"
        params: list[Any] = []
        if bool(getattr(conn, "is_postgres", False)):
            kb = str(kb_id or getattr(conn, "kb_id", "") or "")
            if kb:
                where = " WHERE kb_id=? AND summary<>''"
                params = [kb]
        elif kb_id:
            where = " WHERE kb_id=? AND summary<>''"
            params = [kb_id]
        rows = conn.execute(
            "SELECT community_id, entity_ids, summary, level, refreshed_at"
            f" FROM graph_communities{where}",
            params,
        ).fetchall()
        if not rows:
            return []
        names_by_id: dict[str, str] = {}
        for row in conn.execute("SELECT id, name FROM entities").fetchall():
            name = str(row["name"] or "").strip()
            if name:
                names_by_id[str(row["id"])] = name
        chunk_ids: list[str] = []
        for hit in hits:
            value = hit.get("chunk_id") if isinstance(hit, dict) else getattr(hit, "chunk_id", "")
            value = str(value or "")
            if value and value not in chunk_ids:
                chunk_ids.append(value)
        mentioned_ids: set[str] = set()
        if chunk_ids:
            ph = ",".join("?" for _ in chunk_ids[:20])
            for row in conn.execute(
                f"SELECT DISTINCT entity_id FROM mentions WHERE chunk_id IN ({ph})",
                chunk_ids[:20],
            ).fetchall():
                mentioned_ids.add(str(row["entity_id"]))
        haystack_parts = [str(query or "")]
        for hit in hits:
            if isinstance(hit, dict):
                haystack_parts.extend((hit.get("doc_title"), hit.get("text")))
            else:
                haystack_parts.extend((getattr(hit, "doc_title", ""), getattr(hit, "text", "")))
        haystacks = [" ".join(str(part or "").split()).lower() for part in haystack_parts if part]
        scored: list[tuple[int, str, dict[str, Any]]] = []
        for row in rows:
            data = dict(row)
            try:
                entity_ids = [str(value) for value in jl(data.get("entity_ids"), [])]
            except Exception:  # noqa: BLE001 - malformed legacy JSON is skipped
                continue
            matches: list[str] = []
            for entity_id in entity_ids:
                name = names_by_id.get(entity_id, "")
                if not name:
                    continue
                lowered = name.lower()
                in_question = lowered in haystacks[0] if haystacks else False
                in_hits = any(lowered in text for text in haystacks[1:])
                if in_question or in_hits:
                    matches.append(name)
            mentioned = [name for entity_id in entity_ids if entity_id in mentioned_ids and (name := names_by_id.get(entity_id))]
            matches.extend(mentioned)
            if not matches:
                continue
            score = sum(2 if name.lower() in (haystacks[0] if haystacks else "") else 1 for name in matches)
            item = {
                "community_id": str(data.get("community_id") or ""),
                "entity_ids": entity_ids,
                "matched_entities": list(dict.fromkeys(matches)),
                "summary": str(data.get("summary") or ""),
                "level": int(data.get("level") or 0),
                "refreshed_at": str(data.get("refreshed_at") or ""),
                "source": "graph_community",
                "score": score,
            }
            scored.append((score, str(data.get("community_id") or ""), item))
        scored.sort(key=lambda value: (-value[0], value[1]))
        return [item for _, _, item in scored[:limit]]
    except Exception:  # noqa: BLE001 - Graph RAG is an additive, soft feature
        return []


def _load_webchat_parts():
    workspace = Path(__file__).resolve().parents[1]
    if str(workspace) not in sys.path:
        sys.path.insert(0, str(workspace))
    from webchat.config import Settings
    from webchat.knowledge import KBInfo, KnowledgeService

    return Settings, KBInfo, KnowledgeService


def _knowledge_bases():
    Settings, KBInfo, _KnowledgeService = _load_webchat_parts()
    settings = Settings.from_env()
    raw = json.loads(settings.knowledge_dir.with_name("kbs.json").read_text(encoding="utf-8"))
    infos = [
        KBInfo(
            id=item["id"], name=item.get("name", item["id"]),
            department=item.get("department", "all"),
            description=item.get("description", ""), directory=item["dir"],
            color=item.get("color", ""), sample_questions=tuple(item.get("sample_questions") or ()),
        )
        for item in raw.get("knowledge_bases", [])
    ]
    return settings, {info.id: info for info in infos}


def _summary_provider(service: Any) -> Any:
    """Allow a chat-only cheap model without changing KB retrieval embeddings."""
    kind = os.getenv("KB_GRAPH_SUMMARY_PROVIDER", "").strip()
    if not kind:
        return service.provider
    from .providers import build_provider

    config = {
        "provider": {
            "kind": kind,
            "base_url": os.getenv(
                "KB_GRAPH_SUMMARY_BASE_URL",
                "https://open.bigmodel.cn/api/paas/v4",
            ),
            "api_key_env": os.getenv("KB_GRAPH_SUMMARY_API_KEY_ENV", "ZHIPU_API_KEY"),
            "chat_model": os.getenv("KB_GRAPH_SUMMARY_MODEL", "glm-4.5-air"),
            "embedding_model": "mock-hash-256",
            "embedding_kind": "mock",
            "timeout": float(os.getenv("KB_GRAPH_SUMMARY_TIMEOUT", "45")),
            "max_retries": 1,
            "chat_extra": {"thinking": {"type": "disabled"}},
        }
    }
    return build_provider(config)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 KB 图谱社区摘要")
    parser.add_argument("--kb", required=True, help="knowledge base id")
    parser.add_argument("--level", type=int, default=0)
    args = parser.parse_args(list(argv) if argv is not None else None)
    settings, infos = _knowledge_bases()
    if args.kb not in infos:
        print(json.dumps({"error": f"unknown kb_id: {args.kb}", "known": sorted(infos)}, ensure_ascii=False))
        return 2
    from webchat.knowledge import KnowledgeService

    service = KnowledgeService(settings, infos[args.kb])
    provider = _summary_provider(service)
    conn = service._connection()
    try:
        report = generate_graph_summaries(
            conn, provider, kb_id=args.kb, level=args.level
        )
    finally:
        conn.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
