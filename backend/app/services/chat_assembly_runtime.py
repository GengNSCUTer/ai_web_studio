"""一次 Chat 上下文组装的请求级中间结果。

这些对象只存在于当前请求的 Runtime Context，不进入 LangGraph State，也不写入
Checkpointer。它们可以包含证据对象和 ORM 外的值副本，但不能包含 Session 凭据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ChatAssemblyRuntime:
    conversation: Any
    history_rows: list[Any]
    user_message: Any
    assistant_message: Any
    runtime: Any
    thinking_enabled: bool
    thinking_budget: int | None
    web_search_enabled: bool
    knowledge_base_id: str | None = None
    knowledge_base_ids: list[str] | None = None
    skill_context: Any = None
    tool_run_mode: str = "quick_chat"
    history_mode: str = "complete"
    coverage_state: tuple | None = None
    coverage_through: tuple | None = None
    query: str = ""
    conversation_id: str | None = None
    user_message_id: str | None = None
    project_id: str | None = None
    system_prompt: str | None = None
    memory_read_settings: Any = None
    attachments: list[Any] = field(default_factory=list)
    current_user_payload: dict[str, Any] = field(default_factory=dict)
    resource_selections: list[dict[str, Any]] = field(default_factory=list)
    assistant_generation_id: str | None = None
    assistant_id: str | None = None
    bounded_history: bool = False
    history_through_message_id: str | None = None
    history_snapshot: list[tuple[Any, ...]] = field(default_factory=list)
    memory_bundle: Any = None
    had_attachment_context: bool = False
    attachment_candidate_chars: int = 0
    attachment_candidate_tokens: int = 0
    attachment_context_result: Any = None
    resource_sources: list[Any] = field(default_factory=list)
    resource_notices: list[str] = field(default_factory=list)
    resource_service: Any = None
    external_context_result: Any = None
    evidence_sufficiency: Any = None
    knowledge_context_result: Any = None
    retrieval_log_ids: list[str] = field(default_factory=list)
    summary_bundle: Any = None
    prompt_result: Any = None
    governed_context: Any = None
    memory_diagnostics: dict[str, Any] = field(default_factory=dict)
    prompt_diagnostics: Any = None
    planner_stats: dict[str, int] = field(default_factory=dict)
    method_terms: dict[str, str] = field(default_factory=dict)
    question_history: Any = None
    reference_methods: list[Any] = field(default_factory=list)
    phases: list[str] = field(default_factory=list)
