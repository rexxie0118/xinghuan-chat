"""Deterministic four-signal routing between direct answers and agents.

The router is intentionally a pure rule evaluator.  It does not call a model and
never persists data; ``AgentRunner`` owns the audit event and mode override.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# Keep categories separate so a later confidence reviewer can see whether the
# rule matched one intent or several conflicting execution intents.
EXECUTION_VERBS: dict[str, tuple[re.Pattern[str], ...]] = {
    "run": (
        re.compile(r"(?:帮我|帮忙|请)?(?:跑(?:一?下|一次|起来)?|运行|执行)"),
    ),
    "compute": (
        re.compile(r"(?:帮我|帮忙|请)?(?:计算|算一?下|算出|统计)"),
    ),
    "modify": (
        re.compile(r"(?:修改|更新|删除|替换)"),
        re.compile(
            r"(?:帮我|帮忙|请|需要)?改(?:配置|密码|代码|数据|状态|一?下|成|为|到|掉)"
        ),
    ),
    "deploy": (
        re.compile(r"(?:部署|上线|发布)"),
    ),
    "create": (
        re.compile(r"(?:创建|新建|新增|添加)"),
    ),
}

_DIRECT = "direct"
_AGENT = "agent"


def _mapping(value: Any) -> Mapping[Any, Any] | None:
    return value if isinstance(value, Mapping) else None


def _signal_value(report: Any, key: str) -> Any:
    row = _mapping(report)
    if row is None:
        return None
    if key in row:
        return row[key]
    nested = _mapping(row.get("signals"))
    return nested.get(key) if nested is not None else None


def _report_dict(report: Any) -> dict[Any, Any]:
    """Accept AssembledContext, its public dict, or a small test fixture."""
    if isinstance(report, Mapping):
        return dict(report)
    for attr in ("source_items", "signals", "sources_hit"):
        if hasattr(report, attr):
            values: dict[Any, Any] = {}
            if hasattr(report, "source_items"):
                values["source_items"] = getattr(report, "source_items")
            if hasattr(report, "signals"):
                values["signals"] = getattr(report, "signals")
            if hasattr(report, "sources_hit"):
                values["sources_hit"] = getattr(report, "sources_hit")
            return values
    return {}


def _items(value: Any) -> list[Any]:
    if isinstance(value, Mapping):
        container = value.get("hits")
        if container is None:
            container = value.get("source_items", {}).get("kb_evidence") if isinstance(
                value.get("source_items"), Mapping
            ) else None
        value = container
    if not isinstance(value, (list, tuple)):
        return []
    return list(value)


def _kb_evidence(report: Any) -> list[Any]:
    row = _report_dict(report)
    if row is None:
        return []
    if "kb_evidence" in row:
        return _items(row.get("kb_evidence"))
    source_items = row.get("source_items")
    if isinstance(source_items, Mapping):
        return _items(source_items.get("kb_evidence"))
    if "hits" in row:
        return _items(row.get("hits"))
    return []


def _top_relevance(report: Any) -> str:
    evidence = _kb_evidence(report)
    explicit = _signal_value(report, "relevant")
    if isinstance(explicit, bool) and not evidence:
        return "relevant" if explicit else "irrelevant"
    if not evidence:
        return ""
    first = evidence[0]
    if isinstance(first, Mapping):
        return str(first.get("relevance") or first.get("label") or "").strip().lower()
    return str(getattr(first, "relevance", "") or "").strip().lower()


def _complexity_level(complexity: Any) -> str:
    if isinstance(complexity, Mapping):
        raw = complexity.get("level", complexity.get("classification", complexity.get("complexity", "")))
    else:
        raw = getattr(complexity, "level", complexity)
    if isinstance(raw, Mapping):
        raw = raw.get("level", "")
    return str(raw or "").strip().lower()


def _complexity_source(complexity: Any) -> str:
    if isinstance(complexity, Mapping):
        raw = complexity.get("source", "")
    else:
        raw = getattr(complexity, "source", "")
    return str(raw or "").strip().lower()


def _web_lookup_elevated(report: Any) -> bool:
    signals = getattr(report, "signals", None)
    if signals is None:
        row = _mapping(report)
        if row is not None:
            signals = row.get("signals")
    if isinstance(signals, Mapping):
        value = signals.get("web_lookup")
        return value is True or str(value or "").lower() == "web_lookup"
    if isinstance(signals, (list, tuple, set)):
        return "web_lookup" in signals
    return False


def detect_execution_verbs(question: str) -> list[str]:
    """Return deterministic execution-intent categories for rule auditing."""
    text = " ".join(str(question or "").split())
    return [name for name, patterns in EXECUTION_VERBS.items() if any(p.search(text) for p in patterns)]


def route_tier(
    question: str,
    assembled_report: Any,
    complexity: Any,
    mode: str = "",
    skill_match: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate the four routing signals and apply the mode override.

    ``mode=rag`` always chooses direct; if the rule decision was agent, the
    caller must surface a switch-to-Agent hint rather than silently executing.
    ``mode=agent`` always chooses the executable agent tier. Empty/unknown mode
    is the auto mode used by tests and future callers.
    """
    normalized_mode = "rag" if mode == "rag" else "agent" if mode == "agent" else "auto"
    relevant = _top_relevance(assembled_report) == "relevant"
    complexity_simple = _complexity_level(complexity) == "simple"
    web_lookup = _web_lookup_elevated(assembled_report)
    verb_hits = detect_execution_verbs(question)
    execution_verb = bool(verb_hits)
    rule_direct = (
        relevant
        and complexity_simple
        and not web_lookup
        and not execution_verb
    )
    rule_tier = _DIRECT if rule_direct else _AGENT
    if normalized_mode == "rag":
        tier = _DIRECT
    elif normalized_mode == "agent":
        tier = _AGENT
    else:
        tier = rule_tier
    return {
        "tier": tier,
        "signals": {
            "relevant_evidence": relevant,
            "complexity": complexity_simple,
            "complexity_level": _complexity_level(complexity),
            "complexity_source": _complexity_source(complexity),
            "web_lookup_elevated": web_lookup,
            "execution_verb": execution_verb,
            "execution_verbs": verb_hits,
            "rule_tier": rule_tier,
            "skill_match": dict(skill_match) if isinstance(skill_match, Mapping) else None,
        },
        "skill_match": dict(skill_match) if isinstance(skill_match, Mapping) else None,
        "override": normalized_mode != "auto",
    }
