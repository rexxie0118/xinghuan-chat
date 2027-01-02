"""Workflow engine (task-workflow-bots.md 阶段一核心)：DSL 校验 / 拓扑执行 /
journal 前缀重放 / 挂起恢复 / 实例预算 / capability 注册 / 开关门禁。

全用 mock provider（FakeChat/FakeTools/FakeKernel/FakeBots/FakeSandbox），
不真调 LLM（P3 测试纪律）。挂起重放语义对齐评审报告三节 #1（tintinweb）。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import webchat.config as config_module
from webchat.db import connect, init_db
from webchat.workflow import (
    JournalEntry,
    NodeResult,
    WorkflowDisabledError,
    WorkflowEngine,
    WorkflowError,
    _delegated_segment,
    eval_expr,
    parse_dsl,
)


# ---------------------------------------------------------------- fakes


class FakeChat:
    """Counts calls; deterministic replies."""

    model = "fake-model"

    def __init__(self, reply="工作流步骤输出：OK"):
        self.reply = reply
        self.calls = 0
        self.prompts: list[str] = []

    def complete(self, system, prompt, *, max_tokens=1000, **_kw):
        self.calls += 1
        self.prompts.append(prompt)
        return self.reply


class FakeKB:
    def __init__(self, workflow_cfg=None):
        section = {"enabled": True}
        if workflow_cfg:
            section.update(workflow_cfg)
        self.cfg = {"workflow": section}


class FakeTools:
    # known：审批白名单校验视为已注册的工具全集（覆盖本文件历史用例引用的
    # 名称；新用例引用新工具时显式传 known=）。
    DEFAULT_KNOWN = frozenset(
        {"test.echo", "test.submit", "test.parse", "test.small", "test.large", "test.never"}
    )

    def __init__(self, fail=frozenset(), responses=None, *, known=None):
        self.fail = set(fail)
        self.responses = dict(responses or {})
        self.calls: list[tuple[str, dict]] = []
        self.known = set(known) if known is not None else set(self.DEFAULT_KNOWN)

    def list_tools(self):
        names = self.known | set(self.responses) | set(self.fail)
        return [SimpleNamespace(name=name) for name in sorted(names)]

    def call(self, name, arguments):
        self.calls.append((name, dict(arguments or {})))
        if name in self.fail:
            return SimpleNamespace(ok=False, is_error=True, content="工具执行失败", structured=None)
        content = self.responses.get(name, f"ok:{name}")
        return SimpleNamespace(ok=True, is_error=False, content=content, structured={"echo": arguments})


class FakeSandbox:
    name = "fake"

    def __init__(self, stdout="sandbox stdout ok"):
        self.stdout = stdout
        self.requests = []

    def run(self, request):
        self.requests.append(request)
        return SimpleNamespace(
            ran=True, exit_code=0, stdout=self.stdout, stderr="", reason="",
            command="", timed_out=False, artifacts=[{"name": "out.txt", "content": "x"}],
            duration_ms=1, runner="fake", run_id=request.run_id,
        )


class FakeKernel:
    def __init__(self, answer="bot 已完成该步骤并附引用"):
        self.answer = answer
        self.calls: list[dict] = []

    def run(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            answer=self.answer, citations=[{"title": "KB", "url": ""}], trace=[], meta={}
        )


class FakeBots:
    def __init__(self, bots):
        self._bots = dict(bots)

    def get(self, ref):
        return self._bots.get(ref)

    def find_by_name(self, name):
        for bot in self._bots.values():
            if bot.get("name") == name:
                return bot
        return None


class FlakyTools(FakeTools):
    """指定工具前 fail_times 次调用失败，之后恢复（模拟瞬态故障）。"""

    def __init__(self, fail_tool, fail_times, **kw):
        super().__init__(**kw)
        self._fail_tool = fail_tool
        self._fail_times = fail_times

    def call(self, name, arguments):
        self.calls.append((name, dict(arguments or {})))
        if name == self._fail_tool and self._fail_times > 0:
            self._fail_times -= 1
            return SimpleNamespace(ok=False, is_error=True, content="瞬态故障", structured=None)
        if name in self.fail:
            return SimpleNamespace(ok=False, is_error=True, content="工具执行失败", structured=None)
        content = self.responses.get(name, f"ok:{name}")
        return SimpleNamespace(ok=True, is_error=False, content=content, structured={"echo": arguments})


MANAGER = {"id": "mgr-1", "username": "mgr", "role": "manager", "department": "产品部"}
OTHER_MANAGER = {"id": "mgr-2", "username": "mgr2", "role": "manager", "department": "销售部"}
MEMBER = {"id": "u-1", "username": "alice", "role": "member", "department": "产品部"}
ADMIN = {"id": "adm-1", "username": "admin", "role": "admin", "department": "产品部"}


def settings(**extra):
    base = {"workflow_engine_enabled": True}
    base.update(extra)
    return SimpleNamespace(**base)


def demo_dsl() -> dict:
    """collect → gate → parse → total → check → submit（含八类中的六类）。"""
    return {
        "name": "expense-demo",
        "version": 1,
        "budget": {"max_llm_calls": 8},
        "idempotency_key": "",
        "nodes": [
            {"id": "collect", "type": "form_slot",
             "schema": {"invoice_no": "string", "amount": "decimal(2)"}},
            {"id": "gate", "type": "approval_gate", "approvers": "manager(scope)"},
            {"id": "parse", "type": "tool_step", "tool": "test.echo",
             "arguments": {"text": "发票 {collect.invoice_no}"}},
            {"id": "total", "type": "transform", "expr": "collect.amount * 2"},
            {"id": "check", "type": "llm_step", "prompt": "核对金额 {total} 与口述 {collect}"},
            {"id": "submit", "type": "tool_step", "tool": "test.submit", "irreversible": True},
        ],
        "edges": [
            {"from": "collect", "to": "gate"},
            {"from": "gate", "to": "parse"},
            {"from": "parse", "to": "total"},
            {"from": "total", "to": "check"},
            {"from": "check", "to": "submit"},
        ],
    }


class WorkflowTest(unittest.TestCase):
    _name_seq = 0

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="workflow-test-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self.chat = FakeChat()
        self.tools = FakeTools()
        self.kernel = FakeKernel()
        self.bots = FakeBots({})
        self.sandbox = FakeSandbox()
        self.progress: list[str] = []
        self.escalations: list[dict] = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------- helpers

    def engine(self, *, workflow_cfg=None, user=MEMBER, dispatcher=None, **settings_kw):
        return WorkflowEngine(
            self.db_path,
            settings=settings(**settings_kw),
            kb=FakeKB(workflow_cfg),
            chat=self.chat,
            tools=self.tools,
            kernel=self.kernel,
            bots=self.bots,
            sandbox=self.sandbox,
            progress_poster=lambda instance, message: self.progress.append(message),
            escalation_handler=lambda instance, event: self.escalations.append(event),
            bot_step_dispatcher=dispatcher,
        )

    def seed_user(self, user=MEMBER):
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO users(id, username, display_name, password_hash,"
                    " department, role, created_at) VALUES(?,?,?,?,?,?,?)",
                    (user["id"], user["username"], user["username"], "x",
                     user["department"], user["role"], "2027-01-01T00:00:00"),
                )
        finally:
            conn.close()

    def approved_definition(self, engine, dsl=None, *, owner=MEMBER, eval_scenarios=None):
        dsl = dict(dsl or demo_dsl())
        # name+version 在库层唯一（版本纪律）：多定义共存时各自命名。
        WorkflowTest._name_seq += 1
        dsl["name"] = f"{dsl['name']}-{WorkflowTest._name_seq}"
        definition = engine.create_definition(
            owner, dsl, eval_scenarios=eval_scenarios
        )
        engine.approve_definition(definition["id"], owner)
        return engine.get_definition(definition["id"])

    def run_to_completion(self, engine, definition, *, amount="300.00", user=MEMBER):
        """collect → slot_fill → gate → approve → submit 的全流程。"""
        summary = engine.start_instance(definition["id"], user=user)
        instance_id = summary["instance_id"]
        if summary["status"] == "suspended" and summary["suspend_reason"] == "form_slot_pending":
            summary = engine.resume(instance_id, {
                "type": "slot_fill", "node_id": "collect",
                "values": {"invoice_no": "INV-001", "amount": amount},
            })
        if summary["status"] == "suspended" and summary["suspend_reason"] == "approval_pending":
            summary = engine.resume(instance_id, {
                "type": "approval", "node_id": "gate", "decision": "approved",
                "actor": MANAGER,
            })
        return instance_id, summary

    def simulate_crash(self, instance_id):
        """进程死亡模拟：实例状态丢失、journal 完整保留（P9 恢复前提）。"""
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

    # --------------------------------------------------------- DSL 校验

    def test_dsl_validation_rejects_common_errors(self):
        engine = self.engine()
        cases = [
            ({"nodes": []}, "name"),
            ({"name": "x", "nodes": [{"id": "a", "type": "nope"}]}, "未注册"),
            ({"name": "x", "nodes": [{"id": "a", "type": "transform", "expr": "1"},
                                       {"id": "a", "type": "transform", "expr": "2"}]},
             "id 重复"),
            ({"name": "x", "nodes": [{"id": "a", "type": "condition",
                                      "branches": [{"when": "1<2", "to": "ghost"}]}]},
             "不是已声明节点"),
            ({"name": "x", "nodes": [{"id": "a", "type": "transform", "expr": "1"}],
              "edges": [{"from": "a", "to": "a"}]}, "自环"),
            ({"name": "x", "version": 0, "nodes": [{"id": "a", "type": "transform", "expr": "1"}]},
             "version"),
            ({"name": "x", "nodes": [{"id": "a", "type": "transform", "expr": "1"}],
              "budget": {"max_llm_calls": -1}}, "max_llm_calls"),
        ]
        for dsl, needle in cases:
            with self.assertRaises(WorkflowError) as ctx:
                parse_dsl(dsl)
            self.assertIn(needle, str(ctx.exception), f"{dsl} 应报 {needle}")
        # 合法 DSL 解析通过。
        spec = parse_dsl(demo_dsl())
        self.assertEqual(len(spec.nodes), 6)
        self.assertEqual(spec.start_ids, ["collect"])

    def test_cycle_is_rejected_at_compile_time(self):
        dsl = {
            "name": "cyclic",
            "nodes": [
                {"id": "a", "type": "transform", "expr": "1"},
                {"id": "b", "type": "transform", "expr": "2"},
            ],
            "edges": [{"from": "a", "to": "b"}, {"from": "b", "to": "a"}],
        }
        with self.assertRaises(WorkflowError) as ctx:
            parse_dsl(dsl)
        self.assertIn("环", str(ctx.exception))

    def test_irreversible_node_requires_approval_gate_ancestor(self):
        dsl = {
            "name": "no-gate",
            "nodes": [
                {"id": "a", "type": "tool_step", "tool": "t.submit", "irreversible": True},
            ],
        }
        with self.assertRaises(WorkflowError) as ctx:
            parse_dsl(dsl)
        self.assertIn("approval_gate 前置", str(ctx.exception))

    def test_unknown_expression_construct_is_rejected(self):
        with self.assertRaises(WorkflowError):
            parse_dsl({"name": "x", "nodes": [
                {"id": "a", "type": "transform", "expr": "eval('1+1')"}]})
        with self.assertRaises(WorkflowError):
            parse_dsl({"name": "x", "nodes": [
                {"id": "a", "type": "transform", "expr": "danger(1)"}]})

    # ------------------------------------------------------- 拓扑执行

    def test_linear_topology_execution_and_output_chaining(self):
        self.seed_user()
        engine = self.engine()
        dsl = {
            "name": "linear",
            "nodes": [
                {"id": "collect", "type": "form_slot",
                 "schema": {"invoice_no": "string", "amount": "decimal(2)"}},
                {"id": "parse", "type": "tool_step", "tool": "test.echo",
                 "arguments": {"text": "发票 {collect.invoice_no}"}},
                {"id": "total", "type": "transform", "expr": "collect.amount + 0.1 + 0.2"},
                {"id": "check", "type": "llm_step", "prompt": "核对 {total}"},
                {"id": "submit", "type": "tool_step", "tool": "test.submit"},
            ],
            "edges": [
                {"from": "collect", "to": "parse"},
                {"from": "parse", "to": "total"},
                {"from": "total", "to": "check"},
                {"from": "check", "to": "submit"},
            ],
        }
        definition = self.approved_definition(engine, dsl)
        instance_id, summary = self.run_to_completion(engine, definition, amount="0.10")
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["done_nodes"], 5)
        self.assertEqual(self.chat.calls, 1)
        self.assertEqual([name for name, _ in self.tools.calls], ["test.echo", "test.submit"])
        # 槽位渲染进工具参数。
        self.assertEqual(self.tools.calls[0][1]["text"], "发票 INV-001")
        # transform：Decimal 精确（0.10 + 0.1 + 0.2 == 0.4，无浮点误差）。
        journal = engine.list_journal(instance_id)
        outputs = {entry.node_id: entry.output for entry in journal}
        self.assertEqual(Decimalish(outputs["total"]), "0.40")
        self.assertEqual(outputs["collect"], {"invoice_no": "INV-001", "amount": "0.10"})
        # journal 顺序 = 拓扑执行序，位置连续。
        self.assertEqual([e.node_id for e in journal], ["collect", "parse", "total", "check", "submit"])
        self.assertEqual([e.position for e in journal], [1, 2, 3, 4, 5])
        self.assertTrue(all(e.status == "done" for e in journal))
        # 事件真相层（P5）：instance_started → node_started/output… → completed。
        types = [e["event_type"] for e in engine.list_events(instance_id)]
        self.assertEqual(types[0], "instance_started")
        self.assertEqual(types[-1], "instance_completed")
        self.assertIn("node_output", types)

    # ------------------------------------------------- journal 前缀重放

    def test_journal_replay_is_idempotent_after_crash(self):
        self.seed_user()
        engine = self.engine()
        definition = self.approved_definition(engine)
        instance_id, summary = self.run_to_completion(engine, definition)
        self.assertEqual(summary["status"], "completed")
        chat_calls = self.chat.calls
        tool_calls = len(self.tools.calls)
        journal_len = len(engine.list_journal(instance_id))

        # 模拟崩溃：实例状态丢失，journal 完整；重入必须全部从 journal 复用。
        self.simulate_crash(instance_id)
        summary = engine.run(instance_id)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(self.chat.calls, chat_calls, "重放不得再调 LLM")
        self.assertEqual(len(self.tools.calls), tool_calls, "重放不得再调工具")
        self.assertEqual(len(engine.list_journal(instance_id)), journal_len, "重放不追加 journal")
        # 完成后再次 run 幂等。
        self.assertEqual(engine.run(instance_id)["status"], "completed")

    def test_failed_step_never_replayed_as_success_and_retry_works(self):
        self.seed_user()
        dsl = demo_dsl()
        # 去掉 form_slot/gate，聚焦失败步：parse → check → submit。
        dsl["nodes"] = [
            {"id": "parse", "type": "tool_step", "tool": "test.parse"},
            {"id": "check", "type": "llm_step", "prompt": "核对 {parse}"},
            {"id": "submit", "type": "tool_step", "tool": "test.submit"},
        ]
        dsl["edges"] = [
            {"from": "parse", "to": "check"},
            {"from": "check", "to": "submit"},
        ]
        self.tools.fail = {"test.submit"}
        engine = self.engine()
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        self.assertEqual(summary["status"], "failed")
        journal = engine.list_journal(instance_id)
        self.assertEqual([e.status for e in journal], ["done", "done", "failed"])
        events = engine.list_events(instance_id)
        self.assertIn("node_failed", [e["event_type"] for e in events])

        # 修复工具后 retry：上游 done 步不重跑（journal 复用），失败步真实重执行。
        self.tools.fail = set()
        summary = engine.resume(instance_id, {"type": "retry"})
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(self.chat.calls, 1, "上游 llm 步不得重跑")
        self.assertEqual(len(self.tools.calls), 3)  # parse + submit失败 + submit成功
        journal = engine.list_journal(instance_id)
        self.assertEqual(journal[2].status, "failed", "失败条目保持失败语义（P5 append-only）")
        self.assertEqual(journal[3].status, "done")
        self.assertEqual(journal[3].node_id, "submit")

        # 再模拟崩溃重入：全部复用（含重试后的成功条目），零新调用。
        chat_calls, tool_calls = self.chat.calls, len(self.tools.calls)
        self.simulate_crash(instance_id)
        self.assertEqual(engine.run(instance_id)["status"], "completed")
        self.assertEqual(self.chat.calls, chat_calls)
        self.assertEqual(len(self.tools.calls), tool_calls)

    def test_journal_prefix_mismatch_stops_replay(self):
        """槽位值变化 → 第一步 input_hash 不匹配 → 其后全部真实执行。"""
        self.seed_user()
        engine = self.engine()
        definition = self.approved_definition(engine)
        instance_id, summary = self.run_to_completion(engine, definition, amount="300.00")
        self.assertEqual(summary["status"], "completed")
        chat_calls = self.chat.calls
        journal_len = len(engine.list_journal(instance_id))

        self.simulate_crash(instance_id)
        # 同一实例补填不同槽位值：collect 的 input_hash 变化，前缀失配。
        summary = engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect",
            "values": {"invoice_no": "INV-002", "amount": "999.00"},
        })
        self.assertEqual(summary["status"], "completed")
        self.assertGreater(self.chat.calls, chat_calls, "失配之后的 llm 步必须真实执行")
        # 不可逆 submit 节点写前哨兵占两个条目（started+done），其余四步各一个。
        self.assertEqual(
            len(engine.list_journal(instance_id)), journal_len + 7,
            "全部六步重新入 journal（submit 含写前哨兵两条；旧条目保留，P5）",
        )

    # ------------------------------------------------ approval_gate 挂起恢复

    def test_approval_gate_suspend_then_event_resume(self):
        self.seed_user()
        engine = self.engine()
        definition = self.approved_definition(engine)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        self.assertEqual(summary["status"], "suspended")
        self.assertEqual(summary["suspend_reason"], "form_slot_pending")

        summary = engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect",
            "values": {"invoice_no": "INV-001", "amount": "300.00"},
        })
        self.assertEqual(summary["status"], "suspended")
        self.assertEqual(summary["suspend_reason"], "approval_pending")
        self.assertEqual(summary["current_node_id"], "gate")
        events = engine.list_events(instance_id)
        requested = [e for e in events if e["event_type"] == "approval_requested"]
        self.assertEqual(len(requested), 1, "审批请求只写一次")
        self.assertEqual(requested[0]["payload"]["approvers"], "manager(scope)")
        self.assertEqual(requested[0]["payload"]["department"], "产品部")
        self.assertIn("input_hash", requested[0]["payload"])

        # 无权限的审批人被拒（manager(scope) = 本部门 manager）。
        with self.assertRaises(WorkflowError) as ctx:
            engine.resume(instance_id, {
                "type": "approval", "node_id": "gate", "decision": "approved",
                "actor": OTHER_MANAGER,
            })
        self.assertIn("没有权限", str(ctx.exception))
        with self.assertRaises(WorkflowError):
            engine.resume(instance_id, {
                "type": "approval", "node_id": "gate", "decision": "approved",
                "actor": MEMBER,
            })

        tool_calls_before = len(self.tools.calls)
        summary = engine.resume(instance_id, {
            "type": "approval", "node_id": "gate", "decision": "approved",
            "actor": MANAGER,
        })
        self.assertEqual(summary["status"], "completed")
        events = engine.list_events(instance_id)
        decided = [e for e in events if e["event_type"] == "approval_decided"]
        self.assertEqual(decided[0]["payload"]["decision"], "approved")
        self.assertEqual(decided[0]["actor"], MANAGER["id"])
        # 上游 collect 不重跑：只有 parse/submit 两个工具调用。
        self.assertEqual(len(self.tools.calls) - tool_calls_before, 2)
        self.assertEqual(self.chat.calls, 1)

    def test_approval_rejection_fails_instance(self):
        self.seed_user()
        engine = self.engine()
        definition = self.approved_definition(engine)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect",
            "values": {"invoice_no": "INV-001", "amount": "300.00"},
        })
        summary = engine.resume(instance_id, {
            "type": "approval", "node_id": "gate", "decision": "rejected",
            "actor": MANAGER, "reason": "金额超标",
        })
        self.assertEqual(summary["status"], "failed")
        events = engine.list_events(instance_id)
        failed = [e for e in events if e["event_type"] == "node_failed"]
        self.assertIn("金额超标", failed[0]["payload"]["error"])
        self.assertIn("审批被拒绝", failed[0]["payload"]["error"])

    def test_pending_approvals_visibility_and_permission(self):
        """审批 UI 数据源：只列挂起在 approval_pending 的实例卡点；可见性 =
        发起人/admin/当前卡点审批人（按事件快照 scope 分级，与 can_approve 同源）；
        can_approve 规则零变化；驳回后不再列出。"""
        self.seed_user()
        self.seed_user(MANAGER)
        self.seed_user(OTHER_MANAGER)
        engine = self.engine()
        definition = self.approved_definition(engine)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect",
            "values": {"invoice_no": "INV-002", "amount": "1200.00"},
        })
        instance = engine.get_instance(instance_id)
        # 发起人可见，但 manager(scope) 卡点成员不可批；本部门 manager 可见可批
        own = engine.pending_approvals(MEMBER)
        self.assertEqual(len(own), 1)
        self.assertEqual(own[0]["instance_id"], instance_id)
        self.assertEqual(own[0]["node_id"], "gate")
        self.assertEqual(own[0]["definition_name"], definition["name"])
        self.assertFalse(own[0]["can_approve"])
        mgr_view = engine.pending_approvals(MANAGER)
        self.assertEqual(len(mgr_view), 1, "非发起人本部门 manager 作为审批人可见")
        self.assertEqual(mgr_view[0]["instance_id"], instance_id)
        self.assertTrue(mgr_view[0]["can_approve"])
        self.assertEqual(engine.pending_approvals(OTHER_MANAGER), [], "他部门 manager 不可见")
        admin_view = engine.pending_approvals(ADMIN)
        self.assertEqual(len(admin_view), 1)
        self.assertTrue(admin_view[0]["can_approve"], "admin 可批任意卡点")
        # 实例详情/事件可见面与 pending_approvals 一致
        self.assertTrue(engine.can_view_instance(instance, MEMBER))
        self.assertTrue(engine.can_view_instance(instance, MANAGER))
        self.assertTrue(engine.can_view_instance(instance, ADMIN))
        self.assertFalse(engine.can_view_instance(instance, OTHER_MANAGER))
        # can_approve 规则零变化（审批人权限面不放开）
        conn = engine._conn()
        try:
            requirement = engine._pending_requirements(conn, instance_id)[0]
        finally:
            conn.close()
        self.assertTrue(engine._can_approve_event(requirement, MANAGER))
        self.assertFalse(engine._can_approve_event(requirement, OTHER_MANAGER))
        self.assertFalse(engine._can_approve_event(requirement, MEMBER))
        self.assertTrue(engine._can_approve_event(requirement, ADMIN))
        # 驳回后卡点与实例可见面消失
        engine.resume(instance_id, {
            "type": "approval", "node_id": "gate", "decision": "rejected",
            "actor": MANAGER, "reason": "超标",
        })
        self.assertEqual(engine.pending_approvals(ADMIN), [])
        self.assertFalse(engine.can_view_instance(engine.get_instance(instance_id), MANAGER))

    def test_approver_visibility_follows_event_snapshot(self):
        """可见面与 can_approve 同源按事件快照 scope 分级：admin-only 卡点对 manager
        不可见，非审批挂起态也不对 manager 开放。"""
        self.seed_user()
        self.seed_user(MANAGER)
        engine = self.engine()
        dsl = demo_dsl()
        dsl["nodes"][1] = {"id": "gate", "type": "approval_gate", "approvers": "admin"}
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        self.assertFalse(engine.can_view_instance(engine.get_instance(instance_id), MANAGER))
        engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect",
            "values": {"invoice_no": "INV-009", "amount": "900.00"},
        })
        instance = engine.get_instance(instance_id)
        self.assertEqual(len(engine.pending_approvals(MEMBER)), 1)
        self.assertEqual(engine.pending_approvals(MANAGER), [], "admin-only 卡点 manager 非审批人")
        self.assertEqual(len(engine.pending_approvals(ADMIN)), 1)
        self.assertTrue(engine.can_view_instance(instance, ADMIN))
        self.assertFalse(engine.can_view_instance(instance, MANAGER))
        with self.assertRaises(WorkflowError):
            engine.resume(instance_id, {
                "type": "approval", "node_id": "gate", "decision": "approved",
                "actor": MANAGER,
            })

    def test_pending_approvals_requires_enabled(self):
        engine = self.engine(workflow_engine_enabled=False)
        with self.assertRaises(WorkflowDisabledError):
            engine.pending_approvals(ADMIN)

    # ------------------------------------------------------ form_slot

    def test_form_slot_pending_and_decimal_coercion(self):
        self.seed_user()
        engine = self.engine()
        definition = self.approved_definition(engine)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        self.assertEqual(summary["suspend_reason"], "form_slot_pending")

        # 部分补齐：仍缺 invoice_no（挂起详情回显缺槽位清单）。
        summary = engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect", "values": {"amount": "123.456"},
        })
        self.assertEqual(summary["suspend_reason"], "form_slot_pending")
        self.assertIn("invoice_no", json.dumps(summary.get("suspend_detail", {}), ensure_ascii=False))
        # 金额按 decimal(2) 量化（ROUND_HALF_UP）。
        summary = engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect", "values": {"invoice_no": "INV-9"},
        })
        self.assertNotEqual(summary["suspend_reason"], "form_slot_pending")
        journal = engine.list_journal(instance_id)
        collect = [e for e in journal if e.node_id == "collect"][0]
        self.assertEqual(collect.output, {"invoice_no": "INV-9", "amount": "123.46"})

    # ------------------------------------------------------ condition

    def test_condition_routes_and_prunes_branches(self):
        self.seed_user()
        for amount, taken, skipped_node in (
            ("300.00", "small", "large"),
            ("800.00", "large", "small"),
        ):
            engine = self.engine()
            self.tools.calls = []  # 每轮独立计数，避免跨实例串扰
            dsl = {
                "name": "routing",
                "nodes": [
                    {"id": "collect", "type": "form_slot", "schema": {"amount": "decimal(2)"}},
                    {"id": "total", "type": "transform", "expr": "collect.amount + 0"},
                    {"id": "route", "type": "condition", "branches": [
                        {"when": "total < 500", "to": "small"},
                        {"when": "total >= 500", "to": "large"},
                    ]},
                    {"id": "small", "type": "tool_step", "tool": "test.small"},
                    {"id": "large", "type": "tool_step", "tool": "test.large"},
                    {"id": "submit", "type": "tool_step", "tool": "test.submit"},
                ],
                "edges": [
                    {"from": "collect", "to": "total"},
                    {"from": "total", "to": "route"},
                    {"from": "small", "to": "submit"},
                    {"from": "large", "to": "submit"},
                ],
            }
            definition = self.approved_definition(engine, dsl)
            summary = engine.start_instance(definition["id"], user=MEMBER)
            instance_id = summary["instance_id"]
            summary = engine.resume(instance_id, {
                "type": "slot_fill", "node_id": "collect", "values": {"amount": amount},
            })
            self.assertEqual(summary["status"], "completed", f"amount={amount}")
            self.assertEqual(summary["node_states"][taken], "done")
            self.assertEqual(summary["node_states"][skipped_node], "skipped")
            self.assertEqual(summary["node_states"]["submit"], "done", "汇聚点沿运行分支前进")
            tools_called = {name for name, _ in self.tools.calls}
            self.assertNotIn(f"test.{skipped_node}", tools_called)

    def test_condition_no_match_falls_through_edges(self):
        self.seed_user()
        engine = self.engine()
        dsl = {
            "name": "fallthrough",
            "nodes": [
                {"id": "a", "type": "transform", "expr": "1"},
                {"id": "route", "type": "condition", "branches": [
                    {"when": "a > 100", "to": "never"},
                ]},
                {"id": "never", "type": "tool_step", "tool": "test.never"},
                {"id": "b", "type": "tool_step", "tool": "test.echo"},
            ],
            "edges": [
                {"from": "a", "to": "route"},
                {"from": "route", "to": "b"},
                {"from": "never", "to": "b"},
            ],
        }
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["node_states"]["never"], "skipped")
        self.assertEqual(summary["node_states"]["b"], "done")

    # ------------------------------------------------------ transform

    def test_transform_decimal_semantics(self):
        cases = [
            ("0.1 + 0.2", "0.3"),
            ("sum(items)", "0.6"),  # ['0.1', '0.2', '0.3']
            ("round(2.675, 2)", "2.68"),
            ("2 * 3", "6"),
            ("10 / 4", "2.5"),
        ]
        variables = {"items": ["0.1", "0.2", "0.3"]}
        from decimal import Decimal
        for expr, expected in cases:
            self.assertEqual(str(eval_expr(expr, variables)), expected, expr)
        with self.assertRaises(Exception):
            eval_expr("1 / 0", {})
        with self.assertRaises(Exception):
            eval_expr("hack()", {})
        with self.assertRaises(Exception):
            eval_expr("unknown_var + 1", {})

    # -------------------------------------------------------- bot_step

    def test_bot_step_uses_bot_persona_scope_and_provenance(self):
        self.seed_user()
        self.bots._bots["bot-fin"] = {
            "id": "bot-fin", "name": "finance-assistant", "persona": "你是财务专员",
            "scope": "department", "scope_id": "财务部", "status": "active", "enabled": 1,
        }
        engine = self.engine()
        dsl = {
            "name": "botflow",
            "nodes": [
                {"id": "collect", "type": "form_slot", "schema": {"invoice_no": "string"}},
                {"id": "ask", "type": "bot_step", "bot": "bot-fin",
                 "prompt": "汇总发票 {collect.invoice_no}", "capability": "erp.payment"},
                {"id": "done", "type": "tool_step", "tool": "test.echo"},
            ],
            "edges": [
                {"from": "collect", "to": "ask"},
                {"from": "ask", "to": "done"},
            ],
        }
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        summary = engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect", "values": {"invoice_no": "INV-7"},
        })
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(len(self.kernel.calls), 1)
        kwargs = self.kernel.calls[0]
        self.assertEqual(kwargs["persona"], "你是财务专员")
        self.assertEqual(kwargs["bot_id"], "bot-fin")
        self.assertIn("INV-7", kwargs["question"])
        self.assertEqual(kwargs["user"]["id"], "bot:bot-fin", "权限不继承：以 bot 身份执行")
        self.assertEqual(kwargs["user"]["department"], "财务部")
        journal = engine.list_journal(instance_id)
        ask = [e for e in journal if e.node_id == "ask"][0]
        provenance = ask.output["provenance"]
        self.assertEqual(provenance["bot_id"], "bot-fin")
        self.assertEqual(provenance["node_id"], "ask")
        self.assertEqual(len(provenance["input_hash"]), 8)
        self.assertEqual(provenance["bot_scope"], {"scope": "department", "scope_id": "财务部"})
        self.assertEqual(provenance["capability"], "erp.payment")
        # bot_step 花销计入实例预算（P8）。
        usage = engine.get_instance(instance_id)["usage"]
        self.assertGreaterEqual(usage["llm_calls"], 1)

    def test_bot_step_fails_when_bot_missing_or_inactive(self):
        self.seed_user()
        engine = self.engine()
        dsl = {
            "name": "botmissing",
            "nodes": [{"id": "ask", "type": "bot_step", "bot": "ghost"}],
        }
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["status"], "failed")
        self.assertIn(
            "不存在",
            json.dumps(
                engine.list_journal(summary["instance_id"])[0].output, ensure_ascii=False
            ),
        )

    # ------------------------------------------ bot_step 平台队列（第二跑）

    def _seed_finance_bot(self) -> None:
        self.seed_user()
        self.bots._bots["bot-fin"] = {
            "id": "bot-fin", "name": "finance-assistant", "persona": "你是财务专员",
            "scope": "department", "scope_id": "财务部", "status": "active", "enabled": 1,
        }

    def _bot_flow_dsl(self, name: str) -> dict:
        return {
            "name": name,
            "nodes": [
                {"id": "collect", "type": "form_slot", "schema": {"invoice_no": "string"}},
                {"id": "ask", "type": "bot_step", "bot": "bot-fin",
                 "prompt": "汇总发票 {collect.invoice_no}", "capability": "erp.payment"},
                {"id": "done", "type": "tool_step", "tool": "test.echo"},
            ],
            "edges": [
                {"from": "collect", "to": "ask"},
                {"from": "ask", "to": "done"},
            ],
        }

    @staticmethod
    def _capturing_dispatcher():
        dispatches: list[tuple[str, dict]] = []

        def _dispatch(kind: str, payload: dict) -> None:
            dispatches.append((kind, dict(payload)))

        return _dispatch, dispatches

    def test_bot_step_queue_dispatch_evidence_and_collect(self):
        """bot_step 接平台 worker 队列：派发事件携带原始事实证据，实例挂起
        bot_wait；worker 执行端写 bot_step_result 事件回填，重入队后完成。"""
        dispatch, dispatches = self._capturing_dispatcher()
        self._seed_finance_bot()
        engine = self.engine(dispatcher=dispatch)
        definition = self.approved_definition(engine, self._bot_flow_dsl("botqueue"))
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        summary = engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect", "values": {"invoice_no": "INV-9"},
        })
        self.assertEqual(summary["status"], "suspended")
        self.assertEqual(summary["suspend_reason"], "bot_wait")
        self.assertEqual(summary["current_node_id"], "ask")
        # 派发任务载荷（workflow_bot_step）
        bot_jobs = [p for kind, p in dispatches if kind == "workflow_bot_step"]
        self.assertEqual(len(bot_jobs), 1)
        job_payload = bot_jobs[0]
        self.assertEqual(job_payload["instance_id"], instance_id)
        self.assertEqual(job_payload["node_id"], "ask")
        self.assertEqual(job_payload["user_id"], MEMBER["id"])
        self.assertTrue(job_payload["input_hash"])
        # 派发事件（真相层）携带原始事实证据：上游产物 + 渲染后 question，不做有损总结
        events = engine.list_events(instance_id)
        dispatched = [e for e in events if e["event_type"] == "bot_step_dispatched"]
        self.assertEqual(len(dispatched), 1)
        payload = dispatched[0]["payload"]
        self.assertEqual(payload["bot_id"], "bot-fin")
        self.assertEqual(payload["question"], "汇总发票 INV-9")
        self.assertEqual(payload["input_hash"], job_payload["input_hash"])
        self.assertEqual(payload["evidence"]["slots"], {"invoice_no": "INV-9"})
        self.assertEqual(payload["capability"], "erp.payment")
        self.assertEqual(
            payload["bot_scope"], {"scope": "department", "scope_id": "财务部"}
        )
        # worker 执行端：幂等 + 事件回填 + 重入队 workflow_run
        result_hash = job_payload["input_hash"]
        engine.execute_bot_step(instance_id, "ask", result_hash)
        engine.execute_bot_step(instance_id, "ask", result_hash)
        self.assertEqual(len(self.kernel.calls), 1, "同 input_hash 重投递不重复调 bot（P9）")
        kwargs = self.kernel.calls[0]
        self.assertEqual(kwargs["persona"], "你是财务专员")
        self.assertEqual(kwargs["user"]["id"], "bot:bot-fin")
        self.assertEqual(kwargs["user"]["department"], "财务部")
        run_jobs = [p for kind, p in dispatches if kind == "workflow_run"]
        self.assertGreaterEqual(
            len(run_jobs), 1, "bot 步完成后重入队 workflow_run（重复重入队无害，P9 幂等）"
        )
        self.assertTrue(all(p["instance_id"] == instance_id for p in run_jobs))
        result_events = [
            e for e in engine.list_events(instance_id) if e["event_type"] == "bot_step_result"
        ]
        self.assertEqual(len(result_events), 1)
        self.assertEqual(result_events[0]["payload"]["answer"], "bot 已完成该步骤并附引用")
        self.assertEqual(result_events[0]["payload"]["usage"]["llm_calls"], 1)
        # 引擎续跑：凭事件回收产物
        final = engine.run(instance_id)
        self.assertEqual(final["status"], "completed")
        journal = engine.list_journal(instance_id)
        ask_entry = [e for e in journal if e.node_id == "ask"][0]
        self.assertEqual(ask_entry.output["answer"], "bot 已完成该步骤并附引用")
        provenance = ask_entry.output["provenance"]
        self.assertEqual(provenance["bot_id"], "bot-fin")
        self.assertEqual(provenance["input_hash"], result_hash[:8])
        # 记账（P8）：bot 步花销计入实例预算 + 按 bot 分账
        usage = engine.get_instance(instance_id)["usage"]
        self.assertEqual(usage["llm_calls"], 1)
        self.assertEqual(usage["by_bot"]["bot-fin"]["llm_calls"], 1)
        self.assertEqual(usage["by_node"]["ask"]["llm_calls"], 1)
        self.assertEqual(usage["steps"][0]["bot_id"], "bot-fin")

    def test_bot_step_run_redispatches_lost_bot_job(self):
        """挂起 bot_wait 的实例再次触达 run() 时重派发（任务丢失的死锁兑底），
        派发事件不重复，未执行前不产生 bot 调用。"""
        dispatch, dispatches = self._capturing_dispatcher()
        self._seed_finance_bot()
        engine = self.engine(dispatcher=dispatch)
        dsl = self._bot_flow_dsl("botredispatch")
        dsl["nodes"] = [n for n in dsl["nodes"] if n["id"] != "collect"]
        dsl["edges"] = [{"from": "ask", "to": "done"}]
        dsl["nodes"][0]["prompt"] = "直接汇总"
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["suspend_reason"], "bot_wait")
        instance_id = summary["instance_id"]
        self.assertEqual(len(self.kernel.calls), 0)
        # run() 重入：重派发任务，事件不重复
        again = engine.run(instance_id)
        self.assertEqual(again["suspend_reason"], "bot_wait")
        bot_jobs = [p for kind, p in dispatches if kind == "workflow_bot_step"]
        self.assertEqual(len(bot_jobs), 2, "重派发任务（兑底丢失的 job）")
        dispatched = [
            e for e in engine.list_events(instance_id)
            if e["event_type"] == "bot_step_dispatched"
        ]
        self.assertEqual(len(dispatched), 1, "同 input_hash 派发事件幂等")
        # 补上执行端后完成
        engine.execute_bot_step(instance_id, "ask", dispatched[0]["payload"]["input_hash"])
        final = engine.run(instance_id)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(len(self.kernel.calls), 1)

    def test_bot_step_execute_rejects_blind_and_terminal_instances(self):
        """执行端拒绝盲执行（无匹配派发事件）与终态实例（晚到任务不烧 token）。"""
        dispatch, _ = self._capturing_dispatcher()
        self._seed_finance_bot()
        engine = self.engine(dispatcher=dispatch)
        dsl = self._bot_flow_dsl("botguard")
        dsl["nodes"] = [n for n in dsl["nodes"] if n["id"] != "collect"]
        dsl["edges"] = [{"from": "ask", "to": "done"}]
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        with self.assertRaises(WorkflowError):
            engine.execute_bot_step(instance_id, "ask", "deadbeef" * 8)
        self.assertEqual(len(self.kernel.calls), 0)
        # 取消后晚到的任务：直接返回，不执行
        engine.cancel_instance(instance_id, MEMBER, "不需要了")
        fresh = engine.get_instance(instance_id)
        cancelled = engine.execute_bot_step(
            instance_id, "ask", fresh["scope_snapshot"] and "deadbeef" * 8
        )
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(len(self.kernel.calls), 0)

    # ---------------------------------------------------- 多 bot 协作（第二跑）

    def test_multi_bot_relay_persona_memory_and_raw_fact_pass_through(self):
        """一个实例内多个常驻 bot 按流程接力：

        - persona/记忆归属不串：每步以自己的 bot persona/bot_id 执行；工作流
          步骤不写任何 bot 的跨会话现场（记忆归属清晰）；
        - 证据传递（8e5f859）：下游 bot 的 prompt 内嵌上游产物原文（raw-fact
          直传，不做有损总结）；provenance 各归各的 bot。
        """
        self.seed_user()
        self.bots._bots["bot-a"] = {
            "id": "bot-a", "name": "analyst", "persona": "你是资料分析专员 A",
            "scope": "personal", "scope_id": "", "status": "active", "enabled": 1,
        }
        self.bots._bots["bot-b"] = {
            "id": "bot-b", "name": "finance-b", "persona": "你是财务专员 B",
            "scope": "department", "scope_id": "财务部", "status": "active", "enabled": 1,
        }
        kernel = FakeKernel(answer="接力产物")
        state_writes: list[tuple[str, dict]] = []

        class StatefulBots(FakeBots):
            def set_state(self, bot_id, state):  # 记忆归属探针：工作流不应触达
                state_writes.append((bot_id, dict(state)))

        bots = StatefulBots(self.bots._bots)
        engine = WorkflowEngine(
            self.db_path,
            settings=settings(),
            kb=FakeKB(),
            chat=self.chat,
            tools=self.tools,
            kernel=kernel,
            bots=bots,
            sandbox=self.sandbox,
            progress_poster=lambda instance, message: self.progress.append(message),
        )
        # 收集：A 汇总 → B 基于 A 的原文产物接力复核
        dsl = {
            "name": "relay",
            "nodes": [
                {"id": "collect", "type": "form_slot", "schema": {"invoice_no": "string"}},
                {"id": "summarize", "type": "bot_step", "bot": "bot-a",
                 "prompt": "分析发票 {collect.invoice_no}"},
                {"id": "verify", "type": "bot_step", "bot": "bot-b",
                 "prompt": "基于上游原文「{summarize.answer}」复核"},
                {"id": "done", "type": "tool_step", "tool": "test.echo"},
            ],
            "edges": [
                {"from": "collect", "to": "summarize"},
                {"from": "summarize", "to": "verify"},
                {"from": "verify", "to": "done"},
            ],
        }
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        summary = engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect", "values": {"invoice_no": "INV-X"},
        })
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(len(kernel.calls), 2)
        # persona / 身份归属不串
        first, second = kernel.calls
        self.assertEqual((first["persona"], first["bot_id"]), ("你是资料分析专员 A", "bot-a"))
        self.assertEqual((second["persona"], second["bot_id"]), ("你是财务专员 B", "bot-b"))
        # raw-fact 直传：B 的 prompt 内嵌 A 的产物原文（FakeKernel 的 answer），
        # 而非有损摘要
        self.assertIn("INV-X", first["question"])
        self.assertIn("接力产物", second["question"])
        # 记忆归属：工作流步骤不写任何 bot 现场
        self.assertEqual(state_writes, [], "bot_step 不触碰 bot 跨会话状态（记忆归属清晰）")
        # provenance 各归各 bot
        journal = engine.list_journal(instance_id)
        provenance = {
            e.node_id: e.output["provenance"] for e in journal
            if e.node_id in {"summarize", "verify"}
        }
        self.assertEqual(provenance["summarize"]["bot_id"], "bot-a")
        self.assertEqual(provenance["verify"]["bot_id"], "bot-b")
        # 实例快照分 bot 冻结 scope
        snapshot_bots = engine.get_instance(instance_id)["scope_snapshot"]["bots"]
        self.assertEqual(snapshot_bots["summarize"]["scope"], "personal")
        self.assertEqual(snapshot_bots["verify"]["scope"], "department")
        # P8 分账：每个 bot 的花销单独记账
        usage = engine.get_instance(instance_id)["usage"]
        self.assertEqual(usage["by_bot"]["bot-a"]["llm_calls"], 1)
        self.assertEqual(usage["by_bot"]["bot-b"]["llm_calls"], 1)
        self.assertEqual(usage["by_node"]["summarize"]["llm_calls"], 1)
        self.assertEqual(usage["by_node"]["verify"]["llm_calls"], 1)

    def test_multi_bot_relay_via_queue_dispatches_sequentially(self):
        """队列形态的多 bot 接力：A 完成回收后 B 才派发（依赖序），各自独立
        派发事件与结果事件。"""
        dispatch, dispatches = self._capturing_dispatcher()
        self.seed_user()
        self.bots._bots["bot-a"] = {
            "id": "bot-a", "name": "analyst", "persona": "A",
            "scope": "personal", "scope_id": "", "status": "active", "enabled": 1,
        }
        self.bots._bots["bot-b"] = {
            "id": "bot-b", "name": "finance-b", "persona": "B",
            "scope": "personal", "scope_id": "", "status": "active", "enabled": 1,
        }
        engine = self.engine(dispatcher=dispatch)
        dsl = {
            "name": "relay-queue",
            "nodes": [
                {"id": "first", "type": "bot_step", "bot": "bot-a", "prompt": "第一步"},
                {"id": "second", "type": "bot_step", "bot": "bot-b",
                 "prompt": "接力：{first.answer}"},
            ],
            "edges": [{"from": "first", "to": "second"}],
        }
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        self.assertEqual(summary["suspend_reason"], "bot_wait")
        self.assertEqual(summary["current_node_id"], "first")
        # 第一跳：执行 → 续跑 → 挂起在第二跳
        first_dispatch = [p for k, p in dispatches if k == "workflow_bot_step" and p["node_id"] == "first"][0]
        engine.execute_bot_step(instance_id, "first", first_dispatch["input_hash"])
        mid = engine.run(instance_id)
        self.assertEqual(mid["status"], "suspended")
        self.assertEqual(mid["current_node_id"], "second")
        # 第二跳执行后完成；第一跳结果只执行一次
        second_dispatch = [p for k, p in dispatches if k == "workflow_bot_step" and p["node_id"] == "second"][0]
        engine.execute_bot_step(instance_id, "second", second_dispatch["input_hash"])
        final = engine.run(instance_id)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(len(self.kernel.calls), 2)
        self.assertEqual(self.kernel.calls[1]["question"], "接力：bot 已完成该步骤并附引用")
        dispatched_nodes = sorted(
            p["node_id"] for k, p in dispatches if k == "workflow_bot_step"
        )
        self.assertEqual(dispatched_nodes, ["first", "second"])

    # ------------------------------------------------------ script_step

    def test_script_step_runs_through_sandbox_contract(self):
        self.seed_user()
        engine = self.engine()
        dsl = {
            "name": "scriptflow",
            "nodes": [
                {"id": "run", "type": "script_step", "script": "print('hi')", "timeout": 5},
                {"id": "after", "type": "tool_step", "tool": "test.echo"},
            ],
            "edges": [{"from": "run", "to": "after"}],
        }
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(len(self.sandbox.requests), 1)
        request = self.sandbox.requests[0]
        self.assertEqual(request.files[0]["content"], "print('hi')")
        self.assertEqual(request.entrypoint, "main.py")
        journal = engine.list_journal(summary["instance_id"])
        self.assertEqual(journal[0].output["stdout"], "sandbox stdout ok")

    def test_script_step_failure_fails_instance(self):
        self.seed_user()
        engine = self.engine()
        dsl = {
            "name": "scriptfail",
            "nodes": [{"id": "run", "type": "script_step", "script": "raise SystemExit(2)"}],
        }
        definition = self.approved_definition(engine, dsl)
        # 让沙箱返回失败退出码。
        self.sandbox.run = lambda request: SimpleNamespace(
            ran=True, exit_code=2, stdout="", stderr="boom", artifacts=[], duration_ms=1,
        )
        summary = engine.start_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["status"], "failed")
        journal = engine.list_journal(summary["instance_id"])
        self.assertEqual(journal[0].status, "failed")
        self.assertIn("退出码 2", journal[0].output["error"])

    # ------------------------------------------------------- 预算（P8）

    def test_budget_exhaustion_suspends_then_topup_resumes(self):
        self.seed_user()
        dsl = {
            "name": "budgetflow",
            "budget": {"max_llm_calls": 1},
            "nodes": [
                {"id": "one", "type": "llm_step", "prompt": "第一步"},
                {"id": "two", "type": "llm_step", "prompt": "第二步"},
                {"id": "end", "type": "tool_step", "tool": "test.echo"},
            ],
            "edges": [
                {"from": "one", "to": "two"},
                {"from": "two", "to": "end"},
            ],
        }
        engine = self.engine()
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        self.assertEqual(summary["status"], "suspended")
        self.assertEqual(summary["suspend_reason"], "budget_exhausted")
        events = engine.list_events(instance_id)
        self.assertIn("budget_exhausted", [e["event_type"] for e in events])
        self.assertEqual(self.chat.calls, 1)
        # 挂起不崩溃（P4 软失败），等外部预算追加事件。
        summary = engine.resume(instance_id, {
            "type": "budget_topup", "add_llm_calls": 5,
        })
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(self.chat.calls, 2)
        usage = engine.get_instance(instance_id)["usage"]
        self.assertEqual(usage["llm_calls"], 2)
        self.assertTrue(usage["steps"], "per-step 记账（借用 #4）")

    # --------------------------------------------- definition 生命周期

    def test_definition_lifecycle_and_eval_gate(self):
        self.seed_user()
        engine = self.engine()
        owner = MEMBER
        definition = engine.create_definition(owner, demo_dsl())
        self.assertEqual(definition["status"], "draft")
        # draft 不可生产运行。
        with self.assertRaises(WorkflowError) as ctx:
            engine.start_instance(definition["id"], user=owner)
        self.assertIn("draft", str(ctx.exception))
        # 非作者不能 approve。
        with self.assertRaises(WorkflowError):
            engine.approve_definition(definition["id"], {"id": "x", "role": "member", "department": "产品部"})
        engine.approve_definition(definition["id"], owner)
        self.assertEqual(engine.get_definition(definition["id"])["status"], "approved")
        # 编辑生成新 draft 版本（version+1），已批准状态被重置。
        data = demo_dsl()
        data["nodes"][4]["prompt"] = "新核对提示"
        definition = engine.new_definition_version(definition["id"], owner, data)
        self.assertEqual(definition["version"], 2)
        self.assertEqual(definition["status"], "draft")
        engine.approve_definition(definition["id"], owner)
        # department scope + eval 场景才能 promote（manager/admin）。
        definition = engine.get_definition(definition["id"])
        with self.assertRaises(WorkflowError):
            engine.promote_definition(definition["id"], MANAGER)  # personal scope 无需 promote
        dep_dsl = demo_dsl()
        dep_dsl["name"] = "lifecycle-department"
        dep_definition = engine.create_definition(
            MANAGER, dep_dsl, scope="department",
            eval_scenarios=[{"input": {}, "expect_nodes": ["collect"]}],
        )
        engine.approve_definition(dep_definition["id"], MANAGER)
        with self.assertRaises(WorkflowError) as ctx:
            engine.promote_definition(dep_definition["id"], OTHER_MANAGER)
        self.assertIn("没有权限", str(ctx.exception))
        promoted = engine.promote_definition(dep_definition["id"], MANAGER)
        self.assertEqual(promoted["status"], "promoted")
        # 无 eval 场景不可 promoted（机械门禁）。
        no_eval_dsl = demo_dsl()
        no_eval_dsl["name"] = "lifecycle-no-eval"
        # name+version 库层唯一（版本纪律）：同名同版本的重复创建被拒。
        with self.assertRaises(Exception):
            engine.create_definition(MANAGER, dep_dsl, scope="department")
        no_eval = engine.create_definition(MANAGER, no_eval_dsl, scope="department")
        engine.approve_definition(no_eval["id"], MANAGER)
        with self.assertRaises(WorkflowError) as ctx:
            engine.promote_definition(no_eval["id"], MANAGER)
        self.assertIn("eval", str(ctx.exception))
        # 跃迁审计写进 events（definition 级，P5）。
        conn = connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT event_type, definition_id, payload_json FROM workflow_events"
                " WHERE definition_id=? AND instance_id='' ORDER BY seq",
                (dep_definition["id"],),
            ).fetchall()
        finally:
            conn.close()
        transitions = [r["event_type"] for r in rows]
        self.assertIn("definition_transition", transitions)
        payloads = [json.loads(r["payload_json"]) for r in rows]
        self.assertTrue(any(p.get("to_status") == "promoted" for p in payloads))
        self.assertTrue(all(p.get("actor_id") == MANAGER["id"] for p in payloads))
        self.assertTrue(all(p.get("from_status") != p.get("to_status") for p in payloads))

    def test_instance_pins_dsl_version_snapshot(self):
        self.seed_user()
        engine = self.engine()
        definition = self.approved_definition(engine)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        # 挂起中编辑定义 → 新版本；实例钉住旧版本快照。
        data = dict(definition["dsl"])
        data["nodes"] = [dict(node) for node in definition["dsl"]["nodes"]]
        data["nodes"][4]["prompt"] = "改过的提示"
        definition = engine.new_definition_version(definition["id"], MEMBER, data)
        self.assertEqual(definition["version"], 2)
        # 跃迁事件带 diff 摘要（P5：基于哪个 diff 被改回 draft）。
        conn = connect(self.db_path)
        try:
            transitions = [
                json.loads(r["payload_json"]) for r in conn.execute(
                    "SELECT payload_json FROM workflow_events WHERE definition_id=?"
                    " AND instance_id='' AND event_type='definition_transition'"
                    " ORDER BY seq", (definition["id"],),
                ).fetchall()
            ]
        finally:
            conn.close()
        self.assertEqual(transitions[-1]["from_status"], "approved")
        self.assertEqual(transitions[-1]["to_status"], "draft")
        self.assertIn("~['check']", transitions[-1]["diff"])
        instance = engine.get_instance(instance_id)
        self.assertEqual(instance["definition_version"], 1)
        self.assertNotIn("改过的提示", json.dumps(instance["dsl"], ensure_ascii=False))
        # 恢复继续按旧版本跑完。
        summary = self.run_resume(engine, instance_id)
        self.assertEqual(summary["status"], "completed")

    def run_resume(self, engine, instance_id):
        summary = engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect",
            "values": {"invoice_no": "INV-001", "amount": "300.00"},
        })
        if summary["status"] == "suspended" and summary["suspend_reason"] == "approval_pending":
            summary = engine.resume(instance_id, {
                "type": "approval", "node_id": "gate", "decision": "approved",
                "actor": MANAGER,
            })
        return summary

    def test_idempotency_key_hits_same_instance(self):
        self.seed_user()
        engine = self.engine()
        dsl = demo_dsl()
        dsl["idempotency_key"] = "expense:{user}:2027-01"
        definition = self.approved_definition(engine, dsl)
        first = engine.start_instance(definition["id"], user=MEMBER)
        second = engine.start_instance(definition["id"], user=MEMBER)
        self.assertEqual(first["instance_id"], second["instance_id"], "重复提交命中同一实例（P9）")
        conn = connect(self.db_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM workflow_instances WHERE idempotency_key<>''"
            ).fetchone()["c"]
        finally:
            conn.close()
        self.assertEqual(count, 1)

    # ------------------------------------------------ 挂起超时升级

    def test_suspend_timeout_escalation_notify_and_cancel(self):
        self.seed_user()
        engine = self.engine(workflow_cfg={
            "suspend_timeout_hours": 0, "suspend_timeout_action": "cancel",
        })
        definition = self.approved_definition(engine)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect",
            "values": {"invoice_no": "INV-001", "amount": "300.00"},
        })
        instance = engine.get_instance(instance_id)
        self.assertEqual(instance["status"], "suspended")
        # 超时（0 小时 = 立即）→ 升级事件 + cancel 动作 + 钩子被调。
        summary = engine.run(instance_id)
        self.assertEqual(summary["status"], "cancelled")
        events = engine.list_events(instance_id)
        escalated = [e for e in events if e["event_type"] == "suspend_timeout_escalated"]
        self.assertEqual(len(escalated), 1)
        instance = engine.get_instance(instance_id)
        self.assertEqual(instance["suspend_reason"], "suspend_timeout_escalated")
        self.assertEqual(len(self.escalations), 1, "升级钩子接口被调用")

        # notify 动作：保留挂起但标记升级原因。
        engine2 = self.engine(workflow_cfg={
            "suspend_timeout_hours": 0, "suspend_timeout_action": "notify",
        })
        definition2 = self.approved_definition(engine2)
        summary = engine2.start_instance(definition2["id"], user=MEMBER)
        engine2.resume(summary["instance_id"], {
            "type": "slot_fill", "node_id": "collect",
            "values": {"invoice_no": "INV-002", "amount": "100.00"},
        })
        summary = engine2.run(summary["instance_id"])
        self.assertEqual(summary["status"], "suspended")
        self.assertEqual(summary["suspend_reason"], "suspend_timeout_escalated")

    # -------------------------------------------- capability 注册（P6）

    def test_node_handlers_register_as_workflow_node_capabilities(self):
        from webchat.runtime.plugins import PluginHost

        host = PluginHost(settings(), kernel=None, tools=None)
        engine = self.engine()
        engine.register_node_handlers(host)
        expected = {
            "llm_step", "tool_step", "script_step", "transform",
            "form_slot", "approval_gate", "condition", "bot_step",
            "handoff",
        }
        registered = {
            cap.name for cap in host.capabilities.get("workflow_node", [])
        }
        self.assertEqual(registered, expected)
        for name in expected:
            capability = host.get_capability("workflow_node", name)
            self.assertIsNotNone(capability)
            self.assertEqual(capability.plugin, "workflow")
            self.assertTrue(callable(capability.handler))

    def test_engine_dispatches_through_external_plugin_host(self):
        from webchat.runtime.plugins import PluginHost

        self.seed_user()
        host = PluginHost(settings(), kernel=None, tools=None)
        engine = self.engine()
        engine.host = host
        engine.register_node_handlers(host)
        dsl = {
            "name": "hostdispatch",
            "nodes": [
                {"id": "a", "type": "transform", "expr": "2 + 3"},
                {"id": "b", "type": "tool_step", "tool": "test.echo"},
            ],
            "edges": [{"from": "a", "to": "b"}],
        }
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["status"], "completed")
        journal = engine.list_journal(summary["instance_id"])
        self.assertEqual(journal[0].output, "5")

    # ------------------------------------------------- 开关门禁（P3）

    def test_engine_disabled_by_default_zero_behavior(self):
        engine = self.engine(workflow_engine_enabled=False)
        self.assertFalse(engine.enabled)
        with self.assertRaises(WorkflowDisabledError):
            engine.create_definition(MEMBER, demo_dsl())
        with self.assertRaises(WorkflowDisabledError):
            engine.start_instance("wfd_missing", user=MEMBER)
        with self.assertRaises(WorkflowDisabledError):
            engine.run("wfi_missing")
        with self.assertRaises(WorkflowDisabledError):
            engine.resume("wfi_missing", {"type": "retry"})
        # 只开 settings 门禁、没开 kb.config 门禁（双门禁）→ 仍关闭。
        kb_only = self.engine(workflow_engine_enabled=False)
        kb_only.cfg["enabled"] = True
        self.assertFalse(kb_only.enabled)

    def test_settings_default_off_and_kb_configs_carry_the_gate(self):
        with patch.dict("os.environ", {}, clear=False):
            import os
            saved = os.environ.pop("WEBCHAT_WORKFLOW_ENGINE", None)
            try:
                env_settings = config_module.Settings.from_env()
                self.assertFalse(env_settings.workflow_engine_enabled)
                self.assertEqual(env_settings.workflow_suspend_timeout_hours, 48)
                self.assertEqual(env_settings.workflow_max_nodes, 200)
            finally:
                if saved is not None:
                    os.environ["WEBCHAT_WORKFLOW_ENGINE"] = saved
        # 三份 kb.config 同步 workflow 段（base/test/local）。
        root = Path(__file__).resolve().parent.parent
        for name in ("kb.config.json", "kb.config.test.json", "kb.config.local.json"):
            data = json.loads((root / name).read_text(encoding="utf-8"))
            section = data.get("workflow")
            self.assertIsInstance(section, dict, name)
            self.assertFalse(section.get("enabled"), f"{name} 默认关闭")
            self.assertEqual(section.get("suspend_timeout_hours"), 48)

    def test_init_db_creates_workflow_tables_lazily(self):
        conn = connect(self.db_path)
        try:
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        finally:
            conn.close()
        for table in ("workflow_definitions", "workflow_instances",
                      "workflow_events", "workflow_journal"):
            self.assertIn(table, tables)
        # 幂等：重复 init_db 不报错。
        init_db(self.db_path)

    # ------------------------------------------ L4 节点级 retry（Item 23）

    def retry_dsl(self, *, retry=None, irreversible=False):
        """flaky → end 线性流：flaky 可注入瞬态失败/不可逆语义。"""
        flaky = {"id": "flaky", "type": "tool_step", "tool": "test.flaky"}
        if irreversible:
            flaky["irreversible"] = True
        if retry is not None:
            flaky["retry"] = retry
        return {
            "name": "retry-flow",
            "nodes": [flaky, {"id": "end", "type": "tool_step", "tool": "test.echo"}],
            "edges": [{"from": "flaky", "to": "end"}],
        }

    def flaky_tools(self, *, fail_times):
        """前 fail_times 次调用 test.flaky 失败，之后成功（模拟瞬态故障）。"""
        return FlakyTools("test.flaky", fail_times, known={"test.flaky", "test.echo"})

    def flaky_calls(self):
        return sum(1 for name, _ in self.tools.calls if name == "test.flaky")

    def test_retry_field_validation_and_default_semantics(self):
        # 合法形状：平铺或收进 params 均落入节点 params（进 input_hash）。
        spec = parse_dsl(self.retry_dsl(retry={"max_attempts": 2, "backoff_seconds": 5}))
        self.assertEqual(spec.node_map["flaky"].params["retry"],
                         {"max_attempts": 2, "backoff_seconds": 5})
        spec = parse_dsl(self.retry_dsl(retry={"max_attempts": 3}))
        self.assertEqual(spec.node_map["flaky"].params["retry"],
                         {"max_attempts": 3},
                         "params 保原样（不注入默认值）；缺省 backoff 由运行期补 0")
        # 非法形状逐项拒绝（P2 显式失败，不静默忽略）。
        bad = [
            {"retry": "x"},
            {"retry": {}},
            {"retry": {"max_attempts": 0}},
            {"retry": {"max_attempts": 4}},          # 超硬顶 3（P8）
            {"retry": {"max_attempts": True}},       # 布尔不算整数
            {"retry": {"max_attempts": "2"}},
            {"retry": {"max_attempts": 2, "backoff_seconds": -1}},
            {"retry": {"max_attempts": 2, "backoff_seconds": 31}},  # 超退避护栏
            {"retry": {"max_attempts": 2, "backoff_seconds": True}},
            {"retry": {"max_attempts": 2, "unknown": 1}},           # 未知键拒绝
        ]
        for extra in bad:
            with self.assertRaises(WorkflowError):
                parse_dsl(self.retry_dsl(retry=extra["retry"]))

    def test_retry_on_irreversible_node_rejected_at_definition_level(self):
        # tool_step irreversible + retry：定义级拒绝（P2 显式失败）。
        with self.assertRaises(WorkflowError) as ctx:
            parse_dsl(self.retry_dsl(retry={"max_attempts": 2}, irreversible=True))
        self.assertIn("定义级拒绝", str(ctx.exception))
        # 非工具节点也可声明 irreversible（运行期哨兵对任意节点生效）——
        # 定义级拒绝必须镜像同一语义，不留旁路。
        dsl = self.retry_dsl(retry={"max_attempts": 2})
        dsl["nodes"][0] = {"id": "flaky", "type": "llm_step",
                           "prompt": "x", "irreversible": True,
                           "retry": {"max_attempts": 2}}
        with self.assertRaises(WorkflowError) as ctx:
            parse_dsl(dsl)
        self.assertIn("irreversible", str(ctx.exception))
        # 对照：不带 retry 的 irreversible 节点仍照常解析（默认行为零变化）。
        # 用 llm_step 携带 irreversible（无 gate 前置要求，运行期哨兵同样生效）。
        dsl = self.retry_dsl()
        dsl["nodes"][0] = {"id": "flaky", "type": "llm_step",
                           "prompt": "x", "irreversible": True}
        spec = parse_dsl(dsl)
        self.assertTrue(spec.node_map["flaky"].params.get("irreversible"))
        self.assertNotIn("retry", spec.node_map["flaky"].params)

    def test_retry_disabled_by_default_zero_behavior_change(self):
        """不写 retry 的既有 workflow 零感知：首败即实例失败，无重试事件。"""
        self.seed_user()
        self.tools = self.flaky_tools(fail_times=1)
        engine = self.engine()
        definition = self.approved_definition(engine, self.retry_dsl())
        summary = engine.start_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(self.flaky_calls(), 1, "默认关：一次失败即止，不自动重试")
        journal = engine.list_journal(summary["instance_id"])
        self.assertEqual([e.status for e in journal], ["failed"])
        events = [e["event_type"] for e in engine.list_events(summary["instance_id"])]
        self.assertNotIn("node_retry_scheduled", events)
        self.assertNotIn("node_retry_exhausted", events)
        self.assertIn("node_failed", events)

    def test_retry_succeeds_after_transient_failure(self):
        self.seed_user()
        self.tools = self.flaky_tools(fail_times=1)
        engine = self.engine()
        definition = self.approved_definition(
            engine, self.retry_dsl(retry={"max_attempts": 3, "backoff_seconds": 0})
        )
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(self.flaky_calls(), 2, "瞬态失败后第 2 次尝试成功")
        journal = engine.list_journal(instance_id)
        self.assertEqual([e.status for e in journal if e.node_id == "flaky"],
                         ["failed", "done"], "失败条目保持 append-only，成功条目紧随")
        retries = [e for e in engine.list_events(instance_id)
                   if e["event_type"] == "node_retry_scheduled"]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0]["payload"]["attempt"], 1)
        self.assertEqual(retries[0]["payload"]["max_attempts"], 3)
        starts = [e for e in engine.list_events(instance_id)
                  if e["event_type"] == "node_started" and e["payload"]["node_id"] == "flaky"]
        self.assertEqual([e["payload"]["attempt"] for e in starts], [1, 2],
                         "每次真实尝试都留 node_started 审计（含 attempt 序号）")
        self.assertNotIn("node_retry_exhausted",
                         [e["event_type"] for e in engine.list_events(instance_id)])

    def test_retry_exhaustion_fails_with_audit_trail(self):
        self.seed_user()
        self.tools = self.flaky_tools(fail_times=999)
        engine = self.engine()
        definition = self.approved_definition(
            engine, self.retry_dsl(retry={"max_attempts": 2, "backoff_seconds": 0})
        )
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(self.flaky_calls(), 2, "恰好执行 max_attempts 次，不超限")
        journal = engine.list_journal(instance_id)
        self.assertEqual([e.status for e in journal], ["failed", "failed"],
                         "每次尝试各留一条 failed 条目（P5 真相层）")
        exhausted = [e for e in engine.list_events(instance_id)
                     if e["event_type"] == "node_retry_exhausted"]
        self.assertEqual(len(exhausted), 1)
        self.assertEqual(exhausted[0]["payload"]["attempts"], 2)
        self.assertEqual(exhausted[0]["payload"]["max_attempts"], 2)
        self.assertIn("node_failed", [e["event_type"] for e in engine.list_events(instance_id)])

    def test_retry_backoff_sleeps_between_attempts(self):
        self.seed_user()
        self.tools = self.flaky_tools(fail_times=1)
        engine = self.engine()
        definition = self.approved_definition(
            engine, self.retry_dsl(retry={"max_attempts": 3, "backoff_seconds": 7})
        )
        with patch("webchat.workflow.time.sleep") as fake_sleep:
            summary = engine.start_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["status"], "completed")
        fake_sleep.assert_called_once_with(7)

    def test_retry_input_hash_reuse_and_manual_resume_paths(self):
        """坑④：retry 入 params 改变 input_hash——本地复用路径全盖。

        flaky（带 retry，瞬态失败一次）→ check（llm）→ submit（持续失败）。
        纵跨：自动重试成功后的复用、耗尽后 resume(type='retry') 真实重执行、
        崩溃重入全部复用（失败条目透明跳过 + 同哈希 done 条目复用）。
        """
        self.seed_user()
        dsl = self.retry_dsl(retry={"max_attempts": 2, "backoff_seconds": 0})
        dsl["nodes"].extend([
            {"id": "check", "type": "llm_step", "prompt": "核对 {flaky}"},
            {"id": "submit", "type": "tool_step", "tool": "test.submit"},
        ])
        dsl["edges"].extend([{"from": "end", "to": "check"},
                             {"from": "check", "to": "submit"}])
        self.tools = self.flaky_tools(fail_times=1)
        self.tools.fail.add("test.submit")
        engine = self.engine()
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        self.assertEqual(summary["status"], "failed")  # submit 持续失败
        self.assertEqual([e.status for e in engine.list_journal(instance_id)],
                         ["failed", "done", "done", "done", "failed"],
                         "flaky 重试成功（failed+done）→ end done → check done → submit failed")
        chat_calls, tool_calls = self.chat.calls, len(self.tools.calls)

        # 修复 submit 后 resume(type='retry')：flaky 的 done 条目按 retry-入-
        # params 后的同一 input_hash 复用（不重跑），submit 真实重执行。
        self.tools.fail.discard("test.submit")
        summary = engine.resume(instance_id, {"type": "retry"})
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(self.chat.calls, chat_calls, "check 步不得重跑")
        self.assertEqual(self.flaky_calls(), 2, "flaky 成功条目复用，不得第三次执行")
        self.assertEqual(sum(1 for name, _ in self.tools.calls if name == "test.submit"), 2)

        # 崩溃重入：journal 前缀重放跨过中间 failed 条目，零新调用。
        chat_calls, tool_calls = self.chat.calls, len(self.tools.calls)
        self.simulate_crash(instance_id)
        self.assertEqual(engine.run(instance_id)["status"], "completed")
        self.assertEqual(self.chat.calls, chat_calls)
        self.assertEqual(len(self.tools.calls), tool_calls)

    def test_retry_never_applies_to_suspend_paths(self):
        """挂起（审批/预算）不是失败：retry 不介入等待外部事件的路径。"""
        self.seed_user()
        dsl = {
            "name": "retry-suspend",
            "budget": {"max_llm_calls": 1},
            "nodes": [
                {"id": "gate", "type": "approval_gate", "approvers": "manager(scope)",
                 "retry": {"max_attempts": 3}},
                {"id": "one", "type": "llm_step", "prompt": "第一步"},
                {"id": "two", "type": "llm_step", "prompt": "第二步",
                 "retry": {"max_attempts": 3}},
            ],
            "edges": [{"from": "gate", "to": "one"}, {"from": "one", "to": "two"}],
        }
        engine = self.engine()
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["status"], "suspended")
        self.assertEqual(summary["suspend_reason"], "approval_pending")
        events = [e["event_type"] for e in engine.list_events(summary["instance_id"])]
        self.assertNotIn("node_retry_scheduled", events)
        # 审批通过后：预算耗尽同样不重试（预算是墙，P8）。
        summary = engine.resume(summary["instance_id"], {
            "type": "approval", "node_id": "gate", "decision": "approved",
            "actor": MANAGER,
        })
        self.assertEqual(summary["status"], "suspended")
        self.assertEqual(summary["suspend_reason"], "budget_exhausted")
        events = [e["event_type"] for e in engine.list_events(summary["instance_id"])]
        self.assertNotIn("node_retry_scheduled", events)


def Decimalish(value):
    return str(value)


# ---------------------------------------------------------------- handoff
# 节点级委托（Item 28）：handoff 标记节点把后续节点段的有效图下游闭包委托给
# 另一个 bot 接手执行（执行身份移交；控制权仍在引擎）。dark launch 双门禁
# 默认关；persona/记忆/budget 归属与 bot_step 同源不串；一跳为限。


def handoff_dsl(name: str = "handoff-demo") -> dict:
    """collect → draft（默认身份）→ delegate（handoff）→ polish/echo（被委托段）。"""
    return {
        "name": name,
        "nodes": [
            {"id": "collect", "type": "form_slot", "schema": {"topic": "string"}},
            {"id": "draft", "type": "llm_step", "prompt": "起草 {collect.topic}"},
            {"id": "delegate", "type": "handoff", "bot": "bot-review"},
            {"id": "polish", "type": "llm_step", "prompt": "润色 {draft.text}"},
            {"id": "echo", "type": "tool_step", "tool": "test.echo"},
        ],
        "edges": [
            {"from": "collect", "to": "draft"},
            {"from": "draft", "to": "delegate"},
            {"from": "delegate", "to": "polish"},
            {"from": "polish", "to": "echo"},
        ],
    }


class FailingKernel(FakeKernel):
    def run(self, **kwargs):
        raise RuntimeError("被委托执行崩溃")


class WorkflowHandoffTest(unittest.TestCase):
    _name_seq = 0

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="workflow-handoff-test-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self.chat = FakeChat(reply="默认执行身份产出")
        self.tools = FakeTools()
        self.kernel = FakeKernel(answer="被委托 bot 产出")
        self.bots = FakeBots({})
        self.sandbox = FakeSandbox()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------- helpers

    def engine(self, *, workflow_cfg=None, kernel="default", bots=None, dispatcher=None,
               **settings_kw):
        return WorkflowEngine(
            self.db_path,
            settings=settings(**settings_kw),
            kb=FakeKB(workflow_cfg),
            chat=self.chat,
            tools=self.tools,
            kernel=self.kernel if kernel == "default" else kernel,
            bots=self.bots if bots is None else bots,
            sandbox=self.sandbox,
            bot_step_dispatcher=dispatcher,
        )

    def handoff_engine(self, **kw):
        """引擎门禁开 + handoff 双门禁全开（其余同 self.engine）。"""
        return self.engine(
            workflow_handoff_enabled=True, workflow_cfg={"handoff_enabled": True}, **kw
        )

    def seed_user(self, user=MEMBER):
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO users(id, username, display_name, password_hash,"
                    " department, role, created_at) VALUES(?,?,?,?,?,?,?)",
                    (user["id"], user["username"], user["username"], "x",
                     user["department"], user["role"], "2027-01-01T00:00:00"),
                )
        finally:
            conn.close()

    def approved_definition(self, engine, dsl=None, *, owner=MEMBER):
        dsl = dict(dsl or handoff_dsl())
        WorkflowHandoffTest._name_seq += 1
        dsl["name"] = f"{dsl['name']}-{WorkflowHandoffTest._name_seq}"
        definition = engine.create_definition(owner, dsl)
        engine.approve_definition(definition["id"], owner)
        return engine.get_definition(definition["id"])

    def run_through(self, engine, definition, *, topic="年度总结"):
        """collect → slot_fill 恢复（后续无挂起的用例直接跑到终态）。"""
        summary = engine.start_instance(definition["id"], user=MEMBER)
        if summary["status"] == "suspended" and summary["suspend_reason"] == "form_slot_pending":
            summary = engine.resume(summary["instance_id"], {
                "type": "slot_fill", "node_id": "collect", "values": {"topic": topic},
            })
        return summary

    def add_reviewer(self, *, status="active", scope="department", scope_id="质量部",
                     persona="你是评审专员"):
        self.bots._bots["bot-review"] = {
            "id": "bot-review", "name": "reviewer", "persona": persona,
            "scope": scope, "scope_id": scope_id, "status": status, "enabled": 1,
        }

    @staticmethod
    def event_types(engine, instance_id):
        return [e["event_type"] for e in engine.list_events(instance_id)]

    @staticmethod
    def started_payloads(engine, instance_id):
        return {
            e["payload"]["node_id"]: e["payload"]
            for e in engine.list_events(instance_id)
            if e["event_type"] == "node_started"
        }

    # ------------------------------------------------------------- DSL 解析

    def test_handoff_dsl_parse_segment_and_structural_rules(self):
        """DSL 最小面：handoff 只带 bot；被委托段 = 有效图下游闭包；
        一跳为限（≤1 个 handoff、段内无 bot_step）与无副作用标记在定义级拒绝。"""
        spec = parse_dsl(handoff_dsl())
        self.assertEqual(_delegated_segment(spec), {"polish", "echo"})
        engine = self.handoff_engine()
        # 双 handoff：一跳为限，定义级拒绝
        double = handoff_dsl()
        double["nodes"].append({"id": "again", "type": "handoff", "bot": "bot-review"})
        double["edges"].append({"from": "echo", "to": "again"})
        with self.assertRaises(WorkflowError) as ctx:
            parse_dsl(double)
        self.assertIn("一跳为限", str(ctx.exception))
        # 被委托段内 bot_step：被委托 bot 不得再转发，定义级拒绝（保留节点 id，
        # 只换类型——避免边引用悬空干扰断言）
        forward = handoff_dsl()
        forward["nodes"][3] = {"id": "polish", "type": "bot_step", "bot": "bot-other",
                               "prompt": "转发"}
        with self.assertRaises(WorkflowError) as ctx:
            parse_dsl(forward)
        self.assertIn("不得再转发", str(ctx.exception))
        # handoff 上游的 bot_step 允许（转发禁的是被委托段内）
        upstream = handoff_dsl()
        upstream["nodes"].insert(0, {"id": "prep", "type": "bot_step", "bot": "bot-other",
                                     "prompt": "准备"})
        upstream["edges"].insert(0, {"from": "prep", "to": "collect"})
        self.assertTrue(_delegated_segment(parse_dsl(upstream)))
        # 缺 bot / irreversible 标记：定义级拒绝
        with self.assertRaises(WorkflowError) as ctx:
            parse_dsl({"name": "x", "nodes": [{"id": "h", "type": "handoff"}],
                       "edges": []})
        self.assertIn("缺少 bot", str(ctx.exception))
        with self.assertRaises(WorkflowError) as ctx:
            parse_dsl({"name": "x", "nodes": [
                {"id": "h", "type": "handoff", "bot": "b", "irreversible": True}],
                "edges": []})
        self.assertIn("irreversible", str(ctx.exception))
        # 无 handoff 的 DSL：段为空集（缺省零行为变化）
        self.assertEqual(_delegated_segment(parse_dsl(demo_dsl())), set())
        self.assertTrue(engine)  # 引擎可用

    # ------------------------------------------------------------- 双门禁

    def test_handoff_gate_default_off_double_gate(self):
        """dark launch 双门禁默认关（沿阶段一模式）：settings AND kb.cfg 缺一不可；
        门禁守定义面与新建实例，运行中实例不受翻转影响。"""
        self.seed_user()
        self.add_reviewer()
        dsl = handoff_dsl()
        # 缺省：只开引擎 → 显式拒绝（不是静默忽略）
        base = self.engine()
        with self.assertRaises(WorkflowError) as ctx:
            base.create_definition(MEMBER, dsl)
        self.assertIn("handoff 未启用", str(ctx.exception))
        # 只开 settings 门 / 只开 cfg 门：同样拒绝（双门禁缺一不可）
        with self.assertRaises(WorkflowError):
            self.engine(workflow_handoff_enabled=True).create_definition(MEMBER, dsl)
        with self.assertRaises(WorkflowError):
            self.engine(workflow_cfg={"handoff_enabled": True}).create_definition(MEMBER, dsl)
        # 双开：定义可建可批
        both = self.handoff_engine()
        definition = self.approved_definition(both, dsl)
        # 已批准定义 + 门禁翻关：新建实例被拒，运行中实例继续跑完（钉住版本）
        summary = both.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        self.assertEqual(summary["suspend_reason"], "form_slot_pending")
        off = self.engine()
        # 不同输入 → 不同幂等键，走到 DSL 解析后的 handoff 门禁被拒
        with self.assertRaises(WorkflowError) as ctx:
            off.start_instance(definition["id"], user=MEMBER, inputs={"x": 1})
        self.assertIn("handoff 未启用", str(ctx.exception))
        final = off.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect", "values": {"topic": "t"},
        })
        self.assertEqual(final["status"], "completed")
        # 编辑既有定义加 handoff：门禁关时同样拒绝
        plain = dict(demo_dsl())
        WorkflowHandoffTest._name_seq += 1
        plain["name"] = f"plain-{WorkflowHandoffTest._name_seq}"
        plain_def = base.create_definition(MEMBER, plain)
        edited = dict(handoff_dsl())
        edited["name"] = plain_def["name"]
        with self.assertRaises(WorkflowError) as ctx:
            base.new_definition_version(plain_def["id"], MEMBER, edited)
        self.assertIn("handoff 未启用", str(ctx.exception))

    # ------------------------------------------------------------- 归属断言

    def test_delegated_llm_step_identity_budget_and_provenance(self):
        """委托后归属断言：persona/记忆/KB/budget 归被委托 bot（与 bot_step
        同源不串）；默认身份节点不受影响；handoff_started 事件按节点幂等。"""
        self.seed_user()
        self.add_reviewer()
        state_writes: list[tuple[str, dict]] = []

        class StatefulBots(FakeBots):
            def set_state(self, bot_id, state):  # 记忆归属探针：工作流不应触达
                state_writes.append((bot_id, dict(state)))

        bots = StatefulBots(dict(self.bots._bots))
        engine = self.handoff_engine(bots=bots)
        definition = self.approved_definition(engine)
        summary = self.run_through(engine, definition)
        self.assertEqual(summary["status"], "completed")
        instance_id = summary["instance_id"]
        # 执行身份：draft 走默认 chat 面；polish 以被委托 bot 身份走 kernel
        self.assertEqual(self.chat.calls, 1)
        self.assertEqual(len(self.kernel.calls), 1)
        kwargs = self.kernel.calls[0]
        self.assertEqual(kwargs["persona"], "你是评审专员")
        self.assertEqual(kwargs["bot_id"], "bot-review")
        self.assertEqual(kwargs["user"]["id"], "bot:bot-review")
        self.assertEqual(kwargs["user"]["department"], "质量部")
        self.assertIn("年度总结", self.chat.prompts[0])  # draft 以默认身份起草
        self.assertIn("润色", kwargs["question"])
        self.assertIn("默认执行身份产出", kwargs["question"])  # raw-fact 直传下游
        # 记忆归属：工作流不写 bot 跨会话现场（与 bot_step 同一纪律）
        self.assertEqual(state_writes, [], "委托段不得触碰 bot 跨会话状态")
        # P8 分账：被委托段的 LLM 花销记到被委托 bot
        instance = engine.get_instance(instance_id)
        usage = instance["usage"]
        self.assertEqual(usage["by_bot"]["bot-review"]["llm_calls"], 1)
        self.assertEqual(usage["by_node"]["polish"]["llm_calls"], 1)
        self.assertTrue(any(
            step.get("bot_id") == "bot-review" and step["node_id"] == "polish"
            for step in usage["steps"]
        ))
        # journal 产物归属：polish 带 provenance + 被委托产出；draft 是默认产出
        journal = {e.node_id: e for e in engine.list_journal(instance_id)
                   if e.status == "done"}
        self.assertEqual(journal["draft"].output["text"], "默认执行身份产出")
        self.assertEqual(journal["polish"].output["text"], "被委托 bot 产出")
        self.assertEqual(journal["polish"].output["provenance"]["bot_id"], "bot-review")
        self.assertEqual(journal["delegate"].output["delegated_to"], "bot-review")
        # 事件审计：handoff_started 恰一次（带段清单与快照 scope）；
        # node_started 只有被委托段节点带 executor_bot_id
        events = engine.list_events(instance_id)
        handoffs = [e for e in events if e["event_type"] == "handoff_started"]
        self.assertEqual(len(handoffs), 1)
        payload = handoffs[0]["payload"]
        self.assertEqual(payload["segment"], ["echo", "polish"])
        self.assertEqual(payload["bot_scope"], {"scope": "department", "scope_id": "质量部"})
        started = self.started_payloads(engine, instance_id)
        self.assertNotIn("executor_bot_id", started["draft"])
        self.assertEqual(started["polish"]["executor_bot_id"], "bot-review")
        self.assertEqual(started["echo"]["executor_bot_id"], "bot-review")
        # 工具面不随委托变化：echo 正常走冻结白名单执行
        self.assertIn("test.echo", [name for name, _ in self.tools.calls])
        # 实例快照冻结了被委托 bot 的 scope
        self.assertEqual(instance["scope_snapshot"]["bots"]["delegate"]["scope"], "department")

    def test_handoff_llm_step_without_kernel_fails_closed(self):
        """kernel 未配置：委托段 llm_step 显式失败（P2 fail-closed），
        不静默退回裸 chat 丢 persona/记忆归属；handoff 标记本身照常落地。"""
        self.seed_user()
        self.add_reviewer()
        engine = self.handoff_engine(kernel=None)
        definition = self.approved_definition(engine)
        summary = self.run_through(engine, definition)
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["current_node_id"], "polish")
        instance_id = summary["instance_id"]
        journal = {e.node_id: e.status for e in engine.list_journal(instance_id)}
        self.assertEqual(journal["draft"], "done")  # 默认身份节点不受影响
        self.assertEqual(journal["delegate"], "done")  # 委托标记已落地
        self.assertEqual(journal["polish"], "failed")
        failed = [e for e in engine.list_events(instance_id)
                  if e["event_type"] == "node_failed"]
        self.assertEqual(failed[0]["payload"]["node_id"], "polish")
        self.assertIn("fail-closed", failed[0]["payload"]["error"])

    # ------------------------------------------------------- 被委托失败路径

    def test_handoff_delegate_bot_execution_failure_and_retry(self):
        """被委托执行崩溃：无 retry → 实例失败、journal failed 条目（规则 2）;
        声明 retry → 重试留痕后耗尽（失败不重放为成功）。"""
        self.seed_user()
        self.add_reviewer()
        # (a) 无 retry：直接失败
        engine = self.handoff_engine(kernel=FailingKernel())
        definition = self.approved_definition(engine)
        summary = self.run_through(engine, definition)
        self.assertEqual(summary["status"], "failed")
        instance_id = summary["instance_id"]
        journal = [e for e in engine.list_journal(instance_id)
                   if e.node_id == "polish"]
        self.assertEqual(len(journal), 1)
        self.assertEqual(journal[0].status, "failed")
        self.assertEqual(self.kernel.calls if hasattr(self.kernel, "calls") else [], [])
        # (b) 声明 retry：中间失败留痕，重试耗尽后失败
        dsl = handoff_dsl()
        dsl["nodes"][3] = {"id": "polish", "type": "llm_step",
                           "prompt": "润色 {draft.text}",
                           "retry": {"max_attempts": 2}}
        engine2 = self.handoff_engine(kernel=FailingKernel())
        definition2 = self.approved_definition(engine2, dsl)
        summary2 = self.run_through(engine2, definition2)
        self.assertEqual(summary2["status"], "failed")
        events = self.event_types(engine2, summary2["instance_id"])
        self.assertEqual(events.count("node_retry_scheduled"), 1)
        self.assertEqual(events.count("node_retry_exhausted"), 1)
        journal2 = [e for e in engine2.list_journal(summary2["instance_id"])
                    if e.node_id == "polish"]
        self.assertEqual([e.status for e in journal2], ["failed", "failed"])

    def test_handoff_delegate_bot_missing_or_inactive_fails_at_marker(self):
        """被委托 bot 失联/停用：handoff 标记节点本身失败，段内节点零执行
        （不烧 token），实例显式失败（P2）。"""
        self.seed_user()
        engine = self.handoff_engine()  # 无任何 bot
        definition = self.approved_definition(engine)
        summary = self.run_through(engine, definition)
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["current_node_id"], "delegate")
        self.assertEqual(self.kernel.calls, [])
        self.assertEqual(self.tools.calls, [])  # echo（被委托段）零执行
        failed = [e for e in engine.list_events(summary["instance_id"])
                  if e["event_type"] == "node_failed"]
        self.assertEqual(failed[0]["payload"]["node_id"], "delegate")
        self.assertIn("不存在或未启用", failed[0]["payload"]["error"])
        # inactive bot 同样在标记处失败
        self.add_reviewer(status="inactive")
        engine2 = self.handoff_engine()
        definition2 = self.approved_definition(engine2)
        summary2 = self.run_through(engine2, definition2)
        self.assertEqual(summary2["status"], "failed")
        self.assertEqual(summary2["current_node_id"], "delegate")

    # ------------------------------------------------------------- 幂等重放

    def test_handoff_idempotent_replay_after_crash(self):
        """崩溃重放：段内审批卡点崩溃 → journal 前缀重放，handoff 不重复发事件/
        不重复落 done；恢复后段内节点仍以被委托 bot 身份真实执行。"""
        self.seed_user()
        self.add_reviewer()
        dsl = handoff_dsl("handoff-crash")
        # 把审批卡点放进被委托段（delegate → gate → polish → echo），制造
        # 「handoff 已完成、段未跑完」的崩溃窗口。
        dsl["nodes"].insert(3, {"id": "gate", "type": "approval_gate",
                                "approvers": "manager(scope)"})
        dsl["edges"].insert(2, {"from": "delegate", "to": "gate"})
        dsl["edges"][3] = {"from": "gate", "to": "polish"}
        engine = self.handoff_engine()
        definition = self.approved_definition(engine, dsl)
        summary = self.run_through(engine, definition)
        instance_id = summary["instance_id"]
        self.assertEqual(summary["suspend_reason"], "approval_pending")
        handoff_events = [e for e in engine.list_events(instance_id)
                          if e["event_type"] == "handoff_started"]
        self.assertEqual(len(handoff_events), 1)
        # 进程死亡（states 丢失、journal 完整）→ 重放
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
        replayed = engine.run(instance_id)
        self.assertEqual(replayed["status"], "suspended")  # gate 未决，重新挂起
        # handoff_started 不重复、delegate done 不重复（journal 前缀重放）
        handoff_events = [e for e in engine.list_events(instance_id)
                          if e["event_type"] == "handoff_started"]
        self.assertEqual(len(handoff_events), 1)
        delegate_entries = [e for e in engine.list_journal(instance_id)
                            if e.node_id == "delegate" and e.status == "done"]
        self.assertEqual(len(delegate_entries), 1)
        self.assertEqual(self.kernel.calls, [])  # 段内真实执行未开始
        # 审批恢复：polish 以被委托 bot 身份真实执行一次
        final = engine.resume(instance_id, {
            "type": "approval", "node_id": "gate", "decision": "approved",
            "actor": MANAGER,
        })
        self.assertEqual(final["status"], "completed")
        self.assertEqual(len(self.kernel.calls), 1)
        self.assertEqual(self.kernel.calls[0]["bot_id"], "bot-review")
        self.assertEqual(self.kernel.calls[0]["persona"], "你是评审专员")
        handoff_events = [e for e in engine.list_events(instance_id)
                          if e["event_type"] == "handoff_started"]
        self.assertEqual(len(handoff_events), 1)
        usage = engine.get_instance(instance_id)["usage"]
        self.assertEqual(usage["by_bot"]["bot-review"]["llm_calls"], 1)

    # ------------------------------------------------- 快照冻结 / 队列形态

    def test_handoff_scope_snapshot_freeze_and_live_persona(self):
        """scope 归属随实例冻结快照（恢复/重放不漂移），persona 取 bot 现值
        （与 bot_step 同一规则）。"""
        self.seed_user()
        self.add_reviewer()
        engine = self.handoff_engine()
        definition = self.approved_definition(engine)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        instance_id = summary["instance_id"]
        # 发起后 bot 被改 scope/persona：scope 按快照，persona 按现值
        self.add_reviewer(scope="personal", scope_id="", persona="改行后的 persona")
        final = engine.resume(instance_id, {
            "type": "slot_fill", "node_id": "collect", "values": {"topic": "t"},
        })
        self.assertEqual(final["status"], "completed")
        kwargs = self.kernel.calls[0]
        self.assertEqual(kwargs["user"]["department"], "质量部")  # 快照冻结
        self.assertEqual(kwargs["persona"], "改行后的 persona")  # 与 bot_step 同源

    def test_handoff_queue_mode_no_new_task_kind(self):
        """队列部署形态：委托不引入新队列任务/挂起原因——段内节点仍在引擎
        循环内联执行（kernel 同步调用），无 workflow_bot_step 派发。"""
        self.seed_user()
        self.add_reviewer()
        dispatches: list[tuple[str, dict]] = []

        def _dispatch(kind, payload):
            dispatches.append((kind, dict(payload)))

        engine = self.handoff_engine(dispatcher=_dispatch)
        definition = self.approved_definition(engine)
        summary = self.run_through(engine, definition)
        self.assertEqual(summary["status"], "completed")
        kinds = {kind for kind, _ in dispatches}
        self.assertNotIn("workflow_bot_step", kinds)
        # start_instance 内联同步跑完，无任何队列任务（委托不新增任务形态）
        self.assertEqual(dispatches, [])
        self.assertEqual(len(self.kernel.calls), 1)
        self.assertEqual(self.kernel.calls[0]["bot_id"], "bot-review")

    def test_handoff_absent_workflow_unchanged_with_gate_on(self):
        """缺省零行为变化钉子：双门禁全开但 DSL 无 handoff —— 无委托事件、
        llm 走默认 chat 面、快照无委托条目。"""
        self.seed_user()
        self.add_reviewer()
        engine = self.handoff_engine()
        dsl = {
            "name": "no-handoff",
            "nodes": [
                {"id": "one", "type": "llm_step", "prompt": "第一步"},
                {"id": "two", "type": "tool_step", "tool": "test.echo"},
            ],
            "edges": [{"from": "one", "to": "two"}],
        }
        definition = self.approved_definition(engine, dsl)
        summary = engine.start_instance(definition["id"], user=MEMBER)
        self.assertEqual(summary["status"], "completed")
        instance_id = summary["instance_id"]
        events = self.event_types(engine, instance_id)
        self.assertNotIn("handoff_started", events)
        self.assertEqual(self.chat.calls, 1)
        self.assertEqual(self.kernel.calls, [])
        self.assertEqual(engine.get_instance(instance_id)["scope_snapshot"]["bots"], {})


if __name__ == "__main__":
    unittest.main()
