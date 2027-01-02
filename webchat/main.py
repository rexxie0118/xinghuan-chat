"""FastAPI application for 星环 Chat."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import re
import shutil
import sqlite3
import sys
import threading
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Literal
from urllib.parse import quote, urlparse

import httpx

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field

from . import repository as repo
from .agent import AgentRunner
from .artifacts import owns_run, record_run
from .object_store import build_artifact_store
from .agent_defs import (
    ImportedAgent,
    agent_detail,
    build_agent,
    delete_agent,
    get_agent,
    list_agents,
    save_agent,
    seed_department_agents,
)
from .github_importer import GitHubImportError, import_from_github
from .bots import (
    BotError,
    BotStore,
    VALID_SCOPES,
    skill_body,
    skill_meta,
    refresh_bot_state as bot_refresh_state,
)
from .bot_scripts import ScriptError, ScriptStore, runtime_for
from .app_settings import AppSettingsStore
from .selfiter_queue import enqueue as enqueue_selfiter_job
from .selfiter_queue import get_job as get_selfiter_job
from .selfiter_queue import list_jobs as list_selfiter_jobs
from .selfiter_queue import queue_root as selfiter_queue_root
from .jobs import RedisJobQueue, new_job
from .concurrency import ConcurrencyGate, QueueFullError, QueueTimeoutError
from .connectors import ConnectorError, ConnectorService, known_for, parse_spec, propose_with_llm
from .conversation_summaries import SummaryGenerator
from .config import Settings
from .db import connect, database_url, init_db, is_integrity_error
from .history_search import search_messages
from .memory_curator import MemoryCurator
from .memory_semantic import LLMSemanticJudge
from .ratelimit import SlidingWindowLimiter
from .observability import AuditLog, new_request_id, request_id_var, user_id_var
from .oidc import (
    OIDCClient,
    OIDCError,
    STATE_COOKIE,
    STATE_TTL_SECONDS,
    decode_state,
    encode_state,
    state_secret,
)
from .knowledge import KnowledgeRegistry, KnowledgeService, MultiKnowledgeService
from kb.ingest import SUPPORTED_SUFFIXES
from .sandbox import RunRequest, build_sandbox_runner
from .skill_router import SkillRouter, load_skill_candidates
from .sandbox.apple_runtime import AppleContainerRuntime, ContainerRuntimeError
from .sandbox.apple_pool import AppleContainerPool
from .sandbox.apple_network import network_policy
from .sandbox.docker_runtime import DockerContainerRuntime
from .container_workspaces import ContainerWorkspaceService, RuntimeReaper
from .pi_agent import PiAgentIdleReaper, PiAgentManager, check_pi_runtime_cli
from .pi_usage import PiUsageStore
from .tools import ToolError, build_tool_registry
from .websearch import register_web_tools
from .user_profile import UserProfiler
from .user_memory import MemoryConflict, UserMemoryService
from .runtime.cancel import ActiveRuns
from .runtime.failures import RunCancelled, classify_exception
from .runtime import AgentKernel
from .runtime.plugins import load_plugin_host
from .workflow import WorkflowDisabledError, WorkflowError, wire_workflow_engine
from .security import (
    COOKIE_NAME,
    hash_password,
    new_session_token,
    token_digest,
    verify_password,
)
from .util import expires_at, new_id

LOG = logging.getLogger("webchat")

APP_NAME = "星环 Chat"
DEMO_ACCOUNTS = [
    {"username": "demo", "password": "demo1234", "display_name": "演示用户", "department": "产品部"},
    {"username": "alice", "password": "alice1234", "display_name": "Alice", "department": "研发部"},
    {"username": "bob", "password": "bob1234", "display_name": "Bob", "department": "人事部"},
    {
        "username": "admin",
        "password": "admin1234",
        "display_name": "管理员",
        "department": "产品部",
        "role": "admin",
    },
]

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.\-\u4e00-\u9fff]{3,24}$")


# ------------------------------------------------------------------ models


class RegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=24)
    password: str = Field(min_length=6, max_length=128)
    display_name: str | None = Field(default=None, max_length=30)
    department: str | None = Field(default=None, max_length=30)


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class ConversationIn(BaseModel):
    mode: Literal["rag", "agent"] = "agent"
    kb: Literal["all"] | str | None = Field(default=None, max_length=40)


class ConversationPatch(BaseModel):
    title: str = Field(min_length=1, max_length=40)


class AgentFileIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    content: str = Field(default="")


class AgentIn(BaseModel):
    name: str | None = Field(default=None, max_length=60)
    description: str | None = Field(default=None, max_length=200)
    kind: Literal["agent", "skill"] = "agent"
    entrypoint: str | None = Field(default=None, max_length=200)
    markdown: str = Field(min_length=1)
    files: list[AgentFileIn] = Field(default_factory=list)


class ToolCallIn(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


class AgentTestIn(BaseModel):
    question: str = Field(default="测试执行：请输出 OK", min_length=1, max_length=2000)


class MemoryIn(BaseModel):
    kind: Literal["fact", "preference", "task"] = "fact"
    content: str = Field(min_length=1, max_length=300)
    subject: str = Field(default="", max_length=80)
    predicate: str = Field(default="", max_length=80)
    object_text: str = Field(default="", max_length=300)
    importance: float = Field(default=0.7, ge=0, le=1)
    confidence: float = Field(default=0.8, ge=0, le=1)
    scope: Literal["personal", "department", "org"] = "personal"
    scope_id: str = Field(default="", max_length=80)
    agent_id: str = Field(default="", max_length=80)


class ProfileOptIn(BaseModel):
    enabled: bool = False


class ConnectorIn(BaseModel):
    spec: dict[str, Any]


class ConnectorProposeIn(BaseModel):
    query: str = Field(min_length=1, max_length=800)


class ConnectorTestIn(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


class AdminUserPatch(BaseModel):
    role: Literal["admin", "manager", "member"] | None = None
    department: str | None = Field(default=None, max_length=40)


class JobIn(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    mode: Literal["rag", "agent"] = "agent"
    agent_id: str | None = Field(default=None, max_length=80)
    bot_id: str | None = Field(default=None, max_length=40)


class RuntimeRestoreIn(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=80)


class RuntimeEnsureIn(BaseModel):
    conversation_id: str | None = Field(default=None, max_length=80)


class AgentConfigIn(BaseModel):
    entrypoint: str | None = Field(default=None, max_length=200)
    runtime: Literal["python", "bash", "node"] | None = None
    timeout: float | None = Field(default=None, ge=1, le=15)
    enabled: bool | None = None


class SelfiterJobIn(BaseModel):
    title: str = Field(default="", max_length=80)
    instructions: str = Field(min_length=1, max_length=20000)
    backend: str = Field(default="", max_length=20)
    conversation_id: str = Field(default="", max_length=80)


class GitHubImportIn(BaseModel):
    url: str = Field(min_length=1, max_length=500)
    ref: str | None = Field(default=None, max_length=120)
    path: str | None = Field(default=None, max_length=300)
    entrypoint: str | None = Field(default=None, max_length=200)
    kind: Literal["agent", "skill"] | None = None
    name: str | None = Field(default=None, max_length=60)
    description: str | None = Field(default=None, max_length=200)


class MessageIn(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    mode: Literal["rag", "agent"] = "agent"
    agent_id: str | None = Field(default=None, max_length=40)
    bot_id: str | None = Field(default=None, max_length=40)
    live: bool = False


class BotIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    persona: str = Field(min_length=1, max_length=8000)
    description: str = Field(default="", max_length=2000)
    greeting: str = Field(default="", max_length=2000)
    scope: Literal["personal", "department", "org"] = "personal"
    script_path: str = Field(default="", max_length=300)
    skill_md: str = Field(default="", max_length=100_000)


class BotPatchIn(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    persona: str | None = Field(default=None, max_length=8000)
    description: str | None = Field(default=None, max_length=2000)
    greeting: str | None = Field(default=None, max_length=2000)
    script_path: str | None = Field(default=None, max_length=300)
    skill_md: str | None = Field(default=None, max_length=100_000)
    state: dict[str, Any] | None = None


class BotScriptIn(BaseModel):
    scope: Literal["personal", "department", "org"] = "personal"
    filename: str = Field(min_length=1, max_length=120)
    content: str = Field(default="", max_length=600_000)


class BotScriptTestIn(BaseModel):
    path: str = Field(min_length=1, max_length=300)
    question: str = Field(default="", max_length=2000)


class BotScriptsDirIn(BaseModel):
    path: str = Field(min_length=1, max_length=500)


class WorkflowCreateIn(BaseModel):
    dsl: dict[str, Any]
    description: str = ""
    scope: str = "personal"
    scope_id: str = ""
    eval_scenarios: list[dict[str, Any]] = Field(default_factory=list)


class WorkflowVersionIn(BaseModel):
    dsl: dict[str, Any]


class WorkflowInstanceIn(BaseModel):
    inputs: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str = Field(default="", max_length=200)
    conversation_id: str = ""


class WorkflowResumeIn(BaseModel):
    type: str = "retry"
    node_id: str = ""
    decision: str = ""
    reason: str = Field(default="", max_length=500)
    values: dict[str, Any] = Field(default_factory=dict)
    add_llm_calls: int = 0
    add_total_tokens: int = 0
    force_side_effect: bool = False


# -------------------------------------------------------------------- utils


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _chunks(text: str, size: int = 14) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


def _resolve_script_from_skill(
    user: dict[str, Any],
    scope: str,
    skill_md: str,
    form_script_path: str = "",
) -> tuple[str, str, float]:
    """SKILL.md frontmatter 覆盖脚本配置：entrypoint/runtime/timeout。

    entrypoint 若是裸文件名（无 /），按 scope 目录解析成完整相对路径：
    personal/<uid>/<名>、department/<部门>/<名>、org/<名>。
    """
    meta = skill_meta(skill_md)
    entrypoint = (meta.get("entrypoint") or "").strip()
    script_path = (form_script_path or "").strip()
    if entrypoint:
        if "/" in entrypoint:
            script_path = entrypoint
        else:
            if scope == "personal":
                prefix = f"personal/{user.get('id') or 'anonymous'}"
            elif scope == "department":
                prefix = f"department/{user.get('department') or '未分组'}"
            else:
                prefix = "org"
            script_path = f"{prefix}/{entrypoint}"
    runtime = (meta.get("runtime") or "").strip() or "python"
    try:
        timeout = float((meta.get("timeout") or "").strip() or 10)
    except ValueError:
        timeout = 10.0
    return script_path, runtime, timeout


def _client_ip(request: Request) -> str:
    client = request.client
    return client.host if client else "unknown"


def _set_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=max(1, settings.session_days) * 86400,
        httponly=True,
        samesite="lax",
        secure=settings.secure_cookie,
        path="/",
    )


def _new_session(conn: sqlite3.Connection, user_id: str, settings: Settings) -> str:
    token = new_session_token()
    repo.save_session(
        conn,
        user_id=user_id,
        token_hash=token_digest(token),
        expires=expires_at(settings.session_days),
    )
    return token


def _seed_demo_users(conn: sqlite3.Connection) -> None:
    for account in DEMO_ACCOUNTS:
        row = repo.find_user_by_username(conn, account["username"])
        if row is None:
            repo.create_user(
                conn,
                username=account["username"],
                display_name=account["display_name"],
                password_hash=hash_password(account["password"]),
                department=account["department"],
                role=str(account.get("role") or "member"),
            )
            LOG.info("Seeded demo user %s (%s)", account["username"], account["department"])
        else:
            if row["department"] != account["department"]:
                # Upgrade databases seeded before department support.
                repo.set_user_department(conn, row["id"], account["department"])
            if account.get("role") == "admin" and (
                "role" not in row.keys() or row["role"] != "admin"
            ):
                repo.update_user_role_department(
                    conn, row["id"], role="admin", department=account["department"]
                )


def _clean_username(value: str) -> str:
    username = (value or "").strip()
    if not USERNAME_RE.match(username):
        raise HTTPException(
            status_code=400,
            detail="用户名需为 3-24 位，只允许中英文、数字、下划线、点和短横线",
        )
    return username


# --------------------------------------------------------------------- app


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.ensure_dirs()
    init_db(settings.db_path)
    seed_conn = connect(settings.db_path)
    try:
        seed_department_agents(seed_conn)
    finally:
        seed_conn.close()

    registry = KnowledgeRegistry(settings)
    oidc_client = OIDCClient(settings)
    login_limiter = SlidingWindowLimiter(settings.login_rate_limit, settings.login_rate_window)
    register_limiter = SlidingWindowLimiter(
        settings.register_rate_limit, settings.register_rate_window
    )
    sandbox = build_sandbox_runner(settings)
    container_runtime = AppleContainerRuntime(settings)
    for _warning in check_pi_runtime_cli(settings):
        LOG.warning(_warning)
    # F821 fix: constructed here (not below) so the apple branch can share the
    # same instance; constructor only stores fields, order is otherwise a no-op.
    workspace_service = ContainerWorkspaceService(settings, container_runtime)
    pi_runtime_kind = str(settings.pi_container_runtime).lower()
    pi_container_runtime = None
    pi_workspace_service = None
    if pi_runtime_kind == "docker":
        pi_container_runtime = DockerContainerRuntime(settings)
        pi_workspace_service = ContainerWorkspaceService(settings, pi_container_runtime)
    elif pi_runtime_kind == "apple":
        pi_container_runtime = container_runtime
        pi_workspace_service = workspace_service
    container_pool = None
    if settings.sandbox.startswith("apple") and settings.apple_pool_enabled:
        container_pool = AppleContainerPool(settings, container_runtime)
    active_runs = ActiveRuns()
    gate = ConcurrencyGate(
        max_concurrent=settings.max_concurrent_runs,
        max_per_user=settings.max_user_runs,
        max_queue=settings.max_queue,
        queue_timeout=settings.queue_timeout,
        run_timeout=settings.run_timeout,
    )
    audit = AuditLog(settings.db_path)
    tools = build_tool_registry(settings, audit=audit)

    def summary_chat() -> Any:
        """Cheap chat provider for the L1 conversation directory (lazy, optional)."""
        try:
            infos = registry.infos
            if not infos:
                return None
            service = registry.get(infos[0].id)
            return getattr(getattr(service, "provider", None), "chat", None)
        except Exception as exc:  # noqa: BLE001 - summaries are optional
            LOG.warning("summary chat provider unavailable: %s", exc)
            return None

    profile_chat = summary_chat()
    profile_model = str(
        getattr(profile_chat, "chat_model", "") or getattr(profile_chat, "model", "") or ""
    )

    def refresh_conversation_summary(user_id: str, conversation_id: str) -> None:
        """Lazy L1 directory refresh after a chat run: never raises."""
        chat = summary_chat()
        if chat is None or not conversation_id:
            return
        sdb = connect(settings.db_path)
        try:
            generator = SummaryGenerator(sdb, chat)
            generator.mark_stale(conversation_id)
            if generator.is_fresh(conversation_id):
                return
            messages = repo.list_messages(
                sdb, conversation_id=conversation_id, user_id=user_id
            )
            generator.maybe_generate(conversation_id, messages)
        except Exception as exc:  # noqa: BLE001 - never break the chat flow
            LOG.warning("conversation summary failed: %s", exc)
        finally:
            sdb.close()

    def build_memory_curator() -> MemoryCurator | None:
        """Lazy cursor for background memory curation (optional, never raises).

        Called from a worker thread after the chat done event, so both
        ``memory_store`` and ``semantic_judge`` are already bound by then.
        """
        chat = summary_chat()
        if chat is None:
            return None
        try:
            return MemoryCurator(
                settings,
                memory_store,
                chat,
                semantic_judge=semantic_judge,
                audit=audit,
            )
        except Exception as exc:  # noqa: BLE001 - curation is optional
            LOG.warning("memory curator unavailable: %s", exc)
            return None

    def curate_after_done(
        user_id: str,
        conversation_id: str,
        pending_preferences: list[dict[str, Any]] | None = None,
    ) -> None:
        """Lazy background memory curation after a chat run: never raises."""
        if not conversation_id:
            return
        curator = build_memory_curator()
        if curator is None:
            return
        cdb = connect(settings.db_path)
        try:
            messages = repo.list_messages(
                cdb, conversation_id=conversation_id, user_id=user_id
            )
        except Exception as exc:  # noqa: BLE001 - never break the chat flow
            LOG.warning("memory curator load failed: %s", exc)
            return
        finally:
            cdb.close()
        try:
            report = curator.curate_conversation(
                conversation_id,
                messages,
                user_id=user_id,
                pending_preferences=pending_preferences,
            )
            if report.status not in {"unchanged", "empty"}:
                LOG.info(
                    "memory curator %s for %s: %s",
                    report.status,
                    conversation_id,
                    report.summary,
                )
        except Exception as exc:  # noqa: BLE001 - curator is soft by contract
            LOG.warning("memory curator hook failed: %s", exc)

    def schedule_memory_curation(
        user_id: str,
        conversation_id: str,
        pending_preferences: list[dict[str, Any]] | None = None,
    ) -> None:
        """Fire-and-forget curation on the running loop (done event hook)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no loop (sync callers / tests): skip silently
            return
        try:
            loop.create_task(
                asyncio.to_thread(
                    curate_after_done, user_id, conversation_id, pending_preferences
                )
            )
        except Exception as exc:  # noqa: BLE001 - scheduling is optional
            LOG.warning("memory curator schedule failed: %s", exc)

    def refresh_bot_state(
        service: Any,
        bot: dict[str, Any],
        *,
        question: str,
        answer: str,
    ) -> None:
        """Best-effort: refresh a bot's persistent 现场 state after a turn."""
        bot_refresh_state(bot_store, service, bot, question=question, answer=answer)

    register_web_tools(tools, settings)
    connector_service = ConnectorService(settings, tools)
    try:
        connector_service.load_approved()
    except Exception as exc:  # noqa: BLE001
        LOG.warning("connector load failed: %s", exc)
    semantic_judge = None
    if settings.memory_semantic in {"llm", "on", "true", "1"}:
        judge_service = registry.get(registry.infos[0].id)
        if judge_service is not None:
            semantic_judge = LLMSemanticJudge(judge_service.provider.chat)
            LOG.info("semantic memory merge enabled (LLM judge)")
    memory_store = UserMemoryService(settings.db_path, semantic_judge=semantic_judge)
    app_settings = AppSettingsStore(settings.db_path)
    bot_store = BotStore(settings.db_path)
    script_store = ScriptStore(
        settings.bot_scripts_dir or settings.data_dir / "bot_scripts", app_settings
    )
    user_profiler = UserProfiler(
        settings.db_path,
        memory_service=memory_store,
        chat=profile_chat,
        model=profile_model,
    )
    pi_usage_store = PiUsageStore(settings.db_path)
    pi_agent_manager = PiAgentManager(
        settings,
        workspace_service=pi_workspace_service,
        runtime=pi_container_runtime,
        usage_store=pi_usage_store,
        audit=audit,
    )
    skill_router = SkillRouter(settings)
    try:
        kb_infos = registry.infos
        warm_service = registry.get(kb_infos[0].id) if kb_infos else None
        warm_embedder = getattr(getattr(warm_service, "provider", None), "embedder", None)
        if warm_embedder is not None:
            warm_db = connect(settings.db_path)
            try:
                warm_candidates = load_skill_candidates(
                    warm_db,
                    None,
                    registry_db_path=settings.db_path,
                )
            finally:
                warm_db.close()
            warmed = skill_router.warm(warm_candidates, warm_embedder)
            LOG.info("Skill router warmed %d description vectors", warmed)
    except Exception as exc:  # noqa: BLE001 - vector warming is optional
        LOG.warning("Skill router warming skipped: %s", type(exc).__name__)
    runner = AgentRunner(
        settings,
        sandbox,
        tools,
        memory_store=memory_store,
        pi_agent_manager=pi_agent_manager,
        audit=audit,
        skill_router=skill_router,
    )
    kernel = AgentKernel(settings, runner)
    plugin_host = load_plugin_host(
        settings, kernel, tools, services={"tools": tools}
    )
    plugin_host.load_builtins()
    runner.attach_plugin_host(plugin_host)
    job_queue = None
    if settings.queue_url:
        job_queue = RedisJobQueue(settings.queue_url, name=settings.queue_name)

    def _workflow_queue_dispatcher(kind: str, payload: dict[str, Any]) -> None:
        """引擎队列派发 seam（web 进程形态）：workflow_run / workflow_bot_step。

        实际执行只发生在 worker 进程（web 进程仅在无队列时内联跑引擎，那时
        dispatcher 不注入）；有队列时 web 进程的引擎环不会运行，此处只是接线
        对齐（worker 侧同参同行为）。
        """
        if job_queue is None:
            return
        job_queue.enqueue(
            new_job(
                str(payload.get("user_id") or ""),
                str(payload.get("conversation_id") or ""),
                kind=kind,
                payload=payload,
            )
        )

    # Workflow engine（阶段一接线）：web 进程与 worker 同工厂同参；引擎门禁
    # （workflow_engine_enabled 默认 false）在引擎内兜底，未启用时 API 入口
    # 全部 403（dark launch，主聊天流程零变化）。
    workflow_engine = wire_workflow_engine(
        settings,
        kb_cfg_service=(registry.get(registry.infos[0].id) if registry.infos else None),
        kb_registry=registry,
        kernel=kernel,
        bots=BotStore(settings.db_path),
        tools=tools,
        sandbox=sandbox,
        bot_step_dispatcher=_workflow_queue_dispatcher if job_queue is not None else None,
    )

    conn = connect(settings.db_path)
    try:
        if settings.seed_demo_users:
            _seed_demo_users(conn)
        if settings.bootstrap_admin:
            admin = repo.find_user_by_username(conn, settings.bootstrap_admin)
            if admin is not None:
                repo.update_user_role_department(
                    conn,
                    admin["id"],
                    role="admin",
                    department=admin["department"],
                )
        repo.purge_expired_sessions(conn)
    finally:
        conn.close()

    async def memory_consolidation_loop(stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=max(60, settings.memory_consolidate_interval))
            except asyncio.TimeoutError:
                pass
            if stop.is_set():
                break
            try:
                result = await asyncio.to_thread(
                    memory_store.consolidate_all,
                    expire_days=settings.memory_consolidate_expire_days,
                )
                audit.record(
                    event_type="memory_consolidate_job",
                    component="memory",
                    action="scheduled",
                    status="ok",
                    metadata=result,
                )
                LOG.info("memory consolidation job: %s", result)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("memory consolidation job failed: %s", exc)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        LOG.info("星环 Chat ready at %s", settings.db_path)
        reaper_task = None
        reaper_stop = None
        pi_reaper_task = None
        pi_reaper_stop = None
        memory_stop = asyncio.Event()
        memory_task = asyncio.create_task(memory_consolidation_loop(memory_stop))
        if container_pool is not None:
            try:
                container_pool.warm(settings.apple_pool_min)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("Apple pool warm failed: %s", exc)
        if settings.sandbox.startswith("apple") and settings.runtime_idle_enabled:
            reaper_stop = asyncio.Event()
            reaper = RuntimeReaper(
                workspace_service,
                interval_seconds=settings.runtime_reap_interval,
                stop_after_seconds=settings.runtime_idle_stop_seconds,
                delete_after_seconds=settings.runtime_idle_delete_seconds,
                purge_after_seconds=settings.runtime_idle_purge_seconds,
            )
            reaper_task = asyncio.create_task(reaper.run(reaper_stop))
            LOG.info(
                "runtime reaper started: stop=%ss delete=%ss purge=%ss",
                settings.runtime_idle_stop_seconds,
                settings.runtime_idle_delete_seconds,
                settings.runtime_idle_purge_seconds,
            )
        if settings.pi_agent_enabled:
            pi_reaper_stop = asyncio.Event()
            pi_reaper = PiAgentIdleReaper(
                pi_agent_manager,
                interval_seconds=settings.runtime_reap_interval,
            )
            pi_reaper_task = asyncio.create_task(pi_reaper.run(pi_reaper_stop))
            LOG.info(
                "pi agent idle reaper started: close=%ss",
                settings.pi_agent_idle_close_seconds,
            )
        try:
            yield
        finally:
            if reaper_stop is not None:
                reaper_stop.set()
            if pi_reaper_stop is not None:
                pi_reaper_stop.set()
            memory_stop.set()
            if memory_task is not None:
                memory_task.cancel()
                try:
                    await memory_task
                except (asyncio.CancelledError, Exception):
                    pass
            if reaper_task is not None:
                reaper_task.cancel()
                try:
                    await reaper_task
                except (asyncio.CancelledError, Exception):
                    pass
            if pi_reaper_task is not None:
                pi_reaper_task.cancel()
                try:
                    await pi_reaper_task
                except (asyncio.CancelledError, Exception):
                    pass
            pi_agent_manager.close()
            tools.close()
            oidc_client.close()
            if container_pool is not None:
                container_pool.close()

    app = FastAPI(
        title=APP_NAME,
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
    )
    app.state.settings = settings
    app.state.audit = audit
    app.state.registry = registry
    app.state.kb = registry.get(registry.infos[0].id)
    app.state.sandbox = sandbox
    app.state.container_runtime = container_runtime
    app.state.pi_container_runtime = pi_container_runtime
    app.state.container_pool = container_pool
    app.state.workspace_service = workspace_service
    app.state.pi_workspace_service = pi_workspace_service
    app.state.pi_agent_manager = pi_agent_manager
    app.state.active_runs = active_runs
    app.state.gate = gate
    app.state.user_memory = memory_store
    app.state.bots = bot_store
    app.state.bot_scripts = script_store
    app.state.app_settings = app_settings
    app.state.user_profiler = user_profiler
    app.state.pi_usage_store = pi_usage_store
    app.state.runner = runner
    app.state.kernel = kernel
    app.state.workflow_engine = workflow_engine
    app.state.tools = tools
    app.state.connector_service = connector_service
    app.state.plugin_host = plugin_host
    app.state.job_queue = job_queue

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.method in {"POST", "PATCH", "DELETE", "PUT"}:
            origin = request.headers.get("origin")
            if origin:
                host = request.headers.get("host", "")
                if urlparse(origin).netloc != host:
                    return JSONResponse({"detail": "跨站请求已拒绝"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Strict-Transport-Security"] = "max-age=15552000; includeSubDomains"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self'; "
            "connect-src 'self'; font-src 'self' data:; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'"
        )
        return response

    # ------------------------------------------------------------ auth deps

    def current_user(request: Request) -> dict[str, Any]:
        token = request.cookies.get(COOKIE_NAME)
        if not token:
            raise HTTPException(status_code=401, detail="请先登录")
        db = connect(settings.db_path)
        try:
            user = repo.session_user(db, token_digest(token))
        finally:
            db.close()
        if user is None:
            raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
        request.state.user_id = user["id"]
        user_id_var.set(user["id"])
        return user

    User = Depends(current_user)

    def resolve_kb(user: dict[str, Any], kb_id: str | None = None) -> KnowledgeService:
        allowed = registry.for_user(user)
        if not allowed:
            raise HTTPException(status_code=403, detail="当前账号还没有可访问的知识库")
        if kb_id == "all":
            return MultiKnowledgeService(settings, allowed)
        if not kb_id:
            return allowed[0]
        for kb_service in allowed:
            if kb_service.info.id == kb_id:
                return kb_service
        raise HTTPException(status_code=403, detail="没有这个知识库的访问权限")

    def memory_payload(user: dict[str, Any]) -> list[dict[str, Any]]:
        memories = memory_store.list(user["id"], user=user)
        ids = [m.get("source_conversation_id") for m in memories if m.get("source_conversation_id")]
        titles: dict[str, str] = {}
        if ids:
            db = connect(settings.db_path)
            try:
                marks = ",".join("?" for _ in ids)
                rows = db.execute(
                    f"SELECT id, title FROM conversations WHERE user_id=? AND id IN ({marks}) AND status = 'active'",
                    (user["id"], *ids),
                ).fetchall()
                titles = {row["id"]: row["title"] for row in rows}
            finally:
                db.close()
        for memory in memories:
            source = memory.get("source_conversation_id") or ""
            memory["source_conversation_title"] = titles.get(source, "")
        return memories

    def maybe_refresh_profile(user_id: str) -> None:
        """Lazy profile refresh once at least five active memories exist.

        Runs in the background so a memory save (or any other caller) is never
        blocked by the profile-summary LLM call; all failures stay soft.
        """
        def _refresh() -> None:
            try:
                if memory_store.stats(user_id).get("active", 0) >= 5:
                    user_profiler.get(user_id, refresh_if_due=True)
            except Exception as exc:  # noqa: BLE001 - profile is optional
                LOG.warning("lazy profile refresh failed: %s", exc)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # sync caller (threadpool endpoint or tests)
            threading.Thread(target=_refresh, daemon=True).start()
            return
        try:
            loop.create_task(asyncio.to_thread(_refresh))
        except Exception as exc:  # noqa: BLE001 - schedule failure is soft
            LOG.warning("profile refresh schedule failed: %s", exc)

    # ---------------------------------------------------------------- meta

    @app.get("/api/meta")
    def meta() -> dict[str, Any]:
        default_service = registry.get(registry.infos[0].id)
        return {
            "name": APP_NAME,
            "version": "0.1.0",
            "sso": {"enabled": oidc_client.enabled},
            "mini_agent": {
                "enabled": settings.mini_agent_enabled,
                "max_steps": settings.mini_agent_max_steps,
                "max_total_tokens": settings.mini_agent_max_total_tokens,
            },
            "selfiter": {
                "backend": settings.selfiter_backend,
                "max_total_tokens": settings.selfiter_max_total_tokens,
            },
            "workflow": {
                # dark launch 开关镜像（前端据此显隐工作流入口）：双门禁
                # settings.workflow_engine_enabled AND kb.config workflow.enabled。
                "enabled": workflow_engine.enabled,
            },
            "pi_agent": pi_agent_manager.status(),
            "agent_enabled": settings.agent_enabled,
            "agent_engine": "external" if settings.agent_enabled else "local",
            "sandbox": settings.sandbox,
            "database": "postgresql" if database_url().startswith(("postgres://", "postgresql://")) else "sqlite",
            "apple_network": {
                "configured": settings.apple_container_network,
                "effective": network_policy(settings.apple_container_network)[0] or "default",
                "isolated": network_policy(settings.apple_container_network)[1],
            },
            "departments": registry.departments,
            "default_department": registry.default_department,
            "knowledge_bases": registry.catalog_public(),
            "tools": tools.summary(),
            "plugins": plugin_host.summary(),
            "concurrency": gate.metrics().public(),
            "queue": {
                "enabled": job_queue is not None,
                "name": settings.queue_name,
                **((job_queue.metrics() if hasattr(job_queue, "metrics") else {}) or {}),
            },
            "apple_pool": container_pool.status() if container_pool is not None else {"enabled": False},
            "kb": {
                "provider": default_service.provider.kind,
                "chat_model": getattr(
                    default_service.provider.chat,
                    "chat_model",
                    getattr(default_service.provider.chat, "model", "unknown"),
                ),
                "warning": default_service.warning,
                "corpus": default_service.corpus,
            },
            "demo_accounts": DEMO_ACCOUNTS if settings.seed_demo_users else [],
        }

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "knowledge_bases": {
                svc.info.id: svc.corpus for svc in registry.all()
            },
            "agent": "external" if settings.agent_enabled else "local",
            "sandbox": settings.sandbox,
            "database": "postgresql" if database_url().startswith(("postgres://", "postgresql://")) else "sqlite",
            "apple_network": {
                "configured": settings.apple_container_network,
                "effective": network_policy(settings.apple_container_network)[0] or "default",
                "isolated": network_policy(settings.apple_container_network)[1],
            },
        }

    # ---------------------------------------------------------------- auth

    @app.post("/api/auth/register")
    def register(payload: RegisterIn, request: Request, response: Response) -> dict[str, Any]:
        ip_key = _client_ip(request)
        if register_limiter.blocked(ip_key):
            audit.record(
                event_type="auth",
                component="auth",
                action="register",
                status="blocked",
                metadata={"reason": "rate_limited", "retry_after": register_limiter.blocked_for(ip_key)},
            )
            raise HTTPException(
                status_code=429,
                detail=f"注册尝试过于频繁，请 {register_limiter.blocked_for(ip_key)} 秒后再试",
            )
        register_limiter.record(ip_key)
        username = _clean_username(payload.username)
        display_name = (payload.display_name or username).strip()[:30] or username
        department = (payload.department or registry.default_department).strip()
        if department not in registry.departments:
            raise HTTPException(status_code=400, detail="请选择有效的部门")
        db = connect(settings.db_path)
        try:
            if repo.find_user_by_username(db, username) is not None:
                raise HTTPException(status_code=409, detail="这个用户名已被占用")
            try:
                user = repo.create_user(
                    db,
                    username=username,
                    display_name=display_name,
                    password_hash=hash_password(payload.password),
                    department=department,
                )
            except Exception as exc:  # unique violation across SQLite/Postgres
                if not is_integrity_error(exc):
                    raise
                raise HTTPException(status_code=409, detail="这个用户名已被占用") from exc
            token = _new_session(db, user["id"], settings)
        finally:
            db.close()
        _set_cookie(response, token, settings)
        return {"user": user}

    @app.post("/api/auth/login")
    def login(payload: LoginIn, request: Request, response: Response) -> dict[str, Any]:
        attempt_key = f"{_client_ip(request)}:{payload.username.strip().lower()}"
        if login_limiter.blocked(attempt_key):
            retry_after = login_limiter.blocked_for(attempt_key)
            audit.record(
                event_type="auth",
                component="auth",
                action="login",
                status="blocked",
                metadata={"reason": "rate_limited", "retry_after": retry_after},
            )
            raise HTTPException(
                status_code=429,
                detail=f"尝试过于频繁，请 {retry_after} 秒后再试",
            )
        db = connect(settings.db_path)
        try:
            row = repo.find_user_by_username(db, payload.username.strip())
            if row is None or not verify_password(payload.password, row["password_hash"]):
                login_limiter.record(attempt_key)
                audit.record(
                    event_type="auth",
                    component="auth",
                    action="login",
                    status="error",
                    failure_class="invalid_credentials",
                metadata={"failures": login_limiter.count(attempt_key)},
                )
                raise HTTPException(status_code=401, detail="用户名或密码不正确")
            login_limiter.reset(attempt_key)
            user = repo.user_public(row)
            token = _new_session(db, user["id"], settings)
        finally:
            db.close()
        _set_cookie(response, token, settings)
        return {"user": user}

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response) -> dict[str, Any]:
        token = request.cookies.get(COOKIE_NAME)
        if token:
            db = connect(settings.db_path)
            try:
                repo.delete_session(db, token_digest(token))
            finally:
                db.close()
        response.delete_cookie(COOKIE_NAME, path="/")
        return {"ok": True}

    @app.get("/api/auth/me")
    def me(user: dict[str, Any] = User) -> dict[str, Any]:
        return {"user": user}

    # ------------------------------------------------------------- oidc sso

    def _oidc_redirect_uri(request: Request) -> str:
        if settings.oidc_redirect_uri:
            return settings.oidc_redirect_uri
        return str(request.base_url).rstrip("/") + "/api/auth/oidc/callback"

    @app.get("/api/auth/oidc/login")
    def oidc_login(request: Request) -> Any:
        if not oidc_client.enabled:
            raise HTTPException(status_code=404, detail="SSO 未启用")
        redirect_uri = _oidc_redirect_uri(request)
        try:
            auth = oidc_client.begin(redirect_uri)
        except OIDCError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        payload = {
            "state": auth.state,
            "nonce": auth.nonce,
            "verifier": auth.code_verifier,
            "redirect_uri": redirect_uri,
            "exp": time.time() + STATE_TTL_SECONDS,
        }
        response = RedirectResponse(auth.location, status_code=302)
        response.set_cookie(
            STATE_COOKIE,
            encode_state(payload, state_secret(settings)),
            max_age=STATE_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=settings.secure_cookie,
            path="/",
        )
        audit.record(
            event_type="auth",
            component="auth",
            action="oidc_login",
            metadata={"issuer": settings.oidc_issuer},
        )
        return response

    @app.get("/api/auth/oidc/callback")
    def oidc_callback(
        request: Request,
        code: str = Query(default=""),
        state: str = Query(default=""),
    ) -> Any:
        if not oidc_client.enabled:
            raise HTTPException(status_code=404, detail="SSO 未启用")
        payload = decode_state(request.cookies.get(STATE_COOKIE), state_secret(settings))
        if payload is None:
            raise HTTPException(status_code=400, detail="SSO 状态已过期，请重新登录")
        if not state or payload.get("state") != state:
            raise HTTPException(status_code=400, detail="SSO state 不匹配")
        if not code:
            raise HTTPException(status_code=400, detail="IdP 没有返回授权码")
        try:
            tokens = oidc_client.exchange(
                code=code,
                redirect_uri=str(payload["redirect_uri"]),
                code_verifier=str(payload["verifier"]),
            )
            claims = oidc_client.verify_id_token(
                str(tokens.get("id_token") or ""),
                nonce=str(payload["nonce"]),
            )
        except OIDCError as exc:
            audit.record(
                event_type="auth",
                component="auth",
                action="oidc_callback",
                status="error",
                failure_class="oidc",
                metadata={"detail": str(exc)},
            )
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        db = connect(settings.db_path)
        try:
            user = oidc_client.upsert_user(
                db,
                claims=claims,
                allowed_departments=registry.departments,
            )
            token = _new_session(db, user["id"], settings)
        finally:
            db.close()
        response = RedirectResponse("/", status_code=302)
        _set_cookie(response, token, settings)
        response.delete_cookie(STATE_COOKIE, path="/")
        audit.record(
            event_type="auth",
            component="auth",
            action="oidc_callback",
            status="ok",
            user_id=user["id"],
            metadata={"username": user["username"]},
        )
        return response

    # ------------------------------------------------------ knowledge bases

    @app.get("/api/kbs")
    def knowledge_bases(user: dict[str, Any] = User) -> dict[str, Any]:
        allowed = registry.for_user(user)
        default = allowed[0] if allowed else None
        return {
            "knowledge_bases": registry.catalog(user),
            "default": default.info.id if default else None,
            "departments": registry.departments,
        }

    def can_write_memory_scope(user: dict[str, Any], scope: str, scope_id: str) -> bool:
        role = str(user.get("role") or "member")
        if scope == "personal":
            return True
        if scope == "org":
            return True
        return role == "admin" or scope_id == str(user.get("department") or "")

    @app.get("/api/memories")
    def list_memories(user: dict[str, Any] = User) -> dict[str, Any]:
        return {
            "memories": memory_payload(user),
            "stats": memory_store.stats(user["id"], user=user),
        }

    @app.post("/api/memories")
    def add_memory(payload: MemoryIn, user: dict[str, Any] = User) -> dict[str, Any]:
        scope_id = payload.scope_id or (str(user.get("department") or "") if payload.scope == "department" else "org")
        if not can_write_memory_scope(user, payload.scope, scope_id):
            raise HTTPException(status_code=403, detail="没有写入该范围记忆的权限")
        try:
            result = memory_store.remember(
                user["id"],
                kind=payload.kind,
                content=payload.content,
                subject=payload.subject,
                predicate=payload.predicate,
                object_text=payload.object_text,
                importance=payload.importance,
                confidence=payload.confidence,
                scope=payload.scope,
                scope_id=scope_id,
                agent_id=payload.agent_id,
                source_uri="manual",
                evidence_snippet=payload.content,
            )
            audit.record(
                event_type="memory_write",
                component="memory",
                action=payload.scope,
                status="ok",
                metadata={
                    "op": "create" if result.get("status") in {"created", "superseded"} else "noop",
                    "result": result.get("status"),
                    "memory_id": result.get("id", ""),
                    "snapshot": result.get("snapshot"),
                    "superseded_snapshots": result.get("superseded_snapshots") or [],
                },
                user_id=user["id"],
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        maybe_refresh_profile(user["id"])
        return {
            "memory": result,
            "memories": memory_payload(user),
            "stats": memory_store.stats(user["id"], user=user),
        }

    @app.post("/api/memories/consolidate")
    def consolidate_memories(
        expire_days: int = Query(default=0, ge=0, le=3650),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        result = memory_store.consolidate(user["id"], expire_days=expire_days)
        return {
            "result": result,
            "memories": memory_payload(user),
            "stats": memory_store.stats(user["id"], user=user),
        }

    @app.get("/api/team/memories")
    def team_memories(
        scope: str = Query(default="", max_length=20),
        status: str = Query(default="", max_length=20),
        agent_id: str = Query(default="", max_length=80),
        limit: int = Query(default=100, ge=1, le=300),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        if user.get("role") not in {"admin", "manager"}:
            raise HTTPException(status_code=403, detail="需要团队管理权限")
        rows = memory_store.team(
            user=user, scope=scope, status=status, agent_id=agent_id, limit=limit
        )
        counts: dict[str, int] = {}
        for row in rows:
            key = f"{row.get('scope', '')}:{row.get('status', '')}"
            counts[key] = counts.get(key, 0) + 1
        return {"memories": rows, "counts": counts}

    @app.get("/api/memories/graph")
    def memory_graph(
        as_of: str = Query(default="", max_length=40),
        query: str = Query(default="", max_length=200),
        agent_id: str = Query(default="", max_length=80),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        return memory_store.temporal_graph(
            user["id"], user=user, agent_id=agent_id, as_of=as_of, query=query
        )

    def can_access_memory_file(snapshot: dict[str, Any], user: dict[str, Any]) -> bool:
        role = str(user.get("role") or "member")
        scope = str(snapshot.get("scope") or "personal")
        if scope == "personal":
            return snapshot.get("user_id") == user["id"]
        if scope == "org":
            return role == "admin"
        return role == "admin" or (
            role == "manager" and snapshot.get("scope_id") == str(user.get("department") or "")
        )

    @app.get("/api/memories/{memory_id}/attachments")
    def memory_attachments(memory_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        snapshot = memory_store.snapshot(memory_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="记忆不存在")
        if not can_access_memory_file(snapshot, user):
            raise HTTPException(status_code=403, detail="没有访问权限")
        items = memory_store.attachments(memory_id)
        for item in items:
            item.pop("path", None)
            item["url"] = f"/api/memories/attachments/{item['id']}/file"
        return {"attachments": items}

    @app.post("/api/memories/{memory_id}/attachments")
    async def upload_memory_attachment(
        memory_id: str,
        file: UploadFile = File(...),
        caption: str = Form(default=""),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        snapshot = memory_store.snapshot(memory_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="记忆不存在")
        if not can_access_memory_file(snapshot, user):
            raise HTTPException(status_code=403, detail="没有写入权限")
        mime = str(file.content_type or "application/octet-stream")
        if not (mime.startswith(("image/", "audio/", "video/")) or mime == "application/pdf"):
            raise HTTPException(status_code=400, detail="仅支持图片/音频/视频/PDF")
        payload = await file.read(15 * 1024 * 1024 + 1)
        if len(payload) > 15 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="附件超过 15MB")
        if not payload:
            raise HTTPException(status_code=400, detail="附件为空")
        suffix = Path(file.filename or "").suffix.lower()[:12] or ".bin"
        media_dir = settings.data_dir / "memory_media"
        media_dir.mkdir(parents=True, exist_ok=True)
        target = media_dir / f"{new_id('media')}{suffix}"
        target.write_bytes(payload)
        kind = "image" if mime.startswith("image/") else "audio" if mime.startswith("audio/") else "video" if mime.startswith("video/") else "document"
        attachment = memory_store.add_attachment(
            memory_id,
            user_id=user["id"],
            kind=kind,
            filename=Path(file.filename or target.name).name[:200],
            mime=mime,
            path=str(target),
            caption=caption,
        )
        attachment.pop("path", None)
        attachment["url"] = f"/api/memories/attachments/{attachment['id']}/file"
        return {"attachment": attachment}

    @app.get("/api/memories/attachments/{attachment_id}/file")
    def memory_attachment_file(attachment_id: str, user: dict[str, Any] = User):
        attachment = memory_store.get_attachment(attachment_id)
        if attachment is None:
            raise HTTPException(status_code=404, detail="附件不存在")
        snapshot = memory_store.snapshot(attachment["memory_id"])
        if snapshot is None or not can_access_memory_file(snapshot, user):
            raise HTTPException(status_code=403, detail="没有访问权限")
        path = Path(attachment["path"])
        if not path.is_file():
            raise HTTPException(status_code=404, detail="附件文件已丢失")
        return FileResponse(path, media_type=attachment.get("mime") or "application/octet-stream", filename=attachment["filename"])

    @app.get("/api/memories/pending")
    def pending_memories(user: dict[str, Any] = User) -> dict[str, Any]:
        return {"memories": memory_store.pending(user=user), "can_approve": user.get("role") in {"admin", "manager"}}

    @app.post("/api/memories/{memory_id}/approve")
    def approve_memory(memory_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        try:
            result = memory_store.approve(memory_id, approver=user["id"], user=user)
        except MemoryConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=403, detail="没有审批权限或状态不允许")
        audit.record(
            event_type="memory_approve",
            component="memory",
            action="approve",
            status="ok",
            metadata={"op": "approve", "previous_status": "pending", "snapshot": result},
            user_id=user["id"],
        )
        return {"memory": result, "stats": memory_store.stats(user["id"], user=user)}

    @app.post("/api/memories/{memory_id}/reject")
    def reject_memory(memory_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        result = memory_store.reject(memory_id, approver=user["id"], user=user)
        if result is None:
            raise HTTPException(status_code=403, detail="没有审批权限或状态不允许")
        audit.record(
            event_type="memory_reject",
            component="memory",
            action="reject",
            status="ok",
            metadata={"op": "reject", "previous_status": "pending", "snapshot": result},
            user_id=user["id"],
        )
        return {"memory": result, "stats": memory_store.stats(user["id"], user=user)}

    @app.get("/api/profile")
    def get_profile(user: dict[str, Any] = User) -> dict[str, Any]:
        # There is deliberately no user_id parameter: even an admin can only
        # request the profile bound to their own authenticated account.
        return user_profiler.payload(user["id"], refresh_if_due=True)

    @app.post("/api/profile/refresh")
    def refresh_profile(user: dict[str, Any] = User) -> dict[str, Any]:
        result = user_profiler.refresh(user["id"])
        if result is None:
            raise HTTPException(status_code=503, detail="画像刷新暂时不可用")
        return user_profiler.payload(user["id"])

    @app.post("/api/profile/behavior-opt-in")
    def set_profile_behavior_opt_in(
        payload: ProfileOptIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        user_profiler.set_behavior_opt_in(user["id"], payload.enabled)
        if not payload.enabled:
            if user_profiler.refresh(user["id"]) is None:
                user_profiler.invalidate(user["id"])
        return user_profiler.payload(user["id"])

    @app.delete("/api/profile/memory/{memory_id}")
    def delete_profile_memory(memory_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        snapshot = user_profiler.delete_memory(user["id"], memory_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="记忆不存在")
        refreshed = user_profiler.refresh(user["id"])
        if refreshed is None:
            user_profiler.invalidate(user["id"])
        audit.record(
            event_type="memory_delete",
            component="profile",
            action="forget",
            status="ok",
            metadata={"op": "delete", "memory_id": memory_id, "snapshot": snapshot},
            user_id=user["id"],
        )
        return user_profiler.payload(user["id"])

    @app.delete("/api/memories/{memory_id}")
    def delete_memory(memory_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        snapshot = memory_store.snapshot(memory_id)
        if snapshot is None or not memory_store.forget(user["id"], memory_id, user=user):
            raise HTTPException(status_code=404, detail="记忆不存在")
        if user_profiler.refresh(user["id"]) is None:
            user_profiler.invalidate(user["id"])
        audit.record(
            event_type="memory_delete",
            component="memory",
            action="forget",
            status="ok",
            metadata={"op": "delete", "memory_id": memory_id, "snapshot": snapshot},
            user_id=user["id"],
        )
        return {"ok": True}

    @app.post("/api/jobs/agent/{conversation_id}")
    def enqueue_agent_job_for_conversation(
        conversation_id: str, payload: JobIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        if job_queue is None:
            raise HTTPException(
                status_code=503,
                detail="Worker 队列未启用；请配置 WEBCHAT_QUEUE_URL",
            )
        content = payload.content.strip()
        if not content:
            raise HTTPException(status_code=400, detail="消息不能为空")
        # Backpressure: the queue must not grow unboundedly when every worker
        # is busy; fail fast with 429 like the in-process gate does.
        ready = 0
        try:
            ready = int(job_queue.metrics().get("ready", 0))
        except Exception:  # noqa: BLE001
            # Fail-open on purpose: backpressure is only a soft guard, and
            # availability outranks overload protection here. The hard limit
            # is the workers' consumption rate, so a missing or broken metrics
            # call must not turn into a chat outage.
            LOG.warning(
                "queue metrics unavailable; enqueue backpressure skipped",
                exc_info=True,
            )
        if ready > settings.max_queue:
            raise HTTPException(
                status_code=429,
                detail="队列已满，请稍后重试",
            )
        db = connect(settings.db_path)
        try:
            conversation = repo.get_conversation(
                db, conversation_id=conversation_id, user_id=user["id"]
            )
            if conversation is None:
                raise HTTPException(status_code=404, detail="会话不存在")
            service = resolve_kb(user, conversation["kb_id"])
            imported_agent = None
            if payload.agent_id and payload.mode == "agent":
                imported_agent = get_agent(db, payload.agent_id, user)
                if imported_agent is None:
                    raise HTTPException(status_code=404, detail="Agent 不存在或不属于你")
            user_message = repo.add_message(
                db,
                conversation_id=conversation_id,
                user_id=user["id"],
                role="user",
                content=content,
                meta={"mode": payload.mode, "agent_id": payload.agent_id, "queued": True},
            )
            repo.auto_title_if_needed(
                db,
                conversation_id=conversation_id,
                user_id=user["id"],
                first_user_text=content,
            )
        finally:
            db.close()
        job = new_job(
            user["id"],
            conversation_id,
            kind="agent_run",
            payload={
                "content": content,
                "mode": payload.mode,
                "agent_id": payload.agent_id or "",
                "bot_id": payload.bot_id or "",
                "user_message_id": user_message["id"],
                "kb_id": service.info.id,
            },
        )
        job_queue.enqueue(job)
        return {"job": job.public(), "user_message": user_message}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        if job_queue is None:
            raise HTTPException(status_code=503, detail="Worker 队列未启用")
        job = job_queue.get(job_id)
        if job is None or job.user_id != user["id"]:
            raise HTTPException(status_code=404, detail="任务不存在")
        return {"job": job.public()}

    @app.get("/api/containers/pool")
    def container_pool_status(user: dict[str, Any] = User) -> dict[str, Any]:
        if container_pool is None:
            return {"enabled": False}
        return container_pool.status()

    @app.get("/api/connectors/catalog")
    def connector_catalog(user: dict[str, Any] = User) -> dict[str, Any]:
        from .connectors import KNOWN_CONNECTORS
        return {"connectors": KNOWN_CONNECTORS}

    @app.get("/api/connectors")
    def list_connectors(user: dict[str, Any] = User) -> dict[str, Any]:
        return {"connectors": connector_service.store.list(user["id"])}

    @app.post("/api/connectors/propose")
    def propose_connector(
        payload: ConnectorProposeIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        known = known_for(payload.query)
        if known:
            return {"source": "known", "specs": known}
        default_service = registry.get(registry.infos[0].id)
        try:
            spec = propose_with_llm(default_service.provider.chat, payload.query)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"模型生成连接器失败：{exc}") from exc
        return {"source": "llm", "spec": spec}

    @app.post("/api/connectors")
    def create_connector(payload: ConnectorIn, user: dict[str, Any] = User) -> dict[str, Any]:
        try:
            spec = parse_spec(payload.spec)
            connector = connector_service.store.create(user["id"], spec, source="draft")
        except ConnectorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"connector": connector}

    @app.post("/api/connectors/{connector_id}/test")
    def test_connector(
        connector_id: str,
        payload: ConnectorTestIn,
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        connector = connector_service.store.get(connector_id)
        if connector is None or connector["user_id"] != user["id"]:
            raise HTTPException(status_code=404, detail="连接器不存在")
        try:
            spec = parse_spec(connector["spec"])
            result = connector_service.executor.execute(spec, payload.arguments)
        except (ConnectorError, httpx.HTTPError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"result": result}

    @app.post("/api/connectors/{connector_id}/approve")
    def approve_connector(
        connector_id: str, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        connector = connector_service.store.get(connector_id)
        if connector is None or connector["user_id"] != user["id"]:
            raise HTTPException(status_code=404, detail="连接器不存在")
        try:
            spec = parse_spec(connector["spec"])
            connector_service.register(spec)
        except ConnectorError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        updated = connector_service.store.approve(connector_id, user["id"])
        return {"connector": updated, "tool": spec.tool_name}

    @app.post("/api/connectors/{connector_id}/reject")
    def reject_connector(
        connector_id: str, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        connector = connector_service.store.get(connector_id)
        if connector is None or connector["user_id"] != user["id"]:
            raise HTTPException(status_code=404, detail="连接器不存在")
        return {"connector": connector_service.store.reject(connector_id, user["id"])}

    # --------------------------------------------------------------- bots

    @app.get("/api/bots")
    def list_bots(user: dict[str, Any] = User) -> dict[str, Any]:
        return {"bots": bot_store.list_for(user)}

    @app.post("/api/bots")
    def create_bot(payload: BotIn, user: dict[str, Any] = User) -> dict[str, Any]:
        script_path, runtime, timeout = _resolve_script_from_skill(
            user, payload.scope, payload.skill_md, payload.script_path
        )
        if script_path:
            try:
                script_store.resolve(user, script_path)
            except ScriptError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            bot = bot_store.create(
                user,
                name=payload.name,
                persona=payload.persona,
                description=payload.description,
                greeting=payload.greeting,
                scope=payload.scope,
                script_path=script_path,
                runtime=runtime,
                timeout=timeout,
                skill_md=payload.skill_md,
            )
        except (BotError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"bot": bot}

    @app.get("/api/bots/{bot_id}")
    def get_bot(bot_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        bot = bot_store.get(bot_id)
        if bot is None:
            raise HTTPException(status_code=404, detail="bot 不存在")
        visible = bot_store.list_for(user)
        if not any(item["id"] == bot_id for item in visible):
            raise HTTPException(status_code=404, detail="bot 不存在或不属于你")
        return {"bot": bot}

    @app.patch("/api/bots/{bot_id}")
    def update_bot(
        bot_id: str, payload: BotPatchIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        existing = bot_store.get(bot_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="bot 不存在")
        changes = {
            key: value
            for key, value in {
                "name": payload.name,
                "persona": payload.persona,
                "description": payload.description,
                "greeting": payload.greeting,
                "script_path": payload.script_path.strip() if payload.script_path is not None else None,
                "skill_md": payload.skill_md,
            }.items()
            if value is not None
        }
        if "skill_md" in changes:
            script_path, runtime, timeout = _resolve_script_from_skill(
                user, existing["scope"], changes["skill_md"],
                changes.get("script_path", existing["script_path"]),
            )
            changes["script_path"] = script_path
            changes["runtime"] = runtime
            changes["timeout"] = timeout
        if changes.get("script_path"):
            try:
                script_store.resolve(user, changes["script_path"])
            except ScriptError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            bot = bot_store.update(bot_id, user, **changes)
            if payload.state is not None:
                bot_store.set_state(bot_id, payload.state)
                bot = bot_store.get(bot_id) or bot
        except (BotError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"bot": bot}

    @app.delete("/api/bots/{bot_id}")
    def delete_bot(bot_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        try:
            deleted = bot_store.delete(bot_id, user)
        except BotError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail="bot 不存在")
        return {"ok": True}

    @app.post("/api/bots/{bot_id}/approve")
    def approve_bot(bot_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        try:
            bot = bot_store.approve(bot_id, user)
        except BotError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {"bot": bot}

    @app.post("/api/bots/{bot_id}/reject")
    def reject_bot(bot_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        try:
            bot = bot_store.reject(bot_id, user)
        except BotError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {"bot": bot}

    @app.post("/api/bots/{bot_id}/scripts/approve")
    def approve_bot_scripts(bot_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        try:
            bot = bot_store.approve_scripts(bot_id, user)
        except BotError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {"bot": bot}

    @app.post("/api/bots/{bot_id}/scripts/reject")
    def reject_bot_scripts(bot_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        try:
            bot = bot_store.reject_scripts(bot_id, user)
        except BotError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {"bot": bot}

    # ------------------------------------------------------- bot scripts

    @app.get("/api/bot-scripts")
    def list_bot_scripts(user: dict[str, Any] = User) -> dict[str, Any]:
        return {"scripts": script_store.list_scripts(user)}

    @app.post("/api/bot-scripts")
    def upload_bot_script(payload: BotScriptIn, user: dict[str, Any] = User) -> dict[str, Any]:
        try:
            script = script_store.upload(
                user, scope=payload.scope, filename=payload.filename, content=payload.content
            )
        except ScriptError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"script": script}

    @app.delete("/api/bot-scripts/{path:path}")
    def delete_bot_script(path: str, user: dict[str, Any] = User) -> dict[str, Any]:
        try:
            script_store.delete(user, path)
        except ScriptError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True}

    @app.post("/api/bot-scripts/test")
    def test_bot_script(
        payload: BotScriptTestIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        try:
            full = script_store.resolve(user, payload.path)
            content = full.read_text(encoding="utf-8")
        except (ScriptError, OSError) as exc:
            raise HTTPException(status_code=400, detail=f"读取脚本失败：{exc}") from exc
        name = Path(payload.path).name
        runtime = runtime_for(name)
        question = payload.question or "测试输入"
        try:
            execution = sandbox.run(
                RunRequest(
                    run_id=new_id("test"),
                    files=[{"name": name, "content": content}],
                    entrypoint=name,
                    runtime=runtime,
                    timeout=10,
                    question=question,
                    context={"hits": [], "graph": {}, "query": question},
                    agent_name=name,
                    agent_description="脚本测试",
                    agent_markdown="",
                    allow_exec=settings.allow_script_exec,
                )
            ).to_dict()
        except Exception as exc:  # noqa: BLE001 - surface a readable test error
            raise HTTPException(status_code=400, detail=f"脚本执行失败：{exc}") from exc
        return {"test": execution}

    @app.get("/api/admin/bot-scripts-dir")
    def get_bot_scripts_dir(user: dict[str, Any] = User) -> dict[str, Any]:
        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="需要管理员权限")
        return {
            "dir": str(script_store.root()),
            "readonly": script_store.is_readonly(),
            "default": str(settings.bot_scripts_dir or settings.data_dir / "bot_scripts"),
        }

    @app.patch("/api/admin/bot-scripts-dir")
    def set_bot_scripts_dir(
        payload: BotScriptsDirIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="需要管理员权限")
        path = Path(payload.path.strip()).expanduser()
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"无法创建目录：{exc}") from exc
        app_settings.set("bot_scripts_dir", str(path), updated_by=str(user.get("id") or ""))
        return {"dir": str(path), "readonly": script_store.is_readonly()}

    @app.get("/api/audit")
    def audit_events(
        limit: int = Query(default=50, ge=1, le=200),
        event_type: str = Query(default="", max_length=60),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        return {
            "events": audit.query(
                user_id=user["id"], limit=limit, event_type=event_type
            )
        }

    @app.post("/api/audit/{event_id}/undo")
    def undo_audit_event(event_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        event = audit.get(event_id, user_id=user["id"])
        if event is None:
            raise HTTPException(status_code=404, detail="审计事件不存在")
        if event.get("component") != "memory":
            raise HTTPException(status_code=400, detail="该审计事件不可撤销")
        result = memory_store.undo_event(event.get("metadata") or {})
        if result is None:
            raise HTTPException(status_code=400, detail="该事件没有可回滚快照")
        audit.record(
            event_type="memory_rollback",
            component="memory",
            action="undo",
            status="ok",
            metadata={"source_event": event_id, **result},
            user_id=user["id"],
        )
        return {"ok": True, "result": result, "stats": memory_store.stats(user["id"], user=user)}

    @app.get("/api/metrics")
    def metrics(user: dict[str, Any] = User) -> dict[str, Any]:
        return audit.metrics(user_id=user["id"])

    def require_admin(user: dict[str, Any]) -> None:
        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="需要管理员权限")

    @app.get("/api/admin/users")
    def admin_users(user: dict[str, Any] = User) -> dict[str, Any]:
        require_admin(user)
        db = connect(settings.db_path)
        try:
            rows = db.execute("SELECT * FROM users ORDER BY department, username").fetchall()
            return {"users": [repo.user_public(row) for row in rows]}
        finally:
            db.close()

    @app.get("/api/admin/pi/usage")
    def admin_pi_usage(
        window_seconds: int = Query(default=86400, ge=60, le=2592000),
        limit: int = Query(default=100, ge=1, le=500),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        require_admin(user)
        return {
            "settings": pi_agent_manager.status(),
            "window_seconds": window_seconds,
            "users": pi_usage_store.summary_by_user(window_seconds=window_seconds),
            "recent": pi_usage_store.recent(limit=limit),
        }

    @app.get("/api/pi/usage")
    def pi_usage_current(
        window_seconds: int = Query(default=86400, ge=60, le=2592000),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        return {
            "summary": pi_usage_store.summary(
                user["id"], window_seconds=window_seconds
            ),
            "limits": {
                "window_seconds": settings.pi_agent_quota_window_seconds,
                "max_total_tokens": settings.pi_agent_max_total_tokens_per_window,
                "max_cost_total_cny": settings.pi_agent_max_cost_per_window_cny,
            },
            "recent": pi_usage_store.recent(user["id"], limit=50),
        }

    @app.post("/api/selfiter/jobs")
    def selfiter_create_job(
        payload: SelfiterJobIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        require_admin(user)
        job = enqueue_selfiter_job(
            selfiter_queue_root(settings),
            title=payload.title,
            instructions=payload.instructions,
            created_by=str(user.get("id") or ""),
            conversation_id=payload.conversation_id,
            backend=payload.backend
            or str(getattr(settings, "selfiter_backend", "mini") or "mini"),
        )
        return {"job": job}

    @app.get("/api/selfiter/jobs")
    def selfiter_list_jobs(
        limit: int = Query(default=30, ge=1, le=200), user: dict[str, Any] = User
    ) -> dict[str, Any]:
        require_admin(user)
        return {"jobs": list_selfiter_jobs(selfiter_queue_root(settings), limit=limit)}

    @app.get("/api/selfiter/jobs/{job_id}")
    def selfiter_get_job(job_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        require_admin(user)
        job = get_selfiter_job(selfiter_queue_root(settings), job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="自我迭代任务不存在")
        return {"job": job}

    @app.patch("/api/admin/users/{user_id}")
    def admin_patch_user(
        user_id: str, payload: AdminUserPatch, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        require_admin(user)
        if payload.department and payload.department not in registry.departments:
            raise HTTPException(status_code=400, detail="部门不存在")
        db = connect(settings.db_path)
        try:
            target = repo.get_user(db, user_id)
            if target is None:
                raise HTTPException(status_code=404, detail="用户不存在")
            repo.update_user_role_department(
                db,
                user_id,
                role=payload.role or (target["role"] if "role" in target.keys() else "member"),
                department=payload.department
                or (target["department"] if "department" in target.keys() else "产品部"),
            )
            return {"user": repo.user_public(repo.get_user(db, user_id))}
        finally:
            db.close()

    # ------------------------------------------------------------- runtimes

    @app.get("/api/runtimes/me")
    def my_runtime(user: dict[str, Any] = User) -> dict[str, Any]:
        return {"mapping": workspace_service.get(user["id"])}

    @app.post("/api/runtimes/me/ensure")
    def ensure_my_runtime(
        payload: RuntimeEnsureIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        try:
            if payload.conversation_id:
                db = connect(settings.db_path)
                try:
                    conversation = repo.get_conversation(
                        db,
                        conversation_id=payload.conversation_id,
                        user_id=user["id"],
                    )
                finally:
                    db.close()
                if conversation is None:
                    raise HTTPException(status_code=404, detail="会话不存在")
                mapping = workspace_service.ensure_workspace(
                    user["id"], payload.conversation_id
                )
            else:
                mapping = workspace_service.ensure_user(user["id"])
        except ContainerRuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"mapping": mapping, "state": workspace_service.get(user["id"])}

    @app.post("/api/runtimes/me/restore")
    def restore_my_runtime(
        payload: RuntimeRestoreIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        db = connect(settings.db_path)
        try:
            conversation = repo.get_conversation(
                db, conversation_id=payload.conversation_id, user_id=user["id"]
            )
        finally:
            db.close()
        if conversation is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        try:
            restored = workspace_service.restore(user["id"], payload.conversation_id)
        except ContainerRuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return restored

    @app.post("/api/runtimes/me/stop")
    def stop_my_runtime(user: dict[str, Any] = User) -> dict[str, Any]:
        try:
            mapping = workspace_service.stop(user["id"])
        except ContainerRuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"mapping": mapping}

    @app.delete("/api/runtimes/me")
    def delete_my_runtime(
        delete_volume: bool = Query(default=False), user: dict[str, Any] = User
    ) -> dict[str, Any]:
        try:
            workspace_service.delete(user["id"], delete_volume=delete_volume)
        except ContainerRuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"ok": True}

    @app.get("/api/plugins")
    def list_plugins(user: dict[str, Any] = User) -> dict[str, Any]:
        return plugin_host.summary()

    # --------------------------------------------------------------- tools

    @app.get("/api/tools")
    def list_tools(user: dict[str, Any] = User) -> dict[str, Any]:
        return tools.summary()

    @app.post("/api/tools/{name:path}/call")
    def call_tool(
        name: str, payload: ToolCallIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        try:
            result = tools.call(name, payload.arguments)
        except ToolError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"result": result.public()}

    # -------------------------------------------------------------- agents

    @app.get("/api/agents")
    def agents(user: dict[str, Any] = User) -> dict[str, Any]:
        db = connect(settings.db_path)
        try:
            return {"agents": list_agents(db, user)}
        finally:
            db.close()

    @app.post("/api/agents")
    def create_agent(payload: AgentIn, user: dict[str, Any] = User) -> dict[str, Any]:
        try:
            record = build_agent(
                user_id=user["id"],
                markdown=payload.markdown,
                files=[{"name": f.name, "content": f.content} for f in payload.files],
                name=payload.name,
                description=payload.description,
                kind=payload.kind,
                entrypoint_override=payload.entrypoint,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        db = connect(settings.db_path)
        try:
            return {"agent": save_agent(db, record)}
        finally:
            db.close()

    @app.post("/api/agents/import/github")
    def import_agent_from_github(
        payload: GitHubImportIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        try:
            imported = import_from_github(
                payload.url,
                ref=payload.ref,
                path=payload.path,
                entrypoint=payload.entrypoint,
            )
        except GitHubImportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            record = build_agent(
                user_id=user["id"],
                markdown=imported.markdown,
                files=imported.files,
                name=payload.name or imported.name,
                description=payload.description or imported.description,
                kind=payload.kind or imported.kind,
                source_url=imported.source_url,
                source_ref=imported.source_ref,
                source_path=imported.source_path,
                entrypoint_override=payload.entrypoint or imported.entrypoint,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        db = connect(settings.db_path)
        try:
            return {"agent": save_agent(db, record)}
        finally:
            db.close()

    @app.get("/api/agent-runs/{run_id}/artifacts/{name:path}")
    def download_agent_artifact(
        run_id: str, name: str, user: dict[str, Any] = User
    ) -> FileResponse:
        db = connect(settings.db_path)
        try:
            if not owns_run(db, run_id, user["id"]):
                raise HTTPException(status_code=404, detail="产物不存在")
        finally:
            db.close()
        path = build_artifact_store(settings).path_for(run_id, name)
        if path is None:
            raise HTTPException(status_code=404, detail="产物不存在")
        return FileResponse(
            path,
            media_type="application/octet-stream",
            filename=name.rsplit("/", 1)[-1],
        )

    @app.patch("/api/agents/{agent_id}")
    def update_agent_config(
        agent_id: str, payload: AgentConfigIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        from .agent_defs import RUNTIME_BY_EXT, _clean_relpath, row_to_agent

        db = connect(settings.db_path)
        try:
            dept_row = db.execute(
                "SELECT * FROM department_agents WHERE id=?", (agent_id,)
            ).fetchone()
            if dept_row is not None and (
                user.get("role") == "admin"
                or dept_row["department"] == user.get("department")
            ):
                agent = ImportedAgent(
                    id=dept_row["id"],
                    user_id=f"department:{dept_row['department']}",
                    name=dept_row["name"],
                    description=dept_row["description"],
                    markdown=dept_row["markdown"],
                    entrypoint=dept_row["entrypoint"],
                    runtime=dept_row["runtime"],
                    timeout=float(dept_row["timeout"]),
                    files=[],
                    created_at=dept_row["created_at"],
                    kind=dept_row["kind"],
                )
            else:
                agent = get_agent(db, agent_id, user)
            if agent is None:
                raise HTTPException(status_code=404, detail="Agent 不存在")
            if payload.enabled is not None:
                if not agent.user_id.startswith("department:"):
                    raise HTTPException(
                        status_code=400,
                        detail="个人 Agent 没有 enabled 状态；可删除或改用部门 Skill",
                    )
                if user.get("role") != "admin":
                    raise HTTPException(status_code=403, detail="部门 Skill 启停仅限管理员")
                department = agent.user_id.split(":", 1)[1]
                with db:
                    db.execute(
                        "UPDATE department_agents SET enabled=? WHERE id=? AND department=?",
                        (1 if payload.enabled else 0, agent_id, department),
                    )
                row = db.execute(
                    "SELECT * FROM department_agents WHERE id=?", (agent_id,)
                ).fetchone()
                item = {
                    "id": row["id"],
                    "name": row["name"],
                    "description": row["description"],
                    "entrypoint": row["entrypoint"],
                    "runtime": row["runtime"],
                    "timeout": float(row["timeout"]),
                    "files": [],
                    "created_at": row["created_at"],
                    "kind": row["kind"],
                    "pipeline": False,
                    "enabled": bool(row["enabled"]),
                    "scope": "department",
                    "department": row["department"],
                }
                return {"agent": item}
            if payload.entrypoint is None:
                entrypoint = agent.entrypoint
            else:
                raw = payload.entrypoint.strip().replace("\\", "/")
                if not raw:
                    entrypoint = ""
                else:
                    try:
                        entrypoint = _clean_relpath(raw, executable=True)
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail=str(exc)) from exc
                    if entrypoint not in {f["name"] for f in agent.files}:
                        raise HTTPException(status_code=400, detail="入口脚本不在该 Agent 的文件中")
            runtime = payload.runtime or (
                RUNTIME_BY_EXT.get(Path(entrypoint).suffix.lower(), agent.runtime)
                if entrypoint
                else agent.runtime
            )
            if runtime not in {"python", "bash", "node"}:
                raise HTTPException(status_code=400, detail="runtime 只能是 python / bash / node")
            timeout = payload.timeout if payload.timeout is not None else agent.timeout
            with db:
                db.execute(
                    "UPDATE agents SET entrypoint=?, runtime=?, timeout=? WHERE id=? AND user_id=?",
                    (entrypoint, runtime, float(timeout), agent_id, user["id"]),
                )
            row = db.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
            return {"agent": row_to_agent(row).public()}
        finally:
            db.close()

    @app.post("/api/agents/{agent_id}/test")
    def test_agent(
        agent_id: str, payload: AgentTestIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        db = connect(settings.db_path)
        try:
            agent = get_agent(db, agent_id, user)
            if agent is None:
                raise HTTPException(status_code=404, detail="Agent 不存在")
        finally:
            db.close()

        checks: list[dict[str, Any]] = []
        if not agent.entrypoint:
            checks = [
                {"id": "entrypoint", "label": "入口脚本", "ok": False, "detail": "未配置 entrypoint"},
                {
                    "id": "runtime",
                    "label": "本地命令",
                    "ok": False,
                    "detail": "Prompt Skill 不执行本地命令，需要真实 LLM",
                },
                {"id": "run", "label": "执行", "ok": False, "detail": "未执行"},
                {"id": "output", "label": "输出", "ok": False, "detail": "无 stdout"},
                {"id": "artifacts", "label": "产物下载", "ok": False, "detail": "无产物"},
            ]
            return {
                "status": "prompt",
                "agent": agent.public(),
                "checks": checks,
                "answer": "这是一个 Prompt Skill，没有入口脚本；请在 Agent 模式中使用，或先配置 entrypoint。",
                "trace": [],
                "execution": None,
                "artifacts": [],
            }

        command_ok = True
        command_detail = ""
        if agent.runtime == "python":
            command_detail = sys.executable
            command_ok = bool(sys.executable)
        elif agent.runtime == "bash":
            command_detail = "/bin/bash"
            command_ok = Path("/bin/bash").exists()
        else:
            node = shutil.which("node")
            command_detail = node or "node"
            command_ok = bool(node)
        checks.append(
            {"id": "entrypoint", "label": "入口脚本", "ok": True, "detail": agent.entrypoint}
        )
        checks.append(
            {"id": "runtime", "label": "本地命令", "ok": command_ok, "detail": command_detail}
        )
        if not settings.allow_script_exec:
            checks += [
                {"id": "run", "label": "执行", "ok": False, "detail": "服务端禁用了脚本执行"},
                {"id": "output", "label": "输出", "ok": False, "detail": "未执行"},
                {"id": "artifacts", "label": "产物下载", "ok": False, "detail": "无产物"},
            ]
            return {
                "status": "disabled",
                "agent": agent.public(),
                "checks": checks,
                "answer": "服务端已禁用脚本执行（WEBCHAT_ALLOW_SCRIPT_EXEC=0）。",
                "trace": [],
                "execution": None,
                "artifacts": [],
            }
        if not command_ok:
            checks += [
                {"id": "run", "label": "执行", "ok": False, "detail": "runtime 不可用"},
                {"id": "output", "label": "输出", "ok": False, "detail": "未执行"},
                {"id": "artifacts", "label": "产物下载", "ok": False, "detail": "无产物"},
            ]
            return {
                "status": "runtime_missing",
                "agent": agent.public(),
                "checks": checks,
                "answer": "当前环境缺少该 runtime 命令，无法执行。",
                "trace": [],
                "execution": None,
                "artifacts": [],
            }

        service = resolve_kb(user)
        conversation = {"id": "test", "kb_id": service.info.id, "mode": "agent"}
        try:
            result = runner.run(
                question=payload.question,
                mode="agent",
                user=user,
                conversation=conversation,
                history=[],
                kb=service,
                imported_agent=agent,
            )
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "error",
                "agent": agent.public(),
                "checks": checks
                + [
                    {"id": "run", "label": "执行", "ok": False, "detail": type(exc).__name__},
                    {"id": "output", "label": "输出", "ok": False, "detail": "异常"},
                    {"id": "artifacts", "label": "产物下载", "ok": False, "detail": "无产物"},
                ],
                "answer": f"测试异常：{type(exc).__name__}: {exc}",
                "trace": [],
                "execution": None,
                "artifacts": [],
            }

        execution = (result.meta or {}).get("execution") or {}
        run_id = execution.get("run_id")
        artifacts = execution.get("artifacts") or []
        if run_id:
            wdb = connect(settings.db_path)
            try:
                record_run(
                    wdb,
                    run_id=run_id,
                    user_id=user["id"],
                    agent_id=agent.id,
                    agent_name=agent.name,
                    execution=execution,
                )
            finally:
                wdb.close()
        for artifact in artifacts:
            name = artifact.get("name", "")
            artifact["url"] = (
                f"/api/agent-runs/{run_id}/artifacts/"
                + "/".join(quote(str(part)) for part in name.split("/"))
            )
        ran = bool(execution.get("ran"))
        exit_code = execution.get("exit_code")
        ok = ran and exit_code in (0, None)
        checks.append(
            {
                "id": "run",
                "label": "执行",
                "ok": ok,
                "detail": f"exit={exit_code}" if ran else execution.get("reason", "未执行"),
            }
        )
        checks.append(
            {
                "id": "output",
                "label": "输出",
                "ok": bool((execution.get("stdout") or "").strip()),
                "detail": f"{len(execution.get('stdout') or '')} 字符",
            }
        )
        checks.append(
            {
                "id": "artifacts",
                "label": "产物下载",
                "ok": bool(artifacts),
                "detail": f"{len(artifacts)} 个文件" if artifacts else "无产物",
            }
        )
        return {
            "status": "ok" if ok else "failed",
            "agent": agent.public(),
            "checks": checks,
            "answer": result.answer,
            "trace": result.trace,
            "execution": execution,
            "artifacts": artifacts,
        }

    @app.get("/api/agents/{agent_id}")
    def get_agent_definition(
        agent_id: str, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        db = connect(settings.db_path)
        try:
            data = agent_detail(db, agent_id, user)
            if data is None:
                raise HTTPException(status_code=404, detail="Agent 不存在")
            return {"agent": data}
        finally:
            db.close()

    @app.delete("/api/agents/{agent_id}")
    def remove_agent(agent_id: str, user: dict[str, Any] = User) -> dict[str, Any]:
        db = connect(settings.db_path)
        try:
            if not delete_agent(db, agent_id, user["id"]):
                raise HTTPException(status_code=404, detail="Agent 不存在")
            return {"ok": True}
        finally:
            db.close()

    # ------------------------------------------------------- conversations

    @app.get("/api/conversations")
    def conversations(
        kb: str = Query(default="", max_length=40),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        service = resolve_kb(user, kb)
        db = connect(settings.db_path)
        try:
            return {
                "knowledge_base": service.info.id,
                "conversations": repo.list_conversations(
                    db, user["id"], kb_id=service.info.id
                ),
            }
        finally:
            db.close()

    @app.post("/api/conversations")
    def new_conversation(
        payload: ConversationIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        service = resolve_kb(user, payload.kb)
        db = connect(settings.db_path)
        try:
            return {
                "conversation": repo.create_conversation(
                    db,
                    user_id=user["id"],
                    mode=payload.mode,
                    kb_id=service.info.id,
                )
            }
        finally:
            db.close()

    @app.get("/api/conversations/{conversation_id}")
    def get_conversation(
        conversation_id: str, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        db = connect(settings.db_path)
        try:
            conversation = repo.get_conversation(
                db, conversation_id=conversation_id, user_id=user["id"]
            )
            if conversation is None:
                raise HTTPException(status_code=404, detail="会话不存在")
            # A conversation belongs to exactly one KB; access can change with
            # department, so re-check it on every load.
            resolve_kb(user, conversation["kb_id"])
            messages = repo.list_messages(
                db, conversation_id=conversation_id, user_id=user["id"]
            )
            return {"conversation": conversation, "messages": messages}
        finally:
            db.close()

    @app.patch("/api/conversations/{conversation_id}")
    def patch_conversation(
        conversation_id: str, payload: ConversationPatch, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        title = " ".join(payload.title.split()).strip()
        if not title:
            raise HTTPException(status_code=400, detail="标题不能为空")
        db = connect(settings.db_path)
        try:
            ok = repo.rename_conversation(
                db, conversation_id=conversation_id, user_id=user["id"], title=title[:40]
            )
            if not ok:
                raise HTTPException(status_code=404, detail="会话不存在")
            conversation = repo.get_conversation(
                db, conversation_id=conversation_id, user_id=user["id"]
            )
            return {"conversation": conversation}
        finally:
            db.close()

    @app.delete("/api/conversations/{conversation_id}")
    def remove_conversation(
        conversation_id: str, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        db = connect(settings.db_path)
        try:
            if not repo.delete_conversation(
                db, conversation_id=conversation_id, user_id=user["id"]
            ):
                raise HTTPException(status_code=404, detail="会话不存在")
            return {"ok": True}
        finally:
            db.close()

    @app.post("/api/conversations/{conversation_id}/cancel")
    def cancel_conversation(
        conversation_id: str, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        db = connect(settings.db_path)
        try:
            conversation = repo.get_conversation(
                db, conversation_id=conversation_id, user_id=user["id"]
            )
        finally:
            db.close()
        if conversation is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        return {"cancelled": active_runs.cancel(conversation_id)}

    @app.get("/api/history/search")
    def history_search(
        q: str = Query(min_length=1, max_length=200),
        limit: int = Query(default=10, ge=1, le=50),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        db = connect(settings.db_path)
        try:
            # The SQL predicate is always user_id = caller. Conversation
            # scope sharing remains governed by conversation APIs; this L2
            # endpoint never broadens a private conversation to a peer.
            results = search_messages(
                db, user_id=user["id"], query=q, limit=limit
            )
            return {"query": q, "source": "history", "results": results}
        finally:
            db.close()

    # ---------------------------------------------------------- chat (SSE)

    @app.post("/api/conversations/{conversation_id}/messages")
    async def send_message(
        conversation_id: str,
        payload: MessageIn,
        request: Request,
        user: dict[str, Any] = User,
    ) -> StreamingResponse:
        content = payload.content.strip()
        if not content:
            raise HTTPException(status_code=400, detail="消息不能为空")
        try:
            lease = await gate.acquire(user["id"])
        except QueueFullError as exc:
            raise HTTPException(
                status_code=429,
                detail=f"当前请求排队已满，请稍后再试（{exc}）",
                headers={"Retry-After": "1"},
            ) from exc
        except QueueTimeoutError as exc:
            raise HTTPException(
                status_code=429,
                detail="当前请求排队超时，请稍后再试",
                headers={"Retry-After": "3"},
            ) from exc
        try:
            db = connect(settings.db_path)
            try:
                conversation = repo.get_conversation(
                    db, conversation_id=conversation_id, user_id=user["id"]
                )
                if conversation is None:
                    raise HTTPException(status_code=404, detail="会话不存在")
                service = resolve_kb(user, conversation["kb_id"])
                imported_agent = None
                if payload.agent_id and payload.mode == "agent":
                    imported_agent = get_agent(db, payload.agent_id, user)
                    if imported_agent is None:
                        raise HTTPException(status_code=404, detail="Agent 不存在或不属于你")

                # Resident bot: persona + persistent state + approval-gated scripts.
                bot = None
                bot_persona = ""
                bot_state: dict[str, Any] = {}
                effective_mode = payload.mode
                if payload.bot_id:
                    bot = bot_store.get(payload.bot_id)
                    visible = bot_store.list_for(user) if bot else []
                    if bot is None or not any(
                        item["id"] == payload.bot_id for item in visible
                    ):
                        raise HTTPException(status_code=404, detail="bot 不存在或不属于你")
                    if bot["status"] != "active":
                        raise HTTPException(status_code=403, detail="bot 尚未被批准，暂不可用")
                    bot_persona = bot["persona"]
                    body = skill_body(bot.get("skill_md") or "")
                    if body:
                        bot_persona = bot_persona + "\n\n" + body
                    bot_state = bot["state"] or {}
                    if payload.mode == "agent":
                        if bot.get("script_path") and bot.get("script_status") == "approved":
                            # Read the approved script from the server directory.
                            try:
                                script_content = script_store.read(user, bot["script_path"])
                            except ScriptError as exc:
                                raise HTTPException(status_code=404, detail=f"脚本不可用：{exc}") from exc
                            script_name = Path(bot["script_path"]).name
                            imported_agent = ImportedAgent(
                                id=bot["id"],
                                user_id=user["id"],
                                name=bot["name"],
                                description=bot["description"],
                                markdown=bot_persona,
                                entrypoint=script_name,
                                runtime=runtime_for(script_name),
                                timeout=float(bot.get("timeout") or 10),
                                files=[{"name": script_name, "content": script_content}],
                                created_at=bot["created_at"],
                                kind="bot",
                            )
                        else:
                            # Script not approved (or none) → fall back to persona chat.
                            effective_mode = "rag"
                if (
                    imported_agent is not None
                    and settings.sandbox.startswith("apple")
                    and settings.runtime_auto_ensure
                ):
                    try:
                        workspace_service.ensure_workspace(user["id"], conversation_id)
                    except Exception as exc:  # noqa: BLE001 - runtime is optional
                        LOG.warning("container workspace ensure failed: %s", exc)
                # 40 messages = 20 turns; assembler auto-compacts older turns into a summary
                history = repo.conversation_context(
                    db, conversation_id=conversation_id, user_id=user["id"], limit=40
                )
                user_message = repo.add_message(
                    db,
                    conversation_id=conversation_id,
                    user_id=user["id"],
                    role="user",
                    content=content,
                    meta={
                        "mode": effective_mode,
                        "agent_id": payload.agent_id,
                        "bot_id": payload.bot_id,
                        "live": payload.live,
                    },
                )
                title = repo.auto_title_if_needed(
                    db,
                    conversation_id=conversation_id,
                    user_id=user["id"],
                    first_user_text=content,
                )
                try:
                    extracted = memory_store.extract_and_remember(
                        user["id"],
                        content,
                        conversation_id=conversation_id,
                        message_id=user_message["id"],
                        agent_id=str(payload.bot_id or payload.agent_id or ""),
                    )
                    for item in extracted:
                        audit.record(
                            event_type="memory_write",
                            component="memory",
                            action="auto",
                            status="ok" if item.get("status") != "skipped" else "skipped",
                            metadata={
                                "op": "create" if item.get("status") in {"created", "superseded"} else "noop",
                                "result": item.get("status", ""),
                                "memory_id": item.get("id", ""),
                                "snapshot": item.get("snapshot"),
                                "superseded_snapshots": item.get("superseded_snapshots") or [],
                            },
                            user_id=user["id"],
                            conversation_id=conversation_id,
                        )
                except Exception as exc:  # noqa: BLE001 - memory is optional
                    LOG.warning("memory extract failed: %s", exc)
            finally:
                db.close()
        except Exception:
            lease.release()
            raise

        async def event_stream() -> AsyncIterator[str]:
            queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
            loop = asyncio.get_running_loop()
            cancel_token = active_runs.begin(conversation_id)

            def emit(event: str, data: Any) -> None:
                loop.call_soon_threadsafe(queue.put_nowait, (event, data))

            def work() -> None:
                run_started = time.perf_counter()
                def status(title_text: str, detail: str) -> None:
                    emit("status", {"title": title_text, "detail": detail})

                try:
                    result = kernel.run(
                        question=content,
                        mode=effective_mode,
                        user=user,
                        conversation=conversation,
                        history=history,
                        kb=service,
                        imported_agent=imported_agent,
                        persona=bot_persona,
                        bot_id=str(payload.bot_id or ""),
                        bot_state=bot_state,
                        on_status=status,
                        on_event=emit,
                        live=payload.live,
                        cancel_token=cancel_token,
                    )
                    wdb = connect(settings.db_path)
                    try:
                        meta = result.message_meta()
                        meta["request_id"] = getattr(request.state, "request_id", "")
                        execution = (meta or {}).get("execution") or {}
                        if execution.get("run_id"):
                            record_run(
                                wdb,
                                run_id=execution["run_id"],
                                user_id=user["id"],
                                agent_id=str(meta.get("agent_id") or ""),
                                agent_name=str(meta.get("agent_name") or ""),
                                execution=execution,
                            )
                        message = repo.add_message(
                            wdb,
                            conversation_id=conversation_id,
                            user_id=user["id"],
                            role="assistant",
                            content=result.answer,
                            citations=result.citations,
                            meta=meta,
                        )
                        fresh = repo.get_conversation(
                            wdb, conversation_id=conversation_id, user_id=user["id"]
                        )
                        if imported_agent is not None and settings.sandbox.startswith("apple"):
                            try:
                                execution = meta.get("execution") or {}
                                workspace_service.save_checkpoint(
                                    user["id"],
                                    conversation_id,
                                    last_message_id=message["id"],
                                    last_run_id=str(execution.get("run_id") or ""),
                                    state={
                                        "answer_mode": meta.get("answer_mode", ""),
                                        "agent_name": meta.get("agent_name", ""),
                                        "artifacts": execution.get("artifacts") or [],
                                        "trace_steps": len(meta.get("trace") or []),
                                    },
                                )
                                workspace_service.touch_workspace(user["id"], conversation_id)
                            except Exception as exc:  # noqa: BLE001
                                LOG.warning("checkpoint save failed: %s", exc)
                    finally:
                        wdb.close()
                    if bot is not None:
                        refresh_bot_state(
                            service,
                            bot,
                            question=content,
                            answer=result.answer,
                        )
                    audit.record(
                        event_type="chat_run",
                        component="agent",
                        action=str(payload.mode),
                        status="ok",
                        duration_ms=int((time.perf_counter() - run_started) * 1000),
                        metadata={
                            "answer_mode": meta.get("answer_mode", ""),
                            "tools_used": meta.get("tools_used") or [],
                            "tool_steps": meta.get("tool_steps", 0),
                            "agent_id": meta.get("agent_id", ""),
                        },
                        user_id=user["id"],
                        conversation_id=conversation_id,
                        run_id=str((meta.get("execution") or {}).get("run_id") or ""),
                        request_id=getattr(request.state, "request_id", ""),
                    )
                    emit(
                        "result",
                        {
                            "message": message,
                            "conversation": fresh or conversation,
                            "user_message": user_message,
                        },
                    )
                    # L1 directory: lazily summarize the conversation on done.
                    refresh_conversation_summary(user["id"], conversation_id)
                    # L0/L1 curation: fire-and-forget, never blocks the stream.
                    schedule_memory_curation(user["id"], conversation_id)
                except RunCancelled as exc:
                    audit.record(
                        event_type="chat_run",
                        component="agent",
                        action=str(payload.mode),
                        status="cancelled",
                        duration_ms=int((time.perf_counter() - run_started) * 1000),
                        failure_class="cancelled",
                        user_id=user["id"],
                        conversation_id=conversation_id,
                        request_id=getattr(request.state, "request_id", ""),
                    )
                    try:
                        cdb = connect(settings.db_path)
                        try:
                            message = repo.add_message(
                                cdb,
                                conversation_id=conversation_id,
                                user_id=user["id"],
                                role="assistant",
                                content=str(exc) or "本次生成已取消。",
                                meta={
                                    "mode": payload.mode,
                                    "engine": "local",
                                    "answer_mode": "cancelled",
                                    "failure": {"kind": "cancelled", "retryable": False},
                                    "trace": [],
                                    "warnings": [str(exc) or "本次生成已取消"],
                                },
                            )
                        finally:
                            cdb.close()
                        emit("error", {"message": message, "detail": "本次生成已取消"})
                    except Exception:  # noqa: BLE001
                        emit("error", {"detail": "本次生成已取消"})
                except Exception as exc:  # noqa: BLE001 - surface a readable error
                    failure = classify_exception(exc)
                    audit.record(
                        event_type="chat_run",
                        component="agent",
                        action=str(payload.mode),
                        status="error",
                        duration_ms=int((time.perf_counter() - run_started) * 1000),
                        failure_class=failure.kind.value,
                        metadata={"error": str(exc)[:300]},
                        user_id=user["id"],
                        conversation_id=conversation_id,
                        request_id=getattr(request.state, "request_id", ""),
                    )
                    LOG.exception("chat failed (%s)", failure.kind.value)
                    try:
                        edb = connect(settings.db_path)
                        try:
                            message = repo.add_message(
                                edb,
                                conversation_id=conversation_id,
                                user_id=user["id"],
                                role="assistant",
                                content="抱歉，这次回答生成失败了。可以重试，或展开轨迹查看错误。",
                                meta={
                                    "mode": payload.mode,
                                    "engine": "local",
                                    "answer_mode": "error",
                                    "error": f"{type(exc).__name__}: {exc}",
                                    "failure": failure.to_dict(),
                                    "trace": [],
                                    "warnings": [f"生成失败（{failure.kind.value}）"],
                                },
                            )
                        finally:
                            edb.close()
                        emit("error", {"message": message, "detail": "回答生成失败"})
                    except Exception:  # noqa: BLE001
                        emit("error", {"detail": "回答生成失败"})
                finally:
                    lease.release()
                    active_runs.finish(conversation_id, cancel_token)
                    emit("__end__", None)

            task = asyncio.create_task(asyncio.to_thread(work))

            async def timeout_guard() -> None:
                try:
                    await asyncio.sleep(gate.run_timeout)
                except asyncio.CancelledError:
                    return
                if task.done():
                    return
                cancel_token.cancel("本次生成超过运行时限，已取消")
                emit("status", {"title": "运行超时", "detail": "正在停止本次生成"})

            watchdog = asyncio.create_task(timeout_guard())
            yield _sse(
                "meta",
                {
                    "user_message": user_message,
                    "conversation_id": conversation_id,
                    "title": title or conversation["title"],
                },
            )
            disconnected = False
            while True:
                try:
                    event, data = await asyncio.wait_for(queue.get(), timeout=10.0)
                except asyncio.TimeoutError:
                    # 长工具调用/长生成期间保持 SSE 活跃，避免移动端/代理
                    # 因长时间无数据而断流（会显示 Load failed）。
                    yield ": keep-alive\n\n"
                    continue
                if event == "__end__":
                    break
                if event == "result":
                    message = data["message"]
                    for index, chunk in enumerate(_chunks(message["content"])):
                        if await request.is_disconnected():
                            disconnected = True
                            break
                        yield _sse("delta", {"text": chunk, "index": index})
                        await asyncio.sleep(0.012)
                    if not disconnected:
                        yield _sse("done", data)
                else:
                    yield _sse(event, data)
            watchdog.cancel()
            if not disconnected:
                try:
                    await asyncio.wait_for(task, timeout=1)
                except Exception:  # noqa: BLE001
                    pass
            else:
                # Let the worker save the assistant message even if the tab closed.
                task.add_done_callback(lambda _t: None)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
            background=BackgroundTask(lease.release),
        )

    # ------------------------------------------------------------ knowledge

    @app.get("/api/kb/overview")
    def kb_overview(
        kb_id: str = Query(default="", alias="kb", max_length=40),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        return resolve_kb(user, kb_id).overview()

    MAX_KB_UPLOAD = 10 * 1024 * 1024

    def can_manage_kb(user: dict[str, Any], kb_service: KnowledgeService) -> bool:
        if kb_service.info.id == "all":
            return False
        role = str(user.get("role") or "member")
        if role == "admin":
            return True
        return role == "manager" and kb_service.info.department == str(user.get("department") or "")

    @app.get("/api/kb/documents")
    def kb_documents(
        kb_id: str = Query(default="", alias="kb", max_length=40),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        service = resolve_kb(user, kb_id)
        return {
            "kb": service.info.id,
            "name": service.info.name,
            "documents": service.documents(),
            "can_manage": can_manage_kb(user, service),
        }

    @app.post("/api/kb/documents")
    async def upload_kb_document(
        file: UploadFile = File(...),
        kb_id: str = Query(default="", alias="kb", max_length=40),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        service = resolve_kb(user, kb_id)
        if not can_manage_kb(user, service):
            raise HTTPException(status_code=403, detail="需要管理员或本部门 manager 权限")
        raw_name = Path(file.filename or "").name.strip()
        safe_name = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", raw_name)[:120]
        suffix = Path(safe_name).suffix.lower()
        supported = {str(item).lower() for item in SUPPORTED_SUFFIXES}
        if not safe_name or suffix not in supported:
            raise HTTPException(
                status_code=400,
                detail=f"不支持的文件类型；允许 {', '.join(sorted(supported))}",
            )
        payload = await file.read(MAX_KB_UPLOAD + 1)
        if len(payload) > MAX_KB_UPLOAD:
            raise HTTPException(status_code=413, detail="文件超过 10MB")
        if not payload:
            raise HTTPException(status_code=400, detail="文件为空")
        service.knowledge_dir.mkdir(parents=True, exist_ok=True)
        target = (service.knowledge_dir / safe_name).resolve()
        try:
            target.relative_to(service.knowledge_dir)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="非法文件名") from exc
        target.write_bytes(payload)
        report = service.ingest_file(target)
        if report.get("status") == "error":
            raise HTTPException(status_code=400, detail=report.get("detail") or "解析失败")
        return {
            "document": report,
            "documents": service.documents(),
            "overview": service.overview(),
        }

    @app.delete("/api/kb/documents/{doc_id}")
    def delete_kb_document(
        doc_id: str,
        kb_id: str = Query(default="", alias="kb", max_length=40),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        service = resolve_kb(user, kb_id)
        if not can_manage_kb(user, service):
            raise HTTPException(status_code=403, detail="需要管理员或本部门 manager 权限")
        removed = service.delete_document(doc_id)
        if not removed:
            raise HTTPException(status_code=404, detail="文档不存在")
        return {"removed": removed, "documents": service.documents(), "overview": service.overview()}

    @app.post("/api/kb/reindex")
    def reindex_kb(
        kb_id: str = Query(default="", alias="kb", max_length=40),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        service = resolve_kb(user, kb_id)
        if not can_manage_kb(user, service):
            raise HTTPException(status_code=403, detail="需要管理员或本部门 manager 权限")
        return {"result": service.reindex(), "overview": service.overview()}

    @app.get("/api/kb/graph")
    def kb_graph(
        query: str = Query(default="", max_length=200),
        kb_id: str = Query(default="", alias="kb", max_length=40),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        return resolve_kb(user, kb_id).graph_for_query(query)

    @app.get("/api/kb/search")
    def kb_search(
        q: str = Query(min_length=1, max_length=200),
        k: int = Query(default=6, ge=3, le=12),
        kb_id: str = Query(default="", alias="kb", max_length=40),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        return resolve_kb(user, kb_id).retrieve(q, k=k)

    @app.get("/api/kb/entities/{entity_id}")
    def kb_entity(
        entity_id: str,
        kb_id: str = Query(default="", alias="kb", max_length=40),
        user: dict[str, Any] = User,
    ) -> dict[str, Any]:
        detail = resolve_kb(user, kb_id).entity_detail(entity_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="实体不存在")
        return detail

    # ------------------------------------------------------------- workflows
    # 阶段一接线（dark launch）：总开关 workflow_engine_enabled 默认 false，
    # 未启用时所有入口 403，主聊天流程零变化（P3）；开启后端到端可走通——
    # 定义生命周期 / 实例创建入队 / worker 消费 / 审批恢复。

    def _require_workflow_enabled() -> None:
        if not workflow_engine.enabled:
            raise HTTPException(
                status_code=403,
                detail="工作流引擎未启用（workflow_engine_enabled 默认关闭；"
                "设置 WEBCHAT_WORKFLOW_ENGINE=1 且 kb.config workflow.enabled=true 后开放）",
            )

    def _workflow_call(fn):
        try:
            return fn()
        except WorkflowDisabledError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except WorkflowError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    def _visible_definition_or_404(definition_id: str, user: dict[str, Any]) -> dict[str, Any]:
        definition = workflow_engine.get_definition(definition_id)
        if definition is None or not workflow_engine.can_view_definition(user, definition):
            raise HTTPException(status_code=404, detail="工作流不存在")
        return definition

    def _instance_visible_or_404(
        instance_id: str, user: dict[str, Any], *, approver_visible: bool = False
    ) -> dict[str, Any]:
        instance = workflow_engine.get_instance(instance_id)
        if instance is None:
            raise HTTPException(status_code=404, detail="工作流实例不存在")
        is_owner = str(instance.get("created_by") or "") == str(user.get("id") or "")
        if not is_owner and str(user.get("role") or "") != "admin":
            # 可见面扩展到当前卡点的审批人（与 pending_approvals / can_approve
            # 同源判定）；写面仅 approval 事件可借这一可见面进入，其余恢复类型
            # 仍限发起人/admin，权限面不放开。
            if not approver_visible or not workflow_engine.can_view_instance(instance, user):
                raise HTTPException(status_code=404, detail="工作流实例不存在")
        return instance

    def _enqueue_workflow_run(instance: dict[str, Any], user: dict[str, Any]) -> dict[str, Any] | None:
        if job_queue is None:
            return None
        job = new_job(
            user["id"],
            str(instance.get("conversation_id") or ""),
            kind="workflow_run",
            payload={
                "instance_id": str(instance.get("id") or ""),
                "definition_id": str(instance.get("definition_id") or ""),
            },
        )
        job_queue.enqueue(job)
        return job.public()

    @app.get("/api/workflows")
    def list_workflows(user: dict[str, Any] = User) -> dict[str, Any]:
        _require_workflow_enabled()
        return {"workflows": _workflow_call(lambda: workflow_engine.visible_definitions(user))}

    @app.post("/api/workflows")
    def create_workflow(payload: WorkflowCreateIn, user: dict[str, Any] = User) -> dict[str, Any]:
        _require_workflow_enabled()
        definition = _workflow_call(
            lambda: workflow_engine.create_definition(
                user,
                payload.dsl,
                description=payload.description,
                scope=payload.scope,
                scope_id=payload.scope_id,
                eval_scenarios=payload.eval_scenarios,
            )
        )
        return {"definition": definition}

    @app.get("/api/workflows/instances/{instance_id}")
    def get_workflow_instance(
        instance_id: str, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        _require_workflow_enabled()
        instance = _instance_visible_or_404(instance_id, user, approver_visible=True)
        return {"instance": workflow_engine.instance_summary(instance)}

    @app.get("/api/workflows/instances/{instance_id}/events")
    def list_workflow_instance_events(
        instance_id: str, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        _require_workflow_enabled()
        _instance_visible_or_404(instance_id, user, approver_visible=True)
        return {"events": _workflow_call(lambda: workflow_engine.list_events(instance_id))}

    @app.post("/api/workflows/instances/{instance_id}/resume")
    def resume_workflow_instance(
        instance_id: str, payload: WorkflowResumeIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        """审批 / 补槽位 / 预算追加 / 重试 / 取消。审批人权限由引擎按事件快照校验。"""
        _require_workflow_enabled()
        _instance_visible_or_404(
            instance_id, user, approver_visible=(payload.type.strip().lower() == "approval")
        )
        event = {
            "type": payload.type,
            "node_id": payload.node_id,
            "decision": payload.decision,
            "reason": payload.reason,
            "values": payload.values,
            "add_llm_calls": payload.add_llm_calls,
            "add_total_tokens": payload.add_total_tokens,
            "force_side_effect": payload.force_side_effect,
            # actor 恒取登录用户（服务端裁决），不接受客户端指定。
            "actor": {
                "id": str(user.get("id") or ""),
                "username": str(user.get("username") or ""),
                "role": str(user.get("role") or "member"),
                "department": str(user.get("department") or ""),
            },
        }
        if job_queue is not None:
            # 事件先落库（record_resume），再入队由 worker 执行（P9：入队失败
            # 事件已在真相层，重试安全；不占 API 线程跑节点）。
            summary = _workflow_call(lambda: workflow_engine.record_resume(instance_id, event))
            job = None
            if summary.get("status") == "running":
                job = _enqueue_workflow_run(summary, user)
            return {"instance": summary, "job": job}
        summary = _workflow_call(lambda: workflow_engine.resume(instance_id, event))
        return {"instance": summary}

    @app.post("/api/workflows/{definition_id}/instances")
    def start_workflow_instance(
        definition_id: str, payload: WorkflowInstanceIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        _require_workflow_enabled()
        _visible_definition_or_404(definition_id, user)
        conversation_id = payload.conversation_id.strip()
        if conversation_id:
            db = connect(settings.db_path)
            try:
                conversation = repo.get_conversation(
                    db, conversation_id=conversation_id, user_id=user["id"]
                )
            finally:
                db.close()
            if conversation is None:
                raise HTTPException(status_code=404, detail="会话不存在")
        summary = _workflow_call(
            lambda: workflow_engine.create_instance(
                definition_id,
                user=user,
                conversation_id=conversation_id,
                inputs=payload.inputs,
                idempotency_key=payload.idempotency_key,
            )
        )
        job = None
        if summary.get("status") == "running":
            if job_queue is not None:
                # 生产路径：入队由 worker 消费（执行不占 API 线程，P9）。
                job = _enqueue_workflow_run(summary, user)
                if job is None:  # pragma: no cover - job_queue 存在则必入队
                    summary = _workflow_call(lambda: workflow_engine.run(summary["instance_id"]))
            else:
                # 无队列部署（dark launch 单机）：内联执行，端到端仍可走通。
                summary = _workflow_call(lambda: workflow_engine.run(summary["instance_id"]))
        return {"instance": summary, "job": job}

    @app.get("/api/workflows/approvals")
    def list_workflow_approvals(user: dict[str, Any] = User) -> dict[str, Any]:
        """待审批门列表（审批 UI 数据源）：挂起在 approval_pending 的实例卡点。

        可见性 = 实例发起人 / admin / 当前卡点审批人（与 can_approve 同源，
        按事件快照上的 scope 分级规则判定）；can_approve 校验零变化，无权限的
        卡点展示但不可操作（审批写回走 resume 接口，服务端二次校验）。
        """
        _require_workflow_enabled()
        return {"approvals": _workflow_call(lambda: workflow_engine.pending_approvals(user))}

    @app.get("/api/workflows/{definition_id}")
    def get_workflow(
        definition_id: str, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        _require_workflow_enabled()
        definition = _visible_definition_or_404(definition_id, user)
        return {"definition": definition}

    @app.post("/api/workflows/{definition_id}/versions")
    def new_workflow_version(
        definition_id: str, payload: WorkflowVersionIn, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        _require_workflow_enabled()
        _visible_definition_or_404(definition_id, user)
        definition = _workflow_call(
            lambda: workflow_engine.new_definition_version(definition_id, user, payload.dsl)
        )
        return {"definition": definition}

    @app.post("/api/workflows/{definition_id}/approve")
    def approve_workflow(
        definition_id: str, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        _require_workflow_enabled()
        _visible_definition_or_404(definition_id, user)
        definition = _workflow_call(lambda: workflow_engine.approve_definition(definition_id, user))
        return {"definition": definition}

    @app.post("/api/workflows/{definition_id}/promote")
    def promote_workflow(
        definition_id: str, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        _require_workflow_enabled()
        _visible_definition_or_404(definition_id, user)
        definition = _workflow_call(lambda: workflow_engine.promote_definition(definition_id, user))
        return {"definition": definition}

    @app.post("/api/workflows/{definition_id}/reject")
    def reject_workflow(
        definition_id: str, user: dict[str, Any] = User
    ) -> dict[str, Any]:
        _require_workflow_enabled()
        _visible_definition_or_404(definition_id, user)
        definition = _workflow_call(lambda: workflow_engine.reject_definition(definition_id, user))
        return {"definition": definition}

    # --------------------------------------------------------------- static

    app.mount("/static", StaticFiles(directory=settings.static_dir), name="static")
    docs_dir = settings.root / "docs"
    if docs_dir.exists():
        app.mount("/docs", StaticFiles(directory=docs_dir, html=True), name="docs")

    @app.get("/favicon.svg", include_in_schema=False)
    def favicon() -> FileResponse:
        return FileResponse(settings.static_dir / "favicon.svg", media_type="image/svg+xml")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(settings.static_dir / "index.html", media_type="text/html")

    @app.middleware("http")
    async def request_observability(request: Request, call_next):
        rid = request.headers.get("X-Request-ID") or new_request_id()
        rid_token = request_id_var.set(rid)
        request.state.request_id = rid
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            await asyncio.to_thread(
                audit.record,
                event_type="api_request",
                component="http",
                action=f"{request.method} {request.url.path}"[:160],
                status="error",
                duration_ms=int((time.perf_counter() - started) * 1000),
                failure_class="unhandled",
                metadata={"path": request.url.path[:300]},
                user_id=getattr(request.state, "user_id", ""),
                request_id=rid,
            )
            request_id_var.reset(rid_token)
            raise
        duration = int((time.perf_counter() - started) * 1000)
        if request.url.path.startswith("/api/") and request.url.path not in {"/api/health"}:
            await asyncio.to_thread(
                audit.record,
                event_type="api_request",
                component="http",
                action=f"{request.method} {request.url.path}"[:160],
                status="error" if response.status_code >= 500 else "ok",
                duration_ms=duration,
                metadata={"status_code": response.status_code},
                user_id=getattr(request.state, "user_id", ""),
                request_id=rid,
            )
        response.headers["X-Request-ID"] = rid
        request_id_var.reset(rid_token)
        return response

    @app.middleware("http")
    async def no_stale_shell(request: Request, call_next):
        response = await call_next(request)
        if (
            request.url.path in {"/", "/index.html", "/docs/", "/docs/index.html"}
            or request.url.path.startswith("/static/")
            or request.url.path.startswith("/docs/")
        ):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        return response

    return app
