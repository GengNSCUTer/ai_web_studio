"""统一 Agent 图负责交互式工具循环、依赖波次和固定后台调用。"""

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache, partial
import time
from weakref import WeakKeyDictionary

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import NodeCancelledError
from langgraph.func import task
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime, get_runtime
from langgraph.types import Command, interrupt
from langsmith import tracing_context

from app.services.agent_graph import tool_rounds
from app.services.chat_agent_wait import ChatAgentWait
from app.services.chat_tool_state import AgentGraphState, chat_state_serializer
from app.services.tools import runtime_codec as codec
from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.db_boundary import release_read_transaction
from app.services.tools.schemas import (PlannedToolCall, ToolCallResult, ToolTraceEvent,
    redact_sensitive_arguments, tool_execution_snapshot)
from app.services.tools.task_spec import build_task_spec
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
    rewrite: object = None
    persistence: object = None
    wait_resolution: tuple | None = None
    accounted_planning_tokens: int = 0
    deadline_evidence: list = field(default_factory=list)
    original_plan: object = None
    workflow: ToolWorkflowService | None = None
    background_worker: object = None
    background_claim: object = None
    deadline: float | None = None

    @property
    def adaptive(self):
        return self.service.run_policy.mode == "auto"


async def _read_state(state, context):
    # 节点只修改自身输出，避免原地污染上一版 State 或中断位置。
    values = deepcopy(state)
    if context.persistence is None:
        return values
    values["agent_state"]["planning_tokens"] = max(values["agent_state"]["planning_tokens"],
        context.accounted_planning_tokens)
    values["sources"] = await asyncio.to_thread(context.persistence.hydrate_evidence, values["sources"])
    values["events"] = await asyncio.to_thread(context.persistence.hydrate_events, values["events"])
    if context.deadline_evidence:
        context.service._merge_sources(values["sources"], deepcopy(context.deadline_evidence))
    if values.get("parameters_redacted") and context.original_plan is not None:
        values["plan"] = deepcopy(context.original_plan)
    wave = values.get("wave")
    if wave:
        if context.original_plan is not None and values.get("parameters_redacted"):
            pending = wave["pending"]
            for call in values["plan"].calls:
                if call.call_id in pending:
                    pending[call.call_id] = call
        source_groups = wave["sources_by_call_id"]
        for call_id, sources in source_groups.items():
            source_groups[call_id] = await asyncio.to_thread(context.persistence.hydrate_evidence, sources)
            context.workflow.executor.action_guard.remember_sources(source_groups[call_id])
        wave["result"].sources = await asyncio.to_thread(context.persistence.hydrate_evidence, wave["result"].sources)
        wave["result"].events = await asyncio.to_thread(context.persistence.hydrate_events, wave["result"].events)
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
    target = "plan" if tool_rounds.reserve_round(values, context) else "finalize"
    return Command(goto=target, update=_changes(state, values, context))


async def _plan(state, runtime: Runtime[AgentGraphContext]):
    context = runtime.context
    values = await _read_state(state, context)
    ready = await tool_rounds.plan_round(values, context)
    _record(values, "plan")
    plan = values["plan"]
    if context.persistence is not None and plan is not None:
        values["tool_snapshots"] = {call.tool_key: tool_execution_snapshot(definition) for call in plan.calls
            if (definition := context.service.registry.get_or_none(call.tool_key)) is not None}
        values["parameters_redacted"] = any(redact_sensitive_arguments(call.arguments) != call.arguments for call in plan.calls)
        context.original_plan = deepcopy(plan) if values["parameters_redacted"] else None
        if context.adaptive:
            await asyncio.to_thread(context.persistence.record_agent_progress, values, "decided")
    route = "execute" if ready else "reserve" if context.adaptive and values["next_action"] == "replan" else "finalize"
    return Command(goto=route, update=_changes(state, values, context))


@task
async def _execute_tool_call(call: PlannedToolCall, key: list[int | str], deadline=None):
    """每次主调用和备用调用各有自己的原生 Task 返回值。"""
    context = get_runtime(AgentGraphContext).context
    executor = context.workflow.executor
    call = deepcopy(call)
    remaining = None if deadline is None else deadline - time.perf_counter()
    if remaining is not None and remaining <= 0:
        return {"key": key, "timed_out": True}
    budget = asyncio.timeout(remaining)
    try:
        async with budget:
            if context.persistence is not None:
                with context.persistence.sessions() as db:
                    scoped = executor.for_task(db)
                    reply = await context.persistence.checkpoint_reply(scoped.execute, call, expected=executor, round_index=key[0])
            else:
                response, events = await executor.execute(call)
                reply = {"response": response, "events": events}
        return {"key": key, **({"timed_out": True} if budget.expired() else reply)}
    except TimeoutError:
        if budget.expired():
            return {"key": key, "timed_out": True}
        raise
    except ToolExecutionFailed:
        return {"key": key, "executor_failed": True}


def _dispatch_tool(context, round_index, deadline, call):
    key = [round_index, call.call_id, ToolWorkflowService.call_fingerprint_for(call)]
    task_result = _execute_tool_call(call, key, deadline)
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
    if hasattr(executor, "action_guard"):
        executor.action_guard.remember_sources(result.sources)
    return result, events


async def _execute(state, runtime: Runtime[AgentGraphContext]):
    context = runtime.context
    values = await _read_state(state, context)
    policy = context.service.run_policy
    limit = policy.max_calls_per_plan if context.persistence else values["budget"].remaining_tool_calls
    values["wave"] = context.workflow.start_round(plan=values["plan"], query=values["routed_query"],
        call_ledger=values["call_ledger"], max_tool_calls=min(policy.max_calls_per_plan, limit),
        max_parallel_calls=policy.max_parallel_calls)
    return Command(goto="wave", update=_changes(state, values, context))


async def _wave(state, runtime: Runtime[AgentGraphContext]):
    context = runtime.context
    values = await _read_state(state, context)
    plan_only = values.get("plan_only", False)
    deadline = context.deadline if plan_only else values["budget"].deadline
    wave = values["wave"]
    if wave["pending"]:
        dispatch = partial(_dispatch_tool, context, values["round_index"], deadline)
        await context.workflow.run_wave(wave, plan=values["plan"], query=values["routed_query"],
            call_ledger=values["call_ledger"], deadline=deadline, dispatch=dispatch)
    if wave["pending"]:
        return Command(goto="wave", update=_changes(state, values, context))
    result = context.workflow.finish_round(wave, values["plan"])
    if plan_only:
        return Command(goto=END, update=_changes(state, values, context))
    values["wave"] = None
    return await _observe(state, values, context, result)


async def _observe(state, values, context, result):
    values["execution_elapsed_ms"] += max(0, result.elapsed_ms)
    _record(values, "execute")
    if context.persistence is not None:
        values["budget"].tool_calls_used = await asyncio.to_thread(context.persistence.attempts_used)
    again = tool_rounds.observe_round(values, context, result)
    _record(values, "observe")
    if context.persistence is not None and context.adaptive:
        await asyncio.to_thread(context.persistence.record_agent_progress, values, "observed")
    target = "wait" if values["next_action"] == "wait" else "reserve" if again else "finalize"
    return Command(goto=target, update=_changes(state, values, context))


async def _wait(state, runtime: Runtime[AgentGraphContext]):
    # Worker只在真实审批或沙箱状态就绪后提交 Command(resume=...)。
    values = await _read_state(state, runtime.context)
    interrupt({"round": values["round_index"], "refs": values["wait_refs"]})
    context = runtime.context
    if context.wait_resolution is None:
        raise _waiting(values)
    again = tool_rounds.accept_tool_resolution(values, context, context.wait_resolution)
    _record(values, "wait")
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


@task
async def _background_call(step_id):
    context = get_runtime(AgentGraphContext).context
    return {"step_id": step_id, **await context.background_worker.invoke(context.background_claim, step_id)}


async def _background_wave(state, runtime: Runtime[AgentGraphContext]):
    from app.services.durable_tool_runtime import TERMINAL_STEPS

    context = runtime.context
    steps = dict(state["background_steps"])
    pending = {key: step for key, step in steps.items() if step["status"] not in TERMINAL_STEPS}
    if not pending:
        return Command(goto=END, update={"completed": True})
    now = time.time()
    ready, blocked, future = [], [], []
    for key, step in pending.items():
        dependencies = [steps.get(dep, {}).get("status") for dep in step["depends_on"]]
        if any(status is None or (status in TERMINAL_STEPS and status != "succeeded") for status in dependencies):
            blocked.append(key)
        elif all(status == "succeeded" for status in dependencies):
            if step["available_at"] <= now:
                ready.append(key)
            else:
                future.append(step["available_at"])
    if blocked or (not ready and not future):
        for key in blocked or pending:
            steps[key] = await asyncio.to_thread(context.background_worker.skip,
                context.background_claim, steps[key]["id"], "dependency_failed" if blocked else "invalid_dependency_graph")
        return Command(goto="background_wave", update={"background_steps": steps})
    if not ready:
        return Command(goto="background_wait", update={"background_wake_at": min(future)})
    return Command(goto="background_execute", update={"background_batch": ready[:4]})


async def _background_execute(state):
    # 先持久化本批成员，接管时保持 Task 的顺序与身份。
    batch = [(key, _background_call(state["background_steps"][key]["id"]))
             for key in state["background_batch"]]
    replies = [(key, await result) for key, result in batch]
    return Command(goto="background_commit", update={"background_replies": replies})


async def _background_commit(state, runtime: Runtime[AgentGraphContext]):
    context = runtime.context
    steps = dict(state["background_steps"])
    for key, reply in state["background_replies"]:
        if reply["step_id"] != steps[key]["id"]:
            raise RuntimeError("后台工具调用回执与步骤不匹配")
        steps[key] = await asyncio.to_thread(context.background_worker.commit,
            context.background_claim, steps[key]["id"], reply)
    return Command(goto="background_wave", update={"background_steps": steps, "background_batch": [], "background_replies": None})


def _background_wait(state):
    interrupt({"wake_at": state["background_wake_at"]})
    return Command(goto="background_wave")


def _build_agent_graph(checkpointer=None):
    graph = StateGraph(AgentGraphState, context_schema=AgentGraphContext)
    graph.add_conditional_edges(START, lambda state: "background_wave" if "background_steps" in state else
        "wave" if state.get("plan_only") else "reserve", ("background_wave", "wave", "reserve"))
    graph.add_node("background_wave", _background_wave,
        destinations=("background_wave", "background_wait", "background_execute", END))
    graph.add_node("background_execute", _background_execute, destinations=("background_commit",))
    graph.add_node("background_commit", _background_commit, destinations=("background_wave",))
    graph.add_node("background_wait", _background_wait, destinations=("background_wave",))
    for name, node, targets in (
        ("reserve", _reserve, ("plan", "finalize")),
        ("plan", _plan, ("execute", "reserve", "finalize")),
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
    ledger._blockers_by_fingerprint.update(state["call_ledger"]._blockers_by_fingerprint)
    return state["wave"]["result"]


# SQLite 只用于单进程验证，生产使用租约保护的 PostgreSQL Saver。
_test_savers = WeakKeyDictionary()


async def run_background_graph(bind, identity, worker, claim, steps):
    from app.services.chat_tool_checkpoint import background_checkpointer

    context = AgentGraphContext(background_worker=worker, background_claim=claim)
    config = {**identity.config, "recursion_limit": 8 * len(steps) + 20}

    async def invoke(saver):
        graph = _build_agent_graph(saver)
        previous = await graph.aget_state(config)
        if previous.values.get("completed"):
            return None
        graph_input = None if "background_steps" in previous.values else {"background_steps": steps}
        if previous.interrupts:
            wake_at = previous.interrupts[0].value["wake_at"]
            if wake_at > time.time():
                return wake_at
            graph_input = Command(resume={item.id: True for item in previous.interrupts})
        result = await _ainvoke(graph, graph_input, context, config, durability="sync")
        if result.get("__interrupt__"):
            return result["__interrupt__"][0].value["wake_at"]
        if not result.get("completed"):
            raise RuntimeError("后台 Agent 图尚未结束")
        return None

    with tracing_context(enabled=False):
        if bind.dialect.name == "postgresql":
            async with background_checkpointer(bind.url, identity) as saver:
                return await invoke(saver)
        saver = _test_savers.setdefault(bind, InMemorySaver(serde=chat_state_serializer()))
        wake_at = await invoke(saver)
        if wake_at is None:
            await saver.adelete_thread(identity.thread_id)
        return wake_at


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
    values = previous.values if previous.values.get("checkpoint_schema") is not None else None
    node = previous.next[0] if previous.next else "done" if values else "reserve"
    try:
        context.accounted_planning_tokens, context.deadline_evidence = await asyncio.to_thread(
            persistence.validate_state, values, context, next_node=node)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ChatToolStateUnavailable(str(exc)) from exc
    graph_input = None
    if values is None:
        graph_input = _changes({}, initial, context)
    elif values.get("completed"):
        return values
    elif previous.interrupts:
        context.wait_resolution = await asyncio.to_thread(persistence.wait_result, values["round_index"], values["wait_refs"])
        if context.wait_resolution is None:
            raise _waiting(await _read_state(values, context))
        graph_input = Command(resume={item.id: "business_result_ready" for item in previous.interrupts})
    result = await _ainvoke(graph, graph_input, context, config, durability="sync")
    if result.get("__interrupt__"):
        raise _waiting(await _read_state(result, context))
    if not result.get("completed"):
        raise ChatToolStateUnavailable("原生工具图未到达结束节点")
    return result


async def run_agent_graph(service, *, query, enabled, max_chars, recent_messages, planner_runtime, skill_context,
                          budget, allow_external):
    from app.services.chat_tool_runtime import CHECKPOINT_SCHEMA, current_tool_persistence

    persistence = current_tool_persistence.get()
    context = AgentGraphContext(service=service, query=query, enabled=enabled, max_chars=max_chars,
        recent_messages=recent_messages, planner_runtime=planner_runtime, skill_context=skill_context,
        task_spec=build_task_spec(query=query, skill_context=skill_context), persistence=persistence,
        rewrite=service.query_rewriter.rewrite(query=query, recent_messages=recent_messages), workflow=service.workflow)
    selected = (frozenset(skill_context.allowed_tool_keys) if skill_context and
        (context.adaptive or skill_context.source_kind.startswith("market_")) else frozenset())
    service.executor.action_guard = ToolActionGuard(ActionScope(query, selected, allow_external, context.adaptive))
    if persistence is not None:
        budget.wall_deadline = time.time() + budget.deadline - time.perf_counter()
    initial = tool_rounds.initial_state(context, budget)
    recursion = service.run_policy.max_planning_rounds * (service.run_policy.max_calls_per_plan + 5) + 10
    config = {"recursion_limit": recursion}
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
    return tool_rounds.finish(await _read_state(result, context), context)
