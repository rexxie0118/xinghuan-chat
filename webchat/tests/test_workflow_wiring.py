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
    WorkflowError,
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


class WorkerBotStepQueueTest(unittest.TestCase):
    """bot_step 接平台 worker 队列（第二跑范围 1）：派发 → worker 消费
    workflow_bot_step → 事件回填 → 重入队 workflow_run → 完成（端到端）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="workflow-botstep-queue-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self.queue = InMemoryJobQueue()
        self.kernel = FakeKernel()
        self.bots = FakeBotsForWiring(
            {
                "bot-finance": {
                    "id": "bot-finance",
                    "name": "finance-assistant",
                    "persona": "财务助手",
                    "scope": "department",
                    "scope_id": "产品部",
                    "status": "active",
                    "enabled": True,
                }
            }
        )
        self.worker = Worker.__new__(Worker)
        self.worker.settings = SimpleNamespace(db_path=self.db_path)
        self.worker.queue = self.queue
        self.engine = WorkflowEngine(
            self.db_path,
            settings=settings(),
            kb=FakeKB({"enabled": True}),
            chat=FakeChat(),
            tools=FakeTools(),
            kernel=self.kernel,
            bots=self.bots,
            sandbox=FakeSandbox(),
            # 同真实 Worker 接线：派发 seam 指向 worker 的入队方法。
            bot_step_dispatcher=self.worker._enqueue_engine_job,
        )
        self.worker.workflow_engine = self.engine
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO users(id, username, display_name, password_hash,"
                    " department, role, created_at) VALUES(?,?,?,?,?,?,?)",
                    (MEMBER["id"], MEMBER["username"], MEMBER["username"], "x",
                     MEMBER["department"], MEMBER["role"], "2027-01-01T00:00:00"),
                )
        finally:
            conn.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _bot_flow(self) -> dict:
        dsl = _dsl(7)
        dsl["name"] = "botstep-queue-e2e"
        dsl["nodes"] = [
            {"id": "ask", "type": "bot_step", "bot": "finance-assistant",
             "capability": "erp.payment"},
            {"id": "done", "type": "tool_step", "tool": "test.echo"},
        ]
        dsl["edges"] = [{"from": "ask", "to": "done"}]
        return dsl

    def _job(self, payload: dict, *, kind: str = "workflow_bot_step", job_id: str = "job_wf_bot") -> Job:
        return Job(
            id=job_id,
            user_id=MEMBER["id"],
            conversation_id="",
            kind=kind,
            payload=payload,
        )

    def test_worker_consumes_bot_step_job_end_to_end(self):
        definition = self.engine.create_definition(MEMBER, self._bot_flow())
        self.engine.approve_definition(definition["id"], MEMBER)
        summary = self.engine.start_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["status"], "suspended")
        self.assertEqual(summary["suspend_reason"], "bot_wait")
        instance_id = summary["instance_id"]
        # 派发已入队：取 workflow_bot_step 任务交给 worker
        job = self.queue.dequeue()
        self.assertIsNotNone(job)
        self.assertEqual(job.kind, "workflow_bot_step")
        self.worker.process(job)
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(len(self.kernel.calls), 1)
        self.assertEqual(self.kernel.calls[0]["user"]["id"], "bot:bot-finance")
        # 引擎重入队 workflow_run → worker 消费 → 实例完成
        run_job = self.queue.dequeue()
        self.assertIsNotNone(run_job)
        self.assertEqual(run_job.kind, "workflow_run")
        self.worker.process(run_job)
        self.assertEqual(run_job.status, "completed", run_job.error)
        final = self.engine.get_instance(instance_id)
        self.assertEqual(final["status"], "completed")
        journal = self.engine.list_journal(instance_id)
        ask_entry = [e for e in journal if e.node_id == "ask"][0]
        self.assertEqual(ask_entry.output["answer"], "bot 已完成该步骤并附引用")
        usage = final["usage"]
        self.assertEqual(usage["by_bot"]["bot-finance"]["llm_calls"], 1)
        # 任务重投递安全：同一载荷再投一次，bot 不重复调用
        self.worker.process(self._job(dict(job.payload), job_id="job_wf_bot_retry"))
        self.assertEqual(len(self.kernel.calls), 1, "bot_step_result 事件去重（P9）")

    def test_worker_bot_step_job_validation_fails_without_retry(self):
        cases = [
            {},
            {"instance_id": "wfi-x", "node_id": "ask"},
        ]
        for index, payload in enumerate(cases):
            job = self._job(payload, job_id=f"job_wf_bad_{index}")
            self.worker.process(job)
            self.assertEqual(job.status, "failed")
            self.assertIn("缺少字段", job.error)
        self.assertEqual(self.queue.metrics()["dead"], len(cases))

    def test_worker_bot_step_unknown_instance_fails_without_retry(self):
        job = self._job(
            {"instance_id": "wfi-ghost", "node_id": "ask", "input_hash": "a" * 64},
            job_id="job_wf_ghost",
        )
        self.worker.process(job)
        self.assertEqual(job.status, "failed")
        self.assertIn("永久失败", job.error)

    def test_disabled_engine_fails_bot_step_job_without_retry(self):
        engine = WorkflowEngine(
            self.db_path,
            settings=settings(workflow_engine_enabled=False),
            kb=FakeKB({"enabled": True}),
        )
        self.worker.workflow_engine = engine
        job = self._job({"instance_id": "wfi-x", "node_id": "ask", "input_hash": "a"})
        self.worker.process(job)
        self.assertEqual(job.status, "failed")
        self.assertIn("未启用", job.error)


class WhitelistFreezeTest(unittest.TestCase):
    """接线项 2：tool 白名单随审批冻结，scope 快照随实例持久化。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="workflow-whitelist-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self._seed_user(MEMBER)
        self.chat = FakeChat()
        self.kernel = FakeKernel()
        self.sandbox = FakeSandbox()
        self.tools = FakeTools()
        self.bots = FakeBotsForWiring(
            {
                "bot-finance": {
                    "id": "bot-finance",
                    "name": "finance-assistant",
                    "scope": "department",
                    "scope_id": "产品部",
                    "status": "active",
                    "enabled": True,
                    "persona": "财务助手",
                }
            }
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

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

    def engine(self, *, tools=None, bots=None) -> WorkflowEngine:
        return WorkflowEngine(
            self.db_path,
            settings=settings(),
            kb=FakeKB({"enabled": True}),
            chat=self.chat,
            tools=tools if tools is not None else self.tools,
            kernel=self.kernel,
            bots=bots if bots is not None else self.bots,
            sandbox=self.sandbox,
        )

    def _dsl_with_bot(self) -> dict:
        dsl = _dsl(3)
        dsl["nodes"].append(
            {"id": "advise", "type": "bot_step", "bot": "finance-assistant",
             "capability": "erp.payment"}
        )
        dsl["edges"].append({"from": "gate", "to": "advise"})
        dsl["edges"].append({"from": "advise", "to": "parse"})
        return dsl

    def test_approval_freezes_whitelist_into_definition_and_event(self):
        engine = self.engine()
        definition = engine.create_definition(MEMBER, _dsl(1))
        self.assertEqual(definition.get("tool_whitelist"), [], "draft 无白名单")
        engine.approve_definition(definition["id"], MEMBER)
        definition = engine.get_definition(definition["id"])
        self.assertEqual(definition["tool_whitelist"], ["test.echo", "test.submit"])
        events = engine.list_events("")  # definition 事件查不到实例级——直接查表
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT payload_json FROM workflow_events WHERE definition_id=?"
                " AND event_type='definition_transition' AND instance_id=''"
                " ORDER BY seq DESC LIMIT 1",
                (definition["id"],),
            ).fetchall()
        finally:
            conn.close()
        payload = json.loads(rows[0]["payload_json"])
        self.assertEqual(payload.get("tool_whitelist"), ["test.echo", "test.submit"])

    def test_approval_rejects_unregistered_tool(self):
        engine = self.engine(tools=FakeTools(known={"test.echo"}))
        definition = engine.create_definition(MEMBER, _dsl(2))
        with self.assertRaises(WorkflowError) as ctx:
            engine.approve_definition(definition["id"], MEMBER)
        self.assertIn("不在工具注册表", str(ctx.exception))
        self.assertEqual(
            engine.get_definition(definition["id"])["status"], "draft", "拒绝后停留 draft"
        )

    def test_instance_snapshots_tools_and_bot_scope(self):
        engine = self.engine()
        definition = engine.create_definition(MEMBER, self._dsl_with_bot())
        engine.approve_definition(definition["id"], MEMBER)
        summary = engine.create_instance(definition["id"], user=MEMBER)
        snapshot = summary["scope_snapshot"]
        self.assertEqual(snapshot["tools"], ["test.echo", "test.submit"])
        self.assertEqual(
            snapshot["bots"]["advise"],
            {
                "bot_id": "bot-finance",
                "name": "finance-assistant",
                "scope": "department",
                "scope_id": "产品部",
                "capability": "erp.payment",
            },
        )

    def test_tool_step_fails_closed_without_frozen_whitelist(self):
        """快照白名单缺失/为空 → tool_step 一律拒绝（P1 fail-closed，403 语义）。"""
        engine = self.engine()
        definition = engine.create_definition(MEMBER, _dsl(4))
        engine.approve_definition(definition["id"], MEMBER)
        instance_id = engine.create_instance(definition["id"], user=MEMBER)["instance_id"]
        engine.record_resume(
            instance_id,
            {
                "type": "slot_fill",
                "node_id": "collect",
                "values": {"invoice_no": "INV-1", "amount": "300.00"},
            },
        )
        engine.run(instance_id)  # 推进到 gate（审批请求事件由执行循环产生）
        engine.record_resume(
            instance_id,
            {"type": "approval", "node_id": "gate", "decision": "approved", "actor": MANAGER},
        )
        # 模拟接线前的旧实例（无快照）：快照置空。
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "UPDATE workflow_instances SET scope_snapshot_json='{}' WHERE id=?",
                    (instance_id,),
                )
        finally:
            conn.close()
        summary = engine.run(instance_id)
        self.assertEqual(summary["status"], "failed")
        events = engine.list_events(instance_id)
        node_failed = [e for e in events if e["event_type"] == "node_failed"]
        self.assertTrue(node_failed)
        self.assertIn("白名单", str(node_failed[-1]["payload"].get("error")))

    def test_new_version_whitelist_does_not_touch_running_instance(self):
        """新版本批准新白名单只影响新实例；运行中实例按旧快照执行。"""
        engine = self.engine()
        dsl_v1 = _dsl(5)
        definition = engine.create_definition(MEMBER, dsl_v1)
        engine.approve_definition(definition["id"], MEMBER)
        summary = engine.create_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["scope_snapshot"]["tools"], ["test.echo", "test.submit"])
        # 新 draft 版本追加未冻结的新工具并批准。
        dsl_v2 = json.loads(json.dumps(dsl_v1))
        dsl_v2["nodes"].append(
            {"id": "enrich", "type": "tool_step", "tool": "test.other"}
        )
        dsl_v2["edges"].append({"from": "parse", "to": "enrich"})
        dsl_v2["edges"].append({"from": "enrich", "to": "total"})
        engine.new_definition_version(definition["id"], MEMBER, dsl_v2)
        engine.tools.known.add("test.other")  # 注册面先扩容，再批准新版本
        engine.approve_definition(definition["id"], MEMBER)
        self.assertEqual(
            engine.get_definition(definition["id"])["tool_whitelist"],
            ["test.echo", "test.other", "test.submit"],
        )
        fresh = engine.get_instance(summary["instance_id"])
        self.assertEqual(
            fresh["scope_snapshot"]["tools"],
            ["test.echo", "test.submit"],
            "运行中实例按旧快照执行，不随新审批漂移",
        )

    def test_bot_scope_change_after_start_does_not_drift(self):
        engine = self.engine()
        definition = engine.create_definition(MEMBER, self._dsl_with_bot())
        engine.approve_definition(definition["id"], MEMBER)
        instance_id = engine.create_instance(definition["id"], user=MEMBER)["instance_id"]
        engine.record_resume(
            instance_id,
            {
                "type": "slot_fill",
                "node_id": "collect",
                "values": {"invoice_no": "INV-1", "amount": "300.00"},
            },
        )
        engine.run(instance_id)  # 推进到 gate
        engine.record_resume(
            instance_id,
            {"type": "approval", "node_id": "gate", "decision": "approved", "actor": MANAGER},
        )
        # 挂起恢复前改 bot 的 scope（模拟审批态漂移源）。
        self.bots._bots["bot-finance"]["scope"] = "org"
        self.bots._bots["bot-finance"]["scope_id"] = ""
        summary = engine.run(instance_id)
        self.assertEqual(summary["status"], "completed")
        kernel_calls = self.kernel.calls
        bot_call = next(call for call in kernel_calls if call.get("bot_id") == "bot-finance")
        self.assertEqual(bot_call["user"]["department"], "产品部", "scope 按快照执行，不漂移")


class IdempotencyTest(unittest.TestCase):
    """接线项 3：实例级幂等键（输入哈希）+ 副作用节点重跑不重复执行。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="workflow-idem-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self._seed_user(MEMBER)
        self._seed_user(MANAGER)
        self.chat = FakeChat()
        self.tools = FakeTools()
        self.kernel = FakeKernel()
        self.bots = FakeBotsForWiring()
        self.sandbox = FakeSandbox()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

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

    def engine(self) -> WorkflowEngine:
        return WorkflowEngine(
            self.db_path,
            settings=settings(),
            kb=FakeKB({"enabled": True}),
            chat=self.chat,
            tools=self.tools,
            kernel=self.kernel,
            bots=self.bots,
            sandbox=self.sandbox,
        )

    def approved_definition(self, engine: WorkflowEngine, dsl=None) -> dict:
        definition = engine.create_definition(MEMBER, dsl or _dsl(1))
        engine.approve_definition(definition["id"], MEMBER)
        return engine.get_definition(definition["id"])

    def _stored_key(self, instance_id: str) -> str:
        conn = connect(self.db_path)
        try:
            return str(
                conn.execute(
                    "SELECT idempotency_key FROM workflow_instances WHERE id=?",
                    (instance_id,),
                ).fetchone()["idempotency_key"]
            )
        finally:
            conn.close()

    def test_auto_key_from_input_hash_dedupes(self):
        """无显式幂等键 → definition 身份 + 输入哈希自动键（journal 双键同源）。"""
        engine = self.engine()
        definition = self.approved_definition(engine)
        first = engine.create_instance(definition["id"], user=MEMBER, inputs={"period": "2027-01"})
        second = engine.create_instance(definition["id"], user=MEMBER, inputs={"period": "2027-01"})
        self.assertEqual(first["instance_id"], second["instance_id"], "同定义同输入命中同一实例")
        self.assertTrue(self._stored_key(first["instance_id"]).startswith("auto:"))
        other = engine.create_instance(definition["id"], user=MEMBER, inputs={"period": "2027-02"})
        self.assertNotEqual(first["instance_id"], other["instance_id"], "不同输入是新实例")

    def test_dsl_idempotency_template_renders_inputs(self):
        """DSL 幂等键模板 {inputs.x} 占位符按初始输入渲染（替换占位符）。"""
        engine = self.engine()
        dsl = _dsl(2)
        dsl["idempotency_key"] = "expense:{inputs.user_id}:{inputs.period}"
        definition = self.approved_definition(engine, dsl)
        first = engine.create_instance(
            definition["id"], user=MEMBER, inputs={"user_id": "u-1", "period": "2027-01"}
        )
        self.assertEqual(self._stored_key(first["instance_id"]), "expense:u-1:2027-01")
        second = engine.create_instance(
            definition["id"], user=MEMBER, inputs={"user_id": "u-1", "period": "2027-01"}
        )
        self.assertEqual(first["instance_id"], second["instance_id"])

    def test_concurrent_same_key_creates_single_instance(self):
        """并发同键提交：唯一索引裁决，全部拿到同一实例（P9）。"""
        engine = self.engine()
        definition = self.approved_definition(engine)
        results: list[dict] = []
        lock = threading.Lock()

        def _create():
            summary = engine.create_instance(
                definition["id"], user=MEMBER, inputs={"period": "2027-01"}
            )
            with lock:
                results.append(summary)

        threads = [threading.Thread(target=_create) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        ids = {item["instance_id"] for item in results}
        self.assertEqual(len(ids), 1, f"并发同键收敛到同一实例：{ids}")
        conn = connect(self.db_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM workflow_instances"
            ).fetchone()["c"]
        finally:
            conn.close()
        self.assertEqual(count, 1)

    def _run_to_gate_approved(self, engine: WorkflowEngine, definition: dict) -> str:
        instance_id = engine.create_instance(definition["id"], user=MEMBER)["instance_id"]
        engine.record_resume(
            instance_id,
            {
                "type": "slot_fill",
                "node_id": "collect",
                "values": {"invoice_no": "INV-1", "amount": "300.00"},
            },
        )
        engine.run(instance_id)
        engine.record_resume(
            instance_id,
            {"type": "approval", "node_id": "gate", "decision": "approved", "actor": MANAGER},
        )
        return instance_id

    def test_irreversible_crash_window_blocks_replay_until_forced(self):
        """崩溃窗口（副作用已执行、done 未落）：默认拒绝重放，force 显式接管。"""
        engine = self.engine()
        definition = self.approved_definition(engine)
        instance_id = self._run_to_gate_approved(engine, definition)
        summary = engine.run(instance_id)
        self.assertEqual(summary["status"], "completed")
        submit_calls = len([c for c in self.tools.calls if c[0] == "test.submit"])
        self.assertEqual(submit_calls, 1)
        # 模拟崩溃窗口：副作用已发生但 done 条目没来得及写（删 done 条目 +
        # 实例状态回 running）——白盒构造，语义同「进程死于工具返回之后」。
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "DELETE FROM workflow_journal WHERE instance_id=? AND node_id='submit'"
                    " AND status='done'",
                    (instance_id,),
                )
                conn.execute(
                    "UPDATE workflow_instances SET status='running', suspend_reason='',"
                    " node_states_json='{}', completed_at='' WHERE id=?",
                    (instance_id,),
                )
        finally:
            conn.close()
        # 恢复（等价 worker 重投递）：started 哨兵拦截，不重放副作用。
        summary = engine.run(instance_id)
        self.assertEqual(summary["status"], "failed")
        events = engine.list_events(instance_id)
        node_failed = [e for e in events if e["event_type"] == "node_failed"]
        self.assertTrue(node_failed)
        self.assertIn(
            "副作用结果未知",
            str(node_failed[-1]["payload"].get("error")),
            "拦截语义进 node_failed 事件（真相层，P5）",
        )
        self.assertEqual(
            len([c for c in self.tools.calls if c[0] == "test.submit"]),
            submit_calls,
            "未 force 前不得重执行不可逆节点",
        )
        # 再来一次普通 retry：依然拦截（决定权在人）。
        summary = engine.resume(instance_id, {"type": "retry", "actor": MANAGER})
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(
            len([c for c in self.tools.calls if c[0] == "test.submit"]),
            submit_calls,
        )
        # force 显式接管：真实重执行一次，记审计事件。
        summary = engine.resume(
            instance_id,
            {"type": "retry", "force_side_effect": True, "actor": MANAGER},
        )
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(
            len([c for c in self.tools.calls if c[0] == "test.submit"]),
            submit_calls + 1,
            "force 后恰好重执行一次",
        )
        events = engine.list_events(instance_id)
        self.assertTrue(
            any(e["event_type"] == "side_effect_forced_retry" for e in events),
            "强制重试记审计事件",
        )

    def test_crash_with_slot_change_blocks_irreversible_hash_swap_replay(self):
        """Item 20 角例：崩溃 + node_states 丢失 + slots 运行中变化。

        journal input_hash 含 slots：崩溃窗口后 slots 变化会让同节点以新
        input_hash 重放（spec 规则 1 对换哈希透明）。哨兵按节点键控后，
        irreversible submit 的换哈希重放被拒（P2 显式失败 + 审计事件）；
        可逆上游节点仍按 spec 规则 1 以新哈希真实重执行；force 接管可用。
        """
        engine = self.engine()
        definition = self.approved_definition(engine)
        instance_id = self._run_to_gate_approved(engine, definition)
        summary = engine.run(instance_id)
        self.assertEqual(summary["status"], "completed")
        submit_calls = len([c for c in self.tools.calls if c[0] == "test.submit"])
        echo_calls = len([c for c in self.tools.calls if c[0] == "test.echo"])
        self.assertEqual(submit_calls, 1)
        # 模拟崩溃窗口：副作用已发生但 done 条目没来得及写 + node_states 丢失
        # （白盒构造，语义同「进程死于工具返回之后且状态未落盘」）。
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "DELETE FROM workflow_journal WHERE instance_id=? AND node_id='submit'"
                    " AND status='done'",
                    (instance_id,),
                )
                conn.execute(
                    "UPDATE workflow_instances SET status='running', suspend_reason='',"
                    " node_states_json='{}', completed_at='' WHERE id=?",
                    (instance_id,),
                )
        finally:
            conn.close()
        # 崩溃与恢复之间 slots 变化（真相层 slot_filled 事件；运行中实例可补录）。
        engine.record_resume(
            instance_id,
            {"type": "slot_fill", "node_id": "collect", "values": {"amount": "310.00"}},
        )
        # 恢复：换哈希重放抵达 submit 必须被节点键哨兵拒绝。
        summary = engine.run(instance_id)
        self.assertEqual(summary["status"], "failed")
        events = engine.list_events(instance_id)
        node_failed = [e for e in events if e["event_type"] == "node_failed"]
        self.assertTrue(node_failed)
        self.assertIn(
            "副作用结果未知",
            str(node_failed[-1]["payload"].get("error")),
            "拦截语义进 node_failed 事件（真相层，P5）",
        )
        self.assertTrue(
            node_failed[-1]["payload"].get("input_hash"),
            "审计事件带本次尝试（新）输入哈希摘要",
        )
        self.assertEqual(
            len([c for c in self.tools.calls if c[0] == "test.submit"]),
            submit_calls,
            "换哈希重放不得重执行不可逆节点",
        )
        statuses = [
            entry.status for entry in engine.list_journal(instance_id)
            if entry.node_id == "submit"
        ]
        self.assertEqual(statuses, ["started"], "拦截不追加 journal 条目，started 仍为末条")
        # 可逆上游节点按 spec 规则 1 以新 input_hash 真实重执行（不被哨兵连坐）。
        self.assertEqual(
            len([c for c in self.tools.calls if c[0] == "test.echo"]),
            echo_calls + 1,
            "可逆节点换哈希后真实重执行（spec 规则 1）",
        )
        parse_hashes = {
            entry.input_hash
            for entry in engine.list_journal(instance_id)
            if entry.node_id == "parse" and entry.status == "done"
        }
        self.assertGreaterEqual(
            len(parse_hashes), 2, "parse 以新旧两个 input_hash 各留一条 done 条目"
        )
        # force 显式接管仍可用：换哈希后人工接管恰好重执行一次并完成。
        summary = engine.resume(
            instance_id,
            {"type": "retry", "force_side_effect": True, "actor": MANAGER},
        )
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(
            len([c for c in self.tools.calls if c[0] == "test.submit"]),
            submit_calls + 1,
            "force 后恰好重执行一次",
        )
        events = engine.list_events(instance_id)
        self.assertTrue(
            any(e["event_type"] == "side_effect_forced_retry" for e in events),
            "强制重试记审计事件",
        )

    def test_crash_with_slot_change_blocks_irreversible_hash_swap_replay(self):
        """Item 20 角例：崩溃 + node_states 丢失 + slots 运行中变化。

        journal input_hash 含 slots：崩溃窗口后 slots 变化会让同节点以新
        input_hash 重放（spec 规则 1 对换哈希透明）。哨兵按节点键控后，
        irreversible submit 的换哈希重放被拒（P2 显式失败 + 审计事件）；
        可逆上游节点仍按 spec 规则 1 以新哈希真实重执行；force 接管可用。
        """
        engine = self.engine()
        definition = self.approved_definition(engine)
        instance_id = self._run_to_gate_approved(engine, definition)
        summary = engine.run(instance_id)
        self.assertEqual(summary["status"], "completed")
        submit_calls = len([c for c in self.tools.calls if c[0] == "test.submit"])
        echo_calls = len([c for c in self.tools.calls if c[0] == "test.echo"])
        self.assertEqual(submit_calls, 1)
        # 模拟崩溃窗口：副作用已发生但 done 条目没来得及写 + node_states 丢失
        # （白盒构造，语义同「进程死于工具返回之后且状态未落盘」）。
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "DELETE FROM workflow_journal WHERE instance_id=? AND node_id='submit'"
                    " AND status='done'",
                    (instance_id,),
                )
                conn.execute(
                    "UPDATE workflow_instances SET status='running', suspend_reason='',"
                    " node_states_json='{}', completed_at='' WHERE id=?",
                    (instance_id,),
                )
        finally:
            conn.close()
        # 崩溃与恢复之间 slots 变化（真相层 slot_filled 事件；运行中实例可补录）。
        engine.record_resume(
            instance_id,
            {"type": "slot_fill", "node_id": "collect", "values": {"amount": "310.00"}},
        )
        # 恢复：换哈希重放抵达 submit 必须被节点键哨兵拒绝。
        summary = engine.run(instance_id)
        self.assertEqual(summary["status"], "failed")
        events = engine.list_events(instance_id)
        node_failed = [e for e in events if e["event_type"] == "node_failed"]
        self.assertTrue(node_failed)
        self.assertIn(
            "副作用结果未知",
            str(node_failed[-1]["payload"].get("error")),
            "拦截语义进 node_failed 事件（真相层，P5）",
        )
        self.assertTrue(
            node_failed[-1]["payload"].get("input_hash"),
            "审计事件带本次尝试（新）输入哈希摘要",
        )
        self.assertEqual(
            len([c for c in self.tools.calls if c[0] == "test.submit"]),
            submit_calls,
            "换哈希重放不得重执行不可逆节点",
        )
        statuses = [
            entry.status for entry in engine.list_journal(instance_id)
            if entry.node_id == "submit"
        ]
        self.assertEqual(statuses, ["started"], "拦截不追加 journal 条目，started 仍为末条")
        # 可逆上游节点按 spec 规则 1 以新 input_hash 真实重执行（不被哨兵连坐）。
        self.assertEqual(
            len([c for c in self.tools.calls if c[0] == "test.echo"]),
            echo_calls + 1,
            "可逆节点换哈希后真实重执行（spec 规则 1）",
        )
        parse_hashes = {
            entry.input_hash
            for entry in engine.list_journal(instance_id)
            if entry.node_id == "parse" and entry.status == "done"
        }
        self.assertGreaterEqual(
            len(parse_hashes), 2, "parse 以新旧两个 input_hash 各留一条 done 条目"
        )
        # force 显式接管仍可用：换哈希后人工接管恰好重执行一次并完成。
        summary = engine.resume(
            instance_id,
            {"type": "retry", "force_side_effect": True, "actor": MANAGER},
        )
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(
            len([c for c in self.tools.calls if c[0] == "test.submit"]),
            submit_calls + 1,
            "force 后恰好重执行一次",
        )
        events = engine.list_events(instance_id)
        self.assertTrue(
            any(e["event_type"] == "side_effect_forced_retry" for e in events),
            "强制重试记审计事件",
        )

    def test_started_then_done_pair_replays_without_reexecution(self):
        """started+done 成对条目：重放复用 done，不重执行副作用（哨兵透明）。"""
        engine = self.engine()
        definition = self.approved_definition(engine)
        instance_id = self._run_to_gate_approved(engine, definition)
        engine.run(instance_id)
        submit_calls = len([c for c in self.tools.calls if c[0] == "test.submit"])
        journal = engine.list_journal(instance_id)
        statuses = [entry.status for entry in journal if entry.node_id == "submit"]
        self.assertEqual(statuses, ["started", "done"], "不可逆节点留写前哨兵")
        # 进程死亡模拟：状态丢失，journal 完整。
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "UPDATE workflow_instances SET status='running', suspend_reason='',"
                    " node_states_json='{}' WHERE id=?",
                    (instance_id,),
                )
        finally:
            conn.close()
        summary = engine.run(instance_id)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(
            len([c for c in self.tools.calls if c[0] == "test.submit"]),
            submit_calls,
            "重放复用 done 条目，不重执行副作用",
        )


class EventSeqConcurrencyTest(unittest.TestCase):
    """接线项 4：并发触发/恢复时的事件 seq 竞争处理（唯一约束 + 进程内串行）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="workflow-seq-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self._seed_user(MEMBER)
        self._seed_user(MANAGER)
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

    def _unique_index_exists(self) -> bool:
        conn = connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name='uq_workflow_events_seq'"
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def test_unique_index_present(self):
        self.assertTrue(self._unique_index_exists(), "seq 唯一索引随 init_db 建立")

    def test_concurrent_appends_have_unique_seqs(self):
        """多线程并发追加事件：同实例 seq 严格唯一且递增（无重复）。"""
        definition = self.engine.create_definition(MEMBER, _dsl(1))
        self.engine.approve_definition(definition["id"], MEMBER)
        instance_id = self.engine.create_instance(definition["id"], user=MEMBER)["instance_id"]
        errors: list[Exception] = []
        lock = threading.Lock()

        def _append(n: int):
            conn = connect(self.db_path)
            try:
                for i in range(6):
                    with conn:
                        self.engine._append_event(
                            conn, instance_id, "probe_event",
                            {"thread": n, "i": i},
                        )
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)
            finally:
                conn.close()

        threads = [threading.Thread(target=_append, args=(n,)) for n in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [], f"并发追加不得报错：{errors[:3]}")
        events = self.engine.list_events(instance_id)
        probes = [e for e in events if e["event_type"] == "probe_event"]
        self.assertEqual(len(probes), 30, "30 次追加全部落库")
        seqs = [int(e["seq"]) for e in probes]
        self.assertEqual(len(set(seqs)), len(seqs), "seq 不得重复")
        conn = connect(self.db_path)
        try:
            dup = conn.execute(
                "SELECT instance_id, definition_id, seq, COUNT(*) c FROM workflow_events"
                " GROUP BY instance_id, definition_id, seq HAVING c > 1"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(dup, [], "唯一约束下同键不得有重复行")

    def test_concurrent_resumes_produce_unique_seqs_and_single_completion(self):
        """并发 resume 同一挂起实例：事件 seq 唯一，不产生双份执行。"""
        definition = self.engine.create_definition(MEMBER, _dsl(2))
        self.engine.approve_definition(definition["id"], MEMBER)
        instance_id = self.engine.create_instance(definition["id"], user=MEMBER)["instance_id"]
        self.engine.record_resume(
            instance_id,
            {
                "type": "slot_fill",
                "node_id": "collect",
                "values": {"invoice_no": "INV-1", "amount": "300.00"},
            },
        )
        self.engine.run(instance_id)  # 推进到 gate 挂起
        results: list[str] = []
        lock = threading.Lock()

        def _resume():
            summary = self.engine.resume(
                instance_id,
                {"type": "approval", "node_id": "gate", "decision": "approved", "actor": MANAGER},
            )
            with lock:
                results.append(summary["status"])

        threads = [threading.Thread(target=_resume) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results, ["completed"] * 4, "并发 resume 全部收敛到完成")
        events = self.engine.list_events(instance_id)
        seqs = [int(e["seq"]) for e in events]
        self.assertEqual(len(set(seqs)), len(seqs), "恢复并发下 seq 不得重复")
        conn = connect(self.db_path)
        try:
            dup = conn.execute(
                "SELECT instance_id, seq, COUNT(*) c FROM workflow_events"
                " WHERE instance_id<>'' GROUP BY instance_id, seq HAVING c > 1"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(dup, [])

    def test_pg_unique_conflict_rolls_back_whole_transaction_then_retries(self):
        """PG 唯一索引冲突路径实测（阶段一遗留项）：撞 uq_workflow_events_seq
        时 abort 的事务必须先 rollback 才能继续，同事务其他写随回滚丢弈，
        重试后事件追加成功。

        用代理连接模拟 PG：is_postgres=True，第一次 INSERT 命中唯一约束时
        抛 IntegrityError 并置 aborted（PG abort 语义：后续语句全部报错，
        直到 rollback）；未 rollback 就继续 execute 会响亮报错。
        """
        import sqlite3

        class PgLikeConn:
            """sqlite 连接的 PG 行为代理：唯一约束冲突 → abort → 需 rollback。"""

            is_postgres = True

            def __init__(self, inner, explode_on_sql):
                self._inner = inner
                self._explode_on_sql = explode_on_sql
                self.aborted = False
                self.rollback_count = 0
                self.exploded = False

            def execute(self, sql, args=()):
                if self.aborted:
                    raise sqlite3.OperationalError("模拟 PG：事务已 abort，需先 rollback")
                if not self.exploded and self._explode_on_sql in sql:
                    self.exploded = True
                    self.aborted = True
                    raise sqlite3.IntegrityError(
                        "模拟 PG：uq_workflow_events_seq 唯一约束冲突"
                    )
                return self._inner.execute(sql, args)

            def rollback(self):
                self.rollback_count += 1
                self.aborted = False
                self._inner.rollback()

            def __getattr__(self, name):
                return getattr(self._inner, name)

        conn = connect(self.db_path)
        try:
            proxy = PgLikeConn(conn, "INSERT INTO workflow_events")
            event = self.engine._append_event(
                proxy,
                "wfi-pg-conflict",
                "instance_started",
                {"probe": "pg-rollback"},
            )
            self.assertEqual(event["seq"], 1)
            self.assertTrue(proxy.exploded, "首次 INSERT 按模拟撞唯一约束")
            self.assertGreaterEqual(proxy.rollback_count, 1, "PG abort 后必须 rollback 再重试")
            # rollback 后重试成功：事件真实落库（含提交）
            with conn:
                pass  # _append_event 内部 execute 已在 engine 的调用方事务里；这里验证行已在
            rows = conn.execute(
                "SELECT seq, event_type FROM workflow_events WHERE instance_id=?",
                ("wfi-pg-conflict",),
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["seq"], 1)
            # 二次追加（不触发冲突）：seq 正常递增
            second = self.engine._append_event(
                proxy, "wfi-pg-conflict", "node_started", {"node_id": "n1"}
            )
            self.assertEqual(second["seq"], 2)
        finally:
            conn.close()

    def test_pg_unique_conflict_definition_stream_same_path(self):
        """定义级事件流（instance_id=''）走同一 rollback+重试路径。"""
        import sqlite3

        class PgLikeConn:
            is_postgres = True

            def __init__(self, inner):
                self._inner = inner
                self.aborted = False
                self.rollback_count = 0
                self.exploded = False

            def execute(self, sql, args=()):
                if self.aborted:
                    raise sqlite3.OperationalError("模拟 PG：事务已 abort")
                if not self.exploded and "INSERT INTO workflow_events" in sql:
                    self.exploded = True
                    self.aborted = True
                    raise sqlite3.IntegrityError("模拟 PG：唯一约束冲突")
                return self._inner.execute(sql, args)

            def rollback(self):
                self.rollback_count += 1
                self.aborted = False
                self._inner.rollback()

            def __getattr__(self, name):
                return getattr(self._inner, name)

        conn = connect(self.db_path)
        try:
            proxy = PgLikeConn(conn)
            self.engine._append_definition_event(
                proxy, "wfd-pg-conflict", "definition_transition",
                {"from_status": "", "to_status": "draft", "dsl_version": 1,
                 "actor_id": MEMBER["id"], "diff": ""},
                actor=MEMBER["id"],
            )
            self.assertTrue(proxy.exploded)
            self.assertGreaterEqual(proxy.rollback_count, 1)
            row = conn.execute(
                "SELECT seq FROM workflow_events WHERE definition_id=? AND instance_id=''",
                ("wfd-pg-conflict",),
            ).fetchone()
            self.assertIsNotNone(row, "rollback 后重试的事件真实落库")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
