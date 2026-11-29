"""统一 Agent 图的直接状态通道以及序列化白名单。"""

from typing import TypedDict

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from app.services.tools.runtime_codec import TYPES
from app.services.tools.run_policy import ToolRunBudget
from app.services.tools.schemas import ExternalSource, ToolPlan, ToolTraceEvent
from app.services.tools.workflow import ToolRunCallLedger, ToolWorkflowAggregate


class AgentGraphState(TypedDict, total=False):
    checkpoint_schema: int
    policy: dict
    skill: dict | None
    budget: ToolRunBudget
    call_ledger: ToolRunCallLedger
    plan: ToolPlan | None
    tool_snapshots: dict
    parameters_redacted: bool
    used_call_ids: list[str]
    wave: dict | None
    round_index: int
    routed_query: str
    planning_elapsed_ms: int
    execution_elapsed_ms: int
    selected_tool: str
    error_message: str
    terminal_reason: str
    next_action: str
    workflow_aggregate: ToolWorkflowAggregate
    wait_refs: list[dict]
    agent_state: dict
    observations: list[dict]
    events: list[ToolTraceEvent | dict]
    sources: list[ExternalSource | dict]
    notices: list[str]
    raw_sources_total: int
    duplicate_sources_total: int
    projection_reports: list[dict]
    completed: bool
    background_steps: dict
    background_batch: list[str]
    background_replies: list | None
    background_wake_at: float
    plan_only: bool


def chat_state_serializer():
    return JsonPlusSerializer(allowed_msgpack_modules=[
        (cls.__module__, cls.__name__) for cls in TYPES.values()
    ])
