"""工具循环使用原生图检查点；业务事务独立提交工具结果。"""

import asyncio
from dataclasses import dataclass
import time
from functools import lru_cache, partial
from weakref import WeakKeyDictionary

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import NodeCancelledError
from langgraph.func import task
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime, get_runtime
from langgraph.types import Command, interrupt
from langsmith import tracing_context

from app.services.chat_agent_wait import ChatAgentWait
from app.services.chat_tool_state import ChatToolCheckpointState, chat_state_serializer
from app.services.tools.loop_runtime import SyncToolRun
from app.services.tools.schemas import PlannedToolCall, ToolCallResult, ToolTraceEvent
from app.services.tools.workflow import ToolCallDeadlineExceeded, ToolExecutionFailed, ToolWorkflowService


class SyncToolGraphState(ChatToolCheckpointState, total=False):
    completed: bool
    fixed_call: PlannedToolCall
    fixed_reply: dict


@dataclass
class SyncToolGraphContext:
    run: SyncToolRun | None = None
    persistence: object = None
    fixed_executor: object = None
    restored: bool = False
    wait_resolution: tuple | None = None


async def _restore(state, context, node):
    if context.restored or context.persistence is None:
        return
    from app.services.chat_tool_runtime import ChatToolStateUnavailable

    persistence = context.persistence
    try:
        await asyncio.to_thread(persistence.restore, context.run, snapshot=state, next_node=node)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ChatToolStateUnavailable(str(exc)) from exc
    context.restored = True
    context.run.events.append(ToolTraceEvent(type="tool_persistence", payload={
        "chat_run_id": persistence.claim.run_id,
        "recovered": persistence.claim.version > 1, "resume_node": node,
        "checkpoint_source": "langgraph" if state is not None else "initial",
    }))


async def _update(state, context):
    if context.persistence is None:
        return {}
    channels = await asyncio.to_thread(context.persistence.checkpoint_state, context.run)
    return {name: value for name, value in channels.items() if state.get(name) != value}


def _record(run: SyncToolRun, node: str):
    run.events.append(ToolTraceEvent(type="tool_graph_node", payload={
        "graph": "sync_tool_v1", "node": node, "round": run.round_index,
        "tool_calls_used": run.budget.tool_calls_used,
    }))


async def _reserve(state, runtime: Runtime[SyncToolGraphContext]):
    context = runtime.context
    await _restore(state, context, "reserve")
    target = "plan" if context.run.reserve_round() else "finalize"
    return Command(goto=target, update=await _update(state, context))


async def _plan(state, runtime: Runtime[SyncToolGraphContext]):
    context = runtime.context
    await _restore(state, context, "plan")
    ready = await context.run.plan_round()
    _record(context.run, "plan")
    if context.persistence is not None and context.run.adaptive and hasattr(context.run, "plan"):
        await asyncio.to_thread(context.persistence.record_agent_progress, context.run, "decided")
    route = "execute" if ready else "reserve" if context.run.adaptive and context.run.next_action == "replan" else "finalize"
    return Command(goto=route, update=await _update(state, context))


@task
async def _execute_tool_call(call: PlannedToolCall, key: list[int | str]):
    """每次主调用和备用调用各有自己的原生 Task 返回值。"""
    from app.services.chat_run_service import ChatLeaseLost
    from app.services.chat_tool_runtime import ChatToolStateUnavailable

    context = get_runtime(SyncToolGraphContext).context
    execute = (context.fixed_executor or context.run.service.workflow.executor).execute
    remaining = None if context.run is None else context.run.budget.deadline - time.perf_counter()
    if remaining is not None and remaining <= 0:
        return {"key": key, "timed_out": True}
    budget = asyncio.timeout(remaining)
    try:
        async with budget:
            if context.persistence is not None:
                reply = await context.persistence.checkpoint_reply(execute, call)
            else:
                response, events = await execute(call)
                reply = {"response": response, "events": events}
        return {"key": key, **({"timed_out": True} if budget.expired() else reply)}
    except (ChatLeaseLost, ChatToolStateUnavailable):
        raise
    except TimeoutError:
        return {"key": key, **({"timed_out": True} if budget.expired() else {"executor_failed": True})}
    except Exception:
        # 第三方异常正文可能包含凭据。把明确失败标记作为 Task 结果供质量规则处理。
        return {"key": key, "executor_failed": True}


def _dispatch_tool(context, call):
    key = [context.run.round_index, call.call_id, ToolWorkflowService.call_fingerprint_for(call)]
    task_result = _execute_tool_call(call, key)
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
    if context.persistence is None:
        return reply["response"], reply["events"]
    executor = context.run.service.workflow.executor
    result, events = await asyncio.to_thread(context.persistence.read_checkpoint_reply, executor, call, reply)
    executor.action_guard.remember_sources(result.sources)
    return result, events


async def _execute(state, runtime: Runtime[SyncToolGraphContext]):
    context = runtime.context
    await _restore(state, context, "execute")
    run = context.run
    ready = await run.execute_round(dispatch=partial(_dispatch_tool, context))
    _record(run, "execute")
    if not ready:
        return Command(goto="finalize", update=await _update(state, context))
    if context.persistence is not None:
        # 已发出请求占用业务额度，接管或原生结果回放不增加次数。
        run.budget.tool_calls_used = await asyncio.to_thread(context.persistence.attempts_used)
    again = run.observe_round()
    _record(run, "observe")
    if context.persistence is not None and run.adaptive:
        await asyncio.to_thread(context.persistence.record_agent_progress, run, "observed")
    target = "wait" if run.next_action == "wait" else "reserve" if again else "finalize"
    return Command(goto=target, update=await _update(state, context))


async def _wait(state, runtime: Runtime[SyncToolGraphContext]):
    context = runtime.context
    await _restore(state, context, "wait")
    run, persistence = context.run, context.persistence
    # LangGraph 恢复同一中断点；业务确认仍由租约、作用域和当前审批事实决定。
    interrupt({"round": run.round_index, "refs": run.wait_refs})
    resolved = context.wait_resolution
    if resolved is None:
        raise ChatAgentWait(run.round_index, run.wait_refs, run.wait_events())
    again = run.accept_tool_resolution(persistence, resolved)
    _record(context.run, "wait")
    return Command(goto="reserve" if again else "finalize", update=await _update(state, context))


async def _finalize(state, runtime: Runtime[SyncToolGraphContext]):
    context = runtime.context
    await _restore(state, context, "finalize")
    if context.persistence is not None:
        await asyncio.to_thread(context.persistence.finish)
    _record(context.run, "finalize")
    return {**await _update(state, context), "completed": True}


async def _execute_fixed(state, runtime: Runtime[SyncToolGraphContext]):
    call = state["fixed_call"]
    reply = await _execute_tool_call(call, [0, call.call_id, ToolWorkflowService.call_fingerprint_for(call)])
    return {"fixed_reply": reply}


def _build_sync_tool_graph(checkpointer=None):
    graph = StateGraph(SyncToolGraphState, context_schema=SyncToolGraphContext)
    graph.add_conditional_edges(START, lambda state: "fixed" if "fixed_call" in state else "reserve",
                                {"fixed": "fixed", "reserve": "reserve"})
    graph.add_node("fixed", _execute_fixed)
    graph.add_edge("fixed", END)
    for name, node, targets in (
        ("reserve", _reserve, ("plan", "finalize")),
        ("plan", _plan, ("execute", "reserve", "finalize")),
        ("execute", _execute, ("wait", "reserve", "finalize")),
        ("wait", _wait, ("reserve", "finalize")),
    ):
        graph.add_node(name, node, destinations=targets)
    graph.add_node("finalize", _finalize)
    graph.add_edge("finalize", END)
    return graph.compile(checkpointer=checkpointer, name="aiws_chat_tool")


@lru_cache(maxsize=1)
def build_sync_tool_graph():
    return _build_sync_tool_graph()


async def run_fixed_tool(executor, call):
    """固定后台步骤复用同一张图及 Task，队列和已提交结果仍由业务事务持有。"""
    with tracing_context(enabled=False):
        state = await build_sync_tool_graph().ainvoke({"fixed_call": call}, context=SyncToolGraphContext(fixed_executor=executor))
    reply = state["fixed_reply"]
    if reply.get("executor_failed"):
        return ToolCallResult(call, "error", [], 0, error_message="工具调用失败，请稍后重试。"), []
    return reply["response"], reply["events"]


# SQLite仅供单进程测试；生产由带租约保护的PostgreSQL Saver跨进程恢复。
_test_savers = WeakKeyDictionary()


async def _invoke(graph, config, context):
    run, persistence = context.run, context.persistence
    previous = await graph.aget_state(config)
    graph_input = None
    if previous.metadata is None:
        await _restore(None, context, "reserve")
        graph_input = await _update({}, context)
    elif previous.values.get("completed"):
        await _restore(previous.values, context, "done")
        return
    elif previous.interrupts:
        await _restore(previous.values, context, "wait")
        refs = run.wait_refs
        context.wait_resolution = await asyncio.to_thread(persistence.wait_result, run.round_index, refs)
        if context.wait_resolution is None:
            raise ChatAgentWait(run.round_index, refs, run.wait_events())
        graph_input = Command(resume={item.id: "business_result_ready" for item in previous.interrupts})
    # 正常接管由 LangGraph 选中节点并应用 Pending Writes，再交给该节点还原运行数据。
    try:
        result = await graph.ainvoke(graph_input, context=context, config=config, durability="sync")
    except NodeCancelledError as exc:
        if isinstance(exc.__cause__, asyncio.CancelledError):
            raise exc.__cause__ from None
        raise
    if result.get("__interrupt__"):
        raise ChatAgentWait(run.round_index, run.wait_refs, run.wait_events())
    if not result.get("completed"):
        from app.services.chat_tool_runtime import ChatToolStateUnavailable

        raise ChatToolStateUnavailable("原生工具图未到达结束节点")


async def run_sync_tool_graph(run: SyncToolRun):
    from app.services.chat_tool_runtime import current_tool_persistence

    persistence = current_tool_persistence.get()
    context = SyncToolGraphContext(run, persistence)
    recursion = run.service.run_policy.max_planning_rounds * 5 + 10
    with tracing_context(enabled=False):
        if persistence is None:
            await build_sync_tool_graph().ainvoke({}, context=context, config={"recursion_limit": recursion})
        else:
            from app.services.chat_tool_checkpoint import ChatToolCheckpointIdentity, CheckpointLeaseLost, chat_checkpointer
            from app.services.chat_run_service import ChatLeaseLost
            from app.services.tools.db_boundary import release_read_transaction

            bind = run.service.db.get_bind()
            release_read_transaction(run.service.db)
            identity = ChatToolCheckpointIdentity(persistence.claim.run_id, run.service.executor.user_id,
                run.service.executor.project_id, persistence.claim.owner, persistence.claim.version)
            config = {**identity.config, "recursion_limit": recursion}
            if bind.dialect.name == "postgresql":
                try:
                    async with chat_checkpointer(bind.url, identity) as saver:
                        await _invoke(_build_sync_tool_graph(saver), config, context)
                except CheckpointLeaseLost as exc:
                    raise ChatLeaseLost() from exc
            else:
                saver = _test_savers.setdefault(bind, InMemorySaver(serde=chat_state_serializer()))
                await _invoke(_build_sync_tool_graph(saver), config, context)
    return run.finish()
