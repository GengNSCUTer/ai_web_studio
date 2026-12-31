from __future__ import annotations

import asyncio

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.config import settings as server_settings
from app.models.user import User
from app.repositories.attachment_repo import AttachmentRepository
from app.repositories.conversation_repo import ConversationRepository
from app.repositories.message_repo import ContextHistory, MessageGenerationConflict, MessageRepository
from app.repositories.project_repo import ProjectRepository
from app.repositories.setting_repo import UserSettingRepository
from app.repositories.tool_trace_repo import ToolTraceRepository
from app.schemas.message import ChatStreamRequest
from app.services.chat_context_assembly_service import ChatContextAssemblyService
from app.services.chat_execution_models import (
    ChatExecutionContext,
    ChatRuntimeConfig,
    ExistingTurnExecutionInput,
)
from app.services.chat_provider_service import fit_thinking_budget, resolve_provider_base_url
from app.services.chat_turn_bootstrapper import ChatTurnBootstrapper, clean_optional_str
from app.services.context_governance_service import ContextBudgetExceeded, ContextBudgetPlanner, ContextGovernanceService
from app.services.message_service import MessageService
from app.services.provider_capabilities import resolve_model_token_limits
from app.services.setting_service import SettingService
from app.services.skill_catalog import SkillCatalog, SkillCatalogError, SkillExecutionContext
from app.services.tokenizer_service import TokenizerEstimator


class ChatExecutionService:
    """准备普通或已落库的对话轮次，模型和终态由执行器处理。"""

    def __init__(self, *, db: Session, current_user: User, manage_prepare_failure: bool = True) -> None:
        self.db = db
        self.manage_prepare_failure = manage_prepare_failure
        self.current_user = current_user
        self.conversation_repo = ConversationRepository(db)
        self.project_repo = ProjectRepository(db)
        self.message_repo = MessageRepository(db)
        self.message_service = MessageService(
            self.message_repo,
            AttachmentRepository(db),
            self.conversation_repo,
        )
        self.setting_service = SettingService(UserSettingRepository(db))
        self.tool_trace_repo = ToolTraceRepository(db)
        self.turn_bootstrapper = ChatTurnBootstrapper(
            conversation_repo=self.conversation_repo,
            project_repo=self.project_repo,
            message_repo=self.message_repo,
            message_service=self.message_service,
            user_id=self.current_user.id,
        )
        self.context_assembly_service = ChatContextAssemblyService(
            db=self.db,
            user_id=self.current_user.id,
            conversation_repo=self.conversation_repo,
            message_service=self.message_service,
            tool_trace_repo=self.tool_trace_repo,
        )

    @staticmethod
    def validate_attachment_context_inputs(attachments: list[object]) -> None:
        ChatTurnBootstrapper.validate_attachment_context_inputs(attachments)

    async def prepare_chat_execution(self, payload: ChatStreamRequest) -> ChatExecutionContext:
        assistant = None
        generation_id = None
        try:
            defaults = self.setting_service.get_or_create_user_settings(self.current_user.id)
            turn = self.turn_bootstrapper.bootstrap_new_turn(payload=payload, default_settings=defaults)
            assistant = turn.assistant_message
            generation_id = getattr(assistant, "generation_id", None)
            return await self._assemble_turn(turn, payload, turn.history_rows, generation_id)
        except MessageGenerationConflict as exc:
            self.db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except asyncio.CancelledError:
            if assistant is not None:
                self._mark_prepare_cancelled(assistant, generation_id=generation_id)
            raise
        except Exception:
            if assistant is not None:
                self._mark_prepare_failed(assistant, generation_id=generation_id)
            raise

    async def prepare_existing_turn_execution(self, execution_input: ExistingTurnExecutionInput) -> ChatExecutionContext:
        assistant = execution_input.assistant_message
        generation_id = getattr(assistant, "generation_id", None)
        try:
            if getattr(execution_input, "schedule_id", None):
                from app.services.schedule_context import prepare_schedule
                try:
                    from app.services.schedule_service import get
                    plan = get(self.db, self.current_user.id, execution_input.schedule_id)
                    if plan.delivery == 'followup':
                        from app.services.followup_context import prepare_followup
                        return await prepare_followup(self, execution_input, plan)
                    if plan.public_query or plan.delivery != 'conversation':
                        from app.services.schedule_research import prepare_research
                        return await prepare_research(self, execution_input, plan)
                    return prepare_schedule(self, execution_input)
                except HTTPException:
                    raise HTTPException(409, "计划资料或范围已变化") from None
            history_rows = execution_input.history_rows
            if isinstance(history_rows, ContextHistory):
                history_rows = self.message_repo.freeze_context_history(history_rows)
            self.turn_bootstrapper.apply_turn_overrides(conversation=execution_input.conversation,
                model_name=execution_input.model_name, system_prompt=execution_input.system_prompt)
            self.validate_attachment_context_inputs(list(getattr(execution_input.user_message, "attachments", []) or []))
            self.db.commit()
            return await self._assemble_turn(execution_input, execution_input, history_rows, generation_id)
        except asyncio.CancelledError:
            self._mark_prepare_cancelled(assistant, generation_id=generation_id)
            raise
        except Exception:
            self._mark_prepare_failed(assistant, generation_id=generation_id)
            raise

    async def _assemble_turn(self, turn, payload, history_rows, generation_id):
        run_limit = getattr(payload, "output_token_limit", None)
        runtime = (self._build_runtime_config(turn.conversation, output_token_limit=run_limit)
                   if run_limit is not None else self._build_runtime_config(turn.conversation))
        thinking_budget = payload.thinking_budget
        if payload.thinking_enabled:
            try:
                thinking_budget = fit_thinking_budget(runtime.provider_type, thinking_budget,
                                                      runtime.budget.reserved_output_tokens)
            except ValueError as exc:
                raise ContextBudgetExceeded() from exc
        skill = self._resolve_skill_execution_context(skill_key=payload.skill_key, conversation=turn.conversation)
        from app.services.chat_tool_runtime import current_tool_persistence
        method_terms = {}
        if (not getattr(current_tool_persistence.get(), "handoff", None)
                and not getattr(current_tool_persistence.get(), "team_mode", False)
                and not payload.skill_key and payload.tool_run_mode == "auto" and isinstance(self.db, Session)
                and getattr(turn.user_message, "origin", "chat") == "chat"):
            skill = SkillCatalog().match_installed(db=self.db, user_id=self.current_user.id,
                project_id=turn.conversation.project_id, query=turn.user_message.content,
                method_terms=method_terms)
        return await self.context_assembly_service.build_execution_context(
            conversation=turn.conversation, history_rows=history_rows if history_rows is not None else [],
            user_message=turn.user_message, assistant_message=turn.assistant_message, runtime=runtime,
            skill_context=skill, generation_id=generation_id, thinking_enabled=payload.thinking_enabled,
            **({"method_terms": method_terms} if method_terms else {}),
            thinking_budget=thinking_budget, web_search_enabled=payload.web_search_enabled,
            knowledge_base_id=payload.knowledge_base_id, knowledge_base_ids=payload.knowledge_base_ids,
            tool_run_mode=payload.tool_run_mode, history_mode=getattr(payload, "history_mode", "complete"),
        )

    def _mark_prepare_cancelled(self, assistant_message: object, *, generation_id: str | None) -> None:
        """准备阶段被上游任务取消时，按生成版本收口，避免遗留 streaming 占位。"""

        if not self.manage_prepare_failure:
            self.db.rollback()
            return
        try:
            self.db.rollback()
            self.message_service.save_generation_result(
                message=assistant_message,
                generation_id=generation_id,
                content="",
                reasoning_content=None,
                external_sources=None,
                status="cancelled",
            )
        except Exception:
            # 请求 Session 会随取消退出而关闭；收口失败也不能覆盖原始取消异常。
            pass

    def _mark_prepare_failed(self, assistant_message: object, *, generation_id: str | None = None) -> None:
        """收口模型调用前失败的 assistant 占位消息。

        保存失败时不覆盖原始异常，避免错误收口掩盖真正的 Prepare 故障。
        """
        if not self.manage_prepare_failure:
            self.db.rollback()
            return
        try:
            # Context Assembly 内部可能刚经历过 flush/commit 异常，此时 Session 处于
            # PendingRollbackError 状态；必须先 rollback，才能保存失败状态。
            self.db.rollback()
            self.message_service.mark_generation_prepare_failed(
                assistant_message,
                generation_id=generation_id,
            )
        except Exception:
            self.db.rollback()

    def _build_runtime_config(self, conversation: object, *, output_token_limit: int | None = None) -> ChatRuntimeConfig:
        # 运行时配置是“用户设置 + 会话覆盖”的合并结果。
        # 会话上的 model_name 优先于用户默认模型；provider/base_url/api_key 来自用户设置。
        settings = self.setting_service.get_or_create_user_settings(self.current_user.id)
        provider_api_key = self.setting_service.resolve_provider_api_key(self.current_user.id)
        return self.runtime_from_settings(conversation, settings, provider_api_key, output_token_limit)

    @staticmethod
    def runtime_from_settings(conversation, settings, provider_api_key, output_token_limit):
        """复核既有提供方和预算时允许传入只读设置，避免创建或更新设置记录。"""
        resolved_model = clean_optional_str(conversation.model_name) or clean_optional_str(settings.default_model)
        provider_type = clean_optional_str(getattr(settings, "provider_type", "ollama")) or "ollama"
        base_url = resolve_provider_base_url(
            provider_type=provider_type,
            configured_ollama_base_url=clean_optional_str(settings.ollama_base_url),
            configured_api_base_url=clean_optional_str(getattr(settings, "api_base_url", None)),
        )
        window = getattr(settings, "model_context_window", None) or SettingService.default_context_window_for_provider(provider_type)
        limit = min(output_token_limit or server_settings.chat_run_max_output_tokens,
                    server_settings.chat_run_max_output_tokens)
        model_limits = resolve_model_token_limits(provider_type, base_url or (
            "https://api.anthropic.com" if provider_type == "anthropic" else ""), resolved_model)
        if model_limits:
            window = min(window, model_limits[0])
            if model_limits[1] is not None:
                limit = min(limit, model_limits[1])
        budget = ContextBudgetPlanner.build(
            model_context_window=window,
            context_mode=clean_optional_str(getattr(settings, "context_mode", "balanced")) or "balanced",
            requested_output_tokens=getattr(settings, "max_tokens", None) or limit,
            output_token_limit=limit,
            window_source="deployment_and_account" if model_limits else "account",
        )
        tokenizer = TokenizerEstimator(model_name=resolved_model)
        governance_service = ContextGovernanceService(budget=budget, tokenizer=tokenizer)
        return ChatRuntimeConfig(
            settings=settings,
            provider_api_key=provider_api_key,
            resolved_model=resolved_model,
            provider_type=provider_type,
            base_url=base_url,
            budget=budget,
            tokenizer=tokenizer,
            governance_service=governance_service,
        )

    def _resolve_skill_execution_context(
        self,
        *,
        skill_key: str | None,
        conversation: object,
    ) -> SkillExecutionContext | None:
        normalized = clean_optional_str(skill_key)
        if not normalized:
            return None
        try:
            return SkillCatalog().resolve_for_execution(
                db=self.db,
                user_id=self.current_user.id,
                project_id=getattr(conversation, "project_id", None),
                skill_key=normalized,
            )
        except SkillCatalogError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
