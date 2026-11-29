from __future__ import annotations

"""有界、低风险只读工具DAG的持久化业务控制面。

Run、Step和Outbox仍原子提交，Worker领取并续租；新任务的步骤内编排由LangGraph
接管，历史任务复用同一组业务步骤。图位置不替代正式产物/状态，文件写入不进入此队列。
"""

import asyncio
import hashlib
import json
import logging
import os
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from typing import Any, Callable

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.agent_runtime import AgentArtifact, AgentRunAuditEvent, AgentOutboxEvent, AgentRun, AgentStep
from app.models.conversation import Conversation
from app.models.knowledge import KnowledgeRetrievalLog
from app.models.message import Message
from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.models.observability import ChatRuntimeMetric
from app.models.project import Project
from app.models.tool_trace import ToolCallRun, ToolRouteRun
from app.repositories.message_repo import MessageRepository
from app.services.tools.catalog import ToolCatalog
from app.services.tools.bindings import ToolResultBindingError, ToolResultBindingResolver
from app.services.tools.executor import ToolExecutor
from app.services.tools.quality import (
    quality_error_for_result,
    quality_status_for_result,
)
from app.services.tools.schemas import (
    PlannedToolCall,
    ToolResultBinding,
    redact_sensitive_arguments,
    redact_sensitive_text,
    tool_execution_snapshot,
)
from app.services.tools.validation import ToolSchemaValidationError, ToolSchemaValidator
from app.services.tools.workflow import ToolExecutionFailed
from app.services.skill_catalog import SkillCatalog, SkillCatalogError, SkillExecutionContext
from app.services.durable_worker_registry import DurableWorkerRegistry
from app.services.tool_invocation_runtime import InvocationOutcome, InvocationRuntimeError, ToolInvocationRuntime
from app.services.chat_tool_checkpoint import CheckpointLeaseLost, FixedToolCheckpointIdentity
from app.services.chat_tool_runtime import ChatToolStateUnavailable


logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class DurableToolRuntimeError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class FixedToolInternalError(RuntimeError):
    """固定工具的内部执行失败，诊断只保留异常类型。"""


@dataclass(frozen=True)
class DurableStepClaim:
    outbox_event_id: str
    outbox_lease_version: int
    step_id: str


class DurableToolRunService:
    """Creates and observes database-backed read-only Tool workflows."""

    MAX_STEPS = 12
    DEFAULT_MAX_ATTEMPTS = 3
    LEASE_SECONDS = 90

    def __init__(self, db: Session) -> None:
        self.db = db

    @staticmethod
    def _hash(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _adapter_argument_layers(definition: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return adapter-owned defaults and fixed arguments as safe mappings."""

        adapter = definition.adapter if isinstance(definition.adapter, dict) else {}
        defaults = adapter.get("default_arguments") or {}
        fixed = adapter.get("fixed_arguments") or {}
        return (
            dict(defaults) if isinstance(defaults, dict) else {},
            dict(fixed) if isinstance(fixed, dict) else {},
        )

    def enqueue(
        self,
        *,
        user_id: str,
        project_id: str | None,
        conversation_id: str | None,
        assistant_message_id: str | None,
        calls: list[dict[str, Any]],
        idempotency_key: str | None = None,
        skill_key: str | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        handoff_plan_fingerprint: str | None = None,
    ) -> AgentRun:
        if not calls or len(calls) > self.MAX_STEPS:
            raise DurableToolRuntimeError("invalid_step_count", f"Tool Run 需包含 1 到 {self.MAX_STEPS} 个 Step。")
        max_attempts = max(1, min(int(max_attempts), 5))
        self._validate_scope(
            user_id=user_id,
            project_id=project_id,
            conversation_id=conversation_id,
            assistant_message_id=assistant_message_id,
        )
        skill_context: SkillExecutionContext | None = None
        if skill_key:
            try:
                skill_context = SkillCatalog().resolve_for_execution(
                    db=self.db,
                    user_id=user_id,
                    project_id=project_id,
                    skill_key=skill_key,
                )
            except SkillCatalogError as exc:
                raise DurableToolRuntimeError("skill_not_ready", str(exc)) from exc
            if not skill_context.durable_eligible:
                raise DurableToolRuntimeError("skill_not_durable", "该 Skill 不允许进入可恢复只读工作流。")
        catalog = ToolCatalog(db=self.db, user_id=user_id, project_id=project_id)
        validator = ToolSchemaValidator()
        normalized_calls: list[dict[str, Any]] = []
        tool_snapshots: dict[str, dict[str, Any]] = {}
        call_ids: set[str] = set()

        for index, raw in enumerate(calls, start=1):
            if not isinstance(raw, dict):
                raise DurableToolRuntimeError("invalid_step", "每个 Tool Step 必须是对象。")
            tool_key = str(raw.get("tool_key") or "").strip()
            definition = catalog.get_or_none(tool_key)
            if not definition:
                raise DurableToolRuntimeError("unknown_tool", f"未找到工具：{tool_key or 'unknown'}")
            if not definition.read_only or definition.risk_level != "low":
                raise DurableToolRuntimeError(
                    "unsafe_tool_not_supported",
                    f"可恢复队列当前只接受低风险只读工具，{tool_key} 必须走专用审批链路。",
                )
            tool_snapshots[tool_key] = tool_execution_snapshot(definition)
            if skill_context and tool_key not in skill_context.allowed_tool_keys:
                raise DurableToolRuntimeError("skill_scope_violation", f"{tool_key} 不在当前 Skill 的允许范围内。")
            arguments = raw.get("arguments") or {}
            if not isinstance(arguments, dict):
                raise DurableToolRuntimeError("invalid_arguments", f"{tool_key} 的 arguments 必须是对象。")
            depends_on = raw.get("depends_on") or []
            bindings = raw.get("result_bindings") or []
            if not isinstance(depends_on, list) or not all(isinstance(item, str) and item for item in depends_on):
                raise DurableToolRuntimeError("invalid_dependencies", f"{tool_key} 的 depends_on 非法。")
            if not isinstance(bindings, list) or not all(isinstance(item, dict) for item in bindings):
                raise DurableToolRuntimeError("invalid_bindings", f"{tool_key} 的 result_bindings 非法。")
            normalized_bindings: list[dict[str, Any]] = []
            for raw_binding in bindings:
                try:
                    binding = ToolResultBinding(**raw_binding)
                    if not isinstance(binding.required, bool):
                        raise ToolResultBindingError("绑定 required 必须是布尔值。")
                    ToolResultBindingResolver.validate_declaration(binding)
                except (TypeError, ToolResultBindingError) as exc:
                    raise DurableToolRuntimeError("invalid_bindings", str(exc)) from exc
                normalized_bindings.append(
                    {
                        "source_call_id": binding.source_call_id,
                        "source_path": binding.source_path,
                        "target_argument": binding.target_argument,
                        "required": binding.required,
                    }
                )
            bindings = normalized_bindings
            binding_targets = {item["target_argument"] for item in bindings}
            try:
                defaults, fixed_arguments = self._adapter_argument_layers(definition)
                effective_arguments = {**defaults, **arguments, **fixed_arguments}
                arguments = validator.validate(
                    definition=definition,
                    arguments=effective_arguments,
                    deferred_required_fields={item for item in binding_targets if item},
                )
                # Adapter-owned fixed values satisfy the schema but must not be
                # persisted as model-controlled arguments or exposed in traces.
                arguments = {
                    key: value
                    for key, value in arguments.items()
                    if key not in fixed_arguments
                }
            except ToolSchemaValidationError as exc:
                raise DurableToolRuntimeError("schema_invalid", str(exc)) from exc
            if redact_sensitive_arguments(arguments) != arguments:
                # 恢复用参数不是脱敏审计；当前没有加密输入仓，不能悄悄持久化密钥
                # 或在恢复时把***当真值执行。凭据继续由服务端Resolver按用户取用。
                raise DurableToolRuntimeError("sensitive_arguments_not_recoverable",
                    "参数包含不应持久化的敏感值，请使用服务端凭据配置或重新提供非敏感输入。")
            call_id = str(raw.get("call_id") or f"step-{index}").strip()
            if not call_id or len(call_id) > 64:
                raise DurableToolRuntimeError("invalid_call_id", "Tool Run 的 call_id 长度必须为 1 到 64。")
            if call_id in call_ids:
                raise DurableToolRuntimeError("duplicate_call_id", "同一个 Tool Run 内 call_id 必须唯一。")
            call_ids.add(call_id)
            normalized_calls.append(
                {
                    "call_id": call_id,
                    "tool_key": tool_key,
                    "arguments": arguments,
                    "depends_on": depends_on,
                    "result_bindings": bindings,
                }
            )

        for call in normalized_calls:
            if any(dependency not in call_ids or dependency == call["call_id"] for dependency in call["depends_on"]):
                raise DurableToolRuntimeError("invalid_dependencies", "依赖必须引用同一个 Run 内的其他 Step。")
            for binding in call["result_bindings"]:
                source = str(binding.get("source_call_id") or "")
                target = str(binding.get("target_argument") or "")
                if source not in call_ids or not target:
                    raise DurableToolRuntimeError("invalid_bindings", "结果绑定必须声明已有 source_call_id 和 target_argument。")
                if source not in call["depends_on"]:
                    raise DurableToolRuntimeError("invalid_bindings", "结果绑定的来源必须同时列在 depends_on 中。")
        # DAG 可以不按 sequence 声明，但不能让两个 Step 互相等待直到 lease 重试耗尽。
        unresolved = {item["call_id"]: set(item["depends_on"]) for item in normalized_calls}
        ready = [call_id for call_id, dependencies in unresolved.items() if not dependencies]
        resolved_count = 0
        while ready:
            current = ready.pop()
            resolved_count += 1
            for call_id, dependencies in unresolved.items():
                if current in dependencies:
                    dependencies.remove(current)
                    if not dependencies:
                        ready.append(call_id)
        if resolved_count != len(unresolved):
            raise DurableToolRuntimeError("cyclic_dependencies", "Tool DAG 不能包含循环依赖。")

        canonical = self._json(
            {
                "project_id": project_id,
                "conversation_id": conversation_id,
                "assistant_message_id": assistant_message_id,
                "calls": normalized_calls,
                "skill_key": skill_context.skill_key if skill_context else None,
                "skill_version": skill_context.version if skill_context else None,
                "skill_manifest_digest": skill_context.manifest_digest if skill_context else None,
                "max_attempts": max_attempts,
            }
        )
        request_hash = self._hash(canonical)
        if idempotency_key is not None and not idempotency_key.strip():
            raise DurableToolRuntimeError("invalid_idempotency_key", "幂等键不能为空白字符串。")
        key_material = idempotency_key.strip() if idempotency_key is not None else request_hash
        scoped_key = f"durable-tool:{user_id}:{key_material}"[:192]
        existing = self.db.scalars(select(AgentRun).where(AgentRun.idempotency_key == scoped_key).limit(1)).first()
        if existing:
            if self._request_hash(existing) != request_hash:
                raise DurableToolRuntimeError(
                    "idempotency_conflict",
                    "同一个幂等键已绑定到不同的 Tool Run 请求。",
                )
            return existing

        assistant = self.db.get(Message, assistant_message_id) if assistant_message_id else None
        original_task = None
        if assistant and assistant.sequence is not None:
            original_task = self.db.scalar(select(Message.content).where(Message.conversation_id == assistant.conversation_id,
                Message.role == "user", Message.sequence < assistant.sequence).order_by(Message.sequence.desc()).limit(1))
        action_scope = {
            "original_task": original_task or "用户显式提交固定只读工具计划",
            "confirmed_tool_keys": [] if original_task else [item["tool_key"] for item in normalized_calls],
        }
        run = AgentRun(
            user_id=user_id,
            project_id=project_id,
            conversation_id=conversation_id,
            assistant_message_id=assistant_message_id,
            runtime_kind="durable_tool_workflow",
            status="queued",
            input_json=self._json({"calls": normalized_calls, "action_scope": action_scope}),
            planner_state_json=self._json(
                {
                    "mode": "read_only_durable",
                    "runtime_engine": "langgraph_tool_v1",
                    "call_ids": [item["call_id"] for item in normalized_calls],
                    "request_hash": request_hash,
                    "handoff_plan_fingerprint": handoff_plan_fingerprint,
                    "skill": skill_context.to_public_dict() if skill_context else None,
                    "tool_snapshots": tool_snapshots,
                }
            ),
            idempotency_key=scoped_key,
            max_steps=len(normalized_calls),
            current_step=0,
        )
        self.db.add(run)
        try:
            # 并发请求可能在这里先触发幂等键唯一索引，而不是等到
            # commit。必须在 flush 阶段也走同一套“读取已存在 Run”收口逻辑。
            self.db.flush()
        except IntegrityError:
            self.db.rollback()
            existing = self.db.scalars(
                select(AgentRun).where(AgentRun.idempotency_key == scoped_key).limit(1)
            ).first()
            if not existing:
                raise
            if self._request_hash(existing) != request_hash:
                raise DurableToolRuntimeError(
                    "idempotency_conflict",
                    "同一个幂等键已绑定到不同的 Tool Run 请求。",
                )
            return existing
        for sequence, call in enumerate(normalized_calls, start=1):
            arguments_json = self._json(call["arguments"])
            step = AgentStep(
                run_id=run.id,
                sequence=sequence,
                call_id=call["call_id"],
                tool_key=call["tool_key"],
                arguments_json=arguments_json,
                arguments_hash=self._hash(arguments_json),
                status="pending",
                depends_on_json=self._json(call["depends_on"]),
                result_bindings_json=self._json(call["result_bindings"]),
                max_attempts=max_attempts,
                available_at=utcnow(),
            )
            self.db.add(step)
            self.db.flush()
            self.db.add(
                AgentOutboxEvent(
                    event_key=f"agent-step:{run.id}:{step.id}:requested",
                    run_id=run.id,
                    step_id=step.id,
                    payload_json=self._json({"run_id": run.id, "step_id": step.id, "sequence": sequence}),
                    available_at=utcnow(),
                )
            )
        run.state_version = 1
        self._record_audit(run, step=None, observations=[{"type": "run_enqueued", "steps": len(normalized_calls)}])
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            existing = self.db.scalars(select(AgentRun).where(AgentRun.idempotency_key == scoped_key).limit(1)).first()
            if not existing:
                raise
            if self._request_hash(existing) != request_hash:
                raise DurableToolRuntimeError(
                    "idempotency_conflict",
                    "同一个幂等键已绑定到不同的 Tool Run 请求。",
                )
            return existing
        return run

    def _validate_scope(
        self,
        *,
        user_id: str,
        project_id: str | None,
        conversation_id: str | None,
        assistant_message_id: str | None,
    ) -> None:
        project = self.db.get(Project, project_id) if project_id else None
        if project_id and (not project or project.user_id != user_id):
            raise DurableToolRuntimeError("project_not_found", "项目不存在。")

        conversation = self.db.get(Conversation, conversation_id) if conversation_id else None
        if conversation_id and (not conversation or conversation.user_id != user_id):
            raise DurableToolRuntimeError("conversation_not_found", "会话不存在。")
        if project_id and conversation and conversation.project_id != project_id:
            raise DurableToolRuntimeError("scope_mismatch", "会话不属于指定项目。")

        if assistant_message_id and not conversation_id:
            raise DurableToolRuntimeError("scope_mismatch", "关联 assistant message 时必须同时提供 conversation_id。")
        if assistant_message_id:
            message = self.db.get(Message, assistant_message_id)
            if (
                not message
                or message.conversation_id != conversation_id
                or message.role != "assistant"
            ):
                raise DurableToolRuntimeError("assistant_message_not_found", "Assistant 消息不存在。")

    @staticmethod
    def _request_hash(run: AgentRun) -> str | None:
        try:
            state = json.loads(run.planner_state_json or "{}")
        except json.JSONDecodeError:
            return None
        value = state.get("request_hash") if isinstance(state, dict) else None
        return str(value) if value else None

    @staticmethod
    def _verify_execution_snapshot(
        *,
        run: AgentRun,
        step: AgentStep,
        definition: Any,
        db: Session,
    ) -> None:
        """回放或执行前检查工具和 Skill 是否仍是原审核版本。"""
        state = DurableToolRunService._safe_json(run.planner_state_json)
        snapshots = state.get("tool_snapshots") if isinstance(state, dict) else None
        if isinstance(snapshots, dict) and snapshots:
            stored = snapshots.get(step.tool_key)
            if not isinstance(stored, dict) or not stored.get("fingerprint"):
                raise DurableToolRuntimeError("tool_snapshot_missing", "Durable Step 缺少工具执行快照，已拒绝继续。")
            try:
                ToolInvocationRuntime.verify_snapshot(definition, stored)
            except InvocationRuntimeError as exc:
                raise DurableToolRuntimeError(exc.code, "工具定义或安全合同已变化，不能直接回放。") from exc
        # 旧 Run 没有快照时保留兼容读取和既有低风险检查；新的 Run 都会带快照，
        # 审计服务会明确标记 legacy_snapshot，避免把旧数据伪装成完整审计。
        skill = state.get("skill") if isinstance(state, dict) else None
        if not isinstance(skill, dict) or not skill.get("skill_key"):
            return
        expected_version = str(skill.get("version") or "")
        expected_digest = str(skill.get("manifest_digest") or "")
        if not expected_version and not expected_digest:
            return
        try:
            current_skill = SkillCatalog().resolve_for_execution(
                db=db,
                user_id=run.user_id,
                project_id=run.project_id,
                skill_key=str(skill["skill_key"]),
            )
        except SkillCatalogError as exc:
            raise DurableToolRuntimeError("skill_snapshot_mismatch", "Skill 已失效或不再满足审核条件。") from exc
        if current_skill.version != expected_version or current_skill.manifest_digest != expected_digest:
            raise DurableToolRuntimeError("skill_snapshot_mismatch", "Skill 版本或审核摘要已变化，不能直接回放。")

    def claim_next(self, *, owner: str, lease_seconds: int | None = None) -> DurableStepClaim | None:
        now = utcnow()
        ttl = max(15, int(lease_seconds or self.LEASE_SECONDS))
        event = self.db.scalars(
            select(AgentOutboxEvent)
            .join(AgentStep, AgentStep.id == AgentOutboxEvent.step_id)
            .join(AgentRun, AgentRun.id == AgentOutboxEvent.run_id)
            .where(
                AgentRun.runtime_kind == "durable_tool_workflow",
                AgentRun.status.in_(["queued", "running"]),
                # 迟到的重复事件不能把已完成Step改回running；同Step另一个事件
                # 也不能在当前租约有效时抢占，领取判断须同时看业务Step和投递事件。
                or_(AgentStep.status == "pending", and_(AgentStep.status == "running", or_(
                    AgentStep.lease_expires_at.is_(None), AgentStep.lease_expires_at < now,
                    and_(AgentOutboxEvent.status == "running",
                         AgentOutboxEvent.lease_version == AgentStep.lease_version,
                         AgentOutboxEvent.lease_owner == AgentStep.lease_owner,
                         or_(AgentOutboxEvent.lease_expires_at.is_(None), AgentOutboxEvent.lease_expires_at < now))))),
                or_(
                    AgentOutboxEvent.status == "pending",
                    and_(
                        AgentOutboxEvent.status == "running",
                        or_(
                            AgentOutboxEvent.lease_expires_at.is_(None),
                            AgentOutboxEvent.lease_expires_at < now,
                        ),
                    ),
                ),
                or_(AgentOutboxEvent.available_at.is_(None), AgentOutboxEvent.available_at <= now),
            )
            .order_by(AgentOutboxEvent.created_at.asc(), AgentStep.sequence.asc())
            .execution_options(populate_existing=True)
            .with_for_update(skip_locked=True)
            .limit(1)
        ).first()
        if not event:
            return None
        step = self.db.get(AgentStep, event.step_id)
        run = self.db.get(AgentRun, event.run_id)
        if not step or not run:
            event.status = "dead_letter"
            event.error_code = "runtime_state_missing"
            event.dead_lettered_at = now
            self.db.commit()
            return None
        # 新Outbox事件（受控重放/对账补发）的局部计数不能让Step租约倒退，
        # 否则旧事件与新事件都可能出现version=1，旧图在终态后重新通过校验。
        self.db.refresh(step)
        self.db.refresh(run)
        historical_version = self.db.scalar(select(func.max(AgentOutboxEvent.lease_version)).where(
            AgentOutboxEvent.step_id == step.id)) or 0
        event.status = "running"
        event.lease_owner = owner
        event.lease_version = max(int(event.lease_version or 0), int(step.lease_version or 0),
                                  int(historical_version)) + 1
        event.lease_expires_at = now + timedelta(seconds=ttl)
        event.heartbeat_at = now
        event.attempt_count = int(event.attempt_count or 0) + 1
        step.status = "running"
        step.lease_owner = owner
        step.lease_version = event.lease_version
        step.lease_expires_at = event.lease_expires_at
        step.heartbeat_at = now
        step.started_at = step.started_at or now
        run.status = "running"
        run.current_step = max(int(run.current_step or 0), int(step.sequence))
        self.db.commit()
        return DurableStepClaim(event.id, event.lease_version, step.id)

    def renew_claim(
        self,
        *,
        claim: DurableStepClaim,
        owner: str,
        lease_seconds: int | None = None,
    ) -> bool:
        """Extend an active lease without changing the durable state version."""

        now = utcnow()
        ttl = max(15, int(lease_seconds or self.LEASE_SECONDS))
        event = self.db.scalars(
            select(AgentOutboxEvent)
            .where(AgentOutboxEvent.id == claim.outbox_event_id)
            .with_for_update()
            .limit(1)
        ).first()
        if (
            not event
            or event.status != "running"
            or event.lease_owner != owner
            or event.lease_version != claim.outbox_lease_version
        ):
            self.db.rollback()
            return False
        step = self.db.scalars(
            select(AgentStep).where(AgentStep.id == claim.step_id).with_for_update().limit(1)
        ).first()
        if (
            not step
            or step.status != "running"
            or step.lease_owner != owner
            or step.lease_version != claim.outbox_lease_version
        ):
            self.db.rollback()
            return False
        expires_at = now + timedelta(seconds=ttl)
        event.heartbeat_at = now
        event.lease_expires_at = expires_at
        step.heartbeat_at = now
        step.lease_expires_at = expires_at
        self.db.commit()
        return True

    def get_run_snapshot(self, *, run_id: str, user_id: str) -> dict[str, Any] | None:
        run = self.db.scalars(
            select(AgentRun)
            .where(
                AgentRun.id == run_id,
                AgentRun.user_id == user_id,
                AgentRun.runtime_kind == "durable_tool_workflow",
            )
            .limit(1)
        ).first()
        if not run:
            return None
        return {
            "run": run,
            "steps": list(self.db.scalars(select(AgentStep).where(AgentStep.run_id == run.id).order_by(AgentStep.sequence)).all()),
            "latest_audit_event": self.db.scalars(
                select(AgentRunAuditEvent).where(AgentRunAuditEvent.run_id == run.id).order_by(AgentRunAuditEvent.state_version.desc()).limit(1)
            ).first(),
            "artifacts": list(self.db.scalars(select(AgentArtifact).where(AgentArtifact.run_id == run.id).order_by(AgentArtifact.created_at)).all()),
            "outbox_events": list(self.db.scalars(select(AgentOutboxEvent).where(AgentOutboxEvent.run_id == run.id).order_by(AgentOutboxEvent.created_at)).all()),
        }

    def replay_dead_letter(self, *, run_id: str, step_id: str, user_id: str) -> AgentRun:
        """用户显式重放只读死信步骤；永久失败不能静默回到队列。"""
        run = self.db.scalars(
            select(AgentRun)
            .where(
                AgentRun.id == run_id,
                AgentRun.user_id == user_id,
                AgentRun.runtime_kind == "durable_tool_workflow",
            )
            .with_for_update()
            .limit(1)
        ).first()
        step = self.db.scalars(
            select(AgentStep).where(AgentStep.id == step_id, AgentStep.run_id == run_id).with_for_update().limit(1)
        ).first()
        if not run or not step:
            raise DurableToolRuntimeError("run_or_step_not_found", "Tool Run 或 Step 不存在。")
        if step.status != "dead_letter":
            raise DurableToolRuntimeError("step_not_dead_letter", "只有 dead-letter Step 可以受控重放。")
        state = self._safe_json(run.planner_state_json)
        skill = state.get("skill") if isinstance(state, dict) else None
        if isinstance(skill, dict):
            allowed = set(skill.get("allowed_tool_keys") or [])
            if step.tool_key not in allowed:
                raise DurableToolRuntimeError("skill_scope_violation", "历史 Step 已不在 Skill 审核范围内。")
        definition = ToolCatalog(db=self.db, user_id=user_id, project_id=run.project_id).get_or_none(step.tool_key)
        if not definition or not definition.read_only or definition.risk_level != "low":
            raise DurableToolRuntimeError("unsafe_or_missing_tool", "工具已失效或不再满足只读低风险约束。")
        self._verify_execution_snapshot(run=run, step=step, definition=definition, db=self.db)

        # 重放失败上游时同步恢复被依赖阻断的下游；其它独立依赖仍须已成功。
        all_steps = list(
            self.db.scalars(
                select(AgentStep)
                .where(AgentStep.run_id == run.id)
                .with_for_update()
            ).all()
        )
        steps_by_call = {item.call_id: item for item in all_steps}
        replay_steps = [step]
        replay_call_ids = {step.call_id}
        changed = True
        while changed:
            changed = False
            for candidate in all_steps:
                if candidate.call_id in replay_call_ids:
                    continue
                if candidate.status != "skipped" or candidate.error_code != "dependency_failed":
                    continue
                try:
                    dependencies = json.loads(candidate.depends_on_json or "[]")
                except json.JSONDecodeError:
                    continue
                if not isinstance(dependencies, list) or not any(
                    dependency in replay_call_ids for dependency in dependencies
                ):
                    continue
                dependency_steps = [steps_by_call.get(str(dependency)) for dependency in dependencies]
                if any(
                    dependency_step is None
                    or (
                        dependency_step.call_id not in replay_call_ids
                        and dependency_step.status != "succeeded"
                    )
                    for dependency_step in dependency_steps
                ):
                    continue
                replay_steps.append(candidate)
                replay_call_ids.add(candidate.call_id)
                changed = True

        next_version = int(run.state_version or 0) + 1
        now = utcnow()
        observations: list[dict[str, Any]] = []
        for replay_step in replay_steps:
            event = AgentOutboxEvent(
                event_key=f"agent-step:{run.id}:{replay_step.id}:replay:{next_version}",
                run_id=run.id,
                step_id=replay_step.id,
                event_type=(
                    "agent_step.replay_requested"
                    if replay_step.id == step.id
                    else "agent_step.dependency_replay_requested"
                ),
                payload_json=self._json(
                    {
                        "run_id": run.id,
                        "step_id": replay_step.id,
                        "replay": True,
                        "dependency_replay": replay_step.id != step.id,
                    }
                ),
                status="pending",
                available_at=now,
            )
            replay_step.status = "pending"
            replay_step.attempts = 0
            replay_step.error_code = None
            replay_step.error_message = None
            replay_step.dead_lettered_at = None
            replay_step.finished_at = None
            replay_step.available_at = now
            replay_step.lease_owner = None
            replay_step.lease_expires_at = None
            replay_step.heartbeat_at = None
            replay_step.result_json = None
            self.db.add(event)
            self.db.flush()
            observations.append(
                {
                    "type": (
                        "step_replay_requested"
                        if replay_step.id == step.id
                        else "dependent_step_replay_requested"
                    ),
                    "step_id": replay_step.id,
                    "event_id": event.id,
                }
            )
        run.status = "queued"
        run.finished_at = None
        run.state_version = next_version
        projected_message_id = state.get("durable_result_message_id") if isinstance(state, dict) else None
        projected_message = self.db.get(Message, projected_message_id) if isinstance(projected_message_id, str) else None
        if projected_message and projected_message.conversation_id == run.conversation_id:
            message_repo = MessageRepository(self.db)
            conversation = message_repo.lock_conversation(run.conversation_id)
            message_repo.invalidate_summary_for_changes(conversation, [projected_message.id])
            projected_message.content = f"后台任务已重新排队（Run {run.id}）\n\n将重新执行 {len(replay_steps)} 个只读步骤。"
            projected_message.status = "done"
            projected_message.external_sources = self._json([{
                "source_type": "durable_run",
                "provider": "agent_runtime",
                "title": "后台任务已重新排队",
                "display_text": f"可恢复任务 {run.id} 已重新排队",
                "metadata": {"run_id": run.id, "status": "queued"},
            }])
        self._record_audit(run, step=step, observations=observations)
        self.db.commit()
        self.db.refresh(run)
        return run

    def reconcile_orphaned_steps(self, *, user_id: str | None = None, limit: int = 100) -> int:
        """Recreate a delivery intent when non-terminal durable state lost its event.

        It closes the database-side crash/manual-removal window. Existing pending
        or leased events always win, so repeated reconciliation is idempotent.
        """
        now = utcnow()
        query = (
            select(AgentStep)
            .join(AgentRun, AgentRun.id == AgentStep.run_id)
            .where(
                AgentRun.runtime_kind == "durable_tool_workflow",
                AgentStep.status.in_(["pending", "running"]),
            )
            .order_by(AgentStep.created_at.asc())
            .with_for_update(skip_locked=True)
            .limit(max(1, min(int(limit), 500)))
        )
        if user_id:
            query = query.where(AgentRun.user_id == user_id)
        restored = 0
        for step in self.db.scalars(query).all():
            run = self.db.get(AgentRun, step.run_id)
            if not run:
                continue
            events = list(
                self.db.scalars(
                    select(AgentOutboxEvent)
                    .where(AgentOutboxEvent.step_id == step.id)
                    .order_by(AgentOutboxEvent.created_at.desc())
                ).all()
            )
            # A running outbox event remains the single delivery intent even
            # after its lease expires: claim_next() can fence and reclaim it.
            # Creating a second event here would make two events eligible and
            # duplicate an otherwise recoverable read-only execution.
            active = any(event.status in {"pending", "running"} for event in events)
            if active:
                continue
            if step.status == "running" and step.lease_expires_at and step.lease_expires_at >= now:
                continue
            next_version = int(run.state_version or 0) + 1
            event = AgentOutboxEvent(
                event_key=f"agent-step:{run.id}:{step.id}:reconcile:{next_version}",
                run_id=run.id,
                step_id=step.id,
                event_type="agent_step.reconciled",
                payload_json=self._json({"run_id": run.id, "step_id": step.id, "reason": "missing_delivery_intent"}),
                status="pending",
                available_at=now,
            )
            step.status = "pending"
            step.lease_owner = None
            step.lease_expires_at = None
            step.heartbeat_at = now
            run.status = "queued"
            run.finished_at = None
            run.state_version = next_version
            self.db.add(event)
            self.db.flush()
            self._record_audit(run, step=step, observations=[{"type": "step_reconciled", "event_id": event.id}])
            restored += 1
        if restored:
            self.db.commit()
        else:
            self.db.rollback()
        return restored

    def metrics(self, *, user_id: str) -> dict[str, Any]:
        def grouped(model: Any, column: Any) -> dict[str, int]:
            rows = self.db.execute(
                select(column, func.count())
                .join(AgentRun, AgentRun.id == model.run_id)
                .where(
                    AgentRun.user_id == user_id,
                    AgentRun.runtime_kind == "durable_tool_workflow",
                )
                .group_by(column)
            ).all()
            return {str(status): int(count) for status, count in rows}

        chat_metrics = list(
            self.db.scalars(
                select(ChatRuntimeMetric)
                .where(ChatRuntimeMetric.user_id == user_id)
                .order_by(ChatRuntimeMetric.created_at.desc())
                .limit(500)
            ).all()
        )
        parsed_stats: list[dict[str, Any]] = []
        for metric in chat_metrics:
            try:
                value = json.loads(metric.stats_json or "{}")
            except json.JSONDecodeError:
                value = {}
            parsed_stats.append(value if isinstance(value, dict) else {})

        tool_status_rows = self.db.execute(
            select(ToolCallRun.status, func.count())
            .join(ToolRouteRun, ToolRouteRun.id == ToolCallRun.route_run_id)
            .where(ToolRouteRun.user_id == user_id)
            .group_by(ToolCallRun.status)
        ).all()
        skill_route_runs = list(
            self.db.scalars(
                select(ToolRouteRun)
                .where(ToolRouteRun.user_id == user_id)
                .order_by(ToolRouteRun.created_at.desc())
                .limit(500)
            ).all()
        )
        skill_runs_by_key: dict[str, int] = {}
        skill_runs_by_status: dict[str, int] = {}
        skill_tool_calls_by_status: dict[str, int] = {}
        for route_run in skill_route_runs:
            try:
                route_events = json.loads(route_run.events_json or "[]")
            except json.JSONDecodeError:
                route_events = []
            if not isinstance(route_events, list):
                continue
            activation = next(
                (
                    event
                    for event in route_events
                    if isinstance(event, dict) and event.get("type") == "skill_activation"
                ),
                None,
            )
            if not activation:
                continue
            skill_key = str(activation.get("skill_key") or "unknown")
            skill_runs_by_key[skill_key] = skill_runs_by_key.get(skill_key, 0) + 1
            result_event = next(
                (
                    event
                    for event in reversed(route_events)
                    if isinstance(event, dict) and event.get("type") == "skill_result"
                ),
                None,
            )
            skill_status = str((result_event or {}).get("status") or route_run.status or "unknown")
            skill_runs_by_status[skill_status] = skill_runs_by_status.get(skill_status, 0) + 1
            for event in route_events:
                if not isinstance(event, dict) or event.get("type") not in {"tool_call_end", "tool_call_error"}:
                    continue
                call_status = (
                    "success"
                    if event.get("type") == "tool_call_end"
                    else str(event.get("status") or "error")
                )
                skill_tool_calls_by_status[call_status] = skill_tool_calls_by_status.get(call_status, 0) + 1
        rag_logs = list(
            self.db.scalars(
                select(KnowledgeRetrievalLog)
                .where(KnowledgeRetrievalLog.user_id == user_id)
                .order_by(KnowledgeRetrievalLog.created_at.desc())
                .limit(500)
            ).all()
        )
        rag_retrieved = 0
        rag_injected = 0
        for log in rag_logs:
            try:
                diagnostics = json.loads(log.diagnostics_json or "{}")
            except json.JSONDecodeError:
                diagnostics = {}
            if isinstance(diagnostics, dict):
                rag_retrieved += int(diagnostics.get("knowledge_chunks_retrieved", 0) or 0)
                rag_injected += int(diagnostics.get("knowledge_chunks_injected", 0) or 0)

        def sum_stat(key: str) -> int:
            return sum(int(item.get(key, 0) or 0) for item in parsed_stats)

        now = utcnow()
        dead_letter_steps = int(
            self.db.scalar(
                select(func.count()).select_from(AgentStep)
                .join(AgentRun, AgentRun.id == AgentStep.run_id)
                .where(
                    AgentRun.user_id == user_id,
                    AgentRun.runtime_kind == "durable_tool_workflow",
                    AgentStep.status == "dead_letter",
                )
            )
            or 0
        )
        expired_running_events = int(
            self.db.scalar(
                select(func.count()).select_from(AgentOutboxEvent)
                .join(AgentRun, AgentRun.id == AgentOutboxEvent.run_id)
                .where(
                    AgentRun.user_id == user_id,
                    AgentRun.runtime_kind == "durable_tool_workflow",
                    AgentOutboxEvent.status == "running",
                    AgentOutboxEvent.lease_expires_at < now,
                )
            )
            or 0
        )
        durable_skill_runs: dict[str, int] = {}
        for run in self.db.scalars(
            select(AgentRun).where(AgentRun.user_id == user_id, AgentRun.runtime_kind == "durable_tool_workflow")
        ).all():
            state = self._safe_json(run.planner_state_json)
            skill = state.get("skill") if isinstance(state, dict) else None
            if isinstance(skill, dict) and skill.get("skill_key"):
                key = str(skill["skill_key"])
                durable_skill_runs[key] = durable_skill_runs.get(key, 0) + 1
        alerts: list[dict[str, Any]] = []
        if dead_letter_steps:
            alerts.append({"code": "durable_dlq_nonempty", "severity": "warning", "count": dead_letter_steps})
        if expired_running_events:
            alerts.append({"code": "durable_lease_expired", "severity": "warning", "count": expired_running_events})
        worker_health = DurableWorkerRegistry(self.db).summary(user_id=user_id)
        alerts.extend(worker_health["alerts"])

        return {
            "observation_window": {
                "chat_runtime_metrics_max_records": 500,
                "knowledge_retrieval_logs_max_records": 500,
                "skill_route_runs_max_records": 500,
            },
            "runs_by_status": {
                str(status): int(count)
                for status, count in self.db.execute(
                    select(AgentRun.status, func.count())
                    .where(
                        AgentRun.user_id == user_id,
                        AgentRun.runtime_kind == "durable_tool_workflow",
                    )
                    .group_by(AgentRun.status)
                ).all()
            },
            "steps_by_status": grouped(AgentStep, AgentStep.status),
            "outbox_by_status": grouped(AgentOutboxEvent, AgentOutboxEvent.status),
            "artifacts_total": int(
                self.db.scalar(
                    select(func.count())
                    .select_from(AgentArtifact)
                    .join(AgentRun, AgentRun.id == AgentArtifact.run_id)
                    .where(
                        AgentArtifact.user_id == user_id,
                        AgentRun.runtime_kind == "durable_tool_workflow",
                    )
                )
                or 0
            ),
            "tool_calls_by_status": {str(status): int(count) for status, count in tool_status_rows},
            "skill": {
                "runs_by_key": skill_runs_by_key,
                "runs_by_status": skill_runs_by_status,
                "tool_calls_by_status": skill_tool_calls_by_status,
                "durable_runs_by_key": durable_skill_runs,
            },
            "durable_health": {
                "dead_letter_steps": dead_letter_steps,
                "expired_running_events": expired_running_events,
                "workers": worker_health,
                "alerts": alerts,
            },
            "rag": {
                "retrieval_runs": len(rag_logs),
                "chunks_retrieved": rag_retrieved,
                "chunks_injected": rag_injected,
            },
            "chat": {
                "runs_observed": len(chat_metrics),
                "provider_input_tokens": sum_stat("provider_input_tokens"),
                "provider_output_tokens": sum_stat("provider_output_tokens"),
                "provider_cached_input_tokens": sum_stat("provider_cached_input_tokens"),
                "external_sources_retrieved": sum_stat("external_sources_total"),
                "external_sources_injected": sum_stat("external_sources_included"),
                "knowledge_chunks_retrieved": sum_stat("knowledge_chunks_retrieved"),
                "knowledge_chunks_injected": sum_stat("knowledge_chunks_injected"),
            },
        }

    @staticmethod
    def _safe_json(value: str | None) -> dict[str, Any]:
        try:
            parsed = json.loads(value or "{}")
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _record_audit(self, run: AgentRun, *, step: AgentStep | None, observations: list[dict[str, Any]]) -> None:
        self.db.add(
            AgentRunAuditEvent(
                run_id=run.id,
                step_sequence=step.sequence if step else run.current_step,
                state_version=run.state_version,
                details_json=self._json(observations),
            )
        )


class DurableToolWorker:
    """A small worker that can be run repeatedly or under a process supervisor."""

    HEARTBEAT_SECONDS = 30
    RECONCILE_INTERVAL_SECONDS = 30
    MAX_ARTIFACT_CHARS = 200_000

    def __init__(
        self,
        *,
        session_factory: Callable[[], Session],
        owner: str | None = None,
        executor_factory: Callable[..., ToolExecutor] = ToolExecutor,
    ) -> None:
        self.session_factory = session_factory
        self.owner = owner or f"agent-worker:{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"
        if len(self.owner) > 128:
            raise ValueError("Worker ID 不能超过 128 个字符。")
        self.executor_factory = executor_factory
        self._stop_requested = asyncio.Event()
        self.current_step_id: str | None = None

    def request_stop(self) -> None:
        self._stop_requested.set()

    def reconcile(self) -> None:
        with self.session_factory() as db:
            service = DurableToolRunService(db)
            service.reconcile_orphaned_steps(limit=100)

    def _claim(self):
        with self.session_factory() as db:
            return DurableToolRunService(db).claim_next(owner=self.owner)

    async def run_once(self) -> bool:
        if self._stop_requested.is_set():
            return False
        claim = await asyncio.to_thread(self._claim)
        if not claim:
            return False
        self.current_step_id = claim.step_id
        try:
            with self.session_factory() as db:
                await self._execute_claim(db, claim)
        finally:
            self.current_step_id = None
        return True

    async def _execute_claim(self, db: Session, claim: DurableStepClaim) -> None:
        prepared = await asyncio.to_thread(self._prepare_tool_execution, db, claim)
        if prepared is not None:
            executor, call, run, step, event = prepared
            try:
                result, events = await self._execute_with_heartbeat(executor, call, claim)
            except CheckpointLeaseLost:
                return
            except InvocationRuntimeError as exc:
                if exc.code == "attempts_exhausted":
                    await asyncio.to_thread(self._retry_or_dlq, db, run, step, event, claim, str(exc))
                else:
                    await asyncio.to_thread(self._finish_terminal, db, run, step, event, claim, status="failed",
                        error_code=exc.code, error_message=str(exc))
                return
            except ChatToolStateUnavailable:
                await asyncio.to_thread(self._finish_terminal, db, run, step, event, claim, status="failed",
                    error_code="tool_state_unavailable", error_message="固定工具的恢复数据或当前权限不可用。")
                return
            except FixedToolInternalError as exc:
                logger.warning("后台工具执行中止，异常类型 %s", str(exc))
                await asyncio.to_thread(self._finish_terminal, db, run, step, event, claim, status="failed",
                    error_code="tool_internal_error", error_message="工具执行遇到内部错误。")
                return
            await asyncio.to_thread(self._complete_tool_execution, db, claim, run, step, event, call, result, events)

    def _prepare_tool_execution(self, db: Session, claim: DurableStepClaim):
        """短事务校验依赖、版本与权限，返回网络调用所需的请求级对象。"""
        event = db.get(AgentOutboxEvent, claim.outbox_event_id)
        step = db.get(AgentStep, claim.step_id)
        if not event or not step:
            return None
        run = db.get(AgentRun, step.run_id)
        if not run or event.lease_owner != self.owner or event.lease_version != claim.outbox_lease_version:
            return None
        if self._json_object(run.planner_state_json).get("runtime_engine") != "langgraph_tool_v1":
            self._finish_terminal(db, run, step, event, claim, status="failed",
                error_code="unsupported_runtime_version", error_message="任务运行时版本不受当前 Worker 支持，请重新发起任务。")
            return None
        dependency_status = self._dependency_status(db, run.id, step)
        if dependency_status == "waiting":
            self._requeue(
                db,
                run,
                step,
                event,
                claim,
                delay_seconds=2,
                error_code="dependencies_pending",
                error_message="等待依赖 Step 完成。",
                record_audit=False,
            )
            return
        if dependency_status == "blocked":
            self._finish_terminal(
                db, run, step, event, claim, status="skipped", error_code="dependency_failed", error_message="依赖 Step 未成功，当前 Step 不执行。"
            )
            return
        try:
            call = self._build_call(db, run, step)
        except DurableToolRuntimeError as exc:
            self._finish_terminal(db, run, step, event, claim, status="skipped", error_code=exc.code, error_message=str(exc))
            return

        if not self._lock_claim(db, run, step, event, claim):
            return
        executor = self.executor_factory(
            db=db,
            user_id=run.user_id,
            project_id=run.project_id,
            conversation_id=run.conversation_id,
            assistant_message_id=run.assistant_message_id,
            catalog=ToolCatalog(db=db, user_id=run.user_id, project_id=run.project_id),
        )
        checker = executor if isinstance(executor, ToolExecutor) else ToolExecutor(db=db, user_id=run.user_id,
            project_id=run.project_id, catalog=ToolCatalog(db=db, user_id=run.user_id, project_id=run.project_id))
        if isinstance(checker, ToolExecutor):
            # 同会话已绑定的用户原消息优先；没有源会话的API计划是用户显式提交的固定能力范围。
            saved = json.loads(run.input_json)
            frozen_scope = saved.get("action_scope")
            if not isinstance(frozen_scope, dict):
                # 旧任务缺少冻结原任务时不恢复其网络授权，需由用户重新发起。
                frozen_scope = {"original_task": "旧任务缺少动作范围，禁止对外调用", "confirmed_tool_keys": []}
            scope = ActionScope(str(frozen_scope.get("original_task") or ""), frozenset(frozen_scope.get("confirmed_tool_keys") or []))
            checker.action_guard = ToolActionGuard(scope)
            for artifact in db.scalars(select(AgentArtifact).where(AgentArtifact.run_id == run.id, AgentArtifact.user_id == run.user_id)):
                checker.action_guard.remember_sources(json.loads(artifact.content_json).get("sources", []))
        saved_state = self._json_object(step.result_json)
        artifact = db.scalar(select(AgentArtifact).where(AgentArtifact.step_id == step.id,
            AgentArtifact.run_id == run.id, AgentArtifact.user_id == run.user_id).limit(1))
        definition = checker.catalog.get_or_none(call.tool_key)
        try:
            if artifact and saved_state.get("artifact_id") != artifact.id:
                raise InvocationRuntimeError("artifact_state_conflict", "业务产物与步骤状态不一致，需先对账。")
            decision = ToolInvocationRuntime.reconcile(run, step, definition, artifact=artifact,
                artifact_expected=bool(saved_state.get("artifact_id")))
            if decision.action == "reuse":
                if not ToolInvocationRuntime.reuse_allowed(db, checker, checker.credential_resolver, definition, call):
                    raise InvocationRuntimeError("artifact_permission_changed", "当前权限或资源范围不再允许复用结果。")
                self._finish_success(db, run, step, event, claim,
                    json.loads(artifact.content_json), existing_artifact=artifact)
                return
            if decision.action == "block" and decision.code != "attempts_exhausted":
                self._finish_terminal(db, run, step, event, claim, status="failed",
                    error_code=decision.code, error_message=decision.reason)
                return
        except InvocationRuntimeError as exc:
            self._finish_terminal(db, run, step, event, claim, status="failed", error_code=exc.code, error_message=str(exc))
            return
        db.commit()
        return executor, call, run, step, event

    def _complete_tool_execution(self, db, claim, run, step, event, call, result, events):
        """在本事务提交产物、重排或失败。"""
        if result.status == "success":
            if not InvocationOutcome.from_result(result).dependency_ready:
                quality_status, _ = quality_status_for_result(result)
                if quality_status not in {"invalid", "uncertain"}:
                    quality_status = "invalid"
                quality_error = (quality_error_for_result(result) or "工具未返回可用结果。")[:500]
                self._finish_terminal(
                    db,
                    run,
                    step,
                    event,
                    claim,
                    status="failed",
                    error_code=f"tool_result_quality_{quality_status}",
                    error_message=quality_error,
                )
                return
            payload = ToolInvocationRuntime.result_payload(call, result, events)
            self._finish_success(db, run, step, event, claim, payload)
            return
        if result.status in {"skipped", "confirmation_required"}:
            self._finish_terminal(
                db,
                run,
                step,
                event,
                claim,
                status="skipped",
                error_code="tool_not_executable",
                error_message=(result.error_message or "工具不满足可执行条件。")[:500],
            )
            return
        error_message = (result.error_message or "工具调用失败，请稍后重试。")[:500]
        if not result.retryable:
            self._finish_terminal(
                db,
                run,
                step,
                event,
                claim,
                status="failed",
                error_code="permanent_tool_error",
                error_message=error_message,
            )
            return
        self._retry_or_dlq(db, run, step, event, claim, error_message)

    async def _execute_with_heartbeat(
        self,
        executor: ToolExecutor,
        call: PlannedToolCall,
        claim: DurableStepClaim,
    ):
        from app.services.agent_graph.agent_graph import run_fixed_tool

        with self.session_factory() as db:
            event = db.get(AgentOutboxEvent, claim.outbox_event_id)
            if event is None:
                raise CheckpointLeaseLost()
            bind = db.get_bind()
            identity = FixedToolCheckpointIdentity(event.run_id, claim.step_id, event.id,
                self.owner, claim.outbox_lease_version)
        checkpoint = (bind.url, identity) if bind.dialect.name == "postgresql" else None

        async def execute(current_call):
            await asyncio.to_thread(self._start_tool_attempt, claim, identity.run_id)
            try:
                return await executor.execute(current_call)
            except (ToolExecutionFailed, CheckpointLeaseLost, ChatToolStateUnavailable, SQLAlchemyError):
                raise
            except Exception as exc:
                raise FixedToolInternalError(type(exc).__name__) from None

        def check_reuse():
            with self.session_factory() as db:
                run = db.get(AgentRun, identity.run_id)
                if run is None:
                    raise CheckpointLeaseLost()
                catalog = ToolCatalog(db=db, user_id=run.user_id, project_id=run.project_id)
                definition = catalog.get_or_none(call.tool_key)
                checker = ToolExecutor(db=db, user_id=run.user_id, project_id=run.project_id, catalog=catalog)
                if isinstance(executor, ToolExecutor):
                    checker.action_guard = executor.action_guard
                if not definition or not ToolInvocationRuntime.reuse_allowed(db, checker,
                        checker.credential_resolver, definition, call):
                    raise ChatToolStateUnavailable("当前权限不允许复用固定工具结果")

        stop = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat_loop(claim, stop))
        try:
            return await run_fixed_tool(executor, call, execute=execute, checkpoint=checkpoint,
                check_reuse=check_reuse)
        finally:
            stop.set()
            await heartbeat

    def _start_tool_attempt(self, claim, run_id):
        """真正进入 Task 才扣减次数，原生结果回放不会进入这里。"""
        with self.session_factory() as db:
            run = db.get(AgentRun, run_id)
            step = db.get(AgentStep, claim.step_id)
            event = db.get(AgentOutboxEvent, claim.outbox_event_id)
            if not run or not step or not event or not self._lock_claim(db, run, step, event, claim):
                raise CheckpointLeaseLost()
            ToolInvocationRuntime.start_attempt(run, step, owner=self.owner,
                lease_version=claim.outbox_lease_version, lease_expires_at=event.lease_expires_at)
            db.commit()

    async def _heartbeat_loop(self, claim: DurableStepClaim, stop: asyncio.Event) -> None:
        while True:
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.HEARTBEAT_SECONDS)
                return
            except asyncio.TimeoutError:
                try:
                    with self.session_factory() as heartbeat_db:
                        renewed = DurableToolRunService(heartbeat_db).renew_claim(
                            claim=claim,
                            owner=self.owner,
                        )
                except Exception:
                    logger.exception("durable Tool lease heartbeat failed")
                    return
                if not renewed:
                    return

    def _build_call(self, db: Session, run: AgentRun, step: AgentStep) -> PlannedToolCall:
        catalog = ToolCatalog(db=db, user_id=run.user_id, project_id=run.project_id)
        definition = catalog.get_or_none(step.tool_key)
        if not definition or not definition.read_only or definition.risk_level != "low":
            raise DurableToolRuntimeError("unsafe_or_missing_tool", "工具已失效或不再满足只读低风险约束。")
        DurableToolRunService._verify_execution_snapshot(run=run, step=step, definition=definition, db=db)
        state = DurableToolRunService._safe_json(run.planner_state_json)
        skill = state.get("skill") if isinstance(state, dict) else None
        if isinstance(skill, dict):
            allowed = skill.get("allowed_tool_keys")
            if not isinstance(allowed, list) or step.tool_key not in {str(item) for item in allowed}:
                raise DurableToolRuntimeError("skill_scope_violation", "持久化 Step 超出当前 Skill 审核范围。")
        try:
            arguments = json.loads(step.arguments_json or "{}")
            bindings = json.loads(step.result_bindings_json or "[]")
        except json.JSONDecodeError as exc:
            raise DurableToolRuntimeError("invalid_persisted_state", "持久化 Tool Step 格式损坏。") from exc
        if not isinstance(arguments, dict) or not isinstance(bindings, list):
            raise DurableToolRuntimeError("invalid_persisted_state", "持久化 Tool Step 格式损坏。")
        arguments = self._resolve_bindings(db, run, step, arguments, bindings)
        try:
            defaults, fixed_arguments = DurableToolRunService._adapter_argument_layers(definition)
            effective_arguments = {**defaults, **arguments, **fixed_arguments}
            validated_arguments = ToolSchemaValidator().validate(
                definition=definition,
                arguments=effective_arguments,
            )
            arguments = {
                key: value
                for key, value in validated_arguments.items()
                if key not in fixed_arguments
            }
        except ToolSchemaValidationError as exc:
            raise DurableToolRuntimeError("schema_invalid", str(exc)) from exc
        return PlannedToolCall(
            call_id=step.call_id,
            tool_key=definition.tool_key,
            provider=definition.provider,
            category=definition.category,
            display_name=definition.display_name,
            confidence=1.0,
            reason="durable_tool_workflow",
            arguments=arguments,
            depends_on=json.loads(step.depends_on_json or "[]"),
            can_parallel=False,
            result_bindings=[ToolResultBinding(**binding) for binding in bindings],
        )

    def _resolve_bindings(self, db: Session, run: AgentRun, step: AgentStep, arguments: dict[str, Any], bindings: list[dict[str, Any]]) -> dict[str, Any]:
        resolved = dict(arguments)
        resolver = ToolResultBindingResolver()
        for raw in bindings:
            try:
                binding = ToolResultBinding(**raw)
                resolver.validate_declaration(binding)
            except (TypeError, ToolResultBindingError) as exc:
                raise DurableToolRuntimeError("invalid_bindings", "结果绑定格式非法。") from exc
            source_step = db.scalars(
                select(AgentStep).where(AgentStep.run_id == run.id, AgentStep.call_id == binding.source_call_id).limit(1)
            ).first()
            artifact = (
                db.scalars(select(AgentArtifact).where(AgentArtifact.step_id == source_step.id).order_by(AgentArtifact.created_at).limit(1)).first()
                if source_step
                else None
            )
            if not artifact:
                if binding.required:
                    raise DurableToolRuntimeError("required_binding_missing", f"未找到 {binding.target_argument} 所需的上游结果。")
                continue
            try:
                value = resolver.resolve_bound_value(json.loads(artifact.content_json), binding.source_path)
            except (json.JSONDecodeError, ToolResultBindingError) as exc:
                if binding.required:
                    raise DurableToolRuntimeError(
                        "required_binding_missing",
                        f"未找到 {binding.target_argument} 所需的上游结果。",
                    ) from exc
                continue
            resolved[binding.target_argument] = value
        return resolved

    @staticmethod
    def _dependency_status(db: Session, run_id: str, step: AgentStep) -> str:
        dependencies = json.loads(step.depends_on_json or "[]")
        if not dependencies:
            return "ready"
        upstream = list(db.scalars(select(AgentStep).where(AgentStep.run_id == run_id, AgentStep.call_id.in_(dependencies))).all())
        by_call = {item.call_id: item.status for item in upstream}
        if len(by_call) != len(dependencies) or any(status in {"pending", "running", "waiting_approval"} for status in by_call.values()):
            return "waiting"
        if any(status != "succeeded" for status in by_call.values()):
            return "blocked"
        return "ready"

    def _finish_success(self, db: Session, run: AgentRun, step: AgentStep, event: AgentOutboxEvent, claim: DurableStepClaim, payload: dict[str, Any], *, existing_artifact: AgentArtifact | None = None) -> None:
        safe_payload = redact_sensitive_arguments(payload)
        for source in safe_payload.get("sources") or []:
            if not isinstance(source, dict):
                continue
            source["title"] = redact_sensitive_text(source.get("title"))
            source["display_text"] = redact_sensitive_text(source.get("display_text"))
            if source.get("url"):
                source["url"] = redact_sensitive_text(source["url"])
        try:
            content_json = json.dumps(
                safe_payload,
                ensure_ascii=False,
                sort_keys=True,
                allow_nan=False,
            )
        except (TypeError, ValueError):
            self._finish_terminal(
                db,
                run,
                step,
                event,
                claim,
                status="failed",
                error_code="artifact_serialization_failed",
                error_message="工具结果无法安全持久化。",
            )
            return
        if len(content_json) > self.MAX_ARTIFACT_CHARS:
            self._finish_terminal(
                db,
                run,
                step,
                event,
                claim,
                status="failed",
                error_code="artifact_too_large",
                error_message="工具结果超过持久化大小上限。",
            )
            return
        if not self._lock_claim(db, run, step, event, claim):
            return
        preview = self._preview(safe_payload)
        if existing_artifact is None:
            artifact = ToolInvocationRuntime.create_artifact(db, run=run, step=step,
                content_json=content_json, preview=preview, max_chars=self.MAX_ARTIFACT_CHARS)
        else:
            artifact = existing_artifact
            try:
                ToolInvocationRuntime.validate_artifact(run, step, artifact)
            except InvocationRuntimeError as exc:
                db.rollback()
                raise DurableToolRuntimeError(exc.code, "产物范围不匹配") from exc
        step.status = "succeeded"
        step.result_json = json.dumps({"artifact_id": artifact.id, "sources_count": len(safe_payload["sources"])}, ensure_ascii=False)
        step.finished_at = utcnow()
        step.lease_owner = None
        step.lease_expires_at = None
        event.status = "succeeded"
        event.lease_owner = None
        event.lease_expires_at = None
        run.state_version += 1
        # 全局会话关闭了 autoflush，终态查询前必须先刷新 Step 状态。
        db.flush()
        self._update_run_terminal_state(db, run)
        DurableToolRunService(db)._record_audit(run, step=step, observations=[{"type": "step_succeeded", "artifact_id": artifact.id}])
        self._clear_checkpoint(db, step, event)
        db.commit()

    def _finish_terminal(self, db: Session, run: AgentRun, step: AgentStep, event: AgentOutboxEvent, claim: DurableStepClaim, *, status: str, error_code: str, error_message: str) -> None:
        if not self._lock_claim(db, run, step, event, claim):
            return
        step.status = status
        step.error_code = error_code
        step.error_message = error_message
        step.finished_at = utcnow()
        step.lease_owner = None
        step.lease_expires_at = None
        event.status = "succeeded" if status == "skipped" else status
        event.error_code = error_code
        event.error_message = error_message
        event.lease_owner = None
        event.lease_expires_at = None
        run.state_version += 1
        db.flush()
        self._update_run_terminal_state(db, run)
        DurableToolRunService(db)._record_audit(run, step=step, observations=[{"type": f"step_{status}", "error_code": error_code}])
        self._clear_checkpoint(db, step, event)
        db.commit()

    def _retry_or_dlq(self, db: Session, run: AgentRun, step: AgentStep, event: AgentOutboxEvent, claim: DurableStepClaim, message: str) -> None:
        if not self._lock_claim(db, run, step, event, claim):
            return
        now = utcnow()
        if step.attempts >= step.max_attempts:
            step.status = "dead_letter"
            step.error_code = "max_attempts_exhausted"
            step.error_message = message
            step.finished_at = now
            step.dead_lettered_at = now
            step.lease_owner = None
            step.lease_expires_at = None
            event.status = "dead_letter"
            event.error_code = "max_attempts_exhausted"
            event.error_message = message
            event.dead_lettered_at = now
            event.lease_owner = None
            event.lease_expires_at = None
            run.state_version += 1
            db.flush()
            self._update_run_terminal_state(db, run)
            DurableToolRunService(db)._record_audit(run, step=step, observations=[{"type": "step_dead_letter", "error": message}])
            self._clear_checkpoint(db, step, event)
            db.commit()
            return
        delay = min(60, 2 ** max(0, step.attempts - 1))
        self._requeue(db, run, step, event, claim, delay_seconds=delay, error_code="retryable_tool_error", error_message=message)

    def _requeue(
        self,
        db: Session,
        run: AgentRun,
        step: AgentStep,
        event: AgentOutboxEvent,
        claim: DurableStepClaim,
        *,
        delay_seconds: int,
        error_code: str,
        error_message: str,
        record_audit: bool = True,
    ) -> None:
        if not self._lock_claim(db, run, step, event, claim):
            return
        available_at = utcnow() + timedelta(seconds=delay_seconds)
        step.status = "pending"
        step.available_at = available_at
        step.error_code = error_code
        step.error_message = error_message
        step.lease_owner = None
        step.lease_expires_at = None
        event.status = "pending"
        event.available_at = available_at
        event.error_code = error_code
        event.error_message = error_message
        event.lease_owner = None
        event.lease_expires_at = None
        db.flush()
        self._update_run_terminal_state(db, run)
        if record_audit:
            run.state_version += 1
            DurableToolRunService(db)._record_audit(run, step=step, observations=[{"type": "step_requeued", "delay_seconds": delay_seconds, "error_code": error_code}])
        self._clear_checkpoint(db, step, event)
        db.commit()

    @staticmethod
    def _clear_checkpoint(db, step, event):
        # 业务事务成功前保留原生结果；完成或显式重排后同步删除，避免结果保存两份。
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("DELETE FROM aiws_graph.runtime_threads WHERE step_id=:step AND runtime_key=:key"),
                {"step": step.id, "key": f"fixed-tool:{event.id}"})

    def _lock_claim(
        self,
        db: Session,
        run: AgentRun,
        step: AgentStep,
        event: AgentOutboxEvent,
        claim: DurableStepClaim,
    ) -> bool:
        """以数据库当前值拒绝已接管、已过期或已取消任务的旧执行者写入。"""

        from app.services.runtime_lease import owns_live_lease

        run_id = run.id
        locked_event = db.scalars(
            select(AgentOutboxEvent)
            .where(AgentOutboxEvent.id == claim.outbox_event_id)
            .execution_options(populate_existing=True)
            .with_for_update()
            .limit(1)
        ).first()
        if (
            not locked_event
            or locked_event.status != "running"
            or not owns_live_lease(locked_event, owner=self.owner, version=claim.outbox_lease_version)
        ):
            db.rollback()
            return False
        locked_run = db.scalars(
            select(AgentRun)
            .where(AgentRun.id == run_id)
            .execution_options(populate_existing=True)
            .with_for_update()
            .limit(1)
        ).first()
        if not locked_run or locked_run.status not in {"queued", "running"}:
            db.rollback()
            return False
        db.refresh(step)
        if (
            step.status != "running"
            or step.lease_owner != self.owner
            or step.lease_version != claim.outbox_lease_version
        ):
            db.rollback()
            return False
        # 锁定查询可能仍返回identity map里的实例，显式刷新原调用对象以排除旧缓存。
        if locked_event is not event:
            db.refresh(event)
        if locked_run is not run:
            db.refresh(run)
        return True

    @staticmethod
    def _aware(value: datetime) -> datetime:
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)

    @staticmethod
    def _preview(payload: dict[str, Any]) -> str:
        sources = payload.get("sources") or []
        lines = [str(item.get("title") or "Tool result") + ": " + str(item.get("display_text") or "") for item in sources if isinstance(item, dict)]
        return "\n".join(lines)[:4000] or "Tool returned no displayable sources."

    @staticmethod
    def _update_run_terminal_state(db: Session, run: AgentRun) -> None:
        # 多个独立分支可能几乎同时完成；先锁定 Run 行，再判断全部 Step 是否终态，
        # 确保结果消息投影不会出现两个 Worker 同时通过幂等检查的窗口。
        locked_run = db.scalars(
            select(AgentRun).where(AgentRun.id == run.id).with_for_update().limit(1)
        ).first()
        if not locked_run:
            return
        run = locked_run
        statuses = list(db.scalars(select(AgentStep.status).where(AgentStep.run_id == run.id)).all())
        terminal_statuses = {"succeeded", "skipped", "cancelled", "failed", "dead_letter"}
        if statuses and all(status in terminal_statuses for status in statuses):
            if any(status == "dead_letter" for status in statuses):
                run.status = "dead_letter"
            elif all(status == "succeeded" for status in statuses):
                run.status = "succeeded"
            else:
                run.status = "failed"
            run.finished_at = utcnow()
            DurableToolWorker._project_terminal_message(db, run)
        else:
            run.status = "running" if any(status in {"running", "waiting_approval"} for status in statuses) else "queued"
            run.finished_at = None

    @staticmethod
    def _project_terminal_message(db: Session, run: AgentRun) -> None:
        """把 Durable Run 终态可靠投影回原会话，并用 Run 状态保证幂等。

        该消息只面向用户展示，不会再次注入 Planner；完整工具结果仍保存在
        AgentArtifact 中。投影与 Run 终态在同一事务提交，进程崩溃时会一起回滚。
        """
        if not run.conversation_id:
            return
        planner_state = DurableToolWorker._json_object(run.planner_state_json)
        previous_message_id = planner_state.get("durable_result_message_id")
        conversation = db.scalars(
            select(Conversation).where(
                Conversation.id == run.conversation_id,
                Conversation.user_id == run.user_id,
            ).execution_options(populate_existing=True).with_for_update().limit(1)
        ).first()
        if not conversation:
            logger.warning("durable_result_projection_skipped run=%s reason=conversation_missing", run.id)
            return

        steps = list(
            db.scalars(select(AgentStep).where(AgentStep.run_id == run.id).order_by(AgentStep.sequence)).all()
        )
        artifacts = list(
            db.scalars(select(AgentArtifact).where(AgentArtifact.run_id == run.id).order_by(AgentArtifact.created_at)).all()
        )
        if run.status == "succeeded":
            title = "后台任务已完成"
            sections = [artifact.preview.strip() for artifact in artifacts if artifact.preview and artifact.preview.strip()]
            body = "\n\n".join(sections) or "只读工具已执行完成，但没有可展示的文本结果。"
        else:
            title = "后台任务未完成"
            errors = [
                f"Step {step.sequence}（{step.tool_key}）：{step.error_message or step.error_code or step.status}"
                for step in steps
                if step.status not in {"succeeded", "skipped"}
            ]
            body = "\n".join(errors) or "任务未能完成，请打开任务详情查看执行状态。"
            if artifacts:
                body = f"{body}\n\n已完成的只读步骤结果：\n" + "\n\n".join(
                    artifact.preview.strip() for artifact in artifacts if artifact.preview and artifact.preview.strip()
                )
        content = f"{title}（Run {run.id}）\n\n{body}"[:200000]
        external_sources = json.dumps(
            [{
                "source_type": "durable_run",
                "provider": "agent_runtime",
                "title": title,
                "display_text": f"可恢复任务 {run.id} 已收口，状态：{run.status}",
                "metadata": {"run_id": run.id, "status": run.status},
            }],
            ensure_ascii=False,
        )
        message = db.get(Message, previous_message_id) if isinstance(previous_message_id, str) else None
        if message and message.conversation_id != run.conversation_id:
            message = None
        if message:
            if message.content != content:
                MessageRepository(db).invalidate_summary_for_changes(conversation, [message.id])
            message.content = content
            message.external_sources = external_sources
            message.status = "done" if run.status == "succeeded" else "failed"
        else:
            message = Message(
                conversation_id=run.conversation_id,
                role="assistant",
                content=content,
                external_sources=external_sources,
                status="done" if run.status == "succeeded" else "failed",
            )
            MessageRepository(db).create(message)
        planner_state["durable_result_message_id"] = message.id
        planner_state["durable_result_projected_at"] = utcnow().isoformat()
        run.planner_state_json = DurableToolRunService._json(planner_state)

    @staticmethod
    def _json_object(value: str | None) -> dict[str, Any]:
        try:
            parsed = json.loads(value or "{}")
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
