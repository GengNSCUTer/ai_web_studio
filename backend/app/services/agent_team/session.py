"""成员独立续跑。移植 DeepSeek Harness session/repair.ts 的未开始、结果未知与闭合调用分流，见 third_party/README.md。"""

from base64 import b64decode, b64encode
from functools import lru_cache
import json
import time
import zlib

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from app.services import agent_plugins
from app.services.agent_team.access import Denied
from app.services.chat_tool_state import AgentGraphState
from app.services.tools import runtime_codec as codec
from app.services.tools.schemas import tool_execution_snapshot


def _pack(value):
    # 单成员只保留最新状态和至多一条待合并的结果。先压缩重复观察与工作流记录，再由父级整体密封。
    data = json.dumps(codec.encode(value), ensure_ascii=False, separators=(",", ":")).encode()
    return b64encode(zlib.compress(data, level=1)).decode("ascii")


def _unpack(data):
    return codec.decode(json.loads(zlib.decompress(b64decode(data))))


def recover(saved, public):
    # 老回执没有成员级别的派发记录，不能把记录缺失当作尚未执行。
    entry = saved.get("sessions", {}).get(public["id"])
    return bool(entry and entry["attempt"] == public["attempt"] and not entry.get("inflight"))


def track(saved, public):
    sessions = saved.setdefault("sessions", {})
    before = set(sessions)
    for task in public["tasks"]:
        if task["status"] == "running":
            sessions.setdefault(task["id"], {"attempt": task["attempt"]})
        else:
            # 结算后只留定位和通信回执。重新委派不会继承旧图或调用实参。
            sessions.pop(task["id"], None)
    return before != set(sessions)


def evidence(state):
    yield from state["sources"]
    if wave := state.get("wave"):
        yield from wave["result"].sources
        for sources in wave["sources_by_call_id"].values():
            yield from sources


def record(entry, member, checkpoint, catalog):
    state, target = checkpoint
    # 按原工具定义恢复计划，不能把旧参数交给同名但语义已更改的适配器。
    keys = {call.tool_key for call in state["plan"].calls} if state.get("plan") else set()
    keys.update(source.metadata["tool_key"] for source in evidence(state))
    entry.update(state=_pack(state), target=target, history=member.history, notified=member.work_notified,
                 tools={key: tool_execution_snapshot(catalog.get(key)) for key in keys},
                 accepting=member.peers[member.task_id].accepting,
                 hints={key: member.hints[key] for key in ("work_result", "reminder", "work_reminder")
                        if key in member.hints})
    entry.pop("inflight", None)
    entry.pop("reply", None)


async def execute(member, call, key, executor):
    from app.services.tool_invocation_runtime import ToolInvocationRuntime
    from app.services.tools.quality import is_usable_tool_result

    # 结果提交与图波次结算之间崩溃时，只重放已核权的返回值。
    if member.reply:
        saved = member.reply
        if key != saved["key"]:
            raise Denied()
        result, events = _unpack(saved["value"])
        await member.authorize(sources=result.sources, call=call, replay=saved["tool"])
        member.reply = None
        return result, events
    await member.authorize(call=call, tools=1)
    result, events = await agent_plugins.execute_tool(
        lambda: ToolInvocationRuntime.execute_scoped(call, executor=executor), key[0])
    await member.authorize(sources=result.sources, call=call,
                           reply=dict(key=key, value=_pack((result, events))),
                           valid_read=(call.tool_key == "workspace.files.read" and result.quality_status == "valid"
                                       and is_usable_tool_result(result)))
    return result, events


def dispatch(entry, catalog, charge, call, reply, replay):
    if call:
        tool = tool_execution_snapshot(catalog.get(call.tool_key))
        if replay is not None:
            if replay != tool:
                raise Denied()
        elif reply:
            if entry.get("inflight") != tool:
                raise Denied()
            entry.pop("inflight")
            entry["reply"] = dict(reply, tool=tool)
        else:
            entry["inflight"] = tool
    elif charge.get("requests"):
        entry["inflight"] = "plan"


def _durable(node):
    async def run(state, runtime: Runtime):
        cmd = await node(state, runtime)
        values = {**state, **cmd.update}
        await runtime.context.team_member.authorize(sources=list(evidence(values)), checkpoint=(values, cmd.goto))
        return cmd
    return run


@lru_cache(maxsize=4)
def _graph(entry):
    from app.services.agent_graph import agent_graph as graph

    # 只挂接成员可达的节点。保留原有 Auto 决策和依赖波次算法，禁止转委派及进入审批等待。
    builder = StateGraph(AgentGraphState, context_schema=graph.AgentGraphContext)
    builder.add_edge(START, entry)
    builder.add_node("reserve", graph._reserve, destinations=("plan", "finalize"))
    builder.add_node("plan", _durable(graph._plan), destinations=("execute", "reserve", "finalize"))
    builder.add_node("execute", graph._execute, destinations=("wave",))
    builder.add_node("wave", _durable(graph._wave), destinations=("wave", "reserve", "finalize"))
    builder.add_node("finalize", graph._finalize)
    builder.add_edge("finalize", END)
    return builder.compile(name="team_member")


async def run(context, initial, graph):
    member = context.team_member
    budget = initial["budget"]
    budget.wall_deadline = time.time() + budget.deadline - time.perf_counter()
    entry = await member.authorize(restore=True)
    target = entry.get("target", "reserve")
    if "state" in entry:
        initial = _unpack(entry["state"])
        if initial["budget"].policy != budget.policy or initial["routed_query"] != context.query:
            raise Denied()
        member.work_notified = entry["notified"]
        member.hints.update(entry["hints"])
        own = member.peers[member.task_id]
        own.scope = context.file_scope.declared(initial["agent_state"]["requirements"])
        if not entry["accepting"]:
            own.close()
        member.reply = entry.get("reply")
        sources = list(evidence(initial))
        for key in dict.fromkeys(source.metadata["tool_key"] for source in sources):
            agent_plugins.require_tool(key)
        await member.authorize(sources=sources, planning_scope=own.scope)
        member.guard.remember_sources(sources)
    return await graph._ainvoke(_graph(target), initial, context,
                                {"recursion_limit": graph._chat_recursion_limit(budget.policy)})
