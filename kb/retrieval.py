"""混合检索：向量召回 + 全文召回 + 图谱多跳 + 记忆召回，用 RRF 融合。

为什么不用单一向量检索：
  * 向量负责"意思相近"，但对专有名词、编号、精确短语不稳；
  * FTS(trigram) 负责"字面命中"，中文子串也能命中；
  * 图谱负责"关系推理"，能补上分块时被切断的跨段事实；
  * 记忆负责"关于人的长期信息"，与文档知识分开排序、分开引用。
RRF 不需要各分数可比，只依赖排名，天然鲁棒。
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np

from .memory import MemoryStore
from .graph_summary import load_community_summaries
from .ontology import Ontology
from .rag import judge_and_score, labels_for, rewrite_query, rerank_scores
from .terms import TermsStore
from .textutil import content_units, keyword_terms
from .util import truncate
from .vectors import KIND_CHUNK, load_matrix


@dataclass
class ChunkHit:
    chunk_id: str
    doc_id: str
    doc_title: str
    heading_path: str
    text: str
    score: float = 0.0
    vector_rank: int | None = None
    fts_rank: int | None = None
    graph_rank: int | None = None
    vector_score: float = 0.0
    fts_score: float = 0.0
    effective_date: str = ""
    modified_at: str = ""
    doc_family: str = ""
    source_uri: str = ""
    source_type: str = "kb"
    relevance: str = ""

    @property
    def citation(self) -> str:
        path = f" › {self.heading_path}" if self.heading_path else ""
        return f"《{self.doc_title}》{path}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "doc_title": self.doc_title,
            "heading_path": self.heading_path,
            "text": self.text,
            "score": round(self.score, 5),
            "vector_score": round(float(self.vector_score or 0.0), 5),
            "ranks": {
                "vector": self.vector_rank,
                "fts": self.fts_rank,
                "graph": self.graph_rank,
            },
            "citation": self.citation,
            "effective_date": self.effective_date,
            "modified_at": self.modified_at,
            "doc_family": self.doc_family,
            "source_uri": self.source_uri,
            "source_type": self.source_type,
            "relevance": self.relevance,
        }


@dataclass
class RetrievalResult:
    query: str
    hits: list[ChunkHit] = field(default_factory=list)
    entities: list[dict[str, Any]] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)
    memories: list[dict[str, Any]] = field(default_factory=list)
    seeds: list[str] = field(default_factory=list)
    unknown_terms: list[str] = field(default_factory=list)
    term_hits: list[dict[str, Any]] = field(default_factory=list)
    coverage: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    timings: dict[str, float] = field(default_factory=dict)
    vector_top_score: float = 0.0
    fts_top_score: float = 0.0
    corrective: dict[str, Any] = field(default_factory=dict)
    web_evidence: list[dict[str, Any]] = field(default_factory=list)
    community_summaries: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "hits": [h.to_dict() for h in self.hits],
            "entities": self.entities,
            "relations": self.edges,
            "memories": [
                {
                    "id": m["id"],
                    "kind": m["kind"],
                    "content": m["content"],
                    "score": m["score"],
                    "valid_from": m["valid_from"],
                }
                for m in self.memories
            ],
            "warnings": self.warnings,
            "corrective": self.corrective,
            "web_evidence": self.web_evidence,
            "community_summaries": self.community_summaries,
        }


YEAR_MONTH_RE = re.compile(r"(20\d{2})\s*[年./-]\s*(\d{1,2})")
YEAR_RE = re.compile(r"(20\d{2})")
DOC_VERSION_SUFFIX_RE = re.compile(
    r"[\s_\-]*(?:(?:19|20)\d{2}(?:\s*年)?(?:[\s_\-]*\d{1,2}(?:\s*月)?)?|v\d+(?:\.\d+)*)(?:\s*(?:修订|版|版次|final|最终版?))?$",
    re.I,
)
HISTORY_QUERY_RE = re.compile(r"历史|旧版|之前|以前|对比|变化|旧制度|上一版|20\d{2}\s*年")
POLICY_TITLE_RE = re.compile(r"(?:制度|政策|规定|办法|规范)$")
DEGENERATE_FAMILY_RE = re.compile(r"[-—=*_#.]{2,}")


def _is_policy_title(title: str) -> bool:
    """政策文档判定：doc_family（去版本后缀）以政策词结尾。

    "考勤制度"、"报销规定" 是政策；"…商鞅变法：制度与纪年"、"春秋战国史话·制度志"
    这类正文标题只是恰好含有政策词，不能触发政策压制。"""
    return bool(POLICY_TITLE_RE.search((doc_family(title) or "").strip()))



def effective_date(title: str, text: str, source_uri: str = "", meta_json: str = "") -> str:
    try:
        meta = json.loads(meta_json or "{}")
    except (TypeError, ValueError):
        meta = {}
    for key in ("effective_date", "doc_date", "published_at"):
        value = str(meta.get(key) or "").strip()
        if value:
            match = YEAR_MONTH_RE.search(value) or YEAR_RE.search(value)
            if match:
                month = int(match.group(2)) if match.lastindex and match.lastindex >= 2 else 12
                return f"{match.group(1)}-{month:02d}"
    for value in (text[:240], title, source_uri):
        match = YEAR_MONTH_RE.search(value or "")
        if match:
            return f"{match.group(1)}-{int(match.group(2)):02d}"
        year = YEAR_RE.search(value or "")
        if year:
            return f"{year.group(1)}-12"
    return ""


def doc_family(title: str) -> str:
    value = re.sub(r"\.(md|markdown|txt|text|rst|pdf|docx|pptx|xlsx|xlsm|xls)$", "", title or "", flags=re.I)
    value = DOC_VERSION_SUFFIX_RE.sub("", value.strip())
    return re.sub(r"[\s_\-]+", "", value) or (title or "")


def document_modified_at(meta_json: str = "", source_uri: str = "") -> str:
    """File last-modified date, stored at ingest time or read from disk."""
    try:
        meta = json.loads(meta_json or "{}")
    except (TypeError, ValueError):
        meta = {}
    value = str(meta.get("source_mtime") or "").strip()
    if value:
        return value[:10]
    try:
        return datetime.fromtimestamp(os.stat(source_uri).st_mtime).strftime("%Y-%m-%d")
    except OSError:
        return ""


def _version_key(hit: "ChunkHit") -> tuple[str, str]:
    # Explicit effective month wins; file mtime is the fallback and tiebreaker.
    primary = hit.effective_date or (hit.modified_at[:7] if hit.modified_at else "")
    return primary, hit.modified_at


def _is_history_query(query: str) -> bool:
    return bool(HISTORY_QUERY_RE.search(query or ""))


def prefer_latest_policies(query: str, hits: list["ChunkHit"]) -> list["ChunkHit"]:
    if _is_history_query(query):
        return hits
    family_versions: dict[str, dict[str, tuple[str, str]]] = {}
    family_titles: dict[str, set[str]] = {}
    for hit in hits:
        key = _version_key(hit)
        # 退化标题（frontmatter 解析残留的 "---" 等）共享同一 doc_family，
        # 会把几十篇无关文档合成一个假版本家族，版本压制时随机清空候选。
        if not (hit.doc_family or "").strip() or DEGENERATE_FAMILY_RE.fullmatch(hit.doc_family):
            continue
        if key[0] or key[1]:
            family_versions.setdefault(hit.doc_family, {})[hit.doc_id] = key
            family_titles.setdefault(hit.doc_family, set()).add(hit.doc_title or "")
    latest: dict[str, tuple[str, str]] = {}
    # 政策压制仅当"同一家族存在多版本且标题确为政策类"时激活——企业制度文档
    # 必然有多版本共存；个人维基/历史语料的《制度志》等单本文档不应触发，
    # 否则会把语义检索的非政策命中整组过滤掉。
    policy_version_families = {
        family
        for family, versions in family_versions.items()
        if len(versions) > 1
        and any(_is_policy_title(title) for title in family_titles.get(family, ()))
    }
    for family, versions in family_versions.items():
        if len(versions) > 1:
            latest[family] = max(versions.values())
    if latest:
        hits = [
            hit for hit in hits
            if hit.doc_family not in latest
            or not any(_version_key(hit))
            or _version_key(hit) == latest[hit.doc_family]
        ]

    terms = [term for term in keyword_terms(query, min_len=2, limit=8) if len(term) >= 2]
    policy_docs = [
        hit for hit in hits
        if hit.effective_date and _is_policy_title(hit.doc_title)
    ]
    matching_policy = [
        hit for hit in policy_docs
        if any(term in hit.doc_title for term in terms)
    ]
    # 仅当查询真的命中了某个政策标题时才压制——只凭"命中集里存在多版本政策
    # 家族"就压制，会把非政策查询（如"怎么用 git"）里字面不重叠的语义命中整组过滤掉。
    if matching_policy and policy_version_families:
        allowed = {hit.doc_id for hit in matching_policy}
        title_terms = {
            term for term in terms
            if any(term in hit.doc_title for hit in matching_policy)
        }
        other_terms = [term for term in terms if term not in title_terms]
        hits = [
            hit for hit in hits
            if hit.doc_id in allowed
            or any(term in hit.doc_title for term in title_terms)
            or any(term in hit.text for term in other_terms)
        ]
    return hits


class Retriever:
    def __init__(self, conn, config: dict, provider, *, web_research=None) -> None:
        self.conn = conn
        self.config = config
        self.provider = provider
        self._web_research = web_research
        self.cfg = config.get("retrieval", {}) or {}
        self.ontology = Ontology(conn)
        self.memory = MemoryStore(conn, config, provider)
        self.terms = TermsStore(conn, config)
        self._vector_top_score = 0.0
        self._fts_top_score = 0.0
        self._vector_model_mismatch = False

    def bind(self, conn) -> None:
        """Point a cached retriever at the caller's connection.

        The service opens one read-only connection per request.  Rebinding the
        retriever and its stores keeps their small setup cost cached without
        sharing a connection across concurrent requests.
        """
        self.conn = conn
        self.ontology.conn = conn
        self.memory.conn = conn
        self.terms.conn = conn
        self._vector_top_score = 0.0
        self._fts_top_score = 0.0
        self._vector_model_mismatch = False

    # ------------------------------------------------------------ 三路召回

    def _vector_search(self, query: str, k: int) -> list[tuple[str, float]]:
        if self._vector_model_mismatch:
            return []
        if getattr(self.conn, "is_postgres", False):
            q = self.provider.embedder.embed([query])
            if q.size == 0:
                return []
            literal = "[" + ",".join(f"{float(value):.8g}" for value in q[0]) + "]"
            rows = self.conn.execute(
                "SELECT owner_id, 1 - (vec <=> ?::vector) AS score FROM vectors"
                " WHERE owner_kind=? AND model=? AND dim=?"
                " ORDER BY vec <=> ?::vector LIMIT ?",
                (literal, KIND_CHUNK, self.provider.embedding_model, int(q.shape[1]), literal, k),
            ).fetchall()
            return [
                (row["owner_id"], float(row["score"]))
                for row in rows
                if float(row["score"]) > 0
            ]
        ids, matrix, dim = load_matrix(
            self.conn, KIND_CHUNK, model=self.provider.embedding_model
        )
        if not ids:
            return []
        q = self.provider.embedder.embed([query])
        if q.size == 0 or q.shape[1] != dim:
            return []
        scores = matrix @ q[0]
        top = np.argsort(-scores)[:k]
        return [(ids[i], float(scores[i])) for i in top if scores[i] > 0]

    def _fts_search(self, query: str, k: int) -> list[tuple[str, float]]:
        terms = keyword_terms(query, min_len=2, limit=24)
        if getattr(self.conn, "is_postgres", False):
            patterns = [f"%{term}%" for term in terms if len(term) >= 2][:8]
            if not patterns:
                return []
            # A single batched predicate lets the trigram index stop after the
            # candidate budget instead of running up to eight serial scans.
            # Ranking the small candidate set in Python avoids the planner's
            # expensive full scan for `ORDER BY term_hits`.
            fetch_limit = max(k, min(8 * k, 240))
            rows = self.conn.execute(
                "SELECT id, text FROM chunks WHERE text ILIKE ANY(?) LIMIT ?",
                (patterns, fetch_limit),
            ).fetchall()
            bare_terms = [pattern.strip("%").lower() for pattern in patterns]
            scored = [
                (
                    row["id"],
                    float(sum(1 for term in bare_terms if term in row["text"].lower())),
                )
                for row in rows
            ]
            scored.sort(key=lambda item: (-item[1], item[0]))
            return scored[:k]
        out: list[tuple[str, float]] = []
        seen: set[str] = set()
        fts_terms = [t for t in terms if len(t) >= 3]  # trigram 至少 3 字符
        if fts_terms:
            match = " OR ".join(f'"{t}"' for t in fts_terms)
            try:
                rows = self.conn.execute(
                    "SELECT chunk_id, bm25(chunk_fts) AS rank FROM chunk_fts"
                    " WHERE chunk_fts MATCH ? ORDER BY rank LIMIT ?",
                    (match, k),
                ).fetchall()
                for r in rows:
                    if r["chunk_id"] in seen:
                        continue
                    seen.add(r["chunk_id"])
                    out.append((r["chunk_id"], float(-r["rank"])))
            except Exception:  # noqa: BLE001 - FTS 语法异常时退回 LIKE
                pass
        if len(out) < k:
            like_terms = [t for t in terms if len(t) >= 2][:8]
            for term in like_terms:
                rows = self.conn.execute(
                    "SELECT id FROM chunks WHERE text LIKE ? LIMIT ?",
                    (f"%{term}%", k - len(out)),
                ).fetchall()
                for r in rows:
                    if r["id"] in seen:
                        continue
                    seen.add(r["id"])
                    out.append((r["id"], 1.0))
                if len(out) >= k:
                    break
        return out[:k]

    def _graph_search(
        self, query: str, k: int, extra_seed_ids: Sequence[str] = ()
    ) -> tuple[list[dict], list[dict], list[tuple[str, float]], list[str]]:
        seeds = self.ontology.entities_in_text(query, limit=12)
        seed_ids = [s["entity_id"] for s in seeds]
        seed_ids += [sid for sid in extra_seed_ids if sid and sid not in seed_ids]
        if not seed_ids:
            return [], [], [], []
        hops = int(self.cfg.get("graph_hops", 2))
        sub = self.ontology.subgraph(
            seed_ids, hops=hops, min_weight=float(self.cfg.get("min_graph_weight", 0.35))
        )
        chunk_ids = self.ontology.chunk_ids_for_entities(seed_ids, limit=k)
        weighted = [(cid, 1.0 / (1 + i)) for i, cid in enumerate(chunk_ids)]
        return sub["nodes"], sub["edges"], weighted, seed_ids

    # ------------------------------------------------------------ 融合

    @staticmethod
    def _rrf(ranked_lists: Sequence[tuple[float, Sequence[str]]], k: int = 60) -> dict[str, float]:
        fused: dict[str, float] = {}
        for weight, ids in ranked_lists:
            for idx, cid in enumerate(ids):
                fused[cid] = fused.get(cid, 0.0) + weight / (k + idx + 1)
        return fused

    def _recall(
        self, query: str, candidate_limit: int, result: RetrievalResult
    ) -> tuple[list[dict], list[dict], list[ChunkHit], list[str]]:
        """Run three-way retrieval and return graph data plus RRF-ranked candidates."""
        vk = int(self.cfg.get("vector_k", 40))
        fk = int(self.cfg.get("fts_k", 40))
        search_query, extra_seeds = self._expanded_query(query, result)
        vec_hits = self._vector_search(search_query, vk)
        fts_hits = self._fts_search(search_query, fk)
        nodes, edges, graph_hits, seed_ids = self._graph_search(
            search_query, int(self.cfg.get("graph_k", 20)), extra_seeds
        )
        vec_ids = [chunk_id for chunk_id, _ in vec_hits]
        fts_ids = [chunk_id for chunk_id, _ in fts_hits]
        graph_ids = [chunk_id for chunk_id, _ in graph_hits]
        fused = self._rrf(
            [(1.0, vec_ids), (1.0, fts_ids), (0.8, graph_ids)],
            k=int(self.cfg.get("rrf_k", 60)),
        )
        candidates = sorted(fused.items(), key=lambda item: -item[1])[:candidate_limit]
        hydrated = self._hydrate([chunk_id for chunk_id, _ in candidates])
        vector_scores = dict(vec_hits)
        fts_scores = dict(fts_hits)
        result.vector_top_score = max((score for _, score in vec_hits), default=0.0)
        result.fts_top_score = max((score for _, score in fts_hits), default=0.0)
        self._vector_top_score = result.vector_top_score
        self._fts_top_score = result.fts_top_score
        vector_rank = {chunk_id: rank for rank, chunk_id in enumerate(vec_ids, 1)}
        fts_rank = {chunk_id: rank for rank, chunk_id in enumerate(fts_ids, 1)}
        graph_rank = {chunk_id: rank for rank, chunk_id in enumerate(graph_ids, 1)}
        hits: list[ChunkHit] = []
        for chunk_id, score in candidates:
            row = hydrated.get(chunk_id)
            if row is None:
                continue
            hits.append(
                ChunkHit(
                    chunk_id=chunk_id,
                    doc_id=row["doc_id"],
                    doc_title=row["doc_title"],
                    heading_path=row["heading_path"] or "",
                    text=row["text"],
                    score=score,
                    vector_rank=vector_rank.get(chunk_id),
                    fts_rank=fts_rank.get(chunk_id),
                    graph_rank=graph_rank.get(chunk_id),
                    vector_score=vector_scores.get(chunk_id, 0.0),
                    fts_score=fts_scores.get(chunk_id, 0.0),
                    effective_date=effective_date(
                        row["doc_title"], row["text"], row["source_uri"], row["meta_json"]
                    ),
                    modified_at=document_modified_at(row["meta_json"], row["source_uri"]),
                    doc_family=doc_family(row["doc_title"]),
                    source_uri=row["source_uri"],
                )
            )
        return nodes, edges, prefer_latest_policies(query, hits), seed_ids

    def _expanded_query(self, query: str, result: RetrievalResult) -> tuple[str, list[str]]:
        """Apply the optional terminology layer to the retrieval expression."""
        search_query = query
        extra_seeds: list[str] = []
        if bool(self.cfg.get("use_terms", False)):
            search_query, term_hits = self.terms.expand(query)
            result.term_hits = term_hits
            result.coverage = self.terms.coverage(query)
            extra_seeds = [h["entity_id"] for h in term_hits if h.get("entity_id")]
        return search_query, extra_seeds

    def search(
        self,
        query: str,
        *,
        k: int | None = None,
        include_history_memory: bool = False,
        include_episodes: bool = False,
        use_rerank: bool | None = None,
    ) -> RetrievalResult:
        query = (query or "").strip()
        k = int(k or self.cfg.get("top_k", 8))
        result = RetrievalResult(query=query)
        if not query:
            return result
        rerank_top_n = max(k, int(self.cfg.get("rerank_top_n", 20)))
        self._check_vector_model(result)
        t0 = time.perf_counter()
        nodes, edges, hits, seed_ids = self._recall(query, rerank_top_n, result)
        t1 = time.perf_counter()
        if not hits:
            result.warnings.append("没有任何召回结果：知识库可能是空的，或向量/关键词索引未建立")
            return result

        corrective_ms = 0.0
        do_corrective = bool(self.cfg.get("use_corrective", True)) and not self.provider.is_mock
        if do_corrective:
            started = time.perf_counter()
            corrective_top_n = max(1, min(int(self.cfg.get("corrective_top_n", 10)), len(hits)))
            strong_rrf_score = float(self.cfg.get("strong_rrf_score", 0.03))
            strong_anchor = bool(hits and hits[0].score >= strong_rrf_score)
            if strong_anchor:
                hits[0].relevance = "relevant"
            rerank_evidence = [
                f"{h.doc_title}\n{h.text}" for h in hits[:rerank_top_n]
            ]
            try:
                judged, point_scores = judge_and_score(self.provider, query, rerank_evidence)
            except Exception as exc:  # noqa: BLE001 - evidence scoring is advisory
                result.corrective = {
                    "enabled": True, "status": "score_failed", "error": type(exc).__name__,
                }
                judged, point_scores = {}, {}
            combined_scores: dict[int, float] = {}
            if judged or point_scores:
                labels = [
                    judged.get(index, "irrelevant")
                    for index in range(1, corrective_top_n + 1)
                ]
                if strong_anchor and labels:
                    labels[0] = "relevant"
                for index, hit in enumerate(hits[:corrective_top_n], 1):
                    if not (index == 1 and strong_anchor):
                        hit.relevance = labels[index - 1]
                distribution = {
                    name: labels.count(name)
                    for name in ("relevant", "marginal", "irrelevant")
                }
                action, rewritten, web_status, web = "none", "", "", []
                if not distribution["relevant"]:
                    anchor = hits[0] if strong_anchor else None
                    low = [
                        f"{h.doc_title}：{h.text}"
                        for h in hits[:corrective_top_n]
                        if h.relevance != "relevant"
                    ]
                    try:
                        rewritten = rewrite_query(self.provider, query, low)
                    except Exception as exc:  # noqa: BLE001 - rewriting is advisory
                        result.corrective["rewrite_error"] = type(exc).__name__
                    if rewritten and rewritten != query:
                        try:
                            nodes, edges, hits, seed_ids = self._recall(
                                rewritten, rerank_top_n, result
                            )
                            if anchor and not any(h.chunk_id == anchor.chunk_id for h in hits):
                                hits.append(anchor)
                            action = "query_rewrite"
                        except Exception:
                            action = "rewrite_failed"
                    if not any(h.relevance == "relevant" for h in hits[:corrective_top_n]):
                        if rewritten and rewritten != query:
                            rerank_evidence = [
                                f"{h.doc_title}\n{h.text}" for h in hits[:rerank_top_n]
                            ]
                            try:
                                judged, point_scores = judge_and_score(
                                    self.provider, rewritten, rerank_evidence
                                )
                                labels = [
                                    judged.get(index, "irrelevant")
                                    for index in range(1, corrective_top_n + 1)
                                ]
                                for index, hit in enumerate(hits[:corrective_top_n], 1):
                                    if not (
                                        index == 1 and strong_anchor
                                        and hit.chunk_id == anchor.chunk_id
                                    ):
                                        hit.relevance = labels[index - 1]
                            except Exception:
                                pass
                        if not any(h.relevance == "relevant" for h in hits[:corrective_top_n]):
                            web, web_status = self._web_fallback(rewritten or query)
                            action = "web_fallback" if web else "web_unavailable"
                            result.web_evidence = web
                            if web:
                                hits = []
                result.corrective = {
                    "enabled": True,
                    "status": "ok",
                    "original_query": query,
                    "rewritten_query": rewritten if rewritten != query else "",
                    "action": action,
                    "score_distribution": distribution,
                    "events": [{
                        "action": action,
                        "original_query": query,
                        "rewritten_query": rewritten if rewritten != query else "",
                        "score_distribution": distribution,
                        "web_status": web_status,
                    }],
                }
                combined_scores = point_scores
            corrective_ms = (time.perf_counter() - started) * 1000

        do_rerank = bool(self.cfg.get("use_rerank", True)) if use_rerank is None else use_rerank
        do_rerank = do_rerank and not self.provider.is_mock
        rerank_ms = 0.0
        if do_rerank and len(hits) > 1 and combined_scores:
            hits = self._apply_rerank_scores(hits, combined_scores, result=result)
        elif do_rerank and len(hits) > 1:
            hits = self._llm_rerank(query, hits, result=result)
            rerank_ms = float(result.timings.get("rerank_ms", 0.0))

        corrective_ok = result.corrective.get("status") == "ok"
        if corrective_ok and result.web_evidence:
            hits = []
        elif corrective_ok and not any(h.relevance == "relevant" for h in hits):
            # Keep irrelevant KB text out of the prompt when the corrective judge
            # found no anchor. Web fallback is carried in a distinct evidence class.
            hits = []
        hits.sort(key=lambda h: -h.score)
        result.hits = hits[:k]
        result.community_summaries = self._community_summaries(query, result.hits)
        result.entities = nodes[:20]
        result.seeds = seed_ids
        result.unknown_terms = self._unknown_terms(query)
        result.edges = sorted(edges, key=lambda e: -float(e.get("weight", 0)))[:24]
        result.memories = self.memory.recall(
            query,
            k=int(self.cfg.get("memory_k", 6)),
            include_history=include_history_memory,
            include_episodes=include_episodes,
        )
        t4 = time.perf_counter()
        result.timings = {
            "vector_ms": round((t1 - t0) * 1000, 1),
            "fts_ms": 0.0,
            "graph_ms": 0.0,
            "recall_ms": round((t1 - t0) * 1000, 1),
            "corrective_ms": round(corrective_ms, 1),
            "rerank_ms": round(rerank_ms, 1),
            "total_ms": round((t4 - t0) * 1000, 1),
        }
        return result

    def _web_fallback(self, query: str) -> tuple[list[dict[str, Any]], str]:
        """Best-effort public-web fallback using the existing research service."""
        if not bool(self.cfg.get("use_web_fallback", True)):
            return [], "disabled"
        try:
            from webchat.websearch import WebResearchService
            service = self._web_research or WebResearchService()
            data = service.research({"query": query, "limit": 3})
            return [
                {
                    "title": item.get("title") or "",
                    "url": item.get("url") or "",
                    "snippet": item.get("snippet") or item.get("text") or "",
                    "published_at": item.get("published_at") or "",
                    "domain": item.get("domain") or "",
                    "source_type": "web",
                }
                for item in (data.get("sources") or [])[:3]
            ], "ok"
        except Exception as exc:  # noqa: BLE001 - provider misconfiguration is not fatal
            return [], f"{type(exc).__name__}: {exc}"

    def _hydrate(self, chunk_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        if not chunk_ids:
            return {}
        ph = ",".join("?" for _ in chunk_ids)
        rows = self.conn.execute(
            f"""SELECT c.id, c.doc_id, c.heading_path, c.text, c.ord,
                       d.title AS doc_title, d.source_uri, d.meta_json,
                       d.created_at AS doc_created_at
                FROM chunks c JOIN documents d ON d.id = c.doc_id
                WHERE c.id IN ({ph})""",
            list(chunk_ids),
        ).fetchall()
        return {r["id"]: dict(r) for r in rows}

    def _unknown_terms(self, query: str) -> list[str]:
        """Boundary hint from existing retrieval signals, not a corpus scan.

        ``_recall`` records the best vector/FTS score.  When both signals are
        below the configured threshold, the query units are treated as outside
        the knowledge boundary.  A positive retrieval signal means the corpus
        has enough evidence for the wording and no unknown term is needed.
        """
        threshold = float(self.cfg.get("unknown_top_score", 0.01))
        if max(self._vector_top_score, self._fts_top_score) < threshold:
            return content_units(query)
        return []

    def _check_vector_model(self, result: RetrievalResult) -> None:
        rows = self.conn.execute(
            "SELECT DISTINCT model FROM vectors WHERE owner_kind=?", (KIND_CHUNK,)
        ).fetchall()
        models = {r["model"] for r in rows}
        self._vector_model_mismatch = bool(
            models and self.provider.embedding_model not in models
        )
        if models and self.provider.embedding_model not in models:
            result.warnings.append(
                "已存向量模型（%s）与当前 provider（%s）不一致，向量检索会被跳过；"
                "请运行 `kb reindex --embeddings`"
                % (", ".join(sorted(models)), self.provider.embedding_model)
            )

    def _community_summaries(self, query: str, hits: list[ChunkHit]) -> list[dict[str, Any]]:
        """Best-effort organization summaries for aggregate questions."""
        if not hits:
            return []
        try:
            return load_community_summaries(
                self.conn,
                query,
                hits,
                kb_id=str(self.config.get("kb_id") or ""),
                limit=max(1, int(self.cfg.get("graph_summary_limit", 3))),
            )
        except Exception:  # noqa: BLE001 - Graph RAG injection is additive
            return []

    # ------------------------------------------------------------ LLM 重排

    def _llm_rerank(
        self, query: str, hits: list[ChunkHit], *, result: RetrievalResult | None = None
    ) -> list[ChunkHit]:
        batch = hits[:max(1, int(self.cfg.get("rerank_top_n", 20)))]
        started = time.perf_counter()
        try:
            scores = rerank_scores(
                self.provider,
                query,
                [f"{h.doc_title}\n{h.text}" for h in batch],
                normalize=False,
            )
        except Exception as exc:  # noqa: BLE001 - rerank failure preserves RRF order
            if result is not None:
                result.corrective["rerank_status"] = f"failed:{type(exc).__name__}"
            return hits
        if result is not None:
            result.corrective["rerank_status"] = "ok"
            result.timings["rerank_ms"] = round((time.perf_counter() - started) * 1000, 1)

        return self._apply_rerank_scores(hits, scores, result=result)

    def _apply_rerank_scores(
        self, hits: list[ChunkHit], scores: dict[int, float], *, result: RetrievalResult | None = None
    ) -> list[ChunkHit]:
        batch = hits[:max(1, int(self.cfg.get("rerank_top_n", 20)))]
        if result is not None:
            result.corrective["rerank_status"] = "ok"

        # A strong lexical/vector consensus at RRF rank one is not something a
        # single noisy pointwise response should overturn.
        if batch and batch[0].score >= float(self.cfg.get("strong_rrf_score", 0.03)):
            scores[1] = max(scores.get(1, 0.0), max(scores.values(), default=0.0))

        # Group scores within the tie window before applying them. Original RRF
        # order therefore survives near-equal LLM scores instead of flipping on
        # hundredths produced by a small model.
        tie_window = max(0.0, float(self.cfg.get("rerank_tie_window", 2.0)))
        ranked_indices = sorted(
            (index for index in scores if 1 <= index <= len(batch)),
            key=lambda index: (-scores[index], index),
        )
        groups: list[list[int]] = []
        for index in ranked_indices:
            if groups and scores[groups[-1][-1]] - scores[index] <= tie_window:
                groups[-1].append(index)
            else:
                groups.append([index])
        for group in groups:
            group.sort()
        for group_rank, group in enumerate(groups):
            group_score = len(groups) - group_rank
            for position, index in enumerate(group):
                stable_rrf = 1.0 - (position / max(1, len(group) + 1)) * 0.01
                batch[index - 1].score = group_score + stable_rrf
        return hits
