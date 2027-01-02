"""多 bot 三跳链路评测 · 场景 04 scope 隔离的 API 边界补充（tests_slow）。

场景 04 的引擎级可见性矩阵（pending_approvals visible=发起人/admin，另按 Item 19
扩展至事件快照 scope 审批人；定义可见性、bot scope 快照隔离）在
webchat/tests/test_workflow_eval_set.py 内机械断言；本文件把同一规则锁到真实 HTTP
边界：另一部门/非审批人用户对实例详情/事件/恢复入口一律 404，待审批列表不可见；
发起人可见不可批，admin 可见可批，本部门 manager 审批人可见可批。

用最小审批 DSL（collect → gate，无 bot_step）：实例可见性规则与定义内容无关，
不需要拉起三跳 bot；放 tests_slow 的原因同 test_workflow_api.py（create_app 全量
启动，单个用例数十秒）。全用 mock provider 与 InMemoryJobQueue，不真调 LLM。
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from webchat import repository
from webchat.config import ROOT, Settings
from webchat.db import connect
from webchat.jobs import InMemoryJobQueue
from webchat.main import create_app
from webchat.security import hash_password


def _approval_dsl() -> dict:
    """最小审批流：collect（槽位）→ gate（manager(scope)），无工具节点。"""
    return {
        "name": "eval-scope-isolation-api",
        "version": 1,
        "nodes": [
            {"id": "collect", "type": "form_slot", "schema": {"amount": "decimal(2)"}},
            {"id": "gate", "type": "approval_gate", "approvers": "manager(scope)"},
        ],
        "edges": [{"from": "collect", "to": "gate"}],
    }


def _enabled_kb_config(tmp: Path) -> Path:
    raw = __import__("json").loads((ROOT / "kb.config.json").read_text(encoding="utf-8"))
    raw.setdefault("workflow", {})["enabled"] = True
    path = tmp / "kb.config.wired.json"
    path.write_text(__import__("json").dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class WorkflowEvalScopeIsolationApiTest(unittest.TestCase):
    """场景 04 API 边界：visible=发起人/admin，另一部门用户全入口 404。"""

    def _settings(self, tmp: Path) -> Settings:
        return Settings(
            root=ROOT,
            data_dir=tmp,
            db_path=tmp / "webchat.sqlite3",
            kb_path=tmp / "kb.sqlite3",
            kb_config_path=_enabled_kb_config(tmp),
            knowledge_dir=ROOT / "knowledge",
            static_dir=ROOT / "static",
            agent_url=None,
            agent_token=None,
            agent_timeout=10,
            session_days=7,
            secure_cookie=False,
            kb_provider="mock",
            seed_demo_users=True,
            workflow_engine_enabled=True,
            queue_url="redis://test",
        )

    def test_instance_invisible_to_other_department_user(self):
        """demo（产品部，发起人）可见不可批；alice（研发部，他部门）全入口 404
        且待审批列表为空；admin 可见可批（visible=发起人/admin 契约）。"""
        tmp = Path(tempfile.mkdtemp(prefix="workflow-eval-scope-api-"))
        try:
            with patch("webchat.main.RedisJobQueue", lambda *a, **kw: InMemoryJobQueue()):
                app = create_app(self._settings(tmp))
                engine = app.state.workflow_engine
                self.assertTrue(engine.enabled)
                with TestClient(app) as client:
                    client.post(
                        "/api/auth/login", json={"username": "demo", "password": "demo1234"}
                    )
                    created = client.post("/api/workflows", json={"dsl": _approval_dsl()})
                    self.assertEqual(created.status_code, 200, created.text)
                    definition_id = created.json()["definition"]["id"]
                    approved = client.post(f"/api/workflows/{definition_id}/approve")
                    self.assertEqual(approved.status_code, 200, approved.text)
                    started = client.post(
                        f"/api/workflows/{definition_id}/instances", json={}
                    )
                    self.assertEqual(started.status_code, 200, started.text)
                    instance_id = started.json()["instance"]["instance_id"]
                    client.post(
                        f"/api/workflows/instances/{instance_id}/resume",
                        json={
                            "type": "slot_fill", "node_id": "collect",
                            "values": {"amount": "365.40"},
                        },
                    )
                    engine.run(instance_id)
                    self.assertEqual(
                        engine.get_instance(instance_id)["status"], "suspended"
                    )
                    self.assertEqual(
                        engine.get_instance(instance_id)["suspend_reason"],
                        "approval_pending",
                    )
                    # 发起人：可见自己的卡点，member 不可批（can_approve=False）
                    own = client.get("/api/workflows/approvals").json()["approvals"]
                    self.assertEqual(len(own), 1)
                    self.assertEqual(own[0]["instance_id"], instance_id)
                    self.assertFalse(own[0]["can_approve"])
                    self.assertEqual(
                        client.get(f"/api/workflows/instances/{instance_id}").status_code, 200
                    )

                    # 另一部门用户（研发部）：实例详情/事件/恢复全入口 404，列表不可见
                    client.post(
                        "/api/auth/login", json={"username": "alice", "password": "alice1234"}
                    )
                    self.assertEqual(
                        client.get(f"/api/workflows/instances/{instance_id}").status_code, 404
                    )
                    self.assertEqual(
                        client.get(f"/api/workflows/instances/{instance_id}/events").status_code,
                        404,
                    )
                    self.assertEqual(
                        client.post(
                            f"/api/workflows/instances/{instance_id}/resume",
                            json={"type": "approval", "node_id": "gate", "decision": "approved"},
                        ).status_code,
                        404,
                    )
                    self.assertEqual(
                        client.get("/api/workflows/approvals").json()["approvals"], [],
                        "另一部门用户不可见本实例审批项（visible=发起人/admin）",
                    )
                    # personal 定义对他人不可见（连定义都拿不到，无法自行发起同实例）
                    self.assertNotIn(
                        definition_id,
                        [w["id"] for w in client.get("/api/workflows").json()["workflows"]],
                    )

                    # admin：可见可批（同一契约的另一侧）
                    client.post(
                        "/api/auth/login", json={"username": "admin", "password": "admin1234"}
                    )
                    admin_view = client.get("/api/workflows/approvals").json()["approvals"]
                    self.assertEqual(len(admin_view), 1)
                    self.assertTrue(admin_view[0]["can_approve"])
                    self.assertEqual(
                        client.get(f"/api/workflows/instances/{instance_id}").status_code, 200
                    )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_non_initiator_manager_approver_visibility(self):
        """审批人可见面修复：非发起人同部门 manager 能见待办+详情+事件并按既有
        can_approve 批准；他部门 manager/成员仍 404；非 approval 恢复写面与
        can_approve 规则零变化。"""
        tmp = Path(tempfile.mkdtemp(prefix="workflow-approver-visible-api-"))
        try:
            with patch("webchat.main.RedisJobQueue", lambda *a, **kw: InMemoryJobQueue()):
                app = create_app(self._settings(tmp))
                engine = app.state.workflow_engine
                db = connect(tmp / "webchat.sqlite3")
                try:
                    repository.create_user(
                        db, username="mgrprod", display_name="产品部经理",
                        password_hash=hash_password("mgrprod1234"),
                        department="产品部", role="manager",
                    )
                    repository.create_user(
                        db, username="mgrdev", display_name="研发部经理",
                        password_hash=hash_password("mgrdev1234"),
                        department="研发部", role="manager",
                    )
                finally:
                    db.close()
                with TestClient(app) as client:
                    client.post(
                        "/api/auth/login", json={"username": "demo", "password": "demo1234"}
                    )
                    created = client.post("/api/workflows", json={"dsl": _approval_dsl()})
                    self.assertEqual(created.status_code, 200, created.text)
                    definition_id = created.json()["definition"]["id"]
                    self.assertEqual(
                        client.post(f"/api/workflows/{definition_id}/approve").status_code, 200
                    )
                    started = client.post(
                        f"/api/workflows/{definition_id}/instances", json={}
                    )
                    self.assertEqual(started.status_code, 200, started.text)
                    instance_id = started.json()["instance"]["instance_id"]
                    self.assertEqual(
                        client.post(
                            f"/api/workflows/instances/{instance_id}/resume",
                            json={
                                "type": "slot_fill", "node_id": "collect",
                                "values": {"amount": "365.40"},
                            },
                        ).status_code,
                        200,
                    )
                    engine.run(instance_id)
                    self.assertEqual(
                        engine.get_instance(instance_id)["suspend_reason"], "approval_pending"
                    )
                    # 发起人可见不可批；can_approve 面零变化
                    own = client.get("/api/workflows/approvals").json()["approvals"]
                    self.assertEqual(len(own), 1)
                    self.assertFalse(own[0]["can_approve"])
                    denied = client.post(
                        f"/api/workflows/instances/{instance_id}/resume",
                        json={"type": "approval", "node_id": "gate", "decision": "approved"},
                    )
                    self.assertEqual(denied.status_code, 400)

                    # 他部门 manager：待办为空，详情/事件/恢复全入口 404
                    client.post(
                        "/api/auth/login", json={"username": "mgrdev", "password": "mgrdev1234"}
                    )
                    self.assertEqual(
                        client.get("/api/workflows/approvals").json()["approvals"], []
                    )
                    self.assertEqual(
                        client.get(f"/api/workflows/instances/{instance_id}").status_code, 404
                    )
                    self.assertEqual(
                        client.get(f"/api/workflows/instances/{instance_id}/events").status_code,
                        404,
                    )
                    self.assertEqual(
                        client.post(
                            f"/api/workflows/instances/{instance_id}/resume",
                            json={"type": "approval", "node_id": "gate", "decision": "approved"},
                        ).status_code,
                        404,
                    )

                    # 非发起人同部门 manager（审批人）：可见待办+详情+事件，可批
                    client.post(
                        "/api/auth/login", json={"username": "mgrprod", "password": "mgrprod1234"}
                    )
                    mgr_view = client.get("/api/workflows/approvals").json()["approvals"]
                    self.assertEqual(len(mgr_view), 1)
                    self.assertEqual(mgr_view[0]["instance_id"], instance_id)
                    self.assertEqual(mgr_view[0]["node_id"], "gate")
                    self.assertTrue(mgr_view[0]["can_approve"])
                    self.assertEqual(
                        client.get(f"/api/workflows/instances/{instance_id}").status_code, 200
                    )
                    self.assertEqual(
                        client.get(f"/api/workflows/instances/{instance_id}/events").status_code,
                        200,
                    )
                    # 写面未放开：非 approval 恢复类型仍 404
                    self.assertEqual(
                        client.post(
                            f"/api/workflows/instances/{instance_id}/resume",
                            json={"type": "cancel"},
                        ).status_code,
                        404,
                    )
                    decided = client.post(
                        f"/api/workflows/instances/{instance_id}/resume",
                        json={"type": "approval", "node_id": "gate", "decision": "approved"},
                    )
                    self.assertEqual(decided.status_code, 200, decided.text)
                    events = engine.list_events(instance_id)
                    self.assertIn("approval_decided", [e["event_type"] for e in events])
                    # 卡点决断后非发起人审批人可见面收回（待办空、详情/事件 404）
                    self.assertEqual(
                        client.get("/api/workflows/approvals").json()["approvals"], []
                    )
                    self.assertEqual(
                        client.get(f"/api/workflows/instances/{instance_id}").status_code, 404
                    )
                    self.assertEqual(
                        client.get(f"/api/workflows/instances/{instance_id}/events").status_code,
                        404,
                    )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
