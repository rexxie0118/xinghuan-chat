"""Resident bots: persona assistants with persistent state and approval-gated scripts.

A bot is a long-lived conversational identity that can (optionally) execute a
script. Unlike an imported Agent (a one-shot task executor with inline files),
a bot references a script on the server's dedicated script directory (see
``bot_scripts.py``) and runs it only when ``script_status == 'approved'``.

  * ``persona``  — its system-prompt identity, injected into chat/agent mode;
  * ``state``    — a persistent "现场" scratchpad that survives across
                   conversations and is refreshed after each turn;
  * ``scope``    — personal / department / org (RBAC visibility + approval);
  * ``script_path`` — relative path in the scripts root (empty = chat only).

Approval rules (mirroring the existing connector + shared-memory patterns):

  * persona: personal bots are ``active`` immediately; department bots need a
    manager of that department or an admin; org bots need an admin.
  * scripts: the owner approves their own personal bot's script (self-service,
    like connectors); department/org bot scripts need a manager/admin.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from .agent_defs import SAFE_NAME, _frontmatter
from .contracts import ContractValidationError, validate_contract
from .db import connect
from .util import dump_json, iso, load_json, new_id

LOG = logging.getLogger("webchat.bots")

VALID_SCOPES = {"personal", "department", "org"}
VALID_STATUS = {"active", "pending", "rejected"}
VALID_SCRIPT_STATUS = {"none", "pending", "approved", "rejected"}


class BotError(ValueError):
    pass


def _row_to_bot(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["state"] = load_json(item.pop("state_json"), {})
    return item


def validate_payload(
    *,
    name: str,
    persona: str,
    description: str = "",
    greeting: str = "",
    scope: str = "personal",
    script_path: str = "",
    skill_md: str = "",
) -> dict[str, Any]:
    """Normalize and validate a bot create/update payload. Raises BotError."""
    name = (name or "").strip()
    if not name:
        raise BotError("bot 名称不能为空")
    if len(name) > 120 or not SAFE_NAME.match(name):
        raise BotError("bot 名称只能是中英文/数字/._-，且不超过 120 字符")
    if scope not in VALID_SCOPES:
        raise BotError(f"scope 必须是 {', '.join(sorted(VALID_SCOPES))}")
    persona = (persona or "").strip()
    if not persona:
        raise BotError("persona（人设）不能为空")
    if len(persona) > 8000:
        raise BotError("persona 过长（最多 8000 字符）")
    if len(description) > 2000:
        raise BotError("description 过长")
    if len(greeting) > 2000:
        raise BotError("greeting 过长")
    skill_md = (skill_md or "").strip()
    if len(skill_md) > 100_000:
        raise BotError("skill_md 过长（最多 100000 字符）")
    return {
        "name": name,
        "persona": persona,
        "description": (description or "").strip(),
        "greeting": (greeting or "").strip(),
        "scope": scope,
        "script_path": (script_path or "").strip(),
        "skill_md": skill_md,
    }


def skill_body(skill_md: str) -> str:
    """SKILL.md 去掉 frontmatter 后的正文（指令内容）。"""
    _, body = _frontmatter(skill_md or "")
    return body.strip()


def skill_meta(skill_md: str) -> dict[str, str]:
    """SKILL.md 的 frontmatter（entrypoint/runtime/timeout/name/description 等）。"""
    meta, _ = _frontmatter(skill_md or "")
    return meta


def parse_state_json(raw: str) -> dict[str, Any] | None:
    """Parse an LLM-produced 现场 state JSON, tolerating fences/whitespace."""
    text = (raw or "").strip()
    if not text:
        return None
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text).strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    if start < 0:
        return None
    end = text.rfind("}")
    if end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def refresh_bot_state(
    bot_store: "BotStore",
    service: Any,
    bot: dict[str, Any],
    *,
    question: str,
    answer: str,
) -> None:
    """Best-effort: refresh a bot's persistent 现场 state after a turn.

    Shared by the in-process SSE path and the queue worker so both entry
    points keep bot memory in sync. Skips mock providers; never raises.
    """
    bot_id = str(bot.get("id") or "")
    if not bot_id:
        return
    provider = getattr(service, "provider", None)
    chat = getattr(provider, "chat", None)
    if chat is None or getattr(provider, "is_mock", False):
        return
    try:
        current = bot.get("state") or {}
        system = (
            "你是「现场维护器」。基于最新一轮对话，更新这个 bot 的跨会话工作状态。"
            "只保留长期有用的事实、进行中的事项、待办、关键决定与上下文。"
            "删除已过时或已解决的内容。输出严格的 JSON 对象，不要输出任何其它文字。"
        )
        user = (
            f"当前状态（JSON）：{json.dumps(current, ensure_ascii=False)}\n\n"
            f"用户：{question}\n\nbot：{answer[:2000]}\n\n"
            "请输出更新后的状态 JSON（保持简洁，键尽量少）："
        )
        raw = chat.complete(system, user, max_tokens=600) or ""
        parsed = parse_state_json(raw)
        if parsed is not None:
            bot_store.set_state(bot_id, parsed)
    except ContractValidationError:
        raise  # J5: invalid LLM state must fail explicitly at the write path (P2)
    except Exception as exc:  # noqa: BLE001 - state refresh is optional
        LOG.warning("bot state refresh failed: %s", exc)


class BotStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)

    def _conn(self):
        return connect(self.db_path)

    # ------------------------------------------------------------------ CRUD

    def create(
        self,
        owner: dict[str, Any],
        *,
        name: str,
        persona: str,
        description: str = "",
        greeting: str = "",
        scope: str = "personal",
        scope_id: str = "",
        script_path: str = "",
        runtime: str = "python",
        timeout: float = 10,
        skill_md: str = "",
    ) -> dict[str, Any]:
        role = str(owner.get("role") or "member")
        department = str(owner.get("department") or "")
        if scope == "org" and role != "admin":
            raise BotError("只有管理员能创建全公司 bot")
        if scope == "department":
            scope_id = scope_id or department
        else:
            scope_id = ""

        payload = validate_payload(
            name=name, persona=persona, description=description,
            greeting=greeting, scope=scope, script_path=script_path, skill_md=skill_md,
        )
        now = iso()
        bot_id = new_id("bot")
        has_script = bool(payload["script_path"])
        status = "active" if scope == "personal" else "pending"
        script_status = "pending" if has_script else "none"
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO bots(id, name, description, persona, skill_md, greeting, scope,
                        scope_id, owner_id, state_json, script_path, runtime, timeout,
                        status, script_status, created_at, updated_at, enabled)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        bot_id,
                        payload["name"],
                        payload["description"],
                        payload["persona"],
                        payload["skill_md"],
                        payload["greeting"],
                        payload["scope"],
                        scope_id,
                        str(owner.get("id") or ""),
                        "{}",
                        payload["script_path"],
                        runtime,
                        timeout,
                        status,
                        script_status,
                        now,
                        now,
                        1,
                    ),
                )
            return self.get(bot_id) or {}
        finally:
            conn.close()

    def get(self, bot_id: str) -> dict[str, Any] | None:
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM bots WHERE id=?", (bot_id,)).fetchone()
            return _row_to_bot(row) if row else None
        finally:
            conn.close()

    def list_for(self, user: dict[str, Any]) -> list[dict[str, Any]]:
        """Bots visible to a user: their own + active department/org bots."""
        user_id = str(user.get("id") or "")
        department = str(user.get("department") or "")
        role = str(user.get("role") or "member")
        conn = self._conn()
        try:
            if role == "admin":
                rows = conn.execute(
                    "SELECT * FROM bots ORDER BY scope, name"
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM bots WHERE enabled=1 AND (
                        owner_id=?
                        OR (scope='department' AND scope_id=? AND status='active')
                        OR (scope='org' AND status='active')
                    ) ORDER BY scope, name
                    """,
                    (user_id, department),
                ).fetchall()
            return [_row_to_bot(row) for row in rows]
        finally:
            conn.close()

    def update(
        self,
        bot_id: str,
        actor: dict[str, Any],
        **changes: Any,
    ) -> dict[str, Any]:
        bot = self.get(bot_id)
        if bot is None:
            raise BotError("bot 不存在")
        self._ensure_manage(bot, actor)
        payload = validate_payload(
            name=changes.get("name", bot["name"]),
            persona=changes.get("persona", bot["persona"]),
            description=changes.get("description", bot["description"]),
            greeting=changes.get("greeting", bot["greeting"]),
            scope=bot["scope"],
            script_path=changes.get("script_path", bot["script_path"]),
            skill_md=changes.get("skill_md", bot["skill_md"]),
        )
        script_changed = payload["script_path"] != bot["script_path"]
        runtime = changes.get("runtime", bot["runtime"])
        timeout = changes.get("timeout", bot["timeout"])
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    """
                    UPDATE bots SET name=?, description=?, persona=?, skill_md=?, greeting=?,
                        script_path=?, runtime=?, timeout=?, script_status=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        payload["name"],
                        payload["description"],
                        payload["persona"],
                        payload["skill_md"],
                        payload["greeting"],
                        payload["script_path"],
                        runtime,
                        timeout,
                        (
                            "pending"
                            if script_changed and payload["script_path"]
                            else ("none" if not payload["script_path"] else bot["script_status"])
                        ),
                        iso(),
                        bot_id,
                    ),
                )
            return self.get(bot_id) or {}
        finally:
            conn.close()

    def delete(self, bot_id: str, actor: dict[str, Any]) -> bool:
        bot = self.get(bot_id)
        if bot is None:
            return False
        self._ensure_manage(bot, actor)
        conn = self._conn()
        try:
            with conn:
                cur = conn.execute("DELETE FROM bots WHERE id=?", (bot_id,))
            return cur.rowcount > 0
        finally:
            conn.close()

    # --------------------------------------------------------------- state

    def set_state(self, bot_id: str, state: dict[str, Any]) -> None:
        # J5: LLM-produced state is a persisted contract, validate before write.
        validate_contract("bot_state", state or {})
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    "UPDATE bots SET state_json=?, updated_at=? WHERE id=?",
                    (dump_json(state or {}), iso(), bot_id),
                )
        finally:
            conn.close()

    # ------------------------------------------------------------- approval

    def _can_approve(self, bot: dict[str, Any], actor: dict[str, Any]) -> bool:
        role = str(actor.get("role") or "member")
        if role == "admin":
            return True
        if bot["scope"] == "personal":
            return str(actor.get("id") or "") == str(bot["owner_id"] or "")
        if bot["scope"] == "department" and role == "manager":
            return bot["scope_id"] == str(actor.get("department") or "")
        return False

    def _ensure_manage(self, bot: dict[str, Any], actor: dict[str, Any]) -> None:
        role = str(actor.get("role") or "member")
        if role == "admin":
            return
        if bot["scope"] == "personal":
            if str(actor.get("id") or "") == str(bot["owner_id"] or ""):
                return
        elif bot["scope"] == "department" and role in {"admin", "manager"}:
            if bot["scope_id"] == str(actor.get("department") or ""):
                return
        raise BotError("你没有权限管理这个 bot")

    def approve(self, bot_id: str, approver: dict[str, Any]) -> dict[str, Any]:
        bot = self.get(bot_id)
        if bot is None:
            raise BotError("bot 不存在")
        if not self._can_approve(bot, approver):
            raise BotError("你没有权限批准这个 bot")
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    "UPDATE bots SET status='active', approved_by=?, approved_at=?,"
                    " updated_at=? WHERE id=?",
                    (str(approver.get("id") or ""), iso(), iso(), bot_id),
                )
            return self.get(bot_id) or {}
        finally:
            conn.close()

    def reject(self, bot_id: str, approver: dict[str, Any]) -> dict[str, Any]:
        bot = self.get(bot_id)
        if bot is None:
            raise BotError("bot 不存在")
        if not self._can_approve(bot, approver):
            raise BotError("你没有权限批准这个 bot")
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    "UPDATE bots SET status='rejected', updated_at=? WHERE id=?",
                    (iso(), bot_id),
                )
            return self.get(bot_id) or {}
        finally:
            conn.close()

    def approve_scripts(self, bot_id: str, approver: dict[str, Any]) -> dict[str, Any]:
        bot = self.get(bot_id)
        if bot is None:
            raise BotError("bot 不存在")
        if not self._can_approve(bot, approver):
            raise BotError("你没有权限批准这个 bot 的脚本")
        if not bot.get("script_path"):
            raise BotError("这个 bot 没有脚本")
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    "UPDATE bots SET script_status='approved', script_approved_by=?,"
                    " script_approved_at=?, updated_at=? WHERE id=?",
                    (str(approver.get("id") or ""), iso(), iso(), bot_id),
                )
            return self.get(bot_id) or {}
        finally:
            conn.close()

    def reject_scripts(self, bot_id: str, approver: dict[str, Any]) -> dict[str, Any]:
        bot = self.get(bot_id)
        if bot is None:
            raise BotError("bot 不存在")
        if not self._can_approve(bot, approver):
            raise BotError("你没有权限批准这个 bot 的脚本")
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    "UPDATE bots SET script_status='rejected', updated_at=? WHERE id=?",
                    (iso(), bot_id),
                )
            return self.get(bot_id) or {}
        finally:
            conn.close()
