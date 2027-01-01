"""Runtime settings for the 星环 Chat demo.

Everything is overridable from the environment so the app can run from a
checkout, a container, or a test sandbox without touching the code.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR          # webchat package root
WORKSPACE = ROOT.parent # repository root that contains the kb engine


def _load_dotenv(path: Path) -> None:
    """Load webchat/.env without overriding variables already exported."""
    if not path.exists():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = value


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    root: Path
    data_dir: Path
    db_path: Path
    kb_path: Path
    kb_config_path: Path
    knowledge_dir: Path
    static_dir: Path
    agent_url: str | None
    agent_token: str | None
    agent_timeout: float
    session_days: int
    secure_cookie: bool
    kb_provider: str | None
    seed_demo_users: bool
    selfiter_backend: str = "mini"
    selfiter_max_total_tokens: int = 120000
    kb_db_url: str = ""
    allow_script_exec: bool = True
    # 沙箱档：默认 OS 原语沙箱（local-hardened：macOS seatbelt / Linux bwrap）。
    # "local"（无沙箱）自 LocalHardenedRunner 起降级为显式 dev-only，仅限本机
    # 开发用 WEBCHAT_SANDBOX=local 显式回退（一键回退开关）；非 dev 场景不默认。
    sandbox: str = "local-hardened"
    bot_scripts_dir: Path = Path("")
    mcp_config: Path | None = None
    tools_enabled: bool = True
    code_mode_enabled: bool = False
    code_mode_allow_tools: str = ""
    code_mode_max_callbacks: int = 32
    code_mode_max_timeout: float = 60.0
    apple_container_bin: str = "container"
    apple_container_image: str = "python:3.12-slim"
    apple_container_cpus: int = 2
    apple_container_memory: str = "2G"
    apple_container_network: str = "default"
    apple_pool_enabled: bool = True
    apple_pool_min: int = 1
    apple_pool_max: int = 4
    apple_pool_per_user: int = 2
    runtime_auto_ensure: bool = True
    runtime_idle_enabled: bool = True
    runtime_idle_stop_seconds: int = 1800
    runtime_idle_delete_seconds: int = 604800
    runtime_idle_purge_seconds: int = 2592000
    runtime_reap_interval: int = 60
    plugins_enabled: bool = True
    plugins_config: Path | None = None
    plugins_allow_external: bool = False
    tool_loop_enabled: bool = True
    tool_max_steps: int = 4
    context_max_tokens: int = 12000
    context_reserve_tokens: int = 1200
    max_concurrent_runs: int = 4
    max_user_runs: int = 1
    max_queue: int = 32
    queue_timeout: float = 30.0
    run_timeout: float = 180.0
    bootstrap_admin: str = ""
    memory_consolidate_interval: int = 86400
    memory_consolidate_expire_days: int = 180
    memory_semantic: str = "off"
    queue_url: str = ""
    queue_name: str = "webchat:jobs"
    object_store: str = "local"
    s3_bucket: str = ""
    s3_prefix: str = "artifacts"
    s3_endpoint: str = ""
    s3_region: str = ""
    oidc_enabled: bool = False
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    oidc_redirect_uri: str = ""
    oidc_scopes: str = "openid profile email"
    oidc_default_department: str = "产品部"
    oidc_department_claim: str = "department"
    login_rate_limit: int = 5
    login_rate_window: int = 900
    register_rate_limit: int = 10
    register_rate_window: int = 3600
    mini_agent_enabled: bool = False
    mini_agent_max_steps: int = 6
    mini_agent_step_timeout: float = 30.0
    mini_agent_total_timeout: float = 240.0
    mini_agent_max_output_chars: int = 4000
    mini_agent_max_consecutive_errors: int = 2
    mini_agent_max_total_tokens: int = 60000
    mini_agent_escalate_total_tokens: int = 20000
    deepseek_min_balance_cny: float = 2.0
    signal_routing_enabled: bool = True
    pi_agent_enabled: bool = False
    pi_agent_admin_only: bool = True
    pi_agent_route_mode: str = "escalation"
    pi_container_runtime: str = "docker"
    pi_container_cli: str = "docker"
    pi_container_image: str = "xinghuan/pi-agent:1.9.1-node22-bookworm"
    pi_container_cpus: str = "1"
    pi_container_memory: str = "768m"
    pi_container_network: str = "default"
    pi_command: str = "pi"
    pi_container_command: str = "/usr/local/bin/pi"
    pi_provider: str = "deepseek"
    pi_model: str = "deepseek-chat"
    pi_start_timeout: float = 20.0
    pi_run_timeout: float = 45.0
    pi_agent_idle_close_seconds: int = 1800
    pi_agent_restart_attempts: int = 3
    pi_agent_restart_backoff_seconds: float = 0.5
    pi_agent_tools: str = "read,edit,write,bash"
    # selfiter pi 后端默认包 OS 原语沙箱（hardened net 档）；
    # WEBCHAT_PI_SANDBOX_HARDENED=0 一键回退（fail-closed 时也走 pi→mini 回退）。
    pi_sandbox_hardened: bool = True
    pi_agent_extensions: str = "1"
    pi_agent_quota_window_seconds: int = 86400
    pi_agent_max_total_tokens_per_window: int = 500000
    pi_agent_max_cost_per_window_cny: float = 1.0
    pi_agent_max_run_tokens: int = 120000
    pi_agent_output_reserve_tokens: int = 4000
    pi_agent_max_escalations: int = 1
    pi_agent_escalation_bonus_tokens: int = 100000
    pi_agent_max_concurrent: int = 2
    pi_agent_queue_timeout: float = 30.0
    complexity_router_enabled: bool = True
    complexity_provider: str = "kb"
    complexity_base_url: str = "https://api.deepseek.com/v1"
    complexity_api_key_env: str = "DEEPSEEK_API_KEY"
    complexity_model: str = "deepseek-chat"
    complexity_timeout: float = 0.5
    complexity_cache_seconds: int = 300
    complexity_cache_max_entries: int = 256
    # Workflow engine (task-workflow-bots.md 阶段一)——gate 默认 false（P3 零回归）。
    workflow_engine_enabled: bool = False
    workflow_suspend_timeout_hours: int = 48
    workflow_max_nodes: int = 200

    @classmethod
    def from_env(cls) -> "Settings":
        _load_dotenv(ROOT / ".env")
        data_dir = Path(os.getenv("WEBCHAT_DATA_DIR", ROOT / "data")).expanduser()
        kb_path = Path(os.getenv("WEBCHAT_KB_DB", data_dir / "kb.sqlite3")).expanduser()
        kb_config = Path(
            os.getenv("WEBCHAT_KB_CONFIG", ROOT / "kb.config.json")
        ).expanduser()
        settings = cls(
            root=ROOT,
            data_dir=data_dir,
            db_path=Path(os.getenv("WEBCHAT_DB", data_dir / "webchat.sqlite3")).expanduser(),
            kb_path=kb_path,
            kb_config_path=kb_config,
            kb_db_url=(os.getenv("WEBCHAT_KB_DB_URL") or os.getenv("WEBCHAT_DB_URL") or "").strip(),
            knowledge_dir=Path(
                os.getenv("WEBCHAT_KNOWLEDGE_DIR", ROOT / "knowledge")
            ).expanduser(),
            static_dir=ROOT / "static",
            agent_url=(os.getenv("WEBCHAT_AGENT_URL") or "").strip() or None,
            agent_token=(os.getenv("WEBCHAT_AGENT_TOKEN") or "").strip() or None,
            agent_timeout=float(os.getenv("WEBCHAT_AGENT_TIMEOUT", "25")),
            session_days=int(os.getenv("WEBCHAT_SESSION_DAYS", "7")),
            secure_cookie=_env_bool("WEBCHAT_SECURE_COOKIE", False),
            kb_provider=(os.getenv("WEBCHAT_KB_PROVIDER") or "").strip() or None,
            seed_demo_users=_env_bool("WEBCHAT_SEED_DEMO_USERS", True),
            selfiter_backend=(
                os.getenv("WEBCHAT_SELFITER_BACKEND") or "mini"
            ).strip().lower(),
            selfiter_max_total_tokens=max(
                0, int(os.getenv("WEBCHAT_SELFITER_MAX_TOTAL_TOKENS", "120000"))
            ),
            allow_script_exec=_env_bool("WEBCHAT_ALLOW_SCRIPT_EXEC", True),
            # 默认 OS 原语沙箱；WEBCHAT_SANDBOX=local = 显式 dev-only 回退（无沙箱，非 dev 禁用）
            sandbox=(os.getenv("WEBCHAT_SANDBOX") or "local-hardened").strip(),
            bot_scripts_dir=Path(
                os.getenv("WEBCHAT_BOT_SCRIPTS_DIR", data_dir / "bot_scripts")
            ).expanduser(),
            mcp_config=Path(
                os.getenv("WEBCHAT_MCP_CONFIG", ROOT / "mcp.json")
            ).expanduser(),
            tools_enabled=_env_bool("WEBCHAT_TOOLS_ENABLED", True),
            code_mode_enabled=_env_bool("WEBCHAT_CODE_MODE_ENABLED", False),
            code_mode_allow_tools=(
                os.getenv("WEBCHAT_CODE_MODE_ALLOW_TOOLS") or ""
            ).strip(),
            code_mode_max_callbacks=max(
                0, int(os.getenv("WEBCHAT_CODE_MODE_MAX_CALLBACKS", "32"))
            ),
            code_mode_max_timeout=max(
                1.0, float(os.getenv("WEBCHAT_CODE_MODE_TIMEOUT_SECONDS", "60"))
            ),
            apple_container_bin=(os.getenv("APPLE_CONTAINER_BIN") or "container").strip(),
            apple_container_image=(
                os.getenv("APPLE_CONTAINER_IMAGE") or "python:3.12-slim"
            ).strip(),
            apple_container_cpus=int(os.getenv("APPLE_CONTAINER_CPUS", "2")),
            apple_container_memory=(os.getenv("APPLE_CONTAINER_MEMORY") or "2G").strip(),
            apple_container_network=(os.getenv("APPLE_CONTAINER_NETWORK") or "default").strip(),
            apple_pool_enabled=_env_bool("APPLE_POOL_ENABLED", True),
            apple_pool_min=int(os.getenv("APPLE_POOL_MIN", "1")),
            apple_pool_max=int(os.getenv("APPLE_POOL_MAX", "4")),
            apple_pool_per_user=int(os.getenv("APPLE_POOL_PER_USER", "2")),
            runtime_auto_ensure=_env_bool("WEBCHAT_RUNTIME_AUTO_ENSURE", True),
            runtime_idle_enabled=_env_bool("WEBCHAT_RUNTIME_IDLE_ENABLED", True),
            runtime_idle_stop_seconds=int(os.getenv("WEBCHAT_RUNTIME_IDLE_STOP_SECONDS", "1800")),
            runtime_idle_delete_seconds=int(os.getenv("WEBCHAT_RUNTIME_IDLE_DELETE_SECONDS", "604800")),
            runtime_idle_purge_seconds=int(os.getenv("WEBCHAT_RUNTIME_IDLE_PURGE_SECONDS", "2592000")),
            runtime_reap_interval=int(os.getenv("WEBCHAT_RUNTIME_REAP_INTERVAL", "60")),
            plugins_enabled=_env_bool("WEBCHAT_PLUGINS_ENABLED", True),
            plugins_config=Path(
                os.getenv("WEBCHAT_PLUGINS_CONFIG", ROOT / "plugins.json")
            ).expanduser(),
            plugins_allow_external=_env_bool("WEBCHAT_PLUGINS_ALLOW_EXTERNAL", False),
            tool_loop_enabled=_env_bool("WEBCHAT_TOOL_LOOP_ENABLED", True),
            tool_max_steps=int(os.getenv("WEBCHAT_TOOL_MAX_STEPS", "4")),
            context_max_tokens=int(os.getenv("WEBCHAT_CONTEXT_MAX_TOKENS", "12000")),
            context_reserve_tokens=int(os.getenv("WEBCHAT_CONTEXT_RESERVE_TOKENS", "1200")),
            max_concurrent_runs=int(os.getenv("WEBCHAT_MAX_CONCURRENT_RUNS", "4")),
            max_user_runs=int(os.getenv("WEBCHAT_MAX_USER_RUNS", "1")),
            max_queue=int(os.getenv("WEBCHAT_MAX_QUEUE", "32")),
            queue_timeout=float(os.getenv("WEBCHAT_QUEUE_TIMEOUT_SECONDS", "30")),
            run_timeout=float(os.getenv("WEBCHAT_RUN_TIMEOUT_SECONDS", "180")),
            bootstrap_admin=(os.getenv("WEBCHAT_BOOTSTRAP_ADMIN") or "").strip(),
            memory_consolidate_interval=int(os.getenv("WEBCHAT_MEMORY_CONSOLIDATE_INTERVAL", "86400")),
            memory_consolidate_expire_days=int(os.getenv("WEBCHAT_MEMORY_CONSOLIDATE_EXPIRE_DAYS", "180")),
            memory_semantic=(os.getenv("WEBCHAT_MEMORY_SEMANTIC") or "off").strip().lower(),
            queue_url=(os.getenv("WEBCHAT_QUEUE_URL") or "").strip(),
            queue_name=(os.getenv("WEBCHAT_QUEUE_NAME") or "webchat:jobs").strip(),
            object_store=(os.getenv("WEBCHAT_OBJECT_STORE") or "local").strip(),
            s3_bucket=(os.getenv("WEBCHAT_S3_BUCKET") or "").strip(),
            s3_prefix=(os.getenv("WEBCHAT_S3_PREFIX") or "artifacts").strip(),
            s3_endpoint=(os.getenv("WEBCHAT_S3_ENDPOINT") or "").strip(),
            s3_region=(os.getenv("WEBCHAT_S3_REGION") or "").strip(),
            oidc_enabled=_env_bool("WEBCHAT_OIDC_ENABLED", False),
            oidc_issuer=(os.getenv("WEBCHAT_OIDC_ISSUER") or "").strip().rstrip("/"),
            oidc_client_id=(os.getenv("WEBCHAT_OIDC_CLIENT_ID") or "").strip(),
            oidc_client_secret=(os.getenv("WEBCHAT_OIDC_CLIENT_SECRET") or "").strip(),
            oidc_redirect_uri=(os.getenv("WEBCHAT_OIDC_REDIRECT_URI") or "").strip(),
            oidc_scopes=(os.getenv("WEBCHAT_OIDC_SCOPES") or "openid profile email").strip(),
            oidc_default_department=(
                os.getenv("WEBCHAT_OIDC_DEFAULT_DEPARTMENT") or "产品部"
            ).strip(),
            oidc_department_claim=(
                os.getenv("WEBCHAT_OIDC_DEPARTMENT_CLAIM") or "department"
            ).strip(),
            login_rate_limit=int(os.getenv("WEBCHAT_LOGIN_RATE_LIMIT", "5")),
            login_rate_window=int(os.getenv("WEBCHAT_LOGIN_RATE_WINDOW", "900")),
            register_rate_limit=int(os.getenv("WEBCHAT_REGISTER_RATE_LIMIT", "10")),
            register_rate_window=int(os.getenv("WEBCHAT_REGISTER_RATE_WINDOW", "3600")),
            mini_agent_enabled=_env_bool("WEBCHAT_MINI_AGENT", False),
            mini_agent_max_steps=max(1, int(os.getenv("WEBCHAT_MINI_AGENT_MAX_STEPS", "6"))),
            mini_agent_step_timeout=float(os.getenv("WEBCHAT_MINI_AGENT_STEP_TIMEOUT", "30")),
            mini_agent_total_timeout=float(os.getenv("WEBCHAT_MINI_AGENT_TOTAL_TIMEOUT", "240")),
            mini_agent_max_output_chars=max(200, int(os.getenv("WEBCHAT_MINI_AGENT_MAX_OUTPUT_CHARS", "4000"))),
            mini_agent_max_consecutive_errors=max(1, int(os.getenv("WEBCHAT_MINI_AGENT_MAX_CONSECUTIVE_ERRORS", "2"))),
            mini_agent_max_total_tokens=max(
                0, int(os.getenv("WEBCHAT_MINI_AGENT_MAX_TOTAL_TOKENS", "60000"))
            ),
            mini_agent_escalate_total_tokens=max(
                0, int(os.getenv("WEBCHAT_MINI_AGENT_ESCALATE_TOTAL_TOKENS", "20000"))
            ),
            signal_routing_enabled=_env_bool("WEBCHAT_SIGNAL_ROUTING", True),
            deepseek_min_balance_cny=float(
                os.getenv("WEBCHAT_DEEPSEEK_MIN_BALANCE_CNY", "2.0")
            ),
            pi_agent_enabled=_env_bool("WEBCHAT_PI_AGENT", False),
            pi_agent_admin_only=_env_bool("WEBCHAT_PI_AGENT_ADMIN_ONLY", True),
            pi_agent_route_mode=(
                os.getenv("WEBCHAT_PI_AGENT_ROUTE_MODE") or "escalation"
            ).strip().lower(),
            pi_container_runtime=(
                os.getenv("WEBCHAT_PI_CONTAINER_RUNTIME") or "docker"
            ).strip().lower(),
            pi_container_cli=(os.getenv("WEBCHAT_PI_CONTAINER_CLI") or "docker").strip(),
            pi_container_image=(
                os.getenv("WEBCHAT_PI_CONTAINER_IMAGE")
                or "xinghuan/pi-agent:1.9.1-node22-bookworm"
            ).strip(),
            pi_container_cpus=(os.getenv("WEBCHAT_PI_CONTAINER_CPUS") or "1").strip(),
            pi_container_memory=(os.getenv("WEBCHAT_PI_CONTAINER_MEMORY") or "768m").strip(),
            pi_container_network=(
                os.getenv("WEBCHAT_PI_CONTAINER_NETWORK") or "default"
            ).strip(),
            pi_command=(os.getenv("WEBCHAT_PI_COMMAND") or "pi").strip(),
            pi_container_command=(
                os.getenv("WEBCHAT_PI_CONTAINER_COMMAND") or "/usr/local/bin/pi"
            ).strip(),
            pi_provider=(os.getenv("WEBCHAT_PI_PROVIDER") or "deepseek").strip(),
            pi_model=(os.getenv("WEBCHAT_PI_MODEL") or "deepseek-chat").strip(),
            pi_start_timeout=float(os.getenv("WEBCHAT_PI_START_TIMEOUT", "20")),
            pi_run_timeout=float(os.getenv("WEBCHAT_PI_RUN_TIMEOUT", "45")),
            pi_agent_idle_close_seconds=max(
                30, int(os.getenv("WEBCHAT_PI_AGENT_IDLE_CLOSE_SECONDS", "1800"))
            ),
            pi_agent_restart_attempts=max(
                1, int(os.getenv("WEBCHAT_PI_AGENT_RESTART_ATTEMPTS", "3"))
            ),
            pi_agent_restart_backoff_seconds=max(
                0.0, float(os.getenv("WEBCHAT_PI_AGENT_RESTART_BACKOFF_SECONDS", "0.5"))
            ),
            pi_agent_tools=(os.getenv("WEBCHAT_PI_AGENT_TOOLS") or "read,edit,write,bash").strip(),
            pi_sandbox_hardened=_env_bool("WEBCHAT_PI_SANDBOX_HARDENED", True),
            pi_agent_extensions=(os.getenv("WEBCHAT_PI_EXTENSIONS") or "1").strip(),
            pi_agent_quota_window_seconds=max(
                60, int(os.getenv("WEBCHAT_PI_AGENT_QUOTA_WINDOW_SECONDS", "86400"))
            ),
            pi_agent_max_total_tokens_per_window=max(
                0,
                int(os.getenv("WEBCHAT_PI_AGENT_MAX_TOTAL_TOKENS_PER_WINDOW", "500000")),
            ),
            pi_agent_max_cost_per_window_cny=max(
                0.0,
                float(os.getenv("WEBCHAT_PI_AGENT_MAX_COST_PER_WINDOW_CNY", "1.0")),
            ),
            pi_agent_max_run_tokens=max(
                0, int(os.getenv("WEBCHAT_PI_AGENT_MAX_RUN_TOKENS", "120000"))
            ),
            pi_agent_output_reserve_tokens=max(
                0, int(os.getenv("WEBCHAT_PI_AGENT_OUTPUT_RESERVE_TOKENS", "4000"))
            ),
            pi_agent_max_escalations=max(
                0, int(os.getenv("WEBCHAT_PI_AGENT_MAX_ESCALATIONS", "1"))
            ),
            pi_agent_escalation_bonus_tokens=max(
                0, int(os.getenv("WEBCHAT_PI_AGENT_ESCALATION_BONUS_TOKENS", "100000"))
            ),
            pi_agent_max_concurrent=max(
                1, int(os.getenv("WEBCHAT_PI_AGENT_MAX_CONCURRENT", "2"))
            ),
            pi_agent_queue_timeout=max(
                0.0, float(os.getenv("WEBCHAT_PI_AGENT_QUEUE_TIMEOUT", "30"))
            ),
            complexity_router_enabled=_env_bool("WEBCHAT_COMPLEXITY_ROUTER", True),
            complexity_provider=(
                os.getenv("WEBCHAT_COMPLEXITY_PROVIDER") or "kb"
            ).strip().lower(),
            complexity_base_url=(
                os.getenv("WEBCHAT_COMPLEXITY_BASE_URL")
                or os.getenv("DEEPSEEK_BASE_URL")
                or "https://api.deepseek.com/v1"
            ).strip().rstrip("/"),
            complexity_api_key_env=(
                os.getenv("WEBCHAT_COMPLEXITY_API_KEY_ENV") or "DEEPSEEK_API_KEY"
            ).strip(),
            complexity_model=(
                os.getenv("WEBCHAT_COMPLEXITY_MODEL") or "deepseek-chat"
            ).strip(),
            complexity_timeout=max(
                0.1, min(2.0, float(os.getenv("WEBCHAT_COMPLEXITY_TIMEOUT", "0.5")))
            ),
            complexity_cache_seconds=max(
                0, int(os.getenv("WEBCHAT_COMPLEXITY_CACHE_SECONDS", "300"))
            ),
            complexity_cache_max_entries=max(
                1, int(os.getenv("WEBCHAT_COMPLEXITY_CACHE_MAX_ENTRIES", "256"))
            ),
            workflow_engine_enabled=_env_bool("WEBCHAT_WORKFLOW_ENGINE", False),
            workflow_suspend_timeout_hours=max(
                0, int(os.getenv("WEBCHAT_WORKFLOW_SUSPEND_TIMEOUT_HOURS", "48"))
            ),
            workflow_max_nodes=max(
                1, int(os.getenv("WEBCHAT_WORKFLOW_MAX_NODES", "200"))
            ),
        )
        settings.ensure_dirs()
        return settings

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.kb_path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def agent_enabled(self) -> bool:
        return bool(self.agent_url)
