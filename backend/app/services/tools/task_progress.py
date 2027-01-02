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


FAILURE_CATEGORIES = frozenset({
    "business_rejected_no_effect", "side_effect_unknown", "precondition_unmet",
    "tool_execution_failed", "executor_exception", "quality_result_not_usable", "duplicate_across_run",
    "duplicate_within_plan", "already_returned", "result_binding_invalid", "dependency_quality_not_usable", "dependency_not_succeeded",
    "duplicate_call_id", "unresolved_or_cyclic_dependencies", "schema_or_scope_blocked",
})


DUPLICATE = frozenset({"already_returned", "duplicate_across_run", "duplicate_within_plan", "duplicate_call_id"})
TIMINGS = frozenset({"earlier_read", "same_batch", "later_read", "earlier_receipt", "write_receipt"})


def rejected_repeat(agent, tool_key, fingerprint):
    """重复阻断只作提醒，不把原回执改写为失败，也不算一次实际执行。"""
    if not fingerprint:
        return
    for row in reversed(agent.get("step_status", ())):
        if row["tool_key"] == tool_key and row["fingerprint"] == fingerprint:
            row["rejected"] = row.get("rejected", 0) + 1
            return


def _settle(agent, step, fingerprint, batch, write):
    status = step.execution_status
    if status == "succeeded":
        status = "returned" if step.unlocks_strict_dependents else "unverified"
    if status not in STATES:
        return  # 审批由现有等待回执收口。
    if step.error_category in DUPLICATE:
        rejected_repeat(agent, step.tool_key, fingerprint)
        return
    rows = agent.setdefault("step_status", [])
    current = dict(tool_key=step.tool_key, status=status, fingerprint=fingerprint, batch=batch, write=write)
    if fingerprint:
        # 保留同参旧成功与新失败；只有有效成功能核销所有同参旧缺口。
        for row in rows[:]:
            if row["fingerprint"] != fingerprint or row["tool_key"] != step.tool_key:
                continue
            if status != "returned":
                if row["status"] == "returned":
                    continue
                current["failures"] = row.get("failures", {}).copy()
                if row.get("rejected"):
                    current["rejected"] = row["rejected"]
            rows.remove(row)
    reason = None
    if status != "returned":
        errors = current.setdefault("failures", {})
        reason = step.error_category if step.error_category in FAILURE_CATEGORIES else "other"
        if write and (status in ("cancelled", "timed_out", "unverified") or reason == "side_effect_unknown"):
            reason = "side_effect_unknown"
        errors[reason] = errors.get(reason, 0) + 1
    if write and (status == "returned" or reason == "side_effect_unknown"):
        agent["last_change_batch"] = max(batch, agent.get("last_change_batch", 0))
    rows.append(current)
    return current


def settle_steps(agent, outcomes, *, calls=(), write_keys=(), sources=(), incoming=(), events=(), resolve=None):
    """批次以实际工作流为准。同一并发批内不能凭回执排列顺序断定先后。"""
    bound = {call.call_id for call in calls if call.result_bindings}
    batches = {}
    counter = agent.get("settled_batches", 0)
    for event in events:
        if event.type == "tool_workflow_batch":
            counter += 1
            batches.update(dict.fromkeys(event.payload["call_ids"], counter))
    if not batches:
        counter += 1
    agent["settled_batches"] = counter
    completed = {}
    planned = {call.call_id: call for call in calls} if resolve else {}
    lookups = {row["expected_lookup"] for row in agent.get("step_status", ()) if row.get("expected_lookup")}
    for step in outcomes:
        fingerprint = step.call_fingerprint
        if step.execution_status == "blocked" and step.call_id in bound:
            fingerprint = ""  # 上游阻断时尚未完成绑定，模板实参不代表最终目标。
        batch = batches.get(step.call_id, counter)
        write = step.tool_key in write_keys
        row = _settle(agent, step, fingerprint, batch, write)
        call = planned.get(step.call_id)
        if (row and call and step.error_category == "precondition_unmet" and step.execution_status == "blocked"
                and call.tool_key == step.tool_key and fingerprint):
            from app.services.tools.guard_review import expected_lookup
            if expected := expected_lookup(call, fingerprint, resolve):
                row["expected_lookup"] = expected
                lookups.add(expected)
        if step.unlocks_strict_dependents:
            completed[step.call_id] = step, batch, write

    # 只对本批实际进入工作集的对象绑定引用，旧引用不会因调用 ID 重用或 URL 去重变成新证据。
    accepted = {id(source) for source in incoming}
    for ref, source in enumerate(sources, 1):
        if id(source) not in accepted:
            continue
        refs = agent.setdefault("step_refs", {})
        refs.pop(str(ref), None)
        result = completed.get(source.metadata.get("call_id"))
        if result and result[0].tool_key == source.metadata.get("tool_key"):
            step, batch, write = result
            record = dict(tool_key=step.tool_key, batch=batch, write=write)
            if step.prompt_eligible and step.call_fingerprint in lookups and (call := planned.get(step.call_id)):
                from app.services.tools.guard_review import matches_lookup
                if matches_lookup(call, step.call_fingerprint, source):
                    record["lookup"] = step.call_fingerprint
            refs[str(ref)] = record


def _timing(agent, row):
    change = agent.get("last_change_batch")
    if not change or not row.get("batch"):
        return None
    if row["write"]:
        return "earlier_receipt" if row["batch"] < change else "write_receipt"
    if row["batch"] == change:
        return "same_batch"
    return "earlier_read" if row["batch"] < change else "later_read"


def has_fresh_lookup(agent, execution):
    """仅用本批已通过执行与质量校验、且仍有可见事实的只读引用。"""
    refs = agent.get("step_refs", {})
    for item in execution.get("observations", ()):
        row = refs.get(str(item.get("ref")))
        facts = item.get("metadata", {})
        if (row and not row["write"] and row["batch"] == agent.get("settled_batches")
                and row["batch"] > agent.get("last_change_batch", 0)
                and item.get("observation_kind") == "tool_evidence_projection"
                and row["tool_key"] == facts.get("tool_key")
                and (item.get("excerpt") or facts.keys() - {"call_id", "tool_key"})):
            return True
    return False


def observation_timing(agent, ref, source):
    row = agent.get("step_refs", {}).get(str(ref))
    if row and row["tool_key"] == source.metadata.get("tool_key"):
        return _timing(agent, row)
    return None


def _steps(agent, visible, *, include_rejections=False):
    # 相同失败分布才能合并计数，不能将同工具不同参数的失败相加成“同参重试”。
    counts = Counter()
    for row in agent.get("step_status", ()):
        if row["tool_key"] not in visible or row["status"] not in STATES:
            continue
        errors = tuple(sorted(row.get("failures", {}).items()))
        timing = _timing(agent, row) if row["status"] == "returned" else None
        denied = row.get("rejected", 0) if include_rejections or errors else 0
        counts[row["tool_key"], row["status"], errors, timing, denied] += 1
    result = []
    for (key, status, errors, timing, denied), count in sorted(
            counts.items(), key=lambda item: item[0][1] == "returned")[:MAX_CALLS_PER_PLAN]:
        item = dict(tool_key=key, status=status, count=count)
        if errors:
            item["failures"] = dict(errors)
        if timing:
            item["timing"] = timing
        if denied:
            item["rejected"] = denied
        result.append(item)
    return result


def progress_hint(agent, visible, *, review=None):
    pending = [key for key in agent.get("pending_targets", ()) if key in visible]
    steps = _steps(agent, visible, include_rejections=True)
    if not pending and not any(row["status"] != "returned" or row.get("rejected") for row in steps):
        return None
    hint = "tools 尚未安排。failures 为同参各类失败次数，rejected 为重复被拦截次数。按最新回执复核未完成项。"
    reasons = {key for row in steps for key in row.get("failures", {})}
    if "side_effect_unknown" in reasons:
        hint += "影响未知，禁止重发，必要时只读核实。"
    if any(row.get("rejected") for row in steps):
        hint += "原样重发已被拦截，请核对原回执和前提变化。"
    result = dict(tools=pending[:MAX_CALLS_PER_PLAN], steps=steps)
    repair = {"business_rejected_no_effect", "precondition_unmet"}
    if review and any(row["tool_key"] == review["target"] and "precondition_unmet" in row.get("failures", {})
                      for row in steps):
        result["guard_review"] = review
        hint += ("guard_review 的目标当时未执行，当前核验已返回。若原请求允许用当前值且对象一致，"
                 "用 ref 中 fields 提交原目标，无需重复核验。指定值不得擅自替换。")
        if any(row["tool_key"] != review["target"] and repair.intersection(row.get("failures", {}))
               for row in steps):
            hint += "其他明确未生效的项仍须先修复前提。"
    elif reasons.intersection(repair):
        hint += "明确未生效的项，须先修复前提，再判断是否仍需提交。"
    return dict(**result, hint=hint)


def unresolved(summary):
    return bool(summary and (summary["pending"] or any(row["status"] != "returned" for row in summary["steps"])))


def write_notice(agent):
    failed = [row for row in agent.get("step_status", ()) if row.get("write") and row["status"] != "returned"]
    if any("side_effect_unknown" in row.get("failures", {}) for row in failed):
        return "有变更操作影响未知，不能断言成功或未生效。请按实际回执分别说明。"
    if failed:
        return "有变更操作失败或未执行。仅按实际回执说明各项结果，不把其他操作或查询成功当作该项已完成。"
    return ""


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
    for row in steps:
        if (not isinstance(row, dict) or row.keys() - {"tool_key", "status", "count", "failures", "timing", "rejected"}
                or row.get("tool_key") not in keys or not isinstance(row.get("status"), str) or row["status"] not in STATES
                or type(row.get("count")) is not int or row["count"] < 1):
            return False
        failures = row.get("failures", {})
        if not isinstance(failures, dict) or any((key not in FAILURE_CATEGORIES and key != "other")
                or type(count) is not int or count < 1 for key, count in failures.items()):
            return False
        if "timing" in row and (not isinstance(row["timing"], str) or row["timing"] not in TIMINGS):
            return False
        if "rejected" in row and (type(row["rejected"]) is not int or row["rejected"] < 1):
            return False
    return True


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
    steps = [row for row in steps if row["tool_key"] in common]
    pending = [key for key in pending if key in common]
    action = summary["action"]
    result = dict(action=action, steps=steps, pending=pending)
    field = summary.get("clarification")
    if field and field["tool_key"] in common and public_argument(tools[field["tool_key"]], field["argument"]):
        result["clarification"] = field
    added = [key for key in tools if key not in common]
    if repeated and added and action in ("finish", "clarify"):
        resume = ("上轮已有执行记录，先核对当前状态，只办未完成项，勿重复操作。" if summary["steps"] else
                  "忽略上轮 finish 或 clarify 结论，从完整目标重新规划工具链。")
        return dict(newly_disclosed=added[:MAX_CALLS_PER_PLAN], steps=steps, pending=pending,
                    hint="用户原样重提 task。newly_disclosed 是本轮新增可用工具。" + resume +
                         "先核对本轮授权和整项能力，缺必要工具不做准备性查询或变更。可查参数先只读查明，无需追问。")
    awaiting = action == "clarify" and bool(common) and (not field or "clarification" in result)
    if not (pending or any(row["status"] != "returned" for row in steps)
            or awaiting):
        return None
    result["hint"] = ("换题忽略旧任务。若在补充或重提，结合原请求和本轮回复，核对本轮工具及未完成步骤。"
                      "已补参数直接用，勿重复追问。旧动作、回执不能授权或证明本轮完成。")
    return result
