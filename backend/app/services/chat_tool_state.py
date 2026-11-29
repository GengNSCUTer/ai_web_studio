"""工具循环的原生检查点通道及明确的可恢复字段。"""

from typing import TypedDict

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from app.services.tools.runtime_codec import TYPES


class ChatToolCheckpointState(TypedDict, total=False):
    checkpoint_schema: int
    checkpoint_policy: dict
    budget_state: dict
    plan_state: dict
    progress_state: dict
    evidence_state: dict


CHANNEL_FIELDS = {
    "checkpoint_policy": ("version", "policy", "skill"),
    "budget_state": ("budget", "wall_deadline"),
    "plan_state": ("plan", "tool_snapshots", "parameters_redacted", "used_call_ids", "blockers"),
    "progress_state": ("round_index", "routed_query", "last_plan", "planning_elapsed_ms", "execution_elapsed_ms",
                       "selected_tool", "error_message", "terminal_reason", "next_action",
                       "workflow_aggregate_status", "workflow_aggregate"),
    "evidence_state": ("observations", "events", "sources", "notices", "raw_sources_total",
                       "duplicate_sources_total", "projection_reports", "workflow_result"),
}
CONTROL_FIELDS = frozenset((*CHANNEL_FIELDS["checkpoint_policy"], *CHANNEL_FIELDS["budget_state"],
                            *CHANNEL_FIELDS["plan_state"], "workflow_result"))
LOOP_FIELDS = tuple(name for channel in ("progress_state", "evidence_state")
                    for name in CHANNEL_FIELDS[channel] if name not in CONTROL_FIELDS)


def chat_state_serializer():
    return JsonPlusSerializer(allowed_msgpack_modules=[
        (cls.__module__, cls.__name__) for cls in TYPES.values()
    ])


def restore_channels(values, decode=None):
    fields = {}
    for channel, names in CHANNEL_FIELDS.items():
        group = values.get(channel)
        expected = set(names)
        if channel == "progress_state" and isinstance(group, dict) and "agent_state" in group:
            expected.add("agent_state")
        if not isinstance(group, dict) or set(group) != expected:
            raise ValueError("图状态缺少恢复字段")
        fields.update(group)
    if decode is not None:
        fields = decode(fields)
    return {"loop": {name: fields[name] for name in LOOP_FIELDS},
            **{name: fields[name] for name in CONTROL_FIELDS},
            **({"agent_state": fields["agent_state"]} if "agent_state" in fields else {})}
