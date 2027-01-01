"""独立Chat Worker：浏览器只读事件，生成、心跳和收口由本进程拥有。"""

import asyncio
from contextlib import aclosing
import json
import logging
import os
import socket
import time
from uuid import uuid4

from fastapi import HTTPException

from app.services import agent_plugins
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.user import User
from app.services.chat_agent_wait import ChatAgentWait
from app.services.chat_execution_models import ExistingTurnExecutionInput
from app.services.chat_execution_service import ChatExecutionService
from app.services.chat_provider_service import ChatProviderService, bounded_requests
from app.services.chat_run_guard import current_chat_guard
from app.services.chat_run_service import ChatLeaseLost, ChatRunOutputBudgetExceeded, ChatRunService
from app.services.chat_tool_runtime import ChatToolPersistence, ChatToolStateUnavailable, current_tool_persistence
from app.services.runtime_lease import utcnow, watch_lease
from app.services.knowledge_read_runtime import KnowledgeScopeChanged

logger = logging.getLogger(__name__)


class ChatRunWorker:
    HEARTBEAT_SECONDS = 1

    def __init__(self, *, session_factory, owner=None, provider_factory=ChatProviderService):
        self.sessions = session_factory
        self.owner = owner or f"agent-worker:{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"
        self.provider_factory = provider_factory
        self.stop = asyncio.Event()
        self.active = set()

    def request_stop(self):
        self.stop.set()
        for task in list(self.active):
            task.cancel()

    def _call(self, method, *args, **kwargs):
        with self.sessions() as db:
            return getattr(ChatRunService(db), method)(*args, **kwargs)

    def _guard(self, claim):
        with self.sessions() as db:
            run = ChatRunService(db)._locked_claim(claim)
            if run is None:
                raise ChatLeaseLost()
            mode = run.execution_mode
            db.rollback()
            return mode

    async def run_once(self, execution_mode="interactive"):
        if self.stop.is_set():
            return False
        claim = await asyncio.to_thread(self._call, "claim_next", self.owner, execution_mode)
        if not claim:
            return False
        try:
            with agent_plugins.run_scope(resumed=claim.version > 1) as outcome:
                outcome.status = "interrupted"
                return await self._run_claim(claim, outcome)
        except agent_plugins.AgentPolicyError:
            await asyncio.to_thread(self._call, "finish", claim, status="failed", error_code="agent_policy_denied")
            return True

    async def _commit(self, method, claim, *args, **kwargs):
        with agent_plugins.lifecycle("commit", "commit_finish") as commit:
            saved = await asyncio.to_thread(self._call, method, claim, *args, **kwargs)
            if not saved:
                # 失租后旧 Worker 无法裁决运行终态，任务取消信号仅表示此次领取中断。
                commit.status = "interrupted"
                agent_plugins.record_status("interrupted")
            elif method == "park_for_tools":
                commit.status = "waiting"
            elif method == "interrupt":
                commit.status = "interrupted"
            return saved

    async def _run_claim(self, claim, outcome):
        if self.stop.is_set():
            await self._commit("interrupt", claim, error_code="worker_stopped_before_start")
            return True
        # 首次领取确定截止时间，工具唤醒和故障接管沿用原期限，不能等待下一次心跳才停止。
        remaining = (claim.deadline_at - utcnow()).total_seconds() if claim.deadline_at else 0
        if remaining <= 0:
            await self._commit("finish", claim, status="expired", error_code="run_total_timeout")
            return True
        partial = {"content": None, "reasoning": None}
        task = asyncio.create_task(self._execute(claim, partial))
        self.active.add(task)
        heartbeat_stop = asyncio.Event()
        heartbeat = asyncio.create_task(watch_lease(heartbeat_stop, interval=self.HEARTBEAT_SECONDS,
            renew=lambda: self._call("heartbeat", claim), lost=task.cancel))
        try:
            await asyncio.wait_for(task, timeout=remaining)
        except ChatAgentWait as wait:
            outcome.status = "waiting"
            if not await self._commit("park_for_tools", claim, wait):
                await self._commit("interrupt", claim, error_code="tool_wait_interrupted")
        except asyncio.TimeoutError:
            await self._commit("finish", claim, status="expired", error_code="run_total_timeout",
                content=partial["content"], reasoning=partial["reasoning"])
        except asyncio.CancelledError:
            outcome.status = "cancelled"
            # 主动取消优先；有恢复记录的停机可重新排队，不把旧半截正文拼到新回答。
            await self._commit("interrupt", claim, error_code="worker_interrupted",
                content=partial["content"], reasoning=partial["reasoning"])
        except Exception as exc:
            from app.services.branch_service import BranchBudgetExceeded
            from app.services.team_budget import TeamBudgetExceeded
            from app.services.conversation_summary_service import SummaryRebuildRequired
            from app.services.context_governance_service import ContextBudgetExceeded
            if isinstance(exc, (SummaryRebuildRequired, ContextBudgetExceeded, BranchBudgetExceeded, TeamBudgetExceeded)):
                code = exc.code
            elif isinstance(exc, HTTPException) and exc.status_code == 409 and exc.detail == "计划资料或范围已变化":
                code = "schedule_scope_changed"
            elif isinstance(exc, ChatRunOutputBudgetExceeded):
                code = "output_budget_exhausted"
            elif isinstance(exc, KnowledgeScopeChanged):
                code = "knowledge_scope_changed"
            elif isinstance(exc, agent_plugins.AgentPolicyError):
                code = "agent_policy_denied"
            elif isinstance(exc, ChatToolStateUnavailable):
                code = "tool_state_unavailable"
            else:
                code = "prepare_or_worker_error"
            logger.warning("ChatRun执行失败，异常类型：%s", type(exc).__name__)
            await self._commit("finish", claim, status="failed", error_code=code,
                content=partial["content"], reasoning=partial["reasoning"])
        finally:
            heartbeat_stop.set()
            await heartbeat
            self.active.discard(task)
        return True

    async def _followup(self, claim, context):
        from app.services.chat_stream_service import collect_followup, _public_stream_error
        from app.services.context_governance_service import ContextBudgetExceeded
        from app.services.followup_decision import evaluate_candidate, repair_instruction

        result, stats = context.followup, context.context_stats
        stats['followup_requests'] = 0
        uses_model = 'outcome' not in result
        if not await asyncio.to_thread(self._call, 'start_generation', claim, uses_model=uses_model):
            raise ChatLeaseLost()
        status, error_code = 'succeeded', None
        if uses_model:
            await context.verify_tool_evidence()
        if 'outcome' not in result:
            provider = self.provider_factory()
            for attempt in range(2):
                try:
                    with agent_plugins.lifecycle("followup_request", "followup_request_finish", count=attempt + 1):
                        raw = await collect_followup(context, provider)
                except Exception as exc:
                    status, error_code = 'failed', _public_stream_error(exc)[0]
                    if attempt:
                        stats['followup_repair'] = 'failed'
                    break
                decision, issue = evaluate_candidate(raw, result['sources'])
                if attempt:
                    stats['followup_repair'] = ('unresolved' if issue or decision['outcome'] == 'incomplete'
                                                else 'repaired')
                if not issue or attempt:
                    result.update(decision)
                    break

                # 修复只给固定提示，不复述模型原答，不重新获取资料或扩大工具权限。
                stats['followup_issue'] = issue
                system, user = context.history_messages
                messages = [{**system, 'content': system['content'] + '\n' + repair_instruction(issue)}, user]
                try:
                    _, tokens = context.fit_followup(messages)
                except ContextBudgetExceeded:
                    stats['followup_repair'] = 'skipped_budget'
                    result.update(decision)
                    break
                await context.verify_tool_evidence()
                if 'outcome' in result:
                    stats['followup_repair'] = 'skipped_stale'
                    break
                if not await asyncio.to_thread(self._call, 'start_generation', claim, followup_repair=True):
                    stats['followup_repair'] = 'skipped_limit'
                    result.update(decision)
                    break
                context.history_messages = messages
                stats['prompt_total_tokens'] += tokens
        await self._commit('finish', claim, status=status, error_code=error_code,
            followup=result, metric={'provider_type': context.provider_type,
                'model_name': context.resolved_model, 'stats': context.context_stats})

    async def _execute(self, claim, partial):
        from app.services.chat_stream_service import generate_chat_events, _stream_citation_audit, _public_stream_error

        started = time.monotonic()
        token = current_chat_guard.set(lambda: self._guard(claim))
        persistence = ChatToolPersistence(self.sessions, claim)
        persistence_token = current_tool_persistence.set(persistence)
        retry_token = None
        try:
            await asyncio.to_thread(persistence.verify, bind_plugins=True)
            with self.sessions() as db:
                run = db.get(ChatRun, claim.run_id)
                if not run:
                    return
                envelope = json.loads(run.request_json)
                request = envelope["payload"]
                if (envelope.get("kind") == "new" and run.source == "chat" and not run.schedule_id
                        and run.execution_mode == "interactive" and not request.get("team_mode")
                        and not request.get("parallel_analysis") and not request.get("skill_key")
                        and request.get("tool_run_mode") == "auto"):
                    persistence.question_history_project_id = request.get("question_history_project_id")
                allow_retry = run.source == "chat" and run.execution_mode == "interactive" and not run.model_attempts
                if run.schedule_id:
                    from app.models.personal import FollowupCheck, PersonalTask
                    plan = db.get(PersonalTask, run.schedule_id)
                    is_followup = db.get(FollowupCheck, run.id) is not None
                    if (not plan or is_followup != (plan.delivery == 'followup')
                            or is_followup and (request.get("parallel_analysis") or run.agent_wait_json)):
                        raise HTTPException(409, "计划资料或范围已变化")
                persistence.parallel = request.get("parallel_analysis") is True
                if persistence.shared_budget:
                    retry_token = bounded_requests.set(True)
                    from app.services.branch_analysis import guard_generation, verify_parent
                    verify_parent(db, run)
                user = db.get(User, run.user_id)
                conversation = db.get(Conversation, run.conversation_id)
                user_message = db.get(Message, run.user_message_id)
                assistant = db.get(Message, run.assistant_message_id)
                if not user or not conversation or not user_message or not assistant:
                    raise RuntimeError("Chat任务源已删除")
                if (run.source == "schedule") != bool(run.schedule_id):
                    raise HTTPException(409, "计划资料或范围已变化")
                if assistant.generation_id != run.generation_id:
                    raise ChatLeaseLost()
                service = ChatExecutionService(db=db, current_user=user, manage_prepare_failure=False)
                from app.repositories.message_repo import ContextHistory
                history = ContextHistory([user_message])
                history.through_message_id = user_message.id
                options = {name: request.get(name) for name in (
                    "model_name", "system_prompt", "thinking_enabled", "thinking_budget", "web_search_enabled",
                    "knowledge_base_id", "knowledge_base_ids", "skill_key", "tool_run_mode")}
                with agent_plugins.lifecycle("assemble", "assemble_finish"):
                    context = await service.prepare_existing_turn_execution(ExistingTurnExecutionInput(
                        conversation=conversation, history_rows=history, user_message=user_message,
                        assistant_message=assistant, history_mode=request.get("history_mode", "complete"),
                        output_token_limit=run.max_output_tokens, schedule_id=run.schedule_id, **options))
                context.context_stats.update(chat_run_id=claim.run_id, chat_run_lease_version=claim.version,
                                             chat_run_output_token_limit=context.max_tokens)
                if getattr(context, 'followup', None) is not None:
                    retry_token = bounded_requests.set(True)
                    await self._followup(claim, context)
                    return
                if persistence.shared_budget:
                    from app.services.branch_service import prepare_branches
                    verify_parent(db, run, context=context)
                    if persistence.parallel and prepare_branches(db, run, context, claim):
                        agent_plugins.record_status("waiting")
                        return
                    guard_generation(self.sessions, claim.run_id, context)
                if not await asyncio.to_thread(self._call, "start_generation", claim,
                    uses_model=context.verified_file_edit_answer is None):
                    raise ChatLeaseLost()
                pending = []
                last_flush = time.monotonic()
                flush_lock = asyncio.Lock()

                async def flush():
                    nonlocal last_flush
                    async with flush_lock:
                        if pending:
                            batch = list(pending)
                            pending.clear()
                            if not await asyncio.to_thread(self._call, "append", claim, batch):
                                raise ChatLeaseLost()
                        last_flush = time.monotonic()

                async def persist(status_value, content_parts, reasoning_parts, error):
                    content, reasoning = "".join(content_parts), "".join(reasoning_parts)
                    knowledge = getattr(context, "knowledge_review", None)
                    history = getattr(context, "question_history", None)
                    if not knowledge and not history:
                        partial["content"], partial["reasoning"] = content, reasoning
                    if status_value == "cancelled":
                        # 由外层按取消/超时/停机原因统一收口；此处只保留尚未批量提交的片段。
                        return False
                    await flush()
                    audit = _stream_citation_audit(context, content=content, status_value=status_value)
                    code = _public_stream_error(error)[0] if error else None
                    return await self._commit("finish", claim,
                        status="succeeded" if status_value == "done" else "failed",
                        content=content, reasoning=reasoning, sources=context.external_sources, knowledge_review=knowledge,
                        question_history=history,
                        audit=audit, error_code=code, schedule_evidence=getattr(context, "schedule_evidence", None),
                        metric={"provider_type": context.provider_type,
                            "model_name": context.resolved_model, "stats": context.context_stats})

                async def retry_provider(reason, delay, verify):
                    if not agent_plugins.restrict("answer_retry", True):
                        return False
                    # 等待前先落库。进程此时退出也不能让接管者再获得一次生成额度。
                    if not await asyncio.to_thread(self._call, "reserve_provider_retry", claim, reason, delay):
                        return False
                    context.context_stats["provider_busy_retries" if reason == "provider_busy" else "provider_empty_retries"] = 1
                    if delay:
                        await asyncio.sleep(delay)
                    await verify()
                    return await asyncio.to_thread(self._guard, claim) == "interactive"

                events = generate_chat_events(context, self.provider_factory(), persist_callback=persist,
                    retry_provider=retry_provider if allow_retry and not persistence.shared_budget else None)
                # 这里只消费生成图的事件迭代器，不创建HTTP响应或等待订阅者。
                async with aclosing(events) as chunks:
                    next_chunk = None
                    try:
                        while True:
                            if next_chunk is None:
                                next_chunk = asyncio.create_task(chunks.__anext__())
                            done, _ = await asyncio.wait({next_chunk}, timeout=.15)
                            if not done:
                                # 模型暂时没有下一片段时，也按时保存已经收到的短片段。
                                await flush()
                                continue
                            try:
                                chunk = next_chunk.result()
                            except StopAsyncIteration:
                                break
                            next_chunk = None
                            event = chunk
                            if event["type"] == "answer_delta" and "first_answer_delta_ms" not in context.context_stats:
                                context.context_stats["first_answer_delta_ms"] = round((time.monotonic() - started) * 1000, 2)
                            if event["type"] == "answer_delta" and (getattr(context, "knowledge_review", None)
                                    or getattr(context, "question_history", None)
                                    or (getattr(context, "review_required", False) and not context.verified_file_edit_answer)):
                                # 正式正文已由 finish 在终态事务内写入 SSE。
                                continue
                            if event["type"] in {"done", "model_error", "citation_audit"}:
                                continue
                            if pending and event["type"] in {"answer_delta", "reasoning_delta"} and pending[-1]["type"] == event["type"]:
                                pending[-1]["text"] += event["text"]
                            else:
                                pending.append(event)
                            if time.monotonic() - last_flush >= .15 or sum(len(str(e.get("text", ""))) for e in pending) >= 512 or event["type"] not in {"answer_delta", "reasoning_delta"}:
                                await flush()
                    finally:
                        if next_chunk is not None:
                            next_chunk.cancel()
                            await asyncio.gather(next_chunk, return_exceptions=True)
        finally:
            if retry_token is not None:
                bounded_requests.reset(retry_token)
            current_tool_persistence.reset(persistence_token)
            current_chat_guard.reset(token)

    def _reconcile(self):
        self._call("reconcile")

    def _prune_events(self):
        self._call("prune_events")
