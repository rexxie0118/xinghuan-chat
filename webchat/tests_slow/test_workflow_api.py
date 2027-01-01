"""工作流引擎阶段一接线 · API 端到端（dark launch 门禁 + 队列/内联两形态）。

放 tests_slow/ 的原因同 test_api.py：create_app 全量启动（skill router 预热等）
单个用例数十秒。全用 mock provider 与 InMemoryJobQueue，不真调 LLM / Redis。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from webchat.config import ROOT, Settings
from webchat.db import connect
from webchat.jobs import InMemoryJobQueue
from webchat.main import create_app

from webchat.tests.test_workflow import demo_dsl


def _dsl() -> dict:
    """demo 流程：collect（槽位）→ gate（审批）→ parse（工具）→ total → check → submit。"""
    return demo_dsl()


def _enabled_kb_config(tmp: Path) -> Path:
    """拷贝仓库 kb.config 并打开 workflow.enabled（测试专用配置文件）。"""
    raw = json.loads((ROOT / "kb.config.json").read_text(encoding="utf-8"))
    raw.setdefault("workflow", {})["enabled"] = True
    path = tmp / "kb.config.wired.json"
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class WorkflowApiTest(unittest.TestCase):
    """API 端点接线：默认关（403）、打开后端到端（队列 / 内联两形态）。"""

    def _settings(self, tmp: Path, *, enabled: bool, queue_url: str = "") -> Settings:
        return Settings(
            root=ROOT,
            data_dir=tmp,
            db_path=tmp / "webchat.sqlite3",
            kb_path=tmp / "kb.sqlite3",
            kb_config_path=_enabled_kb_config(tmp) if enabled else ROOT / "kb.config.json",
            knowledge_dir=ROOT / "knowledge",
            static_dir=ROOT / "static",
            agent_url=None,
            agent_token=None,
            agent_timeout=10,
            session_days=7,
            secure_cookie=False,
            kb_provider="mock",
            seed_demo_users=True,
            workflow_engine_enabled=enabled,
            queue_url=queue_url,
        )

    def test_disabled_by_default_dark_launch(self):
        """总开关默认关：全部 workflow API 入口 403，主流程零变化。"""
        tmp = Path(tempfile.mkdtemp(prefix="workflow-api-off-"))
        try:
            app = create_app(self._settings(tmp, enabled=False))
            with TestClient(app) as client:
                client.post("/api/auth/login", json={"username": "demo", "password": "demo1234"})
                for method, url, body in [
                    ("get", "/api/workflows", None),
                    ("post", "/api/workflows", {"dsl": {}}),
                    ("get", "/api/workflows/wfd-x", None),
                    ("post", "/api/workflows/wfd-x/approve", None),
                    ("post", "/api/workflows/wfd-x/instances", {}),
                    ("get", "/api/workflows/instances/wfi-x", None),
                    ("post", "/api/workflows/instances/wfi-x/resume", {}),
                ]:
                    kwargs = {"json": body} if body is not None else {}
                    resp = getattr(client, method)(url, **kwargs)
                    self.assertEqual(resp.status_code, 403, f"{method} {url} 应 403（dark launch）")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_enabled_end_to_end_via_queue(self):
        """配置打开：创建/批准 → 入队 → 消费 → 审批恢复 → 完成（端到端）。"""
        tmp = Path(tempfile.mkdtemp(prefix="workflow-api-queue-"))
        try:
            with patch("webchat.main.RedisJobQueue", lambda *a, **kw: InMemoryJobQueue()):
                app = create_app(self._settings(tmp, enabled=True, queue_url="redis://test"))
                engine = app.state.workflow_engine
                self.assertTrue(engine.enabled, "配置打开后引擎门禁开启")
                # 注册 demo DSL 引用的两个本地插件工具（真实 ToolRegistry 路径）。
                engine.tools.register_local(
                    name="test.echo", description="回显参数", input_schema=None,
                    handler=lambda args: {"content": f"ok:echo {json.dumps(args, ensure_ascii=False)}"},
                )
                engine.tools.register_local(
                    name="test.submit", description="模拟提交", input_schema=None,
                    handler=lambda args: {"content": "ok:submit"},
                )
                with TestClient(app) as client:
                    client.post(
                        "/api/auth/login", json={"username": "demo", "password": "demo1234"}
                    )
                    conv = client.post(
                        "/api/conversations", json={"mode": "agent"}
                    ).json()["conversation"]
                    created = client.post("/api/workflows", json={"dsl": _dsl()})
                    self.assertEqual(created.status_code, 200, created.text)
                    definition_id = created.json()["definition"]["id"]
                    approved = client.post(f"/api/workflows/{definition_id}/approve")
                    self.assertEqual(approved.status_code, 200, approved.text)
                    started = client.post(
                        f"/api/workflows/{definition_id}/instances",
                        json={"conversation_id": conv["id"]},
                    )
                    self.assertEqual(started.status_code, 200, started.text)
                    body = started.json()
                    self.assertIsNotNone(body["job"], "有队列时创建即入队")
                    self.assertEqual(body["job"]["kind"], "workflow_run")
                    meta = client.get("/api/meta").json()
                    self.assertTrue(meta["workflow"]["enabled"], "meta 暴露 workflow 开关镜像")
                    instance_id = body["instance"]["instance_id"]
                    self.assertEqual(body["instance"]["status"], "running")
                    # 模拟 worker 消费（与 Worker._process_workflow_run 同一入口语义）。
                    summary = engine.run(instance_id)
                    self.assertEqual(summary["status"], "suspended")
                    self.assertEqual(summary["suspend_reason"], "form_slot_pending")
                    resumed = client.post(
                        f"/api/workflows/instances/{instance_id}/resume",
                        json={
                            "type": "slot_fill",
                            "node_id": "collect",
                            "values": {"invoice_no": "INV-1", "amount": "300.00"},
                        },
                    )
                    self.assertEqual(resumed.status_code, 200, resumed.text)
                    self.assertIsNotNone(resumed.json()["job"], "恢复事件落库后再次入队")
                    engine.run(instance_id)
                    detail = client.get(
                        f"/api/workflows/instances/{instance_id}"
                    ).json()["instance"]
                    self.assertEqual(detail["status"], "suspended")
                    self.assertEqual(detail["suspend_reason"], "approval_pending")
                    # 审批人用 admin（demo 是 member，manager(scope) 不放行成员）。
                    client.post(
                        "/api/auth/login", json={"username": "admin", "password": "admin1234"}
                    )
                    decided = client.post(
                        f"/api/workflows/instances/{instance_id}/resume",
                        json={"type": "approval", "node_id": "gate", "decision": "approved"},
                    )
                    self.assertEqual(decided.status_code, 200, decided.text)
                    engine.run(instance_id)
                    final = client.get(
                        f"/api/workflows/instances/{instance_id}"
                    ).json()["instance"]
                    self.assertEqual(final["status"], "completed")
                    events = client.get(
                        f"/api/workflows/instances/{instance_id}/events"
                    ).json()["events"]
                    kinds = [event["event_type"] for event in events]
                    self.assertIn("instance_completed", kinds)
                    # 进度回帖落到目标会话（selfiter 回帖模式）。
                    conn = connect(tmp / "webchat.sqlite3")
                    try:
                        rows = conn.execute(
                            "SELECT meta_json FROM messages WHERE conversation_id=?",
                            (conv["id"],),
                        ).fetchall()
                    finally:
                        conn.close()
                    metas = [json.loads(row["meta_json"]) for row in rows]
                    self.assertTrue(
                        any(m.get("answer_mode") == "workflow_progress" for m in metas),
                        "进度回帖写入目标会话",
                    )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_approvals_endpoint_end_to_end(self):
        """审批 UI 数据源：挂起卡点进 /api/workflows/approvals，批准/驳回走
        resume 写回 journal（append-only 事件）并触发入队恢复。"""
        tmp = Path(tempfile.mkdtemp(prefix="workflow-api-approvals-"))
        try:
            app = create_app(self._settings(tmp, enabled=True, queue_url=""))
            engine = app.state.workflow_engine
            engine.tools.register_local(
                name="test.echo", description="回显参数", input_schema=None,
                handler=lambda args: {"content": "ok:echo"},
            )
            engine.tools.register_local(
                name="test.submit", description="模拟提交", input_schema=None,
                handler=lambda args: {"content": "ok:submit"},
            )
            with TestClient(app) as client:
                client.post(
                    "/api/auth/login", json={"username": "demo", "password": "demo1234"}
                )
                conv = client.post("/api/conversations", json={"mode": "agent"}).json()["conversation"]
                created = client.post("/api/workflows", json={"dsl": _dsl()})
                definition_id = created.json()["definition"]["id"]
                client.post(f"/api/workflows/{definition_id}/approve")
                started = client.post(
                    f"/api/workflows/{definition_id}/instances",
                    json={"conversation_id": conv["id"]},
                )
                instance_id = started.json()["instance"]["instance_id"]
                client.post(
                    f"/api/workflows/instances/{instance_id}/resume",
                    json={
                        "type": "slot_fill", "node_id": "collect",
                        "values": {"invoice_no": "INV-7", "amount": "800.00"},
                    },
                )
                engine.run(instance_id)
                # 发起人（demo，member）能看到自己的卡点，但不可批 manager(scope)
                own = client.get("/api/workflows/approvals").json()["approvals"]
                self.assertEqual(len(own), 1)
                self.assertEqual(own[0]["instance_id"], instance_id)
                self.assertEqual(own[0]["node_id"], "gate")
                self.assertFalse(own[0]["can_approve"])
                # 无权限者 resume 被拒（服务端二次校验，事件不落库）
                denied = client.post(
                    f"/api/workflows/instances/{instance_id}/resume",
                    json={"type": "approval", "node_id": "gate", "decision": "approved"},
                )
                self.assertEqual(denied.status_code, 400)
                # admin 批准 → 事件写 journal + 恢复运行
                client.post(
                    "/api/auth/login", json={"username": "admin", "password": "admin1234"}
                )
                admin_view = client.get("/api/workflows/approvals").json()["approvals"]
                self.assertEqual(len(admin_view), 1)
                self.assertTrue(admin_view[0]["can_approve"])
                decided = client.post(
                    f"/api/workflows/instances/{instance_id}/resume",
                    json={"type": "approval", "node_id": "gate", "decision": "approved"},
                )
                self.assertEqual(decided.status_code, 200, decided.text)
                engine.run(instance_id)
                final = client.get(
                    f"/api/workflows/instances/{instance_id}"
                ).json()["instance"]
                self.assertEqual(final["status"], "completed")
                events = client.get(
                    f"/api/workflows/instances/{instance_id}/events"
                ).json()["events"]
                kinds = [event["event_type"] for event in events]
                self.assertIn("approval_decided", kinds, "批准写回实例 journal（事件真相层）")
                self.assertIn("instance_resumed", kinds, "审批态变更触发恢复")
                self.assertEqual(
                    client.get("/api/workflows/approvals").json()["approvals"], [],
                    "完成后卡点从列表消失",
                )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_enabled_inline_without_queue(self):
        """无队列部署（dark launch 单机）：内联执行，端到端仍可走通。"""
        tmp = Path(tempfile.mkdtemp(prefix="workflow-api-inline-"))
        try:
            app = create_app(self._settings(tmp, enabled=True, queue_url=""))
            engine = app.state.workflow_engine
            # 注册 demo DSL 引用的本地插件工具（审批白名单 fail-closed 校验需要）。
            engine.tools.register_local(
                name="test.echo", description="回显参数", input_schema=None,
                handler=lambda args: {"content": "ok:echo"},
            )
            engine.tools.register_local(
                name="test.submit", description="模拟提交", input_schema=None,
                handler=lambda args: {"content": "ok:submit"},
            )
            with TestClient(app) as client:
                client.post(
                    "/api/auth/login", json={"username": "demo", "password": "demo1234"}
                )
                created = client.post("/api/workflows", json={"dsl": _dsl()})
                definition_id = created.json()["definition"]["id"]
                client.post(f"/api/workflows/{definition_id}/approve")
                started = client.post(f"/api/workflows/{definition_id}/instances", json={})
                self.assertEqual(started.status_code, 200, started.text)
                body = started.json()
                self.assertIsNone(body["job"], "无队列时内联执行，无 job")
                self.assertEqual(body["instance"]["status"], "suspended")
                self.assertEqual(body["instance"]["suspend_reason"], "form_slot_pending")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
