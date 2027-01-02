"""Business workflow engine: versioned DSL, journal prefix replay, suspend/resume.

Spec: ``webchat/docs/backlog/task-workflow-bots.md``（阶段一 · 平台后端核心）。

分层（P6 接口先行）：

* 引擎本体是内置可信模块（同 ``webchat.plugins`` 的 trusted in-process 信任级），
  不做插件；调度器 / journal 重放器 / 状态机不开放第三方替换（P1/P9 核心面）。
* 节点 handler 是可插拔开放面：每种节点类型注册为一个
  ``Capability(kind="workflow_node", name=...)``，引擎只面向该协议编程；
  新增节点类型 = 注册一个新 capability（走第一方代码 + 评审）。

journal 前缀重放（P9，借鉴 tintinweb，评审报告三节 #1）——四条硬规则：

1. 恢复 = 按序重放 journal 前缀，遇第一个 input_hash 不匹配即停，其后全部真实执行
   （乱序复用 = 复用不同上游条件下的结果——禁止）；
2. 失败步永不重放为成功：journal 里 status=failed 的条目只被跳过、绝不复用其输出
   ——恢复一个死在第 N 步的运行就是为了重跑第 N 步；
3. 恢复运行中的节点不命中缓存（本引擎语义：崩溃/挂起中的步骤不写 journal 条目，
   重入时从真实执行开始）；
4. LLM 调用不需要确定性——journal 本身就是确定性边界（记录「输入→产物」映射）。

执行安全声明（沿用 tintinweb 的诚实格式，评审借用 #3）：
transform / condition 的表达式白名单是**确定性边界，不是安全边界**；
真正的安全边界是沙箱（script_step 走既有 SandboxRunner）与工具白名单
（tool_step 的工具名随 definition 版本冻结）。表达式解释器禁 eval，
只允许 Decimal 算术与 sum/min/max/round/abs/len 白名单函数。

挂起语义对齐 SK Process ``waitForExternalEvent``：approval_gate / form_slot /
实例预算耗尽统一为「等外部事件」的挂起原语，恢复 = ``resume(instance_id,
event_payload)`` 注入事件后重入执行循环；挂起等待坐在 DB 里，不占线程。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from .contracts import validate_contract
from .db import connect, is_integrity_error
from .util import dump_json, iso, load_json, new_id, utcnow

try:  # pragma: no cover - kb is always importable inside the checkout
    from kb.context_budget import estimate_tokens
except Exception:  # pragma: no cover
    def estimate_tokens(text: str | None) -> int:  # type: ignore[misc]
        return max(1, len(str(text or "")) // 2)

LOG = logging.getLogger("webchat.workflow")

VALID_SCOPES = {"personal", "department", "org"}
VALID_DEFINITION_STATUS = {"draft", "approved", "promoted", "rejected"}
VALID_INSTANCE_STATUS = {"running", "suspended", "completed", "failed", "cancelled"}
VALID_SUSPEND_REASONS = {
    "approval_pending",
    "form_slot_pending",
    "budget_exhausted",
    "bot_wait",
    "error_backoff",
    "suspend_timeout_escalated",
}
#: DSL 节点类型全集（与 §3 表一致；handler 经 capability 注册）。
NODE_TYPES = (
    "llm_step",
    "tool_step",
    "script_step",
    "transform",
    "form_slot",
    "approval_gate",
    "condition",
    "bot_step",
    "handoff",
)
#: 计入实例 LLM 预算（P8）的节点类型。
LLM_NODE_TYPES = frozenset({"llm_step", "bot_step"})
APPROVER_SPECS = frozenset({"manager(scope)", "admin"})
RESERVED_WORDS = frozenset({"and", "or", "not", "true", "false", "in"})
#: 引擎保留的变量命名空间（节点 id 不可占用，避免表达式/模板变量遮蔽）。
NODE_ID_FORBIDDEN = RESERVED_WORDS | frozenset({"inputs", "slots"})
EXPR_FUNCS = frozenset({"sum", "min", "max", "round", "abs", "len"})

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    # 节点级委托 handoff 的 dark launch 双门禁（沿阶段一模式，默认关）：
    # settings.workflow_handoff_enabled AND kb.config workflow.handoff_enabled。
    "handoff_enabled": False,
    "suspend_timeout_hours": 48,
    # 挂起超时策略：notify = 只写事件并调用升级钩子；cancel = 同时取消实例。
    "suspend_timeout_action": "notify",
    "max_nodes": 200,
    "default_budget": {"max_llm_calls": 40, "max_total_tokens": 200000},
}

#: L4 节点级 retry 硬顶（P8 预算面）：重试次数与进程内退避秒数的定义级上限。
#: 不设配置开关——护栏必须是「模型错了也依然成立的墙」（#23 L2 判据）。
RETRY_MAX_ATTEMPTS_CAP = 3
RETRY_BACKOFF_CAP_SECONDS = 30
_RETRY_PARAM_KEYS = frozenset({"max_attempts", "backoff_seconds"})

_SAFE_NODE_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_PLACEHOLDER_RE = re.compile(
    r"\{([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\}"
)
_SLOT_TYPE_RE = re.compile(r"^decimal\((\d)\)$")


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


class WorkflowError(ValueError):
    """DSL 校验 / 生命周期 / 恢复事件错误（信息面向模型可读）。"""


class WorkflowDisabledError(WorkflowError):
    """配置门禁关闭（workflow_engine_enabled 默认 false，P3 零回归）。"""


class WorkflowBudgetExceeded(RuntimeError):
    """实例预算耗尽（P8）——引擎将其转为挂起 budget_exhausted，不崩溃。"""


class ExprError(WorkflowError):
    """受限表达式解释器错误（确定性边界内的语法/语义错误）。"""


# --------------------------------------------------------------------------
# Restricted expression evaluator (transform / condition, Decimal only)
# --------------------------------------------------------------------------

_EXPR_TOKEN_RE = re.compile(
    r'\s*(?:(?P<num>\d+(?:\.\d+)?)'
    r'|(?P<name>[A-Za-z_][A-Za-z0-9_]*)'
    r"|(?P<str>\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')"
    r'|(?P<op>==|!=|<=|>=|<|>|\+|-|\*|/|%|\(|\)|,|\.))'
)


def _tokenize(expr: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(expr):
        match = _EXPR_TOKEN_RE.match(expr, pos)
        if match is None:
            rest = expr[pos:].strip()
            if not rest:
                break
            raise ExprError(
                f"表达式含非法字符 {rest[0]!r}：{expr[:60]!r}；"
                "白名单为数字/字符串/变量名/算术与比较运算符/sum,min,max,round,abs,len"
            )
        pos = match.end()
        for kind in ("num", "name", "str", "op"):
            value = match.group(kind)
            if value is not None:
                tokens.append((kind, value))
                break
    return tokens


def _as_decimal(value: Any, *, what: str = "值") -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise ExprError(f"{what} 是布尔值，不能参与 Decimal 算术")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):  # JSON round trip: str() keeps the literal
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except InvalidOperation:
            pass
    raise ExprError(f"{what} {value!r} 不是可计算的数字（Decimal）")


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (Decimal, int, float)):
        return _as_decimal(value) != 0
    return bool(value)


def _jsonable(value: Any) -> Any:
    """递归转成 JSON 可存储值（Decimal → str 保精度，重放后由 _as_decimal 还原）。"""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (str, bool, int, float)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return str(value)


class _ExprParser:
    """递归下降求值器。确定性边界（禁 eval）；非安全边界（见模块 docstring）。"""

    def __init__(
        self,
        tokens: list[tuple[str, str]],
        variables: dict[str, Any],
        *,
        strict: bool = True,
    ) -> None:
        self.tokens = tokens
        self.pos = 0
        self.vars = variables
        # strict=False 用于 DSL 编译期语法检查：未知变量解析为 0，只抓语法/白名单错误。
        self.strict = strict

    # -- token helpers ------------------------------------------------------

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _next(self) -> tuple[str, str]:
        token = self._peek()
        if token is None:
            raise ExprError("表达式意外结束")
        self.pos += 1
        return token

    def _match_op(self, *ops: str) -> str | None:
        token = self._peek()
        if token and token[0] == "op" and token[1] in ops:
            self.pos += 1
            return token[1]
        return None

    def _match_name(self, word: str) -> bool:
        token = self._peek()
        if token and token[0] == "name" and token[1] == word:
            self.pos += 1
            return True
        return False

    # -- grammar ------------------------------------------------------------

    def parse(self) -> Any:
        value = self._or_expr()
        if self._peek() is not None:
            raise ExprError(f"表达式多余部分：{self._peek()[1]!r}")
        return value

    def _or_expr(self) -> Any:
        value = self._and_expr()
        while self._match_name("or"):
            rhs = self._and_expr()
            value = _truthy(value) or _truthy(rhs)
        return value

    def _and_expr(self) -> Any:
        value = self._not_expr()
        while self._match_name("and"):
            rhs = self._not_expr()
            value = _truthy(value) and _truthy(rhs)
        return value

    def _not_expr(self) -> Any:
        if self._match_name("not"):
            return not _truthy(self._not_expr())
        return self._comparison()

    def _comparison(self) -> Any:
        left = self._additive()
        op = self._match_op("==", "!=", "<=", ">=", "<", ">")
        if op is None:
            return left
        right = self._additive()
        if op in ("==", "!="):
            try:
                equal = _as_decimal(left) == _as_decimal(right)
            except ExprError:
                equal = str(left) == str(right)
            return equal if op == "==" else not equal
        try:
            lhs = _as_decimal(left, what="比较左值")
            rhs = _as_decimal(right, what="比较右值")
        except ExprError:
            raise ExprError(f"比较 {op!r} 需要两侧都是数字（Decimal）") from None
        if op == "<":
            return lhs < rhs
        if op == "<=":
            return lhs <= rhs
        if op == ">":
            return lhs > rhs
        return lhs >= rhs

    def _additive(self) -> Any:
        value = self._multiplicative()
        while True:
            op = self._match_op("+", "-")
            if op is None:
                return value
            rhs = self._multiplicative()
            value = _as_decimal(value) + _as_decimal(rhs) if op == "+" else (
                _as_decimal(value) - _as_decimal(rhs)
            )

    def _multiplicative(self) -> Any:
        value = self._unary()
        while True:
            op = self._match_op("*", "/", "%")
            if op is None:
                return value
            rhs = self._unary()
            left = _as_decimal(value)
            right = _as_decimal(rhs)
            if op == "*":
                value = left * right
            elif op == "/":
                if right == 0:
                    raise ExprError("表达式除以零")
                value = left / right
            else:
                if right == 0:
                    raise ExprError("表达式对零取模")
                value = left % right

    def _unary(self) -> Any:
        if self._match_op("-"):
            return -_as_decimal(self._unary(), what="一元负号操作数")
        return self._primary()

    def _primary(self) -> Any:
        token = self._next()
        kind, text = token
        if kind == "num":
            return Decimal(text)
        if kind == "str":
            try:
                return json.loads(text)
            except ValueError:
                return text[1:-1]
        if kind == "op" and text == "(":
            value = self._or_expr()
            if not self._match_op(")"):
                raise ExprError("表达式缺少右括号")
            return value
        if kind == "name":
            if text == "true":
                return True
            if text == "false":
                return False
            if self._match_op("("):
                return self._call(text)
            return self._variable(text)
        raise ExprError(f"表达式意外的记号 {text!r}")

    def _call(self, name: str) -> Any:
        if name not in EXPR_FUNCS:
            raise ExprError(
                f"不支持的函数 {name!r}：白名单为 {sorted(EXPR_FUNCS)}；"
                "表达式解释器禁 eval（确定性边界，非安全边界）"
            )
        args: list[Any] = []
        if not self._match_op(")"):
            while True:
                args.append(self._or_expr())
                if self._match_op(")"):
                    break
                if not self._match_op(","):
                    raise ExprError(f"函数 {name} 的参数列表需要逗号或右括号")
        return self._apply_func(name, args)

    @staticmethod
    def _apply_func(name: str, args: list[Any]) -> Any:
        if name == "len":
            if len(args) != 1 or not isinstance(args[0], (str, list, tuple, dict)):
                raise ExprError("len() 需要一个字符串/列表/字典参数")
            return len(args[0])
        if name == "abs":
            if len(args) != 1:
                raise ExprError("abs() 需要一个参数")
            return abs(_as_decimal(args[0]))
        if name == "round":
            if len(args) not in (1, 2):
                raise ExprError("round() 需要 1-2 个参数")
            value = _as_decimal(args[0])
            digits = int(_as_decimal(args[1])) if len(args) == 2 else 0
            quantum = Decimal(1).scaleb(-digits)
            return value.quantize(quantum, rounding=ROUND_HALF_UP)
        if not args or len(args) != 1 or not isinstance(args[0], (list, tuple)):
            raise ExprError(f"{name}() 需要一个列表参数")
        items = [_as_decimal(v, what=f"{name}() 元素") for v in args[0]]
        if not items:
            raise ExprError(f"{name}() 的列表为空")
        if name == "sum":
            total = Decimal(0)
            for item in items:
                total += item
            return total
        if name == "min":
            return min(items)
        return max(items)

    def _variable(self, name: str) -> Any:
        # dotted path: node_id.field / inputs.x / slots.y
        parts = [name]
        while self._match_op("."):
            token = self._next()
            if token[0] != "name":
                raise ExprError(f"点号后需要属性名，得到 {token[1]!r}")
            parts.append(token[1])
        value: Any = self.vars
        for part in parts:
            if isinstance(value, dict) and part in value:
                value = value[part]
                continue
            if not self.strict:
                return Decimal(0)
            available = ", ".join(sorted(k for k in self.vars if not k.startswith("_"))[:12])
            raise ExprError(
                f"未知变量 {'.'.join(parts)!r}：可用变量为上游节点 id / inputs / slots"
                f"（当前：{available or '无'}）"
            )
        return value


def eval_expr(expr: str, variables: dict[str, Any], *, strict: bool = True) -> Any:
    """在白名单语法内求值；任何失败抛 ExprError（面向模型可读）。"""
    tokens = _tokenize(str(expr or ""))
    if not tokens:
        raise ExprError("表达式为空")
    return _ExprParser(tokens, variables, strict=strict).parse()


def check_expr_syntax(expr: str) -> None:
    """DSL 编译期语法检查：宽松求值一遍，只抓语法/白名单错误（变量允许未知）。"""
    eval_expr(expr, {}, strict=False)


def render_template(text: str, variables: dict[str, Any]) -> str:
    """``{node_id}`` / ``{inputs.x}`` 占位符渲染；未命中原样保留（软失败 P4）。"""

    def _sub(match: re.Match[str]) -> str:
        value: Any = variables
        for part in match.group(1).split("."):
            if isinstance(value, dict) and part in value:
                value = value[part]
            else:
                return match.group(0)
        if isinstance(value, bool) or value is None:
            return json.dumps(value)
        if isinstance(value, (str, Decimal, int, float)):
            return str(value)
        return json.dumps(_jsonable(value), ensure_ascii=False)

    return _PLACEHOLDER_RE.sub(_sub, str(text or ""))


# --------------------------------------------------------------------------
# DSL dataclasses + parse / validate
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class NodeSpec:
    id: str
    type: str
    params: dict[str, Any]


@dataclass(frozen=True)
class WorkflowSpec:
    name: str
    version: int
    budget: dict[str, int]
    idempotency_key: str
    nodes: tuple[NodeSpec, ...]
    edges: tuple[tuple[str, str], ...]

    @property
    def node_map(self) -> dict[str, NodeSpec]:
        return {node.id: node for node in self.nodes}

    @property
    def predecessors(self) -> dict[str, list[str]]:
        """有效前置 = 声明边 + condition 分支（分支即声明式路由边）。

        分支目标没有入边（DSL 禁止与边重叠），但它在等 condition 决策——
        调度就绪/剪枝/环检测都必须用这张有效图。
        """
        preds: dict[str, list[str]] = {node.id: [] for node in self.nodes}
        for src, dst in self.edges:
            preds[dst].append(src)
        for node in self.nodes:
            if node.type == "condition":
                for branch in node.params.get("branches") or []:
                    target = str(branch.get("to") or "")
                    if target and target not in preds:
                        continue
                    if node.id not in preds[target]:
                        preds[target].append(node.id)
        return preds

    @property
    def successors(self) -> dict[str, list[str]]:
        succ: dict[str, list[str]] = {node.id: [] for node in self.nodes}
        for src, dst in self.edges:
            succ[src].append(dst)
        return succ

    @property
    def start_ids(self) -> list[str]:
        preds = self.predecessors
        return [node.id for node in self.nodes if not preds[node.id]]


def _require(condition: Any, message: str) -> None:
    if not condition:
        raise WorkflowError(message)


def _validate_node(raw: Any) -> NodeSpec:
    _require(isinstance(raw, dict), f"节点必须是对象，得到 {type(raw).__name__}")
    node_id = str(raw.get("id") or "").strip()
    _require(
        _SAFE_NODE_ID.match(node_id) and node_id not in NODE_ID_FORBIDDEN,
        f"节点 id {node_id!r} 不合法：需要以字母/下划线开头的标识符（≤64 字符，"
        f"不可用保留字 {sorted(NODE_ID_FORBIDDEN)}）",
    )
    node_type = str(raw.get("type") or "").strip()
    _require(
        node_type in NODE_TYPES,
        f"节点 {node_id} 的 type {node_type!r} 未注册：可用类型为 {list(NODE_TYPES)}",
    )
    params: dict[str, Any] = dict(raw.get("params") or {})
    # 允许参数平铺在节点上（spec 示例形态），也允许收进 params。
    for key in raw:
        if key not in {"id", "type", "params"} and key not in params:
            params[key] = raw[key]
    prompt = str(params.get("prompt") or params.get("question") or "").strip()
    if node_type == "llm_step":
        _require(prompt, f"节点 {node_id}（llm_step）缺少 prompt（提示词模板）")
        _require(isinstance(params.get("cite", True), bool), f"节点 {node_id} 的 cite 必须是布尔值")
        _require(
            isinstance(params.get("max_tokens", 1000), int)
            and 0 < int(params.get("max_tokens", 1000)) <= 8000,
            f"节点 {node_id} 的 max_tokens 需要是 1-8000 的整数",
        )
    elif node_type == "tool_step":
        tool = str(params.get("tool") or "").strip()
        _require(tool, f"节点 {node_id}（tool_step）缺少 tool（工具名，随版本冻结为白名单）")
        _require(
            isinstance(params.get("irreversible", False), bool),
            f"节点 {node_id} 的 irreversible 必须是布尔值",
        )
    elif node_type == "script_step":
        script = str(params.get("script") or "").strip()
        _require(script, f"节点 {node_id}（script_step）缺少 script（沙箱脚本内容）")
    elif node_type == "transform":
        expr = str(params.get("expr") or "").strip()
        _require(expr, f"节点 {node_id}（transform）缺少 expr（确定性 Decimal 表达式）")
        try:
            check_expr_syntax(expr)
        except ExprError as exc:
            raise WorkflowError(f"节点 {node_id}（transform）表达式无效：{exc}") from exc
    elif node_type == "form_slot":
        schema = params.get("schema")
        _require(
            isinstance(schema, dict) and schema,
            f"节点 {node_id}（form_slot）缺少 schema（{{槽位: 类型}}）",
        )
        for slot, slot_type in schema.items():
            slot_type = str(slot_type or "")
            _require(
                slot_type in {"string", "int", "bool", "enum"}
                or bool(_SLOT_TYPE_RE.match(slot_type)),
                f"节点 {node_id} 的槽位 {slot} 类型 {slot_type!r} 不支持："
                "可用 string / int / bool / enum / decimal(精度)",
            )
    elif node_type == "approval_gate":
        approvers = params.get("approvers")
        _require(
            isinstance(approvers, str) and approvers.strip() in APPROVER_SPECS,
            f"节点 {node_id}（approval_gate）的 approvers 必须是 "
            f"{sorted(APPROVER_SPECS)} 之一（scope 分级解析）",
        )
    elif node_type == "condition":
        branches = params.get("branches")
        _require(
            isinstance(branches, list) and branches,
            f"节点 {node_id}（condition）缺少 branches（声明式分支表）",
        )
        seen_targets: set[str] = set()
        for branch in branches:
            _require(isinstance(branch, dict), f"节点 {node_id} 的分支必须是对象")
            when = str(branch.get("when") or "").strip()
            target = str(branch.get("to") or "").strip()
            _require(when, f"节点 {node_id} 的分支缺少 when（声明式表达式）")
            _require(target, f"节点 {node_id} 的分支缺少 to（目标节点 id）")
            _require(
                target not in seen_targets,
                f"节点 {node_id} 的分支目标 {target} 重复",
            )
            seen_targets.add(target)
            try:
                check_expr_syntax(when)
            except ExprError as exc:
                raise WorkflowError(f"节点 {node_id} 的分支表达式无效：{exc}") from exc
    elif node_type == "bot_step":
        bot = str(params.get("bot") or "").strip()
        _require(bot, f"节点 {node_id}（bot_step）缺少 bot（目标 bot 的 id 或名称）")
    elif node_type == "handoff":
        # 节点级委托（Item 28）：控制标记节点——本节点完成即把后续节点段
        # （有效图下游闭包）的执行身份移交给被委托 bot；控制权仍在引擎。
        bot = str(params.get("bot") or "").strip()
        _require(bot, f"节点 {node_id}（handoff）缺少 bot（被委托 bot 的 id 或名称）")
        # 控制标记节点无副作用：写前哨兵/force 接管语义不适用（P2 显式拒绝）。
        _require(
            not bool(params.get("irreversible")),
            f"节点 {node_id}（handoff）不支持 irreversible：委托标记节点本身无副作用",
        )
    # L4 节点级 retry（Item 23）：可选字段，缺省 = 单次尝试，行为零变化。
    retry_raw = params.get("retry")
    if retry_raw is not None:
        _require(
            isinstance(retry_raw, dict) and "max_attempts" in retry_raw
            and set(retry_raw) <= _RETRY_PARAM_KEYS,
            f"节点 {node_id} 的 retry 必须是对象：max_attempts（必填）与 "
            f"backoff_seconds（可选）两个键，得到 {retry_raw!r}",
        )
        max_attempts = retry_raw["max_attempts"]
        _require(
            isinstance(max_attempts, int) and not isinstance(max_attempts, bool)
            and 1 <= max_attempts <= RETRY_MAX_ATTEMPTS_CAP,
            f"节点 {node_id} 的 retry.max_attempts 必须是 1-{RETRY_MAX_ATTEMPTS_CAP}"
            f" 的整数（P8 次数硬顶 {RETRY_MAX_ATTEMPTS_CAP}），得到 {max_attempts!r}",
        )
        backoff_seconds = retry_raw.get("backoff_seconds", 0)
        _require(
            isinstance(backoff_seconds, int) and not isinstance(backoff_seconds, bool)
            and 0 <= backoff_seconds <= RETRY_BACKOFF_CAP_SECONDS,
            f"节点 {node_id} 的 retry.backoff_seconds 必须是 0-{RETRY_BACKOFF_CAP_SECONDS}"
            f" 的整数（进程内退避护栏），得到 {backoff_seconds!r}",
        )
        # retry 只适用于可逆节点：不可逆副作用与自动重试语义冲突——副作用
        # 一旦执行即不可撤销，写前哨兵只防重复执行、不提供撤销（no-undo
        # 只有「人签字」，重试分数不存在）。P2 显式失败：定义级拒绝，不是
        # 静默忽略；确需人工重试走 resume(type='retry', force_side_effect=true)。
        _require(
            not bool(params.get("irreversible")),
            f"节点 {node_id}（irreversible=true）声明 retry 被定义级拒绝："
            "不可逆副作用不可自动重试（写前哨兵/no-undo 语义）；确需人工重试，"
            "用 resume(type='retry', force_side_effect=true) 显式接管",
        )
    return NodeSpec(id=node_id, type=node_type, params=params)


def _node_retry_policy(node: NodeSpec) -> dict[str, int] | None:
    """读取节点 retry 字段（定义级已校验形状）；缺省返回 None = 行为零变化。"""
    raw = node.params.get("retry")
    if raw is None:
        return None
    return {
        "max_attempts": int(raw["max_attempts"]),
        "backoff_seconds": int(raw.get("backoff_seconds") or 0),
    }


def _handoff_nodes(spec: WorkflowSpec) -> list[NodeSpec]:
    """定义内的 handoff 节点（节点级委托标记，Item 28）；无 = 空表。"""
    return [node for node in spec.nodes if node.type == "handoff"]


def _downstream_closure(
    starts: list[str], effective_edges: list[tuple[str, str]]
) -> set[str]:
    """有效图（声明边 + condition 分支边）上从 starts 出发的下游闭包。"""
    adj: dict[str, list[str]] = {}
    for src, dst in effective_edges:
        adj.setdefault(src, []).append(dst)
    seen: set[str] = set()
    stack = list(starts)
    while stack:
        current = stack.pop()
        for nxt in adj.get(current, []):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


def _delegated_segment(spec: WorkflowSpec) -> set[str]:
    """被委托段 = handoff 节点的有效图下游闭包（节点 id 集）。

    结构化定义而非「运行时序」（DAG 并行波次无稳定先后）：审批人看定义
    即可数清哪些节点归被委托 bot；恢复/重放按同一 DSL 静态重算，结果
    不变（P9 确定性）。无 handoff = 空集（缺省 workflow 零行为变化）。
    """
    starts = [node.id for node in _handoff_nodes(spec)]
    if not starts:
        return set()
    effective_edges = list(spec.edges)
    for node in spec.nodes:
        if node.type == "condition":
            for branch in node.params.get("branches") or []:
                target = str(branch.get("to") or "")
                if target:
                    effective_edges.append((node.id, target))
    return _downstream_closure(starts, effective_edges)


def parse_dsl(data: Any, *, max_nodes: int = 200) -> WorkflowSpec:
    """结构校验 + 环检测；错误信息面向模型可读（供对话编译回路使用）。"""
    _require(isinstance(data, dict), f"DSL 必须是 JSON 对象，得到 {type(data).__name__}")
    name = str(data.get("name") or "").strip()
    _require(name and len(name) <= 120, "DSL 缺少 name（≤120 字符的工作流名）")
    version = data.get("version", 1)
    _require(
        isinstance(version, int) and not isinstance(version, bool) and version >= 1,
        f"DSL version 必须是 ≥1 的整数，得到 {version!r}",
    )
    raw_nodes = data.get("nodes")
    _require(isinstance(raw_nodes, list) and raw_nodes, "DSL 缺少 nodes（至少一个节点）")
    _require(
        len(raw_nodes) <= max(1, int(max_nodes)),
        f"DSL 节点数 {len(raw_nodes)} 超过上限 {int(max_nodes)}（workflow.max_nodes）",
    )
    nodes = tuple(_validate_node(raw) for raw in raw_nodes)
    node_ids = [node.id for node in nodes]
    _require(len(set(node_ids)) == len(node_ids), f"DSL 节点 id 重复：{node_ids}")
    id_set = set(node_ids)

    raw_edges = data.get("edges", [])
    _require(isinstance(raw_edges, list), "DSL edges 必须是数组")
    edges: list[tuple[str, str]] = []
    for raw in raw_edges:
        _require(isinstance(raw, dict) and "from" in raw and "to" in raw,
                 f"边必须是含 from/to 的对象，得到 {raw!r}")
        src = str(raw["from"]).strip()
        dst = str(raw["to"]).strip()
        _require(src in id_set, f"边的 from {src!r} 不是已声明节点")
        _require(dst in id_set, f"边的 to {dst!r} 不是已声明节点")
        _require(src != dst, f"不允许自环边 {src} → {dst}")
        pair = (src, dst)
        _require(pair not in edges, f"重复边 {src} → {dst}")
        edges.append(pair)

    # 分支目标必须是已声明节点（声明式路由，不引入第二种边）。
    for node in nodes:
        if node.type == "condition":
            for branch in node.params["branches"]:
                target = str(branch.get("to") or "").strip()
                _require(
                    target in id_set,
                    f"节点 {node.id} 的分支目标 {target!r} 不是已声明节点",
                )
            outgoing = {dst for src, dst in edges if src == node.id}
            branch_targets = {str(b.get("to")) for b in node.params["branches"]}
            _require(
                bool(branch_targets) or bool(outgoing),
                f"节点 {node.id}（condition）既无分支也无出边，路由无法前进",
            )
            overlap = branch_targets & outgoing
            _require(
                not overlap,
                f"节点 {node.id} 的分支目标 {sorted(overlap)} 同时出现在 edges 中（声明式路由优先，请去掉冗余边）",
            )

    # 环检测（Kahn，含 condition 分支的有效边）：编译期必须可拓扑排序。
    effective_edges = list(edges)
    for node in nodes:
        if node.type == "condition":
            for branch in node.params["branches"]:
                effective_edges.append((node.id, str(branch.get("to") or "")))
    preds: dict[str, list[str]] = {nid: [] for nid in node_ids}
    indegree = {nid: 0 for nid in node_ids}
    for src, dst in effective_edges:
        preds[dst].append(src)
        indegree[dst] += 1
    queue = [nid for nid in node_ids if indegree[nid] == 0]
    seen = 0
    while queue:
        current = queue.pop(0)
        seen += 1
        for src, dst in effective_edges:
            if src == current:
                indegree[dst] -= 1
                if indegree[dst] == 0:
                    queue.append(dst)
    _require(
        seen == len(node_ids),
        f"DSL 存在环（编译期拒绝）：涉及节点 "
        f"{[nid for nid in node_ids if indegree[nid] > 0] or node_ids}",
    )
    _require(
        any(len(preds[nid]) == 0 for nid in node_ids),
        "DSL 缺少起点（所有节点都有入边）",
    )

    # 不可逆节点必须 approval_gate 前置（阶段一撤销规则的编译期门禁）。
    node_map = {node.id: node for node in nodes}
    for node in nodes:
        if node.type == "tool_step" and bool(node.params.get("irreversible")):
            upstream: set[str] = set()
            stack = list(preds[node.id])
            while stack:
                current = stack.pop()
                if current in upstream:
                    continue
                upstream.add(current)
                stack.extend(preds[current])
            has_gate = any(node_map[nid].type == "approval_gate" for nid in upstream)
            _require(
                has_gate,
                f"不可逆节点 {node.id}（irreversible=true）必须 approval_gate 前置："
                "不可逆副作用前必须有人审（撤销只回滚到最近可逆点）",
            )

    # 节点级委托 handoff（Item 28）结构校验：一跳为限——一个定义最多一个
    # handoff 节点；被委托段（有效图下游闭包）不得含 bot_step（被委托 bot
    # 不得再转发给其他 bot：防预算传染与责任链模糊，spec §5.2）。
    handoff_ids = [node.id for node in nodes if node.type == "handoff"]
    if handoff_ids:
        _require(
            len(handoff_ids) == 1,
            f"handoff 委托一跳为限：一个定义最多一个 handoff 节点，"
            f"得到 {len(handoff_ids)} 个：{handoff_ids}",
        )
        forwarded = sorted(
            nid for nid in _downstream_closure(handoff_ids, effective_edges)
            if node_map[nid].type == "bot_step"
        )
        _require(
            not forwarded,
            f"被委托段包含 bot_step 节点 {forwarded}（一跳为限："
            "被委托 bot 不得再转发给其他 bot）",
        )

    budget_raw = data.get("budget") or {}
    _require(isinstance(budget_raw, dict), "DSL budget 必须是对象")
    budget: dict[str, int] = {}
    for key in ("max_llm_calls", "max_total_tokens"):
        if key in budget_raw:
            value = budget_raw[key]
            _require(
                isinstance(value, int) and not isinstance(value, bool) and value >= 0,
                f"DSL budget.{key} 必须是 ≥0 的整数，得到 {value!r}",
            )
            budget[key] = value
    idempotency_key = str(data.get("idempotency_key") or "").strip()
    _require(len(idempotency_key) <= 200, "DSL idempotency_key 过长（≤200 字符）")
    return WorkflowSpec(
        name=name,
        version=int(version),
        budget=budget,
        idempotency_key=idempotency_key,
        nodes=nodes,
        edges=tuple(edges),
    )


def _dsl_diff_summary(old_dsl: Any, new_dsl: Any) -> str:
    """版本 diff 摘要（节点级增删改），写进 definition_transition 事件（P5 审计）。"""
    def _nodes(data: Any) -> dict[str, Any]:
        if not isinstance(data, dict):
            return {}
        return {
            str(node.get("id")): node
            for node in (data.get("nodes") or []) if isinstance(node, dict)
        }

    old_nodes, new_nodes = _nodes(old_dsl), _nodes(new_dsl)
    changed = sorted(
        nid for nid in old_nodes.keys() & new_nodes.keys() if old_nodes[nid] != new_nodes[nid]
    )
    parts = [
        f"+{sorted(new_nodes.keys() - old_nodes.keys())}",
        f"-{sorted(old_nodes.keys() - new_nodes.keys())}",
        f"~{changed}",
    ]
    if isinstance(old_dsl, dict) and old_dsl.get("edges") != new_dsl.get("edges"):
        parts.append("edges")
    return " ".join(parts)


# --------------------------------------------------------------------------
# Instance budget (P8) —— per-agent usage 记账（借用 quintinshaw #4）
# --------------------------------------------------------------------------


class InstanceBudget:
    """实例级预算与累计记账；引擎把 WorkflowBudgetExceeded 转为挂起。

    记账维度（P8 实例级成本字段，借用 quintinshaw per-agent usage 记账设计，
    见 docs/research/2027-01-01-pi-workflow-packages-review.md 借用清单 #4）：
    - ``steps``：逐笔流水（node_id + 本笔花销，bot_step 附 bot_id）；
    - ``by_node``：按节点累计；
    - ``by_bot``：按 bot 累计（多 bot 协作的每 bot 分账）。
    """

    def __init__(self, budget: dict[str, Any], usage: dict[str, Any]) -> None:
        self.max_llm_calls = max(0, int(budget.get("max_llm_calls") or 0))
        self.max_total_tokens = max(0, int(budget.get("max_total_tokens") or 0))
        self.llm_calls = max(0, int(usage.get("llm_calls") or 0))
        self.total_tokens = max(0, int(usage.get("total_tokens") or 0))
        self.steps: list[dict[str, Any]] = list(usage.get("steps") or [])
        self.by_node: dict[str, dict[str, int]] = {
            str(key): dict(value) for key, value in (usage.get("by_node") or {}).items()
        }
        self.by_bot: dict[str, dict[str, int]] = {
            str(key): dict(value) for key, value in (usage.get("by_bot") or {}).items()
        }

    def check_llm_headroom(self) -> None:
        if self.max_llm_calls and self.llm_calls >= self.max_llm_calls:
            raise WorkflowBudgetExceeded(
                f"实例 LLM 调用预算耗尽：{self.llm_calls}/{self.max_llm_calls}；"
                "恢复需注入 budget_topup 事件"
            )
        if self.max_total_tokens and self.total_tokens >= self.max_total_tokens:
            raise WorkflowBudgetExceeded(
                f"实例 token 预算耗尽：{self.total_tokens}/{self.max_total_tokens}；"
                "恢复需注入 budget_topup 事件"
            )

    def record(
        self,
        *,
        node_id: str,
        llm_calls: int = 0,
        total_tokens: int = 0,
        bot_id: str = "",
    ) -> None:
        if not (llm_calls or total_tokens):
            return
        self.llm_calls += int(llm_calls)
        self.total_tokens += int(total_tokens)
        entry: dict[str, Any] = {
            "node_id": node_id,
            "llm_calls": int(llm_calls),
            "total_tokens": int(total_tokens),
        }
        if bot_id:
            entry["bot_id"] = str(bot_id)
        self.steps.append(entry)
        node_bucket = self.by_node.setdefault(node_id, {"llm_calls": 0, "total_tokens": 0})
        node_bucket["llm_calls"] = int(node_bucket.get("llm_calls") or 0) + int(llm_calls)
        node_bucket["total_tokens"] = int(node_bucket.get("total_tokens") or 0) + int(total_tokens)
        if bot_id:
            bot_bucket = self.by_bot.setdefault(
                str(bot_id), {"llm_calls": 0, "total_tokens": 0}
            )
            bot_bucket["llm_calls"] = int(bot_bucket.get("llm_calls") or 0) + int(llm_calls)
            bot_bucket["total_tokens"] = int(bot_bucket.get("total_tokens") or 0) + int(total_tokens)

    def usage_dict(self) -> dict[str, Any]:
        return {
            "llm_calls": self.llm_calls,
            "total_tokens": self.total_tokens,
            "steps": self.steps,
            "by_node": self.by_node,
            "by_bot": self.by_bot,
        }


# --------------------------------------------------------------------------
# Journal（窄协议：load_prefix / append / mark_failed —— P6，LangGraph 借形）
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class JournalEntry:
    position: int
    node_id: str
    input_hash: str
    output: Any
    status: str
    ts: str


class WorkflowJournal:
    """实例级 journal：位置 + input_hash 双键的前缀重放真相层（P9）。

    语义见模块 docstring 四条硬规则。换存储 = 实现同样三方法的 drop-in。
    """

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def load_prefix(self, instance_id: str) -> list[JournalEntry]:
        rows = self.conn.execute(
            "SELECT position, node_id, input_hash, output_json, status, ts"
            " FROM workflow_journal WHERE instance_id=? ORDER BY position",
            (instance_id,),
        ).fetchall()
        return [
            JournalEntry(
                position=int(row["position"]),
                node_id=str(row["node_id"]),
                input_hash=str(row["input_hash"]),
                output=load_json(row["output_json"], None),
                status=str(row["status"]),
                ts=str(row["ts"]),
            )
            for row in rows
        ]

    def append(
        self,
        instance_id: str,
        *,
        position: int,
        node_id: str,
        input_hash: str,
        output: Any,
        status: str,
    ) -> JournalEntry:
        entry = JournalEntry(
            position=int(position),
            node_id=node_id,
            input_hash=input_hash,
            output=_jsonable(output),
            status=status,
            ts=iso(),
        )
        self.conn.execute(
            "INSERT INTO workflow_journal(id, instance_id, position, node_id, input_hash,"
            " output_json, status, ts) VALUES(?,?,?,?,?,?,?,?)",
            (
                new_id("wfj"),
                instance_id,
                entry.position,
                entry.node_id,
                entry.input_hash,
                dump_json(entry.output),
                entry.status,
                entry.ts,
            ),
        )
        return entry

    def mark_failed(
        self,
        instance_id: str,
        *,
        position: int,
        node_id: str,
        input_hash: str,
        error: str,
    ) -> JournalEntry:
        return self.append(
            instance_id,
            position=position,
            node_id=node_id,
            input_hash=input_hash,
            output={"error": str(error)[:1000]},
            status="failed",
        )


def compute_input_hash(
    *,
    node: NodeSpec,
    inputs: dict[str, Any],
    slots: dict[str, Any],
    definition_id: str,
    dsl_version: int,
) -> str:
    """决定该步的全量输入（上游产物+节点参数+槽位值+DSL 版本）规范化 SHA-256。"""
    payload = {
        "node_id": node.id,
        "node_type": node.type,
        "node_params": _jsonable(node.params),
        "inputs": _jsonable(inputs),
        "slots": _jsonable(slots),
        "definition_id": str(definition_id),
        "dsl_version": int(dsl_version),
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Node handler protocol（P6：引擎只面向 kind="workflow_node" capability 编程）
# --------------------------------------------------------------------------


@dataclass
class NodeContext:
    """handler 的全部执行环境（引擎在每步真实执行前构造）。"""

    engine: "WorkflowEngine"
    instance: dict[str, Any]
    spec: WorkflowSpec
    node: NodeSpec
    inputs: dict[str, Any]
    slots: dict[str, Any]
    input_hash: str
    events: list[dict[str, Any]]
    budget: InstanceBudget
    # 实例冻结的 scope 快照（工具白名单 + bot 身份/scope）：随实例持久化，
    # 挂起恢复/重放按快照执行，不随当前审批态漂移（P1）。
    tool_whitelist: frozenset[str] = frozenset()
    bot_snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 节点级委托（Item 28）：本步以被委托 bot 身份执行（handoff 段内节点）。
    # None = 引擎默认执行身份（缺省 workflow 零变化）。形状
    # {"bot": <bot 行>, "bot_id", "scope", "scope_id"}，scope 优先取实例冻结快照
    # （与 bot_step 同一归属规则，不随当前审批态漂移）。
    executor: dict[str, Any] | None = None
    conn: Any = None

    def render(self, text: str) -> str:
        return render_template(text, self.variables())

    def variables(self) -> dict[str, Any]:
        values: dict[str, Any] = dict(self.inputs)
        values["slots"] = dict(self.slots)
        values["inputs"] = dict(self.instance.get("initial_inputs") or {})
        return values

    def emit_event(self, event_type: str, payload: dict[str, Any], *, actor: str = "system") -> None:
        if self.conn is None:  # pragma: no cover - 引擎总是注入 conn
            raise WorkflowError("NodeContext 缺少数据库连接（无法写事件）")
        with self.conn:
            self.engine._append_event(
                self.conn, self.instance["id"], event_type, payload, actor=actor
            )

    def latest_event(
        self, event_type: str, *, node_id: str | None = None, after_seq: int = 0
    ) -> dict[str, Any] | None:
        for event in reversed(self.events):
            if int(event.get("seq") or 0) <= after_seq:
                break
            if str(event.get("event_type")) != event_type:
                continue
            payload = event.get("payload") or {}
            if node_id is not None and str(payload.get("node_id")) != node_id:
                continue
            return event
        return None


@dataclass
class NodeResult:
    status: str  # "done" | "suspend" | "failed"
    output: Any = None
    suspend_reason: str = ""
    route: str = ""
    error: str = ""


def _run_llm_step_as_bot(ctx: NodeContext) -> NodeResult:
    """委托段内的 llm_step：以被委托 bot 身份走 bot 执行面（Item 28）。

    与 bot_step 同一套 persona/记忆/KB 归属规则（kernel.run：bot_user 前缀、
    persona 注入、按 bot 自身可见性解析 KB、工作流不写 bot 跨会话现场），
    P8 分账记到被委托 bot（budget.record(bot_id=…)）。kernel 未配置时显式
    失败（P2 fail-closed）——静默退回裸 chat 会丢 persona/记忆归属。
    llm_step 的 system/max_tokens 在委托段内不生效（走 bot 完整执行面）。
    """
    engine = ctx.engine
    kernel = engine.kernel
    bot = dict(ctx.executor.get("bot") or {}) if ctx.executor else {}
    bot_id = str(ctx.executor.get("bot_id") or "") if ctx.executor else ""
    if kernel is None or not bot_id:
        return NodeResult(
            status="failed",
            error=f"节点 {ctx.node.id}（llm_step）在被委托段内需要 AgentKernel 与"
            "被委托 bot 身份（persona/记忆/KB 归属与 bot_step 同源）；"
            "引擎未配置 kernel 或被委托 bot 已不存在，fail-closed 拒绝静默降级",
        )
    ctx.budget.check_llm_headroom()
    scope = str(ctx.executor.get("scope") or bot.get("scope") or "personal")
    scope_id = str(ctx.executor.get("scope_id") or bot.get("scope_id") or "")
    prompt = ctx.render(str(ctx.node.params.get("prompt") or ctx.node.params.get("question") or ""))
    bot_user = {
        "id": f"bot:{bot_id}",
        "username": f"bot-{bot.get('name') or bot_id}",
        "role": "member",
        "department": scope_id if scope == "department" else "",
    }
    result = kernel.run(
        question=prompt,
        mode="rag",
        user=bot_user,
        conversation={"id": f"workflow:{ctx.instance['id']}", "kb_id": ""},
        history=[],
        kb=engine._resolve_bot_kb(bot),
        persona=str(bot.get("persona") or ""),
        bot_id=bot_id,
    )
    answer = str(getattr(result, "answer", "") or "")
    total_tokens = estimate_tokens(prompt) + estimate_tokens(answer)
    ctx.budget.record(node_id=ctx.node.id, llm_calls=1, total_tokens=total_tokens, bot_id=bot_id)
    output: dict[str, Any] = {
        "text": answer,
        "prompt": prompt,
        "provenance": _bot_step_provenance(ctx.node, ctx, bot_id, scope, scope_id),
    }
    citations = getattr(result, "citations", None)
    if citations:
        output["citations"] = _jsonable(citations)
    return NodeResult(status="done", output=output)


def _handle_llm_step(ctx: NodeContext) -> NodeResult:
    if ctx.executor is not None:
        # 节点级委托（Item 28）：以被委托 bot 身份执行（归属规则与 bot_step 同源）。
        return _run_llm_step_as_bot(ctx)
    chat = ctx.engine.chat
    if chat is None:
        return NodeResult(
            status="failed",
            error="llm_step 需要 chat provider（引擎未配置 LLM 服务，软失败：实例失败，主聊天流程不受影响）",
        )
    ctx.budget.check_llm_headroom()
    node = ctx.node
    prompt = ctx.render(str(node.params.get("prompt") or node.params.get("question") or ""))
    system = str(
        node.params.get("system")
        or "你是工作流步骤执行器：按提示完成任务，只输出该步骤要求的内容。"
    )
    max_tokens = int(node.params.get("max_tokens") or 1000)
    reply = chat.complete(system, prompt, max_tokens=max_tokens)
    total_tokens = estimate_tokens(system) + estimate_tokens(prompt) + estimate_tokens(reply)
    ctx.budget.record(node_id=node.id, llm_calls=1, total_tokens=total_tokens)
    return NodeResult(status="done", output={"text": str(reply or ""), "prompt": prompt})


def _handle_tool_step(ctx: NodeContext) -> NodeResult:
    tools = ctx.engine.tools
    if tools is None:
        return NodeResult(status="failed", error="tool_step 需要 ToolRegistry（引擎未配置工具服务）")
    node = ctx.node
    tool = str(node.params.get("tool") or "")
    # 白名单随审批冻结（P1 fail-closed，403 语义）：不在快照白名单内的工具
    # 一律拒绝——挂起恢复/重放不随当前审批态漂移；空白名单（含接线前旧实例）
    # 同样拒绝，须重新走审批冻结流程。
    if tool not in ctx.tool_whitelist:
        return NodeResult(
            status="failed",
            error=f"工具 {tool!r} 不在本实例冻结的白名单内"
            f"（{sorted(ctx.tool_whitelist)}）：白名单随 definition 审批冻结，"
            "执行不随当前审批态漂移（P1 fail-closed）",
        )
    raw_args = node.params.get("arguments") or {}
    if not isinstance(raw_args, dict):
        return NodeResult(status="failed", error=f"节点 {node.id} 的 arguments 必须是对象")
    arguments = {
        str(key): ctx.render(value) if isinstance(value, str) else _jsonable(value)
        for key, value in raw_args.items()
    }
    result = tools.call(tool, arguments)
    content = str(getattr(result, "content", "") or "")
    if not getattr(result, "ok", True) or getattr(result, "is_error", False):
        return NodeResult(
            status="failed", error=f"工具 {tool} 返回错误：{content[:300] or '（无输出）'}"
        )
    return NodeResult(
        status="done",
        output={"content": content, "structured": getattr(result, "structured", None)},
    )


def _handle_script_step(ctx: NodeContext) -> NodeResult:
    sandbox = ctx.engine.sandbox
    if sandbox is None:
        return NodeResult(status="failed", error="script_step 需要 SandboxRunner（引擎未配置沙箱）")
    from .sandbox import RunRequest  # 延迟导入：保持引擎 import 轻量

    node = ctx.node
    entrypoint = str(node.params.get("entrypoint") or "main.py")
    script = str(node.params.get("script") or "")
    request = RunRequest(
        run_id=new_id("wfs"),
        files=[{"name": entrypoint, "content": script}],
        entrypoint=entrypoint,
        runtime=str(node.params.get("runtime") or "python"),
        timeout=float(node.params.get("timeout") or 10),
        question=ctx.render(str(node.params.get("prompt") or node.params.get("question") or "")),
        context={"inputs": _jsonable(ctx.inputs), "slots": _jsonable(ctx.slots)},
        agent_name=f"workflow:{ctx.spec.name}:{node.id}",
        agent_description=str(ctx.spec.name),
        agent_markdown="",
    )
    result = sandbox.run(request)
    exit_code = getattr(result, "exit_code", None)
    if not getattr(result, "ran", False) or exit_code not in (0, None):
        stderr = str(getattr(result, "stderr", "") or "")
        return NodeResult(
            status="failed",
            error=f"脚本退出码 {exit_code}：{stderr[:300] or getattr(result, 'reason', '')}",
        )
    return NodeResult(
        status="done",
        output={
            "stdout": str(getattr(result, "stdout", "") or ""),
            "exit_code": exit_code,
            "artifacts": list(getattr(result, "artifacts", []) or []),
        },
    )


def _handle_transform(ctx: NodeContext) -> NodeResult:
    value = eval_expr(str(ctx.node.params.get("expr") or ""), ctx.variables())
    return NodeResult(status="done", output=_jsonable(value))


def _coerce_slot(value: Any, slot_type: str) -> Any:
    slot_type = str(slot_type or "string")
    if slot_type == "string" or slot_type == "enum":
        text = str(value or "").strip()
        if not text:
            raise WorkflowError("槽位值不能为空")
        return text
    if slot_type == "int":
        return int(Decimal(str(value).strip()))
    if slot_type == "bool":
        text = str(value).strip().lower()
        if text in {"true", "1", "yes", "是"}:
            return True
        if text in {"false", "0", "no", "否"}:
            return False
        raise WorkflowError(f"槽位布尔值无法解析：{value!r}")
    match = _SLOT_TYPE_RE.match(slot_type)
    if match:
        quantized = Decimal(str(value).strip()).quantize(
            Decimal(1).scaleb(-int(match.group(1)))
        )
        return str(quantized)
    raise WorkflowError(f"未知槽位类型：{slot_type}")


def _handle_form_slot(ctx: NodeContext) -> NodeResult:
    node = ctx.node
    schema = node.params.get("schema") or {}
    filled: dict[str, Any] = {}
    for event in ctx.events:
        if str(event.get("event_type")) != "slot_filled":
            continue
        payload = event.get("payload") or {}
        if str(payload.get("node_id")) != node.id:
            continue
        values = payload.get("values") or {}
        if isinstance(values, dict):
            filled.update(values)
    missing: list[str] = []
    invalid: list[str] = []
    values: dict[str, Any] = {}
    for slot, slot_type in schema.items():
        if slot not in filled:
            missing.append(str(slot))
            continue
        try:
            values[str(slot)] = _coerce_slot(filled[slot], str(slot_type))
        except (WorkflowError, InvalidOperation, ValueError) as exc:
            invalid.append(f"{slot}（{exc}）")
    if missing or invalid:
        parts = []
        if missing:
            parts.append(f"缺槽位：{missing}")
        if invalid:
            parts.append(f"槽位值无效：{invalid}")
        return NodeResult(
            status="suspend",
            suspend_reason="form_slot_pending",
            output={"node_id": node.id, "schema": _jsonable(schema), "detail": "；".join(parts)},
        )
    return NodeResult(status="done", output=values)


def _handle_approval_gate(ctx: NodeContext) -> NodeResult:
    node = ctx.node
    requested = ctx.latest_event("approval_requested", node_id=node.id)
    decided = None
    if requested is not None:
        decided = ctx.latest_event(
            "approval_decided", node_id=node.id, after_seq=int(requested.get("seq") or 0)
        )
    if decided is not None:
        payload = decided.get("payload") or {}
        decision = str(payload.get("decision") or "")
        if decision == "approved":
            return NodeResult(
                status="done",
                output={
                    "decision": "approved",
                    "decided_by": str(payload.get("actor_id") or ""),
                    "decided_at": str(decided.get("ts") or ""),
                },
            )
        return NodeResult(
            status="failed",
            error=f"审批被拒绝（{node.id}，审批人 {payload.get('actor_id') or '?'}）："
            f"{str(payload.get('reason') or '未给出理由')[:300]}",
        )
    creator = ctx.instance.get("created_by_user") or {}
    payload = {
        "node_id": node.id,
        "approvers": str(node.params.get("approvers") or ""),
        # recovery 权限要求随事件持久化（借用 po-workflow 六节 #2 的思想）
        "department": str(creator.get("department") or ""),
        "definition_scope": str(ctx.instance.get("definition_scope") or ""),
        "input_hash": ctx.input_hash[:8],
    }
    if requested is None:
        ctx.emit_event("approval_requested", payload)
    return NodeResult(
        status="suspend",
        suspend_reason="approval_pending",
        output={"node_id": node.id, **payload},
    )


def _handle_condition(ctx: NodeContext) -> NodeResult:
    node = ctx.node
    variables = ctx.variables()
    for branch in node.params.get("branches") or []:
        when = str(branch.get("when") or "")
        target = str(branch.get("to") or "")
        if _truthy(eval_expr(when, variables)):
            return NodeResult(status="done", route=target, output={"route": target})
    outgoing = ctx.spec.successors.get(node.id) or []
    if not outgoing:
        return NodeResult(
            status="failed",
            error=f"节点 {node.id}（condition）无匹配分支且无 fallthrough 出边",
        )
    return NodeResult(status="done", output={"route": ""})


def _bot_step_provenance(
    node: NodeSpec,
    ctx: NodeContext,
    bot_id: str,
    scope: str,
    scope_id: str,
) -> dict[str, Any]:
    """产物 provenance：谁在哪个节点基于什么输入产出（输入摘要 = input_hash 前 8 位）。"""
    return {
        "bot_id": bot_id,
        "node_id": node.id,
        "input_hash": ctx.input_hash[:8],
        "bot_scope": {"scope": scope, "scope_id": scope_id},
        "capability": str(node.params.get("capability") or ""),
    }


def _run_bot_step_inline(
    ctx: NodeContext,
    bot: dict[str, Any],
    bot_id: str,
    scope: str,
    scope_id: str,
    question: str,
) -> NodeResult:
    """无队列部署（dark launch 单机 / 测试）的内联执行路径，语义与队列路径一致。"""
    kernel = ctx.engine.kernel
    bot_user = {
        "id": f"bot:{bot_id}",
        "username": f"bot-{bot.get('name') or bot_id}",
        "role": "member",
        "department": scope_id if scope == "department" else "",
    }
    result = kernel.run(
        question=question,
        mode="rag",
        user=bot_user,
        conversation={"id": f"workflow:{ctx.instance['id']}", "kb_id": ""},
        history=[],
        kb=ctx.engine._resolve_bot_kb(bot),
        persona=str(bot.get("persona") or ""),
        bot_id=bot_id,
    )
    answer = str(getattr(result, "answer", "") or "")
    citations = getattr(result, "citations", None)
    total_tokens = estimate_tokens(question) + estimate_tokens(answer)
    ctx.budget.record(node_id=ctx.node.id, llm_calls=1, total_tokens=total_tokens, bot_id=bot_id)
    output: dict[str, Any] = {
        "answer": answer,
        "provenance": _bot_step_provenance(ctx.node, ctx, bot_id, scope, scope_id),
    }
    if citations:
        output["citations"] = _jsonable(citations)
    return NodeResult(status="done", output=output)


def _handle_bot_step(ctx: NodeContext) -> NodeResult:
    engine = ctx.engine
    kernel = engine.kernel
    bots = engine.bots
    if kernel is None or bots is None:
        return NodeResult(
            status="failed", error="bot_step 需要 AgentKernel 与 BotStore（引擎未配置 bot 服务）"
        )
    ctx.budget.check_llm_headroom()
    node = ctx.node
    bot = engine._find_bot(str(node.params.get("bot") or ""))
    if bot is None or not bool(bot.get("enabled", True)):
        return NodeResult(status="failed", error=f"目标 bot {node.params.get('bot')!r} 不存在或未启用")
    if str(bot.get("status") or "active") != "active":
        return NodeResult(status="failed", error=f"目标 bot {bot.get('name') or bot.get('id')} 不是 active 状态")
    # 权限不继承：以 bot 自身 scope/RBAC 执行（实例发起人权限不传导给 bot）。
    # scope 优先取实例冻结的快照：挂起恢复/重放按快照执行，不随当前审批态
    # 漂移（权限要求随实例持久化，评审六节 #2）；无快照回退 bot 当前值。
    snapshot = (ctx.bot_snapshots or {}).get(node.id) or {}
    scope = str(snapshot.get("scope") or bot.get("scope") or "personal")
    scope_id = str(snapshot.get("scope_id") or bot.get("scope_id") or "")
    bot_id = str(bot.get("id") or "")
    question = ctx.render(
        str(node.params.get("prompt") or node.params.get("question") or f"执行工作流步骤 {node.id}")
    )

    # 队列结果回收（P9）：同 input_hash 的 bot_step_result 事件即该步的输出
    # 证据（真相层 append-only，可回放）——worker 写完事件重入队后，引擎在
    # 这里凭事件落地节点产物并记账。
    result_event = ctx.latest_event("bot_step_result", node_id=node.id)
    if (
        result_event is not None
        and str((result_event.get("payload") or {}).get("input_hash")) == ctx.input_hash
    ):
        payload = result_event.get("payload") or {}
        usage = payload.get("usage") or {}
        ctx.budget.record(
            node_id=node.id,
            bot_id=bot_id,
            llm_calls=int(usage.get("llm_calls") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
        )
        output: dict[str, Any] = {
            "answer": str(payload.get("answer") or ""),
            "provenance": _bot_step_provenance(node, ctx, bot_id, scope, scope_id),
        }
        citations = payload.get("citations")
        if citations:
            output["citations"] = citations
        return NodeResult(status="done", output=output)

    if engine.bot_step_dispatcher is None:
        # 无队列部署：内联同步执行（语义与队列路径一致，证据同样入 journal）。
        return _run_bot_step_inline(ctx, bot, bot_id, scope, scope_id, question)

    # 平台 worker 队列路径（bot_step 走平台队列，pi 只是执行后端之一）：
    # 派发事件携带原始事实载体（8e5f859：上游 journal 产物原样直传，不做
    # 有损总结——书面摘要实测丢失 53–61% 独占事实）；实例挂起 bot_wait，
    # workflow_bot_step 任务由 worker 消费，结果以 bot_step_result 事件回填。
    dispatched = ctx.latest_event("bot_step_dispatched", node_id=node.id)
    if (
        dispatched is None
        or str((dispatched.get("payload") or {}).get("input_hash")) != ctx.input_hash
    ):
        ctx.emit_event(
            "bot_step_dispatched",
            {
                "node_id": node.id,
                "bot_id": bot_id,
                "bot_name": str(bot.get("name") or ""),
                "capability": str(node.params.get("capability") or ""),
                "bot_scope": {"scope": scope, "scope_id": scope_id},
                "input_hash": ctx.input_hash,
                "question": question,
                "evidence": {
                    # 原始事实载体：上游产物 + 槽位原样入事件真相层。
                    "inputs": _jsonable(ctx.inputs),
                    "slots": _jsonable(ctx.slots),
                },
                "user_id": str(ctx.instance.get("created_by") or ""),
                "conversation_id": str(ctx.instance.get("conversation_id") or ""),
            },
        )
    return NodeResult(
        status="suspend",
        suspend_reason="bot_wait",
        output={"node_id": node.id, "bot_id": bot_id, "input_hash": ctx.input_hash},
    )


def _handle_handoff(ctx: NodeContext) -> NodeResult:
    """节点级委托（Item 28）：控制标记节点——本节点完成即移交执行身份。

    - 控制权仍在引擎（P1 可信核）：bot 不能驱动引擎；委托只换**执行身份**
      （persona/记忆/KB/分账归被委托 bot，与 bot_step 同一套归属规则），
      权限面不扩大（工具白名单/审批人不变，均随实例冻结）；
    - 幂等：handoff_started 事件按节点去重（同 approval_requested 模式），
      journal done 条目是委托发生的真相层证据（P5/P9 重放安全）；
    - 一跳为限已在定义级保证（≤1 个 handoff、段内无 bot_step，parse_dsl）。
    """
    engine = ctx.engine
    bots = engine.bots
    if bots is None:
        return NodeResult(status="failed", error="handoff 需要 BotStore（引擎未配置 bot 服务）")
    node = ctx.node
    bot = engine._find_bot(str(node.params.get("bot") or ""))
    if bot is None or not bool(bot.get("enabled", True)):
        return NodeResult(
            status="failed", error=f"被委托 bot {node.params.get('bot')!r} 不存在或未启用"
        )
    if str(bot.get("status") or "active") != "active":
        return NodeResult(
            status="failed",
            error=f"被委托 bot {bot.get('name') or bot.get('id')} 不是 active 状态",
        )
    # scope 优先取实例冻结快照（与 bot_step 同一规则：恢复/重放不漂移）。
    snapshot = (ctx.bot_snapshots or {}).get(node.id) or {}
    scope = str(snapshot.get("scope") or bot.get("scope") or "personal")
    scope_id = str(snapshot.get("scope_id") or bot.get("scope_id") or "")
    bot_id = str(bot.get("id") or "")
    if ctx.latest_event("handoff_started", node_id=node.id) is None:
        ctx.emit_event(
            "handoff_started",
            {
                "node_id": node.id,
                "bot_id": bot_id,
                "bot_name": str(bot.get("name") or ""),
                "bot_scope": {"scope": scope, "scope_id": scope_id},
                "segment": sorted(_delegated_segment(ctx.spec)),
                "input_hash": ctx.input_hash[:8],
            },
        )
    return NodeResult(
        status="done",
        output={
            "node_id": node.id,
            "delegated_to": bot_id,
            "bot_name": str(bot.get("name") or ""),
            "segment": sorted(_delegated_segment(ctx.spec)),
        },
    )


NODE_HANDLERS: dict[str, Callable[[NodeContext], NodeResult]] = {
    "llm_step": _handle_llm_step,
    "tool_step": _handle_tool_step,
    "script_step": _handle_script_step,
    "transform": _handle_transform,
    "form_slot": _handle_form_slot,
    "approval_gate": _handle_approval_gate,
    "condition": _handle_condition,
    "bot_step": _handle_bot_step,
    "handoff": _handle_handoff,
}


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------


def _row_to_instance(row: Any) -> dict[str, Any]:
    item = dict(row)
    item["node_states"] = load_json(item.pop("node_states_json"), {})
    item["budget"] = load_json(item.pop("budget_json"), {})
    item["usage"] = load_json(item.pop("usage_json"), {})
    item["dsl"] = load_json(item.pop("dsl_json"), {})
    item["scope_snapshot"] = load_json(item.pop("scope_snapshot_json", "{}"), {})
    return item


def _instance_summary(instance: dict[str, Any]) -> dict[str, Any]:
    states = instance.get("node_states") or {}
    done = sum(1 for state in states.values() if state == "done")
    return {
        "instance_id": instance["id"],
        "definition_id": instance.get("definition_id") or "",
        "definition_version": int(instance.get("definition_version") or 0),
        "status": instance.get("status") or "",
        "suspend_reason": instance.get("suspend_reason") or "",
        "current_node_id": instance.get("current_node_id") or "",
        "done_nodes": done,
        "total_nodes": len(states),
        "node_states": dict(states),
        "budget": dict(instance.get("budget") or {}),
        "usage": (instance.get("usage") or {}),
        "scope_snapshot": dict(instance.get("scope_snapshot") or {}),
    }


def _derive_instance_key(
    definition_id: str, dsl_version: int, inputs: dict[str, Any] | None
) -> str:
    """实例级幂等键（输入哈希，journal 双键设计同源，P9）。

    双键 = 身份（definition_id + dsl_version）+ 内容（规范化 initial_inputs）。
    同定义同版本的相同输入重复提交命中同一实例——重复提交不得重放副作用
    （spec §2：报销的重复提交 = 重复打款是 P9 反面案例）。显式幂等键
    （调用参数或 DSL idempotency_key 模板）优先于自动键。
    """
    canonical = json.dumps(
        {
            "definition_id": str(definition_id),
            "dsl_version": int(dsl_version),
            "inputs": _jsonable(dict(inputs or {})),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return "auto:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def _compute_tool_whitelist(spec: WorkflowSpec) -> list[str]:
    """版本工具白名单：该版本 DSL 里 tool_step 引用的全部工具名（排序去重）。

    随审批冻结进定义版本（spec §3：工具白名单随 definition 审批一起冻结），
    实例启动时快照进 scope_snapshot_json——挂起恢复/重放按快照执行，
    不随当前审批态漂移（P1 fail-closed）。
    """
    return sorted(
        {
            str(node.params.get("tool") or "")
            for node in spec.nodes
            if node.type == "tool_step"
        }
    )


def _definition_summary(definition: dict[str, Any]) -> dict[str, Any]:
    """列表视图：不带 dsl 正文（详情走 get_definition）。"""
    return {
        "id": definition.get("id") or "",
        "name": definition.get("name") or "",
        "description": definition.get("description") or "",
        "scope": definition.get("scope") or "personal",
        "scope_id": definition.get("scope_id") or "",
        "owner_id": definition.get("owner_id") or "",
        "version": int(definition.get("version") or 0),
        "status": definition.get("status") or "",
        "created_at": definition.get("created_at") or "",
        "updated_at": definition.get("updated_at") or "",
    }


class WorkflowEngine:
    """阶段一引擎核心：DSL 解析 / 环检测 / 拓扑调度 / journal 前缀重放 / 挂起恢复。

    服务依赖全部可选注入（P6 边界内替换）：``chat``（LLM provider）、
    ``kernel``+``kb``+``bots``（bot_step）、``tools``（tool_step）、
    ``sandbox``（script_step）。配置门禁 ``workflow_engine_enabled`` 默认关闭
    （P3 零回归）：关闭时所有入口抛 WorkflowDisabledError，进程内无任何行为变化。
    """

    def __init__(
        self,
        db_path: Path | str,
        *,
        settings: Any = None,
        host: Any = None,
        kb: Any = None,
        kernel: Any = None,
        bots: Any = None,
        tools: Any = None,
        sandbox: Any = None,
        chat: Any = None,
        bot_kb_resolver: Callable[[dict[str, Any]], Any] | None = None,
        escalation_handler: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
        progress_poster: Callable[[dict[str, Any], str], None] | None = None,
        bot_step_dispatcher: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.settings = settings or SimpleNamespace()
        self.kb = kb
        self.kernel = kernel
        self.bots = bots
        self.tools = tools
        self.sandbox = sandbox
        self.chat = chat
        # bot_step 的 KB 解析 seam（接线用）：主流程注入「按 bot 自身可见性解析 KB」
        # 的回调（P1 权限不继承——不用实例发起人的 KB）；未注入时回退 engine.kb
        # （测试形态）。
        self.bot_kb_resolver = bot_kb_resolver
        self.escalation_handler = escalation_handler
        self.progress_poster = progress_poster
        # bot_step 的队列派发 seam（接线用）：``(kind, payload) -> None``，kind ∈
        # {workflow_run, workflow_bot_step}。注入后 bot_step 走平台 worker 队列
        # （挂起 bot_wait → worker 消费 → 事件回填 → 重入队续跑）；未注入（无
        # 队列部署/测试）回退内联同步执行，语义与队列路径一致。
        self.bot_step_dispatcher = bot_step_dispatcher
        # 同实例运行互斥（进程内，P9）：并发触发/恢复串行化，锁内重读状态。
        # 跨进程以 worker 队列串行消费 + journal 重放幂等兑顶。
        self._locks_guard = threading.Lock()
        self._instance_locks: dict[str, threading.Lock] = {}
        # 事件 seq 分配串行化（进程内）：max(seq)+1 的读-写竞态会产生重复 seq。
        # 跨进程以 uq_workflow_events_seq 唯一索引兜底（撞索引转响亮报错，
        # 由任务级重试兜底），见 _append_event。
        self._event_lock = threading.Lock()
        self.cfg = self._resolve_config()
        if host is None:
            from .runtime.plugins import PluginHost

            host = PluginHost(self.settings, kernel=None, tools=None)
        self.host = host
        self.register_node_handlers()

    # ------------------------------------------------------------- config

    def _resolve_config(self) -> dict[str, Any]:
        cfg = dict(DEFAULT_CONFIG)
        # settings 次之（env 可调，值与 DEFAULT 相同则无感）
        timeout = getattr(self.settings, "workflow_suspend_timeout_hours", None)
        if timeout is not None:
            cfg["suspend_timeout_hours"] = int(timeout)
        max_nodes = getattr(self.settings, "workflow_max_nodes", None)
        if max_nodes is not None:
            cfg["max_nodes"] = int(max_nodes)
        # kb.config 的 workflow 段最优先（spec §10 的配置源）
        raw = getattr(self.kb, "cfg", None) if self.kb is not None else None
        section = (raw or {}).get("workflow") if isinstance(raw, dict) else None
        if isinstance(section, dict):
            for key in (
                "enabled", "handoff_enabled", "suspend_timeout_hours",
                "suspend_timeout_action", "max_nodes",
            ):
                if key in section and section[key] is not None:
                    cfg[key] = section[key]
            if isinstance(section.get("default_budget"), dict):
                cfg["default_budget"] = dict(section["default_budget"])
        return cfg

    @property
    def enabled(self) -> bool:
        # 双门禁：Settings.workflow_engine_enabled（默认 false）AND kb cfg workflow.enabled。
        settings_gate = bool(getattr(self.settings, "workflow_engine_enabled", False))
        config_gate = self.cfg.get("enabled", True)
        return settings_gate and bool(config_gate)

    @property
    def handoff_enabled(self) -> bool:
        """节点级委托 handoff 的 dark launch 双门禁（沿阶段一模式，默认关）。

        settings.workflow_handoff_enabled AND kb.config workflow.handoff_enabled；
        门禁守定义面与新建实例（运行中实例钉住版本不受影响，P3 零回归）。
        """
        settings_gate = bool(getattr(self.settings, "workflow_handoff_enabled", False))
        config_gate = bool(self.cfg.get("handoff_enabled", False))
        return settings_gate and config_gate

    def _ensure_handoff_allowed(self, spec: WorkflowSpec) -> None:
        if not _handoff_nodes(spec):
            return
        if not self.handoff_enabled:
            raise WorkflowError(
                "节点级委托 handoff 未启用（dark launch 默认关）：携带 handoff 节点的"
                "定义需要 settings.workflow_handoff_enabled=true 且 kb.config "
                "workflow.handoff_enabled=true；缺省 workflow 零行为变化"
            )

    def _ensure_enabled(self) -> None:
        if not self.enabled:
            raise WorkflowDisabledError(
                "工作流引擎未启用：workflow_engine_enabled 默认 false（P3 零回归）；"
                "开启需要 settings.workflow_engine_enabled=true 且 kb.config workflow.enabled=true"
            )

    def _conn(self) -> Any:
        return connect(self.db_path)

    # ------------------------------------------------------- capabilities

    def register_node_handlers(self, host: Any = None) -> None:
        """把全部节点 handler 注册为 workflow_node capability（P6 开放面）。"""
        target = host or self.host
        for name in NODE_TYPES:
            target.register_capability(
                kind="workflow_node",
                name=name,
                handler=NODE_HANDLERS[name],
                plugin="workflow",
            )

    def _dispatch(self, node: NodeSpec, ctx: NodeContext) -> NodeResult:
        capability = self.host.get_capability("workflow_node", node.type)
        if capability is None:
            return NodeResult(
                status="failed",
                error=f"节点类型 {node.type} 未注册（workflow_node capability 缺失）",
            )
        result = capability.handler(ctx)
        if not isinstance(result, NodeResult):
            return NodeResult(status="failed", error=f"节点 {node.id} handler 返回非 NodeResult")
        return result

    # ------------------------------------------------------- definitions

    def create_definition(
        self,
        owner: dict[str, Any],
        dsl: dict[str, Any],
        *,
        description: str = "",
        scope: str = "personal",
        scope_id: str = "",
        eval_scenarios: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self._ensure_enabled()
        spec = parse_dsl(dsl, max_nodes=self.cfg.get("max_nodes", 200))
        self._ensure_handoff_allowed(spec)
        role = str(owner.get("role") or "member")
        if scope not in VALID_SCOPES:
            raise WorkflowError(f"scope 必须是 {sorted(VALID_SCOPES)}")
        if scope == "org" and role != "admin":
            raise WorkflowError("只有管理员能创建全公司工作流")
        if scope == "department":
            scope_id = scope_id or str(owner.get("department") or "")
        else:
            scope_id = ""
        # J7: eval_scenarios is a persisted contract consumed by promote/dry-run.
        scenarios = validate_contract("eval_scenarios", _jsonable(eval_scenarios or []))
        now = iso()
        definition_id = new_id("wfd")
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO workflow_definitions(
                        id, name, description, scope, scope_id, owner_id, version,
                        dsl_json, status, eval_scenarios, created_at, updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        definition_id,
                        spec.name,
                        (description or "").strip()[:2000],
                        scope,
                        scope_id,
                        str(owner.get("id") or ""),
                        spec.version,
                        dump_json(dsl),
                        "draft",
                        dump_json(scenarios),
                        now,
                        now,
                    ),
                )
                self._append_definition_event(
                    conn,
                    definition_id,
                    "definition_transition",
                    {
                        "from_status": "",
                        "to_status": "draft",
                        "dsl_version": spec.version,
                        "actor_id": str(owner.get("id") or ""),
                        "diff": "",
                    },
                    actor=str(owner.get("id") or ""),
                )
        finally:
            conn.close()
        return self.get_definition(definition_id) or {}

    def new_definition_version(
        self, definition_id: str, owner: dict[str, Any], dsl: dict[str, Any]
    ) -> dict[str, Any]:
        """任何编辑生成新 draft 版本（version+1）；运行中实例钉住旧版本快照。"""
        self._ensure_enabled()
        definition = self.get_definition(definition_id)
        if definition is None:
            raise WorkflowError("工作流定义不存在")
        role = str(owner.get("role") or "member")
        if role != "admin" and str(owner.get("id") or "") != str(definition.get("owner_id") or ""):
            raise WorkflowError("只有定义作者（或管理员）可以编辑")
        data = dict(dsl)
        data["version"] = int(definition.get("version") or 0) + 1
        spec = parse_dsl(data, max_nodes=self.cfg.get("max_nodes", 200))
        self._ensure_handoff_allowed(spec)
        if spec.name != str(definition.get("name") or ""):
            raise WorkflowError("新版本不能改名（name 是定义的身份）")
        old_status = str(definition.get("status") or "")
        conn = self._conn()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE workflow_definitions SET version=?, dsl_json=?, status='draft',"
                    " approved_by='', approved_at='', promoted_by='', promoted_at='',"
                    " tool_whitelist_json='[]', updated_at=? WHERE id=? AND version=?",
                    (spec.version, dump_json(data), iso(), definition_id, definition["version"]),
                )
                if cur.rowcount != 1:
                    raise WorkflowError("版本冲突：定义已被并发修改，请重读后重试")
                self._append_definition_event(
                    conn,
                    definition_id,
                    "definition_transition",
                    {
                        "from_status": old_status,
                        "to_status": "draft",
                        "dsl_version": spec.version,
                        "actor_id": str(owner.get("id") or ""),
                        "diff": _dsl_diff_summary(definition.get("dsl"), data),
                    },
                    actor=str(owner.get("id") or ""),
                )
        finally:
            conn.close()
        return self.get_definition(definition_id) or {}

    def get_definition(self, definition_id: str) -> dict[str, Any] | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM workflow_definitions WHERE id=?", (definition_id,)
            ).fetchone()
            if row is None:
                return None
            item = dict(row)
            item["dsl"] = load_json(item.pop("dsl_json"), {})
            item["eval_scenarios"] = load_json(item.pop("eval_scenarios"), [])
            item["tool_whitelist"] = load_json(item.pop("tool_whitelist_json", "[]"), [])
            return item
        finally:
            conn.close()

    @staticmethod
    def can_view_definition(user: dict[str, Any], definition: dict[str, Any]) -> bool:
        """定义可见性（与 bots.list_for 同一套 scope 分级）：

        admin 全量；作者任意状态可见；department/org 仅 approved/promoted 后
        对同部门/全员可见；draft 只有作者（spec §4.2：draft 绑定创建者）。
        """
        role = str(user.get("role") or "member")
        if role == "admin":
            return True
        if str(user.get("id") or "") == str(definition.get("owner_id") or ""):
            return True
        scope = str(definition.get("scope") or "personal")
        status = str(definition.get("status") or "")
        if status not in {"approved", "promoted"}:
            return False
        if scope == "department":
            return str(definition.get("scope_id") or "") == str(user.get("department") or "")
        if scope == "org":
            return True
        return False

    def visible_definitions(self, user: dict[str, Any]) -> list[dict[str, Any]]:
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM workflow_definitions ORDER BY created_at DESC, id"
            ).fetchall()
        finally:
            conn.close()
        items = []
        for row in rows:
            item = dict(row)
            item["dsl"] = load_json(item.pop("dsl_json"), {})
            item["eval_scenarios"] = load_json(item.pop("eval_scenarios"), [])
            item["tool_whitelist"] = load_json(item.pop("tool_whitelist_json", "[]"), [])
            if self.can_view_definition(user, item):
                items.append(_definition_summary(item))
        return items

    def _can_approve_definition(self, definition: dict[str, Any], actor: dict[str, Any]) -> bool:
        role = str(actor.get("role") or "member")
        if role == "admin":
            return True
        scope = str(definition.get("scope") or "personal")
        if scope == "personal":
            return str(actor.get("id") or "") == str(definition.get("owner_id") or "")
        if scope == "department" and role == "manager":
            return str(definition.get("scope_id") or "") == str(actor.get("department") or "")
        return False

    def _transition_definition(
        self,
        definition_id: str,
        *,
        expected: str,
        target: str,
        actor: dict[str, Any],
        extra_columns: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """条件 UPDATE + 事件追加：跃迁幂等可重放（P5/P9）。"""
        definition = self.get_definition(definition_id)
        if definition is None:
            raise WorkflowError("工作流定义不存在")
        if not self._can_approve_definition(definition, actor):
            raise WorkflowError(
                f"没有权限把工作流转为 {target}（scope={definition.get('scope')}，"
                f"actor role={actor.get('role') or 'member'}）"
            )
        if str(definition.get("status")) == target:
            return definition  # 幂等重放：已处于目标状态
        columns = ", ".join(f"{key}=?" for key in extra_columns)
        sets = "status=?, updated_at=?"
        if columns:
            sets += f", {columns}"
        conn = self._conn()
        try:
            with conn:
                cur = conn.execute(
                    f"UPDATE workflow_definitions SET {sets} WHERE id=? AND status=?",
                    (
                        target,
                        iso(),
                        *extra_columns.values(),
                        definition_id,
                        expected,
                    ),
                )
                if cur.rowcount != 1:
                    raise WorkflowError(
                        f"状态跃迁失败：定义当前不是 {expected}（可能已被并发跃迁）"
                    )
                self._append_definition_event(
                    conn,
                    definition_id,
                    "definition_transition",
                    {
                        "from_status": expected,
                        "to_status": target,
                        "dsl_version": int(definition.get("version") or 0),
                        "actor_id": str(actor.get("id") or ""),
                        **payload,
                    },
                    actor=str(actor.get("id") or ""),
                )
        finally:
            conn.close()
        return self.get_definition(definition_id) or {}

    def _validate_tool_whitelist(self, whitelist: list[str]) -> None:
        """审批时校验白名单（P1 fail-closed）：每个冻结工具必须在注册表中可用。

        注册表不可枚举（无 list_tools，如测试 fake 未实现）时跳过校验并在
        事件里如实记录 unvalidated=true——不伪造可用性声明（P2）。
        """
        if not whitelist:
            return
        lister = getattr(self.tools, "list_tools", None)
        if not callable(lister):
            LOG.warning(
                "workflow approve: tool registry not enumerable; whitelist %s unvalidated",
                whitelist,
            )
            return
        try:
            known = {str(getattr(item, "name", "")) for item in lister()}
        except Exception as exc:  # noqa: BLE001 - 枚举失败按 fail-closed 处理
            raise WorkflowError(
                f"工具注册表枚举失败（{type(exc).__name__}），拒绝批准：白名单冻结前"
                f"须逐个确认可用性（P1 fail-closed）"
            ) from exc
        unknown = [tool for tool in whitelist if tool not in known]
        if unknown:
            raise WorkflowError(
                f"工具 {unknown} 不在工具注册表中：白名单随审批冻结须可见可用，"
                "请先注册工具或改用已注册工具（P1 fail-closed）"
            )

    def approve_definition(self, definition_id: str, actor: dict[str, Any]) -> dict[str, Any]:
        """draft → approved（作者自批；personal 即生效的对齐 BotStore 先例）。

        审批同时冻结版本工具白名单（spec §3）：白名单写入定义版本并随实例
        快照持久化；未注册工具拒绶批准（P1 fail-closed）。
        """
        self._ensure_enabled()
        definition = self.get_definition(definition_id)
        if definition is None:
            raise WorkflowError("工作流定义不存在")
        role = str(actor.get("role") or "member")
        is_owner = str(actor.get("id") or "") == str(definition.get("owner_id") or "")
        if not (is_owner or role == "admin"):
            raise WorkflowError("只有定义作者或管理员可以批准（draft → approved）")
        spec = parse_dsl(definition.get("dsl") or {}, max_nodes=self.cfg.get("max_nodes", 200))
        whitelist = _compute_tool_whitelist(spec)
        self._validate_tool_whitelist(whitelist)
        return self._transition_definition(
            definition_id,
            expected="draft",
            target="approved",
            actor=actor,
            extra_columns={
                "approved_by": str(actor.get("id") or ""),
                "approved_at": iso(),
                "tool_whitelist_json": dump_json(whitelist),
            },
            payload={"diff": "", "tool_whitelist": whitelist},
        )

    def promote_definition(self, definition_id: str, actor: dict[str, Any]) -> dict[str, Any]:
        """approved → promoted（manager/admin；必须自带 eval 场景，机械门禁）。"""
        self._ensure_enabled()
        definition = self.get_definition(definition_id)
        if definition is None:
            raise WorkflowError("工作流定义不存在")
        if str(definition.get("scope") or "personal") == "personal":
            raise WorkflowError("personal scope 无需 promote（approved 即可绑定运行）")
        if not definition.get("eval_scenarios"):
            raise WorkflowError(
                "没有 eval 场景的 definition 不可 promoted（机械门禁："
                "dry-run 输入 → 期望节点路径 / 产物断言，见 task-selfiter-eval-gate）"
            )
        spec = parse_dsl(definition.get("dsl") or {}, max_nodes=self.cfg.get("max_nodes", 200))
        whitelist = _compute_tool_whitelist(spec)
        self._validate_tool_whitelist(whitelist)
        return self._transition_definition(
            definition_id,
            expected="approved",
            target="promoted",
            actor=actor,
            extra_columns={
                "promoted_by": str(actor.get("id") or ""),
                "promoted_at": iso(),
                "tool_whitelist_json": dump_json(whitelist),
            },
            payload={"scope": str(definition.get("scope") or ""), "tool_whitelist": whitelist},
        )

    def reject_definition(self, definition_id: str, actor: dict[str, Any]) -> dict[str, Any]:
        """任意非终态 → rejected（终态）。"""
        self._ensure_enabled()
        definition = self.get_definition(definition_id)
        if definition is None:
            raise WorkflowError("工作流定义不存在")
        if str(definition.get("status")) == "rejected":
            return definition
        return self._transition_definition(
            definition_id,
            expected=str(definition.get("status")),
            target="rejected",
            actor=actor,
            extra_columns={},
            payload={"reason": "rejected by actor"},
        )

    # -------------------------------------------------------- instances

    def start_instance(
        self,
        definition_id: str,
        *,
        user: dict[str, Any],
        conversation_id: str = "",
        inputs: dict[str, Any] | None = None,
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        """创建并同步运行实例（接线前的引擎内入口，保留给测试/内联模式）。

        业务幂等键命中时返回既有实例摘要（P9：重复提交不重放副作用），不重入执行。
        生产路径走 ``create_instance`` + 队列（见 main.py / worker.py 接线）。
        """
        self._ensure_enabled()
        summary = self.create_instance(
            definition_id,
            user=user,
            conversation_id=conversation_id,
            inputs=inputs,
            idempotency_key=idempotency_key,
        )
        if summary.get("status") != "running":
            return summary  # 幂等命中既有实例：不重入执行循环（P9）。
        return self._serialized_run(str(summary["instance_id"]))

    def _build_scope_snapshot(
        self, spec: WorkflowSpec, definition: dict[str, Any]
    ) -> dict[str, Any]:
        """实例启动时的权限/白名单快照（挂起恢复/重放按快照执行，不漂移）。

        - tools：定义版本冻结的工具白名单（审批时写入；空则按当前 DSL 推导，
          兼容接线前的旧定义）；
        - bots：bot_step 的 bot 身份 + scope/scope_id 快照（权限要求随实例
          持久化，借用 po-workflow recovery 思想，评审六节 #2）。
        """
        tools = list(definition.get("tool_whitelist") or []) or _compute_tool_whitelist(spec)
        bots: dict[str, dict[str, Any]] = {}
        for node in spec.nodes:
            if node.type not in {"bot_step", "handoff"}:
                continue
            bot = self._find_bot(str(node.params.get("bot") or ""))
            if bot is None:
                continue  # 执行期 live 检查会给出明确错误
            bots[node.id] = {
                "bot_id": str(bot.get("id") or ""),
                "name": str(bot.get("name") or ""),
                "scope": str(bot.get("scope") or "personal"),
                "scope_id": str(bot.get("scope_id") or ""),
                "capability": str(node.params.get("capability") or ""),
            }
        return {
            "tools": tools,
            "bots": bots,
            "definition_scope": str(definition.get("scope") or ""),
            "approved_by": str(definition.get("approved_by") or ""),
            "frozen_at": iso(),
        }

    def create_instance(
        self,
        definition_id: str,
        *,
        user: dict[str, Any],
        conversation_id: str = "",
        inputs: dict[str, Any] | None = None,
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        """只创建实例（status=running），不执行任何节点——接线拆分的一半。

        API 创建后把 ``workflow_run`` 任务入队，由 worker 消费执行（P9：执行
        不占 API 线程；任务重投递安全，``run`` 对终态实例幂等）。无队列部署
        （单机 dark launch）由 API 侧内联 ``run`` 兑现端到端。
        """
        self._ensure_enabled()
        definition = self.get_definition(definition_id)
        if definition is None:
            raise WorkflowError("工作流定义不存在")
        status = str(definition.get("status") or "")
        if status not in {"approved", "promoted"}:
            raise WorkflowError(
                f"只有 approved/promoted 的定义可以生产运行（当前 {status}；"
                "draft 请走 dry-run，见阶段一会话内插件层）"
            )
        key = (idempotency_key or "").strip()
        dsl_key = str(definition.get("dsl", {}).get("idempotency_key") or "").strip()
        if not key and dsl_key:
            # DSL 幂等键模板按 initial_inputs 渲染占位符（{inputs.x}）；
            # 未命中的占位符原样保留（软失败 P4）。
            key = render_template(
                dsl_key, {"inputs": _jsonable(inputs or {}), "slots": {}}
            ).strip()
        if not key:
            key = _derive_instance_key(
                definition_id, int(definition.get("version") or 0), inputs
            )
        if key:
            existing = self._find_by_idempotency_key(key)
            if existing is not None:
                return _instance_summary(existing)
        dsl = dict(definition.get("dsl") or {})
        spec = parse_dsl(dsl, max_nodes=self.cfg.get("max_nodes", 200))
        # handoff 门禁同样守新建实例（运行中实例钉住版本，不受门禁翻转影响）。
        self._ensure_handoff_allowed(spec)
        budget = {**self.cfg.get("default_budget", {}), **spec.budget}
        snapshot = self._build_scope_snapshot(spec, definition)
        instance_id = new_id("wfi")
        node_states = {node.id: "pending" for node in spec.nodes}
        conn = self._conn()
        try:
            creator = self._load_user(conn, str(user.get("id") or ""))
            try:
                with conn:
                    conn.execute(
                        """
                        INSERT INTO workflow_instances(
                            id, definition_id, definition_version, status, current_node_id,
                            node_states_json, suspend_reason, budget_json, usage_json,
                            idempotency_key, dsl_json, scope_snapshot_json, created_by,
                            conversation_id, created_at, started_at)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            instance_id,
                            definition_id,
                            int(definition.get("version") or spec.version),
                            "running",
                            "",
                            dump_json(node_states),
                            "",
                            dump_json(budget),
                            dump_json({}),
                            key,
                            dump_json(dsl),  # 版本钉住快照（P9：恢复重放不换输入）
                            dump_json(snapshot),  # 权限/白名单快照（恢复/重放不漂移）
                            str(user.get("id") or ""),
                            str(conversation_id or ""),
                            iso(),
                            iso(),
                        ),
                    )
                    self._append_event(
                        conn,
                        instance_id,
                        "instance_started",
                        {
                            "definition_id": definition_id,
                            "definition_version": int(definition.get("version") or 0),
                            "created_by": str(user.get("id") or ""),
                            "idempotency_key": key,
                            "initial_inputs": _jsonable(inputs or {}),
                            "definition_scope": str(definition.get("scope") or ""),
                        },
                        actor=str(user.get("id") or ""),
                    )
            except Exception as exc:
                if is_integrity_error(exc) and key:
                    # 并发同键提交：唯一索引裁决，胜者实例返回给双方（P9 幂等）。
                    existing = self._find_by_idempotency_key(key)
                    if existing is not None:
                        return _instance_summary(existing)
                raise
        finally:
            conn.close()
        instance = self.get_instance(instance_id)
        if instance is None:  # pragma: no cover - insert failed loudly above
            raise WorkflowError("实例创建失败")
        instance["created_by_user"] = creator or {}
        instance["initial_inputs"] = _jsonable(inputs or {})
        instance["definition_scope"] = str(definition.get("scope") or "")
        return _instance_summary(instance)

    def get_instance(self, instance_id: str) -> dict[str, Any] | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM workflow_instances WHERE id=?", (instance_id,)
            ).fetchone()
            if row is None:
                return None
            instance = _row_to_instance(row)
            event = self._latest_event_value(conn, instance_id, "instance_started") or {}
            instance["initial_inputs"] = event.get("initial_inputs") or {}
            instance["definition_scope"] = str(event.get("definition_scope") or "")
            instance["created_by_user"] = self._load_user(
                conn, str(instance.get("created_by") or "")
            ) or {}
            return instance
        finally:
            conn.close()

    def instance_summary(self, instance: dict[str, Any]) -> dict[str, Any]:
        """公共摘要视图（API 用）：状态 / 挂起原因 / 节点进度 / 用量。"""
        return _instance_summary(instance)

    def cancel_instance(self, instance_id: str, actor: dict[str, Any], reason: str = "") -> dict[str, Any]:
        self._ensure_enabled()
        instance = self.get_instance(instance_id)
        if instance is None:
            raise WorkflowError("工作流实例不存在")
        if instance["status"] in {"completed", "cancelled"}:
            return _instance_summary(instance)
        conn = self._conn()
        try:
            with conn:
                conn.execute(
                    "UPDATE workflow_instances SET status='cancelled', completed_at=?,"
                    " suspend_reason='' WHERE id=?",
                    (iso(), instance_id),
                )
                self._append_event(
                    conn,
                    instance_id,
                    "instance_cancelled",
                    {
                        "reason": str(reason or "")[:500],
                        "actor_id": str(actor.get("id") or ""),
                    },
                    actor=str(actor.get("id") or ""),
                )
        finally:
            conn.close()
        fresh = self.get_instance(instance_id)
        return _instance_summary(fresh or instance)

    def _pending_requirements(
        self, conn: Any, instance_id: str
    ) -> list[dict[str, Any]]:
        """实例未决审批要求（approval_requested 事件快照，approval_decided 后移除）。"""
        requested: dict[str, dict[str, Any]] = {}
        decided: set[str] = set()
        for event in self._load_events(conn, instance_id):
            event_type = str(event.get("event_type"))
            payload = event.get("payload") or {}
            node_id = str(payload.get("node_id") or "")
            if event_type == "approval_requested":
                requested[node_id] = {**payload, "requested_at": str(event.get("ts") or "")}
            elif event_type == "approval_decided":
                decided.add(node_id)
        return [p for node_id, p in requested.items() if node_id not in decided]

    def _can_view_instance(
        self,
        conn: Any,
        instance: dict[str, Any],
        user: dict[str, Any],
        *,
        requirements: list[dict[str, Any]] | None = None,
    ) -> bool:
        """实例可见面：发起人、admin，或该实例当前卡点的审批人。

        审批人判定与 can_approve 同源（_can_approve_event 按事件快照 scope 分级），
        不另造第二套判定；非审批人/他部门可见面不扩大。
        """
        if str(instance.get("created_by") or "") == str(user.get("id") or ""):
            return True
        if str(user.get("role") or "") == "admin":
            return True
        if (
            str(instance.get("status") or "") != "suspended"
            or str(instance.get("suspend_reason") or "") != "approval_pending"
        ):
            return False
        if requirements is None:
            requirements = self._pending_requirements(conn, str(instance.get("id") or ""))
        return any(self._can_approve_event(req, user) for req in requirements)

    def can_view_instance(self, instance: dict[str, Any], user: dict[str, Any]) -> bool:
        """供 API 层复用的实例可见面判定（与 pending_approvals 同源）。"""
        conn = self._conn()
        try:
            return self._can_view_instance(conn, instance, user)
        finally:
            conn.close()

    def pending_approvals(self, user: dict[str, Any]) -> list[dict[str, Any]]:
        """当前用户可看到的待审批门列表（审批 UI 数据源）。

        可见性 = 实例发起人 / admin / 当前卡点的审批人（与 can_approve 同源，
        按 approval_requested 事件快照 scope 分级）；can_approve 校验规则零变化——
        发起人与 admin 可见无权限卡点（知道自己流程卡在哪），审批人只见自己
        可批的卡点。
        """
        self._ensure_enabled()
        user_id = str(user.get("id") or "")
        role = str(user.get("role") or "member")
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM workflow_instances WHERE status='suspended'"
                " AND suspend_reason='approval_pending' ORDER BY created_at DESC LIMIT 200"
            ).fetchall()
            definition_names: dict[str, str] = {}
            results: list[dict[str, Any]] = []
            for row in rows:
                instance = _row_to_instance(row)
                is_owner = str(instance.get("created_by") or "") == user_id
                is_admin = role == "admin"
                requirements = self._pending_requirements(conn, instance["id"])
                if not requirements or not self._can_view_instance(
                    conn, instance, user, requirements=requirements
                ):
                    continue
                for requirement in requirements:
                    can_approve = self._can_approve_event(requirement, user)
                    if not (is_owner or is_admin or can_approve):
                        continue
                    node_id = str(requirement.get("node_id") or "")
                    definition_id = str(instance.get("definition_id") or "")
                    if definition_id not in definition_names:
                        definition = self.get_definition(definition_id)
                        definition_names[definition_id] = str((definition or {}).get("name") or "")
                    results.append(
                        {
                            "instance_id": instance["id"],
                            "definition_id": definition_id,
                            "definition_name": definition_names[definition_id],
                            "node_id": node_id,
                            "approvers": str(requirement.get("approvers") or ""),
                            "department": str(requirement.get("department") or ""),
                            "requested_at": str(requirement.get("requested_at") or ""),
                            "input_hash": str(requirement.get("input_hash") or ""),
                            "can_approve": can_approve,
                            "created_by": str(instance.get("created_by") or ""),
                            "conversation_id": str(instance.get("conversation_id") or ""),
                        }
                    )
            return results
        finally:
            conn.close()

    # ------------------------------------------------------------ events

    _EVENT_SEQ_RETRIES = 5

    def _append_event(
        self,
        conn: Any,
        instance_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        actor: str = "system",
        definition_id: str = "",
    ) -> dict[str, Any]:
        """append-only 事件追加（P5），seq 进程内串行分配 + 唯一索引兜底（P9）。

        - 进程内：``_event_lock`` 消除 max(seq)+1 读-写竞态（并发触发/恢复）；
        - 跨进程：``uq_workflow_events_seq`` 把静默重复转成响亮约束错误。
          SQLite 语句级重试不伤事务；PG 撞索引需整事务回滚（同事务其他写
          一并回滚，由队列任务级重试兑底——生产 PG 同实例并发仅 worker 单
          写者，dark launch 期无此流量）。
        """
        with self._event_lock:
            for attempt in range(self._EVENT_SEQ_RETRIES):
                try:
                    row = conn.execute(
                        "SELECT max(seq) AS m FROM workflow_events WHERE instance_id=?",
                        (instance_id,),
                    ).fetchone()
                    seq = int((row["m"] if row else 0) or 0) + 1
                    event = {
                        "id": new_id("wfe"),
                        "instance_id": instance_id,
                        "definition_id": definition_id,
                        "seq": seq,
                        "ts": iso(),
                        "actor": actor,
                        "event_type": event_type,
                        "payload": _jsonable(payload),
                    }
                    conn.execute(
                        "INSERT INTO workflow_events(id, instance_id, definition_id, seq, ts, actor,"
                        " event_type, payload_json) VALUES(?,?,?,?,?,?,?,?)",
                        (
                            event["id"],
                            instance_id,
                            definition_id,
                            seq,
                            event["ts"],
                            actor,
                            event_type,
                            dump_json(event["payload"]),
                        ),
                    )
                    return event
                except Exception as exc:  # noqa: BLE001 - 仅重试唯一约束冲突
                    if not is_integrity_error(exc) or attempt == self._EVENT_SEQ_RETRIES - 1:
                        raise
                    if getattr(conn, "is_postgres", False):
                        conn.rollback()  # PG：abort 的事务必须回滚才能继续
                    continue
        raise WorkflowError("事件 seq 分配重试耗尽")  # pragma: no cover - 循环必返

    def _append_definition_event(
        self, conn: Any, definition_id: str, event_type: str, payload: dict[str, Any], *, actor: str
    ) -> dict[str, Any]:
        """定义级事件（instance_id=''）：seq 串行分配 + 唯一索引兜底，同 _append_event。"""
        with self._event_lock:
            for attempt in range(self._EVENT_SEQ_RETRIES):
                try:
                    row = conn.execute(
                        "SELECT max(seq) AS m FROM workflow_events WHERE definition_id=?"
                        " AND instance_id=''",
                        (definition_id,),
                    ).fetchone()
                    seq = int((row["m"] if row else 0) or 0) + 1
                    conn.execute(
                        "INSERT INTO workflow_events(id, instance_id, definition_id, seq, ts, actor,"
                        " event_type, payload_json) VALUES(?,?,?,?,?,?,?,?)",
                        (
                            new_id("wfe"),
                            "",
                            definition_id,
                            seq,
                            iso(),
                            actor,
                            event_type,
                            dump_json(_jsonable(payload)),
                        ),
                    )
                    return {}
                except Exception as exc:  # noqa: BLE001 - 仅重试唯一约束冲突
                    if not is_integrity_error(exc) or attempt == self._EVENT_SEQ_RETRIES - 1:
                        raise
                    if getattr(conn, "is_postgres", False):
                        conn.rollback()
                    continue
        raise WorkflowError("定义事件 seq 分配重试耗尽")  # pragma: no cover - 循环必返

    def _load_events(self, conn: Any, instance_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM workflow_events WHERE instance_id=? ORDER BY seq", (instance_id,)
        ).fetchall()
        events = []
        for row in rows:
            event = dict(row)
            event["payload"] = load_json(event.pop("payload_json"), {})
            events.append(event)
        return events

    def list_events(self, instance_id: str) -> list[dict[str, Any]]:
        conn = self._conn()
        try:
            return self._load_events(conn, instance_id)
        finally:
            conn.close()

    def list_journal(self, instance_id: str) -> list[JournalEntry]:
        conn = self._conn()
        try:
            return WorkflowJournal(conn).load_prefix(instance_id)
        finally:
            conn.close()

    @staticmethod
    def _unresolved_started(conn: Any, instance_id: str, node_id: str) -> bool:
        """该节点最近一次尝试是否停在 started（崩溃窗口，结果未知）。

        done/failed 总是紧随其 started 之后落库，故只看末条：started 为末条
        即副作用已执行但终态未写——默认拒绝重放（P9 防重复副作用），由
        force_side_effect 显式接管。实例级意图标记，与重放游标无关
        （node_states 保留时游标不会走到旧条目）。

        按节点键（不含 input_hash）键控（Item 20）：input_hash 含 slots——
        崩溃伴随 node_states 丢失且 slots 运行中变化时，同节点会以新
        input_hash 重放（spec 规则 1 只规定哈希不匹配即停，对「节点上次尝试
        结果未知」不感知），哨兵若按输入哈希键控就挡不住换哈希重放。不可逆
        节点的哨兵面 = 节点最近一次尝试：只要末条是 started 就拒绝自动重放。
        """
        row = conn.execute(
            "SELECT status FROM workflow_journal WHERE instance_id=? AND node_id=?"
            " AND status IN ('started','done','failed')"
            " ORDER BY position DESC LIMIT 1",
            (instance_id, node_id),
        ).fetchone()
        return bool(row) and str(row["status"]) == "started"

    def _latest_event_value(self, conn: Any, instance_id: str, event_type: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT payload_json FROM workflow_events WHERE instance_id=? AND event_type=?"
            " ORDER BY seq DESC LIMIT 1",
            (instance_id, event_type),
        ).fetchone()
        return load_json(row["payload_json"], None) if row else None

    def _load_user(self, conn: Any, user_id: str) -> dict[str, Any] | None:
        if not user_id:
            return None
        try:
            row = conn.execute(
                "SELECT id, username, department, role FROM users WHERE id=?", (user_id,)
            ).fetchone()
        except Exception:  # noqa: BLE001 - users 表缺失时软失败
            return None
        return dict(row) if row else None

    # ------------------------------------------------------------- slots

    def _latest_slots(self, events: list[dict[str, Any]]) -> dict[str, Any]:
        slots: dict[str, Any] = {}
        for event in events:
            if str(event.get("event_type")) != "slot_filled":
                continue
            payload = event.get("payload") or {}
            values = payload.get("values") or {}
            if isinstance(values, dict):
                slots.update(values)
        return slots

    def _find_by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT id FROM workflow_instances WHERE idempotency_key=?", (key,)
            ).fetchone()
            return self.get_instance(str(row["id"])) if row else None
        finally:
            conn.close()

    def _find_bot(self, reference: str) -> dict[str, Any] | None:
        bots = self.bots
        if bots is None:
            return None
        getter = getattr(bots, "get", None)
        if callable(getter):
            bot = getter(reference)
            if bot is not None:
                return bot
        finder = getattr(bots, "find_by_name", None)
        if callable(finder):
            return finder(reference)
        return None

    # ----------------------------------------------------------- run loop

    def _instance_lock(self, instance_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._instance_locks.get(instance_id)
            if lock is None:
                lock = threading.Lock()
                self._instance_locks[instance_id] = lock
            return lock

    def _serialized_run(self, instance_id: str) -> dict[str, Any]:
        """同实例并发触发/恢复串行化（P9，进程内）：锁内重读状态再入循环。

        只允许 running 实例入循环；挂起实例做超时升级检查后返回（恢复必须
        走 record_resume/resume 注入外部事件，防止并发触发把挂起实例重跑成
        双份 node_started）。跨进程互斥由 worker 队列串行消费 + journal 幂等
        兑顶（不可逆节点另有写前标记，见 _try_replay）。
        """
        with self._instance_lock(instance_id):
            instance = self.get_instance(instance_id)
            if instance is None:
                raise WorkflowError("工作流实例不存在")
            if instance["status"] in {"completed", "failed", "cancelled"}:
                return _instance_summary(instance)
            if instance["status"] == "suspended":
                self._maybe_escalate_suspend_timeout(instance)
                self._redispatch_bot_wait(self.get_instance(instance_id) or instance)
                return _instance_summary(self.get_instance(instance_id) or instance)
            return self._run_loop(instance)

    def run(self, instance_id: str) -> dict[str, Any]:
        """入口（幂等）：完成/失败/取消的实例直接返回；挂起实例只做超时升级检查。

        同实例并发调用串行化（进程内锁）：第二个调用等第一个落地后重读状态，
        看到的要么是终态（直接返回）要么是挂起（只做升级检查）——不会双跑。
        """
        self._ensure_enabled()
        instance = self.get_instance(instance_id)
        if instance is None:
            raise WorkflowError("工作流实例不存在")
        if instance["status"] in {"completed", "failed", "cancelled"}:
            return _instance_summary(instance)
        if instance["status"] == "suspended":
            self._maybe_escalate_suspend_timeout(instance)
            self._redispatch_bot_wait(self.get_instance(instance_id) or instance)
            return _instance_summary(self.get_instance(instance_id) or instance)
        return self._serialized_run(instance_id)

    # -------------------------------------------------- bot_step queue seam

    def _dispatch_bot_step_job(self, instance: dict[str, Any], node_id: str, input_hash: str) -> None:
        """派发 workflow_bot_step 任务（best-effort，P4）：失败只记日志，实例

        保持挂起 bot_wait；丢失的任务由 run() 的重派发兑底（幂等：任务处理端
        凭 bot_step_result 事件去重，重复入队无害）。
        """
        if self.bot_step_dispatcher is None:
            return
        payload = {
            "instance_id": str(instance.get("id") or ""),
            "definition_id": str(instance.get("definition_id") or ""),
            "node_id": str(node_id),
            "input_hash": str(input_hash),
            "user_id": str(instance.get("created_by") or ""),
            "conversation_id": str(instance.get("conversation_id") or ""),
        }
        try:
            self.bot_step_dispatcher("workflow_bot_step", payload)
        except Exception as exc:  # noqa: BLE001 - 派发失败不阻断引擎（P4）
            LOG.warning("workflow bot step dispatch failed: %s", exc)

    def _dispatch_workflow_run(self, instance: dict[str, Any]) -> None:
        """bot 步完成后重入队 workflow_run 续跑（best-effort，P4）。"""
        if self.bot_step_dispatcher is None:
            return
        payload = {
            "instance_id": str(instance.get("id") or ""),
            "definition_id": str(instance.get("definition_id") or ""),
            "user_id": str(instance.get("created_by") or ""),
            "conversation_id": str(instance.get("conversation_id") or ""),
        }
        try:
            self.bot_step_dispatcher("workflow_run", payload)
        except Exception as exc:  # noqa: BLE001 - 派发失败不阻断引擎（P4）
            LOG.warning("workflow run redispatch failed: %s", exc)

    def _redispatch_bot_wait(self, instance: dict[str, Any]) -> None:
        """挂起在 bot_wait 的实例重派发 bot 任务（任务丢失的死锁兑底，幂等）。

        run() 对挂起实例的每次触达都会走到这里：派发是幂等的（任务处理端凭
        bot_step_result 事件去重），不会产生重复 bot 调用。
        """
        if self.bot_step_dispatcher is None:
            return
        if instance.get("status") != "suspended" or instance.get("suspend_reason") != "bot_wait":
            return
        node_id = str(instance.get("current_node_id") or "")
        if not node_id:
            return
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT payload_json FROM workflow_events WHERE instance_id=?"
                " AND event_type='bot_step_dispatched' ORDER BY seq DESC LIMIT 1",
                (instance["id"],),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return
        payload = load_json(row["payload_json"], {})
        if str(payload.get("node_id") or "") != node_id:
            return
        input_hash = str(payload.get("input_hash") or "")
        if input_hash:
            self._dispatch_bot_step_job(instance, node_id, input_hash)

    def execute_bot_step(self, instance_id: str, node_id: str, input_hash: str) -> dict[str, Any]:
        """worker 消费 workflow_bot_step 任务的执行端（P9 幂等）。

        - 凭 bot_step_dispatched 事件取证（question/evidence/bot 快照）：拒绝
          无派发事件的盲执行；
        - 同 input_hash 的 bot_step_result 事件已存在时不再调 bot（任务重投递
          安全），直接重入队 workflow_run；
        - 崩溃窗口（bot 已调、事件未写）由任务重试重跑——LLM 调用无需确定性
          （journal 规则 4），无重复业务副作用。
        """
        self._ensure_enabled()
        instance = self.get_instance(instance_id)
        if instance is None:
            raise WorkflowError("工作流实例不存在")
        with self._instance_lock(instance_id):
            instance = self.get_instance(instance_id)
            if instance is None:
                raise WorkflowError("工作流实例不存在")
            if instance["status"] in {"completed", "failed", "cancelled"}:
                # 终态实例不再执行（审批驳回/取消后晚到的任务不烧 token）。
                return _instance_summary(instance)
            conn = self._conn()
            try:
                events = self._load_events(conn, instance_id)
                dispatch_payload: dict[str, Any] = {}
                for event in reversed(events):
                    if str(event.get("event_type")) != "bot_step_dispatched":
                        continue
                    payload = event.get("payload") or {}
                    if str(payload.get("node_id")) != node_id:
                        continue
                    if str(payload.get("input_hash")) != input_hash:
                        continue
                    dispatch_payload = payload
                    break
                if not dispatch_payload:
                    raise WorkflowError(
                        f"节点 {node_id} 没有匹配 input_hash={input_hash[:8]} 的"
                        "bot_step_dispatched 事件（拒绝盲执行）"
                    )
                has_result = any(
                    str(event.get("event_type")) == "bot_step_result"
                    and str((event.get("payload") or {}).get("node_id")) == node_id
                    and str((event.get("payload") or {}).get("input_hash")) == input_hash
                    for event in events
                )
                if not has_result:
                    self._execute_bot_step_payload(conn, instance, node_id, dispatch_payload)
                # bot 结果已回填真相层：挂起在 bot_wait 的实例翻回 running，
                # 随后的 workflow_run 凭事件回收产物并续跑（与 approval 恢复
                # 同一形态：事件先落库，状态翻转在后，P5/P9）。其他挂起原因
                # （如审批卡点）不被晚到的 bot 任务错误恢复。
                if (
                    instance["status"] == "suspended"
                    and instance.get("suspend_reason") == "bot_wait"
                ):
                    with conn:
                        conn.execute(
                            "UPDATE workflow_instances SET status='running',"
                            " suspend_reason='' WHERE id=?",
                            (instance["id"],),
                        )
                        self._append_event(
                            conn,
                            instance["id"],
                            "instance_resumed",
                            {
                                "event": "bot_result",
                                "from_status": "suspended",
                                "force_side_effect": False,
                                "node_id": node_id,
                            },
                        )
                # 续跑：重入队 workflow_run（best-effort；派发失败由任务重试兜底）。
                self._dispatch_workflow_run(instance)
                return _instance_summary(self.get_instance(instance_id) or instance)
            finally:
                conn.close()

    def _execute_bot_step_payload(
        self,
        conn: Any,
        instance: dict[str, Any],
        node_id: str,
        dispatch_payload: dict[str, Any],
    ) -> None:
        """以 bot 自身身份执行一步（权限不继承，P1）并写 bot_step_result 事件。"""
        kernel = self.kernel
        bots = self.bots
        if kernel is None or bots is None:
            raise WorkflowError("bot_step 需要 AgentKernel 与 BotStore（引擎未配置 bot 服务）")
        bot_id = str(dispatch_payload.get("bot_id") or "")
        getter = getattr(bots, "get", None)
        bot = getter(bot_id) if callable(getter) and bot_id else None
        if bot is None or not bool(bot.get("enabled", True)):
            raise WorkflowError(f"目标 bot {bot_id or '?'} 不存在或未启用")
        if str(bot.get("status") or "active") != "active":
            raise WorkflowError(f"目标 bot {bot.get('name') or bot_id} 不是 active 状态")
        bot_scope = dispatch_payload.get("bot_scope") or {}
        scope = str(bot_scope.get("scope") or bot.get("scope") or "personal")
        scope_id = str(bot_scope.get("scope_id") or bot.get("scope_id") or "")
        question = str(dispatch_payload.get("question") or "")
        if not question:
            raise WorkflowError(f"节点 {node_id} 的派发事件缺 question（拒绝盲执行）")
        bot_user = {
            "id": f"bot:{bot_id}",
            "username": f"bot-{bot.get('name') or bot_id}",
            "role": "member",
            "department": scope_id if scope == "department" else "",
        }
        result = kernel.run(
            question=question,
            mode="rag",
            user=bot_user,
            conversation={"id": f"workflow:{instance['id']}", "kb_id": ""},
            history=[],
            kb=self._resolve_bot_kb(bot),
            persona=str(bot.get("persona") or ""),
            bot_id=bot_id,
        )
        answer = str(getattr(result, "answer", "") or "")
        citations = getattr(result, "citations", None)
        total_tokens = estimate_tokens(question) + estimate_tokens(answer)
        with conn:
            self._append_event(
                conn,
                instance["id"],
                "bot_step_result",
                {
                    "node_id": node_id,
                    "input_hash": str(dispatch_payload.get("input_hash") or ""),
                    "bot_id": bot_id,
                    "bot_scope": {"scope": scope, "scope_id": scope_id},
                    "capability": str(dispatch_payload.get("capability") or ""),
                    "answer": answer,
                    "citations": _jsonable(citations) if citations else [],
                    "usage": {"llm_calls": 1, "total_tokens": total_tokens},
                },
                actor=f"bot:{bot_id}",
            )

    def record_resume(
        self, instance_id: str, event_payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """只落库恢复事件（不执行）：接线拆分的另一半。

        API 校验并写事件后把 ``workflow_run`` 入队，worker 再 ``run`` ——
        事件先于状态翻转落库（P5/P9），入队失败时事件已在真相层，重试安全。

        同实例变更在实例锁内串行（P9）：锁内重读状态——并发恢复时第二个
        调用看到首个调用的落地结果（终态直接返回），且避免多线程同时写
        同一实例行造成 SQLite 写饥饿。
        """
        self._ensure_enabled()
        instance = self.get_instance(instance_id)
        if instance is None:
            raise WorkflowError("工作流实例不存在")
        payload = dict(event_payload or {"type": "retry"})
        event_type = str(payload.get("type") or "retry").strip().lower()
        actor = payload.get("actor") or {}
        if not isinstance(actor, dict):
            actor = {}
        if event_type == "cancel":
            return self.cancel_instance(
                instance_id, actor or {"id": "system"}, str(payload.get("reason") or "")
            )
        with self._instance_lock(instance_id):
            instance = self.get_instance(instance_id)
            if instance is None:
                raise WorkflowError("工作流实例不存在")
            if instance["status"] in {"completed", "cancelled"}:
                return _instance_summary(instance)
            conn = self._conn()
            try:
                with conn:
                    if event_type == "approval":
                        self._resume_approval(conn, instance, payload, actor)
                    elif event_type == "slot_fill":
                        self._resume_slot_fill(conn, instance, payload)
                    elif event_type == "budget_topup":
                        self._resume_budget_topup(conn, instance, payload)
                    elif event_type == "retry":
                        pass
                    else:
                        raise WorkflowError(
                            f"未知恢复事件类型 {event_type!r}：可用 approval / slot_fill /"
                            " budget_topup / retry / cancel"
                        )
                # 状态翻转放在事件落库之后：事件先于状态，重放永远能对上（P5/P9）。
                with conn:
                    if instance["status"] in {"suspended", "failed"}:
                        conn.execute(
                            "UPDATE workflow_instances SET status='running', suspend_reason=''"
                            " WHERE id=?",
                            (instance_id,),
                        )
                    self._append_event(
                        conn,
                        instance_id,
                        "instance_resumed",
                        {
                            "event": event_type,
                            "from_status": instance["status"],
                            "force_side_effect": bool(payload.get("force_side_effect")),
                        },
                        actor=str(actor.get("id") or ""),
                    )
            finally:
                conn.close()
            return _instance_summary(self.get_instance(instance_id) or instance)

    def resume(self, instance_id: str, event_payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """注入外部事件（审批/补槽位/预算追加/重试/取消）后重入执行循环（内联模式）。"""
        self._ensure_enabled()
        summary = self.record_resume(instance_id, event_payload)
        instance = self.get_instance(instance_id)
        if instance is None:  # pragma: no cover
            raise WorkflowError("实例在恢复后消失")
        if instance["status"] in {"completed", "failed", "cancelled"}:
            return summary
        return self._serialized_run(instance_id)

    def _resume_approval(
        self, conn: Any, instance: dict[str, Any], payload: dict[str, Any], actor: dict[str, Any]
    ) -> None:
        node_id = str(payload.get("node_id") or "")
        decision = str(payload.get("decision") or "").strip().lower()
        if not node_id:
            raise WorkflowError("approval 事件缺少 node_id")
        if decision not in {"approved", "rejected"}:
            raise WorkflowError("approval 事件的 decision 必须是 approved / rejected")
        events = self._load_events(conn, instance["id"])
        requested = None
        for event in reversed(events):
            if str(event.get("event_type")) != "approval_requested":
                continue
            if str((event.get("payload") or {}).get("node_id")) == node_id:
                requested = event
                break
        if requested is None:
            raise WorkflowError(f"节点 {node_id} 没有待审批请求（无法审批）")
        requirement = requested.get("payload") or {}
        if not self._can_approve_event(requirement, actor):
            raise WorkflowError(
                f"没有权限审批节点 {node_id}（要求 {requirement.get('approvers')}；"
                f"actor role={actor.get('role') or 'member'}）"
            )
        self._append_event(
            conn,
            instance["id"],
            "approval_decided",
            {
                "node_id": node_id,
                "decision": decision,
                "reason": str(payload.get("reason") or "")[:500],
                "actor_id": str(actor.get("id") or ""),
                "actor_role": str(actor.get("role") or ""),
            },
            actor=str(actor.get("id") or ""),
        )

    @staticmethod
    def _can_approve_event(requirement: dict[str, Any], actor: dict[str, Any]) -> bool:
        """审批人权限与 bots._can_approve 同一套 scope 分级规则。"""
        role = str(actor.get("role") or "member")
        if role == "admin":
            return True
        approvers = str(requirement.get("approvers") or "")
        if approvers == "manager(scope)":
            return role == "manager" and str(actor.get("department") or "") == str(
                requirement.get("department") or ""
            )
        if approvers == "admin":
            return False
        return False

    def _resume_slot_fill(self, conn: Any, instance: dict[str, Any], payload: dict[str, Any]) -> None:
        node_id = str(payload.get("node_id") or "")
        values = payload.get("values") or {}
        if not node_id:
            raise WorkflowError("slot_fill 事件缺少 node_id")
        if not isinstance(values, dict) or not values:
            raise WorkflowError("slot_fill 事件的 values 必须是非空对象")
        self._append_event(
            conn,
            instance["id"],
            "slot_filled",
            {"node_id": node_id, "values": _jsonable(values)},
        )

    def _resume_budget_topup(
        self, conn: Any, instance: dict[str, Any], payload: dict[str, Any]
    ) -> None:
        add_calls = int(payload.get("add_llm_calls") or 0)
        add_tokens = int(payload.get("add_total_tokens") or 0)
        if add_calls < 0 or add_tokens < 0:
            raise WorkflowError("budget_topup 的增量不能是负数")
        if not add_calls and not add_tokens:
            raise WorkflowError("budget_topup 至少要给 add_llm_calls / add_total_tokens 之一")
        budget = dict(instance.get("budget") or {})
        budget["max_llm_calls"] = int(budget.get("max_llm_calls") or 0) + add_calls
        budget["max_total_tokens"] = int(budget.get("max_total_tokens") or 0) + add_tokens
        conn.execute(
            "UPDATE workflow_instances SET budget_json=? WHERE id=?",
            (dump_json(budget), instance["id"]),
        )
        self._append_event(
            conn,
            instance["id"],
            "budget_topup",
            {"add_llm_calls": add_calls, "add_total_tokens": add_tokens},
        )

    # -------------------------------------------------- suspend timeouts

    def _maybe_escalate_suspend_timeout(self, instance: dict[str, Any]) -> bool:
        """挂起超时升级（死锁兜底）：写事件 + 可选取消 + 升级钩子（接口留好）。"""
        if instance.get("status") != "suspended":
            return False
        timeout_hours = self.cfg.get("suspend_timeout_hours", 48)
        try:
            timeout_hours = float(timeout_hours)
        except (TypeError, ValueError):
            timeout_hours = 48.0
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT ts FROM workflow_events WHERE instance_id=? AND"
                " event_type='instance_suspended' ORDER BY seq DESC LIMIT 1",
                (instance["id"],),
            ).fetchone()
            if row is None:
                return False
            try:
                suspended_at = datetime.fromisoformat(str(row["ts"]))
            except ValueError:
                return False
            age_hours = (utcnow() - suspended_at) / timedelta(hours=1)
            if age_hours < timeout_hours:
                return False
            action = str(self.cfg.get("suspend_timeout_action") or "notify").strip().lower()
            with conn:
                event = self._append_event(
                    conn,
                    instance["id"],
                    "suspend_timeout_escalated",
                    {
                        "suspend_reason": str(instance.get("suspend_reason") or ""),
                        "age_hours": round(age_hours, 3),
                        "timeout_hours": timeout_hours,
                    },
                )
                if action == "cancel":
                    conn.execute(
                        "UPDATE workflow_instances SET status='cancelled', completed_at=?,"
                        " suspend_reason='suspend_timeout_escalated' WHERE id=?",
                        (iso(), instance["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE workflow_instances SET suspend_reason='suspend_timeout_escalated'"
                        " WHERE id=?",
                        (instance["id"],),
                    )
            if self.escalation_handler is not None:
                try:
                    self.escalation_handler(instance, event)
                except Exception as exc:  # noqa: BLE001 - 钩子失败不阻断升级记录
                    LOG.warning("workflow escalation handler failed: %s", exc)
            return True
        finally:
            conn.close()

    # ------------------------------------------------------------- core

    def _save_instance(
        self,
        conn: Any,
        instance_id: str,
        *,
        node_states: dict[str, str] | None = None,
        current_node_id: str | None = None,
        status: str | None = None,
        suspend_reason: str | None = None,
        usage: dict[str, Any] | None = None,
    ) -> None:
        sets: list[str] = []
        args: list[Any] = []
        if node_states is not None:
            sets.append("node_states_json=?")
            args.append(dump_json(node_states))
        if current_node_id is not None:
            sets.append("current_node_id=?")
            args.append(current_node_id)
        if status is not None:
            sets.append("status=?")
            args.append(status)
        if suspend_reason is not None:
            sets.append("suspend_reason=?")
            args.append(suspend_reason)
        if usage is not None:
            sets.append("usage_json=?")
            args.append(dump_json(usage))
        if status in {"completed", "failed"}:
            sets.append("completed_at=?")
            args.append(iso())
        if not sets:
            return
        args.append(instance_id)
        conn.execute(f"UPDATE workflow_instances SET {', '.join(sets)} WHERE id=?", args)

    def _ready_nodes(
        self, spec: WorkflowSpec, node_states: dict[str, str]
    ) -> list[NodeSpec]:
        """拓扑推进：无前置（起点）或前置全部 done/skipped 且至少一个 done。

        被 condition 剪枝（skipped）的前置不阻塞汇聚点——沿运行过的分支前进；
        只有 skipped 前置的节点自身也被剪枝（数据不可能到达）。
        """
        preds = spec.predecessors
        ready: list[NodeSpec] = []
        for node in spec.nodes:
            state = node_states.get(node.id, "pending")
            if state != "pending":
                continue
            node_preds = preds[node.id]
            if not node_preds:
                ready.append(node)
                continue
            states = [node_states.get(pred, "pending") for pred in node_preds]
            if all(state in {"done", "skipped"} for state in states) and "done" in states:
                ready.append(node)
        return ready

    def _cascade_skip(self, spec: WorkflowSpec, node_states: dict[str, str]) -> bool:
        """前置全为 skipped 的 pending 节点一并剪枝；返回是否有变化。"""
        preds = spec.predecessors
        changed = False
        for node in spec.nodes:
            if node_states.get(node.id) != "pending":
                continue
            node_preds = preds[node.id]
            if node_preds and all(node_states.get(pred) == "skipped" for pred in node_preds):
                node_states[node.id] = "skipped"
                changed = True
        return changed

    def _try_replay(
        self,
        entries: list[JournalEntry],
        cursor: dict[str, Any],
        node: NodeSpec,
        input_hash: str,
    ) -> tuple[bool, Any]:
        """journal 前缀重放：位置+哈希双键；失败条目只跳过不复用（规则 1/2）。

        失败条目匹配当前步时被透明消费——若其后紧随同哈希的成功重试条目，
        则复用该重试结果（它是一次真实执行的成功记录，不是把失败重放为成功）；
        若无重试记录，则真实重执行（恢复就是为了重跑失败步）。

        写前 started 条目（不可逆节点副作用哨兵）不在此处理：它属于实例级
        意图标记而非前缀游标（node_states 保留时游标不会走到它），由
        ``_unresolved_started`` 在每步真实执行前直接查库裁决。
        """
        if not cursor["alive"]:
            return (False, None)
        # 透明跳过与当前步匹配的失败条目（它们永不被重放为成功）；
        # 写前 started 哨兵同样透明——副作用结果看紧随其后的 done/failed 条目。
        while cursor["i"] < len(entries):
            entry = entries[cursor["i"]]
            if (
                entry.node_id == node.id
                and entry.input_hash == input_hash
                and entry.status in {"failed", "started"}
            ):
                cursor["i"] += 1
                continue
            break
        if cursor["i"] >= len(entries):
            return (False, None)
        entry = entries[cursor["i"]]
        if entry.node_id != node.id or entry.input_hash != input_hash:
            # 第一个不匹配即停：其后全部真实执行（乱序复用禁止）。
            cursor["alive"] = False
            return (False, None)
        cursor["i"] += 1
        if entry.status == "done":
            return (True, entry.output)
        # status == "failed" 且不匹配当前步哈希的路径已在上面处理；
        # 到这里说明哈希匹配但仍是失败（无成功重试）：真实重执行。
        return (False, None)

    def _run_loop(self, instance: dict[str, Any]) -> dict[str, Any]:
        instance_id = str(instance["id"])
        spec = parse_dsl(instance.get("dsl") or {}, max_nodes=self.cfg.get("max_nodes", 200))
        # 节点级委托（Item 28）：被委托段静态可算（有效图下游闭包），跨恢复/
        # 重放按同一 DSL 重算结果不变（P9 确定性）；执行身份 = persona/记忆/
        # KB/分账归被委托 bot（与 bot_step 同源），权限面不随委托扩大。
        segment = _delegated_segment(spec)
        handoff_spec = next((node for node in spec.nodes if node.type == "handoff"), None)
        stored_states = instance.get("node_states") or {}
        node_states: dict[str, str] = {
            node.id: str(stored_states.get(node.id, "pending")) for node in spec.nodes
        }
        # 规则 3：进程死亡时残留的 running/failed 状态回到 pending（真实重执行）。
        for node_id, state in list(node_states.items()):
            if state in {"running", "failed"}:
                node_states[node_id] = "pending"
        budget = InstanceBudget(instance.get("budget") or {}, instance.get("usage") or {})
        conn = self._conn()
        journal = WorkflowJournal(conn)
        try:
            with conn:
                entries = journal.load_prefix(instance_id)
            next_position = (entries[-1].position + 1) if entries else 1
            # Seed upstream outputs from the journal: done nodes are not
            # re-planned (their entries sit behind the cursor), but downstream
            # steps still need their recorded outputs as inputs. Latest done
            # entry per node wins (a failed retry leaves only its final success).
            outputs: dict[str, Any] = {}
            for entry in entries:
                if entry.status == "done":
                    outputs[entry.node_id] = entry.output
            cursor: dict[str, Any] = {"i": 0, "alive": True, "force": False}
            events = self._load_events(conn, instance_id)
            # force_side_effect 随 instance_resumed 事件持久化（P5/P9）：跨进程
            # 生效（worker 路径 run() 也读得到），且只作用于最近一次恢复。
            resumed = [
                event
                for event in events
                if str(event.get("event_type")) == "instance_resumed"
            ]
            if resumed:
                cursor["force"] = bool(
                    (resumed[-1].get("payload") or {}).get("force_side_effect")
                )
            slots = self._latest_slots(events)
            visited: set[str] = set()
            step_guard = 0
            max_steps = max(8, int(self.cfg.get("max_nodes", 200)) * 4)

            while True:
                while self._cascade_skip(spec, node_states):
                    pass  # 剪枝级联到不动点
                ready = self._ready_nodes(spec, node_states)
                if not ready:
                    pending = [nid for nid, st in node_states.items() if st == "pending"]
                    if pending:
                        return self._fail_instance(
                            conn, instance, node_states, pending[0],
                            f"调度死锁：待执行节点 {pending} 无可用前置", budget,
                        )
                    # 全部 done/skipped → 完成。
                    with conn:
                        self._save_instance(
                            conn, instance_id, node_states=node_states,
                            status="completed", suspend_reason="", usage=budget.usage_dict(),
                        )
                        self._append_event(
                            conn, instance_id, "instance_completed",
                            {"done_nodes": sum(1 for s in node_states.values() if s == "done")},
                        )
                    self._post_progress(instance, "工作流已完成")
                    instance["status"] = "completed"
                    instance["node_states"] = node_states
                    instance["usage"] = budget.usage_dict()
                    return _instance_summary(instance)

                for node in ready:
                    step_guard += 1
                    if step_guard > max_steps or node.id in visited:
                        # 运行期环防御（编译期已拒绝环；这里是 P1 核心面的兜底）。
                        error = (
                            f"执行步数超过 {max_steps}（疑似环/调度异常，运行期防御）"
                            if step_guard > max_steps
                            else f"节点 {node.id} 在同一次运行中重复执行（环防御）"
                        )
                        LOG.error("workflow %s aborted: %s", instance_id, error)
                        return self._fail_instance(
                            conn, instance, node_states, node.id, error, budget
                        )
                    visited.add(node.id)
                    # 全量上游产物（spec §2：决定该步的全量输入）：当前已 done 节点的
                    # 全部输出（不止直连前驱——表达/模板可引用任意上游，哈希也覆盖）。
                    # outputs 由 journal 种子 + 本轮执行填充，保证 done-but-not-
                    # replanned 的节点仍能给下游供数（P5：journal 是真相层）。
                    inputs = {
                        nid: outputs[nid]
                        for nid, state in node_states.items()
                        if state == "done" and nid in outputs
                    }
                    input_hash = compute_input_hash(
                        node=node,
                        inputs=inputs,
                        slots=slots,
                        definition_id=str(instance.get("definition_id") or ""),
                        dsl_version=int(instance.get("definition_version") or spec.version),
                    )
                    reused, output = self._try_replay(entries, cursor, node, input_hash)
                    if reused:
                        outputs[node.id] = output
                        node_states[node.id] = "done"
                        with conn:
                            self._save_instance(
                                conn, instance_id, node_states=node_states,
                                current_node_id=node.id, usage=budget.usage_dict(),
                            )
                        continue

                    irreversible = bool(node.params.get("irreversible"))
                    unresolved = (
                        self._unresolved_started(conn, instance_id, node.id)
                        if irreversible
                        else False
                    )
                    if unresolved and not cursor.get("force"):
                        # 崩溃窗口哨兵（P9）：副作用已执行但结果未知——拒绝自动
                        # 重放。哨兵按节点键（不含 input_hash，Item 20）：slots
                        # 运行中变化导致的换哈希重放同样被拒（P2 显式失败并留
                        # node_failed 审计事件，带本次尝试的输入哈希）。不追加
                        # journal failed 条目（保持 started 为该节点末条），下一
                        # 次重试仍被拦截，直到显式 force 接管。
                        return self._fail_instance(
                            conn, instance, node_states, node.id,
                            f"不可逆节点 {node.id} 的副作用结果未知（上次运行在副作用后"
                            "中断，崩溃恢复窗口）：拒绝自动重放（含 slots 变化导致的"
                            "换哈希重放）以防重复副作用；人工核对后用"
                            " resume(type='retry', force_side_effect=true) 显式重试",
                            budget,
                            input_hash=input_hash,
                        )
                    with conn:
                        node_states[node.id] = "running"
                        self._save_instance(
                            conn, instance_id, node_states=node_states,
                            current_node_id=node.id,
                        )
                        if irreversible:
                            if unresolved:
                                # force 显式接管：强制动作先进审计真相层（P5）。
                                self._append_event(
                                    conn, instance_id, "side_effect_forced_retry",
                                    {"node_id": node.id, "input_hash": input_hash[:8]},
                                )
                            # 写前哨兵（P9，borrow DBOS/Temporal 的 intent 思想）：
                            # 副作用执行前先落 journal started——崩溃后恢复时若
                            # 结果未知，默认拒绝自动重放（防重复副作用），须
                            # force_side_effect 显式接管。
                            journal.append(
                                instance_id,
                                position=next_position,
                                node_id=node.id,
                                input_hash=input_hash,
                                output={"started": True},
                                status="started",
                            )
                            next_position += 1
                    # L4 节点级 retry（Item 23）：仅在节点声明 retry 字段时启用
                    #（缺省 = 单次尝试，行为零变化）；只对可逆节点开放——
                    # irreversible + retry 已在定义级被 _validate_node 拒绝，
                    # 故本循环不与写前哨兵/force 接管路径交叉。中间失败写
                    # journal failed 条目（P5 真相层，重放透明跳过，语义零改动），
                    # 重试留审计痕迹（attempt 次数/最终失败），退避为进程内 sleep。
                    retry_policy = _node_retry_policy(node)
                    max_attempts = int(retry_policy["max_attempts"]) if retry_policy else 1
                    backoff_seconds = (
                        int(retry_policy.get("backoff_seconds") or 0) if retry_policy else 0
                    )
                    # 节点级委托执行身份（每节点一次；重试各 attempt 共用）：
                    # scope 优先取实例冻结快照（与 bot_step 同一规则）；被委托
                    # bot 不存在时 bot_id 为空 → llm_step handler fail-closed。
                    executor: dict[str, Any] | None = None
                    if handoff_spec is not None and node.id in segment:
                        snap = (instance.get("scope_snapshot") or {}).get("bots", {}).get(
                            handoff_spec.id, {}
                        ) or {}
                        delegate = self._find_bot(str(handoff_spec.params.get("bot") or "")) or {}
                        executor = {
                            "bot": delegate,
                            "bot_id": str(delegate.get("id") or ""),
                            "scope": str(snap.get("scope") or delegate.get("scope") or "personal"),
                            "scope_id": str(snap.get("scope_id") or delegate.get("scope_id") or ""),
                        }
                    attempt = 0
                    while True:
                        attempt += 1
                        events = self._load_events(conn, instance_id)
                        scope_snapshot = instance.get("scope_snapshot") or {}
                        ctx = NodeContext(
                            engine=self,
                            instance=instance,
                            spec=spec,
                            node=node,
                            inputs=inputs,
                            slots=slots,
                            input_hash=input_hash,
                            events=events,
                            budget=budget,
                            tool_whitelist=frozenset(
                                str(tool) for tool in (scope_snapshot.get("tools") or [])
                            ),
                            bot_snapshots=dict(scope_snapshot.get("bots") or {}),
                            executor=executor,
                            conn=conn,
                        )
                        started_payload: dict[str, Any] = {
                            "node_id": node.id, "node_type": node.type,
                            "input_hash": input_hash[:8], "attempt": attempt,
                        }
                        if executor is not None:
                            # 节点级委托：审计事件带执行身份（P5 归属可追溯）。
                            started_payload["executor_bot_id"] = str(
                                executor.get("bot_id")
                                or (executor.get("bot") or {}).get("id")
                                or ""
                            )
                        with conn:
                            self._append_event(conn, instance_id, "node_started", started_payload)
                        try:
                            result = self._dispatch(node, ctx)
                        except WorkflowBudgetExceeded as exc:
                            # 预算是墙不是可重试失败（P8）：重试不得烧穿预算面。
                            with conn:
                                node_states[node.id] = "pending"
                                self._save_instance(
                                    conn, instance_id, node_states=node_states,
                                    status="suspended",
                                    suspend_reason="budget_exhausted",
                                    current_node_id=node.id, usage=budget.usage_dict(),
                                )
                                self._append_event(
                                    conn, instance_id, "budget_exhausted",
                                    {
                                        "node_id": node.id,
                                        "message": str(exc),
                                        "usage": budget.usage_dict(),
                                    },
                                )
                            self._post_progress(instance, f"工作流挂起：实例预算耗尽（{exc}）")
                            instance["status"] = "suspended"
                            instance["suspend_reason"] = "budget_exhausted"
                            instance["node_states"] = node_states
                            instance["current_node_id"] = node.id
                            return _instance_summary(instance)
                        except WorkflowError as exc:
                            result = NodeResult(status="failed", error=str(exc))
                        except Exception as exc:  # noqa: BLE001 — P5：失败也要进 journal 真相层
                            LOG.warning("workflow node %s crashed: %s", node.id, exc)
                            result = NodeResult(status="failed", error=f"{type(exc).__name__}: {exc}")

                        if result.status == "done":
                            with conn:
                                journal.append(
                                    instance_id,
                                    position=next_position,
                                    node_id=node.id,
                                    input_hash=input_hash,
                                    output=result.output,
                                    status="done",
                                )
                                next_position += 1
                                outputs[node.id] = result.output
                                node_states[node.id] = "done"
                                if node.type == "condition":
                                    # 声明式路由：未选中的分支目标全部剪枝
                                    #（含无匹配时 fallthrough 的全量剪枝）。
                                    for branch in node.params.get("branches") or []:
                                        target = str(branch.get("to") or "")
                                        if target and target != result.route:
                                            if node_states.get(target) == "pending":
                                                node_states[target] = "skipped"
                                self._save_instance(
                                    conn, instance_id, node_states=node_states,
                                    current_node_id=node.id, usage=budget.usage_dict(),
                                )
                                self._append_event(
                                    conn, instance_id, "node_output",
                                    {
                                        "node_id": node.id,
                                        "input_hash": input_hash[:8],
                                        "route": result.route,
                                    },
                                )
                            self._post_progress(
                                instance,
                                f"第 {sum(1 for s in node_states.values() if s == 'done')}"
                                f"/{len(node_states)} 步「{node.id}」（{node.type}）完成",
                            )
                            break
                        elif result.status == "suspend":
                            _require(
                                result.suspend_reason in VALID_SUSPEND_REASONS,
                                f"节点 {node.id} 返回未知挂起原因 {result.suspend_reason!r}",
                            )
                            # 挂起不是失败：等待外部事件的重试无意义，retry 不介入。
                            with conn:
                                node_states[node.id] = "pending"
                                self._save_instance(
                                    conn, instance_id, node_states=node_states,
                                    status="suspended",
                                    suspend_reason=result.suspend_reason,
                                    current_node_id=node.id, usage=budget.usage_dict(),
                                )
                                self._append_event(
                                    conn, instance_id, "instance_suspended",
                                    {
                                        "node_id": node.id,
                                        "reason": result.suspend_reason,
                                        "detail": _jsonable(result.output or {}),
                                    },
                                )
                            self._post_progress(
                                instance,
                                f"工作流挂起（{result.suspend_reason}，节点 {node.id}），等待外部事件恢复",
                            )
                            if result.suspend_reason == "bot_wait":
                                # bot_step 已派发事件入真相层，这里补发队列任务
                                #（best-effort，P4）；丢失由 run() 重派发兑底。
                                self._dispatch_bot_step_job(
                                    instance, node.id, str((result.output or {}).get("input_hash") or "")
                                )
                            instance["status"] = "suspended"
                            instance["suspend_reason"] = result.suspend_reason
                            instance["node_states"] = node_states
                            instance["current_node_id"] = node.id
                            summary = _instance_summary(instance)
                            summary["suspend_detail"] = _jsonable(result.output or {})
                            return summary
                        else:
                            error_text = str(result.error or "unknown failure")
                            if attempt < max_attempts:
                                # 中间失败：journal failed 条目（重放透明跳过，
                                # 语义零改动）+ 重试审计事件（P5 真相层）。
                                with conn:
                                    WorkflowJournal(conn).mark_failed(
                                        instance_id,
                                        position=next_position,
                                        node_id=node.id,
                                        input_hash=input_hash,
                                        error=error_text,
                                    )
                                    next_position += 1
                                    self._append_event(
                                        conn, instance_id, "node_retry_scheduled",
                                        {
                                            "node_id": node.id,
                                            "attempt": attempt,
                                            "max_attempts": max_attempts,
                                            "input_hash": input_hash[:8],
                                            "error": error_text[:300],
                                        },
                                    )
                                self._post_progress(
                                    instance,
                                    f"节点 {node.id} 第 {attempt}/{max_attempts} 次尝试失败，"
                                    f"安排重试（退避 {backoff_seconds}s）：{error_text[:120]}",
                                )
                                if backoff_seconds > 0:
                                    time.sleep(backoff_seconds)
                                continue
                            if retry_policy:
                                # 重试耗尽：留 attempt 次数/最终失败审计痕迹（P5）。
                                with conn:
                                    self._append_event(
                                        conn, instance_id, "node_retry_exhausted",
                                        {
                                            "node_id": node.id,
                                            "attempts": attempt,
                                            "max_attempts": max_attempts,
                                            "input_hash": input_hash[:8],
                                        },
                                    )
                            return self._fail_instance(
                                conn, instance, node_states, node.id,
                                error_text, budget,
                                input_hash=input_hash, position=next_position,
                            )
        finally:
            conn.close()

    def _fail_instance(
        self,
        conn: Any,
        instance: dict[str, Any],
        node_states: dict[str, str],
        node_id: str,
        error: str,
        budget: InstanceBudget,
        *,
        input_hash: str = "",
        position: int | None = None,
    ) -> dict[str, Any]:
        """节点失败：journal 记 failed 条目（规则 2）+ 状态 failed + 事件（P5 真相层）。"""
        instance_id = str(instance["id"])
        with conn:
            if position is not None:
                WorkflowJournal(conn).mark_failed(
                    instance_id,
                    position=position,
                    node_id=node_id,
                    input_hash=input_hash,
                    error=error,
                )
            node_states[node_id] = "failed"
            self._save_instance(
                conn, instance_id, node_states=node_states,
                status="failed", suspend_reason="",
                current_node_id=node_id, usage=budget.usage_dict(),
            )
            self._append_event(
                conn, instance_id, "node_failed",
                {"node_id": node_id, "input_hash": input_hash[:8],
                 "error": str(error or "")[:1000]},
            )
        self._post_progress(instance, f"工作流失败：节点 {node_id}（{error}）")
        instance["status"] = "failed"
        instance["node_states"] = node_states
        instance["current_node_id"] = node_id
        return _instance_summary(instance)

    def _post_progress(self, instance: dict[str, Any], message: str) -> None:
        """进度回帖钩子（selfiter 回帖模式的 seam；默认无操作）。"""
        if self.progress_poster is None:
            return
        try:
            self.progress_poster(instance, message)
        except Exception as exc:  # noqa: BLE001 - 回帖失败不阻断引擎
            LOG.warning("workflow progress poster failed: %s", exc)

    def _resolve_bot_kb(self, bot: dict[str, Any]) -> Any:
        """bot_step 的 KB 解析（P1 权限不继承）：接线注入的 resolver 按 bot
        自身可见性解析；未注入（测试形态）回退 engine.kb。"""
        if self.bot_kb_resolver is not None:
            try:
                return self.bot_kb_resolver(bot)
            except Exception as exc:  # noqa: BLE001 - 解析失败软失败（P4）
                LOG.warning("workflow bot kb resolver failed: %s", exc)
                return None
        return self.kb


# --------------------------------------------------------------------------
# 接线工厂（main.py / worker.py 共用；阶段一任务：把引擎接进产品主流程）
# --------------------------------------------------------------------------


def make_conversation_progress_poster(settings: Any) -> Callable[[dict[str, Any], str], None]:
    """进度回帖到实例的目标会话（selfiter_worker._post_conversation_message 同形）。

    Best-effort：会话不存在 / 写入失败只记日志，绝不阻断执行循环（P4）。
    """

    def _poster(instance: dict[str, Any], message: str) -> None:
        conversation_id = str(instance.get("conversation_id") or "")
        user_id = str(instance.get("created_by") or "")
        if not conversation_id or not user_id:
            return
        try:
            from . import repository as repo  # 延迟导入：保持引擎 import 轻量

            conn = connect(settings.db_path)
            try:
                if repo.get_conversation(
                    conn, conversation_id=conversation_id, user_id=user_id
                ) is None:
                    return
                repo.add_message(
                    conn,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    role="assistant",
                    content=f"⚙️ 工作流 {instance.get('id', '')}：{message}",
                    meta={
                        "answer_mode": "workflow_progress",
                        "workflow_instance_id": str(instance.get("id") or ""),
                        "workflow_status": str(instance.get("status") or ""),
                    },
                )
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - 回帖失败不阻断引擎
            LOG.warning("workflow progress message failed: %s", exc)

    return _poster


def _make_escalation_notifier(
    poster: Callable[[dict[str, Any], str], None]
) -> Callable[[dict[str, Any], dict[str, Any]], None]:
    """挂起超时升级通知（死锁兜底）：给发起人回帖，绝不抛出。"""

    def _notify(instance: dict[str, Any], event: dict[str, Any]) -> None:
        try:
            reason = str((event or {}).get("suspend_reason") or "")
            age = (event or {}).get("age_hours")
            poster(
                instance,
                f"挂起已超过升级阈值（{reason or '未知原因'}，约 {age} 小时），已通知相关人介入；"
                "实例保持挂起，等待审批或补槽位事件恢复。",
            )
        except Exception as exc:  # noqa: BLE001
            LOG.warning("workflow escalation notify failed: %s", exc)

    return _notify


def _chat_from_kb_service(service: Any) -> Any:
    """从 KB 服务取 LLM chat provider（main.py summary_chat 同形）；无则 None。"""
    try:
        provider = getattr(service, "provider", None)
        return getattr(provider, "chat", None)
    except Exception:  # noqa: BLE001
        return None


def wire_workflow_engine(
    settings: Any,
    *,
    kb_cfg_service: Any = None,
    kb_registry: Any = None,
    kernel: Any = None,
    bots: Any = None,
    tools: Any = None,
    sandbox: Any = None,
    bot_step_dispatcher: Callable[[str, dict[str, Any]], None] | None = None,
) -> WorkflowEngine:
    """把引擎接进主流程的统一工厂（web 进程与 worker 进程同参同行为）。

    - ``kb_cfg_service``：提供 ``.cfg`` 的 KB 服务（workflow 配置段来源）；
    - ``kb_registry``：KnowledgeRegistry，用于 bot_step 按 **bot 自身可见性**
      解析 KB（P1 权限不继承：发起人的 KB 不传导给 bot）；
    - 进度回帖 / 挂起超时升级通知统一接到实例的目标会话（best-effort）。

    引擎门禁（workflow_engine_enabled 默认 false）在引擎内兜底：未启用时
    所有入口抛 WorkflowDisabledError，主流程行为零变化（P3 dark launch）。
    """
    poster = make_conversation_progress_poster(settings)
    return WorkflowEngine(
        settings.db_path,
        settings=settings,
        kb=kb_cfg_service,
        kernel=kernel,
        bots=bots,
        tools=tools,
        sandbox=sandbox,
        chat=_chat_from_kb_service(kb_cfg_service),
        bot_kb_resolver=_make_bot_kb_resolver(kb_registry),
        progress_poster=poster,
        escalation_handler=_make_escalation_notifier(poster),
        bot_step_dispatcher=bot_step_dispatcher,
    )


def _make_bot_kb_resolver(kb_registry: Any) -> Callable[[dict[str, Any]], Any] | None:
    if kb_registry is None:
        return None
    for_user = getattr(kb_registry, "for_user", None)
    if not callable(for_user):
        return None

    def _resolve(bot: dict[str, Any]) -> Any:
        scope = str(bot.get("scope") or "personal")
        scope_id = str(bot.get("scope_id") or "")
        bot_user = {
            "id": f"bot:{bot.get('id')}",
            "username": f"bot-{bot.get('name') or bot.get('id')}",
            "role": "member",
            "department": scope_id if scope == "department" else "",
        }
        allowed = for_user(bot_user)
        return allowed[0] if allowed else None

    return _resolve
