from __future__ import annotations

import time
from copy import deepcopy

from sqlalchemy.orm import Session

from app.services.tools.adapters import ToolAdapterRunner
from app.services.tools.catalog import ToolCatalog
from app.services.tools.preconditions import EDIT_REQUIREMENT, READ, GuardResult, check_guard, current_revision_hash
from app.services.tools.credentials import ToolCredentialResolver
from app.services.tools.quality import evaluate_tool_result_quality
from app.services.tools.validation import ToolSchemaValidationError
from app.services.tools.schemas import (
    ExternalSource,
    PlannedToolCall,
    ToolBusinessRejection,
    ToolCallResult,
    ToolExecutionFeedbackError,
    ToolTraceEvent,
    redact_sensitive_text,
    redact_sensitive_arguments,
)
from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider
from app.services.tools.providers.agent_artifacts import AgentArtifactToolProvider
from app.services.tools.providers.sandbox import SandboxToolProvider
from app.services.tools.providers.skill_resources import SkillResourceProvider
from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.file_intent import parse_file_intent
from app.services.tools.file_scope import current_file_scope, resolve_file_scope
from app.services.tools.file_edit_intent import needs_confirmation
from app.services.tools.db_boundary import release_read_transaction
from app.services.tools.mcp_client import McpResponseError, McpTransportError


class ToolExecutor:
    def __init__(
        self,
        *,
        credential_resolver: ToolCredentialResolver | None = None,
        catalog: ToolCatalog | None = None,
        adapter_runner: ToolAdapterRunner | None = None,
        db: Session | None = None,
        user_id: str | None = None,
        project_id: str | None = None,
        conversation_id: str | None = None,
        assistant_message_id: str | None = None,
        original_task: str | None = None,
    ) -> None:
        self.catalog = catalog or ToolCatalog()
        self.adapter_runner = adapter_runner or ToolAdapterRunner(
            sandbox_provider=SandboxToolProvider(db=db, user_id=user_id, project_id=project_id),
            skill_resource_provider=SkillResourceProvider(db=db, user_id=user_id, project_id=project_id),
            workspace_file_provider=WorkspaceFileToolProvider(
                db=db,
                user_id=user_id,
                project_id=project_id,
            ),
            agent_artifact_provider=AgentArtifactToolProvider(
                db=db,
                user_id=user_id,
                project_id=project_id,
            ),
        )
        if isinstance(self.adapter_runner, ToolAdapterRunner) and isinstance(self.catalog, ToolCatalog):
            self.adapter_runner.bind_plugins(self.catalog)
        self.credential_resolver = credential_resolver or ToolCredentialResolver(db)
        self.user_id = user_id
        self.project_id = project_id
        self.db = db
        self.conversation_id = conversation_id
        self.assistant_message_id = assistant_message_id
        self.research_scope = None
        files = resolve_file_scope(parse_file_intent(original_task), db=db, user_id=user_id, project_id=project_id,
                                   constrain_targets=False) if original_task is not None else None
        self.action_guard = ToolActionGuard(ActionScope(original_task, file_scope=files) if original_task is not None else None)

    async def execute(self, call: PlannedToolCall) -> tuple[ToolCallResult, list[ToolTraceEvent]]:
        from app.services.tool_invocation_runtime import current_invocation_runtime
        persistence = current_invocation_runtime.get()
        if persistence is not None:
            return await persistence.execute(self, call, self._execute)
        return await self._execute(call)

    def for_task(self, db: Session) -> ToolExecutor:
        """为并行调用建立独立事务和动作检查快照。"""
        executor = ToolExecutor(db=db, user_id=self.user_id, project_id=self.project_id,
            conversation_id=self.conversation_id, assistant_message_id=self.assistant_message_id,
            catalog=ToolCatalog(self.catalog.manifest_path, db=db, user_id=self.user_id, project_id=self.project_id))
        if isinstance(self.adapter_runner, ToolAdapterRunner):
            self.adapter_runner.copy_extensions_to(executor.adapter_runner, executor.catalog, source=self.catalog)
        executor.action_guard = deepcopy(self.action_guard)
        executor.research_scope = self.research_scope
        return executor

    async def _execute(self, call: PlannedToolCall) -> tuple[ToolCallResult, list[ToolTraceEvent]]:
        from app.services.chat_run_guard import check_chat_execution
        await check_chat_execution()
        definition = self.catalog.get_or_none(call.tool_key)
        if not definition:
            return self._skipped(call, f"未知工具：{call.tool_key}")

        guarded = (definition.precondition.get("kind") == "local_guard"
                   or call.tool_key in getattr(self.catalog, "_plugin_guards", {}))
        if guarded:
            # 校验等待期间，调用者不能替换已验证的参数。
            call = deepcopy(call)

        # Planner and Durable Runtime both validate arguments, but Executor is
        # the final boundary shared by fallback calls and direct internal callers.
        # Revalidate before permission/credential resolution or any network side effect.
        try:
            from app.services.tool_invocation_runtime import ToolInvocationRuntime

            call.arguments, normalized_arguments = ToolInvocationRuntime.validate_arguments(definition, call.arguments)
        except ToolSchemaValidationError as exc:
            reason = f"工具参数校验失败：{str(exc)[:400]}"
            result, skipped_events = self._skipped(call, reason)
            return result, [
                ToolTraceEvent(
                    type="tool_schema_validation",
                    payload={
                        "call_id": call.call_id,
                        "tool_key": call.tool_key,
                        "status": "failed",
                        "reason": reason,
                    },
                ),
                *skipped_events,
            ]

        events: list[ToolTraceEvent] = []
        decision = self.action_guard.check(definition, call.arguments)
        events.append(ToolTraceEvent(type="tool_action_intent_check", payload={
            "call_id": call.call_id, "tool_key": call.tool_key,
            "status": "allowed" if decision.allowed else "denied", "reason": decision.reason,
            "field_paths": list(decision.field_paths),
        }))
        if not decision.allowed:
            result, skipped_events = self._skipped(call, "工具动作或外发数据未通过原始任务范围检查。")
            return result, [*events, *skipped_events]
        if call.tool_key == "agent.artifacts.list" and call.arguments.get("semantic"):
            from app.services.tools.action_guard import external_tools_forbidden, web_forbidden
            scope = self.action_guard.scope
            task = scope.original_task.casefold() if scope else ""
            # 只在同一行的短语中接受在线语义检索授权，不能跨段拼接用户措辞。
            explicit = any(
                0 <= tail.find(word) <= distance
                for line in task.splitlines()
                for marker, distance, terms in (("在线", 8, ("语义", "embedding", "向量")),
                                               ("online", 12, ("semantic", "embedding")))
                for tail in line.split(marker)[1:]
                for word in terms
            )
            if not scope or not scope.allow_external or not explicit or external_tools_forbidden(task) or web_forbidden(task):
                # 本地能力不能借内部Embedding偷偷把私有预览发往外部模型。
                result, skipped_events = self._skipped(call, "在线语义查找会发送授权预览，需用户明确允许；也可关闭semantic仅本地查找。")
                return result, [*events, *skipped_events]
        permission_resolver = getattr(self.credential_resolver, "get_workspace_permission_mode", None)
        permission_mode = permission_resolver(project_id=self.project_id) if callable(permission_resolver) else "ask"
        if call.tool_key == 'workspace.files.apply_edit' and permission_mode == 'full_workspace':
            scope = self.action_guard.scope
            # 自动应用要求当轮用户明确指向目标。上一轮指代或从工具返回中选出的文件仍可逐份审批。
            files = scope.file_scope
            implicit_target = scope.require_read_before_write and (
                not files or files.ambiguous or files.ids.allow is None or call.arguments.get("file_id") not in files.ids.allow)
            if implicit_target or needs_confirmation(scope.original_task):
                permission_mode = 'ask'
        events.append(
            ToolTraceEvent(
                type="tool_schema_validation",
                payload={
                    "call_id": call.call_id,
                    "tool_key": call.tool_key,
                    "status": "passed",
                },
            )
        )
        events.append(
            ToolTraceEvent(
                type="tool_policy_check",
                payload={
                    "call_id": call.call_id,
                    "tool_key": call.tool_key,
                    "provider": call.provider,
                    "category": call.category,
                    "display_name": call.display_name,
                    "risk_level": definition.risk_level,
                    "read_only": definition.read_only,
                    "adapter_type": definition.adapter_type,
                    "source_type": definition.source_type,
                    "permission_mode": permission_mode,
                    "status": "checking",
                },
            )
        )
        if not definition.enabled_by_default or not self.credential_resolver.is_tool_enabled_for_workspace(
            project_id=self.project_id,
            tool_key=call.tool_key,
        ):
            events.append(
                ToolTraceEvent(
                    type="tool_policy_check",
                    payload={
                        "call_id": call.call_id,
                        "tool_key": call.tool_key,
                        "provider": call.provider,
                        "category": call.category,
                        "display_name": call.display_name,
                        "risk_level": definition.risk_level,
                        "read_only": definition.read_only,
                        "status": "denied",
                        "reason": "当前工作区已禁用该工具。",
                    },
                )
            )
            result, skipped_events = self._skipped(call, "当前工作区已禁用该工具。")
            return result, [*events, *skipped_events]

        # 私有下载产物由父Run租约保护。工作区文件写入仍走独立的权限与审批检查。
        requires_confirmation = not definition.private_artifact_output and (not definition.read_only or definition.risk_level == "high")
        if requires_confirmation:
            if permission_mode == "read_only":
                events.append(
                    ToolTraceEvent(
                        type="tool_policy_check",
                        payload={
                            "call_id": call.call_id,
                            "tool_key": call.tool_key,
                            "risk_level": definition.risk_level,
                            "read_only": definition.read_only,
                            "permission_mode": permission_mode,
                            "status": "denied",
                            "reason": "当前工作区为只读模式，禁止产生副作用的工具。",
                        },
                    )
                )
                result, skipped_events = self._skipped(call, "当前工作区为只读模式，已阻止该工具。")
                return result, [*events, *skipped_events]
        if requires_confirmation and not definition.managed_authorization:
            if call.tool_key == "workspace.files.apply_edit" and self.db and self.user_id:
                from app.services.research_scope import check_execution
                if not check_execution(self.db, self, call):
                    return self._skipped(call, "计划不允许直接写入。")
                await check_chat_execution()
                read_hash = None
                if self.action_guard.scope and self.action_guard.scope.require_read_before_write:
                    # 旧清单即使缺少声明，也不能降低 Auto 的原有文件写入约束。
                    read_hash, blocked = self._check_revision(call, definition.precondition or EDIT_REQUIREMENT, events)
                    if blocked:
                        return blocked
                from app.services.agent_runtime_service import AgentRuntimeError, AgentRuntimeService

                # 该工具在审批服务内执行，不经过普通适配器；同样记录实际尝试的脱敏参数。
                events.append(ToolTraceEvent(type='tool_call_start', payload={
                    'call_id': call.call_id, 'tool_key': call.tool_key, 'provider': call.provider,
                    'category': call.category, 'display_name': call.display_name,
                    'arguments': call.public_arguments(),
                }))
                try:
                    runtime_service = AgentRuntimeService(self.db)
                    proposal = runtime_service.propose_file_edit(
                        user_id=self.user_id,
                        project_id=self.project_id,
                        call_id=call.call_id,
                        file_id=str(call.arguments.get("file_id") or ""),
                        old_string=str(call.arguments.get("old_string") or ""),
                        new_string=str(call.arguments.get("new_string") or ""),
                        expected_revision_id=str(call.arguments.get("expected_revision_id") or "") or None,
                        expected_content_hash=read_hash,
                        depends_on=call.depends_on,
                        conversation_id=self.conversation_id,
                        assistant_message_id=self.assistant_message_id,
                    )
                except AgentRuntimeError as exc:
                    self.db.rollback()
                    result, skipped_events = self._skipped(call, str(exc))
                    return result, [*events, *skipped_events]
                # Patch 内容、文件名和前端 Trace 都可能来自用户文件，必须在
                # 进入事件流前脱敏；数据库中的审批草稿仍保留原始内容供受控
                # CAS continuation 使用，二者不能混为一谈。
                safe_file_name = redact_sensitive_text(proposal.file_name)
                safe_diff_text = redact_sensitive_text(proposal.diff_text)
                if proposal.renewed:
                    permission_mode = "ask"
                if permission_mode == "full_workspace":
                    try:
                        applied = runtime_service.apply_trusted_workspace_file_edit(
                            proposal=proposal,
                            user_id=self.user_id,
                        )
                    except AgentRuntimeError as exc:
                        self.db.rollback()
                        result, skipped_events = self._skipped(call, str(exc))
                        return result, [*events, *skipped_events]
                    applied_result = ToolCallResult(
                        call=call,
                        status="success",
                        sources=[
                            ExternalSource(
                                source_type="workspace_file_revision",
                                provider="workspace",
                                title=f"{safe_file_name} 已更新",
                                display_text=(
                                    "修改已按工作区权限策略应用，并生成可审计的文件版本。"
                                ),
                                metadata={
                                    "call_id": call.call_id,
                                    "tool_key": call.tool_key,
                                    "file_id": applied.file_id,
                                    "run_id": applied.run_id,
                                    "step_id": applied.step_id,
                                    "revision_id": applied.revision_id,
                                    "revision_number": applied.revision_number,
                                    "applied": True,
                                    "permission_mode": permission_mode,
                                    "raw": {
                                        "file_id": applied.file_id,
                                        "revision_id": applied.revision_id,
                                        "revision_number": applied.revision_number,
                                        "applied": True,
                                    },
                                },
                            )
                        ],
                        elapsed_ms=0,
                    )
                    self._apply_quality(
                        result=applied_result,
                        definition=definition,
                        events=events,
                    )
                    events.append(
                        ToolTraceEvent(
                            type="tool_call_end",
                            payload={
                                "call_id": call.call_id,
                                "tool_key": call.tool_key,
                                "status": "success",
                                "quality_status": applied_result.quality_status,
                                "permission_mode": permission_mode,
                                "run_id": applied.run_id,
                                "step_id": applied.step_id,
                                "revision_id": applied.revision_id,
                                "revision_number": applied.revision_number,
                                "reason": (
                                    "工作区完全访问模式已放行受 ACL 与版本 CAS 约束的项目文件修改。"
                                ),
                            },
                        )
                    )
                    return applied_result, events
                events.append(
                    ToolTraceEvent(
                        type="tool_confirmation_required",
                        payload={
                            "call_id": call.call_id,
                            "tool_key": call.tool_key,
                            "provider": call.provider,
                            "category": call.category,
                            "display_name": call.display_name,
                            "risk_level": definition.risk_level,
                            "read_only": False,
                            "permission_mode": permission_mode,
                            "status": "waiting_approval",
                            "run_id": proposal.run_id,
                            "step_id": proposal.step_id,
                            "patch_draft_id": proposal.patch_draft_id,
                            "approval_id": proposal.approval_id,
                            "file_id": proposal.file_id,
                            "file_name": safe_file_name,
                            "diff_text": safe_diff_text,
                            "arguments_hash": proposal.arguments_hash,
                            "expires_at": proposal.expires_at.isoformat(),
                            "reason": "已生成持久化 Diff，需用户确认后才能以版本 CAS 写入。",
                        },
                    )
                )
                return (
                    ToolCallResult(
                        call=call,
                        status="confirmation_required",
                        sources=[
                            ExternalSource(
                                source_type="workspace_file_edit_approval",
                                provider="workspace",
                                title=f"{safe_file_name} 修改提案（等待确认）",
                                display_text=(
                                    "以下 Diff 已持久化，但尚未写入。用户必须在界面确认；"
                                    "在收到 applied 状态前，不得声称修改完成。\n"
                                    f"{safe_diff_text}"
                                ),
                                metadata={
                                    "call_id": call.call_id,
                                    "tool_key": call.tool_key,
                                    "file_id": proposal.file_id,
                                    "run_id": proposal.run_id,
                                    "step_id": proposal.step_id,
                                    "approval_id": proposal.approval_id,
                                    "applied": False,
                                    "raw": {
                                        "file_id": proposal.file_id,
                                        "approval_id": proposal.approval_id,
                                        "applied": False,
                                    },
                                },
                            )
                        ],
                        elapsed_ms=0,
                        error_message="文件修改提案正在等待用户确认。",
                        result_semantics="approval_draft",
                    ),
                    events,
                )
            # Full workspace access is not host access and never auto-authorizes
            # arbitrary MCP writes or external side effects.
            events.append(
                ToolTraceEvent(
                    type="tool_confirmation_required",
                    payload={
                        "call_id": call.call_id,
                        "tool_key": call.tool_key,
                        "provider": call.provider,
                        "category": call.category,
                        "display_name": call.display_name,
                        "risk_level": definition.risk_level,
                        "read_only": definition.read_only,
                        "permission_mode": permission_mode,
                        "status": "blocked",
                        "reason": (
                            "该能力不在工作区自动放行清单中；外部副作用仍需专用审批与幂等实现。"
                        ),
                    },
                )
            )
            result, skipped_events = self._skipped(
                call,
                "该高风险能力尚无安全 continuation，当前版本拒绝执行。",
            )
            return result, [*events, *skipped_events]

        from app.services.research_scope import check_execution
        if not check_execution(self.db, self, call):
            result, skipped = self._skipped(call, "当前工作区、公开主题或所选资料不允许此操作。")
            return result, [*events, *skipped]

        credential = (
            self.credential_resolver.resolve(
                user_id=self.user_id,
                provider_key=definition.credential_provider,
            )
            if definition.credential_required or definition.credential_optional
            else None
        )
        # 无可选 Key 时沿用匿名限额；用户明确关闭 Provider 时不能匿名绕过。
        credential_enabled = (
            bool(credential.is_enabled)
            or (definition.credential_optional and credential.source in {"missing", "env_fallback_disabled"})
        ) if credential else True
        credential_source = credential.source if credential else "not_required"
        events.append(
            ToolTraceEvent(
                type="tool_policy_check",
                payload={
                    "call_id": call.call_id,
                    "tool_key": call.tool_key,
                    "provider": call.provider,
                    "category": call.category,
                    "display_name": call.display_name,
                    "risk_level": definition.risk_level,
                    "read_only": definition.read_only,
                    "status": "passed" if credential_enabled else "denied",
                    "credential_provider": definition.credential_provider,
                    "credential_source": credential_source,
                    "credential_required": definition.credential_required,
                    "permission_mode": permission_mode,
                    "requires_confirmation": False,
                    "reason": ("由业务授权检查决定能否执行。" if definition.managed_authorization else "只读低风险工具，允许执行。")
                    if credential_enabled
                    else None,
                },
            )
        )
        if not credential_enabled:
            result, skipped_events = self._skipped(call, f"工具 provider {definition.credential_provider} 未启用或未配置凭证。")
            return result, [*events, *skipped_events]

        if guarded:
            release_read_transaction(self.db)
            decision = await check_guard(self.catalog, definition, call)
            if decision is not GuardResult.SATISFIED:
                missing = decision is GuardResult.UNMET
                result, skipped = self._skipped(call, "未执行。请先核实当前业务条件。" if missing else "无法核验业务条件，已阻止执行。")
                result.result_semantics = "precondition_unmet" if missing else "precondition_unavailable"
                result.retryable = False
                return result, [*events, *skipped]
            await check_chat_execution()
        elif definition.precondition:
            _, blocked = self._check_revision(call, definition.precondition, events)
            if blocked:
                return blocked

        events.append(
            ToolTraceEvent(
                type="tool_call_start",
                payload={
                    "call_id": call.call_id,
                    "tool_key": call.tool_key,
                    "provider": call.provider,
                    "category": call.category,
                    "display_name": call.display_name,
                    "arguments": call.public_arguments(),
                    "credential_source": credential_source,
                    "adapter_type": definition.adapter_type,
                    "source_type": definition.source_type,
                },
            )
        )
        started = time.perf_counter()
        try:
            # 权限/凭据已复制为值，等待HTTP/文件线程前释放只读事务。
            # 不能提交尚未保存的业务写入；文件审批有独立的原有提交入口。
            release_read_transaction(self.db)
            await check_chat_execution()
            if call.arguments.get("execution_type") == "script" and definition.adapter_type == "sandbox":
                self.adapter_runner.sandbox_provider.expected_release = self.action_guard.scope.skill_release_id
            token = current_file_scope.set(self.action_guard.scope.file_scope if self.action_guard.scope else None)
            try:
                adapter_result = await self.adapter_runner.run(
                    definition=definition,
                    call=call,
                    api_key=credential.api_key if credential else None,
                )
            finally:
                current_file_scope.reset(token)
            await check_chat_execution()
            if isinstance(adapter_result[0], ToolCallResult):
                result, deferred_events = adapter_result
                result.elapsed_ms = int((time.perf_counter() - started) * 1000)
                return result, [*events, *deferred_events]
            sources, adapter_metadata = adapter_result
            result_semantics = self._trusted_result_semantics(
                definition=definition,
                adapter_metadata=adapter_metadata,
            )
            quality_request_context = self._quality_request_context(
                normalized_arguments=normalized_arguments,
                definition=definition,
                adapter_metadata=adapter_metadata,
            )
            self._normalize_sources(definition, call, sources, result_semantics)

            elapsed_ms = int((time.perf_counter() - started) * 1000)
            result = ToolCallResult(
                call=call,
                status="success",
                sources=sources,
                elapsed_ms=elapsed_ms,
                result_semantics=result_semantics,
            )
            quality = self._apply_quality(
                result=result,
                definition=definition,
                events=events,
                request_context=quality_request_context,
            )
            if call.tool_key == READ:
                for source in sources:
                    source.metadata["quality_status"] = quality.status
            self.action_guard.remember_sources(sources)
            events.append(
                ToolTraceEvent(
                    type="tool_call_end",
                    payload={
                        "call_id": call.call_id,
                        "tool_key": call.tool_key,
                        "provider": call.provider,
                        "category": call.category,
                        "display_name": call.display_name,
                        "status": "success",
                        "quality_status": quality.status,
                        "result_semantics": result.result_semantics,
                        "elapsed_ms": elapsed_ms,
                        "sources_count": len(sources),
                        "adapter": redact_sensitive_arguments(adapter_metadata),
                    },
                )
            )
            return result, events
        except ToolExecutionFeedbackError as exc:
            if self.db:
                self.db.rollback()
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            rejection = isinstance(exc, ToolBusinessRejection)
            if rejection:
                # 拒绝回执不回传实参，不能信任远端正文或来源元数据声明业务结果。
                for event in events:
                    if event.type == "tool_call_start":
                        event.payload.pop("arguments", None)
            safe_error = str(exc)[:500]
            result = ToolCallResult(
                call=call,
                status="error",
                sources=[],
                elapsed_ms=elapsed_ms,
                error_message=safe_error,
                retryable=False,
                result_semantics=exc.category if rejection else "evidence",
            )
            events.append(
                ToolTraceEvent(
                    type="tool_call_error",
                    payload={
                        "call_id": call.call_id,
                        "tool_key": call.tool_key,
                        "provider": call.provider,
                        "category": call.category,
                        "display_name": call.display_name,
                        "status": "error",
                        "error_kind": exc.category if rejection else "tool_feedback",
                        "retryable": False,
                        "elapsed_ms": elapsed_ms,
                        "error": safe_error,
                    },
                )
            )
            return result, events

        except McpResponseError as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            # 远端异常正文可以包含 URL 或凭据。
            retryable = isinstance(exc, McpTransportError) and definition.read_only and definition.risk_level == "low"
            safe_error = f"{call.display_name}调用失败，请稍后重试。"
            result = ToolCallResult(
                call=call,
                status="error",
                sources=[],
                elapsed_ms=elapsed_ms,
                error_message=safe_error,
                retryable=retryable,
            )
            events.append(
                ToolTraceEvent(
                    type="tool_call_error",
                    payload={
                        "call_id": call.call_id,
                        "tool_key": call.tool_key,
                        "provider": call.provider,
                        "category": call.category,
                        "display_name": call.display_name,
                        "status": "error",
                        "elapsed_ms": elapsed_ms,
                        "error": safe_error,
                        "retryable": True,
                    },
                )
            )
            return result, events

    @staticmethod
    def _normalize_sources(definition, call, sources, result_semantics):
        """将适配器数据脱敏，并写入服务端认定的工具与结果身份。"""
        for source_index, source in enumerate(sources, start=1):
            # 适配器输出是外部证据，进入观察、绑定、响应或持久化前先脱敏。
            source.display_text = redact_sensitive_text(source.display_text)
            source.title = redact_sensitive_text(source.title)
            source.url = redact_sensitive_text(source.url) if source.url else None
            source.metadata = redact_sensitive_arguments(source.metadata or {})
            # Adapter 输出中的同名字段属于不可信数据；只有执行器能够写入最终结果语义。
            source.metadata.pop("result_semantics", None)
            if definition.adapter_type != "workspace_file" or call.tool_key != "workspace.files.inspect_csv":
                source.metadata.pop("verified_result", None)
            # 这些字段是后续 Profile、Result Binding 与审计的 Tool 身份锚。
            # 必须由执行器权威覆盖，不能让 Adapter/MCP 通过同名 metadata
            # 伪装成另一个已获得更高 evidence 可见性的 Tool。
            source.metadata["call_id"] = call.call_id
            source.metadata["tool_key"] = call.tool_key
            source.metadata["tool_display_name"] = call.display_name
            source.metadata["source_index"] = source_index
            if result_semantics != "evidence":
                source.metadata["result_semantics"] = result_semantics

    @staticmethod
    def _apply_quality(
        *,
        result: ToolCallResult,
        definition,
        events: list[ToolTraceEvent],
        request_context: dict[str, object] | None = None,
    ):
        quality = evaluate_tool_result_quality(
            sources=result.sources,
            contract=definition.quality_contract,
            result_semantics=result.result_semantics,
            request_context=request_context,
        )
        result.quality_status = quality.status
        result.quality_reasons = list(quality.reasons)
        result.quality_metadata = dict(quality.metadata)
        events.append(
            ToolTraceEvent(
                type="tool_result_quality",
                payload={
                    "call_id": result.call.call_id,
                    "tool_key": result.call.tool_key,
                    "status": quality.status,
                    "reasons": list(quality.reasons),
                    "metadata": dict(quality.metadata),
                    "result_semantics": result.result_semantics,
                },
            )
        )
        return quality

    def _trusted_result_semantics(self, *, definition, adapter_metadata: object) -> str:
        """只接受项目内受控 Provider 声明的结果语义。

        MCP 的 metadata、正文与 JSON payload 都属于远端不可信输入，不能借由
        ``empty_answer`` 或 ``approval_draft`` 放宽质量门。当前必须同时满足
        ``ToolAdapterRunner`` 与对应项目内 Provider 实例，才能确认“无数据/无匹配”
        是业务答案，或确认结果只是尚未写入的审查提案。
        """

        if not isinstance(adapter_metadata, dict):
            return "evidence"
        declared = adapter_metadata.get("result_semantics")
        if not isinstance(declared, str):
            return "evidence"
        normalized = declared.strip().lower()
        if normalized not in {"empty_answer", "approval_draft"}:
            return "evidence"
        if not isinstance(self.adapter_runner, ToolAdapterRunner):
            return "evidence"
        if definition.adapter_type == "workspace_file":
            provider = self.adapter_runner.workspace_file_provider
            if not isinstance(provider, WorkspaceFileToolProvider):
                return "evidence"
            return normalized
        if definition.adapter_type == "agent_artifact":
            provider = self.adapter_runner.agent_artifact_provider
            if isinstance(provider, AgentArtifactToolProvider) and normalized == "empty_answer":
                return normalized
        return "evidence"

    def _quality_request_context(
        self,
        *,
        normalized_arguments: dict[str, object] | None,
        definition,
        adapter_metadata: object,
    ) -> dict[str, object]:
        """构造质量门可读取的受控请求上下文。

        Schema 校验后的参数是默认来源。高德路线等 MCP 调用可能在受控
        Adapter 内把地点名转换为坐标，Provider 返回的路线也使用实际发送
        的坐标；此时仅对项目内 ``ToolAdapterRunner`` 信任其已脱敏的
        ``mcp_arguments``，以避免将外部 Adapter 或 Provider 自报的字段
        当作质量门输入。
        """

        context = dict(normalized_arguments or {})
        if definition.adapter_type != "mcp_http" or not isinstance(self.adapter_runner, ToolAdapterRunner):
            return context
        if not isinstance(adapter_metadata, dict):
            return context
        mcp_arguments = adapter_metadata.get("mcp_arguments")
        if not isinstance(mcp_arguments, dict):
            return context
        # mcp_arguments 由 ToolAdapterRunner 在写入 metadata 前完成脱敏；只覆盖
        # 同一调用已通过 Schema 的字段，防止 Adapter metadata 扩展质量门作用域。
        return {
            key: mcp_arguments[key]
            if key in mcp_arguments and not isinstance(mcp_arguments[key], (dict, list, tuple, set))
            else value
            for key, value in context.items()
        }

    def _check_revision(self, call, condition, events):
        try:
            current = current_revision_hash(self.db, self, self.credential_resolver, self.catalog, call, condition)
        except PermissionError:
            result, skipped = self._skipped(call, "当前权限或资料范围不允许核验该文件。")
        else:
            key = (call.arguments.get(condition["file_id"]), call.arguments.get(condition["revision_id"]))
            if current and self.action_guard.read_revisions.get(key) == current:
                return current, None
            result, skipped = self._skipped(call, "未执行。请先读取目标文件当前版本，然后使用读取返回的版本标识。")
            result.result_semantics = "precondition_unmet"
            result.retryable = False
        return None, (result, [*events, *skipped])

    @staticmethod
    def _skipped(call: PlannedToolCall, reason: str) -> tuple[ToolCallResult, list[ToolTraceEvent]]:
        result = ToolCallResult(
            call=call,
            status="skipped",
            sources=[],
            elapsed_ms=0,
            error_message=reason,
        )
        events = [
            ToolTraceEvent(
                type="tool_call_error",
                payload={
                    "call_id": call.call_id,
                    "tool_key": call.tool_key,
                    "provider": call.provider,
                    "category": call.category,
                    "display_name": call.display_name,
                    "status": "skipped",
                    "elapsed_ms": 0,
                    "error": reason,
                },
            )
        ]
        return result, events
