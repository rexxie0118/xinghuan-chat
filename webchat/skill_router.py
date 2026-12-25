"""Automatic Prompt-Skill routing.

The router adds a lightweight "how to answer" decision on top of the existing
signal router.  It never changes the execution tier: ``relevant_evidence`` and
``complexity`` continue to decide direct/agent.  A skill match only supplies
domain instructions (or selects the already-implemented imported-skill path
when the caller explicitly runs in Agent mode).

Matching is intentionally cheap:
1. deterministic keyword/trigger containment can short-circuit;
2. otherwise one query embedding is compared with process-cached description
   vectors.  Vectors are warmed in one batch at application startup.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import numpy as np

from .skills_registry import GENERATED_SKILLS_DIR, SkillRegistry, load_skill_text

_THRESHOLD = 0.52
_QUERY_CACHE_MAX = 256
_GENERIC_WORDS = {
    "面向", "助手", "问答", "部门", "公司", "内部", "公共", "知识库",
    "优先", "使用", "回答", "说明", "明确", "涉及", "情况", "建议", "联系",
}
_PUNCT_RE = re.compile(r"[、，。；：,!/?？\s]+")
_TERM_SPLIT_RE = re.compile(r"[、，。；：,!/?？\s]+|与|和|及|或")
_TERM_PREFIX_RE = re.compile(r"^(?:面向|涉及|优先使用|用于|支持)")


def _clean(text: Any) -> str:
    return " ".join(str(text or "").split())


def _fingerprint(*parts: Any) -> str:
    value = "\x00".join(str(part or "") for part in parts)
    return hashlib.sha256(value.encode("utf-8", "ignore")).hexdigest()[:20]


def _front_matter(markdown: str) -> tuple[dict[str, str], str]:
    lines = str(markdown or "").lstrip().splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, str(markdown or "")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return {}, str(markdown or "")
    meta: dict[str, str] = {}
    for line in lines[1:end]:
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        meta[key.strip().lower()] = value.strip().strip("'\"")
    return meta, "\n".join(lines[end + 1 :])


def _first_paragraph(markdown: str, limit: int = 800) -> str:
    _meta, body = _front_matter(markdown)
    lines: list[str] = []
    in_code = False
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not line or line.startswith("#"):
            if lines:
                break
            continue
        if line.startswith(("-", "*", "+", ">")) or re.match(r"^\d+[.)、]", line):
            line = re.sub(r"^[-*+>\s]+", "", line)
            line = re.sub(r"^\d+[.)、]\s*", "", line)
        if line:
            lines.append(line)
        elif lines:
            break
    return _clean(" ".join(lines))[:limit]


def _trigger_terms(name: str, description: str, markdown: str) -> list[str]:
    meta, _ = _front_matter(markdown)
    raw: list[str] = []
    for key in ("keywords", "keyword", "triggers", "trigger", "适用", "适用场景"):
        value = meta.get(key) or ""
        raw.extend(part for part in _PUNCT_RE.split(value) if part)
    raw.extend(part for part in _TERM_SPLIT_RE.split(description) if part)
    raw.append(str(name or ""))
    terms: list[str] = []
    seen: set[str] = set()
    for term in raw:
        clean = _clean(term).lower().strip("。.：:；;、")
        clean = _TERM_PREFIX_RE.sub("", clean)
        for suffix in ("的问答", "问答", "知识助手", "政策助手"):
            if clean.endswith(suffix):
                clean = clean[: -len(suffix)]
        clean = clean.strip("的与和及或")
        if len(clean) < 2 or clean in seen:
            continue
        # Domain nouns are useful; presentation-only phrases are not.
        if clean in _GENERIC_WORDS or clean in {
            "知识库", "公共知识库", "个人待遇", "例外情况", "人事同事",
        }:
            continue
        seen.add(clean)
        terms.append(clean)
    return terms[:24]


def _cosine(query: np.ndarray, vectors: np.ndarray) -> np.ndarray:
    if vectors.size == 0:
        return np.zeros(0, dtype=np.float32)
    qnorm = float(np.linalg.norm(query))
    vnorms = np.linalg.norm(vectors, axis=1)
    denom = vnorms * qnorm
    out = np.zeros(len(vnorms), dtype=np.float32)
    np.divide(vectors @ query, denom, out=out, where=denom > 0)
    return out.astype(np.float32, copy=False)


@dataclass(frozen=True)
class SkillCandidate:
    id: str
    name: str
    description: str
    markdown: str
    source: str
    enabled: bool = True
    department: str = ""

    @property
    def router_text(self) -> str:
        return f"{self.name}\n{self.description}\n{_first_paragraph(self.markdown)}"

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "score": 0.0,
            "source": self.source,
            "department": self.department,
        }


@dataclass(frozen=True)
class SkillMatch:
    id: str
    name: str
    score: float
    source: str
    method: str
    markdown: str
    department: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "score": round(float(self.score), 4),
            "source": self.source,
            "method": self.method,
            "department": self.department,
        }


def load_skill_candidates(
    conn: Any,
    user: Mapping[str, Any] | None = None,
    *,
    include_disabled: bool = False,
    registry_db_path: Any = None,
    registry_base_dir: Any = None,
) -> list[SkillCandidate]:
    """Load the three existing skill stores without creating a new one.

    Personal imported skills are user-scoped; department Prompt Skills obey the
    department/enabled visibility already used by ``/api/agents``.  The
    procedural ``skills_registry`` files provide the third compatible source.
    """
    out: list[SkillCandidate] = []
    seen: set[str] = set()
    user_id = str((user or {}).get("id") or "")
    role = str((user or {}).get("role") or "member")
    department = str((user or {}).get("department") or "")

    if user_id:
        rows = conn.execute(
            "SELECT id,name,description,markdown,kind FROM agents"
            " WHERE user_id=? AND kind='skill' ORDER BY created_at DESC",
            (user_id,),
        ).fetchall()
        for row in rows:
            item = SkillCandidate(
                id=str(row["id"]), name=str(row["name"]),
                description=str(row["description"] or ""),
                markdown=str(row["markdown"] or ""), source="personal",
            )
            if item.id not in seen:
                seen.add(item.id)
                out.append(item)

    clauses: list[str] = []
    params: list[Any] = []
    if not include_disabled:
        clauses.append("enabled=1")
    if role != "admin":
        clauses.append("department=?")
        params.append(department)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        "SELECT id,department,name,description,markdown,enabled,kind FROM department_agents"
        + where + " ORDER BY department,name",
        tuple(params),
    ).fetchall()
    for row in rows:
        item = SkillCandidate(
            id=str(row["id"]), name=str(row["name"]),
            description=str(row["description"] or ""),
            markdown=str(row["markdown"] or ""), source="department",
            enabled=bool(row["enabled"]),
            department=str(row["department"] or ""),
        )
        if item.id not in seen:
            seen.add(item.id)
            out.append(item)

    path = registry_db_path
    if path is not None:
        try:
            records = SkillRegistry(path).list_enabled()
        except Exception:  # noqa: BLE001 - optional store must not break chat
            records = []
        for record in records:
            if record.name in seen:
                continue
            try:
                text = load_skill_text(
                    record.name, base_dir=registry_base_dir or GENERATED_SKILLS_DIR
                )
            except Exception:  # noqa: BLE001 - unreadable skill is not routeable
                continue
            item = SkillCandidate(
                id=f"registry:{record.name}", name=record.name,
                description=_first_paragraph(text, 240), markdown=text,
                source="registry", enabled=bool(record.enabled),
            )
            seen.add(item.id)
            out.append(item)
    return out


class SkillRouter:
    """Cache-backed, fail-closed skill matcher."""

    def __init__(self, settings: Any = None, *, threshold: float = _THRESHOLD) -> None:
        self.settings = settings
        self.threshold = float(threshold)
        self._vectors: OrderedDict[tuple[str, int, str, str], np.ndarray] = OrderedDict()
        self._queries: OrderedDict[tuple[str, int, str], np.ndarray] = OrderedDict()
        self._lock = threading.RLock()

    def warm(
        self,
        candidates: Sequence[SkillCandidate],
        embedder: Any,
    ) -> int:
        """Pre-encode candidate router text in one batch."""
        texts = [item.router_text for item in candidates]
        if not texts or embedder is None:
            return 0
        vectors = np.asarray(embedder.embed(texts), dtype=np.float32)
        if vectors.shape[0] != len(candidates):
            return 0
        model = str(getattr(embedder, "model", "") or "")
        dim = int(getattr(embedder, "dim", 0) or vectors.shape[1])
        with self._lock:
            for item, vector in zip(candidates, vectors):
                key = (model, dim, item.source, _fingerprint(item.id, item.router_text))
                self._vectors[key] = np.asarray(vector, dtype=np.float32)
                self._vectors.move_to_end(key)
            while len(self._vectors) > 4096:
                self._vectors.popitem(last=False)
        return len(candidates)

    def _keyword_score(self, question: str, item: SkillCandidate) -> tuple[float, str | None]:
        q = _clean(question).lower()
        if not q:
            return 0.0, None
        name = _clean(item.name).lower()
        if name and (name in q or q in name):
            return 0.62, "keyword:name"
        matched: list[str] = []
        score = 0.0
        for term in _trigger_terms(item.name, item.description, item.markdown):
            if term in q:
                # One clear domain noun is a usable fast short-circuit.
                weight = 0.56 if len(term) >= 3 else 0.56
                score = min(0.65, score + weight)
                matched.append(term)
        if not matched:
            return 0.0, None
        return score, "keyword:" + ",".join(matched[:3])

    def _query_vector(self, question: str, embedder: Any) -> np.ndarray:
        model = str(getattr(embedder, "model", "") or "")
        dim = int(getattr(embedder, "dim", 0) or 0)
        key = (model, dim, _clean(question))
        with self._lock:
            cached = self._queries.get(key)
            if cached is not None:
                self._queries.move_to_end(key)
                return cached
        vector = np.asarray(embedder.embed([question]), dtype=np.float32)[0]
        with self._lock:
            self._queries[key] = vector
            self._queries.move_to_end(key)
            while len(self._queries) > _QUERY_CACHE_MAX:
                self._queries.popitem(last=False)
        return vector

    def match(
        self,
        question: str,
        candidates: Sequence[SkillCandidate],
        embedder: Any,
    ) -> tuple[SkillMatch | None, int, int]:
        """Return best match, elapsed milliseconds and candidate count."""
        started = time.perf_counter()
        active = [item for item in candidates if item.enabled and _clean(item.name)]
        try:
            best: SkillMatch | None = None
            for item in active:
                score, method = self._keyword_score(question, item)
                if score >= self.threshold and (best is None or score > best.score):
                    best = SkillMatch(
                        id=item.id, name=item.name, score=score, source=item.source,
                        method=method or "keyword", markdown=item.markdown,
                        department=item.department,
                    )
            if best is None and embedder is not None and active:
                query = self._query_vector(question, embedder)
                missing: list[SkillCandidate] = []
                keys: list[tuple[str, int, str, str]] = []
                model = str(getattr(embedder, "model", "") or "")
                dim = int(getattr(embedder, "dim", 0) or 0)
                for item in active:
                    key = (model, dim, item.source, _fingerprint(item.id, item.router_text))
                    keys.append(key)
                    with self._lock:
                        if key not in self._vectors:
                            missing.append(item)
                if missing:
                    vectors = np.asarray(embedder.embed([x.router_text for x in missing]), dtype=np.float32)
                    if vectors.shape[0] == len(missing):
                        with self._lock:
                            for item, vector in zip(missing, vectors):
                                key = (model, dim, item.source, _fingerprint(item.id, item.router_text))
                                self._vectors[key] = np.asarray(vector, dtype=np.float32)
                                self._vectors.move_to_end(key)
                with self._lock:
                    vectors = np.stack([self._vectors.get(key, np.zeros(0, dtype=np.float32)) for key in keys]) if keys else np.zeros((0, 0), dtype=np.float32)
                # Cached vectors for one provider always share a dimension.  The
                # fallback keeps a malformed optional provider from crashing chat.
                if vectors.ndim == 2 and vectors.shape[1]:
                    scores = _cosine(query, vectors)
                    index = int(np.argmax(scores))
                    score = float(scores[index])
                    if score >= self.threshold:
                        item = active[index]
                        best = SkillMatch(
                            id=item.id, name=item.name, score=score,
                            source=item.source, method="embedding",
                            markdown=item.markdown, department=item.department,
                        )
            elapsed = int((time.perf_counter() - started) * 1000)
            return best, elapsed, len(active)
        except Exception:  # noqa: BLE001 - router is optional by design
            return None, int((time.perf_counter() - started) * 1000), len(active)


def skill_instruction_memories(match: SkillMatch | None) -> list[dict[str, Any]]:
    """Represent a skill as a prompt-only record for KnowledgeService.answer.

    This uses the existing memory pipe without touching retrieval.  Prompt
    assembly separates this marker from real user memories, so no fabricated
    [n] citation can be attached to it.
    """
    if match is None:
        return []
    return [{
        "id": f"skill_instruction:{match.id}",
        "kind": "__skill_instruction__",
        "content": match.markdown,
        "score": 1.0,
        "valid_from": "",
    }]
