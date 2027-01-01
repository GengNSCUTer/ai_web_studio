# 系统环境变量读取模块
import os
# 不可变数据类，用于存放全局配置参数
from dataclasses import dataclass, field
# 路径处理工具
from pathlib import Path

# 加载.env环境变量文件工具
from dotenv import load_dotenv

# 获取项目根目录：当前文件向上两级目录
ROOT_DIR = Path(__file__).resolve().parents[2]
# 加载项目根目录下的.env配置文件，读取自定义环境变量
load_dotenv(ROOT_DIR / ".env")

DEFAULT_AUTH_SECRET_KEY = "change-this-before-production-ai-web-studio-secret"


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


MAX_CALLS_PER_PLAN = 32


def _auto_limit(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name, str(default))
    if raw.isascii() and raw.isdecimal():
        digits = raw.lstrip("0") or "0"
        if len(digits) <= len(str(high)) and low <= int(digits) <= high:
            return int(digits)
    raise ValueError(f"{name} 必须是 {low}..{high} 范围内的整数")


def _tool_run_headroom_percent() -> int:
    raw = os.getenv("TOOL_RUN_HEADROOM_PERCENT", "100")
    if raw.isascii() and raw.isdecimal():
        digits = raw.lstrip("0") or "0"
        if len(digits) <= 3 and int(digits) <= 200:
            return int(digits)
    raise ValueError("TOOL_RUN_HEADROOM_PERCENT 必须是 0..200 范围内的整数")


def _context_input_margin_percent() -> int | None:
    raw = os.getenv("CONTEXT_INPUT_MARGIN_PERCENT", "").strip()
    if not raw:
        return None
    if raw.isascii() and raw.isdecimal():
        digits = raw.lstrip("0") or "0"
        if len(digits) <= 2 and int(digits) <= 40:
            return int(digits)
    raise ValueError("CONTEXT_INPUT_MARGIN_PERCENT 必须是 0..40 范围内的整数")


def _env_csv(name: str, default: str) -> tuple[str, ...]:
    value = os.getenv(name, default)
    return tuple(item.strip() for item in value.split(",") if item.strip())


# 冻结数据类，实例化后参数不可修改，存放所有项目配置
@dataclass(frozen=True)
class Settings:
    # 应用名称，读取环境变量APP_NAME，默认ai_web_studio_backend
    app_name: str = os.getenv("APP_NAME", "ai_web_studio_backend")
    # 运行环境：development/production/test
    app_env: str = os.getenv("APP_ENV", "development")
    # 服务监听地址
    app_host: str = os.getenv("APP_HOST", "127.0.0.1")
    # 服务启动端口
    app_port: int = int(os.getenv("APP_PORT", "32007"))
    cors_allowed_origins: tuple[str, ...] = _env_csv(
        "CORS_ALLOWED_ORIGINS",
        "http://127.0.0.1:32008,http://localhost:32008,http://127.0.0.1:3000,http://localhost:3000",
    )

    # Postgres数据库地址
    postgres_host: str = os.getenv("POSTGRES_HOST", "127.0.0.1")
    # Postgres数据库端口
    postgres_port: int = int(os.getenv("POSTGRES_PORT", "35433"))
    # 数据库库名
    postgres_db: str = os.getenv("POSTGRES_DB", "ai_web_studio")
    # 数据库登录用户名
    postgres_user: str = os.getenv("POSTGRES_USER", "ligengnan")
    # 数据库登录密码
    postgres_password: str = os.getenv("POSTGRES_PASSWORD", "")

    # Ollama本地大模型服务接口地址
    ollama_base_url: str = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11435")
    # 默认使用的Ollama模型名称
    ollama_default_model: str = os.getenv("OLLAMA_DEFAULT_MODEL", "qwen3.5:27b-q8_0")
    # 模型加载后常驻内存时长
    ollama_keep_alive: str = os.getenv("OLLAMA_KEEP_ALIVE", "30m")
    # Ollama接口请求超时秒数
    ollama_request_timeout_seconds: int = int(os.getenv("OLLAMA_REQUEST_TIMEOUT_SECONDS", "600"))
    # Chat 流式请求的三层超时：首事件、相邻事件闲置、整次模型生成总时长。
    chat_first_token_timeout_seconds: float = float(os.getenv("CHAT_FIRST_TOKEN_TIMEOUT_SECONDS", "120"))
    chat_stream_idle_timeout_seconds: float = float(os.getenv("CHAT_STREAM_IDLE_TIMEOUT_SECONDS", "120"))
    chat_stream_total_timeout_seconds: float = float(os.getenv("CHAT_STREAM_TOTAL_TIMEOUT_SECONDS", "900"))
    # 生成任务的配额与浏览器订阅数量无关；时限覆盖上下文/工具和最终回答。
    chat_run_queue_seconds: int = int(os.getenv("CHAT_RUN_QUEUE_SECONDS", "300"))
    chat_run_total_seconds: int = int(os.getenv("CHAT_RUN_TOTAL_SECONDS", "900"))
    chat_run_auto_stall_attempts: int = max(1, int(os.getenv("CHAT_RUN_AUTO_STALL_ATTEMPTS", "3")))
    chat_run_max_output_tokens: int = int(os.getenv("CHAT_RUN_MAX_OUTPUT_TOKENS", "8192"))
    context_input_margin_percent: int | None = field(default_factory=_context_input_margin_percent)
    provider_model_token_limits: str = os.getenv("PROVIDER_MODEL_TOKEN_LIMITS", "[]")
    summary_source_token_target: int = int(os.getenv("SUMMARY_SOURCE_TOKEN_TARGET", "8192"))
    tool_run_headroom_percent: int = field(default_factory=_tool_run_headroom_percent)
    auto_target_rounds: int = field(default_factory=lambda: _auto_limit("AUTO_TARGET_ROUNDS", 30, 2, 256))
    auto_target_calls: int = field(default_factory=lambda: _auto_limit("AUTO_TARGET_CALLS", 24, 1, 512))
    auto_calls_per_plan: int = field(default_factory=lambda: _auto_limit("AUTO_CALLS_PER_PLAN", 8, 1, MAX_CALLS_PER_PLAN))
    auto_parallel_calls: int = field(default_factory=lambda: _auto_limit("AUTO_PARALLEL_CALLS", 3, 1, 16))
    auto_target_seconds: int = field(default_factory=lambda: _auto_limit("AUTO_TARGET_SECONDS", 120, 1, 900))
    auto_max_seconds: int = field(default_factory=lambda: _auto_limit("AUTO_MAX_SECONDS", 240, 1, 900))
    auto_stagnant_limit: int = field(default_factory=lambda: _auto_limit("AUTO_STAGNANT_LIMIT", 3, 1, 16))
    auto_duplicate_limit: int = field(default_factory=lambda: _auto_limit("AUTO_DUPLICATE_LIMIT", 2, 1, 16))
    auto_productive_threshold: int = field(default_factory=lambda: _auto_limit("AUTO_PRODUCTIVE_THRESHOLD", 2, 2, 16))
    auto_planner_busy_retry: bool = field(default_factory=lambda: _env_bool("AUTO_PLANNER_BUSY_RETRY", True))
    agent_planner_output_token_target: int = int(os.getenv("AGENT_PLANNER_OUTPUT_TOKEN_TARGET", "1400"))
    agent_planner_total_token_limit: int = int(os.getenv("AGENT_PLANNER_TOTAL_TOKEN_LIMIT", "524288"))
    memory_query_embedding_chars: int = int(os.getenv("MEMORY_QUERY_EMBEDDING_CHARS", "2000"))
    knowledge_rerank_document_chars: int = int(os.getenv("KNOWLEDGE_RERANK_DOCUMENT_CHARS", "4000"))
    chat_run_max_chars: int = int(os.getenv("CHAT_RUN_MAX_CHARS", "200000"))
    chat_run_event_max_bytes: int = int(os.getenv("CHAT_RUN_EVENT_MAX_BYTES", "8388608"))
    chat_run_global_concurrency: int = int(os.getenv("CHAT_RUN_GLOBAL_CONCURRENCY", "16"))
    chat_worker_concurrency: int = int(os.getenv("CHAT_WORKER_CONCURRENCY", "4"))
    chat_run_event_retention_days: int = int(os.getenv("CHAT_RUN_EVENT_RETENTION_DAYS", "7"))
    chat_sse_notify_enabled: bool = _env_bool("CHAT_SSE_NOTIFY_ENABLED")
    # Web 事件循环内的 Provider 客户端数量与每个客户端的 HTTP 连接上限。
    provider_client_pool_max_size: int = int(os.getenv("PROVIDER_CLIENT_POOL_MAX_SIZE", "32"))
    provider_client_pool_wait_seconds: float = float(os.getenv("PROVIDER_CLIENT_POOL_WAIT_SECONDS", "10"))
    provider_client_idle_seconds: float = float(os.getenv("PROVIDER_CLIENT_IDLE_SECONDS", "300"))
    provider_http_max_connections: int = int(os.getenv("PROVIDER_HTTP_MAX_CONNECTIONS", "20"))
    provider_http_max_keepalive_connections: int = int(os.getenv("PROVIDER_HTTP_MAX_KEEPALIVE_CONNECTIONS", "10"))

    # JWT鉴权加密密钥，生产环境必须替换
    auth_secret_key: str = os.getenv(
        "AUTH_SECRET_KEY",
        DEFAULT_AUTH_SECRET_KEY,
    )
    # JWT加密算法
    auth_algorithm: str = os.getenv("AUTH_ALGORITHM", "HS256")
    # 登录访问令牌过期时长（分钟）
    auth_access_token_expire_minutes: int = int(
        os.getenv("AUTH_ACCESS_TOKEN_EXPIRE_MINUTES", "10080")
    )

    # 文件上传存储根目录
    upload_dir: str = os.getenv("UPLOAD_DIR", str(ROOT_DIR / "uploads"))
    document_parse_max_chars: int = int(os.getenv("DOCUMENT_PARSE_MAX_CHARS", "2000000"))
    # 所有 Web 实例共享数据库租约；限额不是单进程内的 Semaphore。
    user_chat_concurrency: int = int(os.getenv("USER_CHAT_CONCURRENCY", "2"))
    user_upload_concurrency: int = int(os.getenv("USER_UPLOAD_CONCURRENCY", "2"))
    user_pending_knowledge_jobs: int = int(os.getenv("USER_PENDING_KNOWLEDGE_JOBS", "20"))
    user_upload_storage_bytes: int = int(os.getenv("USER_UPLOAD_STORAGE_BYTES", str(1024 * 1024 * 1024)))
    resource_lease_seconds: int = int(os.getenv("RESOURCE_LEASE_SECONDS", "120"))
    # 知识库向量索引文件存放目录
    knowledge_index_dir: str = os.getenv("KNOWLEDGE_INDEX_DIR", str(ROOT_DIR / "uploads" / "knowledge_indexes"))
    # 单份文档解析最大字符上限
    knowledge_parse_max_chars: int = int(os.getenv("KNOWLEDGE_PARSE_MAX_CHARS", "500000"))
    # 知识库向量化模型请求超时秒数
    knowledge_model_request_timeout_seconds: int = int(os.getenv("KNOWLEDGE_MODEL_REQUEST_TIMEOUT_SECONDS", "60"))
    knowledge_evidence_coverage_enabled: bool = _env_bool("KNOWLEDGE_EVIDENCE_COVERAGE_ENABLED", False)
    knowledge_query_expansion_enabled: bool = field(default_factory=lambda: _env_bool("KNOWLEDGE_QUERY_EXPANSION_ENABLED"))
    # 知识库检索上下文加载超时秒数
    knowledge_context_timeout_seconds: int = int(os.getenv("KNOWLEDGE_CONTEXT_TIMEOUT_SECONDS", "25"))
    # 知识库后台任务：HTTP 只写 PostgreSQL Outbox，独立 Worker 通过 Redis Stream 消费。
    knowledge_redis_url: str = os.getenv("KNOWLEDGE_REDIS_URL", "redis://127.0.0.1:6379/0")
    # Redis 只缓存派生的记忆召回结果；每次命中仍核对 PG 版本、范围与有效期。
    memory_read_cache_enabled: bool = _env_bool("MEMORY_READ_CACHE_ENABLED", True)
    memory_conflict_shadow_enabled: bool = _env_bool("MEMORY_CONFLICT_SHADOW_ENABLED", False)
    memory_redis_url: str = os.getenv("MEMORY_REDIS_URL", os.getenv("KNOWLEDGE_REDIS_URL", "redis://127.0.0.1:6379/0"))
    memory_read_cache_ttl_seconds: int = int(os.getenv("MEMORY_READ_CACHE_TTL_SECONDS", "60"))
    memory_read_cache_max_bytes: int = int(os.getenv("MEMORY_READ_CACHE_MAX_BYTES", "524288"))
    knowledge_job_stream: str = os.getenv("KNOWLEDGE_JOB_STREAM", "stream.aiws.knowledge-jobs")
    knowledge_job_group: str = os.getenv("KNOWLEDGE_JOB_GROUP", "aiws-knowledge-workers")
    knowledge_job_lease_seconds: int = int(os.getenv("KNOWLEDGE_JOB_LEASE_SECONDS", "90"))
    knowledge_job_claim_idle_ms: int = int(os.getenv("KNOWLEDGE_JOB_CLAIM_IDLE_MS", "90000"))
    knowledge_job_max_attempts: int = int(os.getenv("KNOWLEDGE_JOB_MAX_ATTEMPTS", "3"))

    # Tavily联网搜索工具API密钥
    tavily_api_key: str = os.getenv("TAVILY_API_KEY", "")
    # 高德地图API密钥
    amap_api_key: str = os.getenv("AMAP_API_KEY", "")
    # 公开资料 MCP 的可选服务端凭据；是否共享仍由环境 fallback 开关决定。
    exa_api_key: str = os.getenv("EXA_API_KEY", "")
    context7_api_key: str = os.getenv("CONTEXT7_API_KEY", "")
    # MinerU PDF解析服务token
    mineru_api_token: str = os.getenv("MINERU_API_TOKEN", "")
    # 是否允许用户未配置凭据时回退使用服务端.env里的工具凭据；多用户生产环境建议关闭
    allow_env_tool_credential_fallback: bool = _env_bool("ALLOW_ENV_TOOL_CREDENTIAL_FALLBACK", False)
    # MinerU异步任务轮询总超时秒数
    mineru_poll_timeout_seconds: int = int(os.getenv("MINERU_POLL_TIMEOUT_SECONDS", "300"))
    # MinerU任务状态轮询间隔（秒，支持小数）
    mineru_poll_interval_seconds: float = float(os.getenv("MINERU_POLL_INTERVAL_SECONDS", "3"))
    # 受信任的进程内只读插件。仅按名称许可，不接受模块路径。
    trusted_tool_plugins: str = field(default_factory=lambda: os.getenv("AIWS_TRUSTED_TOOL_PLUGINS", ""))
    trusted_agent_plugins: str = field(default_factory=lambda: os.getenv("AIWS_TRUSTED_AGENT_PLUGINS", ""))
    # 第三方外部工具通用请求超时秒数
    external_tool_timeout_seconds: int = int(os.getenv("EXTERNAL_TOOL_TIMEOUT_SECONDS", "8"))
    # 单次 MCP JSON/SSE 响应最大字节数，防止不可信 Server 用超大响应耗尽内存或撑爆 Trace。
    mcp_max_response_bytes: int = int(os.getenv("MCP_MAX_RESPONSE_BYTES", str(1024 * 1024)))
    # 默认禁止用户添加的 MCP Server 访问回环、私网和云元数据地址；本地单用户部署可显式开启。
    allow_private_mcp_servers: bool = _env_bool("ALLOW_PRIVATE_MCP_SERVERS", False)
    # 用户存储密钥等敏感信息的加密密钥
    secret_encryption_key: str = os.getenv("SECRET_ENCRYPTION_KEY", "")

    @property
    def team_mode(self) -> bool:
        return os.getenv("AIWS_TEAM_MODE") == "1"

    @property
    def schedule_grace_minutes(self) -> int | None:
        raw = os.getenv("AIWS_SCHEDULE_GRACE_MINUTES", "").strip()
        if not raw:
            return None
        if not raw.isascii() or not raw.isdecimal() or int(raw) <= 0:
            raise ValueError("AIWS_SCHEDULE_GRACE_MINUTES 必须是正整数或留空")
        return int(raw)

    @property
    def personal_followup(self) -> bool:
        return _env_bool("AIWS_PERSONAL_FOLLOWUP")

    @property
    def personal_followup_learning(self) -> bool:
        return self.personal_followup and _env_bool("AIWS_PERSONAL_FOLLOWUP_LEARNING")

    # 只读属性：拼接生成SQLAlchemy数据库连接字符串
    @property
    def sqlalchemy_database_uri(self) -> str:
        auth = self.postgres_user
        # 存在密码则拼接账号:密码格式
        if self.postgres_password:
            auth = f"{auth}:{self.postgres_password}"
        # 组装完整postgres连接地址
        return (
            f"postgresql+psycopg://{auth}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

# 全局单例配置对象，项目各处直接导入使用
settings = Settings()


def validate_runtime_security_settings(config: Settings = settings) -> None:
    """在启动时拒绝不安全的生产配置，避免等到首次使用凭据才发现问题。"""

    if config.app_env != "production":
        return
    secret = config.auth_secret_key.strip()
    if secret in {"", DEFAULT_AUTH_SECRET_KEY, "change-this-to-a-long-random-string"} or len(secret) < 32:
        raise RuntimeError("生产环境必须配置至少 32 个字符的独立 AUTH_SECRET_KEY")
    encryption_key = config.secret_encryption_key.strip()
    if len(encryption_key) < 32 or encryption_key == secret:
        raise RuntimeError("生产环境必须配置至少 32 个字符且不同于 AUTH_SECRET_KEY 的 SECRET_ENCRYPTION_KEY")
    if not config.cors_allowed_origins or "*" in config.cors_allowed_origins:
        raise RuntimeError("生产环境 CORS_ALLOWED_ORIGINS 必须明确指定前端来源")
