from __future__ import annotations

"""后台只读 Agent 的运行投递、调用回执和任务中心业务控制面。"""

import asyncio
import hashlib
import json
import logging
import os
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid4, uuid5
from types import SimpleNamespace
from collections import Counter
from typing import Any

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, TimeoutError as PoolTimeout
import psycopg
from sqlalchemy.orm import Session

from app.services import agent_plugins
from app.models.agent_runtime import AgentRunAuditEvent, AgentOutboxEvent, AgentRun
from app.models.conversation import Conversation
from app.services.agent_artifact_store import AgentArtifactStore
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
    ExternalSource,
    PlannedToolCall,
    ToolResultBinding,
    redact_sensitive_arguments,
    redact_sensitive_text,
    tool_execution_snapshot,
)
from app.services.tools.validation import ToolSchemaValidationError, ToolSchemaValidator
from app.services.skill_catalog import SkillCatalog, SkillCatalogError, SkillExecutionContext
from app.services.durable_worker_registry import DurableWorkerRegistry
from app.services.tool_invocation_runtime import InvocationOutcome, InvocationRuntimeError, ToolInvocationRuntime
from app.services.chat_tool_checkpoint import CheckpointLeaseLost, BackgroundCheckpointIdentity
from app.services.runtime_lease import aware, owns_live_lease, watch_lease


logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class DurableToolRuntimeError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


ENGINE = "langgraph_background_run_v3"
BACKGROUND_PARALLELISM = 4
BACKGROUND_WALL_SECONDS = 900
BACKGROUND_INFRA_RETRIES = 3
TERMINAL_STEPS = {"succeeded", "skipped", "cancelled", "failed", "dead_letter"}


@dataclass(frozen=True)
class BackgroundRunClaim:
    run_id: str
    outbox_id: str
    version: int
    owner: str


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
                    "deadline_at": (utcnow() + timedelta(seconds=BACKGROUND_WALL_SECONDS)).isoformat(),
                    "runtime_engine": ENGINE,
                    "max_attempts": max_attempts,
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
        self.db.add(self._new_delivery(run.id, utcnow()))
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
        step: SimpleNamespace,
        definition: Any,
        db: Session,
    ) -> None:
        """回放或执行前检查工具和 Skill 是否仍是原审核版本。"""
        try:
            ToolInvocationRuntime.verify_recorded_snapshot(db, run, step, definition,
                DurableToolRunService._safe_json(run.planner_state_json))
        except InvocationRuntimeError as exc:
            raise DurableToolRuntimeError(exc.code, str(exc)) from exc

    @staticmethod
    def _new_delivery(run_id, when, *, version=0):
        return AgentOutboxEvent(run_id=run_id, event_key=f"agent-run:{run_id}",
            event_type="agent_run.requested", status="pending", available_at=when, lease_version=version)

    def _delivery(self, run_id, *, lock=False):
        stmt = select(AgentOutboxEvent).where(AgentOutboxEvent.run_id == run_id, AgentOutboxEvent.step_id.is_(None))
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return self.db.scalar(stmt)

    def claim_next(self, *, owner: str, lease_seconds: int | None = None) -> BackgroundRunClaim | None:
        now = utcnow()
        event = self.db.scalar(select(AgentOutboxEvent).join(AgentRun, AgentRun.id == AgentOutboxEvent.run_id)
            .where(AgentOutboxEvent.step_id.is_(None), AgentRun.runtime_kind == "durable_tool_workflow",
                AgentRun.status.in_(("queued", "running")),
                or_(AgentOutboxEvent.status == "pending", and_(AgentOutboxEvent.status == "running",
                    AgentOutboxEvent.lease_expires_at <= now)),
                AgentOutboxEvent.available_at <= now)
            .order_by(AgentOutboxEvent.available_at, AgentOutboxEvent.created_at, AgentOutboxEvent.id)
            .with_for_update(of=AgentOutboxEvent, skip_locked=True).limit(1))
        if not event:
            return None
        from app.services.background_slot import slot_available
        if not slot_available(self.db, now):
            self.db.rollback()
            return None
        run = self.db.get(AgentRun, event.run_id, with_for_update=True, populate_existing=True)
        if run is None or run.status not in {"queued", "running"}:
            self.db.rollback()
            return None
        event.status, event.lease_owner = "running", owner
        event.lease_version += 1
        event.attempt_count += 1
        event.heartbeat_at = now
        event.lease_expires_at = now + timedelta(seconds=max(15, int(lease_seconds or self.LEASE_SECONDS)))
        run.status = "running"
        claim = BackgroundRunClaim(run.id, event.id, event.lease_version, owner)
        self.db.commit()
        return claim

    def locked_claim(self, claim):
        event = self.db.get(AgentOutboxEvent, claim.outbox_id, with_for_update=True, populate_existing=True)
        if not event or event.run_id != claim.run_id or event.step_id is not None or event.status != "running":
            raise CheckpointLeaseLost()
        run = self.db.get(AgentRun, claim.run_id, with_for_update=True, populate_existing=True)
        if (not run or run.status != "running" or run.runtime_kind != "durable_tool_workflow"
                or not owns_live_lease(event, owner=claim.owner, version=claim.version, now=utcnow())):
            raise CheckpointLeaseLost()
        return run, event

    def renew_claim(self, *, claim: BackgroundRunClaim, lease_seconds: int | None = None) -> bool:
        try:
            _, event = self.locked_claim(claim)
        except CheckpointLeaseLost:
            self.db.rollback()
            return False
        now = utcnow()
        event.heartbeat_at = now
        event.lease_expires_at = now + timedelta(seconds=max(15, int(lease_seconds or self.LEASE_SECONDS)))
        self.db.commit()
        return True

    @classmethod
    def initial_calls(cls, run):
        state = cls._safe_json(run.planner_state_json)
        historical = {item["call_id"]: item for item in state.get("completed_calls", [])}
        registered = state.get("tool_attempts", {})
        if run.runtime_kind != "durable_tool_workflow":
            return {item["call_id"]: item for item in state.get("legacy_calls", [])}
        calls = {}
        for sequence, call in enumerate(cls._safe_json(run.input_json).get("calls", []), 1):
            arguments = cls._json(call["arguments"])
            call_id = call["call_id"]
            identity = str(uuid5(NAMESPACE_URL, f"aiws-background:{run.id}:{call_id}"))
            entry = {"id": identity, "run_id": run.id, "sequence": sequence, "call_id": call_id,
                "tool_key": call["tool_key"], "arguments_json": arguments, "arguments_hash": cls._hash(arguments),
                "depends_on": call["depends_on"], "depends_on_json": cls._json(call["depends_on"]),
                "result_bindings_json": cls._json(call["result_bindings"]), "status": "pending",
                "attempt": registered.get(identity, 0), "max_attempts": state.get("max_attempts", cls.DEFAULT_MAX_ATTEMPTS),
                "result_json": None, "available_at": 0, "lease_version": 0, "error_code": None,
                "error_message": None, "started_at": None, "finished_at": None, "dead_lettered_at": None}
            if call_id in historical:
                entry.update(historical[call_id])
            calls[call_id] = entry
        return calls or historical

    @staticmethod
    def step_view(entry):
        values = dict(entry)
        for field in ("available_at", "started_at", "finished_at", "dead_lettered_at"):
            if isinstance(value := entry.get(field), (int, float)):
                values[field] = datetime.fromtimestamp(value, timezone.utc) if value else None
        return SimpleNamespace(**{**values, "attempts": entry["attempt"]})

    def step_views(self, run):
        from app.services.agent_graph.agent_graph import checkpoint_values

        calls = self.initial_calls(run)
        if run.status in {"queued", "running"}:
            runtime = checkpoint_values(self.db, f"background-run:{run.id}") or {}
            calls.update(runtime.get("background_steps", {}))
        return [self.step_view({**entry, "created_at": run.created_at}) for entry in calls.values()]

    @classmethod
    def save_call_summary(cls, run, steps):
        state = cls._safe_json(run.planner_state_json)
        fields = ("id", "call_id", "status", "attempt", "max_attempts", "result_json", "available_at",
                  "lease_version", "error_code", "error_message", "started_at", "finished_at", "dead_lettered_at")
        state["completed_calls"] = [{key: step.get(key) for key in fields} for step in steps.values()]
        run.planner_state_json = cls._json(state)
        run.current_step = sum(step["status"] in TERMINAL_STEPS for step in steps.values())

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
            "steps": self.step_views(run),
            "latest_audit_event": self.db.scalars(
                select(AgentRunAuditEvent).where(AgentRunAuditEvent.run_id == run.id).order_by(AgentRunAuditEvent.state_version.desc()).limit(1)
            ).first(),
            "artifacts": AgentArtifactStore(self.db).for_run(run),
            "outbox_events": list(self.db.scalars(select(AgentOutboxEvent).where(AgentOutboxEvent.run_id == run.id).order_by(AgentOutboxEvent.created_at)).all()),
        }

    def replay_dead_letter(self, *, run_id: str, step_id: str, user_id: str) -> AgentRun:
        """用户显式重放只读死信步骤；永久失败不能静默回到队列。"""
        delivery = self._delivery(run_id, lock=True)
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
        calls = self.initial_calls(run) if run else {}
        views = {entry["id"]: self.step_view(entry) for entry in calls.values()}
        step = views.get(step_id)
        if not run or not step:
            raise DurableToolRuntimeError("run_or_step_not_found", "Tool Run 或 Step 不存在。")
        if run.status not in {"dead_letter", "failed"}:
            raise DurableToolRuntimeError("run_not_terminal", "任务仍有步骤在运行，请等待整个 Run 收口再重放。")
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
        all_steps = list(views.values())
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
        if delivery is None:
            delivery = self._new_delivery(run.id, now, version=max(item.lease_version for item in all_steps))
            self.db.add(delivery)
            self.db.flush()
        delivery.status, delivery.available_at = "pending", now
        delivery.lease_owner = delivery.lease_expires_at = None
        delivery.error_code = delivery.error_message = delivery.dead_lettered_at = None
        state.update(runtime_engine=ENGINE, infrastructure_retries=0, replay_version=state.get("replay_version", 0) + 1,
            deadline_at=(now + timedelta(seconds=BACKGROUND_WALL_SECONDS)).isoformat())
        observations = []
        register = state.get("tool_attempts", {})
        for replay_step in replay_steps:
            register.pop(replay_step.id, None)
            calls[replay_step.call_id].update(status="pending", attempt=0, available_at=now.timestamp(),
                error_code=None, error_message=None, dead_lettered_at=None, finished_at=None, result_json=None)
            observations.append({"type": "step_replay_requested" if replay_step.id == step.id
                else "dependent_step_replay_requested", "step_id": replay_step.id, "event_id": delivery.id})
        run.planner_state_json = self._json(state)
        self.save_call_summary(run, calls)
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

    def reconcile_orphaned_runs(self, *, user_id: str | None = None, limit: int = 100) -> int:
        """只修复缺失的 Run 唤醒记录，已有过期租约由正常领取接管。"""
        pending = select(AgentRun).where(AgentRun.runtime_kind == "durable_tool_workflow",
            AgentRun.status.in_(("queued", "running")), ~select(AgentOutboxEvent.id).where(
                AgentOutboxEvent.run_id == AgentRun.id, AgentOutboxEvent.step_id.is_(None)).exists())
        if user_id is not None:
            pending = pending.where(AgentRun.user_id == user_id)
        restored = 0
        for run in self.db.scalars(pending.order_by(AgentRun.created_at).limit(limit).with_for_update(skip_locked=True)):
            if self._delivery(run.id) is not None:
                continue
            self.db.add(self._new_delivery(run.id, utcnow(), version=run.state_version + 1))
            run.status = "queued"
            run.state_version += 1
            self._record_audit(run, step=None, observations=[{"type": "run_delivery_reconciled"}])
            restored += 1
        self.db.commit()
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
        background_runs = self.db.scalars(select(AgentRun).where(AgentRun.user_id == user_id,
            AgentRun.runtime_kind == "durable_tool_workflow")).all()
        counts = Counter(step.status for run in background_runs for step in self.step_views(run))
        dead_letter_steps = counts["dead_letter"]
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
            "steps_by_status": dict(counts),
            "outbox_by_status": grouped(AgentOutboxEvent, AgentOutboxEvent.status),
            "artifacts_total": AgentArtifactStore(self.db).count_background_results(user_id),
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

    def _record_audit(self, run: AgentRun, *, step: SimpleNamespace | None, observations: list[dict[str, Any]]) -> None:
        self.db.add(
            AgentRunAuditEvent(
                run_id=run.id,
                step_sequence=step.sequence if step else run.current_step,
                state_version=run.state_version,
                details_json=self._json(observations),
            )
        )


class BackgroundAgentWorker:
    """领取 Run 后将编排交给统一图，短事务只提交业务事实。"""

    HEARTBEAT_SECONDS = 30
    RECONCILE_INTERVAL_SECONDS = 30

    def __init__(self, *, session_factory, owner=None, executor_factory=ToolExecutor):
        self.sessions = session_factory
        self.owner = owner or f"agent-worker:{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"
        self.executor_factory = executor_factory
        self.current_run_id = None
        self.stopping = False
        self.active = None

    def request_stop(self):
        self.stopping = True
        if self.active:
            self.active.cancel()

    def reconcile(self):
        with self.sessions() as db:
            DurableToolRunService(db).reconcile_orphaned_runs()

    def _claim(self):
        with self.sessions() as db:
            return DurableToolRunService(db).claim_next(owner=self.owner)

    async def run_once(self) -> bool:
        if self.stopping:
            return False
        claim = await asyncio.to_thread(self._claim)
        if not claim:
            return False
        self.current_run_id = claim.run_id
        stop = asyncio.Event()
        self.active = asyncio.create_task(self.execute_run(claim))
        heartbeat = asyncio.create_task(watch_lease(stop, interval=self.HEARTBEAT_SECONDS,
            renew=lambda: self._renew(claim), lost=self.active.cancel))
        try:
            await self.active
        except asyncio.CancelledError:
            await asyncio.to_thread(self._release, claim, utcnow())
            if not self.stopping and asyncio.current_task().cancelling():
                raise
        except CheckpointLeaseLost:
            pass
        except Exception as exc:
            logger.warning("后台 Agent Run 执行异常，类型 %s", type(exc).__name__)
            retryable = self._transient_failure(exc)
            try:
                await asyncio.to_thread(self._fail_or_retry, claim,
                    "background_infrastructure_error" if retryable else "background_runtime_failed", retryable=retryable)
            except (DBAPIError, psycopg.Error, PoolTimeout):
                logger.warning("后台 Agent 暂时无法写入异常状态，将由租约到期恢复")
        finally:
            stop.set()
            await heartbeat
            self.active = self.current_run_id = None
        return True

    def _renew(self, claim):
        with self.sessions() as db:
            return DurableToolRunService(db).renew_claim(claim=claim)

    async def execute_run(self, claim):
        with agent_plugins.run_scope(resumed=claim.version > 1, role="background") as outcome:
            outcome.status = "interrupted"
            await self._execute_graph(claim, outcome)

    async def _execute_graph(self, claim, outcome):
        from app.services.agent_graph.agent_graph import run_background_graph

        runtime = BackgroundToolInvocation(self.sessions, claim, self.executor_factory)
        with agent_plugins.lifecycle("assemble", "assemble_finish"):
            bind, state, steps = await asyncio.to_thread(runtime.load)
        if state.get("runtime_engine") != ENGINE:
            outcome.status = "failed"
            await asyncio.to_thread(self._fail_or_retry, claim, "unsupported_runtime_version")
            return
        deadline = aware(datetime.fromisoformat(state["deadline_at"]))
        limit = max(0, (deadline - utcnow()).total_seconds())
        identity = BackgroundCheckpointIdentity(claim.run_id, claim.outbox_id, claim.owner, claim.version)
        budget = asyncio.timeout(limit)
        try:
            async with budget:
                with agent_plugins.lifecycle("execution", "execution_finish"):
                    wake_at, steps = await run_background_graph(bind, identity, runtime, steps, time.perf_counter() + limit)
        except TimeoutError:
            if not budget.expired():
                raise
            outcome.status = "expired"
            await asyncio.to_thread(self._fail_or_retry, claim, "background_deadline_exceeded")
            return
        with agent_plugins.lifecycle("commit", "commit_finish") as commit:
            status = await asyncio.to_thread(self._release, claim,
                datetime.fromtimestamp(wake_at, timezone.utc) if wake_at is not None else None, steps)
            if status:
                outcome.status = {"queued": "waiting", "succeeded": "completed"}.get(status, "failed")
            else:
                commit.status = "interrupted"

    def _fail_or_retry(self, claim, code, *, retryable=False):
        with self.sessions() as db:
            try:
                run, event = DurableToolRunService(db).locked_claim(claim)
            except CheckpointLeaseLost:
                return
            state = DurableToolRunService._safe_json(run.planner_state_json)
            failures = state.get("infrastructure_retries", 0) + 1 if retryable else 0
            if retryable:
                state["infrastructure_retries"] = failures
                run.planner_state_json = DurableToolRunService._json(state)
            now = utcnow()
            delay = now + timedelta(seconds=2 ** failures)
            deadline = state.get("deadline_at")
            event.error_code = code
            if retryable and failures <= BACKGROUND_INFRA_RETRIES and deadline and delay < aware(datetime.fromisoformat(deadline)):
                event.status, event.available_at, run.status = "pending", delay, "queued"
            else:
                calls = DurableToolRunService.initial_calls(run)
                from app.services.agent_graph.agent_graph import checkpoint_values

                try:
                    previous = checkpoint_values(db, f"background-run:{run.id}") or {}
                    saved = previous.get("background_steps", {})
                    if isinstance(saved, dict):
                        calls.update({key: item for key, item in saved.items()
                                      if key in calls and isinstance(item, dict) and item.get("status")})
                except (ValueError, TypeError, KeyError, AttributeError):
                    # 检查点损坏时，用原计划收口，避免错误处理再次被同一检查点阻断。
                    pass
                for step in calls.values():
                    if step["status"] not in TERMINAL_STEPS:
                        step.update(status="skipped" if code == "unsupported_runtime_version" else "failed",
                                    error_code=code, finished_at=now.timestamp())
                DurableToolRunService.save_call_summary(run, calls)
                self._finish_run(db, run, event, "failed")
            event.lease_owner = event.lease_expires_at = None
            run.state_version += 1
            DurableToolRunService(db)._record_audit(run, step=None,
                observations=[{"type": "run_requeued" if run.status == "queued" else "run_failed", "error_code": code}])
            db.commit()

    @staticmethod
    def _transient_failure(exc):
        if isinstance(exc, PoolTimeout):
            return True
        cause = exc.orig if isinstance(exc, DBAPIError) else exc
        if isinstance(exc, DBAPIError) and exc.connection_invalidated:
            return True
        state = getattr(cause, "sqlstate", None)
        if state:
            return state[:2] in {"08", "40", "53"} or state in {"57P01", "57P02", "57P03", "55P03"}
        return isinstance(cause, psycopg.OperationalError)

    def _release(self, claim, wake_at, steps=None):
        with self.sessions() as db:
            try:
                run, event = DurableToolRunService(db).locked_claim(claim)
            except CheckpointLeaseLost:
                return
            if wake_at is not None:
                event.status, event.available_at, run.status = "pending", wake_at, "queued"
            else:
                DurableToolRunService.save_call_summary(run, steps)
                statuses = [step["status"] for step in steps.values()]
                if any(value not in TERMINAL_STEPS for value in statuses):
                    raise RuntimeError("后台图尚有未结束步骤")
                status = "dead_letter" if "dead_letter" in statuses else (
                    "succeeded" if statuses and set(statuses) == {"succeeded"} else "failed")
                event.error_code = None
                self._finish_run(db, run, event, status)
            event.lease_owner = event.lease_expires_at = None
            status = run.status
            db.commit()
            return status

    def _finish_run(self, db, run, event, status):
        run.status = event.status = status
        run.finished_at = utcnow()
        if status == "dead_letter":
            event.dead_lettered_at = run.finished_at
        self._project_terminal_message(db, run)
        event.status = run.status
        thread_id = f"background-run:{run.id}"
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("DELETE FROM aiws_graph.runtime_threads WHERE thread_id=:id"), {"id": thread_id})
        else:
            from app.services.agent_graph.agent_graph import delete_test_checkpoint

            delete_test_checkpoint(db, thread_id)

    @staticmethod
    def _project_terminal_message(db: Session, run: AgentRun) -> None:
        """把 Durable Run 终态可靠投影回原会话，并用 Run 状态保证幂等。

        该消息只面向用户展示，不会再次注入 Planner；完整工具结果仍保存在
        LangGraph Store 中。投影与 Run 终态在同一事务提交，进程崩溃时会一起回滚。
        """
        if not run.conversation_id:
            return
        planner_state = DurableToolRunService._safe_json(run.planner_state_json)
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

        calls = DurableToolRunService.initial_calls(run)
        steps = [DurableToolRunService.step_view(item) for item in calls.values()]
        sections = []
        try:
            prepared = BackgroundToolInvocation._execution_scope(db, run)
        except DurableToolRuntimeError:
            prepared = None
        if prepared is not None:
            prepared["steps"].update({step.call_id: step for step in steps if step.status == "succeeded"})
        for step in steps:
            if step.status != "succeeded":
                continue
            payload = BackgroundToolInvocation._try_verified_artifact(db, run, step, prepared) if prepared is not None else None
            if payload:
                preview = "\n".join(item["display_text"] for item in payload["sources"])[:1500].strip()
                if preview:
                    sections.append(preview)
            else:
                step.status, step.error_code = "failed", "artifact_unavailable_at_projection"
                step.error_message = "权限或证据版本已变化，旧结果未写入会话。"
                calls[step.call_id].update(status=step.status, error_code=step.error_code, error_message=step.error_message)
                if run.status == "succeeded":
                    run.status = "failed"
        if run.status == "succeeded":
            title = "后台任务已完成"
            body = "\n\n".join(sections) or "只读工具已执行完成，但没有可展示的文本结果。"
        else:
            title = "后台任务未完成"
            errors = [
                f"Step {step.sequence}（{step.tool_key}）：{step.error_message or step.error_code or step.status}"
                for step in steps
                if step.status not in {"succeeded", "skipped"}
            ]
            body = "\n".join(errors) or "任务未能完成，请打开任务详情查看执行状态。"
            if sections:
                body = f"{body}\n\n已完成的只读步骤结果：\n" + "\n\n".join(sections)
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
        DurableToolRunService.save_call_summary(run, calls)
        planner_state = DurableToolRunService._safe_json(run.planner_state_json)
        planner_state["durable_result_message_id"] = message.id
        planner_state["durable_result_projected_at"] = utcnow().isoformat()
        run.planner_state_json = DurableToolRunService._json(planner_state)


class BackgroundToolInvocation:
    """固定计划的租约和回执适配，工具请求由通用原生 Task 发起。"""

    MAX_ARTIFACT_CHARS = 200_000

    def __init__(self, sessions, claim, executor_factory):
        self.sessions, self.claim, self.executor_factory = sessions, claim, executor_factory
        self.write_lock = asyncio.Lock()

    def load(self):
        with self.sessions() as db:
            run, _ = DurableToolRunService(db).locked_claim(self.claim)
            state = DurableToolRunService._safe_json(run.planner_state_json)
            steps = DurableToolRunService.initial_calls(run)
            if agent_plugins.bind_versions(state, resumed=self.claim.version > 1):
                run.planner_state_json = DurableToolRunService._json(state)
                db.commit()
            return db.get_bind(), state, steps

    def _prepare(self, step, steps):
        with self.sessions() as db:
            service = DurableToolRunService(db)
            run, _ = service.locked_claim(self.claim)
            try:
                prepared = self._execution_scope(db, run)
                prepared["steps"] = {key: service.step_view(item) for key, item in steps.items() if item["status"] == "succeeded"}
                call_step = service.step_view(step)
                self._verify_dependencies(db, run, call_step, prepared)
                call = self._build_call(db, run, call_step, prepared)
                definition = prepared["catalog"].get(call.tool_key)
                if ToolActionGuard.is_network_tool(definition):
                    prepared["sources"] = self._load_outbound_protection(db, run, prepared)
                else:
                    prepared["sources"] = [source for payload in prepared["verified"].values() for source in payload["sources"]]
            except DurableToolRuntimeError as exc:
                return self._outcome(step, "skipped", exc.code, str(exc))
            except InvocationRuntimeError as exc:
                return self._outcome(step, "failed", exc.code, str(exc))
            state = service._safe_json(run.planner_state_json)
            attempts = state.setdefault("tool_attempts", {})
            attempt = max(step["attempt"], attempts.get(step["id"], 0))
            if attempt:
                key = self._result_key(run, step["id"], attempt, state.get("replay_version", 0))
                result = AgentArtifactStore(db).get(run.user_id, key, project_id=run.project_id or "global")
                if result:
                    recovered = {**step, "attempt": attempt, "result_json": service._json({"artifact_id": key})}
                    try:
                        self._verified_artifact(db, run, service.step_view(recovered), prepared)
                    except (DurableToolRuntimeError, InvocationRuntimeError) as exc:
                        return self._outcome(recovered, "failed", exc.code, str(exc))
                    return self._outcome(recovered, "succeeded")
            if attempt >= step["max_attempts"]:
                return self._outcome({**step, "attempt": attempt}, "dead_letter", "max_attempts_exhausted", "已达到最大执行次数。")
            step = {**step, "attempt": attempt + 1, "lease_version": self.claim.version,
                    "started_at": step.get("started_at") or utcnow().timestamp()}
            attempts[step["id"]] = step["attempt"]
            run.planner_state_json = service._json(state)
            db.commit()
            return {**{key: prepared[key] for key in ("user_id", "project_id", "conversation_id",
                "assistant_message_id", "scope", "sources")}, "call": call, "step": step}

    @staticmethod
    def _result_key(run, task_id, attempt, replay_version):
        return str(uuid5(NAMESPACE_URL, f"aiws-result:{run.id}:{task_id}:{replay_version}:{attempt}"))

    @staticmethod
    def _outcome(step, status, code=None, message=None):
        now = utcnow().timestamp()
        return {**step, "status": status, "error_code": code,
                "error_message": message[:500] if message else None,
                "finished_at": now if status in TERMINAL_STEPS else None,
                "dead_lettered_at": now if status == "dead_letter" else None}

    @staticmethod
    def _execution_scope(db, run):
        values = {key: getattr(run, key) for key in ("user_id", "project_id", "conversation_id", "assistant_message_id")}
        DurableToolRunService(db)._validate_scope(**values)
        scope = DurableToolRunService._safe_json(run.input_json).get("action_scope") or {}
        catalog = ToolCatalog(db=db, user_id=run.user_id, project_id=run.project_id)
        return {**values, "scope": scope, "sources": [], "catalog": catalog, "steps": {}, "verified": {}, "checking": set()}

    @classmethod
    def _load_outbound_protection(cls, db, run, prepared):
        return [source for step in prepared["steps"].values() if (payload := cls._try_verified_artifact(db, run, step, prepared))
                for source in payload["sources"]]

    @staticmethod
    def _source_step(db, run, call_id, prepared):
        steps = prepared["steps"]
        if (step := steps.get(call_id)) is None:
            raise InvocationRuntimeError("dependency_failed", "依赖调用没有可复用的业务回执。")
        return step

    @classmethod
    def _verify_dependencies(cls, db, run, step, prepared):
        for key in json.loads(step.depends_on_json):
            cls._verified_artifact(db, run, cls._source_step(db, run, key, prepared), prepared)

    @classmethod
    def _try_verified_artifact(cls, db, run, step, prepared):
        try:
            return cls._verified_artifact(db, run, step, prepared)
        except (DurableToolRuntimeError, InvocationRuntimeError):
            return None

    @classmethod
    def _verified_artifact(cls, db, run, step, prepared):
        verified, checking = prepared["verified"], prepared["checking"]
        if step.id in verified:
            payload = verified[step.id]
            if isinstance(payload, Exception):
                raise payload
            return payload
        if step.id in checking:
            raise InvocationRuntimeError("invalid_dependency_graph", "产物依赖存在循环。")
        artifact_id = DurableToolRunService._safe_json(step.result_json).get("artifact_id")
        artifact = AgentArtifactStore(db).get(run.user_id, artifact_id, project_id=run.project_id or "global") if artifact_id else None
        if not artifact or artifact.artifact_type != "tool_result":
            raise InvocationRuntimeError("artifact_state_conflict", "业务回执缺少对应产物。")
        checking.add(step.id)
        try:
            cls._verify_dependencies(db, run, step, prepared)
            call = cls._build_call(db, run, step, prepared)
            executor = cls._executor(db, prepared, ToolExecutor)
            definition = executor.catalog.get_or_none(call.tool_key)
            state = DurableToolRunService._safe_json(run.planner_state_json)
            payload = ToolInvocationRuntime.resolve_verified_artifact(db, run, step, artifact,
                executor=executor, definition=definition, call=call, snapshot=state.get("tool_snapshots", {}).get(step.tool_key),
                decode=json.loads, sources=cls._sources)
        except (DurableToolRuntimeError, InvocationRuntimeError) as exc:
            verified[step.id] = exc
            raise
        finally:
            checking.remove(step.id)
        verified[step.id] = payload
        return payload

    @staticmethod
    def _executor(db, prepared, factory):
        values = {key: prepared[key] for key in ("user_id", "project_id", "conversation_id", "assistant_message_id")}
        catalog = prepared.get("catalog") or ToolCatalog(db=db, user_id=values["user_id"], project_id=values["project_id"])
        executor = factory(db=db, catalog=catalog, **values)
        if isinstance(executor, ToolExecutor):
            scope = prepared["scope"]
            executor.action_guard = ToolActionGuard(ActionScope(str(scope.get("original_task") or ""),
                frozenset(scope.get("confirmed_tool_keys") or ())))
            executor.action_guard.remember_sources(prepared["sources"])
        return executor

    @staticmethod
    def _sources(payload):
        return [ExternalSource(item["source_type"], item["provider"], item["title"], item["display_text"],
            metadata=item.get("metadata") or {}) for item in payload["sources"]]

    async def checkpoint_reply(self, step, steps):
        agent_plugins.require_tool(step["tool_key"])
        async with self.write_lock:
            prepared = await asyncio.to_thread(self._prepare, step, steps)
        if "call" not in prepared:
            if prepared["status"] == "succeeded":
                agent_plugins.emit("tool_reused", count=prepared["attempt"])
            return prepared
        call = prepared["call"]
        if call.tool_key != step["tool_key"]:
            raise agent_plugins.AgentPolicyError("后台工具身份已变化")
        with agent_plugins.lifecycle("tool_start", "tool_finish", count=prepared["step"]["attempt"]) as outcome:
            result, events = await ToolInvocationRuntime.execute_scoped(call, sessions=self.sessions,
                factory=lambda db: self._executor(db, prepared, self.executor_factory))
            if result.status != "success":
                outcome.status = "failed"
        async with self.write_lock:
            return await asyncio.to_thread(self._commit, prepared["step"], steps, self._result_outcome(call, result, events))

    def read_checkpoint_reply(self, step, reply, steps):
        if reply["id"] != step["id"] or reply["call_id"] != step["call_id"] or reply["attempt"] < step["attempt"]:
            raise RuntimeError("后台工具 Task 回执与计划不一致")
        if reply["status"] != "succeeded":
            return reply
        with self.sessions() as db:
            service = DurableToolRunService(db)
            run, _ = service.locked_claim(self.claim)
            prepared = self._execution_scope(db, run)
            prepared["steps"] = {key: service.step_view(value) for key, value in steps.items() if value["status"] == "succeeded"}
            try:
                self._verified_artifact(db, run, service.step_view(reply), prepared)
            except (DurableToolRuntimeError, InvocationRuntimeError) as exc:
                return self._outcome(reply, "failed", exc.code, str(exc))
        return reply

    def _result_outcome(self, call, result, events):
        if result.status == "success":
            if not InvocationOutcome.from_result(result).dependency_ready:
                quality, _ = quality_status_for_result(result)
                quality = quality if quality in {"invalid", "uncertain"} else "invalid"
                return {"status": "failed", "code": f"tool_result_quality_{quality}",
                        "message": redact_sensitive_text(quality_error_for_result(result) or "工具未返回可用结果。")}
            payload = redact_sensitive_arguments(ToolInvocationRuntime.result_payload(call, result, events))
            try:
                content = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
            except (TypeError, ValueError):
                return {"status": "failed", "code": "artifact_serialization_failed", "message": "工具结果无法安全持久化。"}
            if len(content) > self.MAX_ARTIFACT_CHARS:
                return {"status": "failed", "code": "artifact_too_large", "message": "工具结果超过持久化大小上限。"}
            return {"status": "succeeded", "content": content}
        if result.status in {"skipped", "confirmation_required", "execution_pending"}:
            return {"status": "skipped", "code": "tool_not_executable", "message": redact_sensitive_text(result.error_message)}
        return {"status": "retry" if result.retryable else "failed", "code": "permanent_tool_error",
                "message": redact_sensitive_text(result.error_message or "工具调用失败，请稍后重试。")}

    @staticmethod
    def retry_delay(attempt):
        return timedelta(seconds=min(60, 2 ** (attempt - 1)))

    def _commit(self, entry, steps, reply):
        status, code, message = reply["status"], reply.get("code"), reply.get("message")
        if status == "retry":
            if entry["attempt"] >= entry["max_attempts"]:
                return self._outcome(entry, "dead_letter", "max_attempts_exhausted", message)
            wake_at = (utcnow() + self.retry_delay(entry["attempt"])).timestamp()
            return self._outcome({**entry, "available_at": wake_at}, "pending", "retryable_tool_error", message)
        if status != "succeeded":
            return self._outcome(entry, status, code, message)
        with self.sessions() as db:
            service = DurableToolRunService(db)
            run, _ = service.locked_claim(self.claim)
            step = service.step_view(entry)
            try:
                prepared = self._execution_scope(db, run)
                prepared["steps"] = {key: service.step_view(item) for key, item in steps.items() if item["status"] == "succeeded"}
                self._verify_dependencies(db, run, step, prepared)
                call = self._build_call(db, run, step, prepared)
                executor = self._executor(db, prepared, ToolExecutor)
                if not ToolInvocationRuntime.reuse_allowed(db, executor, executor.credential_resolver,
                        executor.catalog.get(call.tool_key), call):
                    raise InvocationRuntimeError("artifact_permission_changed", "当前权限或资源范围已变化。")
                sources = self._sources(json.loads(reply["content"]))
                ToolInvocationRuntime.validate_sources(db, run, sources, check_revision=True)
                preview = "\n".join(source.display_text for source in sources)[:1500]
                state = service._safe_json(run.planner_state_json)
                key = self._result_key(run, step.id, step.attempts, state.get("replay_version", 0))
                artifact = ToolInvocationRuntime.create_artifact(db, run=run, step=step, key=key,
                    content_json=reply["content"], preview=preview, max_chars=self.MAX_ARTIFACT_CHARS)
                entry = {**entry, "result_json": service._json({"artifact_id": artifact.id, "sources_count": len(sources)})}
                db.commit()
            except (DurableToolRuntimeError, InvocationRuntimeError) as exc:
                return self._outcome(entry, "failed", exc.code, str(exc))
        return self._outcome(entry, "succeeded")

    @classmethod
    def _build_call(cls, db: Session, run: AgentRun, step: SimpleNamespace, prepared) -> PlannedToolCall:
        catalog = prepared["catalog"]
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
        call = PlannedToolCall(
            call_id=step.call_id,
            tool_key=definition.tool_key,
            provider=definition.provider,
            category=definition.category,
            display_name=definition.display_name,
            confidence=1.0,
            reason="durable_tool_workflow",
            arguments=arguments,
            depends_on=json.loads(step.depends_on_json or "[]"),
            can_parallel=True,
            result_bindings=[ToolResultBinding(**binding) for binding in bindings],
        )

        if call.result_bindings:
            by_call = {binding.source_call_id: cls._sources(cls._verified_artifact(db, run,
                cls._source_step(db, run, binding.source_call_id, prepared), prepared)) for binding in call.result_bindings}
            try:
                call, _ = ToolResultBindingResolver().resolve(call=call, sources_by_call_id=by_call, definition=definition)
            except ToolResultBindingError as exc:
                raise DurableToolRuntimeError("required_binding_missing", str(exc)) from exc
        else:
            try:
                call.arguments, _ = ToolInvocationRuntime.validate_arguments(definition, call.arguments)
            except ToolSchemaValidationError as exc:
                raise DurableToolRuntimeError("schema_invalid", str(exc)) from exc
        return call
