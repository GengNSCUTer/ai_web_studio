"""成员独立运行无持久化 Auto 图。只有父运行拥有租约、检查点和账本。"""

import asyncio
from dataclasses import dataclass, replace
import json
import time

from langsmith import tracing_context

from app.services import team_budget
from app.services.external_context_service import ExternalContextService
from app.services.tool_invocation_runtime import ToolInvocationRuntime
from app.services.tools.action_guard import ToolActionGuard
from app.services.tools.agent_goals import FILE_LOOKUP_TOOLS
from app.services.tools.catalog import ToolCatalog
from app.services.tools.db_boundary import release_read_transaction
from app.services.tools.file_intent import parse_file_intent
from app.services.tools.file_scope import FileScope, ToolRestriction, resolve_file_scope
from app.services.tools.query_rewriter import QueryRewriteResult
from app.services.tools.run_policy import ToolRunBudget
from app.services.tools.schemas import tool_execution_snapshot
from app.services.tools.task_spec import build_task_spec


class Denied(Exception):
    pass


def intersect(parent, local, ids):
    scopes = [scope for scope in (parent, local) if scope]
    sets = [scope.ids.allow for scope in scopes if scope.ids.allow is not None]
    if ids:
        sets.append(frozenset(ids))
    allowed = frozenset.intersection(*sets) if sets else None
    ids_limit = ToolRestriction(allowed, frozenset().union(*(s.ids.deny for s in scopes)))
    # declared 会自动合入必读对象，须先剔除父任务或分工未授权的 ID。
    required = frozenset(key for key in local.required_ids if ids_limit.admits(key)) if local else frozenset()
    return FileScope(ids_limit, frozenset().union(*(s.denied_names for s in scopes)),
                     any(s.ambiguous for s in scopes), local.candidates if local else (), required)


def locators(sources, scope, *, candidate_limit=None):
    reads, matches, listed = [], {}, {}
    for source in sources:
        if source.provider != "workspace" or source.metadata.get("tool_key") not in FILE_LOOKUP_TOOLS:
            continue
        meta = source.metadata
        entries = meta.get("raw", {}).get("files", []) if source.source_type == "workspace_file_list" else [meta]
        for entry in entries:
            if not entry.get("file_id") or not scope.permits(entry):
                continue
            ref = {key: entry[key] for key in ("file_id", "revision_id", "line_start", "line_end", "start_char",
                                               "next_line", "next_char") if entry.get(key) is not None}
            ref["kind"] = source.source_type
            if source.source_type == "workspace_file_read":
                if ref not in reads:
                    reads.append(ref)
            elif source.source_type == "workspace_file_search":
                matches.setdefault(ref["file_id"], ref)
            elif source.source_type == "workspace_file_list":
                listed.setdefault(ref["file_id"], ref)
    # 单轮候选展示上限仅用于搜索和列表，跨轮实际读取的每个区间都须交给父任务复核。
    if reads:
        return reads
    candidates = [*matches.values(), *(ref for key, ref in listed.items() if key not in matches)]
    return candidates[:candidate_limit]


@dataclass
class Member:
    persistence: object
    task_id: str
    attempt: int
    guard: ToolActionGuard
    hints: dict
    deadline: float

    def _authorize(self, *, sources=(), disclosures=(), call=None, **charge):
        with self.persistence.sessions() as db:
            run = self.persistence._lock(db)
            board = json.loads(run.tool_progress_json)["team"]
            row = next(item for item in board["tasks"] if item["id"] == self.task_id)
            if row["attempt"] != self.attempt or row["status"] != "running":
                raise Denied()
            catalog = ToolCatalog(db=db, user_id=run.user_id, project_id=run.project_id)
            if call:
                definition = catalog.get_or_none(call.tool_key)
                if not definition or not self.guard.check(definition, call.arguments).allowed:
                    raise Denied()
                disclosures = [definition]
            keys = {d.tool_key for d in disclosures} | {s.metadata.get("tool_key") for s in sources}
            for key in keys:
                tool = catalog.get_or_none(key)
                if (key not in FILE_LOOKUP_TOOLS or not tool or not tool.read_only or tool.provider != "workspace"
                        or tool.adapter_type != "workspace_file" or tool.source_type != "local_workspace"
                        or not tool.enabled_by_default or not catalog.visible_for_planning(key)
                        or not self.guard.check(tool, {}).allowed):
                    raise Denied()
            for expected in disclosures:
                if tool_execution_snapshot(catalog.get(expected.tool_key)) != tool_execution_snapshot(expected):
                    raise Denied()
            from app.services.agent_team.access import verify_locators
            verify_locators(db, run, catalog, self.hints["locators"], self.guard.scope.file_scope)
            ToolInvocationRuntime.validate_sources(db, run, sources, check_revision=True)
            if time.perf_counter() >= self.deadline:
                raise TimeoutError()
            if charge:
                team_budget.charge_child(run, **charge)
                db.commit()

    async def authorize(self, **kwargs):
        async with self.persistence.write_lock:
            await asyncio.to_thread(self._authorize, **kwargs)


async def investigate(parent, state, row, task_id, previous):
    from app.services.agent_graph import agent_graph as graph, tool_rounds
    from app.services.chat_provider_service import bounded_requests

    bounded_requests.set(True)

    executor = parent.service.executor
    runtime = parent.planner_runtime or parent.service.planner_runtime
    policy = replace(parent.service.run_policy, max_parallel_calls=1)
    query = row["goal"]
    with parent.persistence.sessions() as db, tracing_context(enabled=False):
        service = ExternalContextService(db=db, user_id=executor.user_id, project_id=executor.project_id,
                                         conversation_id=executor.conversation_id,
                                         assistant_message_id=executor.assistant_message_id, run_policy=policy)
        service.planner.chat_provider = parent.service.planner.chat_provider
        service.planner.candidate_selector.semantic_retriever = None
        files = parent.file_scope
        if files:
            files = files.declared(state["agent_state"]["requirements"])
        local = resolve_file_scope(parse_file_intent(query), db=db, user_id=executor.user_id,
                                   project_id=executor.project_id, constrain_targets=True)
        scope = intersect(files, local, row["file_ids"])
        if scope.ambiguous or scope.ids.allow == frozenset():
            raise Denied()
        release_read_transaction(db)
        guard = ToolActionGuard(replace(executor.action_guard.scope, file_scope=scope, allow_external=False))
        service.executor.action_guard = guard
        hints = {"member": row["member"], "guidance": row["guidance"],
                 "locators": [ref for ref in previous if scope.permits(ref)]}
        deadline = state["budget"].deadline
        member = Member(parent.persistence, task_id, row["attempt"], guard, hints, deadline)
        context = graph.AgentGraphContext(service=service, query=query, max_chars=parent.max_chars,
            planner_runtime=replace(runtime, history_sequences=(), diagnostics={}, constraints=""),
            task_spec=build_task_spec(query=query, skill_context=None, auto=True),
            rewrite=QueryRewriteResult(query, query, False), workflow=service.workflow, file_scope=scope,
            team_member=member)
        initial = tool_rounds.initial_state(context, ToolRunBudget(policy))
        initial["agent_state"]["file_read_only"] = True
        async with asyncio.timeout(max(0, deadline - time.perf_counter())):
            result = await graph._ainvoke(graph.build_agent_graph(), initial, context,
                                           {"recursion_limit": graph._chat_recursion_limit(policy)})
            sources = tool_rounds._usable(result["sources"])
            await member.authorize(sources=sources)
        refs = locators(sources, scope, candidate_limit=policy.max_calls_per_plan)
        reason = result["terminal_reason"]
        if refs and reason == "completed":
            return dict(status="completed", locators=refs, reason="")
        missing = ("timeout" if reason == "tool_wall_clock_budget_exhausted" else
                   "planning_failed" if reason in {"agent_invalid_plan", "tool_planning_unavailable"} else
                   "partial" if refs else "no_evidence")
        return dict(status="failed", locators=refs, reason=missing)
