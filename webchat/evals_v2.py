# -*- coding: utf-8 -*-
"""Multi-KB, multi-dimensional retrieval evaluation (v2).

The evaluator calls ``KnowledgeService.retrieve`` in-process for each case. It
reports retrieval hit rate / MRR, the abstention rejection rate, and a
knowledge-base x case-type matrix. No HTTP server or answer generator is used,
so the result measures the retrieval-side hallucination boundary directly.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
from collections import Counter, defaultdict
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import Settings

ROOT = Path(__file__).resolve().parent
DEFAULT_CASES = ROOT / "evals_v2.json"
DEFAULT_REPORT = ROOT / "docs" / "evals" / "baseline-v2.json"
DEFAULT_PLIST = Path.home() / "Library" / "LaunchAgents" / "com.xinghuan.chat.plist"
CASE_TYPES = {
    "fact-single",
    "fact-multi",
    "aggregate",
    "temporal",
    "abstention",
    "cross-KB",
    "paraphrase",
}
TOP_K = 6
ABSTENTION_SCORE_MAX = 0.02
Retriever = Callable[[str, int], dict[str, Any]]


def validate_cases(
    cases: Iterable[dict[str, Any]], *, allowed_kbs: Iterable[str] | None = None
) -> list[dict[str, Any]]:
    """Validate and return a deep copy of the v2 case schema."""
    output: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    allowed = set(allowed_kbs) if allowed_kbs is not None else None
    for index, raw in enumerate(cases, 1):
        case = deepcopy(raw)
        if not isinstance(case, dict):
            raise ValueError(f"case {index} must be an object")
        required = {
            "id",
            "kb_id",
            "type",
            "query",
            "source_document",
            "expected_document",
            "expected_keywords",
            "answer",
            "evidence",
            "paraphrase_of",
            "abstention_reason",
        }
        missing = sorted(required - set(case))
        if missing:
            raise ValueError(f"case {index} is missing fields: {', '.join(missing)}")
        case_id = str(case["id"]).strip()
        if not case_id:
            raise ValueError(f"case {index} has an empty id")
        if case_id in seen_ids:
            raise ValueError(f"duplicate case id: {case_id}")
        seen_ids.add(case_id)

        kb_id = str(case["kb_id"]).strip()
        if not kb_id or (allowed is not None and kb_id not in allowed):
            raise ValueError(f"case {case_id} has invalid kb_id: {kb_id}")

        case_type = str(case["type"]).strip()
        if case_type not in CASE_TYPES:
            raise ValueError(f"case {case_id} has invalid type: {case_type}")
        query = str(case["query"]).strip()
        if len(query) < 5:
            raise ValueError(f"case {case_id} has a query that is too short")

        keywords = case["expected_keywords"]
        if not isinstance(keywords, list) or not all(isinstance(item, str) for item in keywords):
            raise ValueError(f"case {case_id} expected_keywords must be a list of strings")
        keywords = [item.strip() for item in keywords if item.strip()]
        case["expected_keywords"] = keywords

        source = case["source_document"]
        expected_document = case["expected_document"]
        answer = str(case["answer"]).strip()
        evidence = str(case["evidence"]).strip()
        abstention_reason = str(case["abstention_reason"]).strip()

        if case_type == "abstention":
            if source is not None or expected_document is not None:
                raise ValueError(f"abstention case {case_id} must not have a source document")
            if keywords:
                raise ValueError(f"abstention case {case_id} must not have expected keywords")
            if answer or evidence:
                raise ValueError(f"abstention case {case_id} must not have an anchored answer")
            if not abstention_reason:
                raise ValueError(f"abstention case {case_id} needs abstention_reason")
        else:
            if not isinstance(source, str) or not source.strip():
                if case_type != "cross-KB":
                    raise ValueError(f"case {case_id} needs source_document")
            if not keywords:
                raise ValueError(f"case {case_id} needs at least one expected keyword")
            if case_type != "cross-KB" and (not answer or not evidence):
                raise ValueError(f"case {case_id} needs answer and evidence")

        case.update(
            {
                "id": case_id,
                "kb_id": kb_id,
                "type": case_type,
                "query": query,
                "source_document": source,
                "expected_document": expected_document,
                "answer": answer,
                "evidence": evidence,
                "abstention_reason": abstention_reason,
            }
        )
        output.append(case)
    return output


def load_cases(path: Path = DEFAULT_CASES) -> list[dict[str, Any]]:
    """Load evals_v2.json and validate its wrapper and cases."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("eval case file root must be an object")
    if int(payload.get("schema_version")) != 2:
        raise ValueError("unsupported eval schema version")
    raw_cases = payload.get("cases")
    if not isinstance(raw_cases, list):
        raise ValueError("eval case file must contain cases")
    cases = validate_cases(raw_cases)
    if not cases:
        raise ValueError("eval case file is empty")
    return cases


def registry_retriever(registry: Any) -> Retriever:
    """Adapt KnowledgeRegistry to a compact case-scoring interface."""
    services = getattr(registry, "services", None)
    if not isinstance(services, dict):
        raise TypeError("registry must expose a services mapping")

    def retrieve(query: str, kb_id: str, top_k: int = TOP_K) -> dict[str, Any]:
        service = services.get(kb_id)
        if service is None:
            return {"hits": [], "warnings": ["unknown kb_id"]}
        return service.retrieve(query, k=top_k)

    return retrieve


def _normalize_text(value: Any) -> str:
    return str(value or "").casefold().replace(" ", "")


def _document_match(case: dict[str, Any], hit: dict[str, Any]) -> bool:
    source = _normalize_text(case.get("source_document"))
    if not source:
        return False
    fields = [
        hit.get("source_uri"),
        hit.get("doc_title"),
        hit.get("doc_id"),
    ]
    if any(source in _normalize_text(field) for field in fields if field):
        return True
    expected = _normalize_text(case.get("expected_document"))
    return bool(expected and expected in _normalize_text(hit.get("doc_title")))


def _keyword_match(case: dict[str, Any], hit: dict[str, Any]) -> bool:
    haystack = _normalize_text(
        "\n".join(
            str(hit.get(field) or "")
            for field in ("doc_title", "heading_path", "citation", "text", "source_uri")
        )
    )
    return any(_normalize_text(keyword) in haystack for keyword in case.get("expected_keywords", []))


def score_case(
    case: dict[str, Any],
    retriever: Retriever,
    *,
    top_k: int = TOP_K,
    abstention_score_max: float = ABSTENTION_SCORE_MAX,
) -> dict[str, Any]:
    """Score one case against a JSON-shaped KnowledgeService result."""
    result = retriever(case["query"], case["kb_id"], top_k) or {}
    hits = list(result.get("hits") or [])[:top_k]
    scored: dict[str, Any] = {
        "id": case["id"],
        "kb_id": case["kb_id"],
        "type": case["type"],
        "query": case["query"],
        "hit": False,
        "rank": 0,
        "top_score": 0.0,
        "match": "",
    }

    if case["type"] == "abstention":
        top_score = max((float(hit.get("score") or 0.0) for hit in hits), default=0.0)
        scored["top_score"] = round(top_score, 6)
        scored["abstention_correct"] = top_score <= abstention_score_max
        scored["retrieval_count"] = len(hits)
        return scored

    for rank, hit in enumerate(hits, 1):
        if _document_match(case, hit):
            scored.update(hit=True, rank=rank, match="document")
            break
        if _keyword_match(case, hit):
            scored.update(hit=True, rank=rank, match="keyword")
            break
    scored["retrieval_count"] = len(hits)
    if hits:
        scored["top_score"] = round(float(hits[0].get("score") or 0.0), 6)
    return scored


def _empty_bucket() -> dict[str, Any]:
    return {
        "cases": 0,
        "retrieval_cases": 0,
        "hits": 0,
        "hit_rate": 0.0,
        "mrr": 0.0,
        "abstention_cases": 0,
        "abstention_correct": 0,
        "abstention_accuracy": 0.0,
    }


def _aggregate(bucket: dict[str, Any], scored_cases: Iterable[dict[str, Any]]) -> None:
    reciprocal = 0.0
    cases = list(scored_cases)
    for case in cases:
        bucket["cases"] += 1
        if case["type"] == "abstention":
            bucket["abstention_cases"] += 1
            if case.get("abstention_correct"):
                bucket["abstention_correct"] += 1
        else:
            bucket["retrieval_cases"] += 1
            if case.get("hit"):
                bucket["hits"] += 1
                reciprocal += 1.0 / case["rank"]
    if bucket["retrieval_cases"]:
        bucket["hit_rate"] = round(bucket["hits"] / bucket["retrieval_cases"], 4)
        bucket["mrr"] = round(reciprocal / bucket["retrieval_cases"], 4)
    if bucket["abstention_cases"]:
        bucket["abstention_accuracy"] = round(
            bucket["abstention_correct"] / bucket["abstention_cases"], 4
        )


def evaluate(
    retriever: Retriever,
    cases: Iterable[dict[str, Any]],
    *,
    top_k: int = TOP_K,
    abstention_score_max: float = ABSTENTION_SCORE_MAX,
) -> dict[str, Any]:
    """Evaluate all cases and build global, by-KB, by-type, and matrix reports."""
    case_list = validate_cases(cases)
    scored_cases = [
        score_case(
            case,
            retriever,
            top_k=top_k,
            abstention_score_max=abstention_score_max,
        )
        for case in case_list
    ]
    overall = _empty_bucket()
    _aggregate(overall, scored_cases)
    by_kb_scores: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_type_scores: dict[str, list[dict[str, Any]]] = defaultdict(list)
    matrix_scores: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    pairs = list(zip(case_list, scored_cases))
    for case, scored in pairs:
        by_kb_scores[case["kb_id"]].append(scored)
        by_type_scores[case["type"]].append(scored)
        matrix_scores[case["kb_id"]][case["type"]].append(scored)

    by_kb: dict[str, dict[str, Any]] = {}
    for kb_id, rows in by_kb_scores.items():
        bucket = _empty_bucket()
        _aggregate(bucket, rows)
        by_kb[kb_id] = bucket
    by_type: dict[str, dict[str, Any]] = {}
    for case_type, rows in by_type_scores.items():
        bucket = _empty_bucket()
        _aggregate(bucket, rows)
        by_type[case_type] = bucket
    matrix: dict[str, dict[str, dict[str, Any]]] = {}
    for kb_id, type_rows in matrix_scores.items():
        matrix[kb_id] = {}
        for case_type, rows in type_rows.items():
            bucket = _empty_bucket()
            _aggregate(bucket, rows)
            matrix[kb_id][case_type] = bucket

    metrics = {
        "cases": overall["cases"],
        "retrieval_cases": overall["retrieval_cases"],
        "hit_rate": overall["hit_rate"],
        "mrr": overall["mrr"],
        "abstention_cases": overall["abstention_cases"],
        "abstention_accuracy": overall["abstention_accuracy"],
    }
    return {
        "schema_version": 2,
        "metrics": metrics,
        "totals": overall,
        "by_kb": dict(sorted(by_kb.items())),
        "by_type": dict(sorted(by_type.items())),
        "matrix": {kb: dict(sorted(types.items())) for kb, types in sorted(matrix.items())},
        "cases": scored_cases,
    }


def apply_launchd_runtime_env(plist_path: Path = DEFAULT_PLIST) -> None:
    """Import the deployed DB and DeepSeek variables without logging values."""
    if not plist_path.exists():
        return
    with plist_path.open("rb") as handle:
        environment = (plistlib.load(handle).get("EnvironmentVariables") or {})
    for name in ("DEEPSEEK_API_KEY", "WEBCHAT_KB_DB_URL"):
        if name not in os.environ and environment.get(name):
            os.environ[name] = str(environment[name])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--top-k", type=int, default=TOP_K)
    parser.add_argument("--abstention-score-max", type=float, default=ABSTENTION_SCORE_MAX)
    parser.add_argument("--limit", type=int, default=0, help="evaluate only the first N cases")
    args = parser.parse_args(argv)

    apply_launchd_runtime_env()
    # Imported here so unit tests can exercise scoring without model dependencies.
    from .knowledge import KnowledgeRegistry

    cases = load_cases(args.cases)
    if args.limit > 0:
        cases = cases[: args.limit]
    registry = KnowledgeRegistry(Settings.from_env())
    report = evaluate(
        registry_retriever(registry),
        cases,
        top_k=args.top_k,
        abstention_score_max=args.abstention_score_max,
    )
    report["configuration"] = {
        "top_k": args.top_k,
        "abstention_score_max": args.abstention_score_max,
        "case_file": Path(os.path.relpath(args.cases, ROOT)).as_posix(),
    }
    report["kb_corpus"] = {
        kb_id: service.corpus
        for kb_id, service in getattr(registry, "services", {}).items()
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report["metrics"], ensure_ascii=False, sort_keys=True))
    print("\nby KB")
    for kb_id, row in report["by_kb"].items():
        print(
            f"  {kb_id}: cases={row['cases']} hit_rate={row['hit_rate']:.4f} "
            f"mrr={row['mrr']:.4f} abstention={row['abstention_accuracy']:.4f}"
        )
    print("\nby type")
    for case_type, row in report["by_type"].items():
        print(
            f"  {case_type}: cases={row['cases']} hit_rate={row['hit_rate']:.4f} "
            f"mrr={row['mrr']:.4f} abstention={row['abstention_accuracy']:.4f}"
        )
    print(f"\nwrote report: {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
