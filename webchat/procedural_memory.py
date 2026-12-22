"""Procedural memory — reflection drafts reusable skills from selfiter runs.

Slice 1 scope: extract a ``SKILL.md`` draft (status=draft) from a finished
trajectory.  Drafts are written to ``webchat/skills/generated/<name>/SKILL.md``
and are **not** registered; only human review plus ``SkillRegistry.register``
can make a skill effective (see ``webchat/skills_registry.py``).

Everything else (loading skills into a pi session) is slice 2.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .util import iso

LOG = logging.getLogger("webchat.procedural_memory")

# 仓库根：webchat/ 的上一层（webchat/procedural_memory.py -> repo）
REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = Path(__file__).resolve().parent / "skills"
GENERATED_DIR = SKILLS_DIR / "generated"
SKILL_FILENAME = "SKILL.md"

# 五要素：缺一不可（顺序即提示词顺序）
REQUIRED_SECTIONS = (
    "适用环境",
    "前置条件",
    "操作步骤",
    "验证方式",
    "成功判据",
)

REFLECT_SYSTEM_PROMPT = (
    "你是 skill curator。读完一段已经成功的自主开发轨迹后，提炼出一份可复用的技能草稿。\n"
    "输出必须是 Markdown，并且严格包含以下五个二级标题，缺一不可、不可改名、不可为空：\n"
    "## 适用环境\n## 前置条件\n## 操作步骤\n## 验证方式\n## 成功判据\n"
    "规则：\n"
    "1. 只写轨迹里被实际验证过、可稳定复用的操作经验，不要编造未出现过的命令；\n"
    "2. 操作步骤写成可直接照做的编号清单；验证方式写清跑什么命令、看什么输出；\n"
    "3. 不要写入任何密钥、令牌、密码或私人信息；\n"
    "4. 第一行用 ``# <技能名>`` 做标题，技能名用短横线小写英文。\n"
)

# 复用 pi_handoff 的正则思路：密钥形态 -> 拒绝入库
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_style_key", re.compile(r"(?<![A-Za-z0-9])(?:sk|pk|rk)-[A-Za-z0-9_-]{8,}")),
    ("aws_access_key", re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])")),
    ("github_token", re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{16,}")),
    ("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "authorization_header",
        re.compile(r"(?i)authorization\s*:\s*bearer\s+[A-Za-z0-9._-]{8,}"),
    ),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret|password|passwd|access[_-]?token|token)"
            r"\s*[:=]\s*['\"]?[A-Za-z0-9._\-/+]{6,}"
        ),
    ),
)


class SkillDraftError(RuntimeError):
    """Raised when a reflection result cannot be turned into a draft."""


@dataclass
class SkillDraft:
    name: str
    status: str
    path: str
    content: str
    sections: dict[str, str] = field(default_factory=dict)
    skill_md: str = ""
    created_at: str = ""
    source_trajectory: str = ""

    def metadata(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "path": self.path,
            "sections": list(self.sections),
            "created_at": self.created_at,
            "source_trajectory": self.source_trajectory,
        }


# ------------------------------------------------------------------ secret scan


def scan_secrets(text: str) -> list[str]:
    """Return the names of secret patterns found in ``text`` (empty = clean)."""
    value = str(text or "")
    hits: list[str] = []
    for name, pattern in SECRET_PATTERNS:
        if pattern.search(value):
            hits.append(name)
    return hits


def contains_secret(text: str) -> bool:
    return bool(scan_secrets(text))


# --------------------------------------------------------------- trajectory io


def trajectory_candidates(task_id: str, worktree: Path | str | None = None) -> list[Path]:
    """Where an implementer may have dropped its trajectory."""
    bases = [Path(os.getenv("WEBCHAT_DATA_DIR") or (REPO_ROOT / "webchat" / "data"))]
    if worktree:
        bases.append(Path(worktree) / "webchat" / "data")
    out: list[Path] = []
    explicit = os.getenv("XINGHUAN_SELFITER_TRAJECTORY", "")
    if explicit:
        out.append(Path(explicit))
    for base in bases:
        run_dir = base / "runs" / task_id
        out.extend([run_dir / "trajectory.jsonl", run_dir / "trajectory.json"])
        out.extend(sorted((base / "selfiter" / task_id).glob("*.jsonl")))
    if worktree:
        out.append(Path(worktree) / "trajectory.json")
    return out


def locate_trajectory(task_id: str, worktree: Path | str | None = None) -> Path | None:
    for candidate in trajectory_candidates(task_id, worktree):
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate
        except OSError:
            continue
    return None


def load_trajectory(trajectory_path: Path | str) -> list[dict[str, Any]]:
    """Read a trajectory file (json / jsonl) into a flat message list."""
    path = Path(trajectory_path)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SkillDraftError(f"读取轨迹失败：{exc}") from exc
    text = raw.strip()
    if not text:
        return []
    if path.suffix == ".jsonl":
        return _parse_jsonl(text)
    try:
        payload = json.loads(text)
    except ValueError:
        return _parse_jsonl(text)
    if isinstance(payload, dict):
        messages = payload.get("messages")
        if isinstance(messages, list):
            return [m for m in messages if isinstance(m, dict)]
        return [payload]
    if isinstance(payload, list):
        return [m for m in payload if isinstance(m, dict)]
    return []


def _parse_jsonl(text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def render_trajectory(messages: list[dict[str, Any]], *, max_chars: int = 12000) -> str:
    """Flatten trajectory messages into a compact prompt body."""
    lines: list[str] = []
    for index, message in enumerate(messages[:80], start=1):
        role = str(message.get("role") or message.get("type") or "?")
        content = message.get("content")
        if isinstance(content, (list, dict)):
            content = json.dumps(content, ensure_ascii=False)
        text = _clip(content, 1200)
        extra = message.get("extra")
        if not text and isinstance(extra, dict):
            text = _clip(json.dumps(extra, ensure_ascii=False), 1200)
        if not text:
            continue
        lines.append(f"[{index}] {role}: {text}")
    body = "\n".join(lines)
    if len(body) > max_chars:
        body = body[: max_chars - 1] + "…"
    return body


# --------------------------------------------------------------- skill parsing


_HEADING_RE = re.compile(r"^\s{0,3}(#{1,3})\s+(.+?)\s*$")


# --------------------------------------------------------------- skill parsing


def parse_sections(text: str) -> dict[str, str]:
    """Split a skill draft into ``{二级标题: 正文}``."""
    sections: dict[str, list[str]] = {}
    current = ""
    body_started = False
    for line in str(text or "").splitlines():
        match = _HEADING_RE.match(line)
        if match:
            level = len(match.group(1))
            title = match.group(2).strip().strip("#").strip()
            if level >= 2:
                current = title
                sections.setdefault(current, [])
                body_started = True
                continue
            # level-1 标题：标题行本身不进任何 section
            continue
        if body_started and current:
            sections[current].append(line)
    return {key: "\n".join(value).strip() for key, value in sections.items()}


def missing_sections(text: str) -> list[str]:
    sections = parse_sections(text)
    return [
        name
        for name in REQUIRED_SECTIONS
        if not str(sections.get(name) or "").strip()
    ]


def validate_skill_draft(text: str) -> None:
    """Enforce the five-elements hard constraint."""
    if not str(text or "").strip():
        raise SkillDraftError("草稿为空")
    missing = missing_sections(text)
    if missing:
        raise SkillDraftError("技能草稿缺少必备要素：" + "、".join(missing))


def slugify(name: str) -> str:
    raw = str(name or "").strip().lower()
    raw = re.sub(r"[^a-z0-9]+", "-", raw)
    return raw.strip("-")[:64]


def derive_skill_name(text: str, fallback: str = "selfiter-skill") -> str:
    for line in str(text or "").splitlines():
        match = re.match(r"^\s*#\s+(.+?)\s*$", line)
        if match:
            slug = slugify(match.group(1))
            if slug:
                return slug
    return slugify(fallback) if fallback else ""


def render_skill_md(
    *,
    name: str,
    content: str,
    status: str = "draft",
    source_trajectory: str = "",
    created_at: str = "",
) -> str:
    """Wrap the LLM body with a minimal front-matter header."""
    body = str(content or "").strip()
    header = [
        "---",
        f"name: {name}",
        f"status: {status}",
        f"source_trajectory: {source_trajectory}",
        f"created_at: {created_at}",
        "---",
        "",
    ]
    return "\n".join(header) + body + "\n"


# ------------------------------------------------------------------ reflection


def _call_llm(llm: Callable[..., str], system: str, user: str) -> str:
    try:
        return str(llm(system, user, max_tokens=2000) or "")
    except TypeError:
        return str(llm(system, user) or "")


def reflect_on_trajectory(
    trajectory_path: Path | str,
    llm: Callable[..., str] | None,
    *,
    fallback_name: str = "",
) -> SkillDraft | None:
    """Ask ``llm`` for a five-elements skill draft; None on any soft failure.

    Soft failures (missing LLM, unreadable trajectory, malformed answer) are
    logged and return ``None`` so the caller never breaks a committed run.
    """
    if llm is None:
        LOG.info("procedural memory: 无 LLM，跳过提炼")
        return None
    try:
        messages = load_trajectory(trajectory_path)
    except SkillDraftError as exc:
        LOG.warning("procedural memory: 轨迹不可读，跳过提炼：%s", exc)
        return None
    if not messages:
        LOG.info("procedural memory: 轨迹为空，跳过提炼")
        return None

    trajectory_text = render_trajectory(messages)
    name = (
        slugify(fallback_name)
        or derive_skill_name(trajectory_text)
        or "selfiter-skill"
    )
    user = (
        f"技能名（建议）：{name}\n"
        f"轨迹：{Path(trajectory_path)}\n\n"
        "===== 轨迹开始 =====\n"
        f"{trajectory_text}\n"
        "===== 轨迹结束 =====\n\n"
        "请输出符合五要素约束的 SKILL.md 草稿。"
    )
    try:
        reply = _call_llm(llm, REFLECT_SYSTEM_PROMPT, user)
    except Exception as exc:  # noqa: BLE001 - reflection is best effort
        LOG.warning("procedural memory: 提炼失败（soft）：%s: %s", type(exc).__name__, exc)
        return None
    if not str(reply or "").strip():
        LOG.warning("procedural memory: LLM 返回空草稿（soft）")
        return None
    try:
        validate_skill_draft(reply)
    except SkillDraftError as exc:
        LOG.warning("procedural memory: 草稿不完整（soft）：%s", exc)
        return None

    # 草稿名优先取 LLM 输出的标题（# <skill-name>）
    produced = derive_skill_name(reply, fallback="")
    if produced:
        name = produced

    return SkillDraft(
        name=name,
        status="draft",
        path="",
        content=str(reply).strip(),
        sections=parse_sections(reply),
        created_at=iso(),
    )


# ----------------------------------------------------------------- persistence


def write_skill_draft(
    draft: SkillDraft,
    *,
    target_dir: Path | str | None = None,
    source_trajectory: str = "",
) -> Path:
    """Write ``SKILL.md`` (status=draft) under ``generated/<name>/``.

    Raises ``SkillDraftError`` when the content looks like it carries secrets;
    secret material is never written to disk.
    """
    validate_skill_draft(draft.content)
    hits = scan_secrets(draft.content)
    if hits:
        raise SkillDraftError("技能草稿含疑似密钥，拒绝入库：" + ",".join(hits))
    root = Path(target_dir) if target_dir else GENERATED_DIR
    name = slugify(draft.name) or "selfiter-skill"
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    rendered = render_skill_md(
        name=name,
        content=draft.content,
        status=draft.status or "draft",
        source_trajectory=source_trajectory or draft.source_trajectory,
        created_at=draft.created_at or iso(),
    )
    path = folder / SKILL_FILENAME
    path.write_text(rendered, encoding="utf-8")
    draft.name = name
    draft.path = str(path)
    draft.skill_md = rendered
    draft.source_trajectory = source_trajectory or draft.source_trajectory
    return path


def _audit(
    audit: Any,
    *,
    action: str,
    status: str,
    metadata: dict[str, Any],
    run_id: str = "",
) -> None:
    if audit is None:
        return
    try:
        audit.record(
            event_type="procedural_memory",
            component="procedural_memory",
            action=action,
            status=status,
            failure_class="secret_detected" if status != "ok" else "",
            metadata=metadata,
            run_id=run_id,
        )
    except Exception as exc:  # noqa: BLE001 - audit must never break the run
        LOG.warning("procedural memory: audit 写入失败：%s", exc)


def reflect_and_store(
    trajectory_path: Path | str,
    llm: Callable[..., str] | None,
    *,
    target_dir: Path | str | None = None,
    audit: Any = None,
    fallback_name: str = "",
    run_id: str = "",
) -> SkillDraft | None:
    """Reflect on a finished trajectory and persist a draft (never registers)."""
    draft = reflect_on_trajectory(
        trajectory_path, llm, fallback_name=fallback_name
    )
    if draft is None:
        return None
    try:
        write_skill_draft(
            draft,
            target_dir=target_dir,
            source_trajectory=str(trajectory_path),
        )
    except SkillDraftError as exc:
        log = LOG.warning if "密钥" in str(exc) else LOG.info
        log("procedural memory: 草稿未落盘：%s", exc)
        _audit(
            audit,
            action="skill_draft_rejected",
            status="blocked",
            metadata={
                "skill": draft.name or fallback_name,
                "reason": "secret_detected" if "密钥" in str(exc) else "invalid_draft",
                "patterns": scan_secrets(draft.content),
            },
            run_id=run_id,
        )
        return None
    _audit(
        audit,
        action="skill_draft_written",
        status="ok",
        metadata={"skill": draft.name, "path": SKILL_FILENAME, "status": draft.status},
        run_id=run_id,
    )
    return draft
