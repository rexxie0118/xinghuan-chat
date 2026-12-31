"""Agent orchestration.

Two engines share one result shape:

* local  — deterministic RAG + ontology demo built on the top-level ``kb``
           package. It works offline and exposes every tool step in the UI.
* external — POSTs the same context to an Agent service living in another repo.
           Failure is non-fatal: the request falls back to the local engine.

The HTTP contract is documented in knowledge/06-Agent接入规范.md and
examples/external_agent_server.py.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import inspect
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from .agent_defs import ImportedAgent, cited_indices
from .config import Settings
from kb.context_assembler import ContextAssembler
from kb.context_budget import estimate_tokens
from .conversation_summaries import SummaryGenerator
from .complexity import DEFAULT_LEVEL, ComplexityClassifier, ComplexityResult
from .external_agent import ExternalAgentClient
from .cost_guard import TokenBudgetExceeded
from .db import connect
from .history_search import search_messages
from .knowledge import KnowledgeService
from .mini_agent import MiniAgentRunner
from .observability import AuditLog
from .pi_agent import PiConcurrencyBusy, PiQuotaExceeded
from .pi_handoff import build_handoff_brief
from .route_tier import route_tier
from .skill_router import SkillMatch, SkillRouter, load_skill_candidates, skill_instruction_memories
from .run_checkpoints import (
    PHASE_PIPELINE,
    PHASE_RAG,
    PHASE_SANDBOX,
    classification_from_state,
    classification_to_state,
    phase_reached,
    skill_match_from_state,
    skill_match_to_state,
)
from .runtime.cancel import CancellationToken
from .runtime.failures import (
    CircuitBreaker,
    FailureClass,
    RetryPolicy,
    RunCancelled,
    classify_exception,
    classify_execution,
)
from .runtime.hooks import HookBus, HookContext
from .sandbox import RunRequest, SandboxRunner
from .semantic_cache import semantic_cache_lookup, semantic_cache_store
from .tools import ToolRegistry
from .user_memory import UserMemoryService, extract_candidates
from .util import new_id

LOG = logging.getLogger("webchat.agent")

StatusFn = Callable[[str, str], None]


def _step(
    title: str,
    detail: str,
    *,
    kind: str = "tool",
    status: str = "done",
    duration_ms: int = 0,
    data: dict[str, Any] | None = None,
    logic: str = "",
    code: str = "",
) -> dict[str, Any]:
    return {
        "title": title,
        "detail": detail,
        "kind": kind,
        "status": status,
        "duration_ms": duration_ms,
        "data": data or {},
        "logic": logic,
        "code": code,
    }


@dataclass
class AgentResult:
    answer: str
    citations: list[dict[str, Any]] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)
    engine: str = "local"
    mode: str = "agent"
    graph: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)

    def message_meta(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "engine": self.engine,
            "trace": self.trace,
            "warnings": self.warnings,
            "suggestions": self.suggestions,
            "graph": self.graph,
            **self.meta,
        }


REFUSAL_RE = re.compile(
    r"(证据(中|里)?(没有|未|不足)|无法(给出|回答|提供)|"
    r"没有(关于|找到|足够)|知识库(中|里)?(没有|未)|不能回答)"
)

SMALLTALK = re.compile(
    r"^(你好|您好|hi|hello|hey|嗨|在吗|你是谁|你叫什么|介绍一下你自己|你能做什么|帮助|help)[!！。？?\s]*$",
    re.IGNORECASE,
)

# Questions carrying an external URL (GitHub repo, webpage…) belong to the
# agent chain (mini/pi have xh-web / xh-gh web access); auto skill matching
# must not hijack them into the KB-only Prompt Skill path.
EXTERNAL_URL_RE = re.compile(r"https?://", re.IGNORECASE)


class AgentRunner:
    def __init__(
        self,
        settings: Settings,
        sandbox: SandboxRunner,
        tool_registry: ToolRegistry | None = None,
        memory_store: UserMemoryService | None = None,
        pi_agent_manager: Any | None = None,
        audit: AuditLog | None = None,
        complexity_classifier: ComplexityClassifier | None = None,
        skill_router: SkillRouter | None = None,
    ) -> None:
        self.settings = settings
        self.sandbox = sandbox
        self.tool_registry = tool_registry
        self.memory_store = memory_store
        self.pi_agent_manager = pi_agent_manager
        self.audit = audit
        self.complexity_classifier = complexity_classifier or ComplexityClassifier(settings)
        self.skill_router = skill_router or SkillRouter(settings)
        self.plugin_host = None
        self.hooks: HookBus | None = None
        self.hook_context: HookContext | None = None
        self.external_breaker = CircuitBreaker("external-agent", failure_threshold=3, reset_timeout=30)

    def attach_hooks(self, hooks: HookBus, context: HookContext) -> None:
        self.hooks = hooks
        self.hook_context = context

    def attach_plugin_host(self, host) -> None:
        self.plugin_host = host
        if self.tool_registry is None:
            cap = getattr(host, "get_capability", lambda *_args: None)("tool_provider", "mcp")
            if cap is not None:
                self.tool_registry = cap.handler(
                    {"tools": getattr(host, "services", {}).get("tools")}
                )

    def _capability(self, kind: str, name: str):
        host = self.plugin_host
        if host is None:
            return None
        getter = getattr(host, "get_capability", None)
        return getter(kind, name) if getter else None

    def _context_assembler(self, kb: KnowledgeService | None = None) -> ContextAssembler:
        """Create a request-scoped assembler from already-owned dependencies."""
        def summary_loader(conversation_id: str) -> dict[str, Any] | None:
            if not conversation_id:
                return None
            db = connect(self.settings.db_path)
            try:
                return SummaryGenerator(db).get(conversation_id)
            finally:
                db.close()

        return ContextAssembler(
            self.settings,
            kb=kb,
            memory_store=self.memory_store,
            db_connector=connect,
            history_search=search_messages,
            summary_loader=summary_loader,
            candidate_extractor=extract_candidates,
            chat_provider=(
                (lambda: getattr(getattr(kb, "provider", None), "chat", None))
                if kb is not None
                else None
            ),
        )

    def _audit_context(
        self,
        context: Any,
        *,
        user: dict[str, Any] | None,
        conversation: dict[str, Any] | None,
    ) -> None:
        """Persist only the pack report; prompt/output content stays out."""
        if self.audit is None:
            return
        self.audit.record(
            event_type="context_assemble",
            component="context_assembler",
            action=str(getattr(context, "settings", {}).get("mode") or "rag"),
            status="ok",
            metadata={
                "report": context.report.public(),
                "sources": context.sources_hit,
                "history_compact": (context.settings or {}).get("history_compact"),
            },
            user_id=str((user or {}).get("id") or ""),
            conversation_id=str((conversation or {}).get("id") or ""),
        )

    def _route_tier(
        self,
        *,
        question: str,
        assembled_report: Any,
        complexity: ComplexityResult | None,
        mode: str,
        user: dict[str, Any] | None,
        conversation: dict[str, Any] | None,
        skill_match: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Evaluate the routing rule after assembly and persist its signals."""
        if not getattr(self.settings, "signal_routing_enabled", True):
            return None
        decision = route_tier(question, assembled_report, complexity, mode, skill_match)
        if self.audit is not None:
            self.audit.record(
                event_type="tier_route",
                component="signal_router",
                action=decision["tier"],
                status="ok",
                metadata={
                    "question_summary": self._summarize_question(question),
                    "signals": decision["signals"],
                    "override": decision["override"],
                    "mode": mode,
                    "rule_version": "v1",
                },
                user_id=str((user or {}).get("id") or ""),
                conversation_id=str((conversation or {}).get("id") or ""),
            )
        return decision

    def _maybe_selfiter_command(
        self,
        question: str,
        *,
        user: dict[str, Any] | None,
        conversation: dict[str, Any] | None,
        mode: str,
    ) -> AgentResult | None:
        """Handle chat-triggered selfiter commands (/selfiter …) by enqueueing a job.

        The chat request runs on the host, but selfiter needs the repo + full
        test gate (~20 min), so the service only writes a queue file and the
        host-side worker (webchat.selfiter_worker) executes it.
        """
        from .selfiter_queue import enqueue, parse_selfiter_command, queue_root

        instructions = parse_selfiter_command(question)
        if instructions is None:
            return None
        if str((user or {}).get("role") or "") != "admin":
            return AgentResult(
                answer="仅管理员可以在聊天里触发自我迭代。",
                trace=[_step("自我迭代", "非管理员，拒绝入队", kind="error", status="error")],
                engine="local",
                mode=mode,
                warnings=["仅管理员可触发自我迭代"],
                meta={"answer_mode": "selfiter_denied"},
            )
        if not instructions:
            return AgentResult(
                answer=(
                    "请在命令后附上任务说明，例如：\n"
                    "/selfiter 任务：……\n范围：……\n验收：……\n纪律：……"
                ),
                trace=[_step("自我迭代", "缺少任务说明", kind="check")],
                engine="local",
                mode=mode,
                meta={"answer_mode": "selfiter_missing_instructions"},
            )
        backend = str(getattr(self.settings, "selfiter_backend", "mini") or "mini")
        try:
            job = enqueue(
                queue_root(self.settings),
                title="",
                instructions=instructions,
                created_by=str((user or {}).get("id") or ""),
                conversation_id=str((conversation or {}).get("id") or ""),
                backend=backend,
            )
        except Exception as exc:  # noqa: BLE001 - queue failure must not crash chat
            LOG.warning("selfiter enqueue failed: %s", exc)
            return AgentResult(
                answer=f"自我迭代任务入队失败：{type(exc).__name__}: {exc}",
                trace=[_step("自我迭代", "入队失败", kind="error", status="error")],
                engine="local",
                mode=mode,
                warnings=["自我迭代入队失败"],
                meta={"answer_mode": "selfiter_enqueue_failed"},
            )
        return AgentResult(
            answer=(
                f"已入队自我迭代任务 `{job['id']}`：**{job['title']}**\n\n"
                "宿主机 worker 将按顺序执行：隔离 worktree → 自主实现 → 全量测试门控 → "
                "通过后保留分支 `selfiter/{job_id}` 等待审查合并（不会自动合并 main）。\n"
                "完成后会自动在本会话回帖结果。"
            ),
            trace=[
                _step(
                    "自我迭代入队",
                    f"{job['id']} · {job['title']} · backend={backend}",
                    kind="check",
                    data={"job_id": job["id"], "backend": backend},
                )
            ],
            engine="local",
            mode=mode,
            meta={"answer_mode": "selfiter_submitted", "selfiter_job": job},
        )

    def _match_skill(
        self,
        *,
        question: str,
        user: dict[str, Any] | None,
        kb: KnowledgeService,
    ) -> tuple[SkillMatch | None, int, int]:
        """Match enabled existing skills; any failure is equivalent to no match."""
        if not getattr(self.settings, "skill_router_enabled", True):
            return None, 0, 0
        if EXTERNAL_URL_RE.search(question or ""):
            return None, 0, 0
        db_path = getattr(self.settings, "db_path", None)
        if db_path is None:
            return None, 0, 0
        started = time.perf_counter()
        try:
            db = connect(db_path)
            try:
                candidates = load_skill_candidates(
                    db,
                    user,
                    registry_db_path=db_path,
                )
            finally:
                db.close()
            match, _inner_ms, count = self.skill_router.match(
                question, candidates, getattr(getattr(kb, "provider", None), "embedder", None)
            )
            # Trace and acceptance timing includes storage load, cache lookup and
            # the single question embedding, not just the final cosine loop.
            return match, int((time.perf_counter() - started) * 1000), count
        except Exception as exc:  # noqa: BLE001 - optional router must not break chat
            LOG.debug("skill router unavailable: %s", type(exc).__name__, exc_info=exc)
            return None, 0, 0

    @staticmethod
    def _apply_rag_override(
        result: AgentResult,
        decision: dict[str, Any] | None,
        mode: str,
    ) -> AgentResult:
        """Keep rag safe and make an execution-capability shortfall visible."""
        if decision is None or decision.get("tier") != "direct":
            return result
        if not decision.get("override") or mode != "rag":
            return result
        signals = decision.get("signals") or {}
        # A classifier fallback or disabled classifier is uncertainty, not an
        # observed execution need; do not overwrite an ordinary direct answer
        # when the cheap model is unavailable.
        needs_execution = (
            (
                not signals.get("complexity")
                and signals.get("complexity_source") not in {"fallback", "disabled"}
            )
            or signals.get("web_lookup_elevated")
            or signals.get("execution_verb")
        )
        if not needs_execution:
            return result
        warning = "此问题需要执行能力，建议切换 Agent 模式"
        result.warnings = _dedupe([warning, *result.warnings])
        result.answer = f"{warning}\n\n{result.answer}".strip()
        result.trace.append(
            _step(
                "模式覆盖",
                warning,
                kind="check",
                data={"signals": signals, "override": True},
            )
        )
        result.meta["tier_route"] = dict(decision)
        return result

    def _summarize_question(self, question: str, limit: int = 100) -> str:
        """Audit needs a replayable label but not the complete user prompt."""
        value = re.sub(r"\s+", " ", (question or "").strip())
        return value[:limit] + ("…" if len(value) > limit else "")

    def _classify_complexity(
        self,
        *,
        question: str,
        intent: str,
        kb: KnowledgeService,
        history: list[dict[str, str]],
        user: dict[str, Any],
        conversation: dict[str, Any],
    ) -> ComplexityResult | None:
        if not getattr(self.settings, "complexity_router_enabled", True):
            return None
        context = {
            "conversation_id": str((conversation or {}).get("id") or ""),
            "user_id": str((user or {}).get("id") or ""),
            "kb": kb,
            "history": history,
            "intent": intent,
        }
        result = self.complexity_classifier.classify(question, context)
        if self.audit is not None:
            self.audit.record(
                event_type="complexity_classify",
                component="complexity_router",
                action=result.routed_as,
                status="ok",
                duration_ms=result.duration_ms,
                failure_class=result.reason if result.source == "fallback" else "",
                metadata={
                    "question_summary": self._summarize_question(question),
                    "classification": result.level,
                    "routed_as": result.routed_as,
                    "source": result.source,
                    "cached": result.cached,
                    "model": result.model,
                },
                user_id=str((user or {}).get("id") or ""),
                conversation_id=str((conversation or {}).get("id") or ""),
            )
        return result

    def _complexity_wait_seconds(self) -> float:
        """How long ``run`` waits for an in-flight classification before it
        falls back to the safe default. Bounded by the configured provider
        timeout so a hung provider can never stall a chat turn."""
        try:
            timeout = float(getattr(self.settings, "complexity_timeout", 0.5) or 0.5)
        except (TypeError, ValueError):
            timeout = 0.5
        return max(0.1, timeout) + 0.15

    def _start_complexity(
        self,
        *,
        question: str,
        intent: str,
        kb: KnowledgeService,
        history: list[dict[str, str]],
        user: dict[str, Any],
        conversation: dict[str, Any],
    ) -> tuple[concurrent.futures.Future, concurrent.futures.ThreadPoolExecutor] | None:
        """Kick off classification so it overlaps retrieval instead of adding
        its latency in front of it. Runs in a copied context so the audit
        record keeps the request id."""
        if not getattr(self.settings, "complexity_router_enabled", True):
            return None
        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="complexity"
        )
        ctx = contextvars.copy_context()
        future = executor.submit(
            ctx.run,
            self._classify_complexity,
            question=question,
            intent=intent,
            kb=kb,
            history=history,
            user=user,
            conversation=conversation,
        )
        return future, executor

    @staticmethod
    def _discard_complexity(
        task: tuple[concurrent.futures.Future, concurrent.futures.ThreadPoolExecutor] | None,
    ) -> None:
        """Abandon an in-flight classification without waiting for it."""
        if task is None:
            return
        _future, executor = task
        executor.shutdown(wait=False)

    def _finish_complexity(
        self,
        task: tuple[concurrent.futures.Future, concurrent.futures.ThreadPoolExecutor] | None,
    ) -> ComplexityResult | None:
        """Join the background classification without ever blocking unbounded."""
        if task is None:
            return None
        future, executor = task
        try:
            return future.result(timeout=self._complexity_wait_seconds())
        except concurrent.futures.TimeoutError:
            LOG.warning("complexity classification timed out; falling back to medium")
            return ComplexityResult(
                level=DEFAULT_LEVEL,
                source="fallback",
                reason="TimeoutError",
            )
        except Exception as exc:  # noqa: BLE001 - routing never breaks chat
            LOG.warning("complexity classification failed: %s", exc)
            return ComplexityResult(
                level=DEFAULT_LEVEL,
                source="fallback",
                reason=type(exc).__name__,
            )
        finally:
            # Do not wait on a still-running provider call; the worker is a
            # daemon-equivalent and its result is discarded.
            executor.shutdown(wait=False)

    @staticmethod
    def _label_complexity(
        result: AgentResult, classification: ComplexityResult | None
    ) -> AgentResult:
        if classification is None:
            return result
        result.meta["complexity"] = {
            "classification": classification.level,
            "routed_as": classification.routed_as,
            "source": classification.source,
            "cached": classification.cached,
            "duration_ms": classification.duration_ms,
        }
        return result

    def _emit(self, event: str, payload: dict[str, Any]) -> None:
        if self.hooks is not None and self.hook_context is not None:
            self.hooks.emit(event, payload, self.hook_context)

    @staticmethod
    def _check_cancel(token: CancellationToken | None) -> None:
        if token is not None:
            token.check()

    # ------------------------------------------------------------------ entry

    def run(
        self,
        *,
        question: str,
        mode: str,
        user: dict[str, Any],
        conversation: dict[str, Any],
        history: list[dict[str, str]],
        kb: KnowledgeService,
        imported_agent: ImportedAgent | None = None,
        persona: str = "",
        bot_id: str = "",
        bot_state: dict[str, Any] | None = None,
        on_status: StatusFn | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        live: bool = False,
        cancel_token: CancellationToken | None = None,
        checkpoint_cb: Callable[[str, dict[str, Any]], None] | None = None,
        resume: dict[str, Any] | None = None,
    ) -> AgentResult:
        mode = "rag" if mode == "rag" else "agent"
        self._check_cancel(cancel_token)
        status = on_status or (lambda _title, _detail: None)
        persona = _persona_prompt(persona, bot_state)
        # Execution-level checkpoint resume: restore everything the phases
        # below need so a crashed retry skips retrieval/routing (rag_done),
        # pipeline content generation (pipeline_done) and sandbox execution
        # (sandbox_done). A checkpoint only exists for runs that got past
        # the short-circuits, so a resumed pass skips those too.
        resume = resume or {}
        resume_phase = str(resume.get("phase") or "")
        resume_state = dict(resume.get("state") or {})
        resumable = phase_reached(resume_phase, PHASE_RAG)
        result: dict[str, Any] = {}
        classification: ComplexityResult | None = None
        skill_match: SkillMatch | None = None
        skill_match_ms = 0
        skill_candidates = 0
        retrieval_ms = 0

        if resumable:
            status("断点恢复", f"从 {resume_phase} checkpoint 续跑，跳过检索与路由")
            result = dict(resume_state.get("result") or {})
            retrieval_ms = int(resume_state.get("retrieval_ms") or 0)
            skill_match = skill_match_from_state(resume_state.get("skill_match"))
            skill_match_ms = int(resume_state.get("skill_match_ms") or 0)
            skill_candidates = int(resume_state.get("skill_candidates") or 0)
            classification = classification_from_state(
                resume_state.get("classification")
            )

        if not resumable:
            selfiter_reply = self._maybe_selfiter_command(
                question, user=user, conversation=conversation, mode=mode
            )
            if selfiter_reply is not None:
                status("自我迭代", "已提交到宿主机队列")
                return selfiter_reply

            smalltalk = self._smalltalk(kb, question, mode) if imported_agent is None else None
            if smalltalk is not None:
                status("组织回答", "这是一句寒暄，不触发检索")
                return smalltalk

            # 语义缓存（RAG P6）：命中则跳过检索与生成，直接返回缓存答案
            if mode == "rag" and imported_agent is None:
                cached = semantic_cache_lookup(
                    self.settings, question=question, kb=kb,
                    user=user, conversation=conversation, audit=self.audit,
                )
                if cached is not None:
                    status("缓存命中", str(cached.meta.get("cache", {}).get("detail") or ""))
                    return cached

        retrieval_query = self._retrieval_query(question, history)
        if not resumable:
            # Classification overlaps retrieval instead of adding latency in front
            # of it; the join below is bounded by _complexity_wait_seconds().
            complexity_task = self._start_complexity(
                question=question,
                intent=retrieval_query,
                kb=kb,
                history=history,
                user=user,
                conversation=conversation,
            )
            status("检索知识库", "向量 + 全文 + 图谱三路召回，RRF 融合")
            started = time.perf_counter()
            self._emit(
                "retrieval_start",
                {"query": retrieval_query, "question": question, "history": history},
            )
            try:
                result = kb.retrieve(retrieval_query)
            except Exception as exc:  # noqa: BLE001
                LOG.exception("retrieval failed")
                self._discard_complexity(complexity_task)
                return AgentResult(
                    answer="知识库检索暂时不可用。你仍然可以正常聊天，或稍后重试。",
                    trace=[
                        _step("检索知识库", f"检索失败：{type(exc).__name__}: {exc}", kind="error"),
                    ],
                    warnings=["知识库检索失败"],
                    engine="local",
                    mode=mode,
                )
            retrieval_ms = int((time.perf_counter() - started) * 1000)
            classification = self._finish_complexity(complexity_task)
            if classification is not None:
                status(
                    "复杂度路由",
                    (
                        f"判定 {classification.level}"
                        + (
                            "；Planner 未上线，按 medium 执行"
                            if classification.level == "complex"
                            else "；保持现有执行路径"
                        )
                    ),
                )
        self._check_cancel(cancel_token)
        assembler = self._context_assembler(kb=kb)
        assembler.start_session(user, conversation, history)
        assembler.observe_question(question, conversation=conversation)
        context = assembler.assemble(
            question,
            mode=mode,
            user=user,
            history=history,
            conversation=conversation,
            result=result,
            agent_id=bot_id or (str(getattr(imported_agent, "id", "") or "") if imported_agent is not None else ""),
        )
        result["history_evidence"] = context.source_items.get("history_l2", [])
        memories = context.source_items.get("user_memory", [])
        self._audit_context(context, user=user, conversation=conversation)
        context_meta = context.public()
        skill_match = None
        skill_match_ms = 0
        skill_candidates = 0
        if not resumable and imported_agent is None:
            routing_question = question
            last_user = next(
                (item.get("content", "") for item in reversed(history)
                 if item.get("role") == "user"),
                "",
            )
            if last_user and last_user not in question:
                routing_question = f"{last_user}\n{question}"[:1200]
            skill_match, skill_match_ms, skill_candidates = self._match_skill(
                question=routing_question,
                user=user,
                kb=kb,
            )
        skill_match_public = skill_match.public() if skill_match is not None else None
        tier_route = self._route_tier(
            question=question,
            assembled_report=context,
            complexity=classification,
            mode=mode,
            user=user,
            conversation=conversation,
            skill_match=skill_match_public,
        )
        if skill_match is not None:
            status("技能匹配", f"命中 {skill_match.name} · score={skill_match.score:.3f}")
        elif skill_match_ms:
            status("技能匹配", "无匹配技能")
        if tier_route is not None:
            status(
                "路由判定",
                f"信号路由 {tier_route['tier']}；mode 覆盖={tier_route['override']}",
            )
        if not resumable:
            self._emit(
                "retrieval_end",
                {
                    "query": retrieval_query,
                    "result": result,
                    "duration_ms": retrieval_ms,
                },
            )

        base_trace = [
            _step(
                "理解问题",
                f"{'Agent 工具循环' if mode == 'agent' else 'RAG 直答'} · 问题已归一化",
                kind="think",
                logic=(
                    "1. question.strip() 去首尾空白；"
                    "2. 短追问/指代词（他、它、那…呢、还有）用上一轮用户问题补全；"
                    "3. 结果同时用于检索和生成，历史只作上下文、不当作文档证据。"
                ),
                code=(
                    "q = (question or '').strip()\n"
                    "if is_followup(q, history):\n"
                    "    q = f\"{last_user_question} {q}\"[:500]\n"
                    "retrieval.search(q, k=top_k)"
                ),
            ),
            _step(
                "检索知识库",
                self._retrieval_detail(result),
                duration_ms=retrieval_ms,
                data={
                    "hits": len(result.get("hits", [])),
                    "entities": len(result.get("graph", {}).get("nodes", [])),
                    "timings": result.get("stats", {}).get("timings", {}),
                },
                logic=(
                    "混合召回后做 RRF 融合：\n"
                    "1. 向量召回：归一化 embedding 与 chunk 向量做点积，取 top vector_k；\n"
                    "2. FTS 召回：trigram / BM25 做字面命中，专有名词更稳；\n"
                    "3. 图谱召回：从命中实体沿关系边扩展，补跨段落事实；\n"
                    "4. RRF：每个来源按排名累加 weight/(rrf_k+rank)，不依赖分数可比；\n"
                    "5. 取 top_k 候选后 hydrate 出 chunk 原文，再做 rerank。"
                ),
                code=(
                    "vec = vector_topk(q, vector_k)\n"
                    "fts = fts_bm25(q, fts_k)\n"
                    "graph = graph_expand(entity_seeds(q))\n"
                    "fused = {}\n"
                    "for weight, ids in [(1.0, vec), (1.0, fts), (0.8, graph)]:\n"
                    "    for rank, cid in enumerate(ids, 1):\n"
                    "        fused[cid] = fused.get(cid, 0) + weight / (60 + rank)\n"
                    "hits = hydrate(top(fused, k))"
                ),
            ),
        ]
        base_trace.append(
            _step(
                "技能匹配",
                (
                    f"命中 {skill_match.name} · score={skill_match.score:.3f}"
                    if skill_match is not None
                    else "无匹配技能"
                ),
                kind="think",
                duration_ms=skill_match_ms,
                data={
                    "match": skill_match_public,
                    "candidate_count": skill_candidates,
                    "threshold": getattr(self.skill_router, "threshold", 0.45),
                },
                logic=(
                    "先做名称/触发词包含并快速短路；否则复用启动时预编码的技能描述向量，"
                    "只对当前问题编码一次。技能只增强回答方式，不改变 direct/agent tier。"
                ),
            )
        )
        if classification is not None:
            base_trace.append(
                _step(
                    "复杂度路由",
                    (
                        f"{classification.level} → {classification.routed_as}"
                        if classification.level == "complex"
                        else classification.level
                    ),
                    kind="think",
                    data={
                        "classification": classification.level,
                        "routed_as": classification.routed_as,
                        "source": classification.source,
                        "cached": classification.cached,
                    },
                    logic=(
                        "单次便宜模型 JSON 分类；失败安全回退 medium；"
                        "同会话相同意图 5 分钟内命中内存 LRU。"
                        "第一阶段 complex 暂按 medium 走现有路径，等待 Planner。"
                    ),
                )
            )
        if mode == "agent":
            graph = result.get("graph", {})
            base_trace.append(
                _step(
                    "扩展本体图谱",
                    f"沿关系边扩展 2 跳：{len(graph.get('nodes', []))} 个实体 /"
                    f" {len(graph.get('edges', []))} 条关系",
                    data={"nodes": len(graph.get("nodes", [])), "edges": len(graph.get("edges", []))},
                    logic=(
                        "以命中 chunk 的实体为 seed，沿 ontology_edges 做 2 跳 BFS；"
                        "返回节点、关系和权重。图谱事实用于补全跨段落关系，"
                        "但引用仍回填到 chunk，不直接伪造来源。"
                    ),
                    code=(
                        "seeds = entities_in(hits)\n"
                        "subgraph = ontology.expand(seeds, hops=2)\n"
                        "nodes, edges = subgraph.nodes, subgraph.edges"
                    ),
                )
            )
            base_trace.append(
                _step(
                    "组合证据",
                    "把引用片段、图谱关系与对话上下文放进同一次作答",
                    kind="think",
                    logic=(
                        "1. 命中 chunk 按 [1]..[n] 编号，截断为证据块；\n"
                        "2. 图谱事实单独成块，提示模型只作辅助推理；\n"
                        "3. 最近 8 条对话单独成块，用于指代和延续；\n"
                        "4. 拼成 problem + history + evidence + graph 的 prompt。"
                    ),
                    code=(
                        "blocks, citations = evidence_blocks(hits)\n"
                        "prompt = (\n"
                        "    '问题：' + q + '\\n' +\n"
                        "    '历史：' + history_block + '\\n' +\n"
                        "    '证据：' + blocks + '\\n' +\n"
                        "    '图谱：' + facts\n"
                        ")\n"
                        "answer = provider.chat.complete(SYSTEM_PROMPT, prompt)"
                    ),
                )
            )

        if memories:
            base_trace.append(
                _step(
                    "召回长期记忆",
                    f"{len(memories)} 条用户记忆；仅作偏好/背景，不作为文档证据",
                    kind="check",
                    data={"count": len(memories), "kinds": [m.get("kind") for m in memories]},
                    logic=(
                        "用户级记忆按 user_id 隔离；按词法 0.55 + importance 0.20 + "
                        "confidence 0.15 + recency 0.10 排序，做近重复过滤和 1200 字预算；"
                        "只进入软上下文，不参与 [n] 文档引用。"
                    ),
                )
            )

        # Agent mode keeps the existing imported-skill executor; RAG stays on
        # the direct streaming path and only decorates its prompt.
        prompt_memories = memories + skill_instruction_memories(skill_match)
        if checkpoint_cb is not None and not resumable:
            # Retrieval + routing are done: persist them so a crashed retry
            # skips straight back to here instead of re-running kb.retrieve.
            checkpoint_cb(
                PHASE_RAG,
                {
                    "result": result,
                    "retrieval_ms": retrieval_ms,
                    "skill_match": skill_match_to_state(skill_match),
                    "skill_match_ms": skill_match_ms,
                    "skill_candidates": skill_candidates,
                    "classification": classification_to_state(classification),
                },
            )
        if imported_agent is not None or (skill_match is not None and mode == "agent"):
            execution_agent = imported_agent
            if execution_agent is None:
                execution_agent = ImportedAgent(
                    id=skill_match.id,
                    user_id=f"auto:{skill_match.source}",
                    name=skill_match.name,
                    description="",
                    markdown=skill_match.markdown,
                    entrypoint="",
                    runtime="python",
                    timeout=10.0,
                    files=[],
                    created_at="",
                    kind="skill",
                )
            status("运行 Skill", f"执行 {execution_agent.entrypoint or '知识库回答'}")
            imported_result = self._run_imported(
                agent=execution_agent,
                question=question,
                result=result,
                base_trace=base_trace,
                kb=kb,
                history=history,
                memories=prompt_memories,
                cancel_token=cancel_token,
                checkpoint_cb=checkpoint_cb,
                resume=resume,
            )
            if skill_match is not None:
                imported_result.meta["skill_match"] = skill_match_public
                imported_result.meta["auto_skill"] = imported_agent is None
            return self._label_complexity(imported_result, classification)

        if self.settings.agent_enabled:
            self._check_cancel(cancel_token)
            status("调用外部 Agent", "正在请求另一个仓库里的 Agent 服务")
            external = self._run_external(
                question=question,
                mode=mode,
                user=user,
                conversation=conversation,
                history=history,
                retrieval=result,
                base_trace=base_trace,
                kb=kb,
                cancel_token=cancel_token,
            )
            if external is not None:
                return self._label_complexity(external, classification)

        # live（联网连接器）只表示"允许 agent 链"，不再无条件进入：
        # 信号路由判 direct（有证据+简单问题）时仍走 RAG 快路径，
        # 只有 agent 类问题（联网/执行/复杂）才进 mini→pi 链。
        _tier_decision = (tier_route or {}).get("tier")
        if (mode == "agent" or (live and _tier_decision != "direct")) and imported_agent is None:
            self._check_cancel(cancel_token)
            if getattr(self.settings, "pi_agent_route_mode", "escalation") == "direct":
                pi_result = self._run_pi_agent(
                    question=question,
                    result=result,
                    history=history,
                    memories=memories,
                    user=user,
                    conversation=conversation,
                    status=status,
                    on_event=on_event,
                    cancel_token=cancel_token,
                    context_assembler=assembler,
                )
                if pi_result is not None:
                    return self._label_complexity(pi_result, classification)
            if self.settings.mini_agent_enabled:
                mini_result = self._run_mini_loop(
                    question=question,
                    result=result,
                    kb=kb,
                    status=status,
                    cancel_token=cancel_token,
                    history=history,
                    user=user,
                    conversation=conversation,
                    memories=memories,
                    on_event=on_event,
                    context_assembler=assembler,
                )
                if mini_result is not None:
                    return self._label_complexity(mini_result, classification)
            if getattr(self.settings, "pi_agent_route_mode", "escalation") == "escalation":
                pi_result = self._run_pi_agent(
                    question=question,
                    result=result,
                    history=history,
                    memories=memories,
                    user=user,
                    conversation=conversation,
                    status=status,
                    on_event=on_event,
                    cancel_token=cancel_token,
                    context_assembler=assembler,
                )
                if pi_result is not None:
                    return self._label_complexity(pi_result, classification)

        self._check_cancel(cancel_token)
        status("生成回答", "基于证据生成引用式回答")
        started = time.perf_counter()

        def stream_answer_delta(delta: str) -> None:
            if delta:
                if on_event is not None:
                    on_event("answer_delta", {"text": delta})
                else:
                    self._emit("answer_delta", {"text": delta})

        def stream_answer_status(title: str, detail: str) -> None:
            status(title, detail)

        def stream_answer_final(text: str) -> None:
            if on_event is not None:
                on_event("answer_final", {"text": text})
            else:
                self._emit("answer_final", {"text": text})

        try:
            rag_engine = self._capability("rag", "answer")
            if rag_engine is not None:
                answer = rag_engine.handler(
                    {
                        "question": question,
                        "result": result,
                        "kb": kb,
                        "history": history,
                        "memories": prompt_memories,
                        "session_evidence": result.get("history_evidence", []),
                        "on_delta": stream_answer_delta,
                        "on_status": stream_answer_status,
                        "on_final": stream_answer_final,
                    }
                )
            else:
                try:
                    accepts_stream = "on_delta" in inspect.signature(kb.answer).parameters
                except (TypeError, ValueError):
                    accepts_stream = False
                answer_kwargs: dict[str, Any] = {"memories": prompt_memories}
                if persona:
                    answer_kwargs["persona"] = persona
                if accepts_stream:
                    answer_kwargs.update(
                        on_delta=stream_answer_delta,
                        on_status=stream_answer_status,
                        on_final=stream_answer_final,
                    )
                answer = kb.answer(question, result, **answer_kwargs)
            answer_dict = answer.to_dict()
            answer_dict["answer"] = _clean_extractive(answer_dict.get("answer", ""))
        except Exception as exc:  # noqa: BLE001
            LOG.exception("answer failed")
            answer_dict = {
                "answer": "检索已完成，但回答生成失败。可以展开检索轨迹查看命中片段。",
                "citations": [],
                "mode": "error",
                "confidence": 0,
                "warnings": [f"{type(exc).__name__}: {exc}"],
            }
        answer_ms = int((time.perf_counter() - started) * 1000)
        self._check_cancel(cancel_token)
        hit_labels = {
            str(hit.get("chunk_id")): (hit.get("kb_id") or "", hit.get("kb_name") or "")
            for hit in result.get("hits", [])
        }
        for citation in answer_dict.get("citations", []):
            kb_id, kb_name = hit_labels.get(str(citation.get("chunk_id")), ("", ""))
            if kb_id and not citation.get("kb_id"):
                citation["kb_id"] = kb_id
                citation["kb_name"] = kb_name
        self._emit(
            "answer_end",
            {"answer": answer_dict, "duration_ms": answer_ms},
        )

        # Chat mode should still be able to answer general questions. The
        # knowledge-base prompt is intentionally strict, so if it refuses or
        # finds no evidence, fall back to the model's general knowledge and
        # label the answer clearly instead of pretending it is grounded.
        if (
            mode == "rag"
            and not kb.provider.is_mock
            and (
                answer_dict.get("mode") == "no-answer"
                or (
                    REFUSAL_RE.search(answer_dict.get("answer") or "")
                    and not answer_dict.get("citations")
                )
            )
        ):
            status("切换通用回答", "知识库证据不足，使用模型通用知识")
            general_started = time.perf_counter()
            general = self._general_answer(question, history, kb, memories=memories, persona=persona)
            if general:
                general_ms = int((time.perf_counter() - general_started) * 1000)
                trace = list(base_trace)
                trace.append(
                    _step(
                        "通用知识回答",
                        "知识库证据不足，改用模型通用知识；回答不附知识库引用",
                        kind="answer",
                        duration_ms=general_ms,
                        logic=(
                            "严格 RAG prompt 只允许使用证据；当它拒答或检索无结果时，"
                            "Chat 模式改用通用知识 prompt，并明确标注未使用知识库。"
                            "公司内部问题仍应优先查知识库，不能把通用回答当成有出处的结论。"
                        ),
                        code=(
                            "if answer.mode == 'no-answer' or refusal(answer.text):\n"
                            "    text = provider.chat.complete(GENERAL_SYSTEM_PROMPT, q)\n"
                            "    return Answer(text, citations=[], mode='llm_general')"
                        ),
                    )
                )
                warnings = [
                    "知识库没有足够证据，已使用模型通用知识回答；该回答没有知识库引用"
                ]
                general_result = AgentResult(
                    answer=general,
                    citations=[],
                    trace=trace,
                    suggestions=kb.suggestions(question, result),
                    engine="local",
                    mode=mode,
                    graph=result.get("graph", {}),
                    warnings=warnings,
                    meta={
                        "answer_mode": "llm_general",
                        "general_knowledge": True,
                        "confidence": 0.45,
                        "timings": result.get("stats", {}).get("timings", {}),
                        "kb_id": kb.info.id,
                        "kb_name": kb.info.name,
                        "memory_count": len(memories),
                        "retrieval": {
                            "hits": len(result.get("hits", [])),
                            "entities": len(result.get("graph", {}).get("nodes", [])),
                            "relations": len(result.get("graph", {}).get("edges", [])),
                        },
                    },
                )
                return self._label_complexity(general_result, classification)

        trace = list(base_trace)
        trace.append(
            _step(
                "生成引用式回答",
                f"模式={answer_dict.get('mode')} · 置信度={answer_dict.get('confidence', 0)}",
                kind="answer",
                duration_ms=answer_ms,
                logic=(
                    "真实模型：把 SYSTEM_PROMPT + 问题/历史/证据/图谱交给 provider.chat；"
                    "mock：按词重叠挑句子做抽取式摘要，不伪造流畅答案。"
                ),
                code=(
                    "if provider.is_mock:\n"
                    "    return extractive(question, hits)\n"
                    "text = provider.chat.complete(SYSTEM_PROMPT, prompt)\n"
                    "used = cited_indices(text, citations)\n"
                    "return Answer(text, citations=used)"
                ),
            )
        )
        if answer_dict.get("citations"):
            trace.append(
                _step(
                    "校验引用",
                    f"{len(answer_dict['citations'])} 条引用已回填到原文片段",
                    kind="check",
                    logic=(
                        "用正则 CITE_RE 从回答中提取 [n]；只保留 1..len(citations) 的编号；"
                        "每条引用回填 chunk_id / doc_title / heading_path / snippet，"
                        "越界编号丢弃并给出警告。"
                    ),
                    code=(
                        "used = {int(n) for n in re.findall(r'\\[(\\d+)\\]', text)}\n"
                        "citations = [c for c in citations if c.index in used]\n"
                        "if not used: warnings.append('未检测到有效引用')"
                    ),
                )
            )

        warnings = list(answer_dict.get("warnings") or []) + list(result.get("warnings") or [])
        local_result = AgentResult(
            answer=answer_dict.get("answer", ""),
            citations=answer_dict.get("citations", []),
            trace=trace,
            suggestions=kb.suggestions(question, result),
            engine="local",
            mode=mode,
            graph=result.get("graph", {}),
            warnings=_dedupe(warnings),
            meta={
                "answer_mode": answer_dict.get("mode"),
                "confidence": answer_dict.get("confidence", 0),
                "timings": result.get("stats", {}).get("timings", {}),
                "kb_id": kb.info.id,
                "kb_name": kb.info.name,
                "memory_count": len(memories),
                "retrieval": {
                    "hits": len(result.get("hits", [])),
                    "entities": len(result.get("graph", {}).get("nodes", [])),
                    "relations": len(result.get("graph", {}).get("edges", [])),
                },
                "context": answer_dict.get("context") or {},
                "context_assembler": context_meta,
            },
        )
        local_result.meta["tier_route"] = dict(tier_route or {})
        self._apply_rag_override(local_result, tier_route, mode)
        # 语义缓存（RAG P6）：只写 RAG 模式、有引用且全部为 KB 文档的成功回答
        semantic_cache_store(
            self.settings, question=question, kb=kb, result=local_result,
            memories=memories, user=user, conversation=conversation, audit=self.audit,
        )
        return self._label_complexity(local_result, classification)

    @staticmethod
    def _general_answer(
        question: str,
        history: list[dict[str, str]],
        kb: KnowledgeService,
        memories: list[dict[str, Any]] | None = None,
        persona: str = "",
    ) -> str:
        history_text = ""
        for message in history[-8:]:
            role = "用户" if message.get("role") == "user" else "助手"
            text = " ".join((message.get("content") or "").split())
            if text:
                history_text += f"{role}：{text[:700]}\n"
        system = (
            "你是星环 Chat。当前知识库没有足够证据，请用你的通用知识回答。"
            "要求：1) 明确这是通用知识，不是知识库结论；"
            "2) 不要编造知识库引用；3) 涉及公司内部、实时数据或不确定的事实时，"
            "明确说明无法确认；4) 用中文简洁回答。"
        )
        if persona:
            system = persona + "\n\n---\n\n" + system
        memory_text = ""
        if memories:
            memory_text = "用户长期记忆：\n" + "\n".join(
                f"- [{m.get('kind', 'fact')}] {m.get('content', '')}" for m in memories[:5]
            ) + "\n"
        user = (
            (f"对话历史：\n{history_text}\n" if history_text else "")
            + memory_text
            + f"问题：{question}"
        )
        return (kb.provider.chat.complete(system, user, max_tokens=1200) or "").strip()

    def _run_mini_loop(
        self,
        *,
        question: str,
        result: dict[str, Any],
        kb: KnowledgeService,
        status: Callable[[str, str], None],
        cancel_token: CancellationToken | None,
        history: list[dict[str, str]],
        user: dict[str, Any],
        conversation: dict[str, Any],
        memories: list[dict[str, Any]],
        on_event: Callable[[str, dict[str, Any]], None] | None,
        context_assembler: ContextAssembler | None = None,
    ) -> AgentResult | None:
        """mini-swe-agent 风格 bash 循环；仅在有真实 LLM 时启用（mock 直接跳过）。"""
        if kb.provider.is_mock:
            return self._escalate_unavailable_mini(
                question=question,
                result=result,
                history=history,
                memories=memories,
                user=user,
                conversation=conversation,
                status=status,
                on_event=on_event,
                cancel_token=cancel_token,
            )
        chat = getattr(kb.provider.chat, "complete", None)
        if chat is None:
            return self._escalate_unavailable_mini(
                question=question,
                result=result,
                history=history,
                memories=memories,
                user=user,
                conversation=conversation,
                status=status,
                on_event=on_event,
                cancel_token=cancel_token,
            )
        if context_assembler is None:
            context_assembler = self._context_assembler(kb=kb)
            context_assembler.start_session(user, conversation, history)
            context_assembler.observe_question(question, conversation=conversation)
        runner = MiniAgentRunner(
            self.settings,
            self.sandbox,
            chat,
            run_id=new_id("mini"),
            context_assembler=context_assembler,
            user=user,
            conversation=conversation,
            history=history,
        )
        mini = runner.run(
            question,
            context_hits=result.get("hits") or [],
            cancel_token=cancel_token,
            on_status=status,
        )

        if mini.exit_status != "Submitted":
            return self._escalate_mini_to_pi(
                question=question,
                result=result,
                mini=mini,
                escalation_reason=(
                    mini.escalation_reason
                    or f"mini agent 提前结束：{mini.exit_status}"
                ),
                history=history,
                memories=memories,
                user=user,
                conversation=conversation,
                status=status,
                on_event=on_event,
                cancel_token=cancel_token,
                context_assembler=context_assembler,
            )

        warnings: list[str] = []
        if mini.exit_status != "Submitted":
            warnings.append(f"mini agent 提前结束：{mini.exit_status}")
        warnings.extend(mini.warnings)
        indices = sorted(
            {
                int(n)
                for n in re.findall(r"\[(\d+)\]", mini.answer)
                if 1 <= int(n) <= 6
            }
        )
        return AgentResult(
            answer=mini.answer,
            citations=self._citations_from_indices(indices, result),
            trace=list(mini.steps),
            engine="local",
            mode="agent",
            warnings=warnings,
            meta={
                "answer_mode": "mini_agent",
                "exit_status": mini.exit_status,
                "api_calls": mini.api_calls,
                "token_usage": mini.token_usage,
                "trajectory": mini.trajectory_path,
                "kb_id": kb.info.id,
                "context_assembler": mini.context,
            },
        )

    def _escalate_unavailable_mini(
        self,
        *,
        question: str,
        result: dict[str, Any],
        history: list[dict[str, str]],
        memories: list[dict[str, Any]],
        user: dict[str, Any],
        conversation: dict[str, Any],
        status: Callable[[str, str], None],
        on_event: Callable[[str, dict[str, Any]], None] | None,
        cancel_token: CancellationToken | None,
    ) -> AgentResult | None:
        """Upgrade when mini cannot start; return None so RAG becomes the last fallback."""
        return self._escalate_mini_to_pi(
            question=question,
            result=result,
            mini=None,
            escalation_reason="mini agent 不可用",
            history=history,
            memories=memories,
            user=user,
            conversation=conversation,
            status=status,
            on_event=on_event,
            cancel_token=cancel_token,
            context_assembler=None,
        )

    def _escalate_mini_to_pi(
        self,
        *,
        question: str,
        result: dict[str, Any],
        mini: Any | None,
        escalation_reason: str,
        history: list[dict[str, str]],
        memories: list[dict[str, Any]],
        user: dict[str, Any],
        conversation: dict[str, Any],
        status: Callable[[str, str], None],
        on_event: Callable[[str, dict[str, Any]], None] | None,
        cancel_token: CancellationToken | None,
        context_assembler: ContextAssembler | None,
    ) -> AgentResult | None:
        """Apply one-way mini -> pi escalation; None lets dispatch fall through to RAG."""
        manager = self.pi_agent_manager
        if (
            manager is None
            or not self._pi_agent_allowed(user)
            or getattr(self.settings, "pi_agent_route_mode", "escalation") != "escalation"
        ):
            return None
        brief = ""
        if mini is not None:
            brief = build_handoff_brief(
                question=question,
                result=mini,
                escalation_reason=escalation_reason,
                remaining_tokens=int(
                    getattr(self.settings, "pi_agent_escalation_bonus_tokens", 0)
                ),
            )
        decision = manager.request_escalation_budget(
            user_id=str(user.get("id") or ""),
            conversation_id=str(conversation.get("id") or ""),
            reason=escalation_reason,
            mini_exit_status=getattr(mini, "exit_status", "Unavailable"),
            mini_tokens=getattr(mini, "total_tokens", 0),
        )
        if not decision.get("allowed"):
            status("升级预算不可用", decision.get("reason") or "每会话升级次数已用尽")
            return None
        status("任务较复杂，已切换强力 agent 继续", escalation_reason)
        return self._run_pi_agent(
            question=question,
            result=result,
            history=history,
            memories=memories,
            user=user,
            conversation=conversation,
            status=status,
            on_event=on_event,
            cancel_token=cancel_token,
            escalation=decision,
            mini_result=mini,
            handoff_brief=brief,
            context_assembler=context_assembler,
        )

    def _pi_agent_allowed(self, user: dict[str, Any]) -> bool:
        return (
            self.pi_agent_manager is not None
            and bool(getattr(self.settings, "pi_agent_enabled", False))
            and (
                not getattr(self.settings, "pi_agent_admin_only", True)
                or user.get("role") == "admin"
            )
        )

    def _run_pi_agent(
        self,
        *,
        question: str,
        result: dict[str, Any],
        history: list[dict[str, str]],
        memories: list[dict[str, Any]],
        user: dict[str, Any],
        conversation: dict[str, Any],
        status: StatusFn,
        on_event: Callable[[str, dict[str, Any]], None] | None,
        cancel_token: CancellationToken | None,
        escalation: dict[str, Any] | None = None,
        mini_result: Any | None = None,
        handoff_brief: str = "",
        context_assembler: ContextAssembler | None = None,
    ) -> AgentResult | None:
        """Route an eligible admin agent request to the resident pi engine."""
        manager = self.pi_agent_manager
        if not self._pi_agent_allowed(user) or result.get("hits") is None:
            return None
        route_mode = getattr(self.settings, "pi_agent_route_mode", "escalation")
        if escalation is None and route_mode != "direct":
            return None

        if context_assembler is None:
            context_assembler = ContextAssembler(self.settings)
            context_assembler.start_session(user, conversation, history)
        context_assembler.observe_question(question, conversation=conversation)
        # pi 拥有自己的持久会话树与压缩（JSONL tree + compaction）：历史由
        # pi session 负责，这里不再注入 history_recent，避免双重摘要/重复 token。
        context = context_assembler.assemble(
            question,
            mode="agent",
            user=user,
            history=history,
            conversation=conversation,
            result=result,
            memory_items=memories,
            include_history=False,
        )
        prompt = context_assembler.format_pi_prompt(context, handoff_brief=handoff_brief)

        delta_index = 0

        def forward_pi_event(record: dict[str, Any]) -> None:
            nonlocal delta_index
            if on_event is None:
                return
            kind = record.get("type")
            if kind == "message_update":
                nested = record.get("assistantMessageEvent")
                if isinstance(nested, dict) and nested.get("type") == "text_delta":
                    delta = nested.get("delta")
                    if isinstance(delta, str) and delta:
                        on_event("delta", {"text": delta, "index": delta_index})
                        delta_index += 1
            elif kind in {"tool_execution_start", "tool_execution_update", "tool_execution_end"}:
                tool_name = str(record.get("toolName") or "tool")
                on_event(
                    "status",
                    {"title": "pi 正在执行工具", "detail": tool_name},
                )
            elif kind == "agent_settled":
                on_event(
                    "status",
                    {
                        "title": "pi 完成",
                        "detail": "aborted" if record.get("aborted") else "已等待到 settled",
                    },
                )

        status(
            "切换 pi Agent",
            "从 mini 升级继续" if escalation is not None else "使用常驻 pi 进程处理本次请求",
        )
        started = time.perf_counter()
        try:
            run = manager.run_prompt(
                user_id=str(user.get("id") or ""),
                conversation_id=str(conversation.get("id") or ""),
                prompt=prompt,
                estimated_prompt_tokens=estimate_tokens(prompt),
                handoff_brief=handoff_brief,
                on_event=forward_pi_event,
                queue_status=status,
            )
        except PiConcurrencyBusy as exc:
            status("pi 并发排队超时", "等待全局 pi 执行槽位超时")
            return AgentResult(
                answer=str(exc),
                citations=[],
                trace=[
                    _step(
                        "pi 并发排队超时",
                        "全局并发闸门等待超时",
                        kind="error",
                        data={"concurrency": exc.decision},
                    )
                ],
                engine="pi-rpc",
                mode="agent",
                warnings=["pi 并发已满，请求已优雅拒绝"],
                meta={"answer_mode": "pi_busy", "concurrency": exc.decision},
            )
        except PiQuotaExceeded as exc:
            status("pi 配额拦截", "本次请求未发送到模型")
            return AgentResult(
                answer=str(exc),
                citations=[],
                trace=[
                    _step(
                        "pi 配额拦截",
                        "窗口配额检查未通过",
                        kind="error",
                        data={"decision": exc.decision},
                    )
                ],
                engine="pi-rpc",
                mode="agent",
                warnings=["pi 配额超限，请求已优雅拒绝"],
                meta={"answer_mode": "pi_quota_blocked", "quota": exc.decision},
            )
        except TokenBudgetExceeded as exc:
            status("pi run 预算拦截", "本次请求已停止")
            return AgentResult(
                answer=str(exc),
                citations=[],
                trace=[
                    _step(
                        "pi run 预算拦截",
                        "v60 TokenBudget 检查未通过",
                        kind="error",
                        data={"token_usage": exc.usage.public()},
                    )
                ],
                engine="pi-rpc",
                mode="agent",
                warnings=["pi 单次 token 预算超限"],
                meta={"answer_mode": "pi_budget_blocked", "token_usage": exc.usage.public()},
            )
        except Exception as exc:  # noqa: BLE001 - fall through to the existing chain
            LOG.warning("pi agent failed: %s", exc)
            if escalation is not None:
                status("pi 升级失败", "本次不回退 mini，保持升级结果")
                return AgentResult(
                    answer="pi agent 接手失败；任务已停止以避免降级重跑。",
                    citations=[],
                    trace=[
                        _step(
                            "pi 升级失败",
                            f"{type(exc).__name__}: {exc}",
                            kind="error",
                            data={"escalation": escalation},
                        )
                    ],
                    engine="pi-rpc",
                    mode="agent",
                    warnings=["pi 升级失败，已按 one-way routing 停止"],
                    meta={
                        "answer_mode": "pi_escalation_failed",
                        "escalation": escalation,
                        "mini_exit_status": getattr(mini_result, "exit_status", ""),
                        "mini_trajectory": getattr(mini_result, "trajectory_path", ""),
                    },
                )
            status("pi 不可用", "回退到现有 agent 引擎")
            return None
        self._check_cancel(cancel_token)
        duration_ms = int((time.perf_counter() - started) * 1000)
        warnings: list[str] = []
        if run.aborted:
            warnings.append("pi run 被 abort")
        if not run.text:
            warnings.append("pi 没有返回文本，已回退到现有 agent 引擎")
            if escalation is not None:
                return AgentResult(
                    answer="pi agent 接手后没有返回文本；任务已停止以避免降级重跑。",
                    citations=[],
                    trace=[
                        _step(
                            "pi 升级失败",
                            "empty text",
                            kind="error",
                            data={"escalation": escalation},
                        )
                    ],
                    engine="pi-rpc",
                    mode="agent",
                    warnings=["pi 没有返回文本，已按 one-way routing 停止"],
                    meta={
                        "answer_mode": "pi_escalation_failed",
                        "escalation": escalation,
                        "mini_exit_status": getattr(mini_result, "exit_status", ""),
                        "mini_trajectory": getattr(mini_result, "trajectory_path", ""),
                    },
                )
            return None
        trace = [
            _step(
                "pi 常驻 Agent",
                f"session={run.session_id} · {duration_ms}ms",
                kind="agent",
                duration_ms=duration_ms,
                data={
                    "session_id": run.session_id,
                    "session_file": run.session_file,
                    "handoff_path": run.handoff_path,
                    "escalation": escalation or {},
                    "usage": run.usage.public() if run.usage else {},
                },
            )
        ]
        return AgentResult(
            answer=run.text,
            citations=[],
            trace=trace,
            engine="pi-rpc",
            mode="agent",
            warnings=warnings,
            meta={
                "answer_mode": "pi_agent",
                "session_id": run.session_id,
                "session_file": run.session_file,
                "handoff_path": run.handoff_path,
                "escalation": escalation or {},
                "token_usage": run.usage.public() if run.usage else {},
                "kb_id": getattr(result.get("kb"), "id", "") if hasattr(result.get("kb"), "id") else "",
                "context_assembler": context.public(),
            },
        )

    # ------------------------------------------------------------- imported

    def _run_imported(self, **kwargs) -> AgentResult:
        cap = self._capability("agent", "imported")
        if cap is not None:
            try:
                return cap.handler({"runner": self, "kwargs": kwargs})
            except RunCancelled:
                raise
            except Exception as exc:  # noqa: BLE001
                LOG.warning("imported agent capability failed, falling back: %s", exc)
        return self._run_imported_impl(**kwargs)

    def _run_imported_impl(
        self,
        *,
        agent: ImportedAgent,
        question: str,
        result: dict[str, Any],
        base_trace: list[dict[str, Any]],
        kb: KnowledgeService,
        history: list[dict[str, str]],
        memories: list[dict[str, Any]] | None = None,
        cancel_token: CancellationToken | None = None,
        checkpoint_cb: Callable[[str, dict[str, Any]], None] | None = None,
        resume: dict[str, Any] | None = None,
    ) -> AgentResult:
        self._check_cancel(cancel_token)
        trace = list(base_trace)
        resume = resume or {}
        resume_phase = str(resume.get("phase") or "")
        resume_state = dict(resume.get("state") or {})
        kind_label = "Skill" if agent.kind == "skill" else "Agent"
        trace.append(
            _step(
                f"加载导入 {kind_label}",
                f"{agent.name} · {len(agent.files)} 个参考文件"
                + (f" · 入口 {agent.entrypoint}" if agent.entrypoint else " · 未配置入口脚本"),
                kind="think",
                logic=(
                    "从 agents 表读取 markdown + files_json；entrypoint 在临时 workspace 的 in/ 下"
                    "材料化，路径必须留在工作区内。没有入口的 Skill 走 Prompt/Pipeline，"
                    "不会假装执行 shell。"
                ),
                code=(
                    "agent = load_agent(agent_id, user_id)\n"
                    "files = materialize(agent.files, input_dir)\n"
                    "if agent.entrypoint:\n"
                    "    run_subprocess(agent.entrypoint, cwd=input_dir)\n"
                    "else:\n"
                    "    prompt_skill(agent.markdown)"
                ),
            )
        )
        pipeline = agent.pipeline
        files = list(agent.files)
        run_env: dict[str, str] = {}
        generated_html = ""
        if pipeline:
            if phase_reached(resume_phase, PHASE_PIPELINE):
                # Retry after a crash: reuse the LLM-generated content so the
                # expensive generation call is not paid for twice.
                generated_html = str(resume_state.get("generated_html") or "")
                files.append({"name": "_generated_content.html", "content": generated_html})
                run_env["AGENT_CONTENT_FILE"] = "_generated_content.html"
                trace.append(
                    _step(
                        "恢复已生成内容",
                        f"checkpoint 复用 pipeline 产物 · {len(generated_html)} 字符 HTML",
                        kind="answer",
                    )
                )
            elif kb.provider.is_mock:
                trace.append(
                    _step(
                        "需要真实 LLM",
                        "Pipeline Skill 需要先由模型生成内容，当前 mock provider 无法完成",
                        kind="error",
                        status="error",
                    )
                )
                return AgentResult(
                    answer=(
                        f"### {agent.name} 已加载\n\n"
                        "这是一个 **Pipeline Skill**：需要先用真实 LLM 生成内容，再执行脚手架脚本。\n\n"
                        "当前知识库 provider 是 `mock`，请在 `webchat/.env` 配置 DeepSeek / ARK 后重试。"
                    ),
                    citations=[],
                    trace=trace,
                    suggestions=["如何配置 DeepSeek？"],
                    engine="imported",
                    mode="agent",
                    graph=result.get("graph", {}),
                    warnings=["Pipeline Skill 需要真实 LLM"],
                    meta={
                        "answer_mode": "skill_requires_llm",
                        "confidence": 1,
                        "kb_id": kb.info.id,
                        "kb_name": kb.info.name,
                        "agent_id": agent.id,
                        "agent_name": agent.name,
                        "agent_kind": agent.kind,
                        "requires_model": True,
                        "pipeline": True,
                    },
                )
            try:
                generated, _ = self._skill_answer(
                    agent=agent,
                    question=question,
                    result=result,
                    kb=kb,
                    history=history,
                    force_html=True,
                )
            except Exception as exc:  # noqa: BLE001
                LOG.warning("pipeline content generation failed: %s", exc)
                generated = ""
            if not generated.strip():
                trace.append(_step("生成内容失败", "模型没有返回内容，未执行脚手架", kind="error", status="error"))
                return AgentResult(
                    answer=(
                        f"### {agent.name} 内容生成失败\n\n"
                        "模型没有返回内容，因此没有执行脚手架。请重试，或检查 DeepSeek 配置。"
                    ),
                    citations=[],
                    trace=trace,
                    suggestions=["重试一次", "检查 DeepSeek 配置"],
                    engine="imported",
                    mode="agent",
                    graph=result.get("graph", {}),
                    warnings=["Pipeline 内容生成失败，未执行脚本"],
                    meta={
                        "answer_mode": "skill_pipeline_error",
                        "confidence": 0,
                        "kb_id": kb.info.id,
                        "kb_name": kb.info.name,
                        "agent_id": agent.id,
                        "agent_name": agent.name,
                        "agent_kind": agent.kind,
                        "pipeline": True,
                    },
                )
            else:
                generated_html = self._html_from_text(generated)
                files.append({"name": "_generated_content.html", "content": generated_html})
                run_env["AGENT_CONTENT_FILE"] = "_generated_content.html"
                trace.append(
                    _step(
                        "生成 PPT 内容",
                        f"模型生成 {len(generated_html)} 字符 HTML，准备写入脚手架",
                        kind="answer",
                        logic=(
                            "Pipeline 先把 SKILL.md + 历史 + 证据交给 LLM，并强制要求输出完整 HTML；"
                            "`_html_from_text()` 去掉 Markdown 围栏、从 <!DOCTYPE>/<html> 截取，"
                            "写入 `_generated_content.html`，通过 AGENT_CONTENT_FILE 传给脚本。"
                        ),
                        code=(
                            "html = provider.chat.complete(system, user, max_tokens=3000)\n"
                            "content = html_from_text(html)\n"
                            "files.append({'name': '_generated_content.html', 'content': content})\n"
                            "env['AGENT_CONTENT_FILE'] = '_generated_content.html'"
                        ),
                    )
                )
                if checkpoint_cb is not None:
                    checkpoint_cb(
                        PHASE_PIPELINE,
                        {"generated_html": generated_html},
                    )
        self._check_cancel(cancel_token)
        if phase_reached(resume_phase, PHASE_SANDBOX):
            # Retry after a crash: reuse the recorded execution instead of
            # re-running the script in the sandbox.
            run_id = str(resume_state.get("run_id") or "") or new_id("run")
            execution = dict(resume_state.get("execution") or {})
            trace.append(
                _step(
                    "恢复脚本执行结果",
                    f"checkpoint 复用 run {run_id} · exit={execution.get('exit_code')}",
                    kind="tool",
                )
            )
        else:
            run_id = new_id("run")
            self._emit(
                "tool_call",
                {
                    "agent_id": agent.id,
                    "agent_name": agent.name,
                    "entrypoint": agent.entrypoint,
                    "runtime": agent.runtime,
                    "run_id": run_id,
                    "pipeline": pipeline,
                },
            )
            execution = self.sandbox.run(
                RunRequest(
                    run_id=run_id,
                    files=files,
                    entrypoint=agent.entrypoint,
                    runtime=agent.runtime,
                    timeout=agent.timeout,
                    question=question,
                    context={
                        "hits": result.get("hits", [])[:6],
                        "graph": result.get("graph", {}),
                        "query": question,
                    },
                    agent_name=agent.name,
                    agent_description=agent.description,
                    agent_markdown=agent.markdown,
                    env=run_env,
                    allow_exec=self.settings.allow_script_exec,
                )
            ).to_dict()
            if checkpoint_cb is not None:
                checkpoint_cb(
                    PHASE_SANDBOX,
                    {"run_id": run_id, "execution": execution},
                )
        self._check_cancel(cancel_token)
        failure = classify_execution(execution)
        if failure is not None:
            execution["failure"] = failure.to_dict()
        self._emit(
            "tool_result",
            {
                "agent_id": agent.id,
                "run_id": run_id,
                "execution": execution,
                "ok": bool(execution.get("ran"))
                and execution.get("exit_code") in (0, None),
            },
        )
        warnings: list[str] = []
        answer_dict: dict[str, Any] | None = None
        used_script = False
        stdout = (execution.get("stdout") or "").strip()
        exit_code = execution.get("exit_code")

        if execution.get("ran"):
            status = "error" if execution.get("timed_out") or exit_code not in (0, None) else "done"
            trace.append(
                _step(
                    "执行脚本",
                    (
                        f"{agent.entrypoint} · exit={exit_code} · "
                        f"{execution.get('duration_ms', 0)} ms"
                        + (" · 超时已终止" if execution.get("timed_out") else "")
                    ),
                    logic=(
                        "LocalSubprocessRunner 在临时目录创建 in/ 与 out/，清空环境变量，"
                        "只注入 PATH/TMPDIR/AGENT_*；subprocess 独立进程组，"
                        "超时 kill 整个进程组；stdout/stderr 截断后返回。"
                    ),
                    code=(
                        "cmd = [python|bash|node, entrypoint, question]\n"
                        "proc = subprocess.Popen(cmd, cwd=input_dir, env=minimal_env,\n"
                        "                        start_new_session=True)\n"
                        "out, err = proc.communicate(timeout=agent.timeout)\n"
                        "artifacts = artifact_store.persist(input_dir, out_dir)"
                    ),
                    kind="tool",
                    status=status,
                    duration_ms=int(execution.get("duration_ms") or 0),
                    data={
                        "exit_code": exit_code,
                        "stdout_chars": len(execution.get("stdout") or ""),
                        "stderr_chars": len(execution.get("stderr") or ""),
                    },
                )
            )
            if execution.get("timed_out"):
                warnings.append("脚本执行超时，已终止并回退到知识库回答")
            elif exit_code not in (0, None):
                warnings.append(f"脚本以 exit={exit_code} 退出，已回退到知识库回答")
            elif stdout:
                used_script = True
                if pipeline:
                    trace.append(
                        _step(
                            "生成 PPT 文件",
                            f"脚手架执行完成 · {len(execution.get('artifacts') or [])} 个产物",
                            kind="answer",
                        )
                    )
                    return AgentResult(
                        answer=(
                            f"已根据 **{agent.name}** 的 Skill 指令生成内容，并执行 "
                            f"`{agent.entrypoint}` 写入脚手架。\n\n"
                            "生成的文件在下方「生成文件」中，下载 `workspace.zip` 后解压，打开 "
                            "`examples/<名称>/index.html` 即可查看。"
                        ),
                        citations=[],
                        trace=trace,
                        suggestions=kb.suggestions(question, result),
                        engine="imported",
                        mode="agent",
                        graph=result.get("graph", {}),
                        warnings=warnings,
                        meta={
                            "answer_mode": "skill_pipeline",
                            "confidence": 0.8,
                            "timings": result.get("stats", {}).get("timings", {}),
                            "kb_id": kb.info.id,
                            "kb_name": kb.info.name,
                            "agent_id": agent.id,
                            "agent_name": agent.name,
                            "agent_kind": agent.kind,
                            "pipeline": True,
                            "execution": self._execution_meta(execution),
                        },
                    )
                indices = cited_indices(stdout, len(result.get("hits", [])))
                citations = self._citations_from_indices(indices, result)
                trace.append(
                    _step(
                        "整理脚本输出",
                        f"采用 stdout 作为回答 · {len(stdout)} 字符 · {len(citations)} 条引用",
                        kind="answer",
                    )
                )
                return AgentResult(
                    answer=stdout[:8000],
                    citations=citations,
                    trace=trace,
                    suggestions=kb.suggestions(question, result),
                    engine="imported",
                    mode="agent",
                    graph=result.get("graph", {}),
                    warnings=warnings,
                    meta={
                        "answer_mode": "script",
                        "confidence": 0.7,
                        "timings": result.get("stats", {}).get("timings", {}),
                        "kb_id": kb.info.id,
                        "kb_name": kb.info.name,
                        "agent_id": agent.id,
                        "agent_name": agent.name,
                        "agent_kind": agent.kind,
                        "execution": self._execution_meta(execution),
                    },
                )
            else:
                warnings.append("脚本没有 stdout，已回退到知识库回答")

        else:
            if agent.kind == "skill":
                if kb.provider.is_mock:
                    detail = (
                        "这是 Prompt Skill：没有入口脚本，需要真实 LLM 读取 SKILL.md；"
                        "当前 provider=mock，已回退知识库。配置 DeepSeek/ARK 后即可使用 Skill 指令。"
                    )
                    warnings.append("Prompt Skill 需要真实 LLM；当前 mock 模式无法执行 Skill 指令")
                else:
                    detail = "Prompt Skill 已加载，正在使用 SKILL.md 作为指令"
                trace.append(_step("加载 Prompt Skill", detail, kind="think"))
            else:
                trace.append(
                    _step(
                        "未执行脚本",
                        execution.get("reason", "没有可执行的入口脚本"),
                        kind="error" if execution.get("reason") else "think",
                    )
                )

        if agent.kind == "skill" and not execution.get("ran") and kb.provider.is_mock:
            trace.append(
                _step(
                    "需要真实 LLM",
                    "Prompt Skill 已加载，但 mock provider 无法读取 SKILL.md 生成内容",
                    kind="error",
                    status="error",
                )
            )
            return AgentResult(
                answer=(
                    f"### {agent.name} 已加载\n\n"
                    "这是一个 **Prompt Skill**：它没有独立入口脚本，需要真实 LLM 读取 "
                    "`SKILL.md` 并按指令完成工作。\n\n"
                    "当前知识库 provider 是 `mock`，无法执行 Skill 指令。请在 "
                    "`webchat/.env` 中配置 DeepSeek / ARK 后重启服务，再选择这个 Skill 重试。\n\n"
                    "如果你希望它直接运行脚本，可以给 Skill 配置 `entrypoint`，或按 Agent 类型导入。"
                ),
                citations=[],
                trace=trace,
                suggestions=["如何在 .env 配置 DeepSeek？", "Agent 和 Skill 有什么区别？"],
                engine="imported",
                mode="agent",
                graph=result.get("graph", {}),
                warnings=["Prompt Skill 需要真实 LLM；当前 mock 模式无法执行 Skill 指令"],
                meta={
                    "answer_mode": "skill_requires_llm",
                    "confidence": 1,
                    "kb_id": kb.info.id,
                    "kb_name": kb.info.name,
                    "agent_id": agent.id,
                    "agent_name": agent.name,
                    "agent_kind": agent.kind,
                    "requires_model": True,
                    "execution": self._execution_meta(execution),
                },
            )

        # A Skill is often an instruction pack without a single runnable
        # entrypoint. If a real model is configured, use the Skill Markdown as
        # the system instruction with the same retrieved evidence.
        if not execution.get("ran") and agent.kind == "skill" and not kb.provider.is_mock:
            try:
                skill_answer, skill_citations = self._skill_answer(
                    agent=agent,
                    question=question,
                    result=result,
                    kb=kb,
                    history=history,
                    memories=[m for m in (memories or []) if m.get("kind") != "__skill_instruction__"],
                )
                if skill_answer:
                    trace.append(
                        _step(
                            "Skill 指令作答",
                            f"使用 {agent.name} 的 Markdown 指令 + 知识库证据",
                            kind="answer",
                        )
                    )
                    return AgentResult(
                        answer=skill_answer,
                        citations=skill_citations,
                        trace=trace,
                        suggestions=kb.suggestions(question, result),
                        engine="imported",
                        mode="agent",
                        graph=result.get("graph", {}),
                        warnings=warnings,
                        meta={
                            "answer_mode": "skill_llm",
                            "confidence": 0.55,
                            "timings": result.get("stats", {}).get("timings", {}),
                            "kb_id": kb.info.id,
                            "kb_name": kb.info.name,
                            "agent_id": agent.id,
                            "agent_name": agent.name,
                            "agent_kind": agent.kind,
                            "execution": self._execution_meta(execution),
                        },
                    )
            except Exception as exc:  # noqa: BLE001
                LOG.warning("skill LLM answer failed: %s", exc)
                warnings.append(f"Skill 指令作答失败，已回退知识库：{type(exc).__name__}")

        # Fallback: use the same grounded answer path as Chat mode.
        try:
            fallback = kb.answer(question, result, history=history, memories=memories or [])
            answer_dict = fallback.to_dict()
            answer_dict["answer"] = _clean_extractive(answer_dict.get("answer", ""))
        except Exception as exc:  # noqa: BLE001
            LOG.exception("imported agent fallback failed")
            answer_dict = {
                "answer": "脚本已返回，但没有生成可展示的回答。",
                "citations": [],
                "mode": "error",
                "confidence": 0,
                "warnings": [f"{type(exc).__name__}: {exc}"],
            }
        trace.append(
            _step(
                "生成回答",
                f"回退知识库 · 模式={answer_dict.get('mode')}",
                kind="answer",
            )
        )
        warnings.extend(answer_dict.get("warnings") or [])
        return AgentResult(
            answer=answer_dict.get("answer", ""),
            citations=answer_dict.get("citations", []),
            trace=trace,
            suggestions=kb.suggestions(question, result),
            engine="imported",
            mode="agent",
            graph=result.get("graph", {}),
            warnings=_dedupe(warnings),
            meta={
                "answer_mode": answer_dict.get("mode"),
                "confidence": answer_dict.get("confidence", 0),
                "timings": result.get("stats", {}).get("timings", {}),
                "kb_id": kb.info.id,
                "kb_name": kb.info.name,
                "agent_id": agent.id,
                "agent_name": agent.name,
                "agent_kind": agent.kind,
                "execution": self._execution_meta(execution),
                "used_script": used_script,
            },
        )

    @staticmethod
    def _html_from_text(text: str) -> str:
        import re
        import html as html_lib

        fenced = re.search(r"```(?:html)?\s*(.*?)```", text, re.S | re.I)
        candidate = (fenced.group(1) if fenced else text).strip()
        lower = candidate.lower()
        start = lower.find("<!doctype")
        if start < 0:
            start = lower.find("<html")
        if start >= 0:
            return candidate[start:]
        return (
            "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<title>Generated Deck</title></head><body>"
            f"<pre>{html_lib.escape(candidate)}</pre></body></html>"
        )

    @staticmethod
    def _skill_answer(
        *,
        agent: ImportedAgent,
        question: str,
        result: dict[str, Any],
        kb: KnowledgeService,
        history: list[dict[str, str]],
        force_html: bool = False,
        memories: list[dict[str, Any]] | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        hits = result.get("hits", [])[:6]
        if not hits:
            return "", []
        evidence = []
        for index, hit in enumerate(hits, 1):
            text = " ".join((hit.get("text") or "").split())[:900]
            heading = (
                " › " + str(hit.get("heading_path"))
                if hit.get("heading_path")
                else ""
            )
            date_bits = []
            if hit.get("effective_date"):
                date_bits.append(f"生效 {hit['effective_date']}")
            if hit.get("modified_at"):
                date_bits.append(f"文件更新 {hit['modified_at']}")
            effective = f"（{' · '.join(date_bits)}）" if date_bits else ""
            evidence.append(
                f"[{index}] 《{hit.get('doc_title', '')}》{heading}{effective}\n{text}"
            )
        system = (
            "你正在执行一个可复用的 Skill。严格遵循下面的 Skill 指令；"
            "只根据提供的知识库证据回答，不要编造事实。引用证据时使用 [编号]。"
            "同一文档/制度有多个版本时，默认采用生效日期最新的一版；"
            "用户明确问历史/旧版时才引用旧版。\n\n"
            f"# Skill: {agent.name}\n{agent.markdown}"
        )
        if force_html:
            system += (
                "\n\n本次任务必须产出可运行的完整 HTML 文档："
                "从 <!DOCTYPE html> 开始，包含 <html>、<head>、<body>、内联 CSS；"
                "不要输出 Markdown 代码围栏，不要输出解释或前后缀。"
            )
        history_text = ""
        for message in history[-8:]:
            role = "用户" if message.get("role") == "user" else "助手"
            text = " ".join((message.get("content") or "").split())
            if text:
                history_text += f"{role}：{text[:700]}\n"
        memory_text = ""
        if memories:
            memory_text = "用户长期记忆（仅作偏好/背景，不是文档证据）：\n" + "\n".join(
                f"- [{m.get('kind', 'fact')}] {m.get('content', '')}" for m in memories[:5]
            ) + "\n\n"
        user = (
            f"用户问题：{question}\n\n"
            + (f"对话历史：\n{history_text}\n" if history_text else "")
            + memory_text
            + "知识库证据：\n" + "\n\n".join(evidence) + "\n\n"
            + ("请直接输出完整 HTML 文档，不要使用 Markdown 围栏。" if force_html else "请用中文简洁回答，并在句末标注引用编号。")
        )
        text = kb.provider.chat.complete(
            system, user, max_tokens=3000 if force_html else 1000
        )
        text = (text or "").strip()
        if not text:
            return "", []
        indices = cited_indices(text, len(hits))
        return text, AgentRunner._citations_from_indices(indices, result)

    @staticmethod
    def _execution_meta(execution: dict[str, Any]) -> dict[str, Any]:
        if not execution:
            return {}
        return {
            "ran": bool(execution.get("ran")),
            "command": execution.get("command", ""),
            "exit_code": execution.get("exit_code"),
            "stdout": (execution.get("stdout") or "")[:6000],
            "stderr": (execution.get("stderr") or "")[:4000],
            "timed_out": bool(execution.get("timed_out")),
            "duration_ms": execution.get("duration_ms", 0),
            "files": execution.get("files", []),
            "reason": execution.get("reason", ""),
            "runner": execution.get("runner", "local"),
            "run_id": execution.get("run_id", ""),
            "artifacts": execution.get("artifacts", []),
        }

    @staticmethod
    def _citations_from_indices(
        indices: list[int], result: dict[str, Any]
    ) -> list[dict[str, Any]]:
        out = []
        hits = result.get("hits", [])
        for index in indices:
            if not (1 <= index <= len(hits)):
                continue
            hit = hits[index - 1]
            label = hit.get("citation") or f"《{hit['doc_title']}》"
            out.append(
                {
                    "index": index,
                    "chunk_id": hit["chunk_id"],
                    "doc_id": hit["doc_id"],
                    "doc_title": hit["doc_title"],
                    "heading_path": hit.get("heading_path", ""),
                    "snippet": hit.get("text", "")[:280],
                    "label": label,
                    "kb_id": hit.get("kb_id", ""),
                    "kb_name": hit.get("kb_name", ""),
                }
            )
        return out

    # ------------------------------------------------------------- external

    def _run_external(
        self,
        *,
        question: str,
        mode: str,
        user: dict[str, Any],
        conversation: dict[str, Any],
        history: list[dict[str, str]],
        retrieval: dict[str, Any],
        base_trace: list[dict[str, Any]],
        kb: KnowledgeService,
        cancel_token: CancellationToken | None = None,
    ) -> AgentResult | None:
        hits = []
        for i, hit in enumerate(retrieval.get("hits", [])[:6], 1):
            hits.append(
                {
                    "index": i,
                    "chunk_id": hit["chunk_id"],
                    "doc_title": hit["doc_title"],
                    "heading_path": hit.get("heading_path", ""),
                    "text": hit.get("text", "")[:1400],
                    "score": hit.get("score", 0),
                    "kb_id": hit.get("kb_id", ""),
                    "kb_name": hit.get("kb_name", ""),
                }
            )
        started = time.perf_counter()
        try:
            client = ExternalAgentClient(
                self.settings,
                self.tool_registry,
                breaker=self.external_breaker,
            )
            data = client.run(
                question=question,
                mode=mode,
                user=user,
                conversation=conversation,
                history=history,
                retrieval=retrieval,
                kb=kb,
                cancel_token=cancel_token,
            )
        except Exception as exc:  # noqa: BLE001 - fall back, never break chat
            failure = classify_exception(exc)
            LOG.warning("external agent failed (%s): %s", failure.kind.value, exc)
            local = self._trace_warning(
                f"外部 Agent 不可用（{failure.kind.value}），已自动回退到本地 RAG"
            )
            base_trace.append(local)
            return None
        if data is None:
            base_trace.append(self._trace_warning("外部 Agent 没有返回答案，已回退到本地 RAG"))
            return None

        elapsed = int((time.perf_counter() - started) * 1000)
        answer = str(data.get("answer") or "").strip()
        citations = self._normalize_citations(data.get("citations"), hits)
        trace = list(base_trace)
        for raw in data.get("trace") or []:
            if isinstance(raw, str):
                trace.append(_step("外部 Agent", raw, kind="tool"))
            elif isinstance(raw, dict):
                trace.append(
                    _step(
                        str(raw.get("title") or "外部 Agent"),
                        str(raw.get("detail") or ""),
                        kind=str(raw.get("kind") or "tool"),
                        status=str(raw.get("status") or "done"),
                        duration_ms=int(raw.get("duration_ms") or 0),
                        data=raw.get("data") if isinstance(raw.get("data"), dict) else {},
                    )
                )
        trace.append(
            _step(
                "外部 Agent 返回",
                f"已调用独立 Agent 服务 · 耗时 {elapsed} ms",
                kind="answer",
                duration_ms=elapsed,
            )
        )
        suggestions = [str(s) for s in (data.get("suggestions") or []) if s][:3]
        used = list(data.get("tools_used") or [])
        return AgentResult(
            answer=answer,
            citations=citations,
            trace=trace,
            suggestions=suggestions or kb.suggestions(question, retrieval),
            engine="external",
            mode=mode,
            graph=retrieval.get("graph", {}),
            warnings=[],
            meta={
                "answer_mode": "external_react" if used else "agent",
                "confidence": data.get("confidence", 0),
                "agent_service": self.settings.agent_url,
                "tools_used": used,
                "external_steps": data.get("steps", 0),
                "timings": retrieval.get("stats", {}).get("timings", {}),
                "kb_id": kb.info.id,
                "kb_name": kb.info.name,
            },
        )

    @staticmethod
    def _normalize_citations(raw: Any, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
        by_index = {h["index"]: h for h in hits}
        out: list[dict[str, Any]] = []
        for item in raw or []:
            if isinstance(item, int) and item in by_index:
                h = by_index[item]
                out.append(
                    {
                        "index": item,
                        "chunk_id": h["chunk_id"],
                        "doc_title": h["doc_title"],
                        "heading_path": h["heading_path"],
                        "snippet": h["text"][:280],
                        "label": f"《{h['doc_title']}》",
                    }
                )
            elif isinstance(item, dict):
                out.append(item)
        return out

    @staticmethod
    def _trace_warning(message: str) -> dict[str, Any]:
        return _step("外部 Agent", message, kind="error", status="error")

    # --------------------------------------------------------------- helpers

    @staticmethod
    def _retrieval_detail(result: dict[str, Any]) -> str:
        hits = result.get("hits", [])
        docs = list(dict.fromkeys(h["doc_title"] for h in hits[:4]))
        timings = result.get("stats", {}).get("timings", {})
        suffix = f" · {timings.get('total_ms', 0)} ms" if timings else ""
        return (
            f"混合召回 {len(hits)} 个片段"
            + (f"，主要来自 {'、'.join('《' + d + '》' for d in docs[:3])}" if docs else "")
            + suffix
        )

    @staticmethod
    def _retrieval_query(question: str, history: list[dict[str, str]]) -> str:
        """Resolve follow-ups and pronouns with the previous user turn."""
        q = question.strip()
        followup_markers = (
            "他", "她", "它", "这个", "那个", "上述", "他们", "这些", "该",
            "还有", "那", "呢", "继续", "再", "上一个", "前面",
        )
        is_followup = len(q) <= 18 or any(marker in q for marker in followup_markers)
        if is_followup and history:
            previous = [m for m in history if m["role"] == "user"]
            if previous:
                return f"{previous[-1]['content']} {q}"[:500]
        return q

    def _smalltalk(
        self, kb: KnowledgeService, question: str, mode: str
    ) -> AgentResult | None:
        if not SMALLTALK.match(question.strip()):
            return None
        text = (
            "你好，我是**星环 Chat** 的演示助手。\n\n"
            "我可以做三件事：\n"
            "- 在共享知识库里做 **RAG 检索**，回答时给出可点开的引用；\n"
            "- 在 **Agent 模式**下展示「检索 → 图谱扩展 → 作答」的工具轨迹；\n"
            "- 把每次对话按账号持久化，刷新或换设备后仍然在。\n\n"
            "试试问：「北极星项目的负责人是谁？」"
        )
        try:
            suggestions = kb.overview().get("sample_questions", [])[:3]
        except Exception:  # noqa: BLE001 - greeting must never fail
            suggestions = []
        return AgentResult(
            answer=text,
            trace=[_step("识别意图", "寒暄 / 能力介绍，不需要检索", kind="think")],
            suggestions=suggestions,
            engine="local",
            mode=mode,
            meta={"answer_mode": "smalltalk", "confidence": 1},
        )


def _clean_extractive(text: str) -> str:
    """Drop the engine's boilerplate preamble; the UI renders it as a badge."""
    text = re.sub(
        r"^（离线抽取式摘要，未调用大模型）与「.*?」最相关的原文：\s*",
        "",
        text,
        flags=re.DOTALL,
    )
    return text.strip()


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _persona_prompt(persona: str, bot_state: dict[str, Any] | None) -> str:
    """Combine a bot's persona and its persistent 现场 state into one block."""
    blocks: list[str] = []
    persona = (persona or "").strip()
    if persona:
        blocks.append(persona)
    state = bot_state or {}
    if state:
        try:
            state_text = json.dumps(state, ensure_ascii=False)
        except (TypeError, ValueError):
            state_text = str(state)
        blocks.append(
            "你维护的当前现场（跨会话工作记忆，可在对话中更新）：\n" + state_text
        )
    return "\n\n".join(blocks)
