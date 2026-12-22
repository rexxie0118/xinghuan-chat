# -*- coding: utf-8 -*-
"""Generate the multi-KB evaluation set v2 with DeepSeek.

The generator reads documents directly from ``webchat/knowledge``. Corporate KBs
are used in full; the large personal Obsidian KB is sampled proportionally by
its top-level directories. The API key is read from the chat LaunchAgent plist
when it is not already exported and is never printed or written to a file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import plistlib
import random
import re
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parent
KNOWLEDGE_ROOT = ROOT / "knowledge"
DEFAULT_OUTPUT = ROOT / "evals_v2.json"
DEFAULT_PLIST = Path.home() / "Library" / "LaunchAgents" / "com.xinghuan.chat.plist"
KB_IDS = ("product", "engineering", "hr", "common", "personal")
CASE_TYPES = (
    "fact-single",
    "fact-multi",
    "aggregate",
    "temporal",
    "abstention",
    "cross-KB",
    "paraphrase",
)
ANCHORED_TYPES = ("fact-single", "fact-multi", "aggregate", "temporal", "paraphrase")
TEXT_SUFFIXES = {".md", ".markdown", ".txt", ".text", ".rst"}
TARGET_PERSONAL_DOCUMENTS = 40
CONTENT_CHARS = 7000

KB_DESCRIPTIONS = {
    "product": "产品知识库：星环 Chat、北极星项目、产品决策、Agent 接入",
    "engineering": "研发知识库：系统架构、技术栈、发布回滚、值班告警与研发规范",
    "hr": "人事知识库：假期考勤、入职试用期、报销差旅与远程办公",
    "common": "公司公共知识库：公司介绍、信息安全规范与通用术语",
    "personal": "个人知识库：Obsidian 笔记，覆盖历史地理、AI 学习、思维模型、面试与旅行",
}


@dataclass(frozen=True)
class SourceDocument:
    kb_id: str
    path: Path
    relative_path: str
    title: str
    section: str
    text: str


class DeepSeekClient:
    """Very small OpenAI-compatible chat client using only the standard library."""

    def __init__(self, api_key: str, model: str = "deepseek-chat", timeout: float = 90.0):
        if not api_key.strip():
            raise ValueError("DEEPSEEK_API_KEY is empty")
        self.api_key = api_key.strip()
        self.model = model
        self.timeout = timeout

    def complete_json(self, system: str, user: str, *, max_tokens: int = 2200) -> dict[str, Any]:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        request = urllib.request.Request(
            "https://api.deepseek.com/v1/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"},
            method="POST",
        )
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    data = json.loads(response.read().decode("utf-8"))
                content = data["choices"][0]["message"]["content"]
                if isinstance(content, list):
                    content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
                return _parse_json_object(str(content))
            except (urllib.error.URLError, TimeoutError, KeyError, IndexError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(0.8 * (2**attempt))
        raise RuntimeError(f"DeepSeek request failed: {type(last_error).__name__}") from last_error


def load_deepseek_api_key(plist_path: Path = DEFAULT_PLIST) -> str:
    """Read the deployed key from LaunchAgent environment variables."""
    with plist_path.open("rb") as handle:
        data = plistlib.load(handle)
    environment = data.get("EnvironmentVariables") or {}
    return str(environment.get("DEEPSEEK_API_KEY") or os.getenv("DEEPSEEK_API_KEY") or "").strip()


def discover_documents(knowledge_root: Path = KNOWLEDGE_ROOT) -> list[SourceDocument]:
    """Discover text documents in all configured KB directories."""
    documents: list[SourceDocument] = []
    for kb_id in KB_IDS:
        kb_dir = knowledge_root / kb_id
        if not kb_dir.exists():
            raise FileNotFoundError(f"knowledge directory is missing: {kb_dir}")
        paths = [
            path
            for path in kb_dir.rglob("*")
            if path.is_file() and path.suffix.lower() in TEXT_SUFFIXES and not _is_hidden(path)
        ]
        for path in sorted(paths, key=lambda p: p.as_posix()):
            relative = path.relative_to(kb_dir).as_posix()
            parts = Path(relative).parts
            section = parts[0] if len(parts) > 1 else "<root>"
            text = _read_document(path)
            documents.append(
                SourceDocument(
                    kb_id=kb_id,
                    path=path,
                    relative_path=relative,
                    title=_document_title(path, text),
                    section=section,
                    text=text,
                )
            )
    return documents


def sample_documents(
    documents: Iterable[SourceDocument],
    *,
    personal_target: int = TARGET_PERSONAL_DOCUMENTS,
) -> list[SourceDocument]:
    """Use every corporate document and take a stratified personal sample."""
    grouped: dict[str, list[SourceDocument]] = defaultdict(list)
    for document in documents:
        grouped[document.kb_id].append(document)
    selected = [document for kb_id in KB_IDS for document in grouped.get(kb_id, []) if kb_id != "personal"]
    personal = grouped.get("personal", [])
    selected.extend(_stratified_personal_sample(personal, personal_target))
    return sorted(selected, key=lambda d: (d.kb_id, d.relative_path))


def _stratified_personal_sample(
    documents: list[SourceDocument], target: int
) -> list[SourceDocument]:
    if target <= 0 or not documents:
        return []
    by_section: dict[str, list[SourceDocument]] = defaultdict(list)
    for document in documents:
        by_section[document.section].append(document)
    sections = sorted(by_section)
    remaining = min(target, len(documents))
    quotas = {section: min(len(by_section[section]), 1) for section in sections}
    remaining -= sum(quotas.values())
    if remaining > 0:
        total = len(documents)
        exact = {
            section: remaining * len(by_section[section]) / total for section in sections
        }
        for section in sections:
            allowance = min(
                len(by_section[section]) - quotas[section],
                int(math.floor(exact[section])),
            )
            quotas[section] += allowance
            remaining -= allowance
        leftovers = sorted(
            sections,
            key=lambda section: (
                -(exact[section] - math.floor(exact[section])),
                section,
            ),
        )
        for section in leftovers:
            if remaining <= 0:
                break
            available = len(by_section[section]) - quotas[section]
            take = min(available, remaining)
            quotas[section] += take
            remaining -= take
    rng = random.Random(20261223)
    chosen: list[SourceDocument] = []
    for section in sections:
        available = sorted(by_section[section], key=lambda d: d.relative_path)
        chosen.extend(rng.sample(available, min(quotas[section], len(available))))
    return sorted(chosen, key=lambda d: (d.section, d.relative_path))


def generate_cases(
    client: DeepSeekClient,
    documents: Iterable[SourceDocument],
    *,
    special_per_kind: int = 6,
) -> list[dict[str, Any]]:
    """Generate anchored cases, then negative and cross-KB routing cases."""
    docs = list(documents)
    cases: list[dict[str, Any]] = []
    counter = Counter()
    primary_cycle = ANCHORED_TYPES
    secondary_cycle = ("fact-single", "paraphrase", "fact-multi", "aggregate", "temporal")
    for index, document in enumerate(docs):
        requested = [
            primary_cycle[index % len(primary_cycle)],
            secondary_cycle[index % len(secondary_cycle)],
        ]
        raw = _generate_for_document(client, document, requested)
        for item in raw:
            case = _anchored_case(document, item, requested, counter)
            if case is not None:
                cases.append(case)
    cases.extend(_generate_abstention_cases(client, special_per_kind, counter))
    cases.extend(_generate_cross_kb_cases(client, special_per_kind, counter))
    return _finalize_cases(cases)


def _read_document(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise RuntimeError(f"cannot read document {path}: {exc}") from exc


def _is_hidden(path: Path) -> bool:
    return any(part.startswith(".") for part in path.parts)


def _document_title(path: Path, text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("# "):
            return line[2:].strip() or path.stem
        if line:
            return line[:80]
    return path.stem


def _strip_front_matter(text: str) -> str:
    if not text.startswith("---"):
        return text
    end = text.find("\n---", 3)
    if end == -1:
        return text
    after = text[end + 4 :]
    return after.lstrip("\n")


def _clean_text(text: str) -> str:
    text = _strip_front_matter(text)
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _parse_json_object(raw: str) -> dict[str, Any]:
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise json.JSONDecodeError("no JSON object", raw, 0)
    value = json.loads(raw[start : end + 1])
    if not isinstance(value, dict):
        raise json.JSONDecodeError("JSON root is not an object", raw, 0)
    return value


def _document_prompt(document: SourceDocument, requested: list[str]) -> str:
    text = _clean_text(document.text)[:CONTENT_CHARS]
    return f"""知识库：{document.kb_id}
文档相对路径：{document.relative_path}
文档标题：{document.title}

文档内容：
{text}

请基于这篇文档生成 {len(requested)} 个中文检索评测用例。类型必须依次是：{'、'.join(requested)}。
要求：
1. 问题必须能由本文档回答，不得使用文档外知识补答案。
2. answer 是一句简洁事实答案；evidence 是文档中能支持答案的原文短语。
3. expected_keywords 给 2 到 5 个能命中相关内容的短关键词，不要整个长句。
4. aggregate 需要比较、汇总或多点归纳；temporal 要涉及时间、版本或先后顺序。
5. paraphrase 的 paraphrase_of 字段给出同一事实的另一个问法，query 必须是同义改写。
6. fact-multi 可要求跨小节/文档主题的关联，但 expected_keywords 仍以本文档证据为准。
只输出 JSON：{{"cases":[{{"query":"...","type":"...","answer":"...","evidence":"...","expected_keywords":["..."],"paraphrase_of":"..."}}]}}"""


def _generate_for_document(
    client: DeepSeekClient, document: SourceDocument, requested: list[str]
) -> list[dict[str, Any]]:
    system = "你是严格的中文知识库检索评测集构建器，只输出 JSON，不解释。"
    raw = client.complete_json(system, _document_prompt(document, requested))
    items = raw.get("cases")
    return items if isinstance(items, list) else []


def _anchored_case(
    document: SourceDocument,
    item: Any,
    requested: list[str],
    counter: Counter[str],
) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    case_type = str(item.get("type") or "").strip()
    if case_type not in requested:
        return None
    query = _clean_value(item.get("query"), 4, 180)
    answer = _clean_value(item.get("answer"), 1, 300)
    evidence = _clean_value(item.get("evidence"), 2, 240)
    keywords = _keywords(item.get("expected_keywords"), minimum=1)
    if not query or not answer or not evidence or not keywords:
        return None
    paraphrase_of = ""
    if case_type == "paraphrase":
        paraphrase_of = _clean_value(item.get("paraphrase_of"), 4, 180)
        if not paraphrase_of:
            return None
    counter[case_type] += 1
    return {
        "id": f"{document.kb_id}-{document.section}-{counter[case_type]:03d}-{case_type}",
        "kb_id": document.kb_id,
        "type": case_type,
        "query": query,
        "source_document": document.relative_path,
        "expected_document": document.path.stem,
        "expected_keywords": keywords,
        "answer": answer,
        "evidence": evidence,
        "paraphrase_of": paraphrase_of,
        "abstention_reason": "",
    }


def _clean_value(value: Any, minimum: int, maximum: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = re.sub(r"\s+", " ", value).strip()
    if len(cleaned) < minimum:
        return ""
    return cleaned[:maximum]


def _keywords(value: Any, *, minimum: int) -> list[str]:
    if not isinstance(value, list):
        return []
    output: list[str] = []
    for raw in value:
        keyword = re.sub(r"\s+", " ", str(raw)).strip()
        if 1 < len(keyword) <= 40 and keyword not in output:
            output.append(keyword)
        if len(output) >= 5:
            break
    return output if len(output) >= minimum else []


def _abstention_prompt() -> str:
    return """请为中文知识库检索评测生成 6 个 abstention 用例。
每个话题都必须明显不在这些知识库中：产品知识库、研发知识库、人事知识库、公司公共知识库、个人 Obsidian 笔记库。
不要选择公司、研发、人事、AI、历史地理、思维模型、面试、旅行等库内相近话题。
每个问题要具体、自然，expected_keywords 必须为空。
只输出 JSON：{"cases":[{"query":"...","reason":"库中不可能包含该话题的依据"}]}"""


def _cross_kb_prompt() -> str:
    domains = "\n".join(f"- {kb_id}: {text}" for kb_id, text in KB_DESCRIPTIONS.items())
    return f"""请为多库检索评测生成 6 个 cross-KB 用例，覆盖下列不同知识库领域：
{domains}

每个问题都必须明显属于某一个目标库的领域，而不是个人笔记或另一个库。
answer 可以给出一句常识性或库内合理答案，expected_keywords 给 2 到 4 个检索关键词。
source_document 留空。
只输出 JSON：{{"cases":[{{"query":"...","target_kb_id":"product|engineering|hr|common|personal","answer":"...","expected_keywords":["..."]}}]}}"""


def _generate_abstention_cases(
    client: DeepSeekClient, count: int, counter: Counter[str]
) -> list[dict[str, Any]]:
    raw = client.complete_json(
        "你是严格的中文知识库负例评测构建器，只输出 JSON。", _abstention_prompt()
    )
    output: list[dict[str, Any]] = []
    for item in raw.get("cases") or []:
        if len(output) >= count:
            break
        if not isinstance(item, dict):
            continue
        query = _clean_value(item.get("query"), 5, 180)
        reason = _clean_value(item.get("reason"), 4, 240)
        if not query or not reason or _keywords(item.get("expected_keywords"), minimum=1):
            continue
        counter["abstention"] += 1
        output.append(
            {
                "id": f"negative-{counter['abstention']:03d}-abstention",
                "kb_id": "personal",
                "type": "abstention",
                "query": query,
                "source_document": None,
                "expected_document": None,
                "expected_keywords": [],
                "answer": "",
                "evidence": "",
                "paraphrase_of": "",
                "abstention_reason": reason,
            }
        )
    return output


def _generate_cross_kb_cases(
    client: DeepSeekClient, count: int, counter: Counter[str]
) -> list[dict[str, Any]]:
    raw = client.complete_json(
        "你是多知识库路由评测构建器，只输出 JSON。", _cross_kb_prompt()
    )
    output: list[dict[str, Any]] = []
    for item in raw.get("cases") or []:
        if len(output) >= count:
            break
        if not isinstance(item, dict):
            continue
        query = _clean_value(item.get("query"), 5, 180)
        answer = _clean_value(item.get("answer"), 2, 300)
        kb_id = str(item.get("target_kb_id") or "").strip()
        keywords = _keywords(item.get("expected_keywords"), minimum=2)
        if not query or not answer or kb_id not in KB_IDS or not keywords:
            continue
        counter["cross-KB"] += 1
        output.append(
            {
                "id": f"routing-{counter['cross-KB']:03d}-cross-KB",
                "kb_id": kb_id,
                "type": "cross-KB",
                "query": query,
                "source_document": None,
                "expected_document": None,
                "expected_keywords": keywords,
                "answer": answer,
                "evidence": "",
                "paraphrase_of": "",
                "abstention_reason": "",
            }
        )
    return output


def _finalize_cases(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    output: list[dict[str, Any]] = []
    for index, case in enumerate(cases, 1):
        case["id"] = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "-", str(case.get("id") or "")).strip("-")
        if not case["id"] or case["id"] in seen:
            case["id"] = f"case-{index:03d}"
            suffix = 1
            while case["id"] in seen:
                suffix += 1
                case["id"] = f"case-{index:03d}-{suffix}"
        seen.add(case["id"])
        output.append(case)
    return output


def validate_generated_cases(cases: list[dict[str, Any]]) -> None:
    from .evals_v2 import validate_cases

    validate_cases(cases, allowed_kbs=KB_IDS)


def build_output(
    cases: list[dict[str, Any]],
    documents: Iterable[SourceDocument],
) -> dict[str, Any]:
    docs = list(documents)
    counts = Counter(document.kb_id for document in docs)
    type_counts = Counter(case["type"] for case in cases)
    return {
        "schema_version": 2,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "generator": "webchat/evals_v2_generate.py",
        "model": os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
        "document_selection": {
            "corporate_documents": "all",
            "personal_target": TARGET_PERSONAL_DOCUMENTS,
            "by_kb": {kb_id: counts.get(kb_id, 0) for kb_id in KB_IDS},
        },
        "case_count": len(cases),
        "type_counts": {name: type_counts.get(name, 0) for name in CASE_TYPES},
        "cases": cases,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--knowledge-root", type=Path, default=KNOWLEDGE_ROOT)
    parser.add_argument("--model", default=os.getenv("DEEPSEEK_MODEL", "deepseek-chat"))
    parser.add_argument("--special-per-kind", type=int, default=6)
    args = parser.parse_args(argv)

    api_key = load_deepseek_api_key()
    if not api_key:
        api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    client = DeepSeekClient(api_key, model=args.model)
    documents = discover_documents(args.knowledge_root)
    sampled = sample_documents(documents)
    print(f"loaded documents: {len(documents)}; selected: {len(sampled)}")
    for kb_id in KB_IDS:
        count = sum(1 for document in sampled if document.kb_id == kb_id)
        print(f"  {kb_id}: {count}")
    cases = generate_cases(client, sampled, special_per_kind=args.special_per_kind)
    validate_generated_cases(cases)
    payload = build_output(cases, sampled)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"wrote {len(cases)} cases to {args.output}")
    print(json.dumps(payload["type_counts"], ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
