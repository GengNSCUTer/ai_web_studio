"""只读投影 ChatRunEvent。只发布已知节点与计数，不返回工具、资料或模型原文。"""

from datetime import UTC, datetime
import json

from fastapi import HTTPException
from sqlalchemy import String, and_, func, or_, select, type_coerce

from app.models.chat_run import ChatRun, ChatRunEvent
from app.models.conversation import Conversation
from app.models.project import Project
from app.services.runtime_lease import aware


_SCAN = 128
_MAX_CHARS = 8192
_STATES = ("queued", "running", "waiting_tool", "cancel_requested", "succeeded", "failed",
           "expired", "cancelled", "interrupted")
_REPAIRS = ("invalid_arguments", "invalid_json", "invalid_plan", "output_limit", "native_unsupported")
_ERRORS = ("provider_empty_response", "provider_refused", "provider_busy", "provider_stream_incomplete",
           "provider_stream_invalid", "output_token_limit", "worker_lease_expired", "run_total_timeout",
           "queue_timeout", "output_budget_exhausted", "context_budget_exceeded", "memory_scope_changed",
           "knowledge_scope_changed", "tool_state_unavailable", "schedule_scope_changed",
           "tool_runtime_changed", "branch_budget_exhausted", "answer_review_budget_exhausted",
           "team_budget_exhausted", "agent_policy_denied")
_TOKENS = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_creation_input_tokens")
_GOALS = ("resource", "preview", "approval", "artifact", "date_coverage", "page_coverage",
          "group_count", "group_evidence", "tool")
_REPLAN = ("tool_failed", "duplicate", "no_evidence", "missing_evidence")


def _counts(event, *keys):
    return {key: event[key] for key in keys if type(event.get(key)) is int and 0 <= event[key] <= 2**31 - 1}


def _goals(event):
    """整份检查无效时不展示，避免过滤未知缺项后误称全部核验。只保留类别和状态。"""
    steps = event.get("goal_steps")
    if not isinstance(steps, list) or len(steps) > 24:
        return {}
    visible = []
    for step in steps:
        if (not isinstance(step, dict) or step.get("kind") not in _GOALS
                or step.get("status") not in ("verified", "unverified")):
            return {}
        visible.append({"kind": step["kind"], "status": step["status"]})
    checked = sum(step["status"] == "verified" for step in visible)
    total = event.get("goal_steps_total", len(visible))
    verified = event.get("goal_steps_verified", checked if total == len(visible) else None)
    if (type(total) is not int or type(verified) is not int or not 0 <= total <= 2**31 - 1
            or len(visible) != min(total, 24) or not checked <= verified <= checked + total - len(visible)):
        return {}
    return {"goal_steps": visible, "goal_steps_total": total, "goal_steps_verified": verified}


def _team(board):
    # 每次都是当前快照。成员任务完成、独立核查和最终证据核验使用不同的计数。
    tasks = board.get("tasks") if isinstance(board, dict) else None
    states = ("queued", "running", "completed", "failed", "blocked", "cancelled")
    if not isinstance(tasks, list) or not tasks or any(
            not isinstance(row, dict) or row.get("status") not in states for row in tasks):
        return None
    item = dict(type="team_board", team_total=len(tasks),
                team_completed=sum(row["status"] == "completed" for row in tasks))
    for key, statuses in (("team_running", ("running",)), ("team_issues", ("failed", "blocked")),
                          ("team_cancelled", ("cancelled",))):
        if count := sum(row["status"] in statuses for row in tasks):
            item[key] = count
    for key in ("pending_verify_count", "recheck_read_count"):
        values = [row[key] for row in tasks if key in row]
        if values and all(type(n) is int and n >= 0 for n in values) and 0 < sum(values) < 2**31:
            item[key] = sum(values)
    work = board.get("work_counts")
    if isinstance(work, dict) and len(checked := _counts(work, "in_progress", "completed")) == 2:
        item.update(work_claimed=checked["in_progress"], work_checked=checked["completed"])
    return item


def _project(event):
    kind = event.get("type")
    status, reason = event.get("status"), event.get("reason")
    if kind == "run_status" and status in _STATES:
        if status == "queued" and reason == "tool_wait_resolved":
            return {"type": "resumed"}
        if status == "queued" and "recovery_attempt" in event:
            return {"type": "requeued"}
        if status in ("expired", "failed", "interrupted") and event.get("error_code") in _ERRORS:
            return {"type": status, "error_code": event["error_code"]}
        return {"type": status}
    if kind == "team_board":
        return _team(event.get("team_board"))
    if kind == "run_phase" and event.get("phase") in ("generate", "review"):
        return {"type": event["phase"]}
    if kind == "run_mode" and event.get("execution_mode") == "background":
        return {"type": "background"}
    if kind == "tool_agent_progress" and event.get("stage") in ("decided", "observed", "resolved"):
        item = {"type": event["stage"], **_counts(event, "round", "compactions", "tool_calls", "observed_sources"),
                **_goals(event)}
        if event.get("limit_reason") in ("stagnant_rounds", "no_progress_at_target", "duplicate_calls",
                "insufficient_round_time", "tool_wall_clock_budget_exhausted", "tool_round_budget_exhausted",
                "tool_call_budget_exhausted", "tool_replan_budget_exhausted"):
            item["limit_reason"] = event["limit_reason"]
        if event.get("replan_reason") in _REPLAN:
            item["replan_reason"] = event["replan_reason"]
        if event["stage"] == "decided" and event.get("action") in ("call", "inspect", "finish", "clarify", "discover", "team", "context"):
            item["action"] = event["action"]
        return item
    # 最终清单由实际发给模型的证据生成，旧版任务结论和工具执行进度不能代替它。
    if kind == "tool_agent_progress" and event.get("stage") == "final" and (goals := _goals(event)):
        return {"type": "final", **goals}
    if kind == "tool_agent_plan_repair" and status in ("scheduled", "repaired", "exhausted") and reason in _REPAIRS:
        return {"type": "repair_" + status, "reason": reason, **_counts(event, "round")}
    if kind in ("tool_call_error", "tool_call_timeout") or (kind == "tool_call_end" and status == "success"):
        return {"type": "tool_succeeded" if kind == "tool_call_end" else kind,
                **_counts(event, "elapsed_ms", "sources_count")}
    if kind in ("tool_call_start", "tool_result_reused"):
        return {"type": kind}
    if kind == "provider_retry" and reason in ("empty_response", "provider_busy"):
        if reason == "provider_busy" and event.get("stage") == "planning":
            return {"type": "retry_busy", **_counts(event, "round")}
        return {"type": "retry_empty" if reason == "empty_response" else "retry_busy"}
    if kind == "provider_usage" and (tokens := _counts(event, *_TOKENS)):
        return {"type": kind, **tokens}
    return None


def _item(row):
    if not isinstance(row.payload, str) or len(row.payload) > _MAX_CHARS:
        return None
    try:
        event = json.loads(row.payload)
        when = row.recorded
        if isinstance(when, str):
            when = datetime.fromisoformat(when)
        if isinstance(when, datetime) and isinstance(event, dict) and (data := _project(event)):
            return {"sequence": row.sequence, "created_at": aware(when).astimezone(UTC).isoformat(), **data}
    except (ValueError, OverflowError, RecursionError):
        pass
    return None


def timeline(db, run_id, user_id, after, limit):
    # 同一条查询限定归属、裁剪水位、上界与事件，避免跨语句恰好发生裁剪或权限变化。
    run, row = ChatRun, ChatRunEvent
    # 仅按写入器的固定前缀快速跳过大量分片。其余数据仍逐条解析，不搜索正文里的类型名。
    prefixes = ('{"type": "answer_delta"', '{"type": "reasoning_delta"', '{"type":"answer_delta"', '{"type":"reasoning_delta"')
    rows = db.execute(select(run.event_sequence, run.events_pruned_through, row.sequence,
                             type_coerce(row.created_at, String).label("recorded"),
                             func.substr(row.event_json, 1, _MAX_CHARS + 1).label("payload"))
        .select_from(run)
        .join(Conversation, Conversation.id == run.conversation_id)
        .outerjoin(Project, Project.id == run.project_id)
        .outerjoin(row, and_(row.run_id == run.id, row.sequence > after, row.sequence > run.events_pruned_through,
                            row.sequence <= run.event_sequence,
                            *(func.substr(row.event_json, 1, len(prefix)) != prefix for prefix in prefixes)))
        .where(run.id == run_id, run.user_id == user_id, Conversation.user_id == user_id,
               Conversation.project_id.is_not_distinct_from(run.project_id),
               or_(run.project_id.is_(None), Project.user_id == user_id))
        .order_by(row.sequence).limit(_SCAN + 1)).all()
    if not rows:
        raise HTTPException(404, "运行轨迹不存在")
    head = rows[0]
    if after > head.event_sequence:
        raise HTTPException(400, "事件游标超出范围")
    items = []
    cursor = None
    for index, row in enumerate(rows):
        if row.sequence is None:
            break
        if index == _SCAN:
            cursor = rows[index - 1].sequence
            break
        if item := _item(row):
            if len(items) == limit:
                cursor = rows[index - 1].sequence
                break
            items.append(item)
    return {"items": items, "next_after": cursor, "pruned_through": head.events_pruned_through,
            "last_event_id": head.event_sequence}
