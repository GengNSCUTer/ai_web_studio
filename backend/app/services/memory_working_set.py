"""从紧邻的成功 ChatRun 复核续问仍然适用的事实。"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import aliased

from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.user_setting import UserSetting
from app.repositories.conversation_repo import ConversationRepository
from app.repositories.memory_repo import UserMemoryRepository
from app.services.memory_coverage import rank_facts
from app.services.memory_extraction_policy import requests_no_persistence
from app.services.memory_injection_policy import (
    MULTI_FACT_LIMIT, applicable_behavior_keys, decide_memory_read,
)
from app.services.memory_retrieval_service import MemoryRetrievalResult, MemoryRetrievalService
from app.services.memory_service import MemoryService


@dataclass(frozen=True)
class PreviousMemoryTurn:
    conversation_id: str
    current_user_message_id: str
    user_message_id: str
    user_generation_id: str
    prior_query: str
    assistant_message_id: str
    assistant_generation_id: str


def _previous_injection(db, turn: PreviousMemoryTurn, user_id: str, project_id: str | None):
    previous_user = aliased(Message)
    assistant = aliased(Message)
    current_message = aliased(Message)
    # 历史预检可能排除部分消息。用持久化序号识别物理删除留下的缺口。
    context_json = db.scalar(select(ChatRun.context_json)
        .select_from(ChatRun)
        .join(Conversation, Conversation.id == ChatRun.conversation_id)
        .join(previous_user, previous_user.id == ChatRun.user_message_id)
        .join(assistant, assistant.id == ChatRun.assistant_message_id)
        .join(current_message, current_message.id == turn.current_user_message_id)
        .where(
            ChatRun.source == "chat", previous_user.origin == "chat",
            assistant.origin == "chat", current_message.origin == "chat",
            ChatRun.user_id == user_id, ChatRun.project_id == project_id,
            Conversation.id == turn.conversation_id, Conversation.user_id == user_id,
            Conversation.project_id == project_id,
            previous_user.conversation_id == Conversation.id, assistant.conversation_id == Conversation.id,
            current_message.conversation_id == Conversation.id,
            previous_user.id == turn.user_message_id, previous_user.generation_id == turn.user_generation_id,
            previous_user.role == "user", previous_user.status == "done",
            assistant.id == turn.assistant_message_id, assistant.role == "assistant", assistant.status == "done",
            current_message.role == "user", assistant.history_mode == "complete",
            assistant.sequence == current_message.sequence - 1, previous_user.sequence == assistant.sequence - 1,
            ChatRun.generation_id == turn.assistant_generation_id, assistant.generation_id == ChatRun.generation_id,
            ChatRun.status == "succeeded", assistant.content != "",
        ))
    if context_json is None:
        return []
    details = _json_field(json.loads(context_json), "details")
    diagnostics = _json_field(details, "memory_retrieval")
    injected = _json_field(diagnostics, "injected")
    return injected[:MULTI_FACT_LIMIT] if isinstance(injected, list) else []


def _json_field(value, field):
    return value.get(field) if isinstance(value, dict) else None


def _has_evidence(record):
    score = record.get("lexical_score")
    return (record.get("reason") in ("lexical", "hybrid")
            and type(score) in (int, float) and 0 < score <= 1)


def read_memory_working_set(sessions, *, turn: PreviousMemoryTurn, user_id: str, project_id: str | None,
                            query: str, max_chars: int) -> MemoryRetrievalResult | None:
    if (not turn.prior_query.strip() or requests_no_persistence(turn.prior_query)
            or decide_memory_read(turn.prior_query).reason == "user_opt_out"):
        return None
    with sessions() as db:
        setting = db.execute(select(UserSetting.memory_enabled, UserSetting.memory_max_chars)
            .where(UserSetting.user_id == user_id)).one_or_none()
        if setting is None or not setting.memory_enabled or setting.memory_max_chars <= 0:
            return None
        injected = _previous_injection(db, turn, user_id, project_id)
        # 只复用直接命中的证据，正文和优先级都以本轮核验结果为准。
        candidates = {record["id"]: record for record in injected
            if isinstance(record, dict) and record.get("type") in ("fact", "project")
            and isinstance(record.get("id"), str) and type(record.get("version")) is int
            and "project_id" in record and not record.get("behavior_key") and _has_evidence(record)}
        if not candidates:
            return None
        repo = UserMemoryRepository(db)
        service = MemoryService(repo, ConversationRepository(db))
        rows = repo.list_for_retrieval(user_id, project_id, memory_ids=candidates, include_vectors=False)
        matching = [row for row in rows if row.version == candidates[row.id]["version"]
                    and row.memory_type == candidates[row.id]["type"]]
        current, competitors = service.current_working_set(user_id, project_id, matching, query)
        current = [row for row in current if service._memory_scope(row, user_id) == candidates[row.id].get("project_id")]
        prior_query = service.normalize_text(turn.prior_query)
        semantic = {row.id: score for row in current
                    if candidates[row.id]["reason"] == "hybrid"
                    and type(score := candidates[row.id].get("semantic_score")) in (int, float) and 0 < score <= 1}
        scores = MemoryRetrievalService._lexical_scores(current, prior_query, semantic)
        facts = [row for row in current if scores[row.id] > 0]
        ranking = {row.id: service._memory_rank_score(row, scores[row.id]) for row in facts}
        facts, _ = rank_facts(facts, ranking, semantic, scores, prior_query, service._search_terms, MULTI_FACT_LIMIT)
        supported = MemoryRetrievalService._supported_facts(facts, scores, semantic, ())
        keys = applicable_behavior_keys(query)
        behavior, behavior_rows = (MemoryRetrievalService._select_behavior(service, user_id, project_id, keys)
                                   if keys else ([], 0))
        limit = min(max_chars, setting.memory_max_chars, 20000)
        context, records, behavior_text, applied = MemoryRetrievalService._render_for_chat(
            service, facts, behavior, limit, supported=supported)
        for record in records:
            record.update(reason="working_set", project_id=candidates[record["id"]]["project_id"])
        return MemoryRetrievalResult(context, [*records, *applied], {
            "mode": "working_set" if records else "behavior_only", "working_set_hit": bool(records),
            "read_rows": len(rows) + competitors + behavior_rows, "embedding_calls": 0,
        }, behavior_text)
