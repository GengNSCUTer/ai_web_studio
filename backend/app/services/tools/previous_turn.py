"""普通聊天紧邻回合的操作状态与只读候选提示。历史执行不进入本轮证据与调用账本。"""

import json

from sqlalchemy import String, case, cast, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased

from app.models.chat_run import ChatRun, ChatRunEvent
from app.models.project_file import ProjectFile
from app.repositories.previous_chat_turn import previous_chat_run
from app.services.tools.run_policy import MAX_CALLS_PER_PLAN
from app.services.tools.task_progress import public_argument, unresolved, valid_summary


def _field(db, raw, *path):
    # 历史列为文本，只在库内投影必要字段。旧记录不是有效 JSON 时不恢复。
    if db.get_bind().dialect.name == "postgresql":
        # json 接受转义 NUL 和孤立代理项，提取文本时才报错。先按 jsonb 的较严格规则校验。
        return case((func.pg_input_is_valid(raw, "jsonb"), func.jsonb_extract_path_text(cast(raw, JSONB), *path)))
    return case((func.json_valid(raw), func.json_extract(raw, "$." + ".".join(path))))


def _adjacent(db, turn, executor, run_id, *columns):
    current = aliased(ChatRun)
    statement = previous_chat_run(turn, executor.user_id, executor.project_id, *columns)
    statement = statement.join(current, current.id == run_id).where(
        current.user_id == ChatRun.user_id, current.conversation_id == ChatRun.conversation_id,
        current.project_id == executor.project_id, current.user_message_id == turn.current_user_message_id,
        current.assistant_message_id == executor.assistant_message_id,
        ChatRun.events_pruned_through == 0)
    for run in (ChatRun, current):
        statement = statement.where(
            run.source == "chat", run.execution_mode == "interactive", run.branch_requests.is_(None),
            _field(db, run.request_json, "kind") == "new",
            _field(db, run.request_json, "payload", "tool_run_mode") == "auto",
            _field(db, run.request_json, "payload", "team_mode").is_(None),
            _field(db, run.request_json, "payload", "skill_key").is_(None))
    return statement


def previous_file_effects(db, turn, executor, run_id, keys):
    """仅提取同一生成实际提交的业务回执种类，绝不把目标、参数、ID 或原文交给规划器。"""
    from app.models.agent_runtime import AgentApproval, AgentRun, FileRevision, PatchDraft

    render, edit = "agent.artifacts.render", "workspace.files.apply_edit"
    if not keys.intersection((render, edit)):
        return {}
    raw = db.scalar(_adjacent(db, turn, executor, run_id, _field(db, ChatRun.tool_progress_json, "operations")))
    try:
        steps = json.loads(raw) if raw else {}
    except (ValueError, TypeError, RecursionError):
        return {}
    if not isinstance(steps, dict):
        return {}
    downloads, approvals = set(), set()
    for step in steps.values():
        if not isinstance(step, dict) or step.get("tool_key") not in (render, edit) or step["tool_key"] not in keys:
            continue
        receipt = step.get("business_receipt")
        if not isinstance(receipt, dict) or not isinstance(receipt.get("id"), str) or not receipt["id"]:
            continue
        if step["tool_key"] == render and receipt.get("kind") == "rendered_file" and step.get("status") == "succeeded":
            downloads.add(receipt["id"])
        if step["tool_key"] == edit and receipt.get("kind") == "file_edit":
            approvals.add(receipt["id"])
    effects = {render: {"created": len(downloads)}} if downloads else {}
    if approvals:
        stmt = (select(AgentApproval.status, PatchDraft.status, FileRevision.id)
            .join_from(AgentApproval, AgentRun, AgentRun.id == AgentApproval.run_id)
            .join(PatchDraft, (PatchDraft.step_id == AgentApproval.step_id) & (PatchDraft.run_id == AgentRun.id))
            .outerjoin(FileRevision, (FileRevision.source_step_id == PatchDraft.step_id)
                       & (FileRevision.project_file_id == PatchDraft.project_file_id))
            .where(AgentApproval.id.in_(approvals), AgentApproval.user_id == executor.user_id,
                   AgentRun.user_id == executor.user_id, AgentRun.project_id == executor.project_id,
                   AgentRun.assistant_message_id == turn.assistant_message_id, AgentRun.conversation_id == turn.conversation_id))
        scope = executor.action_guard.scope.file_scope
        if scope:
            stmt = scope.restrict(stmt.join_from(PatchDraft, ProjectFile, ProjectFile.id == PatchDraft.project_file_id))
        for status, draft, revision in db.execute(stmt):
            if status == "consumed" and draft == "applied" and revision:
                status = "applied"
            elif status not in ("rejected", "expired", "cancelled"):
                continue
            counts = effects.setdefault(edit, {})
            counts[status] = counts.get(status, 0) + 1
    return effects


def pending_reads(db, turn, executor, run_id, visible, ranked=(), *, repeated=False):
    reason = _field(db, ChatRun.context_json, "stats", "external_agent_terminal_reason")
    previous = _adjacent(db, turn, executor, run_id, ChatRun.id, reason.label("reason")).where(
        reason.in_(("agent_clarify", "task_evidence_incomplete", "agent_no_progress", "no_tool_needed"))
        | ((reason == "completed") &
           (cast(_field(db, ChatRun.context_json, "stats", "external_agent_unresolved"), String) == "1"))).subquery()
    event = ChatRunEvent.event_json
    # 与时间线同样先跳过写入器的回答分片，避免大段正文逐行转 JSON。归属和水位在同一快照校验。
    prefixes = ('{"type": "answer_delta"', '{"type": "reasoning_delta"', '{"type":"answer_delta"', '{"type":"reasoning_delta"')
    kind = case(*((func.substr(event, 1, len(prefix)) == prefix, None) for prefix in prefixes),
                else_=_field(db, event, "type"))
    # 新记录读取同一终态的脱敏摘要；旧记录只回退到明确的澄清和紧邻执行批。
    fields = ("action", "schema_keys", "tool_key", "execution_status", "retryable", "task_progress", "reason")
    rows = db.execute(select(kind.label("kind"), *(_field(db, event, key).label(key) for key in fields),
                             previous.c.reason.label("terminal"))
        .join_from(ChatRunEvent, previous, ChatRunEvent.run_id == previous.c.id)
        .where(kind.in_(("tool_agent_terminal", "tool_agent_decision", "tool_candidate_selection",
                         "tool_workflow_step_outcome")))
        .order_by(ChatRunEvent.sequence.desc()).limit(MAX_CALLS_PER_PLAN + 3)).all()
    terminal = rows.pop(0) if rows and rows[0].kind == "tool_agent_terminal" else None
    if terminal is not None and terminal.reason != terminal.terminal:
        return [], None
    raw = terminal.task_progress if terminal is not None else None
    decision = next((i for i, row in enumerate(rows) if row.kind == "tool_agent_decision"), None)
    if decision is None or decision + 1 >= len(rows) or rows[decision + 1].kind != "tool_candidate_selection":
        return [], None
    action, reason = rows[decision].action, rows[decision].terminal
    clarification = action == "clarify" and reason == "agent_clarify"
    try:
        keys = json.loads(rows[decision + 1].schema_keys)
        summary = json.loads(raw) if raw is not None else None
    except (TypeError, ValueError, RecursionError):
        return [], None
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        return [], None
    if raw is not None:
        if not valid_summary(summary) or summary["tools"] != keys or summary["action"] != action:
            return [], None
        if action == "clarify" and not clarification:
            return [], None
    elif not clarification:
        return [], None
    if reason == "completed" and (action != "finish" or not unresolved(summary) or not (repeated or ranked)):
        return [], None
    if ranked or not clarification:
        # 本轮已有独立路由时，只提示与该路由相交的明确缺口，不改变排序。
        if not summary:
            return [], None
        related = set(summary["pending"]) | {step["tool_key"] for step in summary["steps"]
                                             if step["status"] != "returned"}
        if field := summary.get("clarification"):
            related.add(field["tool_key"])
        if ranked:
            renewed = repeated and (reason == "completed" or any(tool.tool_key not in keys for tool in ranked))
            if not renewed and not related.intersection(tool.tool_key for tool in ranked):
                return [], None
            return [], {"previous_task": summary}
        candidates = [visible[key] for key in keys if key in related and key in visible and visible[key].read_only]
        return (candidates, {"previous_task": summary}) if candidates else ([], None)

    # 旧式只读补参仍以紧邻批次为准。没有本轮权限的工具不会从历史重新披露。
    steps = []
    for row in rows[decision + 2:]:
        if row.kind != "tool_workflow_step_outcome":
            break
        key, status = row.tool_key, row.execution_status
        if (key in visible and visible[key].read_only
                and status in ("succeeded", "failed", "timed_out", "cancelled", "blocked")):
            steps.append(dict(tool_key=key, execution_status=status, retryable=row.retryable in (1, "true")))
    prior = dict(awaiting_input=True, steps=steps[::-1])
    if unresolved(summary):
        unfinished = [row for row in summary["steps"] if row["status"] != "returned"
                      and row["tool_key"] in visible and visible[row["tool_key"]].read_only]
        if unfinished:
            prior["unfinished"] = unfinished
    field = (summary or {}).get("clarification")
    focus = []
    if field:
        tool = visible.get(field["tool_key"])
        if not tool or not tool.read_only or not public_argument({"input_schema": tool.input_schema}, field["argument"]):
            return [], None
        focus.append(tool.tool_key)
        prior["clarification"] = field
    order = dict.fromkeys(focus + [step["tool_key"] for step in steps] + keys)
    candidates = [visible[key] for key in order if key in visible and visible[key].read_only]
    return candidates, prior
