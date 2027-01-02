from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
import hashlib
import json
from enum import Enum
from typing import Any, ClassVar, TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.evidence_context import EvidenceSection


from app.services.tools.sensitive_text import redact_sensitive_text


def _is_sensitive_argument_key(key: Any) -> bool:
    normalized = "".join(c for c in str(key).lower() if c.isascii() and c.isalnum())
    exact = {
        "auth",
        "apikey",
        "accesstoken",
        "refreshtoken",
        "token",
        "password",
        "passwd",
        "secret",
        "credential",
        "authorization",
        "authorizationheader",
        "authheader",
    }
    prefixes = (
        "apikey",
        "accesstoken",
        "refreshtoken",
        "password",
        "passwd",
        "secret",
        "credential",
        "authorization",
        "authheader",
    )
    suffixes = ("token", "password", "passwd", "secret", "credential")
    return (
        normalized in exact
        or normalized.startswith(prefixes)
        or normalized.endswith(suffixes)
    )


class ToolExecutionFeedbackError(RuntimeError):
    """Expected, sanitized tool failure that is safe to show to the planner.

    Adapter and network exceptions must not use this type because they may
    contain endpoints, credentials or raw remote response bodies.
    """


class ToolBusinessRejection(ToolExecutionFeedbackError):
    """受信适配器显式拒绝。仅在能证明操作完全没有生效时声明 no_effect。"""

    def __init__(self, *, no_effect: bool = False):
        self.category = "business_rejected_no_effect" if no_effect is True else "side_effect_unknown"
        super().__init__("工具拒绝了请求，未生效。请核对前置条件。" if no_effect is True
                         else "工具未完成请求，可能已部分生效。请核实状态，不要重发。")


def redact_sensitive_arguments(value: Any) -> Any:
    """递归脱敏参数和元数据，供 Trace、API 响应与持久化复用。

    键名规则可以遮蔽 ``api_key`` 这类显式字段，但远端网页、MCP 或文件
    返回经常把 ``API_KEY=...`` 放进普通 ``content`` 字符串。因此字符串
    叶子节点也必须经过文本规则，避免仅脱敏键名却把秘密正文保留下来。
    """
    if isinstance(value, dict):
        return {
            str(key): "***" if _is_sensitive_argument_key(key) else redact_sensitive_arguments(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_sensitive_arguments(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_sensitive_arguments(item) for item in value)
    if isinstance(value, str):
        return redact_sensitive_text(value)
    return value


@dataclass
class ExternalSource:
    source_type: str
    provider: str
    title: str
    display_text: str
    url: str | None = None
    rank: int | None = None
    score: float | None = None
    used_in_prompt: bool = True
    citation_label: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    _checkpoint_ref: tuple[str, int] | None = field(default=None, repr=False, compare=False)

    _checkpoint_access: dict[str, Any] | None = field(default=None, repr=False)

    def to_public_dict(self) -> dict[str, Any]:
        if self._checkpoint_ref and self._checkpoint_ref[0] == self.metadata.get("read_reference"):
            from app.services.artifact_projection import public_source
            return public_source(self)
        payload = asdict(self)
        payload.pop("_checkpoint_ref")
        payload.pop("_checkpoint_access")
        payload["title"] = redact_sensitive_text(payload.get("title"))
        payload["display_text"] = redact_sensitive_text(payload.get("display_text"))
        payload["url"] = redact_sensitive_text(payload.get("url")) if payload.get("url") else None
        payload["metadata"] = redact_sensitive_arguments(payload.get("metadata") or {})
        return payload


class HostAccess(Enum):
    """只由宿主在安装处理器时声明，清单与请求均没有对应字段。"""

    LOCAL_READ = "local_read"
    NETWORK_READ = "network_read"


@dataclass
class ToolDefinition:
    host_access: ClassVar[HostAccess | None] = None
    plugin_identity: ClassVar[tuple[str, str] | None] = None
    tool_key: str
    provider: str
    category: str
    display_name: str
    description: str
    when_to_use: list[str] = field(default_factory=list)
    when_not_to_use: list[str] = field(default_factory=list)
    input_schema: dict[str, Any] = field(default_factory=dict)
    output_schema: dict[str, Any] = field(default_factory=dict)
    adapter_type: str = "python"
    adapter: dict[str, Any] = field(default_factory=dict)
    source_type: str = "local_manifest"
    risk_level: str = "low"
    fallback_tool_key: str | None = None
    enabled_by_default: bool = True
    read_only: bool = True
    quality_contract: dict[str, Any] = field(default_factory=dict)
    evidence_projection: dict[str, Any] = field(default_factory=dict)

    requires_sandbox_worker: bool = False
    sandbox_session: str | None = None
    managed_authorization: bool = False
    independent_approval: bool = False
    external_network_side_effect: bool = False
    sandbox_workspace_action: bool = False
    precondition: dict[str, Any] = field(default_factory=dict)

    @property
    def private_artifact_output(self) -> bool:
        return self.tool_key == "agent.artifacts.render" and self.adapter_type == "agent_artifact"

    @property
    def credential_provider(self) -> str:
        return str(self.adapter.get("credential_provider") or self.provider)

    @property
    def credential_required(self) -> bool:
        auth_type = str(self.adapter.get("auth_type") or "api_key").strip() or "api_key"
        endpoint_template = str(self.adapter.get("endpoint_template") or "")
        return auth_type != "none" or "{api_key}" in endpoint_template

    @property
    def credential_optional(self) -> bool:
        """公开 MCP 可匿名使用，也可使用账号保存的可选 Header 凭据。"""
        return (
            not self.credential_required
            and self.adapter.get("optional_auth_type") in {"bearer", "api_key_header"}
        )

    def to_public_dict(self) -> dict[str, Any]:
        public = asdict(self)
        if self.precondition.get("kind") == "local_guard":
            public["precondition"] = {k: public["precondition"][k] for k in ("kind", "fields")}
        return public


def tool_execution_snapshot(definition: ToolDefinition) -> dict[str, Any]:
    """返回不含凭据的工具执行身份摘要与稳定指纹。

    Durable Run 不能在回放时盲目使用“当前同名工具”。指纹覆盖会影响
    执行语义和安全边界的字段，但只持久化摘要与哈希，不把 adapter 参数、
    固定租户值或认证配置写入审计记录。
    """
    adapter = definition.adapter if isinstance(definition.adapter, dict) else {}
    adapter_identity = {
        "type": definition.adapter_type,
        "endpoint_template": adapter.get("endpoint_template"),
        "mcp_tool_name": adapter.get("mcp_tool_name"),
        "result_mapper": adapter.get("result_mapper"),
        "canonical_mapper": adapter.get("canonical_mapper"),
        "auth_type": adapter.get("auth_type"),
        "credential_provider": adapter.get("credential_provider"),
        # 值本身不能落库，但值的哈希必须参与指纹，避免租户/工作区等
        # 固定作用域变化后仍被误认为是同一个执行合同。
        "default_arguments_hash": hashlib.sha256(
            json.dumps(adapter.get("default_arguments") or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "fixed_arguments_hash": hashlib.sha256(
            json.dumps(adapter.get("fixed_arguments") or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
    }
    if definition.plugin_identity is not None:
        adapter_identity["plugin"] = definition.plugin_identity
    # 只有声明了可选认证的新工具才加入该字段，不改变既有工具指纹。
    if definition.credential_optional:
        adapter_identity["optional_auth_type"] = adapter["optional_auth_type"]
    canonical = {
        "tool_key": definition.tool_key,
        "provider": definition.provider,
        "category": definition.category,
        "adapter": adapter_identity,
        "source_type": definition.source_type,
        "risk_level": definition.risk_level,
        "read_only": definition.read_only,
        "fallback_tool_key": definition.fallback_tool_key,
        "input_schema": definition.input_schema,
        "output_schema": definition.output_schema,
        "quality_contract": definition.quality_contract,
        "evidence_projection": definition.evidence_projection,
    }
    if definition.precondition:
        canonical["precondition"] = definition.precondition
    if definition.adapter_type == "sandbox":
        canonical["sandbox_capabilities"] = {
            "requires_worker": definition.requires_sandbox_worker,
            "session": definition.sandbox_session,
            "managed_authorization": definition.managed_authorization,
            "independent_approval": definition.independent_approval,
            "external_network_side_effect": definition.external_network_side_effect,
            "workspace_action": definition.sandbox_workspace_action,
            "execution_kind": adapter.get("execution_kind"),
        }
    encoded = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        "tool_key": definition.tool_key,
        "provider": definition.provider,
        "category": definition.category,
        "source_type": definition.source_type,
        "risk_level": definition.risk_level,
        "read_only": bool(definition.read_only),
        "fingerprint": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
    }


@dataclass
class ToolResultBinding:
    source_call_id: str
    source_path: str
    target_argument: str
    required: bool = True


@dataclass
class PlannedToolCall:
    call_id: str
    tool_key: str
    provider: str
    category: str
    display_name: str
    confidence: float
    reason: str
    arguments: dict[str, Any] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)
    can_parallel: bool = True
    result_bindings: list[ToolResultBinding] = field(default_factory=list)
    _argument_ref: tuple[str, str] | None = field(default=None, repr=False)

    def public_arguments(self) -> dict[str, Any]:
        arguments = self.arguments
        if self.tool_key == "agent.artifacts.render" and isinstance(arguments.get("text"), str):
            arguments = {**arguments, "text": f"[正文 {len(arguments['text'])} 字符]"}
        return redact_sensitive_arguments(arguments)

    def to_public_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload.pop("_argument_ref")
        payload["arguments"] = self.public_arguments()
        return payload


@dataclass
class ToolPlan:
    plan_id: str
    router: str
    external_context_allowed: bool
    should_use_tools: bool
    calls: list[PlannedToolCall]
    fallback_tool_key: str | None = None
    original_query: str | None = None
    rewritten_query: str | None = None
    need_more_rounds: bool = False
    execution_mode: str = "sync"
    execution_reason: str = ""
    trace_events: list[dict[str, Any]] = field(default_factory=list)
    agent_action: str = ""
    agent_focus: str = ""
    agent_context: dict[str, Any] = field(default_factory=dict)
    agent_refs: list[int] = field(default_factory=list)
    agent_requirements: list[dict[str, Any]] = field(default_factory=list)
    # 仅服务端保留 Auto 的业务写入标记，不随公开计划输出。
    agent_write_keys: tuple[str, ...] = ()
    agent_repeat_of: int | None = None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "router": self.router,
            "external_context_allowed": self.external_context_allowed,
            "should_use_tools": self.should_use_tools,
            "calls": [call.to_public_dict() for call in self.calls],
            "fallback_tool_key": self.fallback_tool_key,
            "original_query": self.original_query,
            "rewritten_query": self.rewritten_query,
            "need_more_rounds": self.need_more_rounds,
            "execution_mode": self.execution_mode,
            "execution_reason": self.execution_reason,
        }


@dataclass
class ToolTraceEvent:
    type: str
    payload: dict[str, Any]
    _checkpoint_ref: tuple[str, int] | None = field(default=None, repr=False, compare=False)

    def to_public_dict(self) -> dict[str, Any]:
        # 所有 Trace 都是外部上下文的一部分，不能依赖每个调用方都记得手动脱敏。
        public = {"type": self.type, **redact_sensitive_arguments(self.payload)}
        # 执行器生成的凭据来源是固定状态，不是凭据本身。仅恢复已知事件中的
        # 白名单值，保持通用参数脱敏严格，避免外部内容借同名字段暴露秘密。
        source = self.payload.get("credential_source")
        if self.type in {"tool_policy_check", "tool_call_start"} and isinstance(source, str) and source in {
            "user", "env", "missing", "env_fallback_disabled", "user_disabled", "not_required",
        }:
            public["credential_source"] = source
        return public


@dataclass
class ToolCallResult:
    call: PlannedToolCall
    status: str
    sources: list[ExternalSource]
    elapsed_ms: int
    error_message: str | None = None
    # 可预期的校验或资源异常是终态；Provider 或传输层的意外异常仍可由可恢复只读工作流重试。
    retryable: bool = True
    # 仅由执行器根据可信 Adapter 元数据写入，不能相信模型、MCP 文本或远端响应自行声明的语义。
    result_semantics: str = "evidence"
    quality_status: str = "unknown"
    quality_reasons: list[str] = field(default_factory=list)
    quality_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExternalContextResult:
    context_text: str | None
    sources: list[ExternalSource]
    notices: list[str]
    diagnostics: dict[str, Any]
    details: dict[str, Any]
    tool_plan: ToolPlan | None = None
    tool_events: list[ToolTraceEvent] = field(default_factory=list)
    evidence_section: EvidenceSection | None = None
    verify_tool_evidence: Callable[[], Awaitable[None]] | None = None
