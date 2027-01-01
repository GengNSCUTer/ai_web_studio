"""成员资源只接受分工内线索。读取结果归当前成员，父级须按定位自行取证。"""

import asyncio
from dataclasses import dataclass
from typing import Callable, Protocol

from app.services import agent_plugins
from app.services.agent_graph.context_reads import ContextReader
from app.services.agent_team.access import Denied
from app.services.knowledge_read_runtime import KnowledgeScopeChanged
from app.services.tools.schemas import ToolTraceEvent
from app.services.tools.validation import ToolSchemaValidationError


class LocalResource(Protocol):
    def search(self, persistence, focus) -> list[dict]: ...
    def excerpts(self, db, run, refs) -> list[dict]: ...
    def review(self, persistence, refs): ...


@dataclass(frozen=True)
class TeamReader(ContextReader):
    # 向成员仅下发本地只读适配器。父级的远程检索、上下文合并回调不随之传递。
    local: LocalResource | None = None
    merge: Callable | None = None


def readers(parent):
    local = {key: item for key, item in getattr(parent.service, "context_readers", {}).items()
             if isinstance(item, TeamReader) and item.local}
    return agent_plugins.visible_resources(local)


def request(context, state, resource, focus):
    member = context.team_member
    origins = [context.query, member.hints["guidance"], member.guard.scope.original_task]
    origins.extend(source.display_text for source in state["sources"])
    origins.extend(item["excerpt"] for item in member.hints.get("findings", ()))
    if (resource not in member.resources or not 2 <= len(focus) <= 300
            or not any(focus in text for text in origins)
            or any(item["resource"] == resource and item["focus"].casefold() == focus.casefold()
                   for item in member.history)):
        raise ToolSchemaValidationError("仅可查分工已授权资源，使用原题、目标或已读摘录中尚未查询的连续片段。")
    return {"resource": resource, "focus": focus}


async def apply_read(context, state):
    member = context.team_member
    item = state.pop("pending_context_read")
    name = item["resource"]
    state["budget"].record_attempted_tool_calls(1)
    await member.authorize(sources=state["sources"], tools=1)
    # 词法查询不持有运行锁，完成后只保留经再次核权的定位。
    refs = await asyncio.to_thread(member.resources[name].search, member.persistence, item["focus"])
    previous = [ref for row in member.history for ref in row["refs"]]
    added = [ref for ref in refs if ref not in previous]
    member.history.append(dict(item, refs=added))
    await member.authorize(sources=state["sources"])
    state["agent_state"].setdefault("context_reads", []).append(dict(item, added=len(added)))
    state["events"].append(ToolTraceEvent("tool_context_read", {
        "round": state["round_index"], "resource": name, "added": len(added)}))
    return len(added)


def refresh(member, db, run):
    if not member.history:
        return
    findings = []
    for name, adapter in member.resources.items():
        refs = [ref for row in member.history if row["resource"] == name for ref in row["refs"]]
        findings.extend(adapter.excerpts(db, run, refs))
    if any(item["resource"] not in member.resources for item in member.history):
        raise Denied()
    limit = member.persistence.policy["max_calls_per_plan"]
    shown = findings[-limit:]
    per_item = member.excerpt_budget // max(1, len(shown))
    member.hints["findings"] = [dict(item, excerpt=item["excerpt"][:per_item]) for item in shown]
    member.hints["queries"] = [item["focus"] for item in member.history]


async def review(context, board, *, restoring=False):
    """父级重新查库并按回答预算收录。只向任务板返回实际保留的定位。"""
    refs = [ref for row in board["tasks"] if row["status"] != "cancelled"
            for ref in row["locators"] if ref.get("resource")]
    if not refs:
        return
    retained = []
    available = readers(context)
    for name in dict.fromkeys(ref["resource"] for ref in refs):
        group = []
        for ref in refs:
            if ref["resource"] == name and ref not in group:
                group.append(ref)
        reader = available.get(name)
        if not reader:
            raise KnowledgeScopeChanged()
        if not restoring and all(ref in board.get("verified_resources", []) for ref in group):
            retained.extend(group)
            continue
        if not await asyncio.to_thread(context.persistence.reserve_context_read):
            if restoring:
                raise KnowledgeScopeChanged()
            continue
        result = await asyncio.to_thread(reader.local.review, context.persistence, group)
        keys = await reader.merge(result)
        retained.extend(ref for ref in group if ref["chunk_id"] in keys)
    if restoring and any(ref not in retained for ref in board.get("verified_resources", [])):
        raise KnowledgeScopeChanged()
    board["verified_resources"] = retained
