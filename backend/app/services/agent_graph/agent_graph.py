"""统一 Agent 图负责交互式工具循环、依赖波次和固定后台调用。"""

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import lru_cache, partial
import sys
import time
from weakref import WeakKeyDictionary

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import NodeCancelledError
from langgraph.func import task
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime, get_runtime
from langgraph.types import Command, interrupt
from langsmith import tracing_context

from app.services import agent_plugins
from app.services.agent_graph import checkpoint_layout, tool_rounds
from app.services.agent_graph.tool_progress import begin_turn
from app.services import goal_control
from app.services.chat_agent_wait import ChatAgentWait
from app.services.chat_tool_state import AgentGraphState, chat_state_serializer
from app.services.tools import runtime_codec as codec
from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.db_boundary import release_read_transaction
from app.services.tools.quality import is_usable_tool_result
from app.services.tools.query_rewriter import QueryRewriteResult
from app.services.tools.schemas import (PlannedToolCall, ToolTraceEvent,
    tool_execution_snapshot)
from app.services.tools.task_spec import build_task_spec
from app.services.tools.agent_goals import FILE_LOOKUP_TOOLS
from app.services.tools.file_intent import parse_file_intent
from app.services.tools.file_scope import FileScope, resolve_file_scope
from app.services.tools.file_edit_intent import edit_requested
from app.services.tool_invocation_runtime import InvocationReceipt, ToolInvocationRuntime, dependency_readiness
from app.services.tools.workflow import ToolCallDeadlineExceeded, ToolExecutionFailed, ToolRunCallLedger, ToolWorkflowService


@dataclass
class AgentGraphContext:
    service: object = None
    query: str = ""
    enabled: bool = True
    max_chars: int = 0
    recent_messages: list = field(default_factory=list)
    planner_runtime: object = None
    skill_context: object = None
    task_spec: object = None
    file_scope: FileScope | None = None
    rewrite: object = None
    persistence: object = None
    wait_resolution: tuple | None = None
    goal_pause_seconds: float | None = None
    accounted_planning_tokens: int = 0
    restored_context_counts: list[int] = field(default_factory=list)
    restored_attempts: int = 0
    deadline_evidence: list = field(default_factory=list)
    workflow: ToolWorkflowService | None = None
    background: object = None
    deadline: float | None = None
    team_board: dict | None = None
    team_member: object = None
    # 仅本次图调用内标记已进入的 Task，原生缓存命中时不会进入 Task 函数。
    entered_tasks: set = field(default_factory=set)
    # 只在当前图内关联补参后的读取，不进入检查点或事件。
    reply_file_id: str | None = field(default=None, repr=False)

    @property
    def adaptive(self):
        return self.service.run_policy.mode == "auto"


async def _read_state(state, context, *, sources=False, events=False, arguments=False, wave_evidence=False, allow_stale=False):
    # 节点只修改自身输出，避免原地污染上一版 State 或中断位置。
    values = deepcopy(state)
    persistence = context.persistence
    if persistence is None:
        return values
    values["agent_state"]["planning_tokens"] = max(values["agent_state"]["planning_tokens"],
        context.accounted_planning_tokens)
    if context.restored_context_counts:
        values["budget"].tool_calls_used = max(values["budget"].tool_calls_used, context.restored_attempts)
        for item, count in zip(values["agent_state"]["context_reads"], context.restored_context_counts):
            item["added"] = count
    executor = context.workflow.executor
    if events:
        values["events"] = await asyncio.to_thread(persistence.hydrate_events, values["events"], executor,
            allow_stale=allow_stale)
    plan = values.get("plan")
    if arguments and plan and any(call._argument_ref is not None for call in plan.calls):
        await asyncio.to_thread(persistence.restore_plan_arguments, plan, values["round_index"])
    wave = values.get("wave") if wave_evidence else None
    if wave:
        for call in plan.calls:
            if call._argument_ref is not None and call.call_id in wave["pending"]:
                wave["pending"][call.call_id].arguments = call.arguments
    if sources:
        values["sources"], recovered = await asyncio.to_thread(persistence.hydrate_evidence,
            [values["sources"], context.deadline_evidence], executor, allow_stale=allow_stale)
        context.service._merge_sources(values["sources"], [source for source in recovered
            if not source.metadata.get("agent_evidence_stale")])
        if any(source.metadata.get("agent_evidence_stale") for source in values["sources"]):
            rounds = {(item.get("metadata", {}).get("call_id"), item.get("metadata", {}).get("tool_key")): item["round"]
                for item in values["observations"] if item.get("observation_kind") == "tool_evidence_projection"}
            sources_by_round = {}
            for source in values["sources"]:
                key = (source.metadata.get("call_id"), source.metadata.get("tool_key"))
                if key in rounds and not source.metadata.get("agent_evidence_stale"):
                    sources_by_round.setdefault(rounds[key], []).append(source)
            # 同一调用可能有多条来源，不能按 call_id 保留整组旧投影。
            values["observations"] = [item for item in values["observations"]
                if item.get("observation_kind") != "tool_evidence_projection"
                and item.get("source_type") != "tool_error_feedback"]
            for round_index, evidence in sources_by_round.items():
                values["observations"].extend(context.service._build_observations(round_index=round_index,
                    sources=evidence, registry=context.service.registry))
        # 过期正文只可用于阻止外传。只有当前验证通过的证据才可授权文件修订。
        executor.action_guard.read_revisions.clear()
        executor.action_guard.remember_sources(values["sources"])
    if wave:
        groups = wave["sources_by_call_id"]
        *verified, wave["result"].sources = await asyncio.to_thread(persistence.hydrate_evidence,
            [*groups.values(), wave["result"].sources], executor)
        for call_id, evidence in zip(groups, verified):
            groups[call_id] = evidence
            executor.action_guard.remember_sources(evidence)
    return values


def _changes(previous, values, context):
    if context.persistence is not None:
        values["sources"] = context.persistence.encode_evidence(values["sources"])
        values["events"] = context.persistence.encode_events(values["events"])
        wave = values.get("wave")
        if wave:
            wave["result"].sources = context.persistence.encode_evidence(wave["result"].sources)
            wave["result"].events = context.persistence.encode_events(wave["result"].events)
            wave["sources_by_call_id"] = {key: context.persistence.encode_evidence(sources)
                for key, sources in wave["sources_by_call_id"].items()}
    changes = {key: value for key, value in values.items() if key not in previous or previous[key] != value}
    if context.persistence is None:
        return changes
    # 调用 ID 是结构索引，脱敏内容时保留用户不可见的索引键。
    if wave := changes.get("wave"):
        by_call_id = {key: wave.pop(key) for key in ("pending", "terminal_by_call_id", "sources_by_call_id", "emitted_states")}
        safe = codec.sanitize(changes)
        safe["wave"].update({key: {call_id: codec.sanitize(value) for call_id, value in entries.items()}
            for key, entries in by_call_id.items()})
        return safe
    return codec.sanitize(changes)


def _record(state, node):
    state["events"].append(ToolTraceEvent("tool_graph_node", {
        "graph": "agent_graph", "node": node, "round": state["round_index"],
        "tool_calls_used": state["budget"].tool_calls_used}))


async def _reserve(state, runtime: Runtime[AgentGraphContext]):
    context = runtime.context
    values = await _read_state(state, context)
    agent = values["agent_state"]
    if getattr(context.persistence, "goal_enabled", False):
        # 先暂停再扣轮次，恢复时从同一检查点重放，补回已释放租约的时长。
        control = await asyncio.to_thread(goal_control.boundary, context.persistence)
        if context.goal_pause_seconds is not None:
            interrupt({"kind": "goal"})
            values["budget"].extend(context.goal_pause_seconds)
            context.goal_pause_seconds = None
            if control["phase"] == "pausing":
                # 恢复后立即再次暂停时，先持久化上次停放补时，再建立新的中断。
                return Command(goto="reserve", update=_changes(state, values, context))
        if control["phase"] == "pausing":
            interrupt({"kind": "goal", "pause_revision": control["pause_revision"]})
        agent.pop("guidance_revision", None)
        if control.get("pending"):
            agent["guidance_revision"] = control["instruction_revision"]
            agent["guided"] = True
    if context.adaptive:
        step = values["budget"].planning_rounds_used + 1
        agent_plugins.emit("pre_step", count=step)
        if not agent_plugins.restrict("pre_step", True, count=step):
            raise agent_plugins.AgentPolicyError("生命周期策略拒绝进入下一步")
        begin_turn(agent, values["round_index"])
    values["round_index"] = values["budget"].planning_rounds_used + 1
    try:
        values["budget"].begin_round()
    except ValueError as exc:
        # 持久化来源可能只有引用。正常路径由 plan 加载，只有提前收口才在此核验证据。
        if context.persistence is not None and (values["sources"] or context.deadline_evidence):
            values = await _read_state(values, context, sources=True)
        tool_rounds.record_reserve_failure(values, context, str(exc))
        target = "finalize"
    else:
        target = "plan"
    return Command(goto=target, update=_changes(state, values, context))


@task
async def _request_tool_plan(state):
    context = get_runtime(AgentGraphContext).context
    values = {key: state[key] for key in ("routed_query", "observations", "sources", "budget", "call_ledger",
                                               "round_index", "planning_elapsed_ms")}
    values["agent_state"] = deepcopy(state["agent_state"])
    agent = values["agent_state"]
    if revision := agent.get("guidance_revision"):
        # 原文仅用于本次规划，回执和图中只保留操作版本。
        control = await asyncio.to_thread(goal_control.boundary, context.persistence)
        if control.get("pending") and revision == control.get("instruction_revision"):
            agent["user_guidance"] = control["instruction"]
            context.workflow.executor.action_guard.protect_guidance([control["instruction"]])
    from app.services.tools.selector import ToolCandidateSelector
    if (context.adaptive and getattr(context.persistence, "team_mode", False)
            and not ToolCandidateSelector._knowledge_only(context.query)
            and not context.skill_context and context.service.executor.project_id):
        from app.services.agent_team.board import unseal
        context.team_board = None
        if agent_plugins.restrict("team", True, status="plan"):
            context.team_board = (unseal(context.persistence.claim.run_id, agent["team_state"])
                                  if "team_state" in agent else {"version": 0, "tasks": [], "members": []})
    with agent_plugins.lifecycle("plan", "plan_finish", count=values["round_index"]) as outcome:
        reply = await tool_rounds.request_plan(values, context)
        if not reply.get("plan"):
            outcome.status = "failed"
    agent.pop("user_guidance", None)
    if plan := reply.get("plan"):
        reply["plan"] = plan = context.service._scope_plan_call_ids(plan, values["round_index"],
            set(state["used_call_ids"]))
    if context.persistence is not None and plan:
        reply["tool_snapshots"] = {call.tool_key: tool_execution_snapshot(definition) for call in plan.calls
            if (definition := context.service.registry.get_or_none(call.tool_key)) is not None}
        await asyncio.to_thread(context.persistence.protect_plan_arguments, plan, values["round_index"])
    result = {**reply, "agent_state": values["agent_state"], "elapsed_ms": values["planning_elapsed_ms"]}
    return codec.sanitize(result) if context.persistence is not None else result


async def _plan(state, runtime: Runtime[AgentGraphContext]):
    context = runtime.context
    values = await _read_state(state, context, sources=True)
    # PostgreSQL 可能仍在保存原生 Task 回执。应用决定时只改副本，接管才能重放原决定。
    planned = deepcopy(await _request_tool_plan(values))
    values["agent_state"] = planned["agent_state"]
    values["planning_elapsed_ms"] = planned["elapsed_ms"]
    ready = tool_rounds.apply_plan(values, context, planned)
    if "pending_context_read" in values:
        from app.services.agent_graph.context_reads import apply_read
        with agent_plugins.lifecycle("context_read", "context_read_finish") as outcome:
            if context.team_member:
                from app.services.agent_team.resources import apply_read as apply_member_read
                added = await apply_member_read(context, values)
            else:
                added = await apply_read(context, values)
            outcome.status = "added" if added else "empty"
        tool_rounds._agent_continue(values, context, "context", added)
    _record(values, "plan")
    plan = values["plan"]
    if context.persistence is not None and planned.get("plan") is not None:
        values["tool_snapshots"] = planned.get("tool_snapshots", {})
        if ready:
            await asyncio.to_thread(context.persistence.verify_plan, context.workflow.executor,
                                    plan, values["tool_snapshots"])
        if context.adaptive:
            await asyncio.to_thread(context.persistence.record_agent_progress, values, "decided")
    if values["next_action"] == "team":
        return Command(goto="team", update=_changes(state, values, context))
    route = "execute" if ready else "reserve" if context.adaptive and values["next_action"] == "replan" else "finalize"
    return Command(goto=route, update=_changes(state, values, context))


async def _team(state, runtime: Runtime[AgentGraphContext]):
    from app.services.agent_team.runner import run_batch

    context = runtime.context
    values = await _read_state(state, context, sources=True)
    with agent_plugins.lifecycle("team_start", "team_finish", count=values["round_index"]):
        signal = await run_batch(values, context)
    again = tool_rounds._agent_continue(values, context, "team", signal=signal)
    _record(values, "team")
    await asyncio.to_thread(context.persistence.record_agent_progress, values, "observed")
    return Command(goto="reserve" if again else "finalize", update=_changes(state, values, context))


@task
async def _execute_tool_call(call: PlannedToolCall | None, key: list[int | str], deadline=None, prior_sources=(), background=None):
    """每次主调用和备用调用各有自己的原生 Task 返回值。"""
    context = get_runtime(AgentGraphContext).context
    context.entered_tasks.add(tuple(key))
    if context.background is not None:
        return {"key": key, **await context.background.checkpoint_reply(*background)}
    executor = context.workflow.executor
    call = deepcopy(call)
    remaining = None if deadline is None else deadline - time.perf_counter()
    if remaining is not None and remaining <= 0:
        return {"key": key, "timed_out": True}
    budget = asyncio.timeout(remaining)
    try:
        async with budget:
            if context.persistence is not None:
                checkpoint = partial(context.persistence.checkpoint_reply, expected=executor, round_index=key[0],
                    prior_sources=prior_sources)
                reply = await ToolInvocationRuntime.execute_scoped(call, executor=executor,
                    sessions=context.persistence.sessions, checkpoint=checkpoint)
            elif context.team_member:
                from app.services.agent_team import session
                replay = bool(context.team_member.reply)
                response, events = await session.execute(context.team_member, call, key, executor)
                reply = dict(response=response, events=events, reused=replay)
            else:
                response, events = await agent_plugins.execute_tool(
                    lambda: ToolInvocationRuntime.execute_scoped(call, executor=executor), key[0])
                reply = InvocationReceipt(response=response, events=events)
        return {"key": key, **({"timed_out": True} if budget.expired() else reply)}
    except TimeoutError:
        if budget.expired():
            return {"key": key, "timed_out": True}
        raise
    except ToolExecutionFailed:
        return {"key": key, "executor_failed": True}


def _dispatch_tool(context, round_index, deadline, sources, call):
    # Workflow 已校验并解析绑定。此时拒绝越界参数，不能将其当作旧回执授权失效。
    if context.file_scope:
        guard = context.workflow.executor.action_guard
        definition = context.service.registry.get_or_none(call.tool_key)
        if definition and guard.outside_files(definition, call.arguments):
            async def denied():
                from app.services.tools.executor import ToolExecutor
                result, events = ToolExecutor._skipped(call, "文件超出原任务允许的范围。")
                return result, [ToolTraceEvent("tool_action_intent_check", {
                    "call_id": call.call_id, "tool_key": call.tool_key, "status": "denied",
                    "reason": "outside_original_files", "field_paths": []}), *events]
            return denied
    key = [round_index, call.call_id, ToolWorkflowService.call_fingerprint_for(call)]
    prior = tuple(source for source in sources if source._checkpoint_access and
        source._checkpoint_access["fingerprint"] == key[2]) if call.tool_key == "workspace.files.read" else ()
    # 在原生 Task 之外检查，缓存命中时同样受本次策略约束。
    agent_plugins.require_tool(call.tool_key)
    task_result = _execute_tool_call(call, key, deadline, prior)
    return partial(_resolve_tool, context, call, key, task_result)


async def _resolve_tool(context, call, key, task_result):
    reply = await task_result
    if reply.get("key") != key:
        from app.services.chat_tool_runtime import ChatToolStateUnavailable

        raise ChatToolStateUnavailable("工具检查点与本轮调用不匹配")
    if reply.get("timed_out"):
        raise ToolCallDeadlineExceeded()
    if reply.get("executor_failed"):
        raise ToolExecutionFailed()
    executor = context.workflow.executor
    if context.persistence is None:
        result, events = reply["response"], reply["events"]
    else:
        result, events = await asyncio.to_thread(context.persistence.read_checkpoint_reply, executor, call, reply, key[0])
    if result.status == "success" and (tuple(key) not in context.entered_tasks or reply.get("reused")
            or any(event.type == "tool_result_reused" for event in events)):
        agent_plugins.emit("tool_reused", count=key[0])
    if hasattr(executor, "action_guard"):
        executor.action_guard.remember_sources(result.sources)
    return result, events


async def _execute(state, runtime: Runtime[AgentGraphContext]):
    context = runtime.context
    values = await _read_state(state, context, sources=True, arguments=True)
    policy = context.service.run_policy
    budget = values["budget"]
    if context.persistence is not None:
        # 只截断新波次。接管已派发的 wave 时仍逐项对账，已保存结果可在零余额时复用。
        budget.tool_calls_used = max(budget.tool_calls_used, await asyncio.to_thread(context.persistence.attempts_used))
    limit = budget.batch_limit
    if getattr(context.persistence, "shared_budget", False):
        remaining = await asyncio.to_thread(context.persistence.shared_remaining)
        if remaining["tools"] is not None:
            limit = min(limit, remaining["tools"])
    values["wave"] = context.workflow.start_round(plan=values["plan"], query=values["routed_query"],
        call_ledger=values["call_ledger"], max_tool_calls=limit,
        max_parallel_calls=agent_plugins.restrict("parallel", policy.max_parallel_calls))
    return Command(goto="wave", update=_changes(state, values, context))


async def _wave(state, runtime: Runtime[AgentGraphContext]):
    context = runtime.context
    values = await _read_state(state, context, sources=True, arguments=True, wave_evidence=True)
    plan_only = values.get("plan_only", False)
    deadline = context.deadline if plan_only else values["budget"].deadline
    wave = values["wave"]
    if wave["pending"]:
        dispatch = partial(_dispatch_tool, context, values["round_index"], deadline, values.get("sources", ()))
        files = context.file_scope
        guard = None
        if (not plan_only and context.adaptive and files and files.candidates and not edit_requested(context.query)
                and any(call.tool_key in FILE_LOOKUP_TOOLS for call in values["plan"].calls)):
            # 每波从原文和累计声明重算执行范围，不能污染下一轮可见的工具目录。
            guard = context.workflow.executor.action_guard
            original = guard.scope
            guard.scope = replace(original, file_scope=files.declared(values["agent_state"]["requirements"]))
        try:
            await context.workflow.run_wave(wave, plan=values["plan"], query=values["routed_query"],
                call_ledger=values["call_ledger"], deadline=deadline, dispatch=dispatch)
        finally:
            if guard:
                guard.scope = original
    if wave["pending"]:
        return Command(goto="wave", update=_changes(state, values, context))
    result = context.workflow.finish_round(wave, values["plan"])
    if plan_only:
        return Command(goto=END, update=_changes(state, values, context))
    if context.persistence is not None:
        result.events = await asyncio.to_thread(context.persistence.hydrate_events, result.events,
            context.workflow.executor, allow_stale=context.adaptive)
    values["wave"] = None
    return await _observe(state, values, context, result)


async def _observe(state, values, context, result):
    values["execution_elapsed_ms"] += max(0, result.elapsed_ms)
    _record(values, "execute")
    if context.persistence is not None:
        values["budget"].tool_calls_used = await asyncio.to_thread(context.persistence.attempts_used)
    again = tool_rounds.observe_round(values, context, result)
    agent_plugins.emit("observe", "continue" if again else "stop", len(values["sources"]))
    _record(values, "observe")
    if context.persistence is not None and context.adaptive:
        await asyncio.to_thread(context.persistence.record_agent_progress, values, "observed")
    target = "wait" if values["next_action"] == "wait" else "reserve" if again else "finalize"
    return Command(goto=target, update=_changes(state, values, context))


async def _wait(state, runtime: Runtime[AgentGraphContext]):
    # Worker只在真实审批或沙箱状态就绪后提交 Command(resume=...)。
    values = await _read_state(state, runtime.context, sources=True, events=True, allow_stale=True)
    interrupt({"round": values["round_index"], "refs": values["wait_refs"]})
    context = runtime.context
    if context.wait_resolution is None:
        raise _waiting(values)
    again = tool_rounds.accept_tool_resolution(values, context, context.wait_resolution)
    agent_plugins.emit("resolution", "continue" if again else "stop", len(values["sources"]))
    _record(values, "wait")
    if context.persistence is not None and context.adaptive:
        await asyncio.to_thread(context.persistence.record_agent_progress, values, "resolved")
    return Command(goto="reserve" if again else "finalize", update=_changes(state, values, context))


async def _finalize(state, runtime: Runtime[AgentGraphContext]):
    context = runtime.context
    values = await _read_state(state, context)
    if context.persistence is not None:
        await asyncio.to_thread(context.persistence.finish)
    _record(values, "finalize")
    values["completed"] = True
    return _changes(state, values, context)


def _waiting(state):
    return ChatAgentWait(state["round_index"], state["wait_refs"], tool_rounds.wait_events(state))


async def _background_wave(state, runtime: Runtime[AgentGraphContext]):
    from app.services.durable_tool_runtime import BACKGROUND_PARALLELISM, TERMINAL_STEPS

    context = runtime.context
    steps = dict(state["background_steps"])
    pending = {key: step for key, step in steps.items() if step["status"] not in TERMINAL_STEPS}
    if not pending:
        return Command(goto=END, update={"completed": True})
    now = time.time()
    ready, blocked, future = [], [], []
    outcomes = {key: (step["status"] == "succeeded" if step["status"] in TERMINAL_STEPS else None)
                for key, step in steps.items()}
    for key, step in pending.items():
        waiting, failed = dependency_readiness(step["depends_on"], outcomes, missing_is_failed=True)
        if failed:
            blocked.append(key)
        elif not waiting:
            if step["available_at"] <= now:
                ready.append(key)
            else:
                future.append(step["available_at"])
    if blocked or (not ready and not future):
        for key in blocked or pending:
            steps[key] = context.background._outcome(steps[key], "skipped",
                "dependency_failed" if blocked else "invalid_dependency_graph")
        return Command(goto="background_wave", update={"background_steps": steps})
    if not ready:
        return Command(goto="background_wait", update={"background_wake_at": min(future)})
    limit = agent_plugins.restrict("parallel", BACKGROUND_PARALLELISM)
    return Command(goto="background_execute", update={"background_batch": ready[:limit]})


async def _background_execute(state, runtime: Runtime[AgentGraphContext]):
    # 固定成员后并行调用，同一原生 Task 协议返回业务回执。
    context = runtime.context
    steps = dict(state["background_steps"])
    agent_plugins.emit("pre_step", count=len(state["background_batch"]))
    if not agent_plugins.restrict("pre_step", True, count=len(state["background_batch"])):
        raise agent_plugins.AgentPolicyError("生命周期策略拒绝后台步骤")
    batch = [(key, _execute_tool_call(None, [steps[key]["id"], steps[key]["attempt"]], context.deadline,
                background=(steps[key], steps))) for key in state["background_batch"]]
    replies = [(key, await task_result) for key, task_result in batch]
    for key, reply in replies:
        if reply.get("key") != [steps[key]["id"], steps[key]["attempt"]]:
            raise RuntimeError("后台工具调用回执与步骤不匹配")
        replay = tuple(reply["key"]) not in context.entered_tasks
        if replay:
            agent_plugins.require_tool(steps[key]["tool_key"])
        outcome = {field: value for field, value in reply.items() if field != "key"}
        steps[key] = await asyncio.to_thread(context.background.read_checkpoint_reply, steps[key], outcome, steps)
        if replay and steps[key]["status"] == "succeeded":
            agent_plugins.emit("tool_reused", count=steps[key]["attempt"])
    return Command(goto="background_wave", update={"background_steps": steps, "background_batch": []})


def _background_wait(state):
    interrupt({"wake_at": state["background_wake_at"]})
    return Command(goto="background_wave")


def _build_agent_graph(checkpointer=None):
    graph = StateGraph(AgentGraphState, context_schema=AgentGraphContext)
    graph.add_conditional_edges(START, lambda state: "background_wave" if "background_steps" in state else
        "wave" if state.get("plan_only") else "reserve", ["background_wave", "wave", "reserve"])
    graph.add_node("background_wave", _background_wave,
        destinations=("background_wave", "background_wait", "background_execute", END))
    graph.add_node("background_execute", _background_execute, destinations=("background_wave",))
    graph.add_node("background_wait", _background_wait, destinations=("background_wave",))
    for name, node, targets in (
        ("reserve", _reserve, ("reserve", "plan", "finalize")),
        ("plan", _plan, ("execute", "reserve", "finalize", "team")),
        ("team", _team, ("reserve", "finalize")),
        ("execute", _execute, ("wave",)),
        ("wave", _wave, ("wave", "wait", "reserve", "finalize", END)),
        ("wait", _wait, ("reserve", "finalize")),
    ):
        graph.add_node(name, node, destinations=targets)
    graph.add_node("finalize", _finalize)
    graph.add_edge("finalize", END)
    return graph.compile(checkpointer=checkpointer, name="aiws_agent")


@lru_cache(maxsize=1)
def build_agent_graph():
    return _build_agent_graph()


async def run_tool_plan(workflow, *, plan, query, max_tool_calls=None, max_parallel_calls=None,
                        call_ledger=None, deadline=None):
    ledger = call_ledger if call_ledger is not None else ToolRunCallLedger()
    wave = workflow.start_round(plan=plan, query=query, call_ledger=ledger,
        max_tool_calls=max_tool_calls, max_parallel_calls=max_parallel_calls)
    context = AgentGraphContext(workflow=workflow, deadline=deadline)
    with tracing_context(enabled=False):
        state = await build_agent_graph().ainvoke({"plan_only": True, "wave": wave, "round_index": 0,
            "call_ledger": ledger, "routed_query": query, "plan": plan}, context=context,
            config={"recursion_limit": max(20, len(plan.calls) + 5)})
    ledger.sync_from(state["call_ledger"])
    return state["wave"]["result"]


# SQLite 只用于单进程验证，生产使用租约保护的 PostgreSQL Saver。
_test_savers = WeakKeyDictionary()


def delete_test_checkpoint(db, thread_id):
    saver = _test_savers.get(db.get_bind())
    if saver is not None:
        saver.delete_thread(thread_id)


def checkpoint_snapshot(db, thread_id):
    """按调用方已经验证的 Run 身份读取原生状态。"""
    bind = db.get_bind()
    if bind.dialect.name == "postgresql":
        from langgraph.checkpoint.postgres import PostgresSaver

        connection = db.connection()
        connection.exec_driver_sql("SET LOCAL search_path TO aiws_graph, public")
        saver = PostgresSaver(connection.connection.driver_connection, serde=chat_state_serializer())
    else:
        saver = _test_savers.get(bind)
    if saver is None:
        return None
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    return saver.get_tuple(config)


def checkpoint_values(db, thread_id):
    checkpoint = checkpoint_snapshot(db, thread_id)
    return checkpoint_layout.channels(checkpoint) if checkpoint else None


async def run_background_graph(bind, identity, invocation, steps, deadline):
    from app.services.chat_tool_checkpoint import background_checkpointer

    context = AgentGraphContext(background=invocation, deadline=deadline)
    # 每次实际尝试最多经过选批、执行和停等三个节点，另计依赖失败与终态收口。
    recursion = 3 * sum(step["max_attempts"] for step in steps.values()) + len(steps) + 5
    config = {**identity.config, "recursion_limit": recursion}

    async def invoke(saver):
        graph = _build_agent_graph(saver)
        previous = await graph.aget_state(config)
        if previous.values.get("completed"):
            return None, previous.values["background_steps"]
        graph_input = None if "background_steps" in previous.values else {"background_steps": steps}
        if previous.interrupts:
            wake_at = previous.interrupts[0].value["wake_at"]
            if wake_at > time.time():
                return wake_at, previous.values["background_steps"]
            graph_input = Command(resume={item.id: True for item in previous.interrupts})
        result = await _ainvoke(graph, graph_input, context, config, durability="sync")
        if result.get("__interrupt__"):
            return result["__interrupt__"][0].value["wake_at"], result["background_steps"]
        if not result.get("completed"):
            raise RuntimeError("后台 Agent 图尚未结束")
        return None, result["background_steps"]

    with tracing_context(enabled=False):
        if bind.dialect.name == "postgresql":
            async with background_checkpointer(bind.url, identity) as saver:
                return await invoke(saver)
        saver = _test_savers.setdefault(bind, InMemorySaver(serde=chat_state_serializer()))
        return await invoke(saver)


async def _ainvoke(graph, initial, context, config, *, durability=None):
    try:
        return await graph.ainvoke(initial, context=context, config=config, durability=durability)
    except NodeCancelledError as exc:
        if isinstance(exc.__cause__, asyncio.CancelledError):
            raise exc.__cause__ from None
        raise


async def _invoke_chat(graph, config, context, initial):
    from app.services.chat_tool_runtime import ChatToolStateUnavailable

    persistence = context.persistence
    previous = await graph.aget_state(config)
    values = previous.values
    try:
        if not values:
            # 输入已落盘但 START 尚未展开时，公开通道仍为空。沿用原始预算和截止时间。
            if previous.next == (START,):
                checkpoint = await graph.checkpointer.aget_tuple(previous.config)
                values = checkpoint_layout.initial_input(checkpoint)
            elif previous.metadata is None and not previous.next:
                values = None
            else:
                raise ChatToolStateUnavailable("工具检查点缺少状态")
        node = previous.next[0] if previous.next else "done" if values else "reserve"
        if values and values["agent_state"].get("agent_plugins", []) != agent_plugins.versions():
            raise ChatToolStateUnavailable("生命周期插件或版本已变化")
        pending_sources, pending_artifacts = [], []
        if values and node == "wave" and time.perf_counter() >= values["budget"].deadline:
            checkpoint = await graph.checkpointer.aget_tuple(config)
            for reply in checkpoint_layout.task_returns(checkpoint, round_index=values["round_index"]):
                response = reply.get("response")
                if response is not None and is_usable_tool_result(response):
                    pending_sources.extend(response.sources)
                elif reply.get("large_read"):
                    pending_artifacts.append(reply["artifact_id"])
        context.accounted_planning_tokens, context.deadline_evidence = await asyncio.to_thread(
            persistence.validate_state, values, context, next_node=node, pending_sources=pending_sources,
            pending_artifacts=pending_artifacts)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ChatToolStateUnavailable(str(exc)) from exc
    # 过期波次直接取已提交的正文，不经过 dispatch，也须服从当前工具策略。
    for key in dict.fromkeys(source.metadata["tool_key"] for source in context.deadline_evidence):
        agent_plugins.require_tool(key)
    if values and values.get("agent_state", {}).get("context_reads"):
        from app.services.agent_graph.context_reads import restore
        await restore(context, values)
    if values and (team := values.get("agent_state", {}).get("team_state")):
        from app.services.agent_team.board import unseal
        from app.services.agent_team.resources import review
        await review(context, unseal(persistence.claim.run_id, team), restoring=True)
    graph_input = None
    if values is None:
        graph_input = _changes({}, initial, context)
    elif values.get("completed"):
        return values
    elif previous.interrupts and node == "reserve" and previous.interrupts[0].value.get("kind") == "goal":
        if not getattr(persistence, "goal_enabled", False):
            raise ChatToolStateUnavailable("目标暂停状态与当前任务不匹配")
        context.goal_pause_seconds = await asyncio.to_thread(
            goal_control.resume_seconds, persistence, previous.interrupts[0].value["pause_revision"])
        if context.goal_pause_seconds is None:
            raise ChatAgentWait(values["round_index"], [{"kind": "goal", "id": persistence.claim.run_id}], [])
        graph_input = Command(resume={item.id: "goal_resumed" for item in previous.interrupts})
    elif previous.interrupts:
        context.wait_resolution = await asyncio.to_thread(persistence.wait_result, values["round_index"], values["wait_refs"])
        if context.wait_resolution is None:
            raise _waiting(await _read_state(values, context, events=True))
        graph_input = Command(resume={item.id: "business_result_ready" for item in previous.interrupts})
    config = {**config, "recursion_limit": _chat_recursion_limit(context)}
    result = await _ainvoke(graph, graph_input, context, config, durability="sync")
    if result.get("__interrupt__"):
        if result["__interrupt__"][0].value.get("kind") == "goal":
            raise ChatAgentWait(result["round_index"], [{"kind": "goal", "id": persistence.claim.run_id}], [])
        raise _waiting(await _read_state(result, context, events=True))
    if not result.get("completed"):
        raise ChatToolStateUnavailable("原生工具图未到达结束节点")
    return result


def _chat_recursion_limit(context):
    # LangGraph 需要正整数。无逐轮 Token 账本时不另设轮次门槛，实际期限由工具图检查。
    from app.core.config import settings
    from app.services.tools.planner import LLMToolPlanner

    policy = context.service.run_policy
    rounds = policy.max_planning_rounds
    if rounds is None:
        if not context.adaptive or not isinstance(context.service.planner, LLMToolPlanner):
            return sys.maxsize
        # Auto 每个模型请求至少预扣一个 Token。续办的已读版本按批复核，不发规划请求。
        rounds = max(1, settings.agent_planner_total_token_limit)
        if handoff := getattr(context.persistence, "handoff", None):
            rounds += (len(handoff.reads) + policy.max_calls_per_plan - 1) // policy.max_calls_per_plan
    # 每轮至多逐项串行执行，再计预留、规划、分派、等待与调度节点，以及初始化和收口。
    return rounds * (policy.max_calls_per_plan + 5) + 10


async def run_agent_graph(service, *, query, enabled, max_chars, recent_messages, planner_runtime, skill_context,
                          budget, allow_external):
    from app.services.chat_tool_runtime import CHECKPOINT_SCHEMA, current_tool_persistence

    persistence = current_tool_persistence.get()
    # Auto 用原文和历史规划，旧模式才将地图追问补成独立查询。
    auto = service.run_policy.mode == "auto"
    rewrite = (QueryRewriteResult(query, query, False) if auto else
               service.query_rewriter.rewrite(query=query, recent_messages=recent_messages))
    context = AgentGraphContext(service=service, query=query, enabled=enabled, max_chars=max_chars,
        recent_messages=recent_messages, planner_runtime=planner_runtime, skill_context=skill_context,
        task_spec=build_task_spec(query=query, skill_context=skill_context, auto=auto), persistence=persistence,
        rewrite=rewrite, workflow=service.workflow)
    explicit = skill_context and getattr(skill_context, "activation_mode", "explicit") == "explicit"
    selected = (frozenset(skill_context.allowed_tool_keys) if explicit and
        (context.adaptive or skill_context.source_kind.startswith("market_")) else frozenset())
    context.file_scope = resolve_file_scope(parse_file_intent(query), db=service.db,
        user_id=getattr(service.executor, "user_id", None), project_id=getattr(service.executor, "project_id", None),
        constrain_targets=context.adaptive and not skill_context and not getattr(
            getattr(service.executor, "research_scope", None), "task_id", None))
    release_read_transaction(service.db)
    service.executor.action_guard = ToolActionGuard(ActionScope(query, selected, allow_external, context.adaptive,
        sandbox_script_and_code_only=bool(skill_context), skill_key=getattr(skill_context, "skill_key", None),
        skill_release_id=getattr(skill_context, "release_id", None), script_paths=getattr(skill_context, "script_paths", ()),
        research_scope=getattr(service.executor, "research_scope", None), file_scope=context.file_scope))
    if persistence is not None:
        budget.wall_deadline = time.time() + budget.deadline - time.perf_counter()
    initial = tool_rounds.initial_state(context, budget)
    if versions := agent_plugins.versions():
        initial["agent_state"]["agent_plugins"] = versions
    config = {"recursion_limit": _chat_recursion_limit(context)}
    with tracing_context(enabled=False):
        if persistence is None:
            result = await _ainvoke(build_agent_graph(), initial, context, config)
        else:
            from app.services.chat_tool_checkpoint import ChatToolCheckpointIdentity, CheckpointLeaseLost, chat_checkpointer
            from app.services.chat_run_service import ChatLeaseLost

            bind = service.db.get_bind()
            release_read_transaction(service.db)
            identity = ChatToolCheckpointIdentity(persistence.claim.run_id, service.executor.user_id,
                service.executor.project_id, persistence.claim.owner, persistence.claim.version)
            config.update(identity.config)
            initial.update(checkpoint_schema=CHECKPOINT_SCHEMA, policy=service.run_policy.to_public_dict(),
                skill=skill_context.to_public_dict() if skill_context else None)
            try:
                if bind.dialect.name == "postgresql":
                    async with chat_checkpointer(bind.url, identity) as saver:
                        result = await _invoke_chat(_build_agent_graph(saver), config, context, initial)
                else:
                    saver = _test_savers.setdefault(bind, InMemorySaver(serde=chat_state_serializer()))
                    result = await _invoke_chat(_build_agent_graph(saver), config, context, initial)
            except CheckpointLeaseLost as exc:
                raise ChatLeaseLost() from exc
            result["events"].append(ToolTraceEvent("tool_persistence", {"chat_run_id": persistence.claim.run_id,
                "recovered": persistence.claim.version > 1, "checkpoint_source": "langgraph"}))
    answer = tool_rounds.finish(await _read_state(result, context, sources=True, events=True,
        allow_stale=context.adaptive), context)
    if persistence is not None and (answer.sources or skill_context):
        entries = deepcopy(persistence.encode_evidence(answer.sources))
        answer.verify_tool_evidence = partial(asyncio.to_thread, persistence.verify_answer_evidence, entries, service.executor)
    return answer
