"""工作流引擎阶段一接线（task-workflow-bots.md 阶段一 · 未接线项 1）：

- 总开关默认关（dark launch）：API 入口 403、worker workflow_run 任务不重试、
  主聊天流程零变化；
- 配置打开后端到端可走通：API 创建/批准 → 入队 → worker 消费 → 审批恢复 → 完成；
- 接线 seam：create_instance / record_resume 拆分、进度回帖、bot KB 按自身可见性解析。

全用 mock provider 与 InMemoryJobQueue，不真调 LLM / Redis（P3 测试纪律）。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from webchat.db import connect, init_db
from webchat.jobs import InMemoryJobQueue, Job
from webchat.workflow import (
    WorkflowEngine,
    make_conversation_progress_poster,
    wire_workflow_engine,
)
from webchat.worker import Worker

from webchat.tests.test_workflow import (
    FakeChat,
    FakeKB,
    FakeKernel,
    FakeSandbox,
    FakeTools,
    MANAGER,
    MEMBER,
    demo_dsl,
    settings,
)


class FakeBotsForWiring:
    """与 test_workflow.FakeBots 同形的最小 bot store。"""

    def __init__(self, bots=None):
        self._bots = dict(bots or {})

    def get(self, ref):
        return self._bots.get(ref)

    def find_by_name(self, name):
        for bot in self._bots.values():
            if bot.get("name") == name:
                return bot
        return None


def _dsl(name_seq: int = 0) -> dict:
    """demo 流程：collect（槽位）→ gate（审批）→ parse（工具）→ total → check → submit。

    name+version 在库层唯一，多定义共存时用 name_seq 区分（同 test_workflow 约定）。
    """
    dsl = demo_dsl()
    if name_seq:
        dsl["name"] = f"{dsl['name']}-{name_seq}"
    return dsl


def _enabled_kb_config(tmp: Path) -> Path:
    """拷贝仓库 kb.config 并打开 workflow.enabled（测试专用配置文件）。"""
    raw = json.loads((ROOT / "kb.config.json").read_text(encoding="utf-8"))
    raw.setdefault("workflow", {})["enabled"] = True
    path = tmp / "kb.config.wired.json"
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _conversation(conn, conversation_id: str, user_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM conversations WHERE id=? AND user_id=?",
        (conversation_id, user_id),
    ).fetchone()
    return dict(row) if row else None


class WiringEngineTest(unittest.TestCase):
    """接线 seam 的引擎级单元测试（与 test_workflow 同一 fake 体系）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="workflow-wiring-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self._seed_user(MEMBER)
        self._seed_user(MANAGER)
        self.chat = FakeChat()
        self.tools = FakeTools()
        self.kernel = FakeKernel()
        self.bots = FakeBotsForWiring()
        self.sandbox = FakeSandbox()

    def _seed_user(self, user: dict) -> None:
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO users(id, username, display_name, password_hash,"
                    " department, role, created_at) VALUES(?,?,?,?,?,?,?)",
                    (user["id"], user["username"], user["username"], "x",
                     user["department"], user["role"], "2027-01-01T00:00:00"),
                )
        finally:
            conn.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def engine(self, **kw) -> WorkflowEngine:
        base = dict(
            settings=settings(),
            kb=FakeKB({"enabled": True}),
            chat=self.chat,
            tools=self.tools,
            kernel=self.kernel,
            bots=self.bots,
            sandbox=self.sandbox,
        )
        base.update(kw)
        return WorkflowEngine(self.db_path, **base)

    def approved_definition(self, engine: WorkflowEngine, *, name_seq: int = 0) -> dict:
        definition = engine.create_definition(MEMBER, _dsl(name_seq))
        engine.approve_definition(definition["id"], MEMBER)
        return engine.get_definition(definition["id"])

    def test_create_then_record_resume_then_run_wires_end_to_end(self):
        """create_instance + record_resume + run 两段式等价于旧的 start/resume。"""
        engine = self.engine()
        definition = self.approved_definition(engine)
        summary = engine.create_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["status"], "running", "create_instance 只建不跑")
        events = engine.list_events(summary["instance_id"])
        self.assertTrue(
            any(event["event_type"] == "instance_started" for event in events),
            "create_instance 落 instance_started 事件",
        )
        # 队列消费形态：run 幂等推进（等价于 worker 拿到任务）。
        summary = engine.run(summary["instance_id"])
        self.assertEqual(summary["status"], "suspended")
        # record_resume 只落库不执行；run 负责推进（API + worker 两段式）。
        summary = engine.record_resume(
            summary["instance_id"],
            {
                "type": "slot_fill",
                "node_id": "collect",
                "values": {"invoice_no": "INV-1", "amount": "300.00"},
            },
        )
        self.assertEqual(summary["status"], "running")
        engine.run(summary["instance_id"])
        instance = engine.get_instance(summary["instance_id"])
        self.assertEqual(instance["status"], "suspended")
        self.assertEqual(instance["suspend_reason"], "approval_pending")
        summary = engine.record_resume(
            summary["instance_id"],
            {"type": "approval", "node_id": "gate", "decision": "approved", "actor": MANAGER},
        )
        self.assertEqual(summary["status"], "running")
        summary = engine.run(summary["instance_id"])
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(engine.run(summary["instance_id"])["status"], "completed")

    def test_run_is_serialized_for_concurrent_triggers(self):
        """并发 run：锁内重读状态，第二个调用看到首个调用的落地结果，不双跑。"""
        engine = self.engine()
        definition = self.approved_definition(engine)
        summary = engine.create_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        results: list[dict] = []
        lock = threading.Lock()

        def _run():
            result = engine.run(instance_id)
            with lock:
                results.append(result)

        threads = [threading.Thread(target=_run) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        statuses = {item["status"] for item in results}
        self.assertEqual(statuses, {"suspended"}, f"并发 run 收敛到同一状态：{statuses}")
        events = engine.list_events(instance_id)
        started = [event for event in events if event["event_type"] == "node_started"]
        self.assertEqual(len(started), 1, "并发触发不得重复执行节点")

    def test_visible_definitions_scope_rules(self):
        engine = self.engine()
        personal = engine.create_definition(MEMBER, _dsl(name_seq=1), scope="personal")
        department = engine.create_definition(
            MANAGER, _dsl(name_seq=2), scope="department", scope_id="产品部"
        )
        member_view = {d["id"] for d in engine.visible_definitions(MEMBER)}
        manager_view = {d["id"] for d in engine.visible_definitions(MANAGER)}
        admin_view = {d["id"] for d in engine.visible_definitions({"id": "adm", "role": "admin"})}
        self.assertIn(personal["id"], member_view, "作者可见自己的 draft")
        self.assertNotIn(personal["id"], manager_view, "draft 只有作者可见")
        self.assertIn(personal["id"], admin_view, "admin 全量可见")
        self.assertNotIn(department["id"], member_view, "department draft 未批准前不可见")
        engine.approve_definition(department["id"], MANAGER)
        member_view = {d["id"] for d in engine.visible_definitions(MEMBER)}
        self.assertIn(department["id"], member_view, "同部门 approved 定义对成员可见")

    def test_progress_poster_writes_conversation_message(self):
        poster = make_conversation_progress_poster(SimpleNamespace(db_path=self.db_path))
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO users(id, username, display_name, password_hash, department,"
                    " role, created_at) VALUES('u-9','poster','poster','x','产品部','member',"
                    "'2027-01-01T00:00:00')"
                )
                conn.execute(
                    "INSERT INTO conversations(id, user_id, title, mode, kb_id, created_at,"
                    " updated_at) VALUES('conv-9','u-9','t','agent','product',"
                    "'2027-01-01T00:00:00','2027-01-01T00:00:00')"
                )
        finally:
            conn.close()
        poster(
            {"id": "wfi-x", "conversation_id": "conv-9", "created_by": "u-9", "status": "suspended"},
            "挂起等待审批",
        )
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT role, content, meta_json FROM messages WHERE conversation_id='conv-9'"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["role"], "assistant")
        meta = json.loads(rows[0]["meta_json"])
        self.assertEqual(meta["answer_mode"], "workflow_progress")
        self.assertEqual(meta["workflow_instance_id"], "wfi-x")
        # 不存在的会话静默跳过（best-effort，P4）。
        poster({"id": "wfi-y", "conversation_id": "ghost", "created_by": "u-9"}, "x")

    def test_wire_factory_resolves_bot_kb_by_bot_visibility(self):
        class FakeRegistry:
            def __init__(self):
                self.seen: list[dict] = []

            def for_user(self, user):
                self.seen.append(dict(user))
                if user.get("department") == "财务部":
                    return ["finance-kb"]
                return []

        registry = FakeRegistry()
        engine = wire_workflow_engine(
            SimpleNamespace(db_path=self.db_path, workflow_engine_enabled=True),
            kb_cfg_service=FakeKB({"enabled": True}),
            kb_registry=registry,
            kernel=self.kernel,
            bots=self.bots,
            tools=self.tools,
            sandbox=self.sandbox,
        )
        kb = engine._resolve_bot_kb(
            {"id": "b1", "name": "finance", "scope": "department", "scope_id": "财务部"}
        )
        self.assertEqual(kb, "finance-kb", "bot_step 按 bot 自身可见性解析 KB（P1 权限不继承）")
        self.assertEqual(registry.seen[0]["department"], "财务部")
        self.assertEqual(registry.seen[0]["role"], "member")
        # 无可见 KB → None（软失败，不抛）。
        self.assertIsNone(
            engine._resolve_bot_kb({"id": "b2", "name": "hr", "scope": "personal"})
        )


class WorkerWorkflowRunTest(unittest.TestCase):
    """worker 消费 workflow_run 任务（队列路径的执行端）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="workflow-worker-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self.queue = InMemoryJobQueue()
        self.engine = WorkflowEngine(
            self.db_path,
            settings=settings(),
            kb=FakeKB({"enabled": True}),
            chat=FakeChat(),
            tools=FakeTools(),
            kernel=FakeKernel(),
            bots=FakeBotsForWiring(),
            sandbox=FakeSandbox(),
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def worker(self) -> Worker:
        worker = Worker.__new__(Worker)
        worker.settings = SimpleNamespace(db_path=self.db_path)
        worker.queue = self.queue
        worker.workflow_engine = self.engine
        return worker

    def _job(self, payload: dict) -> Job:
        return Job(
            id="job_wf_1",
            user_id="u-1",
            conversation_id="",
            kind="workflow_run",
            payload=payload,
        )

    def test_disabled_engine_fails_job_without_retry(self):
        """dark launch：引擎未启用时 workflow_run 任务直接死信，不重试。"""
        engine = WorkflowEngine(
            self.db_path,
            settings=settings(workflow_engine_enabled=False),
            kb=FakeKB({"enabled": True}),
        )
        worker = self.worker()
        worker.workflow_engine = engine
        job = self._job({"instance_id": "wfi-x"})
        worker._process_workflow_run(job)
        self.assertEqual(job.status, "failed")
        self.assertIn("未启用", job.error)
        self.assertEqual(self.queue.metrics()["dead"], 1)

    def test_missing_instance_id_and_unknown_instance_fail_without_retry(self):
        worker = self.worker()
        job = self._job({})
        worker._process_workflow_run(job)
        self.assertEqual(job.status, "failed")
        job2 = self._job({"instance_id": "wfi-ghost"})
        worker._process_workflow_run(job2)
        self.assertEqual(job2.status, "failed")
        self.assertIn("永久失败", job2.error)

    def test_happy_path_completes_job_with_summary(self):
        dsl = _dsl()
        definition = self.engine.create_definition(MEMBER, dsl)
        self.engine.approve_definition(definition["id"], MEMBER)
        summary = self.engine.create_instance(definition["id"], user=MEMBER)
        worker = self.worker()
        job = self._job({"instance_id": summary["instance_id"]})
        worker._process_workflow_run(job)
        self.assertEqual(job.status, "completed")
        self.assertEqual(job.result["instance_id"], summary["instance_id"])
        self.assertEqual(job.result["status"], "suspended")
        self.assertEqual(job.result["suspend_reason"], "form_slot_pending")


if __name__ == "__main__":
    unittest.main()
