"""同一 ChatRun 内的目标控制。业务状态和操作版本都受任务行锁保护。"""

from __future__ import annotations

import json
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import select

from app.models.conversation import Conversation
from app.models.message import Message
from app.models.project import Project
from app.services.chat_agent_wait import wait_metadata
from app.services.research_scope import safe_topic
from app.services.runtime_lease import aware, utcnow


def supported(run):
    if run.source != "chat" or run.schedule_id or run.branch_requests is not None:
        return False
    request = json.loads(run.request_json)
    options = request.get("payload", {})
    return (options.get("tool_run_mode") == "auto" and not options.get("parallel_analysis")
            and "handoff" not in request and "schedule_id" not in request)


def _control(progress):
    return progress.setdefault("goal_control", {"revision": 0, "phase": "active", "turn": 1, "step": 0,
                                                "verified": 0, "total": 0, "pending": False})


def _public(run, control):
    public = {k: control[k] for k in ("revision", "phase", "turn", "step", "verified", "total", "pending")}
    public["deadline_at"] = aware(run.deadline_at).isoformat() if run.deadline_at else None
    if (run.status not in ("queued", "running", "waiting_tool") or run.tool_finished_at is not None
            or run.phase == "generate" or (run.deadline_at and aware(run.deadline_at) <= utcnow())):
        public["phase"] = "closed"
    return public


def snapshot(run):
    if not supported(run):
        return {}
    return {"goal_control": _public(run, _control(json.loads(run.tool_progress_json or "{}")))}


def _save(service, run, progress, *, advance=True):
    control = _control(progress)
    if advance:
        control["revision"] += 1
    run.tool_progress_json = json.dumps(progress, ensure_ascii=False)
    public = _public(run, control)
    service._event(run, {"type": "goal_control", "goal_control": public})
    return public


def _check_scope(db, run):
    # 不接受已迁移会话、已转移工作区或已由重生成替换的回答。
    conversation = db.get(Conversation, run.conversation_id, populate_existing=True)
    if (not conversation or (conversation.user_id, conversation.project_id) != (run.user_id, run.project_id)
            or (run.project_id and not db.scalar(select(Project.id).where(
                Project.id == run.project_id, Project.user_id == run.user_id)))):
        raise HTTPException(404, "目标不可用")
    source = db.get(Message, run.user_message_id, populate_existing=True)
    answer = db.get(Message, run.assistant_message_id, populate_existing=True)
    options = json.loads(run.request_json)["payload"]
    if (not answer or answer.generation_id != run.generation_id or answer.conversation_id != run.conversation_id
            or not source or source.conversation_id != run.conversation_id or source.role != "user"
            or ("content" in options and source.content != options["content"])):
        raise HTTPException(409, "原问题或回答版本已变化")


def access(db, user_id, run_id, request=None):
    from app.services.chat_run_service import ChatRunService
    from app.services.chat_tool_runtime import VERSION
    service = ChatRunService(db)
    run = service.owned(run_id, user_id, lock=request is not None)
    if not supported(run):
        raise HTTPException(404, "目标不可用")
    _check_scope(db, run)
    progress = json.loads(run.tool_progress_json or "{}")
    control = _control(progress)
    current = _public(run, control)
    if request is None:
        return current
    now = utcnow()
    if (request.revision != current["revision"] or current["phase"] == "closed"
            or run.tool_runtime_version not in (None, VERSION)
            or (run.status == "queued" and run.queued_expires_at and aware(run.queued_expires_at) <= now)):
        raise HTTPException(409, "任务状态已变化，请刷新后重试")
    waiting = wait_metadata(run)
    if run.status == "waiting_tool" and not is_goal_pause(waiting, run.id):
        raise HTTPException(409, "请先处理待确认的工具或审批")
    if request.action != "steer" and request.instruction is not None:
        raise HTTPException(422, "仅补充偏好时可填写指引")
    if request.action == "pause" and current["phase"] == "active":
        control["phase"] = "pausing"
        control["pause_revision"] = request.revision + 1
    elif request.action == "resume" and current["phase"] == "paused" and run.status == "waiting_tool":
        if waiting.get("pause_revision") != control.get("pause_revision"):
            raise HTTPException(409, "暂停版本已变化")
        control["phase"] = "active"
        waiting["ready_at"] = now.isoformat()
        run.agent_wait_json = json.dumps(waiting)
        service._requeue(run, "goal_resumed")
    elif request.action == "steer" and not control["pending"]:
        text = (request.instruction or "").strip()
        if not safe_topic(text):
            raise HTTPException(422, "请用简短文字说明规划偏好，不要包含个人信息、链接或凭据")
        control["pending"] = True
        control["instruction"] = text
        control["instruction_revision"] = request.revision + 1
    else:
        raise HTTPException(409, "当前状态无法执行此操作")
    public = _save(service, run, progress)
    db.commit()
    return public


def is_goal_pause(waiting, run_id):
    return waiting.get("refs") == [{"kind": "goal", "id": run_id}]


def parked(service, run):
    progress = json.loads(run.tool_progress_json)
    control = _control(progress)
    if not supported(run) or control["phase"] != "pausing":
        raise ValueError("暂停请求已失效")
    waiting = wait_metadata(run)
    waiting["pause_revision"] = control["pause_revision"]
    run.agent_wait_json = json.dumps(waiting)
    control["phase"] = "paused"
    run.queued_expires_at = run.deadline_at
    _save(service, run, progress)


def boundary(persistence):
    """只在持久图的规划边界读取控制状态。在途请求和已派发动作保持原身份。"""
    with persistence.sessions() as db:
        run = persistence._lock(db)
        return _control(json.loads(run.tool_progress_json or "{}"))


def resume_seconds(persistence, revision):
    """图中断和停放分属两笔事务。丢失租约时只补停放，不复用上次恢复记录。"""
    from app.services.chat_tool_runtime import ChatToolStateUnavailable

    with persistence.sessions() as db:
        run = persistence._lock(db)
        control = _control(json.loads(run.tool_progress_json or "{}"))
        if control["phase"] == "pausing" and revision == control.get("pause_revision"):
            return None
        waiting = wait_metadata(run)
        if (not is_goal_pause(waiting, run.id) or not waiting.get("claimed_at")
                or waiting.get("pause_revision") != revision):
            raise ChatToolStateUnavailable("缺少对应暂停版本的接管记录")
        delay = datetime.fromisoformat(waiting["claimed_at"]) - datetime.fromisoformat(waiting["parked_at"])
        return max(0, delay.total_seconds())


def record(service, run, progress, state, stage):
    """由已有阶段回执去重。规划完成后只确认同版本偏好，晚到的新请求留到下轮。"""
    if not supported(run):
        return
    agent = state["agent_state"]
    control = _control(progress)
    before = _public(run, control)
    steps = agent.get("goal_steps", ())
    control.update(turn=agent.get("goal_turn", 1), step=state["round_index"] - agent.get("turn_offset", 0),
                   total=len(steps), verified=sum(row["status"] == "verified" for row in steps))
    applied = (stage == "decided" and control["pending"]
               and agent.get("guidance_revision") == control["instruction_revision"]
               and state["plan"].router in {"agent_json", "agent_native"})
    if applied:
        control["pending"] = False
        control.setdefault("protected", []).append(control.pop("instruction"))
    if before != _public(run, control):
        _save(service, run, progress, advance=applied)


def close(service, run):
    if not supported(run):
        return
    progress = json.loads(run.tool_progress_json or "{}")
    control = _control(progress)
    if control["phase"] == "closed":
        return
    # 保留未应用标记，避免任务结束时将尚未送达的补充误报为已采用。
    control["phase"] = "closed"
    control.pop("instruction", None)
    control.pop("protected", None)
    _save(service, run, progress)
