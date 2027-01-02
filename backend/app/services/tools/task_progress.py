"""Auto 工具任务的待复核项。仅使用平台回执，不改变证据、重试或动作权限。"""

from collections import Counter

from app.services.tools.run_policy import MAX_CALLS_PER_PLAN
from app.services.tools.schemas import redact_sensitive_arguments


STATES = frozenset({"returned", "unverified", "failed", "blocked", "cancelled", "timed_out"})


def public_argument(tool, argument):
    """只关联可见的顶层输入名，不接受参数值、凭据或嵌套路径。"""
    schema = tool.get("input_schema", {})
    return (isinstance(argument, str) and argument in schema.get("properties", {})
            and redact_sensitive_arguments({argument: None}).get(argument) is None)


def remember_targets(agent, targets, calls):
    # 声明的是工具意图，不含具体参数。已安排的操作另按真实结果核对。
    scheduled = {call.tool_key for call in calls}
    pending = dict.fromkeys((*agent.get("pending_targets", ()), *targets))
    agent["pending_targets"] = [key for key in pending if key not in scheduled]


def settle_steps(agent, outcomes, *, calls=()):
    """只有相同最终参数的有效回执才能解决原失败，其他操作不能代为核销。"""
    bound = {call.call_id for call in calls if call.result_bindings}
    rows = agent.setdefault("step_status", [])
    for step in outcomes:
        status = step.execution_status
        if status == "succeeded":
            status = "returned" if step.unlocks_strict_dependents else "unverified"
        if status not in STATES or step.error_category in {
            "already_returned", "duplicate_across_run", "duplicate_within_plan", "duplicate_call_id",
        }:
            # 审批由现有等待回执收口，重复拦截也不是另一次业务操作。
            continue
        fingerprint = step.call_fingerprint
        if status == "blocked" and step.call_id in bound:
            # 上游失败时尚未执行结果绑定，模板实参不能标识实际操作。
            fingerprint = ""
        if fingerprint:
            # 同参再次尝试失败时仍保留之前的有效回执。新成功只解决同参缺口。
            matching = [row for row in rows if row["fingerprint"] == fingerprint and row["tool_key"] == step.tool_key]
            if status == "blocked" and matching:
                continue
            rows[:] = [row for row in rows if row not in matching
                       or (row["status"] == "returned" and status != "returned")]
        rows.append(dict(tool_key=step.tool_key, status=status, fingerprint=fingerprint))


def _steps(agent, visible):
    # 同工具不同参数的未解决项分别计数。指纹只驻留本次运行的检查点。
    counts = Counter((row["tool_key"], row["status"]) for row in agent.get("step_status", ())
                     if row["tool_key"] in visible and row["status"] in STATES)
    return [dict(tool_key=key, status=status, count=n) for (key, status), n in
            sorted(counts.items(), key=lambda item: item[0][1] == "returned")[:MAX_CALLS_PER_PLAN]]


def progress_hint(agent, visible):
    pending = [key for key in agent.get("pending_targets", ()) if key in visible]
    steps = _steps(agent, visible)
    if pending or any(row["status"] != "returned" for row in steps):
        return dict(tools=pending[:MAX_CALLS_PER_PLAN], steps=steps,
                    hint="tools 尚未安排。按最新结果复核未完成步骤；同工具可能有不同目标。returned 仅表示执行通过，勿盲目重做。")
    return None


def turn_summary(agent, action, tools):
    """相邻请求可用的最小快照。仅包含实际披露的工具和受控字段。"""
    if action not in ("clarify", "finish", "call"):
        return None
    keys = [tool["tool_key"] for tool in tools]
    visible = set(keys)
    pending = [key for key in agent.get("pending_targets", ()) if key in visible]
    steps = _steps(agent, visible)
    if action != "clarify" and not pending and steps and all(row["status"] == "returned" for row in steps):
        return None
    result = dict(action=action, tools=keys, steps=steps, pending=pending[:MAX_CALLS_PER_PLAN])
    field = agent.get("clarification")
    if action == "clarify" and field and field["tool_key"] in visible:
        result["clarification"] = field
    return result


def valid_summary(summary):
    """历史字段必须符合封闭格式，旧记录或损坏记录无条件降级。"""
    if not isinstance(summary, dict) or summary.keys() - {"action", "steps", "pending", "tools", "clarification"}:
        return False
    if summary.get("action") not in ("clarify", "finish", "call"):
        return False
    keys, pending, steps = (summary.get(key) for key in ("tools", "pending", "steps"))
    if not all(isinstance(items, list) for items in (keys, pending, steps)):
        return False
    if not all(isinstance(key, str) for key in keys) or any(key not in keys for key in pending):
        return False
    if "clarification" in summary:
        field = summary["clarification"]
        if (summary["action"] != "clarify" or not isinstance(field, dict) or field.keys() != {"tool_key", "argument"}
                or field["tool_key"] not in keys or not isinstance(field["argument"], str)):
            return False
    return all(isinstance(row, dict) and row.keys() == {"tool_key", "status", "count"}
               and row["tool_key"] in keys and isinstance(row["status"], str) and row["status"] in STATES
               and type(row["count"]) is int and row["count"] > 0 for row in steps)


def repeated_request(context):
    """只比较原始消息，不凭摘要、关键词或相似度推断用户要求继续。"""
    history = context.recent_messages or []
    if len(history) < 2:
        return False
    user, assistant = history[-2:]
    return (isinstance(user, dict) and isinstance(assistant, dict) and user.get("role") == "user"
            and assistant.get("role") == "assistant" and bool(assistant.get("content"))
            and bool(context.query) and user.get("content") == context.query)


def previous_hint(summary, candidates, *, repeated=False):
    """历史数据再次与本步披露范围求交，永不恢复参数、结果、调用 ID 或权限。"""
    if not valid_summary(summary):
        return None
    keys, pending, steps = (summary[key] for key in ("tools", "pending", "steps"))
    tools = {tool["tool_key"]: tool for tool in candidates}
    common = tools.keys() & set(keys)
    steps = [dict(tool_key=row["tool_key"], status=row["status"], count=row["count"])
             for row in steps if row["tool_key"] in common]
    pending = [key for key in pending if key in common]
    action = summary["action"]
    result = dict(action=action, steps=steps, pending=pending)
    field = summary.get("clarification")
    if field and field["tool_key"] in common and public_argument(tools[field["tool_key"]], field["argument"]):
        result["clarification"] = field
    added = [key for key in tools if key not in common]
    if repeated and added:
        return dict(newly_disclosed=added[:MAX_CALLS_PER_PLAN], steps=steps, pending=pending,
                    hint="同一请求新增能力仅表示工具可见。逐一核对整项请求、各步参数来源和操作前提，能查的用只读工具核实。条件仍不齐不做准备性变更。")
    awaiting = action == "clarify" and bool(common) and (not field or "clarification" in result)
    if not (pending or any(row["status"] != "returned" for row in steps)
            or awaiting):
        return None
    result["hint"] = ("换题忽略旧任务。若在补充或重提，结合原请求和本轮回复，核对本轮工具及未完成步骤。"
                      "已补参数直接用，勿重复追问。旧动作、回执不能授权或证明本轮完成。")
    return result
