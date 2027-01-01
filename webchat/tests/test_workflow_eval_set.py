"""多 bot 三跳链路评测集 runner（task: multi-bot-eval-3hop · 评测资产）。

只消费 ``webchat/evals/workflows/`` 下的评测资产（workflow 定义 fixture +
场景 JSON），对产品代码零改动。全部断言机械可判（字符串/计数/结构相等、
Decimal 重算、事件序），不依赖 LLM 主观打分；所有 LLM 交互由 ScriptedKernel
按场景脚本回复（零真实 token），链路走真实 Worker + InMemoryJobQueue 队列形态。

场景文件 vocabulary：
- steps: start / drain / slot_fill / approve / reject / topup / run / crash /
  snapshot / redeliver / assert（每步可带 expect 内联断言，失败时报出步骤序号）；
- assertions: status / suspend_reason / current_node / node_states /
  events_present / events_absent / event_order / events_seq_strictly_increasing /
  event_counts / event_payload / journal / tool_calls / kernel_calls /
  kernel_identity / question_contains / dispatched_sequence /
  dispatched_count_by_node / dispatched_input_hash_stable /
  dispatch_evidence_raw_fact / amount_triangle /
  deterministic_state_not_contains / bot_result_events / usage /
  pending_approvals / definition_visibility / scope_snapshot_bots /
  no_dispatch_to_foreign_bots / instance_created_by /
  same_instance_id_on_restart / snapshot_equal / instance_budget。

runner 额外强制两条全局纪律：引擎 FakeChat 全程零调用（评测不花真实 LLM token）；
每条失败信息以 ``[场景id/变体]`` 开头指明坏在哪一步（P2 可读性）。
"""

from __future__ import annotations

import copy
import json
import shutil
import tempfile
import unittest
import uuid
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from types import SimpleNamespace

from webchat.db import connect, init_db
from webchat.jobs import InMemoryJobQueue, Job, new_job
from webchat.workflow import (
    WorkflowEngine,
    WorkflowError,
    parse_dsl,
)
from webchat.worker import Worker

ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = ROOT / "evals" / "workflows"
SCENARIO_DIR = EVAL_DIR / "scenarios"


# ---------------------------------------------------------------- fakes


class CountingChat:
    """llm_step 用的 chat stub：链路 DSL 不含 llm_step，全程必须零调用。"""

    model = "fake-model"

    def __init__(self):
        self.calls = 0

    def complete(self, system, prompt, *, max_tokens=1000, **_kw):
        self.calls += 1
        return "评测链路不应触发 llm_step"


class FakeKB:
    def __init__(self):
        self.cfg = {"workflow": {"enabled": True}}


class FakeTools:
    """确定性工具面：记录调用，按场景脚本返回 content。"""

    def __init__(self, responses=None, known=("test.echo", "test.submit")):
        self.responses = dict(responses or {})
        self.known = set(known) | set(self.responses)
        self.calls: list[tuple[str, dict]] = []

    def list_tools(self):
        return [SimpleNamespace(name=name) for name in sorted(self.known)]

    def call(self, name, arguments):
        self.calls.append((name, dict(arguments or {})))
        content = self.responses.get(name, f"ok:{name}")
        return SimpleNamespace(ok=True, is_error=False, content=content, structured={"echo": arguments})


class ScriptedKernel:
    """bot LLM stub：按 bot_id 脚本化回复（str 或按次序的 str 列表）。

    "__FAIL__" = 注入故障（kernel.run 抛异常，模拟下游 bot 网关失败）。
    记录每次调用的 bot_id/question/persona/user 供断言取证。
    """

    def __init__(self, replies_by_bot_id: dict[str, object]):
        self.replies = dict(replies_by_bot_id)
        self.calls: list[dict] = []

    def run(self, **kwargs):
        bot_id = str(kwargs.get("bot_id") or "")
        if bot_id not in self.replies:
            raise AssertionError(f"评测脚本缺少 bot {bot_id!r} 的回复脚本（资产配置错误）")
        script = self.replies[bot_id]
        if isinstance(script, list):
            if not script:
                raise AssertionError(f"bot {bot_id!r} 的回复脚本已用尽（评测脚本配置错误）")
            reply = script.pop(0)
        else:
            reply = script
        self.calls.append(
            {
                "bot_id": bot_id,
                "question": str(kwargs.get("question") or ""),
                "persona": str(kwargs.get("persona") or ""),
                "user": dict(kwargs.get("user") or {}),
            }
        )
        if reply == "__FAIL__":
            raise RuntimeError("评测注入的下游 bot 故障（模拟 LLM 网关超时）")
        return SimpleNamespace(answer=str(reply or ""), citations=[], trace=[], meta={})


class FakeBots:
    """与引擎 BotStore 的 get/find_by_name 同形的最小 bot store（id 与 name 双键）。"""

    def __init__(self, bots: dict[str, dict]):
        self._bots: dict[str, dict] = {}
        for bot in bots.values():
            self._bots[str(bot.get("name") or "")] = bot
            self._bots[str(bot.get("id") or "")] = bot

    def get(self, ref):
        return self._bots.get(ref)

    def find_by_name(self, name):
        for bot in self._bots.values():
            if bot.get("name") == name:
                return bot
        return None


def _deep_merge(base: dict, patch: dict) -> dict:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


class EvalCheckError(AssertionError):
    """单条机械断言失败（消息带场景/变体/检查名与实际值）。"""


class Harness:
    """单变体评测执行器：真实 Worker + InMemoryJobQueue + 引擎（全部 in-process）。"""

    def __init__(self, label: str, fixture: dict, users: dict, bots: dict, variant: dict):
        self.label = label
        self._variant = variant
        self.tmp = Path(tempfile.mkdtemp(prefix=f"wf-eval-{label.replace('/', '_')}-"))
        self.db_path = self.tmp / "webchat.sqlite3"
        init_db(self.db_path)
        self.users = {name: dict(u) for name, u in users.items()}
        self._seed_users()
        self.bot_defs = dict(bots["bots"])
        self.bots = FakeBots(self.bot_defs)
        # 场景脚本按 bot name 编写 → 转 bot id 键
        replies = {}
        for name, script in (variant.get("kernel_replies") or {}).items():
            bot = self.bot_defs.get(name)
            if bot is None:
                raise EvalCheckError(f"[{label}] kernel_replies 引用了未定义的 bot {name!r}")
            replies[str(bot["id"])] = copy.deepcopy(script)
        self.kernel = ScriptedKernel(replies)
        self.chat = CountingChat()
        self.tools = FakeTools(responses=variant.get("tool_responses"))
        self.progress: list[str] = []
        self.queue = InMemoryJobQueue()
        self.worker = Worker.__new__(Worker)
        self.worker.settings = SimpleNamespace(db_path=self.db_path)
        self.worker.queue = self.queue
        dsl = copy.deepcopy(
            {k: v for k, v in fixture.items() if k not in ("_comment", "eval_scenarios")}
        )
        _deep_merge(dsl, copy.deepcopy(variant.get("dsl_patch") or {}))
        self.dsl = dsl
        self.engine = WorkflowEngine(
            self.db_path,
            settings=SimpleNamespace(workflow_engine_enabled=True),
            kb=FakeKB(),
            chat=self.chat,
            tools=self.tools,
            kernel=self.kernel,
            bots=self.bots,
            sandbox=None,
            progress_poster=lambda instance, message: self.progress.append(message),
            escalation_handler=lambda instance, event: None,
            bot_step_dispatcher=self.worker._enqueue_engine_job,
        )
        self.worker.workflow_engine = self.engine
        self.definition = self._lifecycle()
        self.instance_ids: list[str] = []
        self.snapshots: dict[str, dict] = {}
        self.bot_job_payloads: list[dict] = []
        self.job_failures: list[dict] = []
        self.last_summary: dict = {}

    # ------------------------------------------------------------- setup

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed_users(self):
        conn = connect(self.db_path)
        try:
            with conn:
                for user in self.users.values():
                    conn.execute(
                        "INSERT OR IGNORE INTO users(id, username, display_name, password_hash,"
                        " department, role, created_at) VALUES(?,?,?,?,?,?,?)",
                        (user["id"], user["username"], user["username"], "x",
                         user.get("department", ""), user.get("role", "member"),
                         "2027-01-01T00:00:00"),
                    )
        finally:
            conn.close()

    def _lifecycle(self) -> dict:
        """draft → approved → promoted（部门级工作流由部门 manager 起草并批准：
        approve 要求 owner/admin，promote 要求 scope 匹配的 manager —— 两个门
        都落在 finance_manager 身上）；实例由部门员工 requester 发起。"""
        engine = self.engine
        definition = engine.create_definition(
            self.users["finance_manager"],
            self.dsl,
            scope="department",
            scope_id="财务部",
            eval_scenarios=copy.deepcopy(_FIXTURE["eval_scenarios"]),
        )
        engine.approve_definition(definition["id"], self.users["finance_manager"])
        promoted = engine.promote_definition(definition["id"], self.users["finance_manager"])
        if promoted.get("status") != "promoted":
            raise EvalCheckError(f"[{self.label}] 定义未 promoted：{promoted.get('status')}")
        return engine.get_definition(definition["id"])

    # ------------------------------------------------------------- steps

    def summary(self) -> dict:
        instance_id = self.instance_ids[-1]
        return self.engine.instance_summary(self.engine.get_instance(instance_id))

    def run_steps(self, steps: list[dict]):
        for index, step in enumerate(steps):
            do = str(step.get("do") or "")
            self._step(step, context=f"step#{index}({do})")

    def _step(self, step: dict, context: str):
        do = str(step.get("do") or "")
        handler = getattr(self, f"_do_{do}", None)
        if handler is None:
            raise EvalCheckError(f"[{self.label}] {context}: 未知 step 类型 {do!r}")
        handler(step)
        expect = step.get("expect")
        if expect:
            self._check_expect(expect, context)

    def _check_expect(self, expect: dict, context: str):
        summary = self.summary()
        for key, expected in expect.items():
            attr = {"status": "status", "suspend_reason": "suspend_reason",
                    "current_node": "current_node_id"}.get(key, key)
            actual = summary.get(attr)
            if actual != expected:
                raise EvalCheckError(
                    f"[{self.label}] {context}: 期望 {key}={expected!r}，实际 {actual!r}"
                    f"（完整摘要 status={summary.get('status')!r}"
                    f" suspend_reason={summary.get('suspend_reason')!r}"
                    f" current_node={summary.get('current_node_id')!r}）"
                )

    def _enqueue_run(self):
        instance_id = self.instance_ids[-1]
        self.queue.enqueue(
            new_job(
                self.users["requester"]["id"],
                "",
                kind="workflow_run",
                payload={"instance_id": instance_id,
                         "definition_id": self.definition["id"]},
            )
        )

    def _drain(self):
        while True:
            job = self.queue.dequeue(timeout=0)
            if job is None:
                break
            if job.kind == "workflow_bot_step":
                self.bot_job_payloads.append(dict(job.payload or {}))
            try:
                self.worker.process(job)
            except Exception as exc:  # noqa: BLE001 - 注入故障会从 kernel 冒出
                self.job_failures.append(
                    {"kind": job.kind, "payload": dict(job.payload or {}),
                     "error": f"{type(exc).__name__}: {exc}"}
                )

    def _do_start(self, step: dict):
        user = self.users[step["user"]]
        summary = self.engine.create_instance(
            self.definition["id"],
            user=user,
            inputs=copy.deepcopy(self._variant["inputs"]),
        )
        self.instance_ids.append(str(summary["instance_id"]))
        self._enqueue_run()

    def _do_start_again(self, step: dict):
        self._do_start(step)

    def _do_drain(self, step: dict):
        self._drain()

    def _do_slot_fill(self, step: dict):
        # 槽位值取变体级 slot_fill 块（node + values）；step 可覆盖。
        spec = dict(self._variant.get("slot_fill") or {})
        spec.update({k: v for k, v in step.items() if k in {"node", "values"}})
        self.engine.record_resume(self.instance_ids[-1], {
            "type": "slot_fill",
            "node_id": spec["node"],
            "values": dict(spec["values"]),
        })
        self._enqueue_run()
        self._drain()

    def _do_approve(self, step: dict):
        self._resume_approval(step, "approved")

    def _do_reject(self, step: dict):
        self._resume_approval(step, "rejected")

    def _resume_approval(self, step: dict, decision: str):
        actor = self.users[step["actor"]]
        self.engine.record_resume(self.instance_ids[-1], {
            "type": "approval",
            "node_id": step.get("node") or "gate",
            "decision": decision,
            "reason": str(step.get("reason") or ""),
            "actor": dict(actor),
        })
        self._enqueue_run()
        self._drain()

    def _do_topup(self, step: dict):
        self.engine.record_resume(self.instance_ids[-1], {
            "type": "budget_topup",
            "add_llm_calls": int(step.get("add_llm_calls") or 0),
            "add_total_tokens": int(step.get("add_total_tokens") or 0),
        })
        self._enqueue_run()
        self._drain()

    def _do_run(self, step: dict):
        self.engine.run(self.instance_ids[-1])

    def _do_crash(self, step: dict):
        """进程死亡模拟（P9 恢复前提）：运行态/挂起态丢失（status/suspend_reason
        清零，等价进程内存消失），DB 持久层（journal/事件/node_states）完整保留。
        不清 node_states——生产崩溃不会抹掉已落库的行；若连 states 一起抹，
        上游节点会因 slots 漂移带新 input_hash 重执行（spec 规则 1 的行为，
        另见域记事本产品观察）。"""
        conn = connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    "UPDATE workflow_instances SET status='running', suspend_reason=''"
                    " WHERE id=?",
                    (self.instance_ids[-1],),
                )
        finally:
            conn.close()

    def _do_snapshot(self, step: dict):
        name = str(step["name"])
        bucket = self.snapshots.setdefault(name, {})
        if step["what"] == "journal":
            bucket["journal"] = self._journal_tuples()
        else:
            bucket["events"] = json.dumps(self._events(), ensure_ascii=False, sort_keys=True)

    def _do_redeliver(self, step: dict):
        """同 payload 重投递 workflow_bot_step 任务（模拟租约到期重投）。"""
        node = step["node"]
        payloads = [p for p in self.bot_job_payloads if p.get("node_id") == node]
        if not payloads:
            raise EvalCheckError(
                f"[{self.label}] redeliver: 没有捕获到节点 {node!r} 的 bot 任务"
            )
        for payload in payloads:
            self.queue.enqueue(
                Job(
                    id=f"job_redeliver_{node}_{uuid.uuid4().hex[:8]}",
                    user_id=str(payload.get("user_id") or ""),
                    conversation_id=str(payload.get("conversation_id") or ""),
                    kind="workflow_bot_step",
                    payload=dict(payload),
                )
            )
        self._drain()

    def _do_assert(self, step: dict):
        self.evaluate(step.get("assertions") or [])

    # ----------------------------------------------------------- reads

    def _events(self) -> list[dict]:
        return self.engine.list_events(self.instance_ids[-1])

    def _journal_tuples(self) -> list[tuple]:
        return [
            (e.position, e.node_id, e.input_hash, e.status,
             json.dumps(e.output, ensure_ascii=False, sort_keys=True))
            for e in self.engine.list_journal(self.instance_ids[-1])
        ]

    def _dispatched(self, node: str | None = None) -> list[dict]:
        events = [
            e for e in self._events() if e["event_type"] == "bot_step_dispatched"
        ]
        if node is not None:
            events = [e for e in events if (e.get("payload") or {}).get("node_id") == node]
        return events

    def _journal_latest(self, node: str):
        entries = [e for e in self.engine.list_journal(self.instance_ids[-1])
                   if e.node_id == node]
        return entries[-1] if entries else None

    def _kernel_calls(self, bot_id: str) -> list[dict]:
        return [c for c in self.kernel.calls if c["bot_id"] == bot_id]

    def _bot_id(self, name: str) -> str:
        bot = self.bot_defs.get(name)
        if bot is None:
            raise EvalCheckError(f"[{self.label}] 未定义的 bot {name!r}")
        return str(bot["id"])

    def _scripted_reply(self, name: str) -> str:
        script = (self._variant.get("kernel_replies") or {}).get(name)
        if script is None:
            raise EvalCheckError(f"[{self.label}] bot {name!r} 没有脚本回复")
        if isinstance(script, list):
            script = script[0] if script else ""
        return str(script)

    # ------------------------------------------------------- assertions

    def evaluate(self, assertions: list[dict]):
        for assertion in assertions:
            check = str(assertion.get("check") or "")
            method = getattr(self, f"_check_{check}", None)
            if method is None:
                raise EvalCheckError(f"[{self.label}] 未知断言类型 {check!r}")
            # 无 expect 键的断言（如 snapshot_equal）从断言对象本身取参数。
            arg = assertion.get("expect")
            if arg is None:
                arg = assertion
            try:
                method(arg)
            except EvalCheckError:
                raise
            except AssertionError as exc:
                raise EvalCheckError(f"[{self.label}] check {check}: {exc}") from exc

    def _fail(self, check: str, detail: str):
        raise EvalCheckError(f"[{self.label}] check {check}: {detail}")

    def _check_status(self, expect):
        actual = self.summary().get("status")
        if actual != expect:
            self._fail("status", f"期望 {expect!r}，实际 {actual!r}")

    def _check_suspend_reason(self, expect):
        actual = self.summary().get("suspend_reason") or ""
        if actual != expect:
            self._fail("suspend_reason", f"期望 {expect!r}，实际 {actual!r}")

    def _check_current_node(self, expect):
        actual = self.summary().get("current_node_id")
        if actual != expect:
            self._fail("current_node", f"期望 {expect!r}，实际 {actual!r}")

    def _check_node_states(self, expect):
        states = self.engine.get_instance(self.instance_ids[-1])["node_states"]
        for node, expected in expect.items():
            actual = states.get(node)
            if actual != expected:
                self._fail(
                    "node_states",
                    f"节点 {node} 期望 {expected!r}，实际 {actual!r}（全部：{states}）",
                )

    def _check_events_present(self, expect):
        events = self._events()
        for item in expect:
            etype = item["type"]
            node = item.get("node")
            hit = any(
                e["event_type"] == etype
                and (node is None or (e.get("payload") or {}).get("node_id") == node)
                for e in events
            )
            if not hit:
                self._fail("events_present", f"缺少事件 {etype}@{node}")

    def _check_events_absent(self, expect):
        events = self._events()
        for item in expect:
            etype = item["type"]
            node = item.get("node")
            hit = [
                e for e in events
                if e["event_type"] == etype
                and (node is None or (e.get("payload") or {}).get("node_id") == node)
            ]
            if hit:
                self._fail("events_absent", f"不应出现事件 {etype}@{node}，实际 {len(hit)} 条")

    @staticmethod
    def _event_matches(event: dict, token: str) -> bool:
        if "@" in token:
            etype, node = token.split("@", 1)
            payload = event.get("payload") or {}
            return event["event_type"] == etype and str(payload.get("node_id") or "") == node
        return event["event_type"] == token

    def _check_event_order(self, expect):
        events = self._events()
        cursor = 0
        for token in expect:
            found = None
            while cursor < len(events):
                if self._event_matches(events[cursor], token):
                    found = cursor
                    cursor += 1
                    break
                cursor += 1
            if found is None:
                self._fail(
                    "event_order",
                    f"按序找不到事件 {token!r}（已消费到 seq 游标 {cursor}；"
                    f"实际事件序：{[e['event_type'] for e in events]}）",
                )

    def _check_events_seq_strictly_increasing(self, expect):
        seqs = [int(e["seq"]) for e in self._events()]
        if any(b <= a for a, b in zip(seqs, seqs[1:])):
            self._fail("events_seq_strictly_increasing", f"seq 非严格递增：{seqs}")

    def _check_event_counts(self, expect):
        events = self._events()
        for token, expected in expect.items():
            actual = sum(1 for e in events if self._event_matches(e, token))
            if actual != expected:
                self._fail("event_counts", f"{token} 期望 {expected} 条，实际 {actual} 条")

    def _check_event_payload(self, expect):
        etype = expect["type"]
        node = expect.get("node")
        hits = [
            e for e in self._events()
            if e["event_type"] == etype
            and (node is None or (e.get("payload") or {}).get("node_id") == node)
        ]
        if not hits:
            self._fail("event_payload", f"找不到事件 {etype}@{node}")
        payload = hits[0].get("payload") or {}
        for key, expected in expect.items():
            if key in {"type", "node"}:
                continue
            if key == "reason_contains":
                actual = str(payload.get("reason") or "")
                if expected not in actual:
                    self._fail("event_payload", f"reason 未包含 {expected!r}：{actual!r}")
            elif key == "usage_llm_calls":
                actual = int((payload.get("usage") or {}).get("llm_calls") or 0)
                if actual != expected:
                    self._fail("event_payload", f"usage.llm_calls 期望 {expected}，实际 {actual}")
            else:
                actual = payload.get(key)
                if actual != expected:
                    self._fail(
                        "event_payload",
                        f"{etype}.{key} 期望 {expected!r}，实际 {actual!r}（payload：{payload}）",
                    )

    def _check_journal(self, expect):
        for node, want in expect.items():
            entry = self._journal_latest(node)
            if want.get("absent"):
                if entry is not None:
                    self._fail("journal", f"节点 {node} 不应有 journal 条目，实际有 {entry.status}")
                continue
            if entry is None:
                self._fail("journal", f"节点 {node} 没有 journal 条目")
            if want.get("status") and entry.status != want["status"]:
                self._fail(
                    "journal",
                    f"节点 {node} 期望 status={want['status']!r}，实际 {entry.status!r}",
                )
            output = entry.output if isinstance(entry.output, dict) else {}
            if "answer" in want and output.get("answer") != want["answer"]:
                self._fail(
                    "journal",
                    f"节点 {node} 的 answer 与脚本回复不一致：\n期望 {want['answer']!r}\n实际 {output.get('answer')!r}",
                )
            if "output" in want:
                actual = entry.output
                if actual != want["output"]:
                    self._fail(
                        "journal",
                        f"节点 {node} 期望 output={want['output']!r}，实际 {actual!r}",
                    )
            if "error_contains" in want:
                error = str(output.get("error") or "")
                if want["error_contains"] not in error:
                    self._fail(
                        "journal",
                        f"节点 {node} 的 error 未包含 {want['error_contains']!r}：{error!r}",
                    )

    def _check_tool_calls(self, expect):
        tool = expect["tool"]
        calls = [(name, args) for name, args in self.tools.calls if name == tool]
        expected_count = int(expect.get("count", len(calls)))
        if len(calls) != expected_count:
            self._fail(
                "tool_calls",
                f"工具 {tool} 期望 {expected_count} 次调用，实际 {len(calls)} 次"
                f"（全部：{self.tools.calls}）",
            )
        for key, expected in (expect.get("args_contains") or {}).items():
            for _, args in calls:
                actual = args.get(key)
                if isinstance(expected, str) and isinstance(actual, str):
                    ok = expected in actual
                else:
                    ok = actual == expected
                if not ok:
                    self._fail(
                        "tool_calls",
                        f"工具 {tool} 参数 {key} 期望包含 {expected!r}，实际 {actual!r}",
                    )

    def _check_kernel_calls(self, expect):
        for bot_id, expected in expect.items():
            actual = len(self._kernel_calls(bot_id))
            if actual != expected:
                self._fail(
                    "kernel_calls",
                    f"bot {bot_id} 期望 {expected} 次 LLM 调用，实际 {actual} 次"
                    f"（全部：{[c['bot_id'] for c in self.kernel.calls]}）",
                )

    def _check_kernel_identity(self, expect):
        for item in expect:
            bot_id = self._bot_id(item["bot"])
            calls = self._kernel_calls(bot_id)
            if not calls:
                self._fail("kernel_identity", f"bot {bot_id} 没有 LLM 调用")
            for call in calls:
                user = call["user"]
                if "user_id" in item and user.get("id") != item["user_id"]:
                    self._fail(
                        "kernel_identity",
                        f"bot {bot_id} 期望 user.id={item['user_id']!r}（权限不继承），"
                        f"实际 {user.get('id')!r}",
                    )
                if "department" in item and user.get("department") != item["department"]:
                    self._fail(
                        "kernel_identity",
                        f"bot {bot_id} 期望 department={item['department']!r}（自身 scope），"
                        f"实际 {user.get('department')!r}",
                    )
                if "persona_contains" in item and item["persona_contains"] not in call["persona"]:
                    self._fail(
                        "kernel_identity",
                        f"bot {bot_id} 期望 persona 含 {item['persona_contains']!r}，"
                        f"实际 {call['persona']!r}",
                    )

    def _check_question_contains(self, expect):
        for item in expect:
            bot_id = self._bot_id(item["bot"])
            calls = self._kernel_calls(bot_id)
            if not calls:
                self._fail("question_contains", f"bot {bot_id} 没有 LLM 调用")
            texts = list(item.get("texts") or [])
            if "kernel_reply_of" in item:
                texts.append(self._scripted_reply(item["kernel_reply_of"]))
            for call in calls:
                for text in texts:
                    if text not in call["question"]:
                        self._fail(
                            "question_contains",
                            f"bot {bot_id} 的 question 未包含 {text!r}\n（question：{call['question']!r}）",
                        )

    def _check_dispatched_sequence(self, expect):
        nodes = [
            str((e.get("payload") or {}).get("node_id") or "") for e in self._dispatched()
        ]
        if nodes != list(expect):
            self._fail(
                "dispatched_sequence",
                f"期望派发序 {list(expect)}，实际 {nodes}（依赖序逐跳派发被破坏）",
            )

    def _check_dispatched_count_by_node(self, expect):
        actual: dict[str, int] = {}
        for e in self._dispatched():
            node = str((e.get("payload") or {}).get("node_id") or "")
            actual[node] = actual.get(node, 0) + 1
        for node, expected in expect.items():
            got = actual.get(node, 0)
            if got != expected:
                self._fail(
                    "dispatched_count_by_node",
                    f"节点 {node} 期望派发 {expected} 次，实际 {got} 次（全部：{actual}）",
                )

    def _check_dispatched_input_hash_stable(self, expect):
        node = expect["node"]
        hashes = {
            str((e.get("payload") or {}).get("input_hash") or "") for e in self._dispatched(node)
        }
        if len(hashes) != 1:
            self._fail(
                "dispatched_input_hash_stable",
                f"节点 {node} 的派发 input_hash 不唯一：{hashes}（同输入重派发应幂等）",
            )

    def _check_dispatch_evidence_raw_fact(self, expect):
        for item in expect:
            hop = item["hop"]
            dispatched = self._dispatched(hop)
            if not dispatched:
                self._fail("dispatch_evidence_raw_fact", f"节点 {hop} 没有派发事件")
            payload = dispatched[-1].get("payload") or {}
            value: object = payload
            for part in str(item["path"]).split("."):
                container = value.get(part) if isinstance(value, dict) else None
                if container is None and part not in (value if isinstance(value, dict) else {}):
                    self._fail(
                        "dispatch_evidence_raw_fact",
                        f"节点 {hop} 派发证据缺少路径 {item['path']}（payload keys："
                        f"{sorted(payload.keys())}）",
                    )
                value = container
            if "equals_kernel_reply_of" in item:
                expected = self._scripted_reply(item["equals_kernel_reply_of"])
                what = f"上游 bot {item['equals_kernel_reply_of']} 的脚本回复原文"
            else:
                expected = item["equals"]
                what = "期望值"
            if value != expected:
                self._fail(
                    "dispatch_evidence_raw_fact",
                    f"节点 {hop} 的证据路径 {item['path']} 应等于{what}：\n"
                    f"期望 {expected!r}\n实际 {value!r}\n"
                    f"（raw-fact 直传被破坏：证据被总结/改写）",
                )

    def _check_amount_triangle(self, expect):
        total = str(expect["total"])
        slots = {k: str(v) for k, v in (expect.get("slots") or {}).items()}
        # ① 表单确定性计算结果（transform journal 产物）
        entry = self._journal_latest("total")
        if entry is None or entry.output != total:
            self._fail(
                "amount_triangle",
                f"transform 合计期望 {total!r}，实际 {(entry.output if entry else None)!r}",
            )
        # ② 上游提取合计（上游 bot 脚本回复原文含该金额）
        upstream_reply = self._scripted_reply(expect["upstream_kernel_bot"])
        if total not in upstream_reply:
            self._fail(
                "amount_triangle",
                f"上游 bot {expect['upstream_kernel_bot']} 的提取原文不含合计 {total!r}：{upstream_reply!r}",
            )
        # ③ 下游收到合计（下游 bot 的 question 与派发证据）
        downstream_name = expect["downstream_bot"]
        downstream_id = self._bot_id(downstream_name)
        calls = self._kernel_calls(downstream_id)
        if not calls:
            self._fail("amount_triangle", f"下游 bot {downstream_id} 没有调用")
        for call in calls:
            if total not in call["question"]:
                self._fail(
                    "amount_triangle",
                    f"下游 bot 收到的合计不是 {total!r}（question：{call['question']!r}）",
                )
        downstream_node = next(
            (
                str(node.get("id") or "") for node in self.dsl.get("nodes", [])
                if node.get("bot") == downstream_name
                or (node.get("params") or {}).get("bot") == downstream_name
            ),
            None,
        )
        dispatched = self._dispatched(downstream_node) if downstream_node else []
        if not dispatched:
            self._fail("amount_triangle", f"找不到下游 {downstream_node} 的派发事件")
        payload = dispatched[-1].get("payload") or {}
        evidence_slots = {
            k: str(v)
            for k, v in ((payload.get("evidence") or {}).get("slots") or {}).items()
        }
        for key, expected in slots.items():
            if evidence_slots.get(key) != expected:
                self._fail(
                    "amount_triangle",
                    f"下游证据槽位 {key} 期望 {expected!r}，实际 {evidence_slots.get(key)!r}",
                )
        # ④ Decimal 重算复核：槽位求和（ROUND_HALF_UP, 2 位）必须等于合计
        values = [Decimal(v) for k, v in sorted(slots.items()) if k.startswith("amount_")]
        recomputed = sum(values, Decimal("0")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if str(recomputed) != total:
            self._fail(
                "amount_triangle",
                f"Decimal 重算槽位得 {recomputed}，与合计 {total!r} 不一致（三处金额不等）",
            )

    def _check_deterministic_state_not_contains(self, expect):
        """探针文本不得出现在任何引擎侧确定性状态（bot 自己的 answer 除外）。"""
        text = str(expect)
        haystacks: list[tuple[str, str]] = []
        bot_node_ids = {
            n["id"] for n in self.dsl.get("nodes", [])
            if n.get("bot") or (n.get("params") or {}).get("bot")
        }
        for entry in self.engine.list_journal(self.instance_ids[-1]):
            output = entry.output
            if entry.node_id in bot_node_ids and isinstance(output, dict):
                output = {k: v for k, v in output.items() if k != "answer"}
            haystacks.append(
                (f"journal[{entry.node_id}].output",
                 json.dumps(output, ensure_ascii=False, sort_keys=True)),
            )
        for name, args in self.tools.calls:
            haystacks.append((f"tool[{name}].args", json.dumps(args, ensure_ascii=False)))
        for e in self._dispatched():
            payload = e.get("payload") or {}
            evidence = payload.get("evidence") or {}
            haystacks.append(
                (f"dispatched[{payload.get('node_id')}].evidence",
                 json.dumps({"inputs": evidence.get("inputs"), "slots": evidence.get("slots")},
                            ensure_ascii=False, sort_keys=True)),
            )
        for where, blob in haystacks:
            if text in blob:
                self._fail(
                    "deterministic_state_not_contains",
                    f"探针 {text!r} 泄漏进引擎侧确定性状态 {where}（LLM 输出回流了金额/数据路径）",
                )

    def _check_bot_result_events(self, expect):
        node = expect["node"]
        count = sum(
            1 for e in self._events()
            if e["event_type"] == "bot_step_result"
            and (e.get("payload") or {}).get("node_id") == node
        )
        if count != int(expect["count"]):
            self._fail(
                "bot_result_events",
                f"节点 {node} 期望 bot_step_result 事件 {expect['count']} 条，实际 {count} 条",
            )

    def _check_provenance(self, expect):
        for item in expect:
            node = item["node"]
            entry = self._journal_latest(node)
            if entry is None:
                self._fail("provenance", f"节点 {node} 没有 journal 条目")
            provenance = (entry.output or {}).get("provenance") if isinstance(entry.output, dict) else None
            if not isinstance(provenance, dict):
                self._fail("provenance", f"节点 {node} 的产物缺 provenance：{entry.output!r}")
            for key in ("bot_id", "capability"):
                if key in item and provenance.get(key) != item[key]:
                    self._fail(
                        "provenance",
                        f"节点 {node} 的 provenance.{key} 期望 {item[key]!r}，"
                        f"实际 {provenance.get(key)!r}（provenance：{provenance}）",
                    )
            if "input_hash" in item and len(str(provenance.get("input_hash") or "")) != 8:
                self._fail(
                    "provenance",
                    f"节点 {node} 的 provenance.input_hash 应为 8 位摘要，"
                    f"实际 {provenance.get('input_hash')!r}",
                )

    def _check_usage(self, expect):
        usage = self.engine.get_instance(self.instance_ids[-1])["usage"]
        if "llm_calls" in expect and int(usage.get("llm_calls") or 0) != int(expect["llm_calls"]):
            self._fail(
                "usage",
                f"实例 llm_calls 期望 {expect['llm_calls']}，实际 {usage.get('llm_calls')}",
            )
        for bot_id, expected in (expect.get("by_bot") or {}).items():
            actual = int(((usage.get("by_bot") or {}).get(bot_id) or {}).get("llm_calls") or 0)
            if actual != expected:
                self._fail(
                    "usage",
                    f"by_bot[{bot_id}] 期望 {expected} 次，实际 {actual} 次"
                    f"（by_bot：{usage.get('by_bot')}）",
                )
        for node, expected in (expect.get("by_node") or {}).items():
            actual = int(((usage.get("by_node") or {}).get(node) or {}).get("llm_calls") or 0)
            if actual != expected:
                self._fail(
                    "usage",
                    f"by_node[{node}] 期望 {expected} 次，实际 {actual} 次"
                    f"（by_node：{usage.get('by_node')}）",
                )

    def _check_pending_approvals(self, expect):
        for row in expect:
            user = self.users[row["user"]]
            items = self.engine.pending_approvals(user)
            if len(items) != int(row["count"]):
                self._fail(
                    "pending_approvals",
                    f"用户 {row['user']}（{user.get('department')}）期望看到 "
                    f"{row['count']} 条待审批，实际 {len(items)} 条（可见性规则被破坏）",
                )
            if row.get("can_approve") is not None and items:
                actual = bool(items[0].get("can_approve"))
                if actual != bool(row["can_approve"]):
                    self._fail(
                        "pending_approvals",
                        f"用户 {row['user']} can_approve 期望 {row['can_approve']}，实际 {actual}",
                    )

    def _check_definition_visibility(self, expect):
        for row in expect:
            user = self.users[row["user"]]
            actual = self.engine.can_view_definition(user, self.definition)
            if actual != bool(row["visible"]):
                self._fail(
                    "definition_visibility",
                    f"用户 {row['user']} 对定义可见性期望 {row['visible']}，实际 {actual}",
                )

    def _check_scope_snapshot_bots(self, expect):
        snapshot = self.engine.get_instance(self.instance_ids[-1]).get("scope_snapshot") or {}
        bots = snapshot.get("bots") or {}
        nodes = sorted(bots.keys())
        if nodes != sorted(expect["nodes"]):
            self._fail(
                "scope_snapshot_bots",
                f"scope 快照节点期望 {sorted(expect['nodes'])}，实际 {nodes}",
            )
        bot_ids = sorted(str(b.get("bot_id") or "") for b in bots.values())
        if bot_ids != sorted(expect["bot_ids"]):
            self._fail(
                "scope_snapshot_bots",
                f"scope 快照 bot ids 期望 {sorted(expect['bot_ids'])}，实际 {bot_ids}",
            )

    def _check_no_dispatch_to_foreign_bots(self, expect):
        allowed = set(expect.get("bot_ids") or []) if isinstance(expect, dict) else None
        if allowed is None:
            snapshot = (
                self.engine.get_instance(self.instance_ids[-1]).get("scope_snapshot") or {}
            )
            allowed = {
                str(b.get("bot_id") or "") for b in (snapshot.get("bots") or {}).values()
            }
        dispatched_ids = [
            str((e.get("payload") or {}).get("bot_id") or "") for e in self._dispatched()
        ]
        foreign = [bid for bid in dispatched_ids if bid not in allowed]
        if foreign:
            self._fail(
                "no_dispatch_to_foreign_bots",
                f"链路外的 bot 被派发了：{sorted(set(foreign))}（允许：{sorted(allowed)}）",
            )

    def _check_instance_created_by(self, expect):
        actual = self.engine.get_instance(self.instance_ids[-1]).get("created_by")
        if actual != expect:
            self._fail("instance_created_by", f"期望 {expect!r}，实际 {actual!r}")

    def _check_same_instance_id_on_restart(self, expect):
        first = int(expect["first_index"])
        second = int(expect["second_index"])
        ids = self.instance_ids
        if len(ids) <= second:
            self._fail("same_instance_id_on_restart", f"实例数不足：{ids}")
        if ids[first] != ids[second]:
            self._fail(
                "same_instance_id_on_restart",
                f"同幂等键两次创建得到不同实例：{ids[first]} != {ids[second]}"
                "（重复提交产生了第二个实例，P9 幂等被破坏）",
            )

    def _check_snapshot_equal(self, expect):
        snapshot = self.snapshots.get(expect["snapshot"])
        if snapshot is None:
            self._fail("snapshot_equal", f"快照 {expect['snapshot']!r} 不存在")
        what = expect["what"]
        if what == "journal":
            current = self._journal_tuples()
        else:
            current = json.dumps(self._events(), ensure_ascii=False, sort_keys=True)
        if current != snapshot.get(what):
            if what == "journal":
                detail = f"之前：{snapshot.get(what)}\n现在：{current}"
            else:
                detail = "事件流在重跑后发生变化（append-only 被破坏）"
            self._fail("snapshot_equal", f"{what} 快照 {expect['snapshot']!r} 不一致：\n{detail}")

    def _check_instance_budget(self, expect):
        budget = self.engine.get_instance(self.instance_ids[-1]).get("budget") or {}
        if "max_llm_calls_after_topup" in expect:
            actual = int(budget.get("max_llm_calls") or 0)
            if actual != int(expect["max_llm_calls_after_topup"]):
                self._fail(
                    "instance_budget",
                    f"topup 后 max_llm_calls 期望 {expect['max_llm_calls_after_topup']}，"
                    f"实际 {actual}",
                )


# ---------------------------------------------------------------- tests

_FIXTURE: dict = {}
_USERS: dict = {}
_BOTS: dict = {}
_SCENARIOS: list[dict] = []


def _load_assets() -> None:
    global _FIXTURE, _USERS, _BOTS, _SCENARIOS
    if _FIXTURE:
        return
    _FIXTURE = json.loads((EVAL_DIR / "fixtures" / "expense-3hop.workflow.json").read_text(encoding="utf-8"))
    _USERS = json.loads((EVAL_DIR / "fixtures" / "users.json").read_text(encoding="utf-8"))
    _USERS = {k: v for k, v in _USERS.items() if not k.startswith("_")}
    _BOTS = json.loads((EVAL_DIR / "fixtures" / "bots.json").read_text(encoding="utf-8"))
    _SCENARIOS = sorted(SCENARIO_DIR.glob("*.json"))
    _SCENARIOS = [json.loads(p.read_text(encoding="utf-8")) for p in _SCENARIOS]


class WorkflowEvalSetTest(unittest.TestCase):
    """多 bot 三跳链路评测集：fixtures + 场景全绿（机械断言，零真实 LLM）。"""

    @classmethod
    def setUpClass(cls):
        _load_assets()

    # --------------------------------------------------------- 资产一致性

    def test_fixture_links_all_scenarios(self):
        """fixture 与场景集 1:1 对齐；DSL 可编译；每个场景可被 runner 消费。"""
        dsl = {k: v for k, v in _FIXTURE.items() if k not in ("_comment", "eval_scenarios")}
        spec = parse_dsl(dsl)
        self.assertEqual(spec.name, "expense-3hop")
        gate_ids = [s["id"] for s in _FIXTURE["eval_scenarios"]]
        file_ids = [s["id"] for s in _SCENARIOS]
        self.assertEqual(
            sorted(gate_ids), sorted(file_ids),
            f"fixture.eval_scenarios 与 scenarios/ 目录不一致：{sorted(gate_ids)} vs {sorted(file_ids)}",
        )
        for scenario in _SCENARIOS:
            with self.subTest(scenario=scenario["id"]):
                self.assertEqual(scenario["workflow"], "expense-3hop")
                self.assertEqual(scenario.get("mode"), "queue")
                self.assertTrue(scenario.get("variants"), "场景至少要有一个变体")
                for variant in scenario["variants"]:
                    self.assertIn("inputs", variant)
                    self.assertIn("kernel_replies", variant)
                    self.assertIn("steps", variant)
                    self.assertIn("assertions", variant)
        # 链路 DSL：三个 bot_step（三跳）+ 确定性金额/限额/审批/提交
        by_type: dict[str, int] = {}
        for node in dsl["nodes"]:
            by_type[node["type"]] = by_type.get(node["type"], 0) + 1
        self.assertEqual(by_type.get("bot_step"), 3, "链路必须正好三跳 bot_step")
        self.assertEqual(by_type.get("transform"), 1, "金额合计必须走确定性 transform（P2）")
        self.assertEqual(by_type.get("approval_gate"), 1)
        self.assertEqual(by_type.get("form_slot"), 1)
        irreversible = [n["id"] for n in dsl["nodes"] if n.get("irreversible")]
        self.assertEqual(irreversible, ["submit"], "提交必须声明 irreversible")

    def test_promote_gate_requires_eval_scenarios(self):
        """promote 机械门禁：无 eval 场景的定义不可 promoted（本 fixture 携带全量场景）。"""
        tmp = Path(tempfile.mkdtemp(prefix="wf-eval-gate-"))
        try:
            db_path = tmp / "webchat.sqlite3"
            init_db(db_path)
            conn = connect(db_path)
            try:
                with conn:
                    conn.execute(
                        "INSERT INTO users(id, username, display_name, password_hash,"
                        " department, role, created_at) VALUES(?,?,?,?,?,?,?)",
                        ("u-mgr-fin", "mgr_fin", "mgr_fin", "x", "财务部", "manager",
                         "2027-01-01T00:00:00"),
                    )
            finally:
                conn.close()
            engine = WorkflowEngine(
                db_path,
                settings=SimpleNamespace(workflow_engine_enabled=True),
                kb=FakeKB(),
            )
            dsl = {k: v for k, v in _FIXTURE.items() if k not in ("_comment", "eval_scenarios")}
            no_eval = engine.create_definition(
                {"id": "u-mgr-fin", "role": "manager", "department": "财务部"},
                copy.deepcopy(dsl), scope="department", scope_id="财务部",
            )
            engine.approve_definition(no_eval["id"], {"id": "u-mgr-fin", "role": "manager", "department": "财务部"})
            with self.assertRaises(WorkflowError) as ctx:
                engine.promote_definition(no_eval["id"], {"id": "u-mgr-fin", "role": "manager", "department": "财务部"})
            self.assertIn("eval", str(ctx.exception))
            # 携带全量场景的 fixture 定义可 promoted（ 门禁通过形态）；name+version 库层唯一，换名共存。
            dsl_with_eval = copy.deepcopy(dsl)
            dsl_with_eval["name"] = f"{dsl['name']}-with-eval"
            with_eval = engine.create_definition(
                {"id": "u-mgr-fin", "role": "manager", "department": "财务部"},
                dsl_with_eval, scope="department", scope_id="财务部",
                eval_scenarios=copy.deepcopy(_FIXTURE["eval_scenarios"]),
            )
            engine.approve_definition(with_eval["id"], {"id": "u-mgr-fin", "role": "manager", "department": "财务部"})
            promoted = engine.promote_definition(with_eval["id"], {"id": "u-mgr-fin", "role": "manager", "department": "财务部"})
            self.assertEqual(promoted["status"], "promoted")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # --------------------------------------------------------- 场景执行

    def test_all_scenarios_green(self):
        """消费 scenarios/ 下全部场景 JSON，机械断言全绿；评测零真实 LLM 调用。"""
        self.assertGreaterEqual(len(_SCENARIOS), 7, "评测场景不少于 7 个（任务门禁）")
        for scenario in _SCENARIOS:
            for variant in scenario["variants"]:
                with self.subTest(scenario=scenario["id"], variant=variant["label"]):
                    self._run_variant(scenario, variant)

    # ------------------------------------------------------- 单变体执行

    def _run_variant(self, scenario: dict, variant: dict):
        scenario_id = scenario["id"]
        label = f"{scenario_id}/{variant['label']}"
        dsl_patch = copy.deepcopy(scenario.get("dsl_patch") or {})
        merged = copy.deepcopy(variant)
        if dsl_patch:
            merged.setdefault("dsl_patch", {})
            _deep_merge(merged["dsl_patch"], dsl_patch)
        harness = Harness(label, _FIXTURE, _USERS, _BOTS, merged)
        try:
            harness.run_steps(merged["steps"])
            harness.evaluate(merged["assertions"])
            # 全局纪律：评测链路零真实 LLM（llm_step 未使用，chat 全程零调用）
            if harness.chat.calls:
                raise EvalCheckError(
                    f"[{label}] 评测纪律被破坏：链路触发了 {harness.chat.calls} 次 chat 调用"
                    "（评测必须只用 ScriptedKernel stub，P8 成本护栏）"
                )
        finally:
            harness.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
