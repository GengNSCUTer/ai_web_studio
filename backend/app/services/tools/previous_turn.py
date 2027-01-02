"""普通聊天澄清后的只读候选提示。历史执行不进入本轮证据与调用账本。"""

import json

from sqlalchemy import case, cast, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased

from app.models.chat_run import ChatRun, ChatRunEvent
from app.repositories.previous_chat_turn import previous_chat_run
from app.services.tools.run_policy import MAX_CALLS_PER_PLAN


def _field(db, raw, *path):
    # 历史列为文本，只在库内投影必要字段。旧记录不是有效 JSON 时不恢复。
    if db.get_bind().dialect.name == "postgresql":
        # json 接受转义 NUL 和孤立代理项，提取文本时才报错。先按 jsonb 的较严格规则校验。
        return case((func.pg_input_is_valid(raw, "jsonb"), func.jsonb_extract_path_text(cast(raw, JSONB), *path)))
    return case((func.json_valid(raw), func.json_extract(raw, "$." + ".".join(path))))


def _clarification_run(db, turn, executor, run_id):
    current = aliased(ChatRun)
    statement = previous_chat_run(turn, executor.user_id, executor.project_id, ChatRun.id)
    statement = statement.join(current, current.id == run_id).where(
        current.user_id == ChatRun.user_id, current.conversation_id == ChatRun.conversation_id,
        current.project_id == executor.project_id, current.user_message_id == turn.current_user_message_id,
        current.assistant_message_id == executor.assistant_message_id,
        ChatRun.events_pruned_through == 0,
        _field(db, ChatRun.context_json, "stats", "external_agent_terminal_reason") == "agent_clarify")
    for run in (ChatRun, current):
        statement = statement.where(
            run.source == "chat", run.execution_mode == "interactive", run.branch_requests.is_(None),
            _field(db, run.request_json, "kind") == "new",
            _field(db, run.request_json, "payload", "tool_run_mode") == "auto",
            _field(db, run.request_json, "payload", "team_mode").is_(None),
            _field(db, run.request_json, "payload", "skill_key").is_(None))
    return statement.scalar_subquery()


def pending_reads(db, turn, executor, run_id, visible):
    previous = _clarification_run(db, turn, executor, run_id)
    event = ChatRunEvent.event_json
    # 与时间线同样先跳过写入器的回答分片，避免大段正文逐行转 JSON。归属和水位在同一快照校验。
    prefixes = ('{"type": "answer_delta"', '{"type": "reasoning_delta"', '{"type":"answer_delta"', '{"type":"reasoning_delta"')
    kind = case(*((func.substr(event, 1, len(prefix)) == prefix, None) for prefix in prefixes),
                else_=_field(db, event, "type"))
    # 只看最后一次决策和它的披露范围，再保留上一批的有限步骤状态。
    rows = db.execute(select(kind, *(_field(db, event, key) for key in (
        "action", "schema_keys", "tool_key", "execution_status", "retryable")))
        .where(ChatRunEvent.run_id == previous, kind.in_((
            "tool_agent_decision", "tool_candidate_selection", "tool_workflow_step_outcome")))
        .order_by(ChatRunEvent.sequence.desc()).limit(MAX_CALLS_PER_PLAN + 2)).all()
    if (len(rows) < 2 or rows[0][:2] != ("tool_agent_decision", "clarify")
            or rows[1][0] != "tool_candidate_selection"):
        return [], None
    try:
        keys = json.loads(rows[1][2])
    except (TypeError, ValueError):
        return [], None
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        return [], None
    steps = []
    for kind, _, _, key, status, retryable in rows[2:]:
        if kind != "tool_workflow_step_outcome":
            break
        if (key in visible and visible[key].read_only
                and status in ("succeeded", "failed", "timed_out", "cancelled", "blocked")):
            steps.append(dict(tool_key=key, execution_status=status, retryable=retryable in (1, "true")))
    order = dict.fromkeys([step["tool_key"] for step in steps] + keys)
    candidates = [visible[key] for key in order if key in visible and visible[key].read_only]
    return candidates, dict(awaiting_input=True, steps=steps[::-1])
