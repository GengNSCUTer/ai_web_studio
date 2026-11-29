"""共享工具调用的身份、校验、执行会话和业务回执。"""

from dataclasses import dataclass
from contextvars import ContextVar
from contextlib import nullcontext
from sqlalchemy import select
from sqlalchemy.orm import Session
from typing import Any

from app.models.chat_run import ChatRun
from app.models.agent_runtime import AgentApproval, AgentArtifact, FileRevision
from app.models.project_file import ProjectFile
from app.services.workspace_file_provenance import content_hash
from app.services.agent_artifact_store import AgentArtifactStore, ArtifactStoreError
from app.services.runtime_lease import aware, utcnow
from app.services.tools.quality import is_usable_tool_result, quality_status_for_result
from app.services.tools.schemas import tool_execution_snapshot


# Executor只依赖通用调用上下文；具体Chat/固定任务协调器决定何时绑定。
current_invocation_runtime = ContextVar("current_invocation_runtime", default=None)


class InvocationRuntimeError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class InvocationIdentity:
    """业务身份包含租户、运行与步骤，不能仅以模型生成的call_id判断复用。"""

    user_id: str
    project_id: str | None
    run_id: str
    step_id: str
    call_id: str
    tool_key: str
    arguments_hash: str

    @classmethod
    def from_step(cls, run, step):
        owner_id = step.chat_run_id if isinstance(run, ChatRun) else step.run_id
        if not run.id or not run.user_id or not step.id or owner_id != run.id:
            raise InvocationRuntimeError("invocation_scope_conflict", "调用步骤不属于当前运行。")
        return cls(run.user_id, run.project_id, run.id, step.id, step.call_id,
                   step.tool_key, step.arguments_hash)


@dataclass(frozen=True)
class InvocationRecoveryPolicy:
    """由服务端定义推导，外部响应/模型声明不能开放幂等写入或对账。"""

    retry_policy: str
    idempotency_policy: str
    reconciliation_policy: str

    @classmethod
    def for_tool(cls, definition):
        if definition.read_only and definition.risk_level == "low":
            return cls("bounded_read_only", "not_required", "reuse_committed_result")
        # 目前没有经过审核的外部幂等/对账写接口；不因添加分类就假装支持。
        return cls("never_automatically", "unsupported", "manual_confirmation")

    @property
    def allows_unknown_result_retry(self):
        return self.retry_policy == "bounded_read_only"


@dataclass(frozen=True)
class InvocationOutcome:
    step_status: str
    result_status: str
    quality_status: str
    result_semantics: str
    dependency_ready: bool

    @classmethod
    def from_result(cls, result):
        quality = quality_status_for_result(result)[0]
        usable = is_usable_tool_result(result)
        semantics = str(getattr(result, "result_semantics", "evidence") or "evidence")
        if result.status == "confirmation_required":
            status = "waiting_approval"
        elif usable:
            status = "succeeded"
        elif result.status == "success" and semantics == "approval_draft" and quality == "valid":
            status = "preview"
        else:
            status = "failed"
        return cls(status, result.status, quality, semantics, usable)


@dataclass(frozen=True)
class InvocationRecoveryDecision:
    action: str
    code: str
    reason: str


class ToolInvocationRuntime:
    """协调器共享的身份、尝试和产物提交协议，无独立commit与网络重试。"""

    @staticmethod
    def validate_arguments(definition, arguments, *, validator=None):
        from app.services.tools.validation import ToolSchemaValidator

        validator = validator or ToolSchemaValidator()
        if not isinstance(arguments, dict):
            return validator.validate(definition=definition, arguments=arguments), None
        defaults = dict(definition.adapter.get("default_arguments") or {})
        fixed = dict(definition.adapter.get("fixed_arguments") or {})
        validated = validator.validate(definition=definition, arguments={**defaults, **arguments, **fixed})
        return {key: value for key, value in validated.items() if key not in fixed}, validated

    @staticmethod
    async def execute_scoped(call, *, executor=None, sessions=None, factory=None, checkpoint=None):
        """主调用、备用调用和后台调用使用独立执行会话。"""
        if sessions is None and getattr(executor, "db", None) is not None:
            bind = executor.db.get_bind()
            sessions = lambda: Session(bind)
        with sessions() if sessions else nullcontext(None) as db:
            if factory is not None:
                scoped = factory(db)
            elif db is not None:
                scoped = executor.for_task(db)
            else:
                scoped = executor
            return await (checkpoint(scoped.execute, call) if checkpoint else scoped.execute(call))

    @classmethod
    def resolve_verified_artifact(cls, db, run, step, artifact, *, executor, definition, call,
                                  snapshot, decode, sources, check_revision=True, verify_access=True):
        cls.validate_artifact(run, step, artifact)
        cls.verify_artifact_content(artifact)
        if definition is None:
            raise InvocationRuntimeError("tool_missing", "工具已不可用。")
        cls.verify_snapshot(definition, snapshot)
        try:
            result = decode(artifact.content_json)
            evidence = sources(result)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise InvocationRuntimeError("artifact_integrity_conflict", "工具产物无法读取。") from exc
        require_access = verify_access(result) if callable(verify_access) else verify_access
        if require_access and not cls.reuse_allowed(db, executor, executor.credential_resolver, definition, call):
            raise InvocationRuntimeError("artifact_permission_changed", "当前权限、凭据或资源范围已变化。")
        cls.validate_sources(db, run, evidence, check_revision=check_revision)
        return result

    @staticmethod
    def verify_snapshot(definition, stored_snapshot):
        if not isinstance(stored_snapshot, dict) or not stored_snapshot.get("fingerprint"):
            raise InvocationRuntimeError("tool_snapshot_missing", "调用缺少工具执行快照。")
        if stored_snapshot != tool_execution_snapshot(definition):
            raise InvocationRuntimeError("tool_snapshot_mismatch", "工具定义或安全约束已变化。")

    @staticmethod
    def validate_artifact(run, step, artifact):
        identity = InvocationIdentity.from_step(run, step)
        try:
            AgentArtifactStore.validate_scope(run, step, artifact)
        except ArtifactStoreError as exc:
            raise InvocationRuntimeError("artifact_scope_conflict", str(exc)) from exc
        return identity

    @classmethod
    def reconcile(cls, run, step, definition, *, artifact=None, artifact_expected=False,
                  active_owner=None, active_version=None):
        """基于当前业务事实作恢复决定；调用方须先复核租约与当前授权。"""
        InvocationIdentity.from_step(run, step)
        if definition is None:
            return InvocationRecoveryDecision("block", "tool_missing", "工具已不可用，不能恢复或复用旧结果。")
        if artifact is not None:
            cls.validate_artifact(run, step, artifact)
            cls.verify_artifact_content(artifact)
            return InvocationRecoveryDecision("reuse", "committed_result", "复用已提交结果快照。")
        if artifact_expected or step.status == "succeeded":
            return InvocationRecoveryDecision("block", "committed_result_missing", "已提交步骤缺少对应结果，请先对账。")
        if int(step.attempts or 0) > 0 and not InvocationRecoveryPolicy.for_tool(definition).allows_unknown_result_retry:
            return InvocationRecoveryDecision("block", "side_effect_unknown", "该步骤的副作用结果未确认，已停止自动重放，请核实审批或产物。")
        if (active_owner is not None and step.status == "running" and step.attempts
                and step.lease_version == active_version):
            return InvocationRecoveryDecision("block", "invocation_inflight", "同一执行权下已有相同调用正在执行，不能并发重复发送。")
        if int(step.attempts or 0) >= int(step.max_attempts or 0):
            return InvocationRecoveryDecision("block", "attempts_exhausted", "该步骤已达到恢复尝试上限。")
        return InvocationRecoveryDecision("execute", "new_or_retryable", "允许在当前预算内执行。")

    @staticmethod
    def verify_artifact_content(artifact):
        try:
            AgentArtifactStore.verify_content(artifact)
        except ArtifactStoreError as exc:
            raise InvocationRuntimeError("artifact_integrity_conflict", str(exc)) from exc

    @staticmethod
    def reuse_allowed(db, executor, resolver, definition, call):
        """复用同样受当前动作范围、项目配置、凭据与文件ACL约束。"""
        from app.models.project_file import ProjectFile
        from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider
        if not definition.enabled_by_default or not executor.action_guard.check(definition, call.arguments).allowed:
            return False
        if (not definition.read_only and not definition.private_artifact_output
                and resolver.get_workspace_permission_mode(project_id=executor.project_id) == "read_only"):
            return False
        if not resolver.is_tool_enabled_for_workspace(project_id=executor.project_id, tool_key=call.tool_key):
            return False
        if definition.credential_required or definition.credential_optional:
            credential = resolver.resolve(user_id=executor.user_id, provider_key=definition.credential_provider)
            if not credential.is_enabled and not (definition.credential_optional and credential.source in {"missing", "env_fallback_disabled"}):
                return False
        if call.arguments.get("file_id"):
            item = db.get(ProjectFile, str(call.arguments["file_id"]), populate_existing=True)
            if (not item or item.user_id != executor.user_id or item.project_id != executor.project_id
                    or WorkspaceFileToolProvider.is_sensitive_file_name(item.file_name)):
                return False
        if call.arguments.get("artifact_id"):
            item = db.get(AgentArtifact, str(call.arguments["artifact_id"]), populate_existing=True)
            run = AgentArtifactStore(db).owner(item) if item else None
            if not item or not run or item.user_id != executor.user_id or run.user_id != executor.user_id or run.project_id != executor.project_id:
                return False
        return True

    @staticmethod
    def validate_sources(db, chat, sources, *, check_revision=False):
        checked_files = set()
        for source in sources:
            approval_id = source.metadata.get("approval_id")
            if approval_id and not source.metadata.get("applied"):
                approval = db.get(AgentApproval, approval_id, populate_existing=True)
                if not approval or approval.status != "pending" or aware(approval.expires_at) <= utcnow():
                    raise ValueError("审批状态已变化，请查看当前审批或文件版本，不复用旧等待说明")
            if source.provider == "agent_runtime" and source.source_type in {"agent_artifact_read", "agent_artifact_list"}:
                raw = source.metadata.get("raw") or {}
                refs = raw.get("artifacts", ()) if source.source_type == "agent_artifact_list" else [source.metadata]
                store = AgentArtifactStore(db)
                for ref in refs:
                    artifact = db.get(AgentArtifact, ref.get("artifact_id"), populate_existing=True) if ref.get("artifact_id") else None
                    owner = store.owner(artifact) if artifact else None
                    if (not owner or (owner.user_id, owner.project_id) != (chat.user_id, chat.project_id)
                            or artifact.content_hash != ref.get("content_hash") or not store.reusable(owner, artifact, max_age_hours=720)):
                        raise InvocationRuntimeError("artifact_scope_changed", "引用的历史产物已失效。")
            if source.source_type not in {"workspace_file_read", "workspace_csv_profile"} or source.provider != "workspace":
                continue
            file_id, expected_hash = source.metadata.get("file_id"), source.metadata.get("content_hash")
            if not isinstance(file_id, str) or not isinstance(expected_hash, str) or not chat.project_id:
                raise InvocationRuntimeError("artifact_scope_changed", "文件证据缺少有效的来源版本")
            if (file_id, expected_hash) not in checked_files:
                item = db.scalar(select(ProjectFile).where(ProjectFile.id == file_id,
                    ProjectFile.user_id == chat.user_id, ProjectFile.project_id == chat.project_id)
                    .execution_options(populate_existing=True))
                if item is None:
                    raise InvocationRuntimeError("artifact_scope_changed", "文件证据范围已变化")
                if content_hash(item.parsed_text or "") != expected_hash:
                    raise InvocationRuntimeError("artifact_scope_changed", "文件证据正文已变化，不能复用旧结果")
                if check_revision:
                    latest = db.scalar(select(FileRevision.id).where(FileRevision.project_file_id == file_id)
                                       .order_by(FileRevision.revision_number.desc()).limit(1))
                    if latest != source.metadata.get("revision_id"):
                        raise InvocationRuntimeError("artifact_scope_changed", "文件版本已变化，不能复用旧结果")
                checked_files.add((file_id, expected_hash))

    @staticmethod
    def start_attempt(run, step, *, owner, lease_version, lease_expires_at):
        identity = InvocationIdentity.from_step(run, step)
        if (not owner or lease_version < 1 or lease_expires_at is None
                or aware(lease_expires_at) <= utcnow()):
            raise InvocationRuntimeError("invalid_invocation_lease", "调用缺少有效执行权。")
        if step.status not in {"planned", "pending", "running"}:
            raise InvocationRuntimeError("invocation_already_terminal", "调用已收口，不能重新开始。")
        if int(step.attempts or 0) >= int(step.max_attempts or 0):
            raise InvocationRuntimeError("attempts_exhausted", "调用已达到最大执行尝试次数。")
        now = utcnow()
        step.attempts = int(step.attempts or 0) + 1
        step.status, step.lease_version = "running", lease_version
        step.started_at = step.started_at or now
        return identity

    @classmethod
    def create_artifact(cls, db, *, run, step, content_json, artifact_type="tool_result",
                        preview="", max_chars=None, max_bytes=None, prompt_state="stored"):
        """调用方已核对当前租约；产物与Step/事件状态必须在同一事务提交。"""
        InvocationIdentity.from_step(run, step)
        if not isinstance(content_json, str):
            raise InvocationRuntimeError("artifact_serialization_failed", "产物必须是已安全编码的JSON文本。")
        if ((max_chars is not None and len(content_json) > max_chars)
                or (max_bytes is not None and len(content_json.encode("utf-8")) > max_bytes)):
            raise InvocationRuntimeError("artifact_too_large", "产物超过持久化大小限制。")
        try:
            return AgentArtifactStore(db).create(run=run, step=step, artifact_type=artifact_type,
                content_json=content_json, preview=preview, prompt_state=prompt_state,
                max_chars=max_chars, max_bytes=max_bytes)
        except ArtifactStoreError as exc:
            raise InvocationRuntimeError("artifact_serialization_failed", str(exc)) from exc

    @staticmethod
    def result_payload(call, result, events) -> dict[str, Any]:
        """供业务产物展示/绑定的通用脱敏表示，恢复的类型编码由协调器选择。"""
        return {"call_id": call.call_id, "tool_key": call.tool_key,
            "sources": [source.to_public_dict() for source in result.sources],
            "events": [event.to_public_dict() for event in events], "elapsed_ms": result.elapsed_ms,
            "quality_status": quality_status_for_result(result)[0],
            "quality_reasons": list(getattr(result, "quality_reasons", []) or [])[:8],
            "quality_metadata": dict(getattr(result, "quality_metadata", {}) or {}),
            "result_semantics": str(getattr(result, "result_semantics", "evidence") or "evidence")}
