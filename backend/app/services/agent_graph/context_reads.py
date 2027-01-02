"""Auto 的按需只读上下文。正文留在本次组装，图中只保存原任务位置和计数。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.services import agent_plugins
from app.services.chat_run_guard import check_chat_execution
from app.services.tools.action_guard import tools_forbidden
from app.services.tools.schemas import ToolTraceEvent
from app.services.tools.validation import ToolSchemaValidationError


@dataclass(frozen=True)
class BoundRead:
    """正文暂留请求内，只有原始版本绑定通过复核才能采用。"""
    bindings: list[list[str]]
    accept: Callable[[], None]


@dataclass(frozen=True)
class ContextReader:
    description: str
    read: Callable[[str], Awaitable[int | BoundRead]]
    accepts: Callable[[str], bool] = bool
    preview: Callable[[bool], Awaitable[dict]] | None = None
    version: Callable[[str], str] | None = None


def available(context, agent):
    service = getattr(context, "service", None)
    readers = getattr(service, "context_readers", None)
    scope = getattr(getattr(service, "executor", None), "research_scope", None)
    if (not readers or getattr(context, "team_member", None) or agent.get("file_read_only")
            or any(getattr(scope, key, None) for key in ("task_id", "handoff_id"))
            or tools_forbidden(context.query)):
        return {}
    from app.services.tools.selector import ToolCandidateSelector
    if (ToolCandidateSelector._knowledge_only(context.query) or getattr(scope, "team_mode", False)
            or getattr(getattr(context, "persistence", None), "team_mode", False)):
        readers = {k: v for k, v in readers.items() if k == "knowledge"}
    return agent_plugins.visible_resources(readers)


def request(context, agent, resource, focus):
    reader = available(context, agent).get(resource)
    start = context.query.find(focus)
    if (not reader or start < 0 or not 2 <= len(focus) <= 300 or not reader.accepts(focus)
            or focus == context.query.strip()):
        raise ToolSchemaValidationError("仅可使用本轮提供的资源和原任务中尚未检索的连续子问题。")
    history = agent.get("context_reads", ())
    if any(row["resource"] == resource and context.query[row["start"]:row["end"]].casefold() == focus.casefold()
           for row in history):
        raise ToolSchemaValidationError("已查过此资源和片段，请勿重复。若已具备依据可 finish；仍有缺口只补查不同子问题或使用其他获准工具。")
    return {"resource": resource, "start": start, "end": start + len(focus),
            **({"version": reader.version(focus)} if reader.version else {})}


async def _read(context, state, item):
    agent = state["agent_state"]
    reader = available(context, agent).get(item["resource"])
    text = context.query[item["start"]:item["end"]]
    if (not reader or not reader.accepts(text) or not 2 <= len(text) <= 300 or text == context.query.strip()
            or (reader.version and reader.version(text) != item.get("version"))
            or not state["budget"].remaining_wall_clock_ms):
        return 0
    await check_chat_execution()
    if context.persistence and not await asyncio.to_thread(context.persistence.reserve_context_read):
        return 0
    try:
        async with asyncio.timeout(state["budget"].remaining_wall_clock_ms / 1000):
            count = await reader.read(text)
    except TimeoutError:
        return 0
    await check_chat_execution()
    if isinstance(count, BoundRead):
        if "added" in item and item.get("bindings") != count.bindings:
            return 0
        item["bindings"] = count.bindings
        count.accept()
        return len(count.bindings)
    return count


async def apply_read(context, state):
    item = state.pop("pending_context_read")
    budget = state["budget"]
    budget.record_attempted_tool_calls(1)
    count = await _read(context, state, item)
    state["agent_state"].setdefault("context_reads", []).append({**item, "added": count})
    state["events"].append(ToolTraceEvent("tool_context_read", {
        "round": state["round_index"], "resource": item["resource"], "added": count}))
    return count


async def restore(context, state):
    """接管时从有权读取的资源重取正文，旧计数永远不能证明当前可见性。"""
    for item in state["agent_state"].get("context_reads", ()):
        count = await _read(context, state, item) if item["added"] else 0
        context.restored_context_counts.append(count)
    context.restored_attempts = await asyncio.to_thread(context.persistence.attempts_used)
