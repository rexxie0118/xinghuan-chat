"""Deterministic memory-quality evaluations.

Run:
    python -m webchat.memory_evals
    python -m webchat.memory_evals --json

These are behavioral regressions, not a benchmark leaderboard. They cover
constraint recall, supersession, scope boundaries, approval, provenance,
quality gating and rollback using a temporary SQLite database.

TODO (eval gaps, see docs/backlog/task-evals-gaps.md):
  - profile summary quality is not graded (citations are validated, but
    over-inference / missing evidence / sensitive attributes are not scored).
"""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from . import repository as repo
from .db import connect, init_db
from .history_search import search_messages
from .memory_curator import MemoryCurator
from .observability import AuditLog
from .user_memory import UserMemoryService
from .user_profile import UserProfiler


@dataclass
class MemoryEvalResult:
    name: str
    ok: bool
    detail: str = ""
    duration_ms: int = 0

    def public(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
            "duration_ms": self.duration_ms,
        }


def _setup(tmp: Path) -> tuple[UserMemoryService, dict[str, dict[str, Any]]]:
    db = tmp / "memory-eval.sqlite3"
    init_db(db)
    conn = connect(db)
    try:
        users = {
            "product": repo.user_public(repo.create_user(
                conn, username="product", display_name="产品", password_hash="x",
                department="产品部",
            )),
            "engineering": repo.user_public(repo.create_user(
                conn, username="engineering", display_name="研发", password_hash="x",
                department="研发部",
            )),
            "manager": repo.user_public(repo.create_user(
                conn, username="manager", display_name="经理", password_hash="x",
                department="产品部", role="manager",
            )),
            "admin": repo.user_public(repo.create_user(
                conn, username="admin", display_name="管理员", password_hash="x",
                department="产品部", role="admin",
            )),
        }
    finally:
        conn.close()
    return UserMemoryService(db), users


def _early_constraint(service: UserMemoryService, users: dict[str, dict[str, Any]]) -> str:
    user = users["product"]
    service.remember(user["id"], kind="preference", content="回答尽量简洁")
    recalled = service.recall(user["id"], "帮我写一份周报", user=user)
    assert any("简洁" in item["content"] for item in recalled), recalled
    return "cross-topic preference recalled without lexical overlap"


def _stale_fact(service: UserMemoryService, users: dict[str, dict[str, Any]]) -> str:
    user = users["product"]
    service.remember(
        user["id"], kind="fact", content="我的名字是张三",
        subject="用户", predicate="名字", object_text="张三",
    )
    service.remember(
        user["id"], kind="fact", content="我的名字是李四",
        subject="用户", predicate="名字", object_text="李四",
    )
    current = service.list(user["id"], user=user)
    assert len(current) == 1 and "李四" in current[0]["content"], current
    recalled = service.recall(user["id"], "我叫什么？", user=user)
    assert not any("张三" in item["content"] for item in recalled), recalled
    return "new slot value supersedes old value; stale fact not recalled"


def _scope_boundary(service: UserMemoryService, users: dict[str, dict[str, Any]]) -> str:
    product = users["product"]
    engineering = users["engineering"]
    admin = users["admin"]
    dept = service.remember(
        product["id"], kind="fact", content="产品部共享流程",
        scope="department", scope_id="产品部",
    )
    org = service.remember(
        product["id"], kind="fact", content="全公司安全规范",
        scope="org", scope_id="org",
    )
    service.approve(dept["id"], approver=admin["id"], user=admin)
    service.approve(org["id"], approver=admin["id"], user=admin)
    own = service.recall(product["id"], "共享", user=product)
    other = service.recall(engineering["id"], "规范", user=engineering)
    assert any(item["id"] == dept["id"] for item in own)
    assert not any(item["id"] == dept["id"] for item in other)
    assert any(item["id"] == org["id"] for item in other)
    return "department memory hidden from other department; org memory shared"


def _approval_gate(service: UserMemoryService, users: dict[str, dict[str, Any]]) -> str:
    product = users["product"]
    manager = users["manager"]
    pending = service.remember(
        product["id"], kind="fact", content="待审批的部门经验",
        scope="department", scope_id="产品部",
    )
    assert pending["snapshot"]["status"] == "pending"
    before = service.recall(product["id"], "部门经验", user=product)
    assert not any(item["id"] == pending["id"] for item in before)
    approved = service.approve(pending["id"], approver=manager["id"], user=manager)
    assert approved and approved["status"] == "active"
    after = service.recall(product["id"], "部门经验", user=product)
    assert any(item["id"] == pending["id"] for item in after)
    return "shared memory pending until manager approval"


def _provenance_and_quality(service: UserMemoryService, users: dict[str, dict[str, Any]]) -> str:
    user = users["product"]
    skipped = service.remember(
        user["id"], kind="fact", content="临时", confidence=0.2, auto=True
    )
    assert skipped["status"] == "skipped"
    created = service.remember(
        user["id"], kind="fact", content="来源可追溯",
        source_uri="conversation:c1",
        evidence_snippet="用户原话",
    )
    row = service.snapshot(created["id"])
    assert row and row["source_uri"] == "conversation:c1"
    assert row["evidence_snippet"] == "用户原话"
    assert row["created_by"] == user["id"]
    return "low-confidence skipped; source/evidence/creator stored"


def _rollback(service: UserMemoryService, users: dict[str, dict[str, Any]]) -> str:
    user = users["product"]
    created = service.remember(user["id"], kind="fact", content="可回滚记忆")
    snapshot = created["snapshot"]
    assert service.forget(user["id"], created["id"], user=user)
    result = service.undo_event({"op": "delete", "snapshot": snapshot})
    assert result and result["action"] == "restore"
    assert any(item["id"] == created["id"] for item in service.list(user["id"], user=user))
    return "delete snapshot restores memory"


def _store_remote_detail(
    service: UserMemoryService, user: dict[str, Any], content: str
) -> None:
    """Store raw L2 only; the point is that no extracted summary retains it."""
    conn = connect(service.db_path)
    try:
        conversation = repo.create_conversation(conn, user_id=user["id"], mode="agent")
        repo.add_message(
            conn,
            conversation_id=conversation["id"],
            user_id=user["id"],
            role="user",
            content=content,
        )
    finally:
        conn.close()


def _remote_command(service: UserMemoryService, users: dict[str, dict[str, Any]]) -> str:
    user = users["product"]
    _store_remote_detail(
        service, user,
        "关键命令：xh-cli deploy --env prod --release 2026Q4 --verify",
    )
    conn = connect(service.db_path)
    try:
        hits = search_messages(conn, user_id=user["id"], query="--release 2026Q4")
    finally:
        conn.close()
    assert hits and "--release 2026Q4" in hits[0]["snippet"], hits
    return "remote release command recalled from raw message, not an L0 summary"


def _remote_error_code(service: UserMemoryService, users: dict[str, dict[str, Any]]) -> str:
    user = users["product"]
    _store_remote_detail(
        service, user,
        "上次失败错误码 XH-4177：cache lock timeout while rebuilding index",
    )
    conn = connect(service.db_path)
    try:
        hits = search_messages(conn, user_id=user["id"], query="XH-4177")
    finally:
        conn.close()
    assert hits and "XH-4177" in hits[0]["snippet"], hits
    return "low-frequency remote error code recovered by exact retrieval"


def _remote_artifact_path(
    service: UserMemoryService, users: dict[str, dict[str, Any]]
) -> str:
    user = users["product"]
    _store_remote_detail(
        service, user,
        "工件路径 artifacts/xh-audit-2026-12-18.tar.zst（校验完成）",
    )
    conn = connect(service.db_path)
    try:
        hits = search_messages(
            conn, user_id=user["id"], query="xh-audit-2026-12-18.tar.zst"
        )
    finally:
        conn.close()
    assert hits and "xh-audit-2026-12-18.tar.zst" in hits[0]["snippet"], hits
    return "artifact path recovered although it was not summarized as L0 fact"


def _causal_stale_write(service: UserMemoryService, users: dict[str, dict[str, Any]]) -> str:
    user = users["product"]
    service.remember(
        user["id"], kind="fact", content="发布版本=2.0",
        subject="用户", predicate="发布版本", object_text="2.0",
        source_message_id="msg-new", source_ts="2026-02-01T00:00:00+00:00",
    )
    late = service.remember(
        user["id"], kind="fact", content="发布版本=1.0",
        subject="用户", predicate="发布版本", object_text="1.0",
        source_message_id="msg-old", source_ts="2026-01-01T00:00:00+00:00",
    )
    assert late["status"] == "stale_write", late
    recalled = service.recall(user["id"], "发布版本", user=user)
    assert any("2.0" in item["content"] for item in recalled), recalled
    assert not any("1.0" in item["content"] for item in recalled), recalled
    return "older source timestamp never overwrites a newer slot value"


def _disputed_conflict(service: UserMemoryService, users: dict[str, dict[str, Any]]) -> str:
    user = users["product"]
    service.remember(
        user["id"], kind="fact", content="负责人=张三",
        subject="用户", predicate="负责人", object_text="张三",
        source_message_id="msg-a", source_ts="2026-01-01T00:00:00+00:00",
    )
    second = service.remember(
        user["id"], kind="fact", content="负责人=李四",
        subject="用户", predicate="负责人", object_text="李四",
        source_message_id="msg-b", source_ts="2026-01-01T00:00:00+00:00",
    )
    assert second["status"] == "disputed", second
    recalled = service.recall(user["id"], "负责人", user=user)
    assert any("争议" in item["content"] for item in recalled), recalled
    return "equal-timestamp conflicts are flagged as disputed, not silently merged"


def _tombstone_blocks_rewrite(service: UserMemoryService, users: dict[str, dict[str, Any]]) -> str:
    user = users["product"]
    created = service.remember(
        user["id"], kind="fact", content="删除后应保持删除",
        subject="用户", predicate="删除键", object_text="删除后应保持删除",
    )
    assert service.forget(user["id"], created["id"], user=user)
    retry = service.remember(
        user["id"], kind="fact", content="删除后应保持删除",
        subject="用户", predicate="删除键", object_text="删除后应保持删除",
    )
    assert retry["status"] == "deleted_write_blocked", retry
    return "user deletion is authoritative and blocks an identical rewrite"


class _ScriptedLLM:
    """Deterministic chat provider for the curator/profile evals."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls = 0

    def complete(self, system: str, prompt: str, *, max_tokens: int = 512, **_kwargs) -> str:
        self.calls += 1
        return self.reply


class _CitedProfileChat:
    """Cites the first three active memory ids the prompt carries."""

    model = "eval-profile"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, _system: str, user: str, **_kwargs) -> str:
        self.calls += 1
        ids: list[str] = []
        payload = json.loads(user)
        for line in str(payload.get("active_memories") or "").splitlines():
            if line.strip():
                ids.append(json.loads(line)["id"])
        selected = ids[:3] or ["missing"]
        selected += [selected[0]] * (3 - len(selected))
        return json.dumps(
            {
                "sentences": [
                    {"text": f"用户偏好来自证据 {item}。", "memory_ids": [item]}
                    for item in selected
                ]
            },
            ensure_ascii=False,
        )


def _curator_end_to_end(
    service: UserMemoryService, users: dict[str, dict[str, Any]]
) -> str:
    """Conversation turns -> Judge -> Route -> persisted L0 + guarded rerun."""
    user = users["product"]
    conn = connect(service.db_path)
    try:
        conversation = repo.create_conversation(conn, user_id=user["id"])
        message = repo.add_message(
            conn,
            conversation_id=conversation["id"],
            user_id=user["id"],
            role="user",
            content="以后回答尽量简洁",
        )
    finally:
        conn.close()
    llm = _ScriptedLLM(
        json.dumps(
            {
                "items": [
                    {
                        "segment": "longterm",
                        "kind": "preference",
                        "content": "回答尽量简洁",
                        "predicate": "output_style",
                        "object": "简洁",
                        "importance": 0.9,
                        "confidence": 0.9,
                        "message_id": message["id"],
                    }
                ]
            },
            ensure_ascii=False,
        )
    )
    curator = MemoryCurator(
        SimpleNamespace(db_path=service.db_path, memory_curator_budget_tokens=4096),
        service,
        llm,
        audit=AuditLog(service.db_path),
    )
    report = curator.curate_conversation(
        conversation["id"], [message], user_id=user["id"]
    )
    assert len(report.persisted) == 1, report.public()
    rows = service.list(user["id"], user=user)
    assert len(rows) == 1 and rows[0]["source_category"] == "observed", rows
    # Curated longterm content is recalled on an unrelated question.
    recalled = service.recall(user["id"], "帮我写一份周报", user=user)
    assert any("简洁" in item["content"] for item in recalled), recalled
    # The ledger makes a rerun of the same conversation a no-op.
    second = curator.curate_conversation(
        conversation["id"], [message], user_id=user["id"]
    )
    assert second.status == "unchanged", second.status
    assert llm.calls == 1, llm.calls
    return "turn judged longterm -> observed preference -> recalled cross-topic; ledger blocks rerun"


def _profile_end_to_end(
    service: UserMemoryService, users: dict[str, dict[str, Any]]
) -> str:
    """Active memories -> explainable profile with citations and opt-in boundary."""
    user = users["product"]
    for text in ("我偏好简洁回答", "我偏好中文回答", "请记住：项目代号北极星"):
        service.extract_and_remember(user["id"], text)
    chat = _CitedProfileChat()
    profiler = UserProfiler(service.db_path, memory_service=service, chat=chat)
    refreshed = profiler.refresh(user["id"])
    assert refreshed is not None, "profile refresh failed"
    assert 3 <= len(refreshed["sentences"]) <= 5, refreshed
    payload = profiler.payload(user["id"])
    active_ids = {item["id"] for item in service.list(user["id"], user=user)}
    assert set(payload["sources"]) <= active_ids, (payload["sources"], active_ids)
    assert all(item["id"] in active_ids for item in payload["memory_entries"])
    assert all(
        set(sentence["memory_ids"]) <= active_ids
        for sentence in payload["summary_sentences"]
    ), payload["summary_sentences"]
    # Behavior inference stays off until explicitly opted in.
    assert payload["behavior_opt_in"] is False
    assert "top_topics" not in payload["aggregate"]
    opted_in = profiler.set_behavior_opt_in(user["id"], True)
    assert opted_in is True
    assert "top_topics" in profiler.payload(user["id"])["aggregate"]
    return "memories -> cited profile; every claim cites an active memory; behavior inference stays opt-in"


CASES: list[tuple[str, Callable[[UserMemoryService, dict[str, dict[str, Any]]], str]]] = [
    ("early_constraint", _early_constraint),
    ("stale_fact", _stale_fact),
    ("scope_boundary", _scope_boundary),
    ("approval_gate", _approval_gate),
    ("provenance_and_quality", _provenance_and_quality),
    ("rollback", _rollback),
    ("remote_command", _remote_command),
    ("remote_error_code", _remote_error_code),
    ("remote_artifact_path", _remote_artifact_path),
    ("causal_stale_write", _causal_stale_write),
    ("disputed_conflict", _disputed_conflict),
    ("tombstone_blocks_rewrite", _tombstone_blocks_rewrite),
    ("curator_end_to_end", _curator_end_to_end),
    ("profile_end_to_end", _profile_end_to_end),
]


def run_memory_evals() -> list[MemoryEvalResult]:
    out = []
    for name, case in CASES:
        tmp = Path(tempfile.mkdtemp(prefix="memory-eval-"))
        started = time.perf_counter()
        try:
            service, users = _setup(tmp)
            detail = case(service, users)
            out.append(
                MemoryEvalResult(name, True, detail, int((time.perf_counter() - started) * 1000))
            )
        except Exception as exc:  # noqa: BLE001
            out.append(
                MemoryEvalResult(
                    name,
                    False,
                    f"{type(exc).__name__}: {exc}",
                    int((time.perf_counter() - started) * 1000),
                )
            )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xinghuan Chat memory evals")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    results = run_memory_evals()
    if args.json:
        print(json.dumps([result.public() for result in results], ensure_ascii=False, indent=2))
    else:
        for result in results:
            print(f"{'PASS' if result.ok else 'FAIL'}  {result.name}  ({result.duration_ms} ms)")
            if result.detail:
                print(f"      {result.detail}")
    return 0 if all(result.ok for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
