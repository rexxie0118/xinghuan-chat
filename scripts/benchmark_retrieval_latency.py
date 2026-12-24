# -*- coding: utf-8 -*-
"""In-process retrieval latency benchmark for personal and all-KB modes.

Run against the production-shaped corpus without starting FastAPI:

    WEBCHAT_KB_DB_URL=postgresql://... python scripts/benchmark_retrieval_latency.py \
        --root /path/to/deployed/webchat --runs 2

The DSN comes from the environment; this script intentionally has no
hard-coded connection credentials.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from webchat.config import Settings
from webchat.evals_v2 import apply_launchd_runtime_env
from webchat.knowledge import KnowledgeRegistry, MultiKnowledgeService


QUERIES = [
    "漕运和大运河的关系是什么？",
    "河西走廊的历史意义？",
    "Agent 面试有哪些要点？",
    "星图科技的核心产品是什么？",
    "发布失败了怎么回滚？",
    "年假有几天？",
    "信息安全要求是什么？",
    "北极星项目的负责人是谁？",
]


def percentile(values: list[float], percent: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * percent / 100
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] * (1 - fraction) + ordered[upper] * fraction


def timings(samples: list[float]) -> dict[str, float]:
    return {
        "samples": len(samples),
        "p50_ms": round(statistics.median(samples), 1),
        "p95_ms": round(percentile(samples, 95), 1),
        "mean_ms": round(statistics.mean(samples), 1),
    }


def bench_single(service: Any, queries: list[str], runs: int) -> dict[str, Any]:
    started = time.perf_counter()
    result = service.retrieve(queries[0], k=6)
    cold_ms = (time.perf_counter() - started) * 1000
    samples: list[float] = []
    for _ in range(runs):
        for query in queries:
            started = time.perf_counter()
            service.retrieve(query, k=6)
            samples.append((time.perf_counter() - started) * 1000)
    return {
        "cold_first_query_ms": round(cold_ms, 1),
        **timings(samples),
        "hits_first_cold": len(result.get("hits") or []),
    }


def bench_multi(services: list[Any], queries: list[str], runs: int) -> dict[str, Any]:
    multi = MultiKnowledgeService(services[0].settings, services)
    started = time.perf_counter()
    result = multi.retrieve(queries[0], k=6)
    cold_ms = (time.perf_counter() - started) * 1000
    samples: list[float] = []
    for _ in range(runs):
        for query in queries:
            started = time.perf_counter()
            multi.retrieve(query, k=6)
            samples.append((time.perf_counter() - started) * 1000)
    return {
        "cold_first_query_ms": round(cold_ms, 1),
        **timings(samples),
        "hits_first_cold": len(result.get("hits") or []),
        "source_hits_first_cold": result.get("stats", {}).get("source_hits", 0),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, help="deployed webchat directory containing knowledge files")
    parser.add_argument("--runs", type=int, default=1, help="full query-set repetitions")
    parser.add_argument("--output", type=Path, help="optional JSON report path")
    args = parser.parse_args(argv)

    apply_launchd_runtime_env()
    settings = Settings.from_env()
    if args.root:
        settings = replace(settings, root=args.root.resolve())
    queries = QUERIES
    started = time.perf_counter()
    registry = KnowledgeRegistry(settings)
    registry_ms = (time.perf_counter() - started) * 1000
    services = registry.all()
    report = {
        "configuration": {
            "root": str(settings.root),
            "kb_db_url_configured": bool(settings.kb_db_url),
            "runs": args.runs,
        },
        "registry_init_ms": round(registry_ms, 1),
        "corpus": {service.info.id: service.corpus for service in services},
        "single_personal": bench_single(registry.services["personal"], queries, args.runs),
        "multi_all": bench_multi(services, queries, args.runs),
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
