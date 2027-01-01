"""共享Chat生成事件服务；Worker直接消费，HTTP订阅不拥有生成任务。"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

import anyio
from fastapi import HTTPException
from sqlalchemy import select

from app.services import agent_plugins
from app.core.config import settings
from app.models.observability import ChatRuntimeMetric
from app.services.chat_context_assembly_service import public_context_budget
from app.services.chat_execution_service import (
    ChatExecutionContext,
)
from app.services.chat_provider_service import ChatProviderService, ChatStreamEvent
from app.services.chat_run_service import ChatLeaseLost, MAX_GENERATION_ATTEMPTS, PROVIDER_ERRORS
from app.services.provider_stream import ProviderStreamError, is_provider_busy, retry_delay
from app.services.knowledge_read_runtime import KnowledgeScopeChanged
from app.services.chat_tool_runtime import ChatToolStateUnavailable
from app.services.chat_persistence_service import ChatPersistenceSnapshot, persist_stream_result
from app.services.citation_audit_service import audit_answer_citations
from app.services.agent_answer_review import review_agent_answer

logger = logging.getLogger(__name__)


class ChatStreamTimeoutError(TimeoutError):
    """Chat Provider 流式迭代超过某一层时间预算。"""

    def __init__(self, timeout_kind: str) -> None:
        self.timeout_kind = timeout_kind
        super().__init__(timeout_kind)


class ChatOutputLimitError(RuntimeError):
    """Provider明确报告输出额度耗尽，部分回答不能当作完整完成。"""


class ChatEmptyResponseError(RuntimeError):
    """没有可用于复核或发布的正文。"""


def _public_stream_error(exc: Exception) -> tuple[str, str]:
    from app.services.branch_service import BranchBudgetExceeded
    from app.services.team_budget import TeamBudgetExceeded
    if isinstance(exc, ChatEmptyResponseError):
        return "provider_empty_response", PROVIDER_ERRORS["provider_empty_response"]
    if is_provider_busy(exc):
        return "provider_busy", PROVIDER_ERRORS["provider_busy"]
    if isinstance(exc, ProviderStreamError) and str(exc) in PROVIDER_ERRORS:
        return str(exc), PROVIDER_ERRORS[str(exc)]
    if isinstance(exc, (BranchBudgetExceeded, TeamBudgetExceeded)):
        return exc.code, "该任务的共享请求预算已用尽。"
    if isinstance(exc, HTTPException) and exc.status_code == 409 and exc.detail == "长期记忆已变化":
        return "memory_scope_changed", "长期记忆已变化，请重试本轮回答。"
    if isinstance(exc, HTTPException) and exc.status_code == 409 and exc.detail == "计划资料或范围已变化":
        return "schedule_scope_changed", "计划资料或范围已变化，请重新核对计划。"
    if isinstance(exc, KnowledgeScopeChanged):
        return "knowledge_scope_changed", "知识库权限或片段已变化，请重新核对资料后重试。"
    if isinstance(exc, ChatOutputLimitError):
        if exc.args == ("storage",):
            return "output_budget_exhausted", "回答超过本次任务的保存上限。已保存的正文仍可查看。"
        if exc.args == ("review",):
            return "answer_review_budget_exhausted", "回答超出可审核范围，本轮未发布未经核实的正文。"
        return "output_token_limit", "模型达到本次输出Token上限，已保留部分回答，请缩小回答范围后重试。"
    if isinstance(exc, ChatStreamTimeoutError):
        messages = {
            "first_token_timeout": "模型在规定时间内未开始响应，请稍后重试。",
            "stream_idle_timeout": "模型流式输出中断过久，请稍后重试。",
            "stream_total_timeout": "模型回答超过最大允许时长，已停止生成。",
        }
        return exc.timeout_kind, messages.get(exc.timeout_kind, "模型调用超时，请稍后重试。")
    # 第三方异常可能包含 URL、响应正文甚至鉴权信息，只在服务端日志记录原始异常。
    return "provider_error", "模型调用失败，请稍后重试。"


async def _iter_with_stream_timeouts(
    source: AsyncIterator[Any],
    *,
    first_token_timeout_seconds: float,
    idle_timeout_seconds: float,
    total_timeout_seconds: float,
) -> AsyncIterator[Any]:
    """为 Provider 事件流分别施加首事件、闲置和总时长限制。"""
    timeout_values = {
        "first_token_timeout": first_token_timeout_seconds,
        "stream_idle_timeout": idle_timeout_seconds,
        "stream_total_timeout": total_timeout_seconds,
    }
    invalid_names = [name for name, value in timeout_values.items() if value <= 0]
    if invalid_names:
        raise ValueError(f"Chat stream timeout must be positive: {', '.join(invalid_names)}")

    loop = asyncio.get_running_loop()
    started_at = loop.time()
    first_event = True
    iterator = source.__aiter__()
    try:
        while True:
            remaining_total = total_timeout_seconds - (loop.time() - started_at)
            if remaining_total <= 0:
                raise ChatStreamTimeoutError("stream_total_timeout")

            phase_timeout = first_token_timeout_seconds if first_event else idle_timeout_seconds
            wait_timeout = min(phase_timeout, remaining_total)
            try:
                event = await asyncio.wait_for(iterator.__anext__(), timeout=wait_timeout)
            except StopAsyncIteration:
                return
            except asyncio.TimeoutError as exc:
                timeout_kind = (
                    "stream_total_timeout"
                    if remaining_total <= phase_timeout
                    else "first_token_timeout" if first_event else "stream_idle_timeout"
                )
                raise ChatStreamTimeoutError(timeout_kind) from exc

            first_event = False
            yield event
    finally:
        close = getattr(iterator, "aclose", None)
        if close is not None:
            await close()


def _truncate_diagnostic_text(value: Any, max_chars: int) -> Any:
    if not isinstance(value, str):
        return value
    if len(value) <= max_chars:
        return value
    return value[:max_chars].rstrip() + "...[truncated]"


def _summarize_context_details(details: dict[str, Any]) -> dict[str, Any]:
    """为context_info保留有限诊断摘要，完整来源与工具轨迹通过独立事件发送。"""
    compact: dict[str, Any] = {}
    budget = public_context_budget(details.get("context_budget"))
    if budget is not None:
        compact["context_budget"] = budget
    memory = details.get("memory_retrieval")
    if isinstance(memory, dict):
        compact["memory_retrieval"] = memory

    attachment_chunks = details.get("attachment_chunks")
    if isinstance(attachment_chunks, list):
        compact["attachment_chunks"] = [
            {
                **chunk,
                "preview": _truncate_diagnostic_text(chunk.get("preview"), 360),
                "expanded_preview": _truncate_diagnostic_text(chunk.get("expanded_preview"), 720),
            }
            for chunk in attachment_chunks[:8]
            if isinstance(chunk, dict)
        ]

    external_sources = details.get("external_sources")
    if isinstance(external_sources, list):
        compact["external_sources"] = [
            {
                "source_type": source.get("source_type"),
                "provider": source.get("provider"),
                "title": _truncate_diagnostic_text(source.get("title"), 80),
                "display_text": _truncate_diagnostic_text(source.get("display_text"), 120),
                "url": _truncate_diagnostic_text(source.get("url"), 120),
                "rank": source.get("rank"),
                "score": source.get("score"),
                "citation_label": source.get("citation_label"),
                "metadata": {
                    key: _truncate_diagnostic_text(value, 80)
                    for key, value in (source.get("metadata") or {}).items()
                    if key in {"tool", "query", "domain", "city", "province", "name", "address", "type"}
                },
            }
            for source in external_sources[:3]
            if isinstance(source, dict)
        ]

    tool_plan = details.get("tool_plan")
    if isinstance(tool_plan, dict):
        compact["tool_plan"] = {
            "router": tool_plan.get("router"),
            "should_use_tools": tool_plan.get("should_use_tools"),
            "need_more_rounds": tool_plan.get("need_more_rounds"),
            "calls": [
                {
                    "tool_key": call.get("tool_key"),
                    "display_name": call.get("display_name"),
                    "confidence": call.get("confidence"),
                }
                for call in (tool_plan.get("calls") or [])[:5]
                if isinstance(call, dict)
            ],
        }

    active_skill = details.get("active_skill")
    if isinstance(active_skill, dict):
        compact["active_skill"] = {
            "skill_key": active_skill.get("skill_key"),
            "activation_mode": active_skill.get("activation_mode", "explicit"),
            "version": active_skill.get("version"),
            "display_name": _truncate_diagnostic_text(active_skill.get("display_name"), 80),
            "allowed_tool_keys": [
                str(tool_key)[:128]
                for tool_key in (active_skill.get("allowed_tool_keys") or [])[:16]
            ],
        }

    evidence_sufficiency = details.get("evidence_sufficiency")
    if isinstance(evidence_sufficiency, dict):
        compact["evidence_sufficiency"] = {
            "status": evidence_sufficiency.get("status"),
            "required_source_types": evidence_sufficiency.get("required_source_types", []),
            "available_source_types": evidence_sufficiency.get("available_source_types", []),
            "reasons": evidence_sufficiency.get("reasons", []),
        }

    # 运行模式和预算是前端诊断面板需要的安全摘要；不携带参数、URL 或 Provider 原文。
    for key in ("tool_run_policy", "tool_run_budget"):
        value = details.get(key)
        if isinstance(value, dict):
            compact[key] = value

    return compact


def _stream_event(event_type: str, **payload: Any) -> dict:
    # 进程内传递业务对象；仅HTTP订阅边界编码为SSE。
    return {"type": event_type, **payload}


def _persist_stream_result(
    context: ChatExecutionContext,
    *,
    status_value: str,
    content_parts: list[str],
    reasoning_parts: list[str],
) -> bool:
    """统一收口流式结果，避免完成、取消和失败分支写出不同的消息字段。"""
    content = "".join(content_parts)
    audit = _stream_citation_audit(context, content=content, status_value=status_value)
    reasoning_content = "".join(reasoning_parts) or None
    external_sources = (
        json.dumps(context.external_sources, ensure_ascii=False) if context.external_sources else None
    )
    knowledge = getattr(context, "knowledge_review", None)
    if knowledge and status_value == "done":
        knowledge.check_publication(context.message_service.repo.db, audit.get("answer_review_status"))
    persisted = context.message_service.save_generation_result(
        message=context.assistant_message,
        generation_id=getattr(context, "generation_id", None),
        content=content,
        reasoning_content=reasoning_content,
        external_sources=external_sources,
        status=status_value,
        citation_audit=json.dumps(audit, ensure_ascii=False),
    )
    if not persisted:
        # 另一个请求已经换代并接管了同一条 assistant。旧请求可以结束，
        # 但不能再写消息、指标或自动记忆任务。
        return False
    # Observability is a separate best-effort record. The assistant message is
    # already committed above; metric persistence must never change chat outcome.
    try:
        metric_db = context.message_service.repo.db
        metric = metric_db.scalars(
            select(ChatRuntimeMetric)
            .where(ChatRuntimeMetric.assistant_message_id == context.assistant_message.id)
            .limit(1)
        ).first()
        if not metric:
            metric = ChatRuntimeMetric(
                user_id=context.conversation.user_id,
                conversation_id=context.conversation.id,
                assistant_message_id=context.assistant_message.id,
                provider_type=context.provider_type,
                model_name=context.resolved_model,
                status=status_value,
            )
            metric_db.add(metric)
        metric.provider_type = context.provider_type
        metric.model_name = context.resolved_model
        metric.status = status_value
        metric.stats_json = json.dumps(context.context_stats, ensure_ascii=False, default=str)
        metric_db.commit()
    except Exception:
        context.message_service.repo.db.rollback()
        logger.warning("Failed to persist chat runtime metrics")
    if status_value == "done":
        # 自动记忆只落一个持久化 extraction job；真正的 LLM 提取由独立 worker
        # 完成并生成 pending 候选，不延长当前 HTTP 流，也不会直接激活记忆。
        try:
            from app.services.memory_candidate_runtime import MemoryExtractionJobService

            MemoryExtractionJobService(context.message_service.repo.db).enqueue_after_turn(
                user_id=context.conversation.user_id,
                conversation_id=context.conversation.id,
                assistant_message_id=context.assistant_message.id,
            )
        except Exception:
            context.message_service.repo.db.rollback()
            logger.warning("Failed to enqueue memory candidate extraction job")
    return True


def _stream_citation_audit(context, *, content: str, status_value: str) -> dict:
    """每次终态都记录引用质量，不修改原文或把标签问题混成传输失败。"""
    audit = audit_answer_citations(content, sources=context.external_sources, generation_status=status_value,
        smalltalk=context.context_details.get("citation_smalltalk", False),
        known_labels=context.context_details.get("known_source_labels", ()))
    if review_status := context.context_stats.get("answer_review_status"):
        audit["answer_review_status"] = review_status
        audit["support_checked"] = review_status in {"passed", "revised"}
        if not audit["support_checked"] and review_status != "citation_only" and status_value == "done":
            audit["status"] = "needs_review"
    context.context_details["citation_audit"] = audit
    context.context_stats.update({"citation_audit_status": audit["status"],
        "citation_unknown_count": len(audit["unknown_labels"]), "citation_excluded_count": len(audit["excluded_labels"]),
        "citation_missing": int(audit["missing_citation"])})
    return audit


async def _persist_stream_result_nonblocking(
    context: ChatExecutionContext,
    *,
    status_value: str,
    content_parts: list[str],
    reasoning_parts: list[str],
    assistant_message_id: str,
    conversation_id: str,
    user_id: str,
    postgresql: bool,
) -> bool:
    """在流式事件循环外收口 PostgreSQL 写入，保留 SQLite 测试兼容路径。"""

    if not postgresql:
        # 内存 SQLite 测试数据库没有可复用的全局异步连接串，继续使用测试会话。
        return _persist_stream_result(
            context,
            status_value=status_value,
            content_parts=content_parts,
            reasoning_parts=reasoning_parts,
        )

    audit = _stream_citation_audit(context, content="".join(content_parts), status_value=status_value)
    snapshot = ChatPersistenceSnapshot(
        assistant_message_id=assistant_message_id,
        conversation_id=conversation_id,
        user_id=user_id,
        generation_id=getattr(context, "generation_id", None),
        provider_type=context.provider_type,
        model_name=context.resolved_model,
        status=status_value,
        content="".join(content_parts),
        reasoning_content="".join(reasoning_parts) or None,
        external_sources=(
            json.dumps(context.external_sources, ensure_ascii=False) if context.external_sources else None
        ),
        context_stats=context.context_stats,
        citation_audit=json.dumps(audit, ensure_ascii=False),
        knowledge_review=getattr(context, "knowledge_review", None),
    )
    return await persist_stream_result(snapshot)


def _provider_events(context, provider_service, *, json_mode=False):
    return provider_service.stream_chat_events(
        provider_type=context.provider_type,
        base_url=context.base_url,
        api_key=context.api_key,
        model_name=context.resolved_model,
        messages=context.history_messages,
        temperature=context.temperature,
        top_p=context.top_p,
        max_tokens=context.max_tokens,
        thinking_enabled=context.thinking_enabled,
        thinking_budget=context.thinking_budget,
        prompt_cache_key=context.prompt_cache_key,
        prompt_cache_breakpoint=context.prompt_cache_breakpoint,
        **({"json_mode": True} if json_mode else {}),
    )


def _timed_events(provider_events):
    return _iter_with_stream_timeouts(
        provider_events,
        first_token_timeout_seconds=settings.chat_first_token_timeout_seconds,
        idle_timeout_seconds=settings.chat_stream_idle_timeout_seconds,
        total_timeout_seconds=settings.chat_stream_total_timeout_seconds,
    )


_COUNTERS = ('input_tokens', 'output_tokens', 'cached_input_tokens', 'cache_creation_input_tokens')


def _begin_usage(stats, name):
    attempts = stats.setdefault(name, [])
    attempts.append({})
    for key in _COUNTERS:
        stats.pop('provider_' + key, None)
    return attempts


def _record_usage(stats, attempts, data):
    # 一次请求可能重复上报累计值。只有每次都提供此字段时才能给出合计。
    for key in _COUNTERS:
        value = data.get(key)
        if type(value) is int and value >= 0:
            attempts[-1][key] = value
            if all(key in item for item in attempts):
                stats['provider_' + key] = sum(item[key] for item in attempts)


async def collect_followup(context, provider_service) -> str:
    """只在内存中收集候选。推理、原始响应和 Provider 自定义字段都不进入消息或事件。"""
    parts, size, finished = [], 0, False
    stats = context.context_stats
    attempts = _begin_usage(stats, 'followup_usage')
    stats['followup_requests'] = len(attempts)
    events = _provider_events(context, provider_service, json_mode=True)
    async with aclosing(_timed_events(events)) as stream:
        async for event in stream:
            if event.type == 'provider_usage' and event.data:
                _record_usage(stats, attempts, event.data)
            elif event.type == 'provider_finish':
                reason = (event.data or {}).get('finish_reason')
                if reason == 'length':
                    raise ChatOutputLimitError()
                if finished or reason != 'stop':
                    raise ValueError('跟进判断未正常结束')
                finished = True
            elif event.type == 'answer_delta':
                if finished:
                    raise ValueError('跟进判断结束后仍有输出')
                size += len(event.text)
                if size > settings.chat_run_max_chars:
                    raise ChatOutputLimitError('storage')
                parts.append(event.text)
    if not finished:
        raise ValueError('跟进判断缺少完整结束信号')
    return ''.join(parts)


async def _answer_events(context, provider_service, retry_provider, verify):
    """只重发最终模型请求。消费到迭代结束才信任 stop，避免重复结束或迟到数据触发补试。"""
    stats = context.context_stats
    for attempt in range(MAX_GENERATION_ATTEMPTS):
        attempts = _begin_usage(stats, "provider_usage_by_attempt")
        finish = usage = None
        emitted = received = False
        failure = None
        delay = 0
        stream = _provider_events(context, provider_service)
        agent_plugins.emit("answer_request", count=attempt + 1)
        status = "failed"
        try:
            async for event in stream:
                received = True
                if finish is not None:
                    raise ProviderStreamError("provider_stream_invalid")
                if event.type == "provider_finish":
                    data = getattr(event, "data", None)
                    reason = data.get("finish_reason") if isinstance(data, dict) else None
                    if reason in ("content_filter", "refusal"):
                        raise ProviderStreamError("provider_refused")
                    if reason not in ("stop", "length"):
                        raise ProviderStreamError("provider_stream_invalid")
                    finish = event
                elif event.type in ("answer_delta", "reasoning_delta"):
                    # 空白、隐藏的思考与待审草稿同样算作已输出，不能重发。
                    emitted = True
                    yield event
                elif event.type == "provider_usage":
                    if event.data:
                        _record_usage(stats, attempts, event.data)
                        usage = event.data
                else:
                    raise ProviderStreamError("provider_stream_invalid")
            if finish:
                status = "completed" if emitted else "empty"
        except (asyncio.CancelledError, GeneratorExit):
            status = "cancelled"
            raise
        except Exception as exc:
            if received or attempt or not retry_provider:
                raise
            delay = retry_delay(exc)
            if delay is None:
                raise
            failure = exc
        finally:
            agent_plugins.emit("answer_request_finish", status, attempt + 1)
            close = getattr(stream, "aclose", None)
            if close:
                await close()
        if usage:
            yield ChatStreamEvent("provider_usage", data={**usage, **attempts[-1]})
        empty = not emitted and finish and finish.data["finish_reason"] == "stop"
        if not attempt and retry_provider and (failure or empty):
            reason = "provider_busy" if failure else "empty_response"
            if await retry_provider(reason, delay, verify):
                continue
            if failure:
                raise failure
            raise ChatEmptyResponseError()
        if not finish:
            raise ProviderStreamError("provider_stream_incomplete")
        yield finish
        return


def generate_chat_events(
    context: ChatExecutionContext,
    provider_service: ChatProviderService,
    *,
    persist_callback=None,
    retry_provider=None,
) -> AsyncIterator[dict]:
    """统一生成、超时、审计和收口，只返回业务事件，不创建HTTP响应。

    正式Web路径只订阅Worker已经持久化的事件；本函数由Worker或诊断脚本调用。
    persist_callback让ChatRun在自己的租约保护事务中同时保存消息与任务终态。
    """

    if getattr(context, 'followup', None) is not None:
        raise ValueError('跟进候选不能经普通会话流式发布')
    # 先把 ORM 对象身份冻结为普通字符串。后续模型流可能持续数分钟，不能让
    # 请求 Session 因一次 ORM 属性刷新在 PostgreSQL 中保持 idle-in-transaction。
    db = context.message_service.repo.db
    postgresql = getattr(getattr(db.bind, "dialect", None), "name", "") == "postgresql"
    conversation_id = str(context.conversation.id)
    user_id = str(context.conversation.user_id)
    assistant_message_id = str(context.assistant_message.id)
    verify_memory = getattr(context, "verify_memory", None)
    verify_tool_evidence = getattr(context, "verify_tool_evidence", None)
    review_required = getattr(context, "review_required", False) and not getattr(context, "verified_file_edit_answer", None)
    knowledge = getattr(context, "knowledge_review", None)
    history = getattr(context, "question_history", None)
    hold_draft = review_required or bool(history)
    query = str(getattr(context.user_message, "content", "") or "") if review_required else ""
    if getattr(context, 'verified_file_edit_answer', None) is not None:
        context.context_stats['answer_origin'] = 'verified_file_edit_status'

    async def text_generator():
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        error = None
        persisted = None
        async def save(status_value):
            if persist_callback is not None:
                return await persist_callback(status_value, content_parts, reasoning_parts, error)
            if knowledge and status_value != "done":
                # 诊断脚本没有 Worker 的终态事务，失败时同样不得保存候选与旧片段。
                content_parts.clear()
                reasoning_parts.clear()
                context.external_sources = []
            return await _persist_stream_result_nonblocking(
                context, status_value=status_value, content_parts=content_parts,
                reasoning_parts=reasoning_parts, assistant_message_id=assistant_message_id,
                conversation_id=conversation_id, user_id=user_id, postgresql=postgresql)
        try:
            if verify_tool_evidence:
                await verify_tool_evidence()
            # 含知识库的来源与回答一同发布，避免失效或取消后仍能重放片段。
            details = context.context_details if not knowledge else {**context.context_details, "external_sources": []}
            # 诊断通过业务事件发送，最终由订阅边界编码为SSE。
            yield _stream_event("context_info", conversation_id=conversation_id, info={
                "notices": context.context_notices,
                "stats": {key: str(value) for key, value in context.context_stats.items() if key != "memory_retrieval"},
                "details": _summarize_context_details(details),
            })
            # 工具事件先发给前端，让用户看到“为什么调用工具、调用了什么、是否成功”。
            for tool_event in context.tool_events:
                event_type = str(tool_event.get("type") or "")
                payload = {key: value for key, value in tool_event.items() if key != "type"}
                if event_type:
                    yield _stream_event(event_type, **payload)
            if not knowledge and (context.tool_events or context.external_sources):
                if verify_tool_evidence:
                    await verify_tool_evidence()
                yield _stream_event(
                    "tool_sources",
                    sources=context.external_sources,
                )
            async def verified_edit_events():
                yield ChatStreamEvent(type='answer_delta', text=context.verified_file_edit_answer)

            async def verify():
                if verify_tool_evidence:
                    await verify_tool_evidence()
                if verify_memory:
                    await verify_memory()
                if knowledge:
                    await knowledge.verify()

            if getattr(context, 'verified_file_edit_answer', None) is not None:
                # 状态来源是本轮实际记录；不调用最终模型，沿用正常流式持久化和generation校验。
                provider_events = verified_edit_events()
            else:
                await verify()
                provider_events = _answer_events(context, provider_service, retry_provider, verify)
            provider_events = _timed_events(provider_events)
            draft_parts = []
            output_chars = 0
            length_stopped = False
            async with aclosing(provider_events):
                async for event in provider_events:
                    if event.type == "provider_finish" and event.data:
                        reason = str(event.data.get("finish_reason") or "unknown")
                        context.context_stats["provider_finish_reason"] = reason
                        yield _stream_event("provider_finish", finish_reason=reason)
                        length_stopped |= reason == "length"
                        continue
                    if event.type in {"reasoning_delta", "answer_delta"} and not (
                        hold_draft and event.type == "reasoning_delta"
                    ):
                        output_chars += len(event.text)
                        if output_chars > settings.chat_run_max_chars:
                            raise ChatOutputLimitError("storage")
                    if event.type == "reasoning_delta":
                        if hold_draft:
                            continue
                        reasoning_parts.append(event.text)
                        # reasoning_delta 是深度思考过程；单独存储，避免混入最终回答正文。
                        yield _stream_event("reasoning_delta", text=event.text)
                        continue
                    if event.type == "answer_delta":
                        if hold_draft:
                            draft_parts.append(event.text)
                            continue
                        content_parts.append(event.text)
                        if knowledge:
                            continue
                        # answer_delta 才是最终回答正文。
                        yield _stream_event("answer_delta", text=event.text)
                        continue
                    if event.type == "provider_usage" and event.data:
                        # usage 事件来自 Provider 最终 chunk，不包含凭据；它让前端/测试能够
                        # 区分“理论前缀可复用”和“Provider 实际命中 cached tokens”。
                        context.context_stats.update(
                            {
                                "prompt_cache_mode": event.data.get("prompt_cache_mode", "none"),
                                "prompt_cache_request_key_sent": int(
                                    bool(event.data.get("prompt_cache_request_key_sent", False))
                                ),
                                "prompt_cache_usage_available": int(
                                    bool(event.data.get("prompt_cache_usage_available", False))
                                ),
                                "prompt_cache_usage_support": event.data.get(
                                    "prompt_cache_usage_support", "none"
                                ),
                            }
                        )
                        yield _stream_event("provider_usage", **event.data)

            if length_stopped:
                raise ChatOutputLimitError()
            if not any(text.strip() for text in (draft_parts if hold_draft else content_parts)):
                raise ChatEmptyResponseError()
            if review_required:
                yield _stream_event("run_phase", phase="review")
                if verify_tool_evidence:
                    await verify_tool_evidence()
                approved, status_value = await review_agent_answer(context, provider_service, query=query,
                    draft="".join(draft_parts))
                if verify_tool_evidence:
                    await verify_tool_evidence()
                if verify_memory:
                    await verify_memory()
                context.context_stats["answer_review_status"] = status_value
                if status_value == "budget_exhausted":
                    raise ChatOutputLimitError("review")
                if approved and approved.strip():
                    if len(approved) > settings.chat_run_max_chars:
                        raise ChatOutputLimitError("storage")
                    content_parts.append(approved)
                else:
                    message = "本次未能核实完整回答。"
                    if context.external_sources:
                        message += "可以查看本轮已取得的来源，或缩小问题范围后重试。"
                    else:
                        message += "可以补充可核实的材料，或缩小问题范围后重试。"
                    content_parts.append(message)
                # 审核后的正文仅随正式结果写入，避免取消时保存未核实的草稿。
            elif history:
                # 生成期间可能发生删除或撤权。复核前，正文与思考都不得进入可重放事件。
                await verify()
                content_parts.extend(draft_parts)
            persisted = await save("done")
            if not persisted:
                yield _stream_event(
                    "model_error",
                    error="该回答已被新的生成请求接管。",
                    error_code="generation_superseded",
                    assistant_message_id=assistant_message_id,
                )
                return
            if knowledge and persist_callback is None:
                yield _stream_event("tool_sources", sources=context.external_sources)
            if hold_draft or knowledge:
                yield _stream_event("answer_delta", text="".join(content_parts))
            yield _stream_event("citation_audit", audit=context.context_details["citation_audit"])
            yield _stream_event("done", assistant_message_id=assistant_message_id)
        except (ChatLeaseLost, ChatToolStateUnavailable):
            # 权限复核失败由 Worker 收口，避免把失效来源或草稿一并写入终态。
            raise
        except asyncio.CancelledError:
            # 生成任务被取消时保存部分内容；浏览器断开只影响SSE订阅，不取消Worker生成器。
            # 短时间屏蔽外部取消以完成数据库收口，避免部分回答永久留在streaming。
            with anyio.move_on_after(10, shield=True) as save_scope:
                try:
                    await save("cancelled")
                except Exception:
                    logger.warning("Failed to persist cancelled chat stream")
            if save_scope.cancel_called:
                logger.warning("Timed out while persisting cancelled chat stream")
            raise
        except Exception as exc:
            if isinstance(exc, KnowledgeScopeChanged) and persist_callback is not None:
                raise
            # 模型错误也要保存 partial content/reasoning/sources，否则刷新后会丢失已生成片段和诊断线索。
            # 不记录原始异常文本：第三方 SDK 可能把 URL、响应正文或凭据片段放进异常消息。
            if isinstance(exc, ChatStreamTimeoutError):
                logger.warning("Chat provider stream timed out: %s", exc.timeout_kind)
            else:
                logger.error("Chat provider stream failed: %s", type(exc).__name__)
            error = exc
            if persisted is None:
                persisted = await save("failed")
            if not persisted:
                yield _stream_event(
                    "model_error",
                    error="该回答已被新的生成请求接管。",
                    error_code="generation_superseded",
                    assistant_message_id=assistant_message_id,
                )
                return
            error_code, public_error = _public_stream_error(exc)
            yield _stream_event("citation_audit", audit=context.context_details["citation_audit"])
            yield _stream_event(
                "model_error",
                error=public_error,
                error_code=error_code,
                assistant_message_id=assistant_message_id,
            )
            return

    if postgresql:
        db.close()
    return text_generator()
