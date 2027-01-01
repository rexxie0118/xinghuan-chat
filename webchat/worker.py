"""Standalone Worker for queued Agent jobs.

Run in a separate process:

    WEBCHAT_QUEUE_URL=redis://127.0.0.1:6379/0 python -m webchat.worker

Web only enqueues ``agent_run`` jobs; this process owns execution and writes the
assistant message back to the shared Postgres/SQLite database.
"""

from __future__ import annotations

import logging
import os
import socket
import signal
import sys
import time
from pathlib import Path
from typing import Any

from . import repository as repo
from .agent import AgentRunner
from .agent_defs import ImportedAgent, get_agent
from .app_settings import AppSettingsStore
from .artifacts import record_run
from .bot_scripts import ScriptError, ScriptStore, runtime_for
from .bots import BotStore, refresh_bot_state, skill_body
from .config import Settings
from .db import connect, init_db
from .db import is_integrity_error
from .jobs import Job, RedisJobQueue, new_job
from .knowledge import KnowledgeRegistry
from .run_checkpoints import (
    PHASE_FINAL,
    RunCheckpointStore,
    result_from_state,
    result_to_state,
)
from .runtime import AgentKernel
from .sandbox import build_sandbox_runner
from .tools import build_tool_registry
from .user_memory import UserMemoryService
from .workflow import WorkflowError, wire_workflow_engine

LOG = logging.getLogger("webchat.worker")
_stop = False


def _handle_signal(_signum, _frame):
    global _stop
    _stop = True


class Worker:
    def __init__(self, settings: Settings, queue: RedisJobQueue) -> None:
        self.settings = settings
        self.queue = queue
        self.registry = KnowledgeRegistry(settings)
        sandbox = build_sandbox_runner(settings)
        tools = build_tool_registry(settings)
        self.memory = UserMemoryService(settings.db_path)
        runner = AgentRunner(settings, sandbox, tools, memory_store=self.memory)
        self.kernel = AgentKernel(settings, runner)
        self.checkpoints = RunCheckpointStore(settings.db_path)
        self.bots = BotStore(settings.db_path)
        self.scripts = ScriptStore(
            settings.bot_scripts_dir or settings.data_dir / "bot_scripts",
            AppSettingsStore(settings.db_path),
        )
        # Workflow engine（阶段一接线）：与 web 进程同参同行为；门禁在引擎内兜底
        # （workflow_engine_enabled 默认 false，未启用时 workflow_run 任务直接
        # 失败不重试，主 agent 路径零变化）。
        # bot_step 派发 seam：worker 有队列，注入后 bot_step 走平台队列
        # （挂起 bot_wait → workflow_bot_step 任务 → 事件回填 → 重入队续跑）。
        self.workflow_engine = wire_workflow_engine(
            settings,
            kb_cfg_service=self._primary_kb_service(),
            kb_registry=self.registry,
            kernel=self.kernel,
            bots=self.bots,
            tools=tools,
            sandbox=sandbox,
            bot_step_dispatcher=self._enqueue_engine_job,
        )

    def _primary_kb_service(self):
        """第一个 KB 服务（提供 .cfg 配置段）；无 KB 时返回 None（软失败）。"""
        try:
            infos = self.registry.infos
            return self.registry.get(infos[0].id) if infos else None
        except Exception:  # noqa: BLE001 - workflow 配置缺失不阻断 worker 启动
            return None

    def _kb_for(self, user: dict, conversation: dict):
        allowed = self.registry.for_user(user)
        for service in allowed:
            if service.info.id == conversation["kb_id"]:
                return service
        return None

    def _enqueue_engine_job(self, kind: str, payload: dict) -> None:
        """引擎队列派发 seam：workflow_run / workflow_bot_step 统一入队。"""
        self.queue.enqueue(
            new_job(
                str(payload.get("user_id") or ""),
                str(payload.get("conversation_id") or ""),
                kind=kind,
                payload=payload,
            )
        )

    def process(self, job) -> None:
        if job.kind == "workflow_run":
            # 工作流执行不走 agent 路径：无会话/KB 前置检查（实例自带
            # conversation_id 回帖；可见性已在 API 创建时校验过）。
            self._process_workflow_run(job)
            return
        if job.kind == "workflow_bot_step":
            # bot_step 平台队列执行端（task-workflow-bots.md：bot_step 走平台
            # worker 队列）；同样不做 agent 路径前置检查。
            self._process_workflow_bot_step(job)
            return
        db = connect(self.settings.db_path)
        try:
            user_row = repo.get_user(db, job.user_id)
            if user_row is None:
                self.queue.fail(job, "用户不存在", retryable=False)
                return
            user = repo.user_public(user_row)
            conversation = repo.get_conversation(
                db, conversation_id=job.conversation_id, user_id=job.user_id
            )
            if conversation is None:
                self.queue.fail(job, "会话不存在", retryable=False)
                return
            kb = self._kb_for(user, conversation)
            if kb is None:
                self.queue.fail(job, "没有知识库访问权限", retryable=False)
                return
            imported_agent = None
            agent_id = str(job.payload.get("agent_id") or "")
            if agent_id:
                imported_agent = get_agent(db, agent_id, user)
                if imported_agent is None:
                    self.queue.fail(job, "Agent 不存在", retryable=False)
                    return
            mode = str(job.payload.get("mode") or "agent")
            bot_persona = ""
            bot_state: dict[str, Any] = {}
            bot_row: dict[str, Any] | None = None
            bot_id = str(job.payload.get("bot_id") or "")
            if bot_id:
                # Mirror the in-process bot handling (main.py): visibility +
                # persona-approval checks, SKILL.md merge, and an approved
                # server-directory script turned into a kind="bot" agent.
                bot_row = self.bots.get(bot_id)
                visible = self.bots.list_for(user) if bot_row is not None else []
                if bot_row is None or not any(
                    item["id"] == bot_id for item in visible
                ):
                    self.queue.fail(job, "bot 不存在或不属于你", retryable=False)
                    return
                if bot_row.get("status") != "active":
                    self.queue.fail(job, "bot 尚未被批准，暂不可用", retryable=False)
                    return
                bot_persona = str(bot_row.get("persona") or "")
                body = skill_body(bot_row.get("skill_md") or "")
                if body:
                    bot_persona = f"{bot_persona}\n\n{body}"
                bot_state = bot_row.get("state") or {}
                if mode == "agent":
                    if bot_row.get("script_path") and bot_row.get(
                        "script_status"
                    ) == "approved":
                        try:
                            script_content = self.scripts.read(
                                user, str(bot_row["script_path"])
                            )
                        except (ScriptError, OSError) as exc:
                            # OSError: the approved script file is gone from
                            # disk. Permanent, like a rejected path.
                            self.queue.fail(job, f"脚本不可用：{exc}", retryable=False)
                            return
                        script_name = Path(str(bot_row["script_path"])).name
                        imported_agent = ImportedAgent(
                            id=str(bot_row["id"]),
                            user_id=str(user["id"]),
                            name=str(bot_row.get("name") or ""),
                            description=str(bot_row.get("description") or ""),
                            markdown=bot_persona,
                            entrypoint=script_name,
                            runtime=runtime_for(script_name),
                            timeout=float(bot_row.get("timeout") or 10),
                            files=[{"name": script_name, "content": script_content}],
                            created_at=str(bot_row.get("created_at") or ""),
                            kind="bot",
                        )
                    else:
                        # Script not approved (or none) → persona chat only.
                        mode = "rag"
            history = repo.conversation_context(
                db, conversation_id=job.conversation_id, user_id=job.user_id, limit=40
            )
            question = str(job.payload.get("content") or "").strip()
            if not question:
                self.queue.fail(job, "消息为空", retryable=False)
                return

            resume = self.checkpoints.load(job.id)
            if resume is not None and str(resume.get("phase")) == PHASE_FINAL:
                # The run finished before the worker died; only the message
                # write / queue-complete is missing. Never re-run the agent.
                self._complete_from_checkpoint(
                    db,
                    job,
                    dict(resume.get("state") or {}),
                    kb=kb,
                    bot_row=bot_row,
                    question=question,
                )
                return

            def checkpoint_cb(phase: str, state: dict) -> None:
                try:
                    self.checkpoints.save(
                        job_id=job.id,
                        user_id=job.user_id,
                        conversation_id=job.conversation_id,
                        phase=phase,
                        state=state,
                    )
                except Exception:  # noqa: BLE001
                    LOG.warning(
                        "checkpoint save failed: job=%s phase=%s",
                        job.id,
                        phase,
                        exc_info=True,
                    )

            result = self.kernel.run(
                question=question,
                mode=mode,
                user=user,
                conversation=conversation,
                history=history,
                kb=kb,
                imported_agent=imported_agent,
                persona=bot_persona,
                bot_id=bot_id,
                bot_state=bot_state,
                checkpoint_cb=checkpoint_cb,
                resume=resume,
            )
            meta = result.message_meta()
            execution = (meta or {}).get("execution") or {}
            if execution.get("run_id"):
                record_run(
                    db,
                    run_id=execution["run_id"],
                    user_id=job.user_id,
                    agent_id=str(meta.get("agent_id") or ""),
                    agent_name=str(meta.get("agent_name") or ""),
                    execution=execution,
                )
            # Persist the finished answer BEFORE writing the message: if the
            # worker dies between here and queue.complete, the retry resumes
            # from final_done and only rewrites the message.
            self.checkpoints.save(
                job_id=job.id,
                user_id=job.user_id,
                conversation_id=job.conversation_id,
                phase=PHASE_FINAL,
                state=result_to_state(result),
            )
            message = self._write_assistant_message(db, job, result)
            self.queue.complete(
                job,
                {
                    "message_id": message["id"],
                    "content": result.answer,
                    "meta": meta,
                },
            )
            self.checkpoints.clear(job.id)
            if bot_row is not None:
                # Keep bot 现场 in sync for queued turns too (best-effort,
                # never raises; skipped for mock providers). Runs after
                # complete so the LLM call does not delay job completion; a
                # crash here only loses one refresh, which the next turn
                # rebuilds.
                self._refresh_bot_state(kb, bot_row, question, result.answer)
        except Exception as exc:  # noqa: BLE001
            LOG.exception("job failed: %s", job.id)
            self.queue.fail(job, f"{type(exc).__name__}: {exc}")
            if getattr(job, "status", "") == "failed":
                # Dead-lettered: no retry will resume from this checkpoint.
                self.checkpoints.clear(job.id)
        finally:
            db.close()

    def _process_workflow_run(self, job) -> None:
        """消费 workflow_run 任务：引擎 run 幂等（重投递/续跑安全，P9）。"""
        engine = self.workflow_engine
        if not engine.enabled:
            self.queue.fail(
                job, "工作流引擎未启用（workflow_engine_enabled 默认关闭，dark launch）",
                retryable=False,
            )
            return
        instance_id = str((job.payload or {}).get("instance_id") or "")
        if not instance_id:
            self.queue.fail(job, "workflow_run 任务缺少 instance_id", retryable=False)
            return
        try:
            summary = engine.run(instance_id)
        except WorkflowError as exc:
            # 引擎层校验/生命周期错误（实例不存在等）不可重试。
            self.queue.fail(job, f"工作流任务永久失败：{exc}", retryable=False)
            return
        self.queue.complete(
            job,
            {
                "instance_id": instance_id,
                "status": summary.get("status") or "",
                "suspend_reason": summary.get("suspend_reason") or "",
                "done_nodes": summary.get("done_nodes"),
                "total_nodes": summary.get("total_nodes"),
            },
        )

    def _process_workflow_bot_step(self, job) -> None:
        """消费 workflow_bot_step 任务：execute_bot_step 幂等（重投递安全，P9）。

        bot 已调、事件未写的崩溃窗口由任务重试重跑（LLM 调用无需确定性，
        journal 规则 4）；审批驳回/取消后晚到的任务发现终态实例直接完成。
        """
        engine = self.workflow_engine
        if not engine.enabled:
            self.queue.fail(
                job, "工作流引擎未启用（workflow_engine_enabled 默认关闭，dark launch）",
                retryable=False,
            )
            return
        payload = job.payload or {}
        instance_id = str(payload.get("instance_id") or "")
        node_id = str(payload.get("node_id") or "")
        input_hash = str(payload.get("input_hash") or "")
        missing = [
            name
            for name, value in (
                ("instance_id", instance_id),
                ("node_id", node_id),
                ("input_hash", input_hash),
            )
            if not value
        ]
        if missing:
            self.queue.fail(
                job, f"workflow_bot_step 任务缺少字段：{missing}", retryable=False
            )
            return
        try:
            summary = engine.execute_bot_step(instance_id, node_id, input_hash)
        except WorkflowError as exc:
            # 引擎层校验/生命周期错误（无派发事件、bot 不存在等）不可重试。
            self.queue.fail(job, f"工作流 bot 步任务永久失败：{exc}", retryable=False)
            return
        self.queue.complete(
            job,
            {
                "instance_id": instance_id,
                "node_id": node_id,
                "status": summary.get("status") or "",
                "suspend_reason": summary.get("suspend_reason") or "",
            },
        )

    def _write_assistant_message(self, db, job, result) -> dict:
        # Deterministic id derived from the job id makes the write idempotent:
        # a retry that already wrote the message finds it instead of duplicating.
        message_id = f"jobmsg-{job.id}"
        existing = repo.get_message(db, message_id)
        if existing is not None:
            return existing
        try:
            return repo.add_message(
                db,
                conversation_id=job.conversation_id,
                user_id=job.user_id,
                role="assistant",
                content=result.answer,
                citations=result.citations,
                meta=result.message_meta(),
                message_id=message_id,
            )
        except Exception as exc:  # noqa: BLE001
            if is_integrity_error(exc):
                # Lost a race against a concurrent lease retry; keep the
                # winner's message.
                existing = repo.get_message(db, message_id)
                if existing is not None:
                    return existing
            raise

    def _refresh_bot_state(self, kb, bot_row: dict[str, Any], question: str, answer: str) -> None:
        # Best-effort by contract: refresh_bot_state swallows its own errors.
        refresh_bot_state(self.bots, kb, bot_row, question=question, answer=answer)

    def _complete_from_checkpoint(
        self,
        db,
        job,
        state: dict,
        *,
        kb=None,
        bot_row: dict[str, Any] | None = None,
        question: str = "",
    ) -> None:
        result = result_from_state(state)
        meta = result.message_meta()
        execution = (meta or {}).get("execution") or {}
        if execution.get("run_id"):
            record_run(
                db,
                run_id=execution["run_id"],
                user_id=job.user_id,
                agent_id=str(meta.get("agent_id") or ""),
                agent_name=str(meta.get("agent_name") or ""),
                execution=execution,
            )
        message = self._write_assistant_message(db, job, result)
        self.queue.complete(
            job,
            {
                "message_id": message["id"],
                "content": result.answer,
                "meta": meta,
            },
        )
        self.checkpoints.clear(job.id)
        LOG.info("job %s resumed from final checkpoint", job.id)
        if bot_row is not None:
            # The crashed attempt never got to refresh the bot 现场; do it
            # now, after complete, same as the normal path.
            self._refresh_bot_state(kb, bot_row, question, result.answer)


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    settings = Settings.from_env()
    init_db(settings.db_path)
    url = (os.getenv("WEBCHAT_QUEUE_URL") or getattr(settings, "queue_url", "") or "").strip()
    if not url:
        print("WEBCHAT_QUEUE_URL is required", file=sys.stderr)
        return 2
    queue = RedisJobQueue(
        url,
        name=os.getenv("WEBCHAT_QUEUE_NAME", "webchat:jobs"),
        lease_seconds=int(os.getenv("WEBCHAT_JOB_LEASE_SECONDS", "600")),
    )
    worker = Worker(settings, queue)
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    worker_id = os.getenv("WEBCHAT_WORKER_ID") or f"{socket.gethostname()}:{os.getpid()}"
    LOG.info("worker started: %s", worker_id)
    while not _stop:
        job = queue.dequeue(timeout=5, worker_id=worker_id)
        if job is None:
            continue
        LOG.info("processing job %s attempt=%s", job.id, job.attempts)
        worker.process(job)
    queue.close()
    LOG.info("worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
