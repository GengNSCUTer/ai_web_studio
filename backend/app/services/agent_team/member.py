"""成员独立运行可恢复的只读 Auto 图。父运行持有租约、加密回执和共享账本。"""

import asyncio
from dataclasses import dataclass, field, replace
import json
import time

from langsmith import tracing_context

from app.services import agent_plugins, team_budget
from app.services.agent_team import exchange, resources, session, work
from app.services.agent_team.access import Denied, verify_locators
from app.services.agent_team.board import seal, unseal
from app.services.evidence_validation import workspace_page_range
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
    peers: dict | None = None
    step: int = 0
    rechecks: tuple = ()
    work_notified: bool = False
    reply: dict | None = None
    resources: dict = field(default_factory=dict)
    history: list = field(default_factory=list)
    excerpt_budget: int = 0

    def _authorize(self, *, sources=(), disclosures=(), call=None, planning_scope=None, decision=None,
                   settle=False, restore=False, checkpoint=None, reply=None, replay=None, valid_read=False, **charge):
        fresh = False
        work_result = None
        with self.persistence.sessions() as db:
            run = work.lock_run(db, self.persistence)
            progress = json.loads(run.tool_progress_json)
            board = progress["team"]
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
            verify_locators(db, run, catalog, self.hints["locators"], self.guard.scope.file_scope)
            for source in sources:
                meta = source.metadata
                entries = meta.get("raw", {}).get("files", ()) if source.source_type == "workspace_file_list" else [meta]
                if any(not self.guard.scope.file_scope.permits(item) for item in entries):
                    raise Denied()
            ToolInvocationRuntime.validate_sources(db, run, sources, check_revision=True)
            if self.peers:
                tasks = board["tasks"]
                own = self.peers[self.task_id]
                if progress["team_round"] != self.step or not exchange.active(own, tasks):
                    raise Denied()
                saved = unseal(run.id, progress["team_receipt"])
                if saved["round"] != self.step:
                    raise Denied()
                entry = saved.get("sessions", {}).get(self.task_id)
                if not entry or entry.get("attempt") != self.attempt:
                    raise Denied()
                if restore:
                    if not session.recover(saved, row):
                        raise Denied()
                    fresh = entry
                    self.history = entry.get("history", [])
                resources.refresh(self, db, run)
                if restore or call:
                    for key, snapshot in entry.get("tools", {}).items():
                        current = catalog.get_or_none(key)
                        if not current or not catalog.visible_for_planning(key) or tool_execution_snapshot(current) != snapshot:
                            raise Denied()
                session.dispatch(entry, catalog, charge, call, reply, replay)
                # 仅登记本次已预扣、通过核权与质量检查的新回执。接管重放不经过此分支。
                if reply and valid_read:
                    pages = [source for source in sources if workspace_page_range(source)]
                    for ref in locators(pages, own.scope):
                        saved.setdefault("worker_reads", []).append(dict(lease=run.lease_version,
                            reader=own.address, debit=progress["team_budget"]["used"]["tools"], page=ref))
                if checkpoint:
                    session.record(entry, self, checkpoint, catalog)
                messages = saved.setdefault("messages", [])
                pool = saved.setdefault("work", [])
                work.reconcile(pool, tasks)
                if planning_scope:
                    own.scope = planning_scope
                    work.prepare(self, pool, sources)
                    exchange.prepare(self, tasks, messages, sources)
                if planning_scope or charge.get("requests") or decision or call:
                    work.verify(self, pool, db, run, catalog)
                if planning_scope or charge.get("requests") or decision:
                    exchange.verify_inbox(self, tasks, messages, db, run, catalog, confirm=decision is not None)
                confirming = bool(decision and self.hints["inbox"])
                if settle or decision and decision.action == "finish":
                    fresh = work.prepare(self, pool, sources)
                    work.verify(self, pool, db, run, catalog)
                    exchange.prepare(self, tasks, messages, sources)
                    exchange.verify_inbox(self, tasks, messages, db, run, catalog, confirm=False)
                if decision and decision.action == "relay":
                    source = sources[decision.ref - 1:decision.ref]
                    refs = locators(source, own.scope) if source and workspace_page_range(source[0]) else []
                    exchange.admit(self, tasks, messages, decision, refs[0] if refs else None, db, run, catalog)
                    charge["tools"] = 1
                if decision and decision.action in exchange.WORK_ACTIONS:
                    work_result = work.apply(self, pool, decision, sources, db, run, catalog)
                    charge["tools"] = 1
                # 在本次模型调用之前保存前一轮实际读取，丢租约也不得丢掉父级复核义务。
                changed = bool(checkpoint or reply or charge or confirming)
                if planning_scope or decision or checkpoint:
                    reads = saved.setdefault("reads", {}).setdefault(self.task_id, [])
                    pages = [source for source in sources if workspace_page_range(source)]
                    for ref in locators(pages, own.scope):
                        if ref["kind"] == "workspace_file_read" and ref not in reads:
                            reads.append(ref)
                            changed = True
                    if changed:
                        saved.setdefault("readers", {})[self.task_id] = own.address
                if work_result:
                    board["version"] += 1
                if changed:
                    progress["team_receipt"] = seal(run.id, saved)
                    run.tool_progress_json = json.dumps(progress)
            if time.perf_counter() >= self.deadline:
                raise TimeoutError()
            if charge:
                team_budget.charge_child(run, **charge)
            if work_result:
                from app.services.agent_team.board import public_board
                from app.services.chat_run_service import ChatRunService
                ChatRunService(db)._event(run, {"type": "team_board", "team_board": public_board(run)})
            if charge or db.is_modified(run):
                db.commit()
            if decision:
                self.hints.pop("work_error", None)
            if work_result:
                self.hints["work_result"] = work_result
            return fresh

    def _finish(self, fresh, wait_until, *, settle=False):
        # 晚到任务与读完未提交共用一次提醒，仍由成员决定是否提交。
        expired = time.perf_counter() >= wait_until
        pending = self.hints.get("complete_option")
        if (fresh is True or pending) and not self.work_notified and not expired:
            self.work_notified = True
            if pending:
                self.hints["work_reminder"] = "你已读完认领的范围。请输出 complete_option 提交，若放弃则 finish。"
            return "receive"
        return exchange.finish(self, settle=settle or expired)

    async def authorize(self, *, round_cost_ms=0, **kwargs):
        decision = kwargs.get("decision")
        if self.resources and agent_plugins.visible_resources(self.resources).keys() != self.resources.keys():
            raise Denied()
        async with self.persistence.write_lock:
            fresh = await asyncio.to_thread(self._authorize, **kwargs)
            if not decision:
                return fresh if kwargs.get("restore") else None
            if decision.action == "relay":
                if waiting := self.peers[decision.to].waiting:
                    waiting.set()
            if decision.action != "finish":
                return None
            # 留足本成员一轮预计处理时间。收件可以继续，普通规划决策无需唤醒等待者。
            wait_until = self.deadline - round_cost_ms / 1000
            result = self._finish(fresh, wait_until)
            if not isinstance(result, set):
                return result
        # 只等事件，受外层成员原始 deadline 约束。重新入锁后复核租约、取消和授权，不确认晚到的消息。
        await exchange.wait_for_change(result, timeout=max(0, wait_until - time.perf_counter()))
        async with self.persistence.write_lock:
            fresh = await asyncio.to_thread(self._authorize, sources=kwargs["sources"], settle=True)
            return self._finish(fresh, wait_until, settle=True)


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
        scope = files
        for goal in [*row.get("scope_goals", []), row["guidance"], query]:
            if not goal:
                continue
            local = resolve_file_scope(parse_file_intent(goal), db=db, user_id=executor.user_id,
                                       project_id=executor.project_id, constrain_targets=True)
            scope = intersect(scope, local, row["file_ids"])
        available = resources.readers(parent)
        assigned = {key: available[key].local for key in row.get("resources", ()) if key in available}
        if len(assigned) != len(row.get("resources", ())):
            raise Denied()
        if scope.ambiguous or scope.ids.allow == frozenset() and not assigned:
            raise Denied()
        release_read_transaction(db)
        guard = ToolActionGuard(replace(executor.action_guard.scope, file_scope=scope, allow_external=False))
        service.executor.action_guard = guard
        hints = {"member": row["member"], "guidance": row["guidance"],
                 "locators": [ref for ref in previous if not ref.get("resource") and scope.permits(ref)]}
        if assigned:
            hints["resources"] = list(assigned)
        deadline = state["budget"].deadline
        member = Member(parent.persistence, task_id, row["attempt"], guard, hints, deadline,
                        state["team_peers"], state["round_index"],
                        tuple(row.get("pending_verifications", ())), resources=assigned,
                        excerpt_budget=min(parent.max_chars, policy.max_evidence_chars))
        context = graph.AgentGraphContext(service=service, query=query, max_chars=parent.max_chars,
            planner_runtime=replace(runtime, history_sequences=(), diagnostics={}, constraints=""),
            task_spec=build_task_spec(query=query, skill_context=None, auto=True),
            rewrite=QueryRewriteResult(query, query, False), workflow=service.workflow, file_scope=scope,
            team_member=member)
        initial = tool_rounds.initial_state(context, ToolRunBudget(policy))
        initial["agent_state"]["file_read_only"] = True
        async with asyncio.timeout(max(0, deadline - time.perf_counter())):
            result = await session.run(context, initial, graph)
            sources = tool_rounds._usable(result["sources"])
            await member.authorize(sources=sources)
        refs = locators(sources, scope, candidate_limit=policy.max_calls_per_plan)
        refs.extend(ref for item in member.history for ref in item["refs"])
        reason = result["terminal_reason"]
        if refs and reason == "completed":
            return dict(status="completed", locators=refs, reason="")
        missing = ("timeout" if reason == "tool_wall_clock_budget_exhausted" else
                   "planning_failed" if reason in {"agent_invalid_plan", "tool_planning_unavailable"} else
                   "partial" if refs else "no_evidence")
        return dict(status="failed", locators=refs, reason=missing)
